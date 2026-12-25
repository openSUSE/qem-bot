# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Tell reviewers of Gitea pull requests why a PR yields no dashboard submission."""

from __future__ import annotations

import re
from logging import getLogger
from typing import TYPE_CHECKING, Any

from openqabot.osclib.comments import add_marker, marker_of

from .gitea import EvaluatedPR, SkipState, comment_url, comments_url, patch_json, post_json

if TYPE_CHECKING:
    from collections.abc import Sequence

    from openqabot.types.pullrequest import PullRequest

log = getLogger("bot.loader.gitea")

SKIPPED_WARNING_TITLE = "**This pull request is currently not synchronized to the QEM Dashboard:**"
# Only this sentence identifies our own warning; the emoji and any spacing may change.
SKIPPED_WARNING_REGEX = re.compile(rf"^\W*{re.escape(SKIPPED_WARNING_TITLE)}\s*\n> [^\n]*\s*\n?")
SYNCHRONIZED_TEXT = "This pull request is synchronized to the QEM Dashboard."


def preserve_warning(body: str, previous: str) -> str:
    """Return body with the skip warning block of previous kept before its content."""
    marker = marker_of(body, "openqa")
    previous_marker = marker_of(previous, "openqa")
    if marker is None or previous_marker is None:
        return body
    match = SKIPPED_WARNING_REGEX.search(previous[previous_marker.end() :])
    if match is None:
        return body
    warning = match.group(0).strip()
    return f"{body[: marker.end()]}\n\n{warning}\n\n{body[marker.end() :].strip()}\n"


def _warning_text(reason: str) -> str:
    """Return the warning block that quotes why a PR is not synchronized."""
    return f"⚠️ {SKIPPED_WARNING_TITLE}\n> {reason}"


def _comment_body_with_warning(body: str, marker_end: int, reason: str | None) -> str:
    """Return body with the warning quoting reason, or without it for reason None."""
    tail = body[marker_end:]
    had_warning = SKIPPED_WARNING_REGEX.search(tail) is not None
    remainder = SKIPPED_WARNING_REGEX.sub("", tail).replace(SYNCHRONIZED_TEXT, "").strip()
    parts = [body[:marker_end]]
    if reason is not None:
        parts.append(_warning_text(reason))
    if remainder:
        parts.append(remainder)
    elif reason is None and (had_warning or SYNCHRONIZED_TEXT in tail):
        parts.append(SYNCHRONIZED_TEXT)
    return "\n\n".join(parts) + "\n"


def _find_openqa_comment(comments: Sequence[Any]) -> tuple[dict[str, Any], re.Match[str]] | None:
    """Return the openQA bot comment of a PR together with the match of its marker."""
    for comment in comments:
        if marker := marker_of(comment.get("body", ""), "openqa"):
            return comment, marker
    return None


def _add_skipped_warning_comment(pr: PullRequest, reason: str, token: dict[str, str], *, dry: bool) -> None:
    """Comment the warning on a skipped PR that has no openQA comment of its own yet."""
    if dry:
        log.info("Dry run: Would comment on PR %s: %s", pr.key, reason)
        return
    log.info("Commenting on PR %s: %s", pr.key, reason)
    body = add_marker(_warning_text(reason), "openqa") + "\n"
    post_json(comments_url(pr.project, pr.number), token, {"body": body}, best_effort=True)


def _update_skipped_warning(evaluated: EvaluatedPR, token: dict[str, str], *, dry: bool) -> None:
    """Set or clear the skip warning of a PR in the openQA comment that belongs to it."""
    skipped = evaluated.skipped
    if skipped is None and evaluated.submission is None:
        # No submission and no reason means reading the PR failed, so its sync state is unknown
        # and did not change since the last run.
        return
    reason = skipped.reason if skipped is not None else None
    if (target := _find_openqa_comment(evaluated.comments)) is None:
        if skipped is not None and skipped.state is SkipState.BLOCKED:
            _add_skipped_warning_comment(evaluated.pr, skipped.reason, token, dry=dry)
        return

    comment, marker = target
    body = comment["body"]
    new_body = _comment_body_with_warning(body, marker.end(), reason)
    if new_body.strip() == body.strip():
        return
    state = reason or SYNCHRONIZED_TEXT
    if dry:
        log.info("Dry run: Would update comment %s of PR %s: %s", comment["id"], evaluated.pr.key, state)
        return
    log.info("Updating comment %s of PR %s: %s", comment["id"], evaluated.pr.key, state)
    patch_json(comment_url(evaluated.pr.project, comment["id"]), token, {"body": new_body}, best_effort=True)


def update_skipped_warnings(evaluated: Sequence[EvaluatedPR], token: dict[str, str], *, dry: bool) -> None:
    """Bring the Gitea comments of all evaluated PRs in line with their skip state."""
    for res in evaluated:
        try:
            _update_skipped_warning(res, token, dry=dry)
        except Exception:
            log.warning("Could not update the comment of PR %s", res.pr.key, exc_info=True)
