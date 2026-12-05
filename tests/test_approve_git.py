# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test approve git."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import responses

from openqabot.approver import Approver
from openqabot.config import settings
from openqabot.loader.qem import SubReq

from .helpers import args

if TYPE_CHECKING:
    import pytest
    from pytest_mock import MockerFixture


def test_git_approve_no_project(caplog: pytest.LogCaptureFixture) -> None:
    approver_instance = Approver(args)
    sub = SubReq(sub=1, req=100, type="git", project="products/SLFO", url=None, submission=None)
    caplog.set_level(logging.ERROR)
    assert not approver_instance.git_approve(sub, "msg")
    assert "Gitea API error: PR 1 has no project (repo_name)" in caplog.text


@responses.activate
def test_git_approve_fails_when_gitea_rejects_the_approval(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    comments_url = f"{settings.gitea_url}/api/v1/repos/products/SLFO/issues/1/comments"
    responses.get(comments_url, json=[])
    responses.post(comments_url, status=500, body="internal error")
    submission = mocker.Mock(project="products/SLFO")
    sub = SubReq(sub=1, req=100, type="git", project="products/SLFO", scm_info="sha123", submission=submission)
    caplog.set_level(logging.INFO)

    assert not Approver(args).git_approve(sub, "msg")
    assert f"Gitea API error: POST to {comments_url} failed: internal error" in caplog.text
    assert "Gitea API error: Failed to approve PR 1" in caplog.text
    assert "PR 1 approved for commit sha123" not in caplog.text
