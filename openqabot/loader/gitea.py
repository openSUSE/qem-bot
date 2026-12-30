# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Gitea loader."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from concurrent import futures
from dataclasses import dataclass, field
from enum import Enum, auto
from functools import lru_cache
from http import HTTPStatus
from logging import getLogger
from typing import TYPE_CHECKING, Any, cast

import requests
from lxml import etree  # ty: ignore[missing-module-member]

from openqabot import config
from openqabot.errors import FetchPullRequestsError
from openqabot.loader.fixtures import read_utf8, read_xml
from openqabot.loader.obs import BuildLookup, add_build_results
from openqabot.loader.smelt import get_gitea_update_data
from openqabot.types.pullrequest import NO_QE_LABEL, PullRequest
from openqabot.types.submission_key import SubmissionKey
from openqabot.utils import retry10_gitea as retried_requests

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

JsonType = dict[str, Any] | list[Any]

log = getLogger("bot.loader.gitea")


class SkipState(Enum):
    """How a skip reason relates to the life of a pull request.

    Only ``BLOCKED`` creates a comment on a PR that has none; ``PENDING`` and
    ``EXCLUDED`` only rewrite the openQA comment the PR already carries.
    """

    PENDING = auto()  # resolves on its own, e.g. while builds run
    BLOCKED = auto()  # needs a change before the PR can be synced
    EXCLUDED = auto()  # left out of the sync on purpose


@dataclass(frozen=True)
class SkipReason:
    """Why a Gitea PR yields no dashboard submission."""

    reason: str
    state: SkipState = SkipState.BLOCKED


@dataclass(frozen=True)
class EvaluatedPR:
    """A Gitea PR with the fetched comments plus its submission, its skip reason, or neither."""

    pr: PullRequest
    comments: list[Any] = field(default_factory=list)
    submission: dict[str, Any] | None = None
    skipped: SkipReason | None = None


VERSION_EXTRACT_REGEX = re.compile(r"[.\d]+")
# Regex to find all HTTPS URLs, excluding common trailing punctuation like dots or parentheses
# that are likely part of the surrounding text (e.g. at the end of a sentence or in Markdown).
URL_FINDALL_REGEX = re.compile(r"https?://[^\s\?\#\)]*[^\s\?\#\)\.]")


def make_token_header(token: str) -> dict[str, str]:
    """Create the Authorization header for Gitea API requests."""
    return {} if token is None else {"Authorization": "token " + token}


def check_response(response: requests.Response) -> None:
    """Abort execution if response indicates Gitea authorization failure."""
    if response.status_code == HTTPStatus.UNAUTHORIZED:
        log.error("Gitea API error: Missing or invalid Gitea token (status code 401)")
        sys.exit(1)
    if response.status_code == HTTPStatus.FORBIDDEN:
        log.error("Gitea API error: Insufficient permissions for Gitea token (status code 403)")
        sys.exit(1)


def get_json(
    query: str,
    token: dict[str, str],
    host: str | None = None,
    params: dict[str, Any] | None = None,
) -> JsonType:
    """Fetch JSON data from Gitea API."""
    host = host or config.settings.gitea_url
    url = f"{host}/api/v1/{query}"
    response = retried_requests.get(url, verify=not config.settings.insecure, headers=token, params=params)
    check_response(response)
    response.raise_for_status()
    return response.json()


def iter_gitea_items(query: str, token: dict[str, str], host: str | None = None) -> Iterator[Any]:
    """Fetch a list of JSON data from Gitea API with pagination support.

    Yields:
        JSON items from the paginated response.

    """
    host = host or config.settings.gitea_url
    url = f"{host}/api/v1/{query}"

    while url:
        response = retried_requests.get(url, verify=not config.settings.insecure, headers=token)
        check_response(response)
        response.raise_for_status()
        res = response.json()

        if not isinstance(res, list):
            msg = f"Gitea API returned {type(res).__name__} instead of list for query: {query}"
            raise TypeError(msg)

        yield from res
        url = response.links.get("next", {}).get("url")


