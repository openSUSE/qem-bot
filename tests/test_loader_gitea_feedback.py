# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test feedback on Gitea PRs that yield no dashboard submission."""

import logging
from typing import Any

import pytest
import requests
from pytest_mock import MockerFixture

from openqabot.loader import gitea, gitea_feedback
from openqabot.types.pullrequest import PullRequest

OPENQA_MARKER = "<!-- openqa state=passed -->"
WARNING_TITLE = "**This pull request is currently not synchronized to the QEM Dashboard:**"
SYNCHRONIZED = gitea_feedback.SYNCHRONIZED_TEXT


def _gitea_pr() -> PullRequest:
    pr = PullRequest.from_json({
        "number": 123,
        "state": "open",
        "url": "url",
        "base": {"repo": {"full_name": "owner/repo", "name": "repo"}},
    })
    assert pr is not None
    return pr


EXCLUDED_REASON = "No review by qam-openqa is requested or active, so the pull request is excluded from the sync."


def _warning(reason: str) -> str:
    return f"⚠️ {WARNING_TITLE}\n> {reason}"


WARNING = _warning("No packages found")


@pytest.mark.parametrize(
    ("comments", "reason", "dry", "expected", "state", "submission"),
    [
        pytest.param(
            [], None, False, None, gitea.SkipState.BLOCKED, True, id="recovered-pr-without-comment-is-left-alone"
        ),
        pytest.param(
            [], "No packages found", True, None, gitea.SkipState.BLOCKED, False, id="dry-run-comments-nothing"
        ),
        pytest.param(
            [],
            "No packages found",
            False,
            None,
            gitea.SkipState.PENDING,
            False,
            id="pending-skip-without-comment-is-left-alone",
        ),
        pytest.param(
            [],
            "No packages found",
            False,
            ("post", "repos/owner/repo/issues/123/comments", f"<!-- openqa -->\n\n{WARNING}\n"),
            gitea.SkipState.BLOCKED,
            False,
            id="skipped-pr-without-comment-is-commented",
        ),
        pytest.param(
            [],
            EXCLUDED_REASON,
            False,
            None,
            gitea.SkipState.EXCLUDED,
            False,
            id="excluded-pr-without-comment-is-not-commented",
        ),
        pytest.param(
            [{"id": 1, "body": "<!-- qam state=passed -->\n\nSome comment"}],
            "No packages found",
            False,
            ("post", "repos/owner/repo/issues/123/comments", f"<!-- openqa -->\n\n{WARNING}\n"),
            gitea.SkipState.BLOCKED,
            False,
            id="comment-of-another-bot-is-not-patched",
        ),
        pytest.param(
            [{"id": 1, "body": "Some comment"}],
            "No packages found",
            False,
            ("post", "repos/owner/repo/issues/123/comments", f"<!-- openqa -->\n\n{WARNING}\n"),
            gitea.SkipState.BLOCKED,
            False,
            id="comment-without-marker-is-not-patched",
        ),
        pytest.param(
            [{"id": 1, "body": f"{OPENQA_MARKER}\n\n{WARNING}\n"}],
            "No packages found",
            False,
            None,
            gitea.SkipState.BLOCKED,
            False,
            id="identical-warning-is-not-patched-again",
        ),
        pytest.param(
            [{"id": 1, "body": f"{OPENQA_MARKER}\n\nSome comment"}],
            None,
            False,
            None,
            gitea.SkipState.BLOCKED,
            True,
            id="recovered-pr-without-warning-is-not-patched",
        ),
        pytest.param(
            [{"id": 1, "body": "<!-- openqa -->"}],
            None,
            False,
            None,
            gitea.SkipState.BLOCKED,
            True,
            id="marker-only-comment-is-not-patched-when-nothing-was-removed",
        ),
        pytest.param(
            [{"id": 1, "body": f"{OPENQA_MARKER}\n\nSome comment"}],
            "No packages found",
            True,
            None,
            gitea.SkipState.BLOCKED,
            False,
            id="dry-run-patches-nothing",
        ),
        pytest.param(
            [{"id": 1, "body": f"{OPENQA_MARKER}\n\nSome comment"}],
            "No packages found",
            False,
            ("patch", "repos/owner/repo/issues/comments/1", f"{OPENQA_MARKER}\n\n{WARNING}\n\nSome comment\n"),
            gitea.SkipState.BLOCKED,
            False,
            id="warning-prepended-before-comment-text",
        ),
        pytest.param(
            [{"id": 1, "body": f"{OPENQA_MARKER}\n\nSome comment"}],
            "No packages found",
            False,
            ("patch", "repos/owner/repo/issues/comments/1", f"{OPENQA_MARKER}\n\n{WARNING}\n\nSome comment\n"),
            gitea.SkipState.PENDING,
            False,
            id="pending-warning-is-added-to-existing-comment",
        ),
        pytest.param(
            [{"id": 1, "body": f"{OPENQA_MARKER}\n\n{WARNING}\n\nSome comment"}],
            None,
            False,
            ("patch", "repos/owner/repo/issues/comments/1", f"{OPENQA_MARKER}\n\nSome comment\n"),
            gitea.SkipState.BLOCKED,
            True,
            id="warning-of-a-recovered-pr-is-removed",
        ),
        pytest.param(
            [{"id": 1, "body": f"<!-- openqa -->\n\n{WARNING}\n"}],
            None,
            False,
            ("patch", "repos/owner/repo/issues/comments/1", f"<!-- openqa -->\n\n{SYNCHRONIZED}\n"),
            gitea.SkipState.BLOCKED,
            True,
            id="warning-only-comment-gets-synchronized-text",
        ),
        pytest.param(
            [{"id": 1, "body": f"<!-- openqa -->\n\n{SYNCHRONIZED}\n"}],
            None,
            False,
            None,
            gitea.SkipState.BLOCKED,
            True,
            id="synchronized-comment-is-left-unchanged",
        ),
        pytest.param(
            [{"id": 1, "body": f"<!-- openqa -->\n\n{SYNCHRONIZED}\n"}],
            EXCLUDED_REASON,
            False,
            ("patch", "repos/owner/repo/issues/comments/1", f"<!-- openqa -->\n\n{_warning(EXCLUDED_REASON)}\n"),
            gitea.SkipState.EXCLUDED,
            False,
            id="synchronized-text-is-replaced-by-an-excluded-warning",
        ),
        pytest.param(
            [{"id": 1, "body": f"<!-- openqa -->\n\n{WARNING}\n"}],
            None,
            False,
            None,
            gitea.SkipState.BLOCKED,
            False,
            id="unevaluated-pr-with-a-warning-is-left-unchanged",
        ),
        pytest.param(
            [{"id": 1, "body": f"{OPENQA_MARKER}\n\nSome comment"}],
            None,
            False,
            None,
            gitea.SkipState.BLOCKED,
            True,
            id="recovered-pr-with-text-and-without-warning-is-not-patched",
        ),
        pytest.param(
            [
                {
                    "id": 1,
                    "body": (
                        f"{OPENQA_MARKER}\n\n"
                        "⚠️ **This pull request is currently not synchronized to the QEM Dashboard:**\n"
                        "> An older reason\n\nSome comment"
                    ),
                }
            ],
            "No packages found",
            False,
            ("patch", "repos/owner/repo/issues/comments/1", f"{OPENQA_MARKER}\n\n{WARNING}\n\nSome comment\n"),
            gitea.SkipState.BLOCKED,
            False,
            id="older-reason-is-replaced",
        ),
        pytest.param(
            [{"id": 1, "body": "<!-- openqa -->"}],
            "No packages found",
            False,
            ("patch", "repos/owner/repo/issues/comments/1", f"<!-- openqa -->\n\n{WARNING}\n"),
            gitea.SkipState.BLOCKED,
            False,
            id="warning-appended-to-marker-only-comment",
        ),
    ],
)
def test_update_skipped_warning(
    mocker: MockerFixture,
    comments: list[dict[str, Any]],
    reason: str | None,
    dry: bool,  # noqa: FBT001
    expected: tuple[str, str, str] | None,
    state: gitea.SkipState,
    submission: bool,  # noqa: FBT001
) -> None:
    mock_patch = mocker.patch("openqabot.loader.gitea_feedback.patch_json")
    mock_post = mocker.patch("openqabot.loader.gitea_feedback.post_json")
    evaluated = gitea.EvaluatedPR(
        _gitea_pr(),
        comments,
        skipped=gitea.SkipReason(reason, state) if reason is not None else None,
        submission={"project": "owner/repo"} if submission else None,
    )

    gitea_feedback._update_skipped_warning(evaluated, {"token": "t"}, dry=dry)  # ruff: ignore[private-member-access]

    mocks = {"patch": mock_patch, "post": mock_post}
    for method, mock in mocks.items():
        if expected and expected[0] == method:
            mock.assert_called_once_with(expected[1], {"token": "t"}, {"body": expected[2]}, best_effort=True)
        else:
            mock.assert_not_called()


