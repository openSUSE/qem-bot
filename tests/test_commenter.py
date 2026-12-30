# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test commenter."""

from __future__ import annotations

import logging
from argparse import Namespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from openqabot.commenter import Commenter
from openqabot.config import settings
from openqabot.errors import EmptyCommentError, NoResultsError
from openqabot.types.increment import BuildIdentifier
from openqabot.types.pullrequest import OBSCommentable
from openqabot.types.submission import Submission
from openqabot.types.types import ArchVer

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture


@pytest.fixture
def make_job() -> Callable[..., dict[str, str | int]]:
    def _make_job(**overrides: Any) -> dict[str, str | int]:
        defaults = {
            "job_id": 1,
            "name": "test_job",
            "status": "passed",
            "job_group": "foo",
            "flavor": "test-flavor",
            "version": "something",
            "group_id": 42,
            "distri": "slowroll",
            "build": "12.34",
        }
        return {**defaults, **overrides}

    return _make_job


@pytest.fixture
def make_comment_api() -> Callable[..., MagicMock]:
    def _make_comment_api(
        comments: list | None = None,
        comment_find_results: list[tuple] | None = None,
        marker: str = "comment 1\ncomment 2\ncomment 3",
    ) -> MagicMock:
        mock = MagicMock()
        mock.get_comments.return_value = comments
        mock.add_marker.return_value = marker
        mock.truncate.return_value = marker
        mock.comment_find.side_effect = comment_find_results or [(None, None)]
        return mock

    return _make_comment_api


@pytest.fixture
def mock_args() -> Namespace:
    return Namespace(dry=True, gitea_token="gitea_token")


@pytest.fixture
def mock_smelt_sub() -> MagicMock:
    sub = MagicMock(spec=Submission)
    sub.id = 1
    sub.type = "smelt"
    sub.is_gitea = False
    sub.project = "SUSE:Maintenance:1"
    sub.rr = 274060
    sub.revisions = None
    sub.__str__ = MagicMock(return_value="smelt:1")
    return sub


@pytest.fixture
def mock_git_sub() -> MagicMock:
    sub = MagicMock(spec=Submission)
    sub.id = 123
    sub.type = "git"
    sub.is_gitea = True
    sub.project = "owner/repo"
    sub.url = "https://src.suse.de/owner/repo/pulls/123"
    sub.__str__ = MagicMock(return_value="git:123")
    return sub


@pytest.fixture
def commenter_setup(mocker: MockerFixture) -> dict[str, MagicMock]:
    mock_client = mocker.patch("openqabot.commenter.OpenQAInterface")
    mock_get_config = mocker.patch("osc.conf.get_config")
    mock_comment_api = mocker.patch("openqabot.commenter.CommentAPI")
    mock_gitea = mocker.patch("openqabot.commenter.gitea")
    mocker.patch(
        "openqabot.commenter.add_marker", side_effect=lambda comment, bot, _info=None: f"<!-- {bot} -->\n\n{comment}"
    )
    mocker.patch("openqabot.commenter.truncate", side_effect=lambda comment, **_kwargs: comment)

    # Common Gitea mock setup
    mock_gitea.make_token_header.return_value = {"Authorization": "token gitea_token"}
    mock_gitea.comments_url.return_value = "repos/owner/repo/issues/123/comments"
    mock_gitea.get_json.return_value = []

    return {
        "client": mock_client,
        "get_config": mock_get_config,
        "comment_api": mock_comment_api,
        "gitea": mock_gitea,
    }


def test_commenter_init(commenter_setup: dict[str, MagicMock], mock_args: Namespace) -> None:
    subs = [MagicMock(spec=Submission)]
    c = Commenter(mock_args, submissions=subs)
    assert c.dry == mock_args.dry
    assert c.gitea_token == {"Authorization": "token gitea_token"}
    assert c.client == commenter_setup["client"].return_value
    assert c.submissions == subs


def test_commenter_init_with_submissions(mock_args: Namespace) -> None:
    subs = [MagicMock(spec="openqabot.types.submission.Submission")]
    c = Commenter(mock_args, submissions=subs)
    assert c.submissions == subs


@pytest.mark.usefixtures("commenter_setup")
def test_commenter_call_failed_jobs(
    mocker: MockerFixture,
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
    make_job: Callable,
) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    mocker.patch(
        "openqabot.commenter.get_submission_results", return_value=[make_job(name="test_failed", status="failed")]
    )
    mocker.patch("openqabot.commenter.get_aggregate_results", return_value=[])
    mock_osc_comment = mocker.patch.object(Commenter, "osc_comment")

    c = Commenter(mock_args, submissions=[mock_smelt_sub])
    assert c() == 0
    assert "comment state" in caplog.text
    assert "failed" in caplog.text
    mock_osc_comment.assert_called_once_with(mock_smelt_sub, mocker.ANY, "failed")