def _request_json(
    method: str,
    query: str,
    token: dict[str, str],
    post_data: JsonType,
    *,
    best_effort: bool = False,
) -> bool:
    """Send a JSON request to Gitea API, returning whether Gitea accepted it.

    ``best_effort`` logs an authorization failure for this one request instead of
    aborting the run, so a cosmetic write to a single PR cannot stop the sync.
    """
    url = f"{config.settings.gitea_url}/api/v1/{query}"
    res = getattr(retried_requests, method.lower())(
        url, verify=not config.settings.insecure, headers=token, json=post_data
    )
    if best_effort and res.status_code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
        log.warning("Gitea API answered %s to %s %s, continuing", res.status_code, method.upper(), url)
        return False
    check_response(res)
    if not res.ok:
        log.error("Gitea API error: %s to %s failed: %s", method.upper(), url, res.text)
    return res.ok


def post_json(
    query: str,
    token: dict[str, str],
    post_data: JsonType,
    *,
    best_effort: bool = False,
) -> bool:
    """Post JSON data to Gitea API, returning whether Gitea accepted it."""
    return _request_json("POST", query, token, post_data, best_effort=best_effort)


def patch_json(
    query: str,
    token: dict[str, str],
    post_data: JsonType,
    *,
    best_effort: bool = False,
) -> bool:
    """Patch JSON data in Gitea API, returning whether Gitea accepted it."""
    return _request_json("PATCH", query, token, post_data, best_effort=best_effort)


@lru_cache(maxsize=128)
def read_json_file(name: str) -> JsonType:
    """Read a JSON response file."""
    return json.loads(read_utf8(name + ".json"))


def read_json_file_list(name: str) -> list[Any]:
    """Read a list from a JSON response file."""
    res = read_json_file(name)
    if not isinstance(res, list):
        msg = f"JSON response file '{name}' returned {type(res).__name__} instead of list"
        raise TypeError(msg)
    return res


def reviews_url(repo_name: str, number: int) -> str:
    """Construct the URL for PR reviews."""
    # https://docs.gitea.com/api/1.25/#tag/repository/operation/repolistPullReviews
    return f"repos/{repo_name}/pulls/{number}/reviews"


def changed_files_url(project: str, number: int) -> str:
    """Construct the URL for PR changed files."""
    # https://docs.gitea.com/api/1.25/#tag/repository/operation/repoGetPullRequestFiles
    return f"repos/{project}/pulls/{number}/files"


def comments_url(repo_name: str, number: int) -> str:
    """Construct the URL for the list of PR comments."""
    # https://docs.gitea.com/api/1.25/#tag/issue/operation/issueListIssueComments
    return f"repos/{repo_name}/issues/{number}/comments"


def comment_url(repo_name: str, comment_id: int) -> str:
    """Construct the URL for one PR comment, e.g. to patch that comment."""
    # https://docs.gitea.com/api/1.25/#tag/issue/operation/issueEditIssueComment
    return f"repos/{repo_name}/issues/comments/{comment_id}"


def commit_status_url(pullrequest: PullRequest) -> str:
    """Construct the Gitea API URL for a PR commit status."""
    return f"repos/{pullrequest.project}/statuses/{pullrequest.commit_sha}"


def review_url(repo_name: str, number: int, review_id: int) -> str:
    """Construct the URL for a PR review."""
    return f"repos/{repo_name}/pulls/{number}/reviews/{review_id}"


def _fetch_all_prs(repo: str, token: dict[str, str]) -> list[PullRequest]:
    try:
        return [
            pr
            for pr_json in iter_gitea_items(f"repos/{repo}/pulls?state=open", token)
            if (pr := PullRequest.from_json(pr_json)) is not None
        ]
    except (requests.exceptions.RequestException, json.JSONDecodeError) as e:
        raise FetchPullRequestsError(repo, e) from e


def get_open_prs(token: dict[str, str], repo: str, *, number: int | None) -> list[PullRequest]:
    """Fetch open PRs from a Gitea repository.

    Raises ``FetchPullRequestsError`` when Gitea cannot be queried, as an empty
    list would pass for a repository without open PRs.
    """
    log.debug("Fetching open PRs from '%s'", repo)
    if number is None:
        return _fetch_all_prs(repo, token)
    return _get_single_pr(token, repo, number)


