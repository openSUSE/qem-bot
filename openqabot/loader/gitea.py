# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Gitea loader."""

from __future__ import annotations

import json
import re
import sys
import urllib.error
from collections import Counter
from concurrent import futures
from dataclasses import dataclass, field
from functools import lru_cache
from http import HTTPStatus
from logging import getLogger
from typing import TYPE_CHECKING, Any, cast

import osc.conf
import osc.core
import osc.util.xml
import requests
from lxml import etree  # ty: ignore[unresolved-import]
from osc.connection import http_GET
from osc.core import MultibuildFlavorResolver

from openqabot import config
from openqabot.loader.fixtures import read_utf8, read_xml
from openqabot.loader.parentbuild import filter_archs_by_parent_results
from openqabot.loader.productcompose import ARCHS, get_productcompose_packages_per_arch, safe_fake_project
from openqabot.loader.smelt import get_gitea_update_data
from openqabot.osclib.comments import COMMENT_MARKER_REGEX
from openqabot.types.pullrequest import NO_QE_LABEL, PullRequest
from openqabot.types.submission_key import SubmissionKey
from openqabot.types.types import ChannelType, get_channel_type
from openqabot.utils import retry10_gitea as retried_requests

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from openqabot.types.types import Repos

JsonType = dict[str, Any] | list[Any]

log = getLogger("bot.loader.gitea")

INACTIVE_WARNING_TITLE = "**This submission is inactive on the QEM Dashboard or has validation failures:**"
# Only this sentence identifies our own warning; the emoji and any spacing may change.
INACTIVE_WARNING_REGEX = re.compile(rf"^\W*{re.escape(INACTIVE_WARNING_TITLE)}\s*\n> [^\n]*\s*\n?")


@dataclass(frozen=True)
class SkippedPR:
    """A Gitea PR that yields no submission, with the comments fetched for it and the reason."""

    pr: PullRequest
    comments: list[Any]
    reason: str


@dataclass(frozen=True)
class EvaluatedPR:
    """The result of evaluating a Gitea PR: either a dashboard submission or why it was skipped."""

    submission: dict[str, Any] | None = None
    skipped: SkippedPR | None = None


@dataclass
class BuildResults:
    """Results of a build."""

    projects: set[str] = field(default_factory=set)
    successful: set[str] = field(default_factory=set)
    unpublished: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)
    unavailable: set[str] = field(default_factory=set)


PROJECT_PRODUCT_REGEX = re.compile(r".*:PullRequest:\d+:(.*)")
SCMSYNC_REGEX = re.compile(r".*/products/(.*)#([\d\.]{2,6})$")
VERSION_EXTRACT_REGEX = re.compile(r"[.\d]+")
VERSION_TOKEN_REGEX = re.compile(r"\d+(?:\.\d+)*")
OBS_PROJECT_SHOW_REGEX = re.compile(r".*/project/show/([^/\s\?\#\)]+)")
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


def _request_json(method: str, query: str, token: dict[str, str], post_data: JsonType, host: str | None = None) -> None:
    """Send a JSON request to Gitea API."""
    host = host or config.settings.gitea_url
    url = f"{host}/api/v1/{query}"
    res = getattr(retried_requests, method.lower())(
        url, verify=not config.settings.insecure, headers=token, json=post_data
    )
    check_response(res)
    if not res.ok:
        log.error("Gitea API error: %s to %s failed: %s", method.upper(), url, res.text)


def post_json(query: str, token: dict[str, str], post_data: JsonType, host: str | None = None) -> None:
    """Post JSON data to Gitea API."""
    _request_json("POST", query, token, post_data, host)


def patch_json(query: str, token: dict[str, str], post_data: JsonType, host: str | None = None) -> None:
    """Patch JSON data in Gitea API."""
    _request_json("PATCH", query, token, post_data, host)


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


def get_product_name(obs_project: str) -> str:
    """Extract product name from an OBS project name."""
    product_match = PROJECT_PRODUCT_REGEX.search(obs_project)
    return product_match.group(1) if product_match else ""


def get_product_name_and_version_from_scmsync(scmsync_url: str) -> tuple[str, str]:
    """Extract product name and version from an scmsync URL."""
    m = SCMSYNC_REGEX.search(scmsync_url)
    return (m.group(1), m.group(2)) if m else ("", "")