def test_update_skipped_warnings_covers_every_evaluated_pr(mocker: MockerFixture) -> None:
    evaluated = [
        gitea.EvaluatedPR(_gitea_pr()),
        gitea.EvaluatedPR(_gitea_pr(), skipped=gitea.SkipReason("No packages found")),
    ]
    mock_update = mocker.patch("openqabot.loader.gitea_feedback._update_skipped_warning")

    gitea_feedback.update_skipped_warnings(evaluated, {"token": "t"}, dry=False)

    assert mock_update.call_args_list == [mocker.call(res, {"token": "t"}, dry=False) for res in evaluated]


def test_update_skipped_warnings_is_best_effort(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="bot.loader.gitea")
    evaluated = [gitea.EvaluatedPR(_gitea_pr()), gitea.EvaluatedPR(_gitea_pr())]
    mocker.patch(
        "openqabot.loader.gitea_feedback._update_skipped_warning",
        side_effect=requests.exceptions.ConnectionError("Gitea is down"),
    )

    gitea_feedback.update_skipped_warnings(evaluated, {"token": "t"}, dry=False)

    assert caplog.text.count("Could not update the comment of PR git:owner/repo:123") == len(evaluated)


@pytest.mark.parametrize(
    ("body", "previous", "expected"),
    [
        pytest.param(
            f"{OPENQA_MARKER}\n\nNew message",
            f"{OPENQA_MARKER}\n\n{WARNING}\n\nOld message",
            f"{OPENQA_MARKER}\n\n{WARNING}\n\nNew message\n",
            id="warning-is-carried-before-the-new-content",
        ),
        pytest.param(
            f"{OPENQA_MARKER}\n\nNew message",
            f"{OPENQA_MARKER}\n\nOld message",
            f"{OPENQA_MARKER}\n\nNew message",
            id="comment-without-warning-is-unchanged",
        ),
        pytest.param(
            f"{OPENQA_MARKER}\n\nNew message",
            "Old message",
            f"{OPENQA_MARKER}\n\nNew message",
            id="previous-without-marker-is-ignored",
        ),
        pytest.param(
            "New message",
            f"{OPENQA_MARKER}\n\n{WARNING}\n\nOld message",
            "New message",
            id="body-without-marker-is-unchanged",
        ),
    ],
)
def test_preserve_warning(body: str, previous: str, expected: str) -> None:
    assert gitea_feedback.preserve_warning(body, previous) == expected
