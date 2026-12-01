# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Tell reviewers of Gitea pull requests why a PR yields no dashboard submission."""

from __future__ import annotations

import re
from logging import getLogger
from typing import TYPE_CHECKING, Any

from openqabot.osclib.comments import COMMENT_MARKER_REGEX

from .gitea import EvaluatedPR, comment_url, comments_url, patch_json, post_json

if TYPE_CHECKING:
    from collections.abc import Sequence

    from openqabot.types.pullrequest import PullRequest

log = getLogger("bot.loader.gitea")

SKIPPED_WARNING_TITLE = "**This pull request is currently not synchronized to the QEM Dashboard:**"
# Only this sentence identifies our own warning; the emoji and any spacing may change.
SKIPPED_WARNING_REGEX = re.compile(rf"^\W*{re.escape(SKIPPED_WARNING_TITLE)}\s*\n> [^\n]*\s*\n?")
OPENQA_COMMENT_MARKER = "<!-- openqa -->"


def _warning_text(reason: str) -> str:
    """Return the warning block that quotes why a PR is not synchronized."""
    return f"⚠️ {SKIPPED_WARNING_TITLE}\n> {reason}"


def _comment_body_with_warning(body: str, marker_end: int, reason: str | None) -> str:
    """Return body with the warning quoting reason, or without any warning for reason None."""
    remainder = SKIPPED_WARNING_REGEX.sub("", body[marker_end:]).strip()
    parts = [body[:marker_end]]
    if reason is not None:
        parts.append(_warning_text(reason))
    if remainder:
        parts.append(remainder)
    return "\n\n".join(parts) + "\n"


def _find_openqa_comment(comments: Sequence[Any]) -> tuple[dict[str, Any], re.Match[str]] | None:
    """Return the openQA bot comment of a PR together with the match of its marker."""
    for comment in comments:
        if not (marker := COMMENT_MARKER_REGEX.match(comment.get("body", ""))):
            continue
        if marker.group("bot").lower() == "openqa":
            return comment, marker
    return None


def _add_skipped_warning_comment(pr: PullRequest, reason: str, token: dict[str, str], *, dry: bool) -> None:
    """Comment the warning on a skipped PR that has no openQA comment of its own yet."""
    if dry:
        log.info("Dry run: Would comment on PR %s: %s", pr.key, reason)
        return
    log.info("Commenting on PR %s: %s", pr.key, reason)
    body = f"{OPENQA_COMMENT_MARKER}\n\n{_warning_text(reason)}\n"
    post_json(comments_url(pr.project, pr.number), token, {"body": body})


def _update_skipped_warning(evaluated: EvaluatedPR, token: dict[str, str], *, dry: bool) -> None:
    """Set or clear the skip warning of a PR in the openQA comment that belongs to it."""
    reason = evaluated.skipped.reason if evaluated.skipped else None
    if (target := _find_openqa_comment(evaluated.comments)) is None:
        if reason is not None:
            _add_skipped_warning_comment(evaluated.pr, reason, token, dry=dry)
        return

    comment, marker = target
    body = comment["body"]
    new_body = _comment_body_with_warning(body, marker.end(), reason)
    if new_body.strip() == body.strip():
        return
    if dry:
        log.info("Dry run: Would update comment %s of PR %s: %s", comment["id"], evaluated.pr.key, reason)
        return
    log.info("Updating comment %s of PR %s: %s", comment["id"], evaluated.pr.key, reason)
    patch_json(comment_url(evaluated.pr.project, comment["id"]), token, {"body": new_body})


def update_skipped_warnings(evaluated: Sequence[EvaluatedPR], token: dict[str, str], *, dry: bool) -> None:
    """Bring the Gitea comments of all evaluated PRs in line with their skip state."""
    for res in evaluated:
        try:
            _update_skipped_warning(res, token, dry=dry)
        except Exception:
            log.warning("Could not update the comment of PR %s", res.pr.key, exc_info=True)