def _split_repo_dir_name(name: str) -> tuple[str, str]:
    """Split a repository directory name such as `SLES-SAP-16.1-ppc64le` into product and arch."""
    name = name.rstrip("/")
    for suffix in ("-Debug", "-Source"):
        name = name.removesuffix(suffix)
    parts = name.split("-")
    version_index = next((index for index, part in enumerate(parts) if VERSION_TOKEN_REGEX.fullmatch(part)), None)
    return ("-".join(parts[:version_index]), parts[-1]) if version_index else ("", "")


@lru_cache(maxsize=2048)
def published_products(obs_project: str, arch: str) -> frozenset[str]:
    """Return the products that an OBS project publishes for one architecture.

    An empty result also means that the listing could not be read, so callers keep their defaults.
    """
    repository = config.settings.obs_repo_type or "product"
    url = f"{config.settings.obs_download_url}/{obs_project.replace(':', ':/')}/{repository}/repo/"
    try:
        response = retried_requests.get(url, params={"jsontable": 1})
        response.raise_for_status()
        names = [entry["name"] for entry in response.json()["data"]]
    except (KeyError, TypeError, ValueError, requests.exceptions.RequestException) as e:
        log.debug("Could not read the published products of %s: %s", obs_project, e)
        return frozenset()
    return frozenset(
        product for product, entry_arch in map(_split_repo_dir_name, names) if product and entry_arch == arch
    )


def product_names_for_channel(repo: Repos, product_repo: list[str] | str | None) -> list[str]:
    """Return the products whose repos a job reads from a channel's subproject.

    A configured `product_repo` list applies only to subprojects that publish the channel's own
    product, e.g. the `SLES` subproject serves `SLES`, `SLES-HA` and `SLES-SAP` while the
    `SLES-NVIDIA` subproject publishes only `SLES-NVIDIA`. Other channels read the product their
    subproject publishes, without a version embedded in the subproject name, e.g. `SL-Micro` for
    `SL-Micro-6.1`. The previous names stay when the listing is unreadable.
    """
    configured = [product_repo] if isinstance(product_repo, str) else list(product_repo or [])
    own = get_product_name(repo.version) if get_channel_type(repo.product) == ChannelType.SLFO else ""
    if not own or own in configured:
        return configured or [own]
    if not (published := published_products(f"{repo.product}:{repo.version}", repo.arch)):
        return configured or [own]
    if applicable := [product for product in configured if product in published]:
        return applicable
    if own in published:
        return [own]
    if prefix := max((product for product in published if own.startswith(f"{product}-")), key=len, default=""):
        log.debug("Channel %s publishes product %s, not %s", repo.version, prefix, own)
        return [prefix]
    log.debug("Channel %s publishes %s instead of the configured %s", repo.version, sorted(published), configured)
    return [own]


def compute_repo_url_for_job_setting(
    base: str,
    repo: Repos,
    product_repo: list[str] | str | None,
    product_version: str | None,
) -> str:
    """Construct repository URLs for openQA job settings."""
    p_ver = product_version or repo.product_version
    repo_with_opts = repo._replace(product_version=p_ver)
    product_names = product_names_for_channel(repo, product_repo)
    return ",".join(repo_with_opts.compute_url(base, p, path="", project="SLFO") for p in product_names)


def _fetch_all_prs(repo: str, token: dict[str, str]) -> list[PullRequest]:
    try:
        return [
            pr
            for pr_json in iter_gitea_items(f"repos/{repo}/pulls?state=open", token)
            if (pr := PullRequest.from_json(pr_json)) is not None
        ]
    except (requests.exceptions.RequestException, json.JSONDecodeError):
        log.exception("Gitea API error: Could not fetch open PRs from %s", repo)
    return []


def get_open_prs(token: dict[str, str], repo: str, *, number: int | None) -> list[PullRequest]:
    """Fetch open PRs from a Gitea repository."""
    log.debug("Fetching open PRs from '%s'", repo)
    if number is None:
        return _fetch_all_prs(repo, token)
    return _get_single_pr(token, repo, number)


def _get_single_pr(token: dict[str, str], project: str, number: int) -> list[PullRequest]:
    try:
        # https://docs.gitea.com/api/1.25/#tag/repository/operation/repolistPullRequests
        if pr := PullRequest.from_json(cast("dict[str, Any]", get_json(f"repos/{project}/pulls/{number}", token))):
            return [pr]
    except (requests.exceptions.RequestException, json.JSONDecodeError) as ex:
        log.error("PR %s ignored: %s", SubmissionKey.gitea(project, number), ex, exc_info=True)  # ruff: ignore[logging-exc-info]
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