def _get_single_pr(token: dict[str, str], project: str, number: int) -> list[PullRequest]:
    try:
        # https://docs.gitea.com/api/1.25/#tag/repository/operation/repolistPullRequests
        if pr := PullRequest.from_json(cast("dict[str, Any]", get_json(f"repos/{project}/pulls/{number}", token))):
            return [pr]
    except (requests.exceptions.RequestException, json.JSONDecodeError) as e:
        raise FetchPullRequestsError(project, e, number=number) from e
    return []


def _approval_identifiers(bot_user: str, commit_id: str, *, approve: bool = True) -> tuple[str, str]:
    action = "approved" if approve else "decline"
    return f"@{bot_user}: {action}", f"Tested commit: {commit_id}"


def _is_bot_approval_comment(comment: dict[str, Any], bot_user: str, commit_id: str) -> bool:
    """Check if a comment is an authentic approval from the bot."""
    body = comment.get("body", "")
    allowed_authors = {bot_user, config.settings.obs_group}
    is_author = comment.get("user", {}).get("login") in allowed_authors
    review_cmd, commit_str = _approval_identifiers(bot_user, commit_id)
    return is_author and review_cmd in body and commit_str in body


def review_pr(  # ruff: ignore[too-many-parameters]
    token: dict[str, str],
    repo_name: str,
    pr_number: int,
    msg: str,
    commit_id: str,
    *,
    approve: bool = True,
) -> bool:
    """Post a review or comment on a Gitea PR, returning whether Gitea accepted it."""
    bot_user = config.settings.git_review_bot_user
    if not bot_user:
        error_msg = "git_review_bot_user is required to post a review or comment"
        raise ValueError(error_msg)
    review_url = comments_url(repo_name, pr_number)
    review_cmd, commit_str = _approval_identifiers(bot_user, commit_id, approve=approve)
    review_data = {"body": f"{review_cmd}\n{msg}\n{commit_str}"}
    return post_json(review_url, token, review_data)


def _is_already_approved(token: dict[str, str], repo_name: str, pr_number: int, commit_id: str) -> bool:
    bot_user = config.settings.git_review_bot_user
    if not bot_user:
        error_msg = "git_review_bot_user is required to check Gitea approvals"
        raise ValueError(error_msg)

    comments = iter_gitea_items(comments_url(repo_name, pr_number), token)
    if not any(_is_bot_approval_comment(c, bot_user, commit_id) for c in comments):
        return False

    bot_reviews = [r for r in iter_gitea_items(reviews_url(repo_name, pr_number), token) if is_review_requested_by(r)]
    has_active_approval = any(
        not r.get("dismissed", True) and _effective_state(r) == "APPROVED" and r.get("commit_id") == commit_id
        for r in bot_reviews
    )
    approved = not bot_reviews or has_active_approval
    log.info("PR %s live-review approval for commit %s: %s", pr_number, commit_id, approved)
    return approved


def approve_pr(token: dict[str, str], repo_name: str, pr_number: int, commit_id: str, msg: str) -> bool:
    """Approve a PR on Gitea using its repository name and commit ID.

    Returns whether the PR is approved for the commit, either already or by the
    approval comment posted now.
    """
    try:
        if _is_already_approved(token, repo_name, pr_number, commit_id):
            return True
        posted = review_pr(token, repo_name, pr_number, msg, commit_id, approve=True)
    except Exception:
        log.exception("Gitea API error: Failed to approve PR %s", pr_number)
        return False

    if not posted:
        log.error("Gitea API error: Failed to approve PR %s", pr_number)
        return False
    log.info("PR %s approved for commit %s", pr_number, commit_id)
    return True


def get_name(review: dict[str, Any], of: str, via: str) -> str:
    """Extract a name from a Gitea review entity."""
    entity = review.get(of)
    return entity.get(via, "") if entity is not None else ""


def is_review_requested_by(
    review: dict[str, Any],
    users: tuple[str | None, ...] | None = None,
) -> bool:
    """Check if a review was requested by specific users or groups."""
    if users is None:
        users = (config.settings.obs_group, config.settings.git_review_bot_user)
    user_specifications = (
        get_name(review, "user", "login"),  # review via our bot account or review bot
        get_name(review, "team", "name"),  # review request for team bot is part of
    )
    return any(user in user_specifications for user in users)


