# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Tests for the handle-submissions command."""

from pathlib import Path

import pytest
from pytest_mock import MockerFixture
from typer.testing import CliRunner

from openqabot.args import app

runner = CliRunner()


@pytest.mark.parametrize(
    ("bot_ret", "sync_ret", "approve_ret", "expected_exit"),
    [
        pytest.param(0, 0, 0, 0, id="all-success"),
        pytest.param(1, 0, 0, 1, id="schedule-failed"),
        pytest.param(0, 1, 0, 1, id="sync-failed"),
        pytest.param(0, 0, 1, 1, id="approve-failed"),
        pytest.param(1, 2, 3, 1, id="first-failure-wins"),
    ],
)
def test_handle_submissions(
    mocker: MockerFixture,
    tmp_path: Path,
    bot_ret: int,
    sync_ret: int,
    approve_ret: int,
    expected_exit: int,
) -> None:
    bot = mocker.patch("openqabot.args.OpenQABot")
    bot.return_value.return_value = bot_ret
    sync = mocker.patch("openqabot.args.SubResultsSync")
    sync.return_value.return_value = sync_ret
    approve = mocker.patch("openqabot.args.Approver")
    approve.return_value.return_value = approve_ret

    result = runner.invoke(
        app,
        ["--token", "foo", "--configs", str(tmp_path), "handle-submissions", "--ignore-onetime"],
    )

    assert result.exit_code == expected_exit
    bot.assert_called_once()
    sync.assert_called_once()
    approve.assert_called_once()

    bot_args = bot.call_args[0][0]
    assert bot_args.ignore_onetime is True
    assert bot_args.disable_submissions is False
    assert bot_args.disable_aggregates is True