def review_pr(  # ruff: ignore[too-many-arguments]
    token: dict[str, str],
    repo_name: str,
    pr_number: int,
    msg: str,
    commit_id: str,
    *,
    approve: bool = True,
) -> None:
    """Post a review or comment on a Gitea PR."""
    bot_user = config.settings.git_review_bot_user
    if not bot_user:
        error_msg = "git_review_bot_user is required to post a review or comment"
        raise ValueError(error_msg)
    review_url = comments_url(repo_name, pr_number)
    review_cmd, commit_str = _approval_identifiers(bot_user, commit_id, approve=approve)
    review_data = {"body": f"{review_cmd}\n{msg}\n{commit_str}"}
    post_json(review_url, token, review_data)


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
    """Approve a PR on Gitea using its repository name and commit ID."""
    try:
        if _is_already_approved(token, repo_name, pr_number, commit_id):
            return True
        log.info("PR %s approved for commit %s", pr_number, commit_id)
        review_pr(token, repo_name, pr_number, msg, commit_id, approve=True)
    except Exception:
        log.exception("Gitea API error: Failed to approve PR %s", pr_number)
        return False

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


def _extract_version(name: str) -> str:
    """Extract the first version token from a repo directory name, including one embedded in the product name."""
    return next((part for part in name.rstrip("/").split("-") if VERSION_TOKEN_REGEX.fullmatch(part)), "")


@lru_cache(maxsize=512)
def get_product_version_from_repo_listing(project: str, product_name: str, repository: str) -> str:
    """Determine the product version by inspecting an OBS repository listing."""
    project_path = project.replace(":", ":/")
    url = f"{config.settings.obs_download_url}/{project_path}/{repository}/repo/"
    start = f"{product_name}-"
    try:
        r = retried_requests.get(url, params={"jsontable": 1})
        r.raise_for_status()
        data = r.json()["data"]
    except requests.exceptions.HTTPError as e:
        message = f"Repo ignored: Could not query repository '{repository}' ({product_name}->{project}): {e}"
        if e.response is not None and e.response.status_code == HTTPStatus.NOT_FOUND:
            log.info(message)
        else:
            log.warning(message)
        return ""
    # Catching both because requests' JSONDecodeError might not inherit from json's
    except (json.JSONDecodeError, requests.exceptions.JSONDecodeError) as e:
        log.info("Invalid JSON document at '%s', ignoring: %s", url, e)
        return ""
    except requests.exceptions.RequestException as e:
        log.warning("Product version unresolved: Could not read from '%s': %s", url, e)
        return ""
    versions = (_extract_version(entry["name"]) for entry in data if entry["name"].startswith(start))
    return next(filter(None, versions), "")


def _get_product_version(res: etree._Element, project: str, product_name: str) -> str:
    """Extract product version from scmsync element or repository listing."""
    # read product version from scmsync element if possible, e.g. 15.99
    scmsync_versions = (get_product_name_and_version_from_scmsync(e.text)[1] for e in res.findall("scmsync") if e.text)
    if product_version := next(filter(None, scmsync_versions), ""):
        return product_version

    # read product version from directory listing if the project is for a concrete product
    if product_name and config.settings.is_obs_product_enabled(product_name):
        return get_product_version_from_repo_listing(project, product_name, res.get("repository"))
    return ""


def add_channel_for_build_result(
    project: str,
    arch: str,
    product_name: str,
    res: etree._Element,
    projects: set[str],
) -> str:
    """Construct a channel string for a build result and add it to the project set."""
    channel = f"{project}:{arch}"
    if arch == "local":
        return channel

    product_version = _get_product_version(res, project, product_name)

    # append product version to channel if known; otherwise skip channel if this is for a concrete product
    if product_version:
        channel = f"{channel}#{product_version}"
    elif product_name:
        log.debug("Channel skipped: Product version for build result %s:%s could not be determined", project, arch)
        return channel

    projects.add(channel)
    return channel


def _update_scminfo(submission: dict[str, Any], res: etree._Element, project: str, product: str) -> None:
    """Update SCM info in the submission dict."""
    scm_key = f"scminfo_{product}" if product else "scminfo"
    for e in res.findall("scminfo"):
        found = e.text
        if found:
            existing = submission.get(scm_key)
            if existing and found != existing:
                msg = "PR %s: Inconsistent SCM info for project %s: found '%s' vs '%s'"
                log.warning(msg, SubmissionKey.from_submission_dict(submission), project, found, existing)
                continue
            submission[scm_key] = found


