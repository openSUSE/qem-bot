# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test OpenQABot."""

from __future__ import annotations

import logging
import os
from argparse import Namespace
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import ParseResult, urlparse

import pytest
import requests
import responses
from typer.testing import CliRunner

import openqabot.main as main_module
from openqabot.args import app
from openqabot.args import main as args_main
from openqabot.config import settings
from openqabot.errors import PostOpenQAError
from openqabot.main import errorcnt, main
from openqabot.openqa import OpenQAInterface
from openqabot.openqabot import OpenQABot

if TYPE_CHECKING:
    from collections.abc import Callable
    from unittest.mock import Mock

    from pytest_mock import MockerFixture

runner = CliRunner()


def test_no_args_prints_help() -> None:
    result = runner.invoke(app, [])
    # Typer/Click might exit with non-zero when showing help due to no args
    assert "Usage: " in result.stdout


def test_main_configs_not_dir_triggers_error_and_exit(tmp_path: Path, mocker: MockerFixture) -> None:
    non_existent = tmp_path / "does_not_exist"
    mock_log = mocker.patch("openqabot.args.log")

    result = runner.invoke(app, ["--token", "foo", "--configs", str(non_existent), "full-run"])

    assert result.exit_code == 1
    mock_log.error.assert_called()
    assert "Configuration error" in mock_log.error.call_args[0][0]


def test_main_debug_flag_sets_log_level(mocker: MockerFixture) -> None:
    mock_logger = mocker.Mock()
    mock_logger.setLevel = mocker.Mock()
    mocker.patch("openqabot.args.create_logger", return_value=mock_logger)
    mocker.patch("pathlib.Path.exists", return_value=True)
    mocker.patch("openqabot.args.OpenQABot").return_value.return_value = 0

    result = runner.invoke(app, ["--token", "foo", "--debug", "full-run"])
    assert result.exit_code == 0
    mock_logger.setLevel.assert_called_with(logging.DEBUG)


def test_main_keyboard_interrupt(mocker: MockerFixture) -> None:
    # We need to run main() and mock app() to raise KeyboardInterrupt
    mocker.patch("openqabot.main.app", side_effect=KeyboardInterrupt)
    mock_logger = mocker.Mock()
    mocker.patch("openqabot.main.create_logger", return_value=mock_logger)
    mock_exit = mocker.patch("sys.exit")

    main()

    mock_logger.info.assert_called_with("Interrupted by user")
    mock_exit.assert_called_with(1)


def test_main_missing_token_exits(mocker: MockerFixture) -> None:
    # Use CliRunner to test main app execution with missing token
    # We must NOT provide --token and not have it in env
    mocker.patch.dict(os.environ, {}, clear=True)
    mocker.patch("pathlib.Path.exists", return_value=True)

    result = runner.invoke(app, ["full-run"])
    assert result.exit_code == 1
    assert "Error: Missing option '--token' / '-t'." in result.output


def test_main_help_no_token(mocker: MockerFixture) -> None:
    # Test that --help works even without token
    mocker.patch.dict(os.environ, {}, clear=True)
    mocker.patch("sys.argv", ["qem-bot", "--help"])
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "Usage: " in result.stdout


def test_main_help_subcommand_no_token(mocker: MockerFixture) -> None:
    # Test that full-run --help works even without token
    mocker.patch.dict(os.environ, {}, clear=True)
    mocker.patch("sys.argv", ["qem-bot", "full-run", "--help"])
    result = runner.invoke(app, ["full-run", "--help"])
    assert result.exit_code == 0
    assert "Usage: " in result.stdout


