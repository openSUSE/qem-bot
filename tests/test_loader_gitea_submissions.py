# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test loader Gitea submissions."""

# ruff: file-ignore[unused-function-argument]
import logging
from typing import Any

import pytest
from pytest_mock import MockerFixture

from openqabot.loader import gitea
from openqabot.types.pullrequest import PullRequest


def test_make_submission_from_gitea_pr_dry(mocker: MockerFixture) -> None:
    pr_dict = {
        "number": 124,
        "state": "open",
        "url": "url",
        "base": {"repo": {"full_name": "owner/repo", "name": "repo"}},
    }
    pr = PullRequest.from_json(pr_dict)
    assert pr is not None
    mocker.patch("openqabot.loader.gitea.read_json_file", return_value=[])

    def mock_add_comments(incident: dict, _comments: list, *, fake_data: bool) -> None:
        incident["channels"] = [1]

    mocker.patch("openqabot.loader.gitea.add_comments_and_referenced_build_results", side_effect=mock_add_comments)

    def mock_add_packages(incident: dict, _token: dict, _files: list, *, fake_data: bool) -> None:
        incident["packages"] = ["pkg"]

    mocker.patch("openqabot.loader.gitea.add_packages_from_files", side_effect=mock_add_packages)

    res = gitea.make_submission_from_gitea_pr(
        pr, {}, only_successful_builds=False, only_requested_prs=False, fake_data=True
    )
    assert res.submission is not None