def _update_build_statuses(res: etree._Element, results: BuildResults) -> None:
    """Update successful and failed packages based on build status."""
    statuses = res.findall("status")
    results.successful.update(s.get("package") for s in statuses if s.get("code") == "succeeded")
    results.failed.update(s.get("package") for s in statuses if s.get("code") not in {"excluded", "succeeded"})


def add_build_result(
    submission: dict[str, Any],
    res: etree._Element,
    results: BuildResults,
) -> None:
    """Process a single build result and update submission and results."""
    project = res.get("project")
    product = get_product_name(project)

    _update_scminfo(submission, res, project, product)

    channel = add_channel_for_build_result(project, res.get("arch"), product, res, results.projects)

    if not config.settings.is_obs_product_enabled(product):
        return

    if res.get("state") != "published":
        results.unpublished.add(channel)
        return

    _update_build_statuses(res, results)


def get_multibuild_data(obs_project: str) -> str:
    """Fetch multibuild configuration data for an OBS project."""
    r = MultibuildFlavorResolver(config.settings.obs_url, obs_project, "000productcompose")
    return cast("str", r.get_multibuild_data())


def _supported_packages(packages_per_arch: dict[str, frozenset[str]]) -> set[str]:
    """Return every package the productcompose lists for at least one architecture."""
    return set().union(*packages_per_arch.values())


def _filter_archs_by_packages(
    relevant_archs: set[str],
    packages: list[str],
    packages_per_arch: dict[str, frozenset[str]],
    known_pkgs: set[str],
    obs_project: str,
) -> set[str]:
    relevant_packages = frozenset(packages) & known_pkgs
    supported = {arch for arch in relevant_archs if relevant_packages <= packages_per_arch.get(arch, frozenset())}
    if not supported:
        log.warning(
            "No arch for %s supports all PR packages %s, keeping %s unfiltered",
            obs_project,
            sorted(relevant_packages),
            sorted(relevant_archs),
        )
        return relevant_archs
    if dropped := relevant_archs - supported:
        log.info(
            "Skipping archs %s for %s: packages %s are listed for other architectures",
            sorted(dropped),
            obs_project,
            sorted(relevant_packages),
        )
    return supported


def _load_multibuild_data(obs_project: str, *, fake_data: bool) -> str | None:
    if not safe_fake_project(obs_project, fake_data=fake_data):
        return None
    try:
        return read_utf8(f"_multibuild-124-{obs_project}.xml") if fake_data else get_multibuild_data(obs_project)
    except OSError as e:
        log.warning("Could not determine relevant architectures for %s: %s", obs_project, e)
        return None


def determine_relevant_archs(
    obs_project: str,
    *,
    packages: list[str] | None = None,
    fake_data: bool,
) -> set[str] | None:
    """Determine the relevant architectures of an OBS project from its multibuild flavors and productcompose.

    The `_multibuild` file of `000productcompose` is read and every architecture from `ARCHS` that
    a flavor name ends with is considered relevant.

    Build results may list archs (e.g. `local` or `ppc64le`) as published even though no repos exist
    for them. Considering those would cause problems later on (e.g. when computing the repohash), so
    only the archs found in the flavors are kept.

    When `packages` are given, an architecture is dropped if the productcompose lists one of them for
    another architecture only. When no remaining architecture supports every package, e.g. because a
    PR touches packages of different architectures, all architectures are kept instead of none.

    Packages that the productcompose does not list under any architecture, e.g. source packages like
    `kernel-livepatch-SLE16_Update_0` that only exist as built binaries, are checked against the build
    results of the parent PR project instead: an architecture is dropped when the parent excludes all
    of them there. Without productcompose data every package is checked there.

    Returns:
        The set of relevant architectures, or None if the multibuild data could not be retrieved.

    """
    if (multibuild_data := _load_multibuild_data(obs_project, fake_data=fake_data)) is None:
        return None
    flavors = MultibuildFlavorResolver.parse_multibuild_data(multibuild_data)
    relevant_archs = {arch for flavor in flavors for arch in ARCHS if flavor.endswith(arch)}
    unknown_packages = packages or []
    if packages and (packages_per_arch := get_productcompose_packages_per_arch(obs_project, fake_data=fake_data)):
        known_packages = _supported_packages(packages_per_arch)
        relevant_archs = _filter_archs_by_packages(
            relevant_archs, packages, packages_per_arch, known_packages, obs_project
        )
        unknown_packages = [pkg for pkg in packages if pkg not in known_packages]
    relevant_archs = filter_archs_by_parent_results(relevant_archs, unknown_packages, obs_project, fake_data=fake_data)
    log.debug("Relevant archs for %s: %s", obs_project, sorted(relevant_archs))
    return relevant_archs