def _effective_state(review: dict[str, Any]) -> str:
    """Return a review's state, demoting a stale APPROVED to a pending re-review.

    After a push the previous QAM approval is marked stale (not dismissed);
    it must not count as approved so the submission is re-reviewed instead of
    staying blocked (poo#202953).
    """
    state = review.get("state", "")
    if state == "APPROVED" and review.get("stale"):
        return "REQUEST_REVIEW"
    return state


def add_reviews(submission: dict[str, Any], reviews: list[Any]) -> int:
    """Process PR reviews and update submission status.

    Returns number of reviews by us that have been requested.
    """
    pending_states = {"PENDING", "REQUEST_REVIEW"}
    open_reviews = [r for r in reviews if not r.get("dismissed", True)]
    qam_states = [_effective_state(r) for r in open_reviews if is_review_requested_by(r)]
    has_other_pending = any(r.get("state", "") in pending_states for r in open_reviews if not is_review_requested_by(r))

    counts = Counter(qam_states)
    qam_pending = counts["PENDING"] + counts["REQUEST_REVIEW"]
    qam_blocking = counts["REQUEST_CHANGES"] + counts["REQUEST_REVIEW"]
    submission["approved"] = (counts["APPROVED"] > 0) and (qam_blocking == 0)
    submission["inReviewQAM"] = qam_pending > 0
    submission["inReview"] = has_other_pending or (qam_pending > 0)
    return len(qam_states)


def add_comments_and_referenced_build_results(
    submission: dict[str, Any],
    comments: list[Any],
    *,
    fake_data: bool,
) -> BuildLookup:
    """Find and process build result URLs from bot comments on a PR.

    Return what reading those build results found.
    """
    bot_comments = [
        comment for comment in comments if comment["user"]["username"] == config.settings.git_obs_staging_bot_user
    ]
    if not bot_comments:
        return BuildLookup()

    obs_urls = {url for comment in bot_comments for url in URL_FINDALL_REGEX.findall(comment["body"])}

    if obs_urls:
        return add_build_results(submission, sorted(obs_urls), fake_data=fake_data)
    log.warning(
        "PR %s: No OBS URLs found in comments from %s",
        SubmissionKey.from_submission_dict(submission),
        config.settings.git_obs_staging_bot_user,
    )
    return BuildLookup()


def add_packages_from_patchinfo(
    submission: dict[str, Any],
    token: dict[str, str],
    patch_info_url: str,
    *,
    fake_data: bool,
) -> None:
    """Extract package names from a _patchinfo file URL."""
    if fake_data:
        patch_info = read_xml("patch-info")
    else:
        try:
            response = retried_requests.get(patch_info_url, verify=not config.settings.insecure, headers=token)
            check_response(response)
            response.raise_for_status()
            patch_info = etree.fromstring(response.content)
        except (etree.ParseError, requests.RequestException) as e:
            log.info("Failed to parse patchinfo from %s: %s", patch_info_url, e)
            return

    submission["packages"].extend(res.text for res in patch_info.findall("package"))


def add_packages_from_files(
    submission: dict[str, Any], token: dict[str, str], files: list[Any], *, fake_data: bool
) -> None:
    """Extract packages from all relevant files in a PR."""
    for file_info in files:
        file_name = file_info.get("filename", "").split("/")[-1]
        raw_url = file_info.get("raw_url")
        if file_name == "_patchinfo" and raw_url is not None:
            add_packages_from_patchinfo(submission, token, raw_url, fake_data=fake_data)


def _log_unreadable(key: SubmissionKey, unreadable: Collection[str]) -> None:
    """Name the OBS projects whose build results could not be read."""
    log.info("Skipping PR %s: Build results of %s unreadable", key, ", ".join(sorted(unreadable)))


def _real_failures(submission: dict[str, Any], unreadable: set[str]) -> set[str]:
    """Return the failed or unpublished packages, without the projects that were unreadable."""
    failed: set[str] = set(submission.get("failed_or_unpublished_packages") or ())
    return failed - unreadable