@pytest.mark.usefixtures("commenter_setup")
def test_commenter_call_passed_jobs(
    mocker: MockerFixture,
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
) -> None:
    mocker.patch(
        "openqabot.commenter.get_submission_results",
        return_value=[{"job_id": 1, "name": "test_passed", "status": "passed", "build": "1"}],
    )
    mocker.patch("openqabot.commenter.get_aggregate_results", return_value=[])
    mock_osc_comment = mocker.patch.object(Commenter, "osc_comment")

    c = Commenter(mock_args, submissions=[mock_smelt_sub])
    assert c() == 0
    mock_osc_comment.assert_called_once_with(mock_smelt_sub, mocker.ANY, "passed")


@pytest.mark.usefixtures("commenter_setup")
def test_osc_comment_no_request(
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    mock_smelt_sub.rr = None
    c = Commenter(mock_args, submissions=[])
    c.osc_comment(mock_smelt_sub, "Test message", "passed")
    assert "Comment skipped for submission" in caplog.text


@pytest.mark.usefixtures("commenter_setup")
def test_comment_on_submission_empty_msg(
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    mocker: MockerFixture,
) -> None:
    mocker.patch("openqabot.commenter.get_submission_results", return_value=[{"status": "passed"}])  # No "build" key
    mocker.patch("openqabot.commenter.get_aggregate_results", return_value=[])
    c = Commenter(mock_args, submissions=[])
    with pytest.raises(EmptyCommentError, match="Skipping empty comment for smelt:1"):
        c.comment_on_submission(mock_smelt_sub)


@pytest.mark.usefixtures("commenter_setup")
def test_osc_comment_dry_run(
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
    make_comment_api: Callable,
    commenter_setup: dict[str, MagicMock],
) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    comment_api = make_comment_api(comment_find_results=[(None, None), (None, None)])
    commenter_setup["comment_api"].return_value = comment_api

    c = Commenter(mock_args, submissions=[])
    c.osc_comment(mock_smelt_sub, "Test message", "passed")
    assert "Would write comment to request" in caplog.text
    assert not comment_api.add_comment.called


@pytest.mark.usefixtures("commenter_setup")
def test_osc_comment_on_request_uses_custom_obs_url(
    mock_args: Namespace,
    make_comment_api: Callable,
    commenter_setup: dict[str, MagicMock],
) -> None:
    """Custom obs_url must reach the CommentAPI, not the global default."""
    custom_url = "https://api.custom.obs"
    commenter_setup["comment_api"].return_value = make_comment_api(comment_find_results=[(None, None), (None, None)])

    c = Commenter(mock_args, submissions=[])
    c.osc_comment_on_request("123", "Test message", "passed", obs_url=custom_url)

    commenter_setup["comment_api"].assert_called_with(custom_url)
    commenter_setup["get_config"].assert_not_called()


@pytest.mark.usefixtures("commenter_setup")
def test_osc_comment_default_obs_url_skips_osc_config_reload(
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    make_comment_api: Callable,
    commenter_setup: dict[str, MagicMock],
) -> None:
    """Commenting the default instance must not reload the osc config."""
    commenter_setup["comment_api"].return_value = make_comment_api(comment_find_results=[(None, None), (None, None)])

    c = Commenter(mock_args, submissions=[])
    c.osc_comment(mock_smelt_sub, "Test message", "passed")

    commenter_setup["get_config"].assert_not_called()


@pytest.mark.usefixtures("commenter_setup")
def test_call_loads_osc_config_once(
    mocker: MockerFixture,
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    commenter_setup: dict[str, MagicMock],
) -> None:
    """The standalone comment flow loads the osc config once, not once per submission."""
    mocker.patch.object(Commenter, "comment_on_submission")

    c = Commenter(mock_args, submissions=[mock_smelt_sub, mock_smelt_sub])
    assert c() == 0

    commenter_setup["get_config"].assert_called_once_with(override_apiurl=settings.obs_url)


@pytest.mark.usefixtures("commenter_setup")
def test_call_git_only_submissions_skip_osc_config(
    mocker: MockerFixture,
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    commenter_setup: dict[str, MagicMock],
) -> None:
    """A Gitea-only comment run must not require the osc config."""
    mocker.patch.object(Commenter, "comment_on_submission")

    c = Commenter(mock_args, submissions=[mock_git_sub])
    assert c() == 0

    commenter_setup["get_config"].assert_not_called()


@pytest.mark.usefixtures("commenter_setup")
def test_osc_comment_with_revision(
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
    make_comment_api: Callable,
    commenter_setup: dict[str, MagicMock],
) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    mock_smelt_sub.revisions = {ArchVer("x86_64", "15-SP4"): 12345}
    comment_api = make_comment_api(comment_find_results=[(None, None), (None, None)])
    commenter_setup["comment_api"].return_value = comment_api

    c = Commenter(mock_args, submissions=[])
    c.osc_comment(mock_smelt_sub, "Test message", "passed")
    assert "Would write comment to request" in caplog.text
    assert not comment_api.add_comment.called


@pytest.mark.usefixtures("commenter_setup")
def test_osc_comment_no_comment(
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
    make_comment_api: Callable,
    commenter_setup: dict[str, MagicMock],
) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    commenter_setup["comment_api"].return_value = make_comment_api(comment_find_results=[(None, None), (None, None)])

    c = Commenter(mock_args, submissions=[])
    c.osc_comment(mock_smelt_sub, "Test message", "passed")
    assert "No comment with this state, looking without the state filter" in caplog.text
    assert "No previous comment found to replace" in caplog.text


@pytest.mark.usefixtures("commenter_setup")
def test_osc_comment_similar_exists(
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
    make_comment_api: Callable,
    commenter_setup: dict[str, MagicMock],
) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    existing_comment = {"id": 42, "comment": "comment 1\ncomment 2\ncomment 3"}
    commenter_setup["comment_api"].return_value = make_comment_api(
        comments=[existing_comment], comment_find_results=[(existing_comment, None)]
    )

    c = Commenter(mock_args, submissions=[])
    c.osc_comment(mock_smelt_sub, "Test message", "passed")
    assert "Previous comment is too similar" in caplog.text
    assert not commenter_setup["comment_api"].return_value.add_comment.called


@pytest.mark.usefixtures("commenter_setup")
def test_osc_comment_delete_existing_not_similar_not_dry(
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    make_comment_api: Callable,
    commenter_setup: dict[str, MagicMock],
) -> None:
    mock_args.dry = False
    existing_comment = {"id": 42, "comment": "foo bar"}
    comment_api = make_comment_api(comments=[existing_comment], comment_find_results=[(existing_comment, None)])
    commenter_setup["comment_api"].return_value = comment_api

    c = Commenter(mock_args, submissions=[])
    c.osc_comment(mock_smelt_sub, "Test message", "passed")
    comment_api.delete.assert_called_once_with(42)
    comment_api.add_comment.assert_called_once()


@pytest.mark.usefixtures("commenter_setup")
def test_osc_comment_replace_not_dry(
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    make_comment_api: Callable,
    commenter_setup: dict[str, MagicMock],
) -> None:
    mock_args.dry = False
    existing_comment = {"id": 42, "comment": "Old comment"}
    comment_api = make_comment_api(
        comments=[existing_comment], comment_find_results=[(None, None), (existing_comment, None)]
    )
    commenter_setup["comment_api"].return_value = comment_api

    c = Commenter(mock_args, submissions=[])
    c.osc_comment(mock_smelt_sub, "Test message", "passed")
    comment_api.delete.assert_called_once_with(42)
    comment_api.add_comment.assert_called_once()


@pytest.mark.usefixtures("commenter_setup")
def test_osc_comment_replace_dry_run(
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
    make_comment_api: Callable,
    commenter_setup: dict[str, MagicMock],
) -> None:
    caplog.set_level(logging.INFO, logger="bot.commenter")
    existing_comment = {"id": 42, "comment": "Old comment"}
    comment_api = make_comment_api(
        comments=[existing_comment],
        comment_find_results=[(None, None), (existing_comment, None)],
        marker="comment 1\ncomment 2",
    )
    commenter_setup["comment_api"].return_value = comment_api

    c = Commenter(mock_args, submissions=[])
    c.osc_comment(mock_smelt_sub, "Test message", "passed")
    assert "Would delete comment 42" in caplog.text
    assert "Would write comment to request" in caplog.text
    assert not comment_api.delete.called
    assert not comment_api.add_comment.called


@pytest.mark.usefixtures("commenter_setup")
def test_summarize_message(
    mock_args: Namespace,
    commenter_setup: dict[str, MagicMock],
    mocker: MockerFixture,
) -> None:
    commenter_setup["client"].return_value.openqa.baseurl = "https://openqa.opensuse.org"
    mocker.patch("openqabot.config.settings.allow_development_groups", new=None)
    c = Commenter(mock_args, submissions=[])
    builds = [BuildIdentifier("1.1", "sle", "15"), BuildIdentifier("1.2", "", "")]
    sub_gitea = MagicMock(is_gitea=True)
    sub_gitea.format_link = lambda label, url, image_url=None: (
        f"[![{label}]({image_url})]({url})" if image_url else f"[{label}]({url})"
    )
    result_gitea = c.summarize_message(sub_gitea, set(builds), [])
    assert (
        "https://openqa.opensuse.org/tests/overview/badge?build=1.1&distri=sle&version=15&not_group_glob=*Devel*%2C*Test*&label=Build+1.1"
        in result_gitea
    )
    assert (
        "https://openqa.opensuse.org/tests/overview/badge?build=1.2&not_group_glob=*Devel*%2C*Test*&label=Build+1.2"
        in result_gitea
    )
    # Gitea links are separated by exactly one newline
    assert "label=Build+1.1)\n[![Build 1.2 Results]" in result_gitea

    result_obs = c.summarize_message(OBSCommentable(124), set(builds), [])
    assert (
        "[Build 1.1 Results](https://openqa.opensuse.org/tests/overview?build=1.1&amp;distri=sle&amp;version=15&amp;not_group_glob=*Devel*%2C*Test*&amp;label=Build+1.1)"
        in result_obs
    )
    assert (
        "[Build 1.2 Results](https://openqa.opensuse.org/tests/overview?build=1.2&amp;not_group_glob=*Devel*%2C*Test*&amp;label=Build+1.2)"
        in result_obs
    )
    # OBS links are separated by double newlines for line breaks
    assert (
        "[Build 1.1 Results](https://openqa.opensuse.org/tests/overview?build=1.1&amp;distri=sle&amp;version=15&amp;not_group_glob=*Devel*%2C*Test*&amp;label=Build+1.1)\n\n"
        "[Build 1.2 Results](https://openqa.opensuse.org/tests/overview?build=1.2&amp;not_group_glob=*Devel*%2C*Test*&amp;label=Build+1.2)"
        in result_obs
    )


@pytest.mark.usefixtures("commenter_setup")
def test_summarize_message_allow_devel(
    mock_args: Namespace,
    commenter_setup: dict[str, MagicMock],
    mocker: MockerFixture,
) -> None:
    commenter_setup["client"].return_value.openqa.baseurl = "https://openqa.opensuse.org"
    mocker.patch("openqabot.config.settings.allow_development_groups", new="1")
    c = Commenter(mock_args, submissions=[])
    builds = [BuildIdentifier("1.1", "opensuse", "Tumbleweed")]
    sub_gitea = MagicMock(is_gitea=True)
    sub_gitea.format_link = lambda label, url, image_url=None: (
        f"[![{label}]({image_url})]({url})" if image_url else f"[{label}]({url})"
    )
    result_gitea = c.summarize_message(sub_gitea, {builds[0]}, [])
    assert "not_group_glob" not in result_gitea
    assert (
        "https://openqa.opensuse.org/tests/overview/badge?build=1.1&distri=opensuse&version=Tumbleweed&label=Build+1.1"
        in result_gitea
    )

    result_obs = c.summarize_message(OBSCommentable(124), {builds[0]}, [])
    assert "not_group_glob" not in result_obs
    assert (
        "[Build 1.1 Results](https://openqa.opensuse.org/tests/overview?build=1.1&amp;distri=opensuse&amp;version=Tumbleweed&amp;label=Build+1.1)"
        in result_obs
    )


@pytest.mark.usefixtures("commenter_setup")
def test_gitea_comment_dry_run(
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
    commenter_setup: dict[str, MagicMock],
) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    mock_gitea = commenter_setup["gitea"]
    mock_comment_api = commenter_setup["comment_api"].return_value
    mock_comment_api.comment_find.return_value = (None, None)
    mock_comment_api.add_marker.return_value = "<!-- openqa state=passed -->\n\nTest message"

    c = Commenter(mock_args, submissions=[])
    c.gitea_comment(mock_git_sub, "Test message", "passed")

    assert "Would write/update comment to PR git:123" in caplog.text
    assert not mock_gitea.post_json.called
    assert not mock_gitea.patch_json.called


@pytest.mark.usefixtures("commenter_setup")
def test_gitea_comment_post_new(
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    commenter_setup: dict[str, MagicMock],
) -> None:
    mock_gitea = commenter_setup["gitea"]
    mock_comment_api = commenter_setup["comment_api"].return_value
    mock_comment_api.comment_find.return_value = (None, None)
    mock_comment_api.add_marker.return_value = "<!-- openqa state=passed -->\n\nTest message"

    mock_args.dry = False
    c = Commenter(mock_args, submissions=[])
    c.gitea_comment(mock_git_sub, "Test message", "passed")

    mock_gitea.post_json.assert_called_once()
    assert mock_gitea.post_json.call_args[0][0] == "repos/owner/repo/issues/123/comments"


@pytest.mark.usefixtures("commenter_setup")
def test_gitea_comment_patch_existing(
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    commenter_setup: dict[str, MagicMock],
) -> None:
    mock_gitea = commenter_setup["gitea"]
    mock_gitea.get_json.return_value = [{"id": 456, "body": "<!-- openqa state=failed -->\n\nOld message"}]
    mock_gitea.comment_url.return_value = "repos/owner/repo/issues/comments/456"
    mock_comment_api = commenter_setup["comment_api"].return_value
    mock_comment_api.comment_find.return_value = ({"id": 456, "comment": "Old message"}, {"state": "failed"})
    mock_comment_api.add_marker.return_value = "<!-- openqa state=passed -->\n\nNew message"

    mock_args.dry = False
    c = Commenter(mock_args, submissions=[])
    c.gitea_comment(mock_git_sub, "New message", "passed")

    mock_gitea.patch_json.assert_called_once()
    mock_gitea.comment_url.assert_called_once_with("owner/repo", 456)
    assert mock_gitea.patch_json.call_args[0][0] == "repos/owner/repo/issues/comments/456"


@pytest.mark.usefixtures("commenter_setup")
def test_commenter_call_git(
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    mocker: MockerFixture,
    make_job: Callable,
) -> None:
    mocker.patch("openqabot.commenter.get_submission_results", return_value=[make_job()])
    mocker.patch("openqabot.commenter.get_aggregate_results", return_value=[])

    mock_gitea_comment = mocker.patch.object(Commenter, "gitea_comment")
    mock_summarize = mocker.patch.object(Commenter, "summarize_message", return_value="badge")

    c = Commenter(mock_args, submissions=[mock_git_sub])
    assert c() == 0
    mock_summarize.assert_called_once()
    mock_gitea_comment.assert_called_once()


@pytest.mark.usefixtures("commenter_setup")
def test_gitea_comment_no_token(
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
    commenter_setup: dict[str, MagicMock],
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.commenter")
    commenter_setup["gitea"].make_token_header.return_value = {}

    c = Commenter(mock_args, submissions=[])
    c.gitea_comment(mock_git_sub, "Test message", "passed")

    assert "Gitea token missing, skipping comment for git:123" in caplog.text


@pytest.mark.usefixtures("commenter_setup")
def test_comment_on_submission_empty_msg_git(
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    mocker: MockerFixture,
) -> None:
    mocker.patch("openqabot.commenter.get_submission_results", return_value=[{"status": "passed"}])  # No "build" key
    mocker.patch("openqabot.commenter.get_aggregate_results", return_value=[])
    c = Commenter(mock_args, submissions=[])
    with pytest.raises(EmptyCommentError, match="Skipping empty comment for git:123"):
        c.comment_on_submission(mock_git_sub)


@pytest.mark.usefixtures("commenter_setup")
def test_gitea_comment_no_project(
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.commenter")
    mock_git_sub.project = None
    c = Commenter(mock_args, submissions=[])
    c.gitea_comment(mock_git_sub, "Test message", "passed")
    assert "has no project, skipping Gitea comment" in caplog.text


@pytest.mark.usefixtures("commenter_setup")
def test_gitea_comment_preserves_skip_warning(
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    commenter_setup: dict[str, MagicMock],
) -> None:
    mock_gitea = commenter_setup["gitea"]
    warning = "⚠️ **This pull request is currently not synchronized to the QEM Dashboard:**\n> No packages found"
    existing_body = f"<!-- openqa state=failed -->\n\n{warning}\n\nOld message\n"
    mock_gitea.get_json.return_value = [{"id": 456, "body": existing_body}]
    mock_gitea.comment_url.return_value = "repos/owner/repo/issues/comments/456"
    mock_comment_api = commenter_setup["comment_api"].return_value
    mock_comment_api.comment_find.return_value = ({"id": 456, "comment": existing_body}, {"state": "failed"})
    mock_comment_api.add_marker.return_value = "<!-- openqa state=passed -->\n\nNew message"

    mock_args.dry = False
    c = Commenter(mock_args, submissions=[])
    c.gitea_comment(mock_git_sub, "New message", "passed")

    mock_gitea.patch_json.assert_called_once()
    assert mock_gitea.patch_json.call_args[0][2]["body"] == (f"<!-- openqa -->\n\n{warning}\n\nNew message\n")


@pytest.mark.usefixtures("commenter_setup")
def test_gitea_comment_similar_ignores_trailing_newline(
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
    commenter_setup: dict[str, MagicMock],
) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    mock_gitea = commenter_setup["gitea"]
    existing_body = "<!-- openqa state=passed -->\n\nSome message\n"
    mock_gitea.get_json.return_value = [{"id": 456, "body": existing_body}]
    mock_comment_api = commenter_setup["comment_api"].return_value
    mock_comment_api.comment_find.return_value = ({"id": 456, "comment": existing_body}, {"state": "passed"})
    mock_comment_api.add_marker.return_value = "<!-- openqa state=passed -->\n\nSome message"

    c = Commenter(mock_args, submissions=[])
    c.gitea_comment(mock_git_sub, "Some message", "passed")

    assert "Comment skipped: Previous comment is too similar" in caplog.text
    assert not mock_gitea.patch_json.called


@pytest.mark.usefixtures("commenter_setup")
def test_gitea_comment_similar_with_warning_is_skipped(
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    commenter_setup: dict[str, MagicMock],
) -> None:
    mock_gitea = commenter_setup["gitea"]
    warning = "⚠️ **This pull request is currently not synchronized to the QEM Dashboard:**\n> No packages found"
    existing_body = f"<!-- openqa state=passed -->\n\n{warning}\n\nSome message\n"
    mock_gitea.get_json.return_value = [{"id": 456, "body": existing_body}]
    mock_comment_api = commenter_setup["comment_api"].return_value
    mock_comment_api.comment_find.return_value = ({"id": 456, "comment": existing_body}, {"state": "passed"})
    mock_comment_api.add_marker.return_value = "<!-- openqa state=passed -->\n\nSome message"

    c = Commenter(mock_args, submissions=[])
    c.gitea_comment(mock_git_sub, "Some message", "passed")

    assert not mock_gitea.patch_json.called


@pytest.mark.usefixtures("commenter_setup")
def test_gitea_comment_similar_exists(
    mock_args: Namespace,
    mock_git_sub: MagicMock,
    caplog: pytest.LogCaptureFixture,
    commenter_setup: dict[str, MagicMock],
) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    mock_gitea = commenter_setup["gitea"]
    existing_body = "<!-- openqa state=passed -->\n\nSome message"
    mock_gitea.get_json.return_value = [{"id": 456, "body": existing_body}]
    mock_comment_api = commenter_setup["comment_api"].return_value
    mock_comment_api.comment_find.return_value = ({"id": 456, "comment": existing_body}, {"state": "passed"})
    mock_comment_api.add_marker.return_value = "<!-- openqa state=passed -->\n\nOther message"

    c = Commenter(mock_args, submissions=[])
    c.gitea_comment(mock_git_sub, "Other message", "passed")

    assert "Comment skipped: Previous comment is too similar" in caplog.text


@pytest.mark.usefixtures("commenter_setup")
def test_commenter_call_empty_msg(
    mocker: MockerFixture,
    mock_args: Namespace,
    mock_smelt_sub: MagicMock,
) -> None:
    mocker.patch("openqabot.commenter.get_submission_results", return_value=[{"status": "passed"}])
    mocker.patch("openqabot.commenter.get_aggregate_results", return_value=[])

    c = Commenter(mock_args, submissions=[mock_smelt_sub])
    with pytest.raises(EmptyCommentError, match="Skipping empty comment for smelt:1"):
        c()


@pytest.mark.usefixtures("commenter_setup")
def test_comment_on_submission_unsupported_type(mock_args: Namespace, caplog: pytest.LogCaptureFixture) -> None:
    """Test skipping unsupported submission types."""
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    c = Commenter(mock_args, submissions=[])
    sub_data: dict[str, Any] = {
        "rr_number": 100,
        "project": "SUSE:Maintenance:1",
        "number": 1,
        "inReview": True,
        "inReviewQAM": True,
        "isActive": True,
        "approved": False,
        "embargoed": False,
        "channels": ["SUSE:Updates:SLE-Module-Basesystem:15-SP5:x86_64"],
        "packages": ["pkg1"],
        "emu": False,
        "type": "unsupported",
    }
    sub = Submission(sub_data)
    c.comment_on_submission(sub)
    assert "Submission unsupported:1 skipped: Not a SMELT incident or Gitea PR" in caplog.text


@pytest.mark.usefixtures("commenter_setup")
def test_comment_on_submission_no_results_error(
    mock_args: Namespace, caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    """Test handling of NoResultsError and ValueError during result fetching."""
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    c = Commenter(mock_args, submissions=[])
    sub_data: dict[str, Any] = {
        "rr_number": 100,
        "project": "SUSE:Maintenance:1",
        "number": 1,
        "inReview": True,
        "inReviewQAM": True,
        "isActive": True,
        "approved": False,
        "embargoed": False,
        "channels": ["SUSE:Updates:SLE-Module-Basesystem:15-SP5:x86_64"],
        "packages": ["pkg1"],
        "emu": False,
        "type": "smelt",
    }
    sub = Submission(sub_data)

    mocker.patch("openqabot.commenter.get_submission_results", side_effect=NoResultsError("no sub"))
    mocker.patch("openqabot.commenter.get_aggregate_results", side_effect=ValueError("val err"))
    c.comment_on_submission(sub)
    assert "no sub" in caplog.text
    assert "val err" in caplog.text
    assert "No jobs found for submission smelt:1" in caplog.text


@pytest.mark.usefixtures("commenter_setup")
def test_comment_on_submission_running_jobs(
    mock_args: Namespace, caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    """Test postponing comments when jobs are still running."""
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    c = Commenter(mock_args, submissions=[])
    sub_data: dict[str, Any] = {
        "rr_number": 100,
        "project": "SUSE:Maintenance:1",
        "number": 1,
        "inReview": True,
        "inReviewQAM": True,
        "isActive": True,
        "approved": False,
        "embargoed": False,
        "channels": ["SUSE:Updates:SLE-Module-Basesystem:15-SP5:x86_64"],
        "packages": ["pkg1"],
        "emu": False,
        "type": "smelt",
    }
    sub = Submission(sub_data)

    mocker.patch("openqabot.commenter.get_submission_results", return_value=[{"status": "running", "build": "1"}])
    mocker.patch("openqabot.commenter.get_aggregate_results", return_value=[])
    c.comment_on_submission(sub)
    assert "Postponing comment for smelt:1: Some tests are still running" in caplog.text


@pytest.mark.usefixtures("commenter_setup")
def test_comment_on_submission_no_jobs(
    mock_args: Namespace, caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    """Test behavior when no jobs are found for a submission."""
    caplog.set_level(logging.DEBUG, logger="bot.commenter")
    c = Commenter(mock_args, submissions=[])
    sub_data: dict[str, Any] = {
        "rr_number": 100,
        "project": "SUSE:Maintenance:1",
        "number": 1,
        "inReview": True,
        "inReviewQAM": True,
        "isActive": True,
        "approved": False,
        "embargoed": False,
        "channels": ["SUSE:Updates:SLE-Module-Basesystem:15-SP5:x86_64"],
        "packages": ["pkg1"],
        "emu": False,
        "type": "smelt",
    }
    sub = Submission(sub_data)

    mocker.patch("openqabot.commenter.get_submission_results", return_value=[])
    mocker.patch("openqabot.commenter.get_aggregate_results", return_value=[])
    c.comment_on_submission(sub)
    assert "No jobs found for submission smelt:1" in caplog.text


@pytest.mark.usefixtures("commenter_setup")
def test_generate_comment_raw_openqa_jobs(mock_args: Namespace) -> None:
    """Test generating comment from raw openQA jobs lacking status key."""
    c = Commenter(mock_args, submissions=[])
    raw_jobs = [
        {"id": 1, "state": "done", "result": "passed", "build": "1"},
        {"id": 2, "state": "running", "build": "1"},
    ]
    # Should postpone due to running job
    assert c.generate_comment(OBSCommentable(124), raw_jobs) is None

    # All done
    raw_jobs_done = [
        {"id": 1, "state": "done", "result": "passed", "build": "1"},
        {"id": 2, "state": "done", "result": "softfailed", "build": "1"},
    ]
    c.client.openqa.baseurl = "https://openqa"
    res = c.generate_comment(OBSCommentable(124), raw_jobs_done)
    assert res is not None
    msg, state = res
    assert state == "passed"
    assert "build=1" in msg
    assert "label=Build+1" in msg


@pytest.fixture
def detailed_comment_mocks(
    commenter_setup: dict[str, MagicMock],
    mocker: MockerFixture,
) -> dict[str, MagicMock]:
    """Set up common mocks for detailed comments tests."""
    commenter_setup["client"].return_value.openqa.baseurl = "https://openqa.opensuse.org"
    mocker.patch("openqabot.config.settings.allow_development_groups", new=None)
    mocker.patch("openqabot.config.settings.fallback_contact", new="Contact openQA test maintainer")
    mocker.patch("openqabot.config.settings.generic_tool_issues_contact", new="our cool qem-bot admins")
    mocker.patch("openqabot.config.settings.enable_detailed_comments", new=True)
    mocker.patch("openqabot.config.settings.max_detailed_comment_entries", new=7)
    return commenter_setup


@pytest.mark.parametrize(
    ("enabled", "allow_devel", "jobs", "group_info", "expected_contains", "expected_not_contains"),
    [
        pytest.param(
            False,
            None,
            [{"build": "1.1", "status": "failed", "group_id": 42}],
            {"id": 42, "name": "Functional", "description": "Responsible: qe@test.com"},
            [],
            ["Job Group with blocking failures", "generic tool issues"],
            id="disabled",
        ),
        pytest.param(
            True,
            None,
            [{"build": "1.1", "status": "passed", "group_id": 42}],
            {"id": 42, "name": "Functional", "description": "Responsible: qe@test.com"},
            [],
            ["Job Group with blocking failures"],
            id="enabled_no_failures",
        ),
        pytest.param(
            True,
            None,
            [
                {"build": "1.1", "status": "failed", "group_id": 42},
                {"build": "1.1", "status": "passed", "group_id": 42},
            ],
            {"id": 42, "name": "Functional", "description": "Responsible: qe-functional@example.com"},
            ["Job Group with blocking failures", "Functional", "qe-functional@example.com"],
            [],
            id="enabled_with_failures",
        ),
        pytest.param(
            True,
            "1",
            [{"build": "1.1", "status": "failed", "group_id": 42}],
            {"id": 42, "name": "Functional", "description": "Responsible: qe-functional@example.com"},
            ["Functional"],
            ["not_group_glob"],
            id="enabled_allow_devel",
        ),
        pytest.param(
            True,
            None,
            [{"build": "1.1", "status": "failed", "group_id": 42}],
            {"id": 42, "name": "Functional", "description": "Responsible: qe-functional@example.com"},
            ["generic tool issues", "our cool qem-bot admins"],
            [],
            id="generic_contact",
        ),
        pytest.param(
            True,
            None,
            [{"build": "1.1", "status": "failed", "group_id": 42}],
            {"id": 42, "name": "Kernel", "description": "No contact info here"},
            ["Kernel", "No contact provided", "Contact openQA test maintainer"],
            [],
            id="fallback_contact",
        ),
        pytest.param(
            True,
            None,
            [{"build": "1.1", "status": "failed", "group_id": 42}],
            None,
            ["Job Group with blocking failures", "Unknown", "No contact provided"],
            [],
            id="api_error",
        ),
        pytest.param(
            True,
            None,
            [{"build": "1.1", "status": "failed"}],
            {"id": 42, "name": "Functional", "description": "Responsible: qe@test.com"},
            [],
            ["Job Group with blocking failures"],
            id="no_group_id",
        ),
        pytest.param(
            True,
            "1",
            [{"build": "1.1", "distri": "sle", "version": "15", "status": "failed", "group_id": i} for i in range(10)],
            {"id": 0, "name": "Group", "description": "Responsible: qe@test.com"},
            ["... and 2 more job groups", "distri=sle", "version=15"],
            ["not_group_glob"],
            id="exceeds_max_entries_allow_devel",
        ),
        pytest.param(
            True,
            None,
            [{"build": "1.1", "status": "failed", "group_id": i} for i in range(10)],
            {"id": 0, "name": "Group", "description": "Responsible: qe@test.com"},
            ["... and 2 more job groups", "not_group_glob"],
            ["distri=", "version="],
            id="exceeds_max_entries_no_distri_version",
        ),
    ],
)
@pytest.mark.usefixtures("commenter_setup")
def test_summarize_message_detailed_comments(
    mock_args: Namespace,
    detailed_comment_mocks: dict[str, MagicMock],
    mocker: MockerFixture,
    enabled: bool,  # ruff: ignore[boolean-annotated-positional-parameter]
    allow_devel: str | None,
    jobs: list[dict],
    group_info: dict | None,
    expected_contains: list[str],
    expected_not_contains: list[str],
) -> None:
    """Test summarize_message with detailed comments in various scenarios."""
    mocker.patch("openqabot.config.settings.enable_detailed_comments", new=enabled)
    mocker.patch("openqabot.config.settings.allow_development_groups", new=allow_devel)
    detailed_comment_mocks["client"].return_value.get_job_group_info.return_value = group_info
    c = Commenter(mock_args, submissions=[])

    builds = {BuildIdentifier.from_job(j) for j in jobs if "build" in j}
    result = c.summarize_message(OBSCommentable(124), builds, jobs)
    for text in expected_contains:
        assert text in result
    for text in expected_not_contains:
        assert text not in result


@pytest.mark.usefixtures("commenter_setup")
def test_summarize_message_detailed_comments_duplicate_group(
    mock_args: Namespace,
    detailed_comment_mocks: dict[str, MagicMock],
) -> None:
    """Test summarize_message when multiple jobs have the same group_id."""
    detailed_comment_mocks["client"].return_value.get_job_group_info.return_value = {
        "id": 42,
        "name": "Functional",
        "description": "Responsible: qe-functional@example.com",
    }
    c = Commenter(mock_args, submissions=[])
    jobs = [
        {"build": "1.1", "status": "failed", "group_id": 42},
        {"build": "1.1", "status": "failed", "group_id": 42},
    ]
    builds = {BuildIdentifier.from_job(j) for j in jobs if "build" in j}

    sub_gitea = MagicMock(is_gitea=True)
    sub_gitea.format_link = lambda label, url, image_url=None: (
        f"[![{label}]({image_url})]({url})" if image_url else f"[{label}]({url})"
    )

    result_gitea = c.summarize_message(sub_gitea, builds, jobs)
    assert "Functional" in result_gitea
    assert result_gitea.count("![Functional Test Results]") == 1
    assert "label=Functional" in result_gitea

    result_obs = c.summarize_message(OBSCommentable(124), builds, jobs)
    assert "Functional" in result_obs
    assert result_obs.count("[Functional Test Results]") == 1
    assert "label=Functional" not in result_obs