def is_build_result_relevant(res: etree._Element, relevant_archs: set[str] | None) -> bool:
    """Check if a build result is relevant for the current product and architecture."""
    if config.settings.obs_repo_type and res.get("repository") != config.settings.obs_repo_type:
        log.debug(
            "Build result %s ignored. Expected obs_repo_type='%s' does not match with actual '%s' from repo",
            res.get("project"),
            config.settings.obs_repo_type,
            res.get("repository"),
        )
        return False
    arch = res.get("arch")
    return arch == "local" or relevant_archs is None or arch in relevant_archs


def _get_project_results(obs_project: str, *, fake_data: bool, results: BuildResults) -> list[etree._Element]:
    """Fetch build results for an OBS project."""
    build_info_url = osc.core.makeurl(config.settings.obs_url, ["build", obs_project, "_result"])
    if fake_data:
        return read_xml("build-results-124-" + obs_project).getroot().findall("result")
    try:
        return osc.util.xml.xml_parse(http_GET(build_info_url)).getroot().findall("result")
    except urllib.error.HTTPError:
        results.unavailable.add(obs_project)
        log.info("Build results for project %s unreadable, skipping: %s", obs_project, build_info_url)
        return []


def _process_obs_url(
    url: str,
    submission: dict[str, Any],
    *,
    fake_data: bool,
    results: BuildResults,
) -> None:
    """Process an OBS URL and update submission build results."""
    if not (project_match := OBS_PROJECT_SHOW_REGEX.search(url)):
        return
    obs_project = project_match.group(1)
    log.debug("Checking OBS project %s", obs_project)
    relevant_archs = determine_relevant_archs(obs_project, packages=submission["packages"], fake_data=fake_data)

    for res in _get_project_results(obs_project, fake_data=fake_data, results=results):
        if is_build_result_relevant(res, relevant_archs):
            add_build_result(submission, res, results)


def add_build_results(submission: dict[str, Any], obs_urls: list[str], *, fake_data: bool) -> None:
    """Aggregate build results from multiple OBS URLs into a submission."""
    results = BuildResults()

    for url in obs_urls:
        _process_obs_url(url, submission, fake_data=fake_data, results=results)

    if results.unpublished:
        log.info(
            "PR %s: Some repos not published yet: %s",
            SubmissionKey.from_submission_dict(submission),
            ", ".join(results.unpublished),
        )
    if results.failed:
        log.info(
            "PR %s: Some packages failed: %s", SubmissionKey.from_submission_dict(submission), ", ".join(results.failed)
        )

    submission.update({
        "failed_or_unpublished_packages": sorted(results.failed | results.unpublished | results.unavailable),
        "successful_packages": sorted(results.successful),
    })

    channels = submission.setdefault("channels", [])
    channels.extend(result for result in sorted(results.projects) if result not in channels)

    if not submission.get("scminfo") and (
        len(config.settings.obs_products_set),
        "all" in config.settings.obs_products_set,
    ) == (1, False):
        submission["scminfo"] = submission.get("scminfo_" + next(iter(config.settings.obs_products_set)), "")


def add_comments_and_referenced_build_results(
    submission: dict[str, Any],
    comments: list[Any],
    *,
    fake_data: bool,
) -> None:
    """Find and process build result URLs from bot comments on a PR."""
    bot_comments = [
        comment for comment in comments if comment["user"]["username"] == config.settings.git_obs_staging_bot_user
    ]
    if not bot_comments:
        return

    obs_urls = {url for comment in bot_comments for url in URL_FINDALL_REGEX.findall(comment["body"])}

    if obs_urls:
        add_build_results(submission, sorted(obs_urls), fake_data=fake_data)
    else:
        log.warning(
            "PR %s: No OBS URLs found in comments from %s",
            SubmissionKey.from_submission_dict(submission),
            config.settings.git_obs_staging_bot_user,
        )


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


def is_build_acceptable_and_log_if_not(submission: dict[str, Any], number: int) -> bool:
    """Check if all packages in a submission have been built and published successfully."""
    key = SubmissionKey.gitea(submission["project"], number)
    failed_or_unpublished_packages = len(submission["failed_or_unpublished_packages"])
    if failed_or_unpublished_packages > 0:
        log.info("Skipping PR %s: Not all packages succeeded or published", key)
        return False
    if len(submission["successful_packages"]) < 1:
        info = "Skipping PR %s: No packages have been built/published (there are %i failed/unpublished packages)"
        log.info(info, key, failed_or_unpublished_packages)
        return False
    return True