def is_build_acceptable_and_log_if_not(
    submission: dict[str, Any], number: int, *, unreadable_projects: Collection[str] = ()
) -> bool:
    """Check that every package is published and that every build result could be read."""
    key = SubmissionKey.gitea(submission["project"], number)
    unreadable = set(unreadable_projects)
    if _real_failures(submission, unreadable):
        log.info("Skipping PR %s: Not all packages succeeded or published", key)
        return False
    if unreadable:
        _log_unreadable(key, unreadable)
        return False
    if len(submission["successful_packages"]) < 1:
        log.info("Skipping PR %s: No packages have been built/published", key)
        return False
    return True


def _fetch_comments(project: str, number: int, token: dict[str, str], *, fake_data: bool) -> list[Any]:
    """Fetch the comments of one PR, the only source of a previous skip warning."""
    if fake_data:
        return read_json_file_list("comments-124") if number == 124 else []  # ruff: ignore[magic-value-comparison]
    return list(iter_gitea_items(comments_url(project, number), token))


def _fetch_details(
    project: str, number: int, token: dict[str, str], *, fake_data: bool
) -> tuple[list[Any], list[Any], list[Any]]:
    if fake_data:
        if number == 124:  # ruff: ignore[magic-value-comparison]
            return (
                read_json_file_list("reviews-124"),
                _fetch_comments(project, number, token, fake_data=fake_data),
                read_json_file_list("files-124"),
            )
        return [], [], []
    return (
        list(iter_gitea_items(reviews_url(project, number), token)),
        _fetch_comments(project, number, token, fake_data=fake_data),
        list(iter_gitea_items(changed_files_url(project, number), token)),
    )


def _init_submission_dict(pr: PullRequest) -> dict[str, Any]:
    """Initialize a submission dictionary with default values from a PR."""
    return {
        "number": pr.number,
        "project": pr.project,
        # "Emergency Maintenance Update", a flag used to raise a priority in scheduler
        # see openqabot/types/incidents.py#L227
        "emu": False,
        "isActive": pr.is_active(),
        "inReviewQAM": False,
        "inReview": False,
        "approved": False,
        # `_patchinfo` should contain something like <embargo_date>2025-05-01</embargo_date> if embargo applies
        "embargoed": False,
        "priority": 0,  # only used for display purposes on the dashboard, maybe read from a label at some point
        "rr_number": None,
        "packages": [],
        "channels": [],
        "url": pr.url,
        "type": "git",
        "scminfo": pr.commit_sha if pr.commit_sha and pr.commit_sha != "unknown" else "",
    }


def _excluded(pr: PullRequest, comments: list[Any], reason: str) -> EvaluatedPR:
    """Return a PR that is left out of the dashboard sync on purpose."""
    return EvaluatedPR(pr, comments, skipped=SkipReason(reason, SkipState.EXCLUDED))


def _skip_reason(
    submission: dict[str, Any],
    number: int,
    *,
    only_successful_builds: bool,
    unreadable_projects: Collection[str] = (),
    any_results: bool = False,
) -> SkipReason | None:
    """Return what keeps the submission off the dashboard, or None when it can be synced."""
    key = SubmissionKey.gitea(submission["project"], number)
    unreadable = set(unreadable_projects)
    if not submission["channels"]:
        if unreadable:
            _log_unreadable(key, unreadable)
        else:
            log.info(
                "PR %s skipped: No channels found (check OBS_REPO_TYPE, currently '%s')",
                key,
                config.settings.obs_repo_type,
            )
    elif not only_successful_builds or is_build_acceptable_and_log_if_not(
        submission, number, unreadable_projects=unreadable
    ):
        return None
    failed = _real_failures(submission, unreadable)
    if only_successful_builds and failed:
        return SkipReason("At least one package of this submission is not built and published successfully.")
    if unreadable:
        return SkipReason("qem-bot could not read the OBS build results of this pull request.", SkipState.PENDING)
    if not submission["channels"]:
        if any_results:
            return SkipReason(
                "qem-bot found build results for this pull request, but none for a configured openQA channel.",
                SkipState.BLOCKED,
            )
        return SkipReason("qem-bot found no published build results for this pull request yet.", SkipState.PENDING)
    return SkipReason("No package of this submission is built and published yet.", SkipState.PENDING)