def test_main_missing_token_with_help_returns_early(mocker: MockerFixture) -> None:
    # Use mocker to capture sys.exit and print
    mock_exit = mocker.patch("sys.exit")
    mock_print = mocker.patch("builtins.print")
    # Ensure token is not in environment
    mocker.patch.dict(os.environ, {}, clear=True)
    # Mock sys.argv to simulate running with --help
    mocker.patch("sys.argv", ["qem-bot.py", "--help"])

    # We need to mock the context and its resilient_parsing attribute
    mock_ctx = mocker.Mock()
    mock_ctx.resilient_parsing = False
    mock_ctx.help_option_names = ["--help", "-h"]

    # Call the main callback directly
    # It should return early because --help is in sys.argv
    args_main(mock_ctx, configs=Path("/etc/openqabot"), token=None)

    # It should NOT exit and NOT print error
    assert not mock_exit.called
    assert not mock_print.called


@pytest.fixture
def mocked_openqa_bot() -> Namespace:
    return Namespace(
        dry=False,
        ignore_onetime=False,
        singlearch="single",
        configs=None,
        disable_aggregates=False,
        disable_submissions=False,
        submission=None,
    )


@pytest.fixture
def mock_openqa_passed(mocker: MockerFixture, fake_openqa_url: str) -> Any:
    class FakeClient:
        def __init__(self) -> None:
            self.url: ParseResult = urlparse(fake_openqa_url)

        def __bool__(self) -> bool:
            return self.url.netloc == "openqa.suse.de"

        def post_iso(self, *args: Any, **kwargs: Any) -> None:
            pass

    return mocker.patch("openqabot.openqabot.OpenQAInterface", FakeClient)


@pytest.fixture
def mock_openqa_exception(mocker: MockerFixture) -> Any:
    class FakeClient:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def post_iso(self, *_args: Any, **_kwargs: Any) -> NoReturn:  # ruff: ignore[unused-self]
            raise PostOpenQAError

    return mocker.patch("openqabot.openqabot.OpenQAInterface", FakeClient)