def _fetch_details(
    project: str, number: int, token: dict[str, str], *, fake_data: bool
) -> tuple[list[Any], list[Any], list[Any]]:
    if fake_data:
        if number == 124:  # ruff: ignore[magic-value-comparison]
            return (
                read_json_file_list("reviews-124"),
                read_json_file_list("comments-124"),
                read_json_file_list("files-124"),
            )
        return [], [], []
    return (
        list(iter_gitea_items(reviews_url(project, number), token)),
        list(iter_gitea_items(comments_url(project, number), token)),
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


def _validate_submission(
    submission: dict[str, Any],
    number: int,
    *,
    only_successful_builds: bool,
) -> bool:
    """Validate if the submission has channels, acceptable builds, and packages."""
    if not submission["channels"]:
        log.info(
            "PR %s skipped: No channels found (check OBS_REPO_TYPE, currently '%s')",
            SubmissionKey.gitea(submission["project"], number),
            config.settings.obs_repo_type,
        )
        return False
    return not (only_successful_builds and not is_build_acceptable_and_log_if_not(submission, number))


def _replace_inactive_warning(body: str, marker_end: int, reason: str) -> str:
    """Return a comment body whose leading inactivity warning carries the given reason."""
    remainder = INACTIVE_WARNING_REGEX.sub("", body[marker_end:]).strip()
    warning = f"⚠️ {INACTIVE_WARNING_TITLE}\n> {reason}"
    return f"{body[:marker_end]}\n\n{warning}\n" + (f"\n{remainder}" if remainder else "")


def _add_or_update_inactive_warning(skipped: SkippedPR, token: dict[str, str], *, dry: bool) -> None:
    """Prepend our inactivity warning to the existing openQA comment of a skipped PR, if any."""
    matches = (
        (c, m)
        for c in skipped.comments
        if (m := COMMENT_MARKER_REGEX.match(c.get("body", ""))) and m.group("bot").lower() == "openqa"
    )
    if not (target := next(matches, None)):
        return

    comment, marker = target
    body = comment["body"]
    new_body = _replace_inactive_warning(body, marker.end(), skipped.reason)
    if new_body == body:
        return

    if dry:
        log.info("Dry run: Would update comment %s of PR %s with: %s", comment["id"], skipped.pr.key, skipped.reason)
        return

    log.info("Updating comment %s of PR %s with: %s", comment["id"], skipped.pr.key, skipped.reason)
    patch_json(comment_url(skipped.pr.project, comment["id"]), token, {"body": new_body})


def notify_inactive_prs(evaluated: Sequence[EvaluatedPR], token: dict[str, str], *, dry: bool) -> None:
    """Update Gitea comments of all skipped PRs sequentially, on the main thread."""
    for skipped in (res.skipped for res in evaluated if res.skipped):
        _add_or_update_inactive_warning(skipped, token, dry=dry)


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
        return EvaluatedPR()

    submission = _init_submission_dict(pr)
    reviews, comments, files = _fetch_details(pr.project, pr.number, token, fake_data=fake_data)

    if add_reviews(submission, reviews) < 1 and only_requested_prs:
        log.info("PR %s skipped: No reviews by %s", pr.key, config.settings.obs_group)
        return EvaluatedPR()

    add_packages_from_files(submission, token, files, fake_data=fake_data)

    if not submission["packages"]:
        log.info("PR %s skipped: No packages found", pr.key)
        return EvaluatedPR(skipped=SkippedPR(pr, comments, "No packages found in this Gitea pull request."))

    add_comments_and_referenced_build_results(submission, comments, fake_data=fake_data)

    if not _validate_submission(submission, pr.number, only_successful_builds=only_successful_builds):
        reason = (
            "At least one build is not acceptable or failed."
            if submission["channels"] and only_successful_builds
            else "No openQA channels are configured for this project/branch."
        )
        return EvaluatedPR(skipped=SkippedPR(pr, comments, reason))

    submission["priority"], submission["emu"] = get_gitea_update_data(pr.project, pr.number)

    return EvaluatedPR(submission=submission)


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
        return EvaluatedPR()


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
    osc.conf.get_config(override_apiurl=config.settings.obs_url)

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
