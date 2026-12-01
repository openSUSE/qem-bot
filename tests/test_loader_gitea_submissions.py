# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test loader Gitea submissions."""

# ruff: file-ignore[unused-function-argument]
import logging
from typing import Any

import pytest
from lxml import etree  # ty: ignore[unresolved-import]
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
    assert res.skipped is not None
    assert res.skipped.reason == "No openQA channels are configured for this project/branch."
    assert "PR git:owner/repo:123 skipped: No channels found" in caplog.text

    # Skip due to build not acceptable
    caplog.clear()
    mocker.patch("openqabot.loader.gitea.is_build_acceptable_and_log_if_not", return_value=False)

    def mock_add_comments(incident: dict, _comments: list, *, fake_data: bool) -> None:
        incident["channels"] = [1]

    mocker.patch("openqabot.loader.gitea.add_comments_and_referenced_build_results", side_effect=mock_add_comments)
    res = gitea.make_submission_from_gitea_pr(
        pr, {}, only_successful_builds=True, only_requested_prs=False, fake_data=False
    )
    assert res.submission is None
    assert res.skipped is not None
    assert res.skipped.reason == "At least one build is not acceptable or failed."

    # Skip due to no packages
    caplog.clear()
    mocker.patch("openqabot.loader.gitea.is_build_acceptable_and_log_if_not", return_value=True)
    mocker.patch("openqabot.loader.gitea.add_packages_from_files", side_effect=mock_add_packages([]))
    res = gitea.make_submission_from_gitea_pr(
        pr, {}, only_successful_builds=False, only_requested_prs=False, fake_data=False
    )
    assert res.submission is None
    assert res.skipped is not None
    assert res.skipped.reason == "No packages found in this Gitea pull request."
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


def test_update_scminfo_coverage(caplog: pytest.LogCaptureFixture) -> None:
    submission = {"number": 123, "project": "owner/repo"}
    res = etree.fromstring("<root><scminfo></scminfo><scminfo>new</scminfo><scminfo>other</scminfo></root>")
    gitea._update_scminfo(submission, res, "project", "")  # ruff: ignore[private-member-access]
    assert submission["scminfo"] == "new"
    assert "Inconsistent SCM info" in caplog.text

    caplog.clear()
    submission = {"number": 123, "project": "owner/repo", "scminfo_prod": "old"}
    res = etree.fromstring("<root><scminfo>new</scminfo></root>")
    gitea._update_scminfo(submission, res, "project", "prod")  # ruff: ignore[private-member-access]
    assert submission["scminfo_prod"] == "old"
    assert "Inconsistent SCM info" in caplog.text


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


OPENQA_MARKER = "<!-- openqa state=passed -->"
INACTIVE_WARNING = (
    "⚠️ **This submission is inactive on the QEM Dashboard or has validation failures:**\n> No packages found"
)


def _gitea_pr() -> PullRequest:
    pr = PullRequest.from_json({
        "number": 123,
        "state": "open",
        "url": "url",
        "base": {"repo": {"full_name": "owner/repo", "name": "repo"}},
    })
    assert pr is not None
    return pr


@pytest.mark.parametrize(
    ("comments", "dry", "expected_body"),
    [
        pytest.param([], False, None, id="no-comment-is-left-alone"),
        pytest.param(
            [{"id": 1, "body": "<!-- qam state=passed -->\n\nSome comment"}],
            False,
            None,
            id="comment-of-another-bot-is-not-touched",
        ),
        pytest.param([{"id": 1, "body": "Some comment"}], False, None, id="comment-without-marker-is-not-touched"),
        pytest.param(
            [{"id": 1, "body": f"{OPENQA_MARKER}\n\n{INACTIVE_WARNING}\n"}],
            False,
            None,
            id="identical-warning-is-not-patched-again",
        ),
        pytest.param([{"id": 1, "body": f"{OPENQA_MARKER}\n\nSome comment"}], True, None, id="dry-run-patches-nothing"),
        pytest.param(
            [{"id": 1, "body": f"{OPENQA_MARKER}\n\nSome comment"}],
            False,
            f"{OPENQA_MARKER}\n\n{INACTIVE_WARNING}\n\nSome comment",
            id="warning-prepended-before-comment-text",
        ),
        pytest.param(
            [
                {
                    "id": 1,
                    "body": (
                        f"{OPENQA_MARKER}\n\n"
                        "**This submission is inactive on the QEM Dashboard or has validation failures:**\n"
                        "> An older reason\n\nSome comment"
                    ),
                }
            ],
            False,
            f"{OPENQA_MARKER}\n\n{INACTIVE_WARNING}\n\nSome comment",
            id="older-warning-is-replaced",
        ),
        pytest.param(
            [{"id": 1, "body": "<!-- openqa -->"}],
            False,
            f"<!-- openqa -->\n\n{INACTIVE_WARNING}\n",
            id="warning-appended-to-marker-only-comment",
        ),
    ],
)
def test_add_or_update_inactive_warning(
    mocker: MockerFixture,
    comments: list[dict[str, Any]],
    dry: bool,  # noqa: FBT001
    expected_body: str | None,
) -> None:
    pr = _gitea_pr()
    mock_patch = mocker.patch("openqabot.loader.gitea.patch_json")

    gitea._add_or_update_inactive_warning(  # ruff: ignore[private-member-access]
        gitea.SkippedPR(pr, comments, "No packages found"), {"token": "t"}, dry=dry
    )

    if expected_body is None:
        mock_patch.assert_not_called()
        return
    mock_patch.assert_called_once_with(
        f"repos/owner/repo/issues/comments/{comments[0]['id']}", {"token": "t"}, {"body": expected_body}
    )


def test_notify_inactive_prs_only_warns_for_skipped_prs(mocker: MockerFixture) -> None:
    skipped = gitea.SkippedPR(_gitea_pr(), [{"id": 1, "body": f"{OPENQA_MARKER}\n\nSome comment"}], "No packages found")
    mock_warn = mocker.patch("openqabot.loader.gitea._add_or_update_inactive_warning")

    gitea.notify_inactive_prs(
        [gitea.EvaluatedPR(submission={"number": 1}), gitea.EvaluatedPR(skipped=skipped)], {"token": "t"}, dry=False
    )

    mock_warn.assert_called_once_with(skipped, {"token": "t"}, dry=False)