def _build_submission_record(
    pr: PullRequest,
    token: dict[str, str],
    *,
    only_successful_builds: bool,
    only_requested_prs: bool,
    fake_data: bool,
) -> EvaluatedPR:
    if pr.is_qe_excluded:
        log.info("PR %s skipped: Labeled %s", pr.key, NO_QE_LABEL)
        reason = f"This pull request is labeled {NO_QE_LABEL}, so it is excluded from the QEM Dashboard sync."
        return _excluded(pr, _fetch_comments(pr.project, pr.number, token, fake_data=fake_data), reason)

    submission = _init_submission_dict(pr)
    reviews, comments, files = _fetch_details(pr.project, pr.number, token, fake_data=fake_data)

    if add_reviews(submission, reviews) < 1 and only_requested_prs:
        log.info("PR %s skipped: No reviews by %s", pr.key, config.settings.obs_group)
        reason = (
            f"No review by {config.settings.obs_group} is requested or active, "
            "so this pull request is excluded from the QEM Dashboard sync."
        )
        return _excluded(pr, comments, reason)

    add_packages_from_files(submission, token, files, fake_data=fake_data)

    if not submission["packages"]:
        log.info("PR %s skipped: No packages found", pr.key)
        msg = "No patchinfo found in this pull request, so it is not treated as a maintenance submission."
        return EvaluatedPR(pr, comments, skipped=SkipReason(msg))

    lookup = add_comments_and_referenced_build_results(submission, comments, fake_data=fake_data)

    if reason := _skip_reason(
        submission,
        pr.number,
        only_successful_builds=only_successful_builds,
        unreadable_projects=lookup.unreadable_projects,
        any_results=lookup.any_results,
    ):
        return EvaluatedPR(pr, comments, skipped=reason)

    submission["priority"], submission["emu"] = get_gitea_update_data(pr.project, pr.number)

    return EvaluatedPR(pr, comments, submission=submission)


def get_events_by_timeline(token: dict[str, str], repo: str, number: int) -> dict[str, dict[str, Any]]:
    """Fetch and filter events from a PR's timeline.

    Args:
        token (dict[str, str]): security token for Gitea API.
        repo (str): Repository name.
        number (int): PR number.

    Returns:
        dict[str, dict[str, Any]]: Filtered events grouped by user and type.

    """
    log.debug("Getting events in PR#%d", number)
    events = {}
    # reset the timeline every time a pull_push event happens
    for event in reversed(list(iter_gitea_items(f"repos/{repo}/issues/{number}/timeline", token))):
        if event["type"] == "pull_push":
            break

        user_login = event["user"]["login"]
        event_type = event["type"]

        if user_login not in events:
            events[user_login] = {}

        if event_type not in events[user_login]:
            events[user_login][event_type] = event

    return events


def make_submission_from_gitea_pr(
    pr: PullRequest,
    token: dict[str, str],
    *,
    only_successful_builds: bool,
    only_requested_prs: bool,
    fake_data: bool,
) -> EvaluatedPR:
    """Create a dashboard-compatible submission record from a Gitea PR."""
    log.debug("Fetching info for PR %s from Gitea", pr.key)
    try:
        return _build_submission_record(
            pr,
            token,
            only_successful_builds=only_successful_builds,
            only_requested_prs=only_requested_prs,
            fake_data=fake_data,
        )
    except Exception:
        log.exception("Gitea API error: Unable to process PR %s", pr.key)
        return EvaluatedPR(pr)


def get_submissions_from_open_prs(
    open_prs: list[PullRequest],
    token: dict[str, str],
    *,
    only_successful_builds: bool,
    only_requested_prs: bool,
    fake_data: bool,
) -> list[EvaluatedPR]:
    """Convert a list of open Gitea PRs into evaluated PRs."""
    # configure osc to be able to request build info from OBS
    config.load_osc_config()

    with futures.ThreadPoolExecutor(max_workers=config.settings.max_workers) as executor:
        future_sub = [
            executor.submit(
                make_submission_from_gitea_pr,
                pr,
                token,
                only_successful_builds=only_successful_builds,
                only_requested_prs=only_requested_prs,
                fake_data=fake_data,
            )
            for pr in open_prs
        ]
        return [future.result() for future in futures.as_completed(future_sub)]