def test_make_submission_from_gitea_pr_skips(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.loader.gitea")
    pr_dict = {
        "number": 123,
        "state": "open",
        "url": "url",
        "base": {"repo": {"full_name": "owner/repo", "name": "repo"}},
    }
    pr = PullRequest.from_json(pr_dict)
    assert pr is not None
    mocker.patch("openqabot.loader.gitea.iter_gitea_items", return_value=[])

    def mock_add_packages(pkgs: list[str]) -> Any:
        return lambda submission, *_, **__: submission.update(packages=pkgs)

    mocker.patch("openqabot.loader.gitea.add_packages_from_files", side_effect=mock_add_packages(["some-package"]))

    # Skip due to no channels
    res = gitea.make_submission_from_gitea_pr(
        pr, {}, only_successful_builds=False, only_requested_prs=False, fake_data=False
    )
    assert res.submission is None
    assert res.skipped == gitea.SkipReason(
        "qem-bot found no published build results for this pull request yet.", transient=True
    )
    assert "PR git:owner/repo:123 skipped: No channels found" in caplog.text

    # Skip due to build not acceptable
    caplog.clear()
    mocker.patch("openqabot.loader.gitea.is_build_acceptable_and_log_if_not", return_value=False)

    def mock_add_comments(incident: dict, _comments: list, *, fake_data: bool) -> None:
        incident["channels"] = [1]
        incident["failed_or_unpublished_packages"] = ["some-package"]

    mocker.patch("openqabot.loader.gitea.add_comments_and_referenced_build_results", side_effect=mock_add_comments)
    res = gitea.make_submission_from_gitea_pr(
        pr, {}, only_successful_builds=True, only_requested_prs=False, fake_data=False
    )
    assert res.submission is None
    assert res.skipped is not None
    assert res.skipped.reason == "At least one package of this submission is not built and published successfully."

    # Skip due to no packages
    caplog.clear()
    mocker.patch("openqabot.loader.gitea.is_build_acceptable_and_log_if_not", return_value=True)
    mocker.patch("openqabot.loader.gitea.add_packages_from_files", side_effect=mock_add_packages([]))
    res = gitea.make_submission_from_gitea_pr(
        pr, {}, only_successful_builds=False, only_requested_prs=False, fake_data=False
    )
    assert res.submission is None
    assert res.skipped is not None
    assert res.skipped.reason == (
        "No patchinfo found in this pull request, so it is not treated as a maintenance submission."
    )
    assert "PR git:owner/repo:123 skipped: No packages found" in caplog.text


def test_make_submission_from_gitea_pr_dry_other_number_passes(mocker: MockerFixture) -> None:
    pr_dict = {
        "number": 999,
        "state": "open",
        "url": "url",
        "base": {"repo": {"full_name": "owner/repo", "name": "repo"}},
    }
    pr = PullRequest.from_json(pr_dict)
    assert pr is not None
    mocker.patch("openqabot.loader.gitea.iter_gitea_items", return_value=[])
    mocker.patch("openqabot.loader.gitea.add_reviews", return_value=1)

    def mock_add_chan(inc: dict, *_: Any, **__: Any) -> None:
        inc["channels"].append("chan")

    mocker.patch("openqabot.loader.gitea.add_comments_and_referenced_build_results", side_effect=mock_add_chan)

    def mock_add_pkg(inc: dict, *_: Any, **__: Any) -> None:
        inc["packages"].append("pkg")

    mocker.patch("openqabot.loader.gitea.add_packages_from_files", side_effect=mock_add_pkg)

    res = gitea.make_submission_from_gitea_pr(
        pr, {}, only_successful_builds=False, only_requested_prs=False, fake_data=True
    )
    assert res.submission is not None
    assert res.submission["number"] == 999


def test_make_submission_from_gitea_pr_no_reviews(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.loader.gitea")
    pr_dict = {
        "number": 123,
        "state": "open",
        "url": "url",
        "base": {"repo": {"full_name": "owner/repo", "name": "repo"}},
    }
    pr = PullRequest.from_json(pr_dict)
    assert pr is not None
    mocker.patch("openqabot.loader.gitea.iter_gitea_items", return_value=[])
    mocker.patch("openqabot.loader.gitea.add_reviews", return_value=0)
    res = gitea.make_submission_from_gitea_pr(
        pr, {}, only_successful_builds=False, only_requested_prs=True, fake_data=False
    )
    assert res.submission is None
    assert res.skipped is None
    assert "PR git:owner/repo:123 skipped: No reviews by" in caplog.text


def test_make_submission_from_gitea_pr_no_qe_label(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.loader.gitea")
    pr_dict = {
        "number": 123,
        "state": "open",
        "url": "url",
        "labels": [{"name": "NO_QE"}],
        "base": {"repo": {"full_name": "owner/repo", "name": "repo"}},
    }
    pr = PullRequest.from_json(pr_dict)
    assert pr is not None
    mock_fetch = mocker.patch("openqabot.loader.gitea._fetch_details")
    res = gitea.make_submission_from_gitea_pr(
        pr, {}, only_successful_builds=False, only_requested_prs=False, fake_data=False
    )
    assert res.submission is None
    assert res.skipped is None
    mock_fetch.assert_not_called()
    assert "PR git:owner/repo:123 skipped: Labeled NO_QE" in caplog.text


def test_is_review_requested_by_explicit_users() -> None:
    review = {"user": {"login": "user1"}}
    assert gitea.is_review_requested_by(review, users=("user1",))
    assert not gitea.is_review_requested_by(review, users=("user2",))


def test_add_reviews_coverage(mocker: MockerFixture) -> None:
    submission: dict[str, Any] = {}
    reviews = [
        {"dismissed": True, "state": "APPROVED"},
        {"dismissed": False, "state": "PENDING", "user": {"login": "qam-bot"}},
        {"dismissed": False, "state": "APPROVED", "user": {"login": "other"}},
        {"dismissed": False, "state": "REQUEST_REVIEW", "user": {"login": "other"}},
        {"dismissed": False, "state": "COMMENT", "user": {"login": "other"}},
    ]

    def mock_is_req(r: dict[str, Any], users: Any = None) -> bool:
        return r.get("user", {}).get("login") == "qam-bot"

    mocker.patch("openqabot.loader.gitea.is_review_requested_by", side_effect=mock_is_req)

    count = gitea.add_reviews(submission, reviews)
    assert count == 1
    assert submission["inReview"] is True


@pytest.mark.parametrize(
    ("state", "stale", "exp_approved", "exp_in_review_qam"),
    [
        pytest.param("APPROVED", False, True, False, id="fresh-approval-is-approved"),
        pytest.param("APPROVED", True, False, True, id="stale-approval-needs-rereview"),
        pytest.param("REQUEST_REVIEW", True, False, True, id="stale-request-still-pending"),
    ],
)
def test_add_reviews_stale_reapproval(
    mocker: MockerFixture,
    state: str,
    stale: bool,  # noqa: FBT001
    exp_approved: bool,  # noqa: FBT001
    exp_in_review_qam: bool,  # noqa: FBT001
) -> None:
    """A stale QAM approval (poo#202953) must trigger re-review, not stay approved."""
    mocker.patch("openqabot.loader.gitea.is_review_requested_by", return_value=True)
    submission: dict[str, Any] = {}
    reviews = [{"dismissed": False, "stale": stale, "state": state}]
    assert gitea.add_reviews(submission, reviews) == 1
    assert submission["approved"] is exp_approved
    assert submission["inReviewQAM"] is exp_in_review_qam


def test_make_submission_from_gitea_pr_no_packages(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.loader.gitea")
    pr_dict = {
        "number": 123,
        "state": "open",
        "url": "url",
        "base": {"repo": {"full_name": "owner/repo", "name": "repo"}},
    }
    pr = PullRequest.from_json(pr_dict)
    assert pr is not None
    # Mocking _fetch_details to return empty lists for reviews, comments, and files
    mocker.patch("openqabot.loader.gitea._fetch_details", return_value=([], [], []))

    res = gitea.make_submission_from_gitea_pr(
        pr, {}, only_successful_builds=False, only_requested_prs=False, fake_data=False
    )
    assert res.submission is None
    assert "PR git:owner/repo:123 skipped: No packages found" in caplog.text


def test_make_submission_from_gitea_pr_exception(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    """Cover the exception block in make_submission_from_gitea_pr."""
    caplog.set_level(logging.ERROR, logger="bot.loader.gitea")
    pr_dict = {
        "number": 123,
        "state": "open",
        "url": "url",
        "base": {"repo": {"full_name": "owner/repo", "name": "repo"}},
    }
    pr = PullRequest.from_json(pr_dict)
    assert pr is not None
    mocker.patch("openqabot.loader.gitea._fetch_details", side_effect=Exception("API failure"))

    res = gitea.make_submission_from_gitea_pr(
        pr, {}, only_successful_builds=False, only_requested_prs=False, fake_data=False
    )
    assert res.submission is None
    assert "Gitea API error: Unable to process PR git:owner/repo:123" in caplog.text


@pytest.mark.parametrize(
    ("sha", "expected_scminfo", "_desc"),
    [
        ("abc1234", "abc1234", "populates scminfo with commit_sha"),
        ("unknown", "", "uses empty string when commit_sha is unknown"),
        ("", "", "uses empty string when commit_sha is empty"),
    ],
)
def test_init_submission_dict_scminfo(sha: str, expected_scminfo: str, _desc: str) -> None:
    pr = PullRequest(
        number=123,
        state="open",
        project="owner/repo",
        branch="main",
        url="http://url",
        commit_sha=sha,
        raw_labels=[],
    )
    submission = gitea._init_submission_dict(pr)  # ruff: ignore[private-member-access]
    assert submission["scminfo"] == expected_scminfo


@pytest.mark.parametrize(
    ("channels", "builds_acceptable", "failed_packages", "only_successful_builds", "expected", "transient"),
    [
        pytest.param(
            [],
            True,
            [],
            False,
            "qem-bot found no published build results for this pull request yet.",
            True,
            id="no-build-results-yet",
        ),
        pytest.param([1], True, [], False, None, False, id="failures-allowed"),
        pytest.param([1], True, [], True, None, False, id="builds-acceptable"),
        pytest.param(
            [1],
            False,
            ["some-package"],
            True,
            "At least one package of this submission is not built and published successfully.",
            False,
            id="failed-or-unpublished-package",
        ),
        pytest.param(
            [],
            False,
            ["some-package"],
            True,
            "At least one package of this submission is not built and published successfully.",
            False,
            id="failed-package-without-resolvable-channel",
        ),
        pytest.param(
            [],
            False,
            ["some-package"],
            False,
            "qem-bot found no published build results for this pull request yet.",
            True,
            id="tolerated-failure-without-resolvable-channel-stays-transient",
        ),
        pytest.param(
            [1],
            False,
            [],
            True,
            "No package of this submission is built and published yet.",
            True,
            id="nothing-built-yet",
        ),
    ],
)
def test_skip_reason(
    mocker: MockerFixture,
    channels: list[Any],
    builds_acceptable: bool,  # noqa: FBT001
    failed_packages: list[str],
    only_successful_builds: bool,  # noqa: FBT001
    expected: str | None,
    transient: bool,  # noqa: FBT001
) -> None:
    mocker.patch("openqabot.loader.gitea.is_build_acceptable_and_log_if_not", return_value=builds_acceptable)
    submission = {"project": "owner/repo", "channels": channels, "failed_or_unpublished_packages": failed_packages}

    expected_reason = gitea.SkipReason(expected, transient) if expected is not None else None

    assert (
        gitea._skip_reason(submission, 123, only_successful_builds=only_successful_builds)  # ruff: ignore[private-member-access]
        == expected_reason
    )