@pytest.fixture
def mock_runtime(mocker: MockerFixture) -> None:
    class FakeWorker:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def __call__(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            return [{"qem": {"fake": "result"}, "openqa": {"fake", "result"}, "api": "bar"}]

    def f_load_metadata(*_args: Any, **_kwds: Any) -> list[FakeWorker]:
        return [FakeWorker()]

    def f_get_submissions(*_args: Any, **_kwds: Any) -> list[Any]:
        sub = mocker.MagicMock()
        sub.log_skipped = mocker.Mock()
        return [sub]

    def f_get_onearch(*_args: Any, **_kwds: Any) -> set[Any]:
        return set()

    mocker.patch("openqabot.openqabot.load_metadata", side_effect=f_load_metadata)
    mocker.patch("openqabot.openqabot.get_submissions", side_effect=f_get_submissions)
    mocker.patch("openqabot.openqabot.get_onearch", side_effect=f_get_onearch)


@responses.activate
@pytest.mark.usefixtures("mock_runtime", "mock_openqa_passed")
def test_passed(mocked_openqa_bot: Namespace, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    bot = OpenQABot(mocked_openqa_bot)
    responses.add(responses.PUT, f"{settings.qem_dashboard_url}bar", json={"id": 234})
    bot()

    assert len(caplog.messages) == 7
    assert "Loaded 1 submissions from QEM Dashboard" in caplog.messages
    assert "Triggering 1 products in openQA" in caplog.messages


@responses.activate
@pytest.mark.usefixtures("mock_runtime", "mock_openqa_passed")
def test_passed_non_osd(mocked_openqa_bot: Namespace, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    bot = OpenQABot(mocked_openqa_bot)
    responses.add(responses.PUT, f"{settings.qem_dashboard_url}bar")
    bot()

    assert len(caplog.messages) == 7
    assert "Loaded 1 submissions from QEM Dashboard" in caplog.messages
    assert "Triggering 1 products in openQA" in caplog.messages
    assert "Skipping dashboard update: No valid openQA configuration found for data" in caplog.text


@responses.activate
@pytest.mark.usefixtures("mock_runtime", "mock_openqa_exception")
def test_passed_post_osd_failed(mocked_openqa_bot: Namespace, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    bot = OpenQABot(mocked_openqa_bot)
    responses.add(responses.PUT, f"{settings.qem_dashboard_url}bar")
    bot()

    assert len(caplog.messages) == 7
    assert "Loaded 1 submissions from QEM Dashboard" in caplog.messages
    assert "Triggering 1 products in openQA" in caplog.messages
    assert "Skipping dashboard update: Job post failed" in caplog.messages


@responses.activate
@pytest.mark.usefixtures("mock_runtime", "mock_openqa_passed")
def test_post_qem_success(mocked_openqa_bot: Namespace, mocker: MockerFixture) -> None:
    bot = OpenQABot(mocked_openqa_bot)
    bot.openqa = mocker.Mock(spec=OpenQAInterface)
    test_api = "api/jobs/incident/1"
    test_data = {"status": "passed", "job_id": 999}
    responses.add(
        responses.PUT,
        f"{settings.qem_dashboard_url}{test_api}",
        json={"id": 12345},
        status=200,
    )

    bot.post_qem(test_data, test_api)

    assert len(responses.calls) == 1
    assert responses.calls[0].request.url == f"{settings.qem_dashboard_url}{test_api}"


@responses.activate
@pytest.mark.usefixtures("mock_runtime", "mock_openqa_passed")
def test_post_qem_dry(mocked_openqa_bot: Namespace, mocker: MockerFixture) -> None:
    bot = OpenQABot(mocked_openqa_bot)
    bot.dry = True
    bot.openqa = mocker.Mock(spec=OpenQAInterface)
    test_api = "api/jobs/incident/1"
    test_data = {"status": "passed", "job_id": 999}

    bot.post_qem(test_data, test_api)

    assert len(responses.calls) == 0


def test_qem_summary_keeps_identifying_fields() -> None:
    data = {
        "incident": 1,
        "project": "SUSE:Maintenance:1",
        "status": "passed",
        "incidents": [
            {"number": 1, "project": "SUSE:Maintenance:1", "type": "smelt", "status": "passed"},
            "not-a-dict",
            {"number": 2},
        ],
    }

    assert OpenQABot._qem_summary(data) == {  # ruff: ignore[private-member-access]
        "incident": 1,
        "project": "SUSE:Maintenance:1",
        "incidents": [
            {"number": 1, "project": "SUSE:Maintenance:1", "type": "smelt"},
            {"number": 2},
        ],
    }
    assert OpenQABot._qem_summary({"incident": 3, "incidents": "not-a-list"}) == {  # ruff: ignore[private-member-access]
        "incident": 3
    }


@responses.activate
@pytest.mark.usefixtures("mock_runtime", "mock_openqa_passed")
def test_post_qem_request_error_returns_false(
    mocked_openqa_bot: Namespace, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    bot = OpenQABot(mocked_openqa_bot)
    bot.openqa = mocker.Mock(spec=OpenQAInterface)
    test_api = "api/jobs/incident/1"
    mocker.patch(
        "openqabot.openqabot.dashboard.put",
        side_effect=requests.exceptions.ConnectionError("dashboard unreachable"),
    )

    assert bot.post_qem({"incident": 1, "status": "passed"}, test_api) is False

    assert f"Dashboard update failed for {test_api}: dashboard request error" in caplog.text
    assert "Payload: {'incident': 1}" in caplog.text


@responses.activate
@pytest.mark.usefixtures("mock_runtime", "mock_openqa_passed")
def test_post_qem_http_error_returns_false(
    mocked_openqa_bot: Namespace, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    bot = OpenQABot(mocked_openqa_bot)
    bot.openqa = mocker.Mock(spec=OpenQAInterface)
    test_api = "api/jobs/incident/1"
    responses.add(
        responses.PUT,
        f"{settings.qem_dashboard_url}{test_api}",
        body="invalid incident",
        status=400,
    )

    assert bot.post_qem({"incident": 1}, test_api) is False

    assert f"Dashboard update failed for {test_api}: Status 400" in caplog.text
    assert "invalid incident" in caplog.text


@responses.activate
@pytest.mark.usefixtures("mock_runtime", "mock_openqa_passed")
def test_post_qem_non_json_response(
    mocked_openqa_bot: Namespace, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    bot = OpenQABot(mocked_openqa_bot)
    bot.openqa = mocker.Mock(spec=OpenQAInterface)
    test_api = "api/jobs/incident/1"
    responses.add(
        responses.PUT,
        f"{settings.qem_dashboard_url}{test_api}",
        body="not json",
        status=200,
        content_type="text/plain",
    )

    assert bot.post_qem({"incident": 1}, test_api) is True

    assert "Database ID unknown" in caplog.text


@responses.activate
@pytest.mark.usefixtures("mock_runtime", "mock_openqa_passed")
def test_post_qem_json_response_without_id(
    mocked_openqa_bot: Namespace, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    bot = OpenQABot(mocked_openqa_bot)
    bot.openqa = mocker.Mock(spec=OpenQAInterface)
    test_api = "api/jobs/incident/1"
    responses.add(responses.PUT, f"{settings.qem_dashboard_url}{test_api}", json={"ok": True})

    assert bot.post_qem({"incident": 1}, test_api) is True

    assert "Database ID unknown" in caplog.text


def test_future_result_returns_value() -> None:
    future: Future[bool] = Future()
    future.set_result(True)

    assert OpenQABot._future_result(future) is True  # ruff: ignore[private-member-access]


def test_future_result_logs_unexpected_error(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    future: Future[bool] = Future()
    future.set_exception(RuntimeError("boom"))

    assert OpenQABot._future_result(future) is False  # ruff: ignore[private-member-access]

    assert "Unexpected error while posting a job" in caplog.text


@responses.activate
@pytest.mark.usefixtures("mock_runtime", "mock_openqa_passed")
def test_failed_dashboard_update_returns_nonzero(
    mocked_openqa_bot: Namespace, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    bot = OpenQABot(mocked_openqa_bot)
    bot.openqa = mocker.Mock(spec=OpenQAInterface)
    responses.add(responses.PUT, f"{settings.qem_dashboard_url}bar", status=500)

    assert bot() == 1

    assert "Dashboard update failed for 1 of 1 jobs" in caplog.text


class MainTestError(Exception):
    """Custom exception class for main tests to satisfy ruff rules."""


def _mock_main(mocker: MockerFixture, side_effect: object) -> Mock:
    mocker.patch("openqabot.main.load_dotenv")
    mocker.patch("openqabot.main.app", side_effect=side_effect)
    mock_logger = mocker.Mock()
    mocker.patch("openqabot.main.create_logger", return_value=mock_logger)
    errorcnt.clear()
    return mock_logger


def test_main_success(mocker: MockerFixture) -> None:
    mock_app = mocker.patch("openqabot.main.app")
    mock_logger = mocker.Mock()
    mocker.patch("openqabot.main.create_logger", return_value=mock_logger)
    mocker.patch("openqabot.main.load_dotenv")

    main()

    mock_app.assert_called_once()


def test_main_retry_success(mocker: MockerFixture) -> None:
    mocker.patch.object(settings, "app_max_retries", 3)
    mocker.patch.object(settings, "app_backoff_factor", 1)
    mock_sleep = mocker.Mock()
    mocker.patch.object(main_module, "time", SimpleNamespace(sleep=mock_sleep))

    call_count = 0

    def side_effect() -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            msg = "Test error"
            raise MainTestError(msg)

    mock_logger = _mock_main(mocker, side_effect)

    main()

    assert call_count == 2
    mock_sleep.assert_called_once_with(1)
    assert mock_logger.warning.call_args_list[0].args[0].startswith("attempt %d/%d failed")


def test_main_gives_up_with_clear_error(mocker: MockerFixture) -> None:
    mocker.patch.object(settings, "app_max_retries", 2)
    mocker.patch.object(settings, "app_backoff_factor", 0)
    mocker.patch.object(settings, "app_same_error_limit", 5)
    mock_sleep = mocker.Mock()
    mocker.patch.object(main_module, "time", SimpleNamespace(sleep=mock_sleep))

    def side_effect() -> None:
        msg = "persistent failure"
        raise MainTestError(msg)

    mock_logger = _mock_main(mocker, side_effect)

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 1
    assert any("giving up after %s attempt(s)" in str(call) for call in mock_logger.error.call_args_list)
    assert mock_sleep.call_count == 1


@pytest.mark.parametrize(
    ("retries", "raised", "expected_code", "interrupted"),
    [
        (1, KeyboardInterrupt(), 1, "Interrupted by user"),
        (1, SystemExit(130), 1, "Interrupted by SIGINT before completing the command"),
        (1, SystemExit(3), 3, None),
        (3, SystemExit(130), 1, "Interrupted by SIGINT before completing the command"),
    ],
)
def test_main_reports_interruption(
    mocker: MockerFixture, retries: int, raised: BaseException, expected_code: int, interrupted: str | None
) -> None:
    mocker.patch.object(settings, "app_max_retries", retries)
    mocker.patch.object(settings, "app_backoff_factor", 0)
    mock_logger = _mock_main(mocker, raised)

    with pytest.raises(SystemExit) as exc_info:
        main()

    messages = [call.args[0] for call in mock_logger.info.call_args_list]
    interrupted_messages = [m for m in messages if "Interrupted" in m]
    assert interrupted_messages == ([interrupted] if interrupted else [])
    assert exc_info.value.code == expected_code


def test_main_exception_limit_reraise(mocker: MockerFixture) -> None:
    mocker.patch.object(settings, "app_max_retries", 15)
    mocker.patch.object(settings, "app_backoff_factor", 0)
    mocker.patch.object(settings, "app_same_error_limit", 2)
    mocker.patch.object(main_module, "time", SimpleNamespace(sleep=mocker.Mock()))

    def side_effect() -> None:
        msg = "Persistent error"
        raise MainTestError(msg)

    mock_logger = _mock_main(mocker, side_effect)

    with pytest.raises(MainTestError, match="Persistent error"):
        main()

    assert len(errorcnt) == 1
    assert next(iter(errorcnt.values())) == 3
    assert any("error limit %s hit" in str(call) for call in mock_logger.error.call_args_list)


def _raise_key_error() -> None:
    key = "number"
    raise KeyError(key)


def _raise_connection_error() -> None:
    msg = "connection reset"
    raise ConnectionError(msg)


def _raise_value_error() -> None:
    msg = "Expecting value"
    raise ValueError(msg)


def _raise_wrapped(raiser: Callable[[], None]) -> None:
    try:
        raiser()
    except Exception as ex:
        msg = "fetch failed"
        raise MainTestError(msg) from ex


@pytest.mark.parametrize(
    ("raisers", "expected_buckets"),
    [
        ((_raise_connection_error, _raise_value_error), 2),
        ((_raise_connection_error, _raise_connection_error), 1),
    ],
)
def test_handle_exception_separates_distinct_causes(
    mocker: MockerFixture, raisers: tuple[Callable[[], None], ...], expected_buckets: int
) -> None:
    mock_log = mocker.Mock()
    errorcnt.clear()

    for raiser in raisers:
        with pytest.raises(MainTestError) as exc_info:
            _raise_wrapped(raiser)

        main_module._handle_exception(exc_info.value, mock_log)  # ruff: ignore[private-member-access]

    assert len(errorcnt) == expected_buckets


def test_handle_exception_reports_error_with_traceback(mocker: MockerFixture) -> None:
    mock_log = mocker.Mock()
    errorcnt.clear()
    with pytest.raises(KeyError) as exc_info:
        _raise_key_error()

    main_module._handle_exception(exc_info.value, mock_log)  # ruff: ignore[private-member-access]

    report = mock_log.error.call_args_list[0]
    assert report.args[1] == "KeyError"
    assert str(report.args[2]) == "'number'"
    assert report.kwargs["exc_info"] is exc_info.value
    assert mock_log.error.call_count == 1
