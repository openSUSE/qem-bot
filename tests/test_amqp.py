# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test AMQP."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
import responses
from openqa_client.exceptions import OpenQAClientError

from openqabot import dashboard
from openqabot.amqp import AMQP
from openqabot.config import DEFAULT_SUBMISSION_TYPE, settings
from openqabot.errors import JobNotFoundError

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from pytest_mock import MockerFixture

    from openqabot.types.types import Data


fake_job_done = "suse.openqa.job.done"


@pytest.fixture
def args() -> SimpleNamespace:
    return SimpleNamespace(
        dry=True,
        token="ToKeN",
        url="amqp://localhost",
        gitea_token=None,
    )


@pytest.fixture
def amqp(args: SimpleNamespace) -> AMQP:
    return AMQP(args)


@pytest.fixture
def qem_project_job(mocker: MockerFixture) -> None:
    """Make the openQA job lookup return a QEM dashboard project."""
    mocker.patch(
        "openqabot.openqa.OpenQAInterface.get_single_job",
        return_value={"settings": {"QEM_DASHBOARD_PROJECT": "SUSE:Maintenance:42"}},
    )


def test_handling_aggregate_full_coverage(args: SimpleNamespace, mocker: MagicMock) -> None:
    mock_listener_class = mocker.patch("openqabot.amqp.AMQPListener")
    amqp = AMQP(args)
    result = amqp()
    mock_listener_class.return_value.listen.assert_called_once()
    assert result == 0


@pytest.mark.parametrize(
    ("build", "expected_type", "expected_id"),
    [
        (f":{DEFAULT_SUBMISSION_TYPE}:33222:emacs", DEFAULT_SUBMISSION_TYPE, 33222),
        (":33222:emacs", DEFAULT_SUBMISSION_TYPE, 33222),
        (":gitea:123:foo", "gitea", 123),
    ],
)
def test_on_message_parsing(
    amqp: AMQP, mocker: MockerFixture, build: str, expected_type: str, expected_id: int
) -> None:
    mock_handle = mocker.patch.object(amqp, "handle_submission")
    message = {"BUILD": build}

    amqp.on_message(message, fake_job_done)

    mock_handle.assert_called_once_with(expected_id, expected_type, message)


@responses.activate
def test_handling_aggregate(caplog: pytest.LogCaptureFixture, amqp: AMQP) -> None:
    caplog.set_level(logging.DEBUG)
    amqp.on_message({"BUILD": "12345678-9"}, fake_job_done)

    assert "Aggregate 12345678-9: openQA build finished" in caplog.messages  # currently noop


def test_on_message_bad_routing_key(caplog: pytest.LogCaptureFixture, amqp: AMQP) -> None:
    caplog.set_level(logging.DEBUG)
    fake_job_fail = "suse.openqa.job.fail"
    amqp.on_message({"BUILD": "12345678-9"}, fake_job_fail)
    assert not caplog.text


def test_on_message_no_build(caplog: pytest.LogCaptureFixture, amqp: AMQP) -> None:
    caplog.set_level(logging.DEBUG)
    amqp.on_message({"NOBUILD": "12345678-9"}, fake_job_done)
    assert not caplog.text


def test_on_message_bad_build(caplog: pytest.LogCaptureFixture, amqp: AMQP) -> None:
    caplog.set_level(logging.DEBUG)
    amqp.on_message({"BUILD": "badbuild"}, fake_job_done)
    assert not caplog.text


@responses.activate
def test_on_message_clears_dashboard_get_cache(amqp: AMQP) -> None:
    route = "api/incidents/42"
    responses.add(method="GET", url=settings.dashboard_url(route), json={"number": 42})

    assert dashboard.get_json(route) == {"number": 42}

    # Any handled message must drop the cached GET so the next read hits the dashboard.
    amqp.on_message({"NOBUILD": "12345678-9"}, fake_job_done)

    assert dashboard.get_json(route) == {"number": 42}
    assert len(responses.calls) == 2


@responses.activate
@pytest.mark.usefixtures("qem_project_job")
def test_handle_submission_value_error(caplog: pytest.LogCaptureFixture, mocker: MockerFixture, amqp: AMQP) -> None:
    caplog.set_level(logging.DEBUG)
    mocker.patch("openqabot.amqp.get_submission_settings_data", side_effect=ValueError)
    amqp.handle_submission(33222, DEFAULT_SUBMISSION_TYPE, {"id": 1})
    assert not caplog.text


@pytest.mark.usefixtures("qem_project_job")
def test_handle_submission_updates_dashboard_entry(mocker: MockerFixture, amqp: AMQP) -> None:
    mocker.patch("openqabot.approver.get_single_submission")
    mocker.patch("openqabot.amqp.get_submission_settings_data", return_value=[0])
    mocker.patch("openqabot.amqp.compare_submission_data", return_value=True)
    mocker.patch("openqabot.openqa.OpenQAInterface.get_jobs", return_value=[0])
    fetch_openqa_results_mock = mocker.patch("openqabot.amqp.AMQP.fetch_openqa_results", return_value=True)

    amqp.handle_submission(42, DEFAULT_SUBMISSION_TYPE, {"id": 1})
    fetch_openqa_results_mock.assert_called()


@pytest.mark.usefixtures("qem_project_job")
def test_handle_submission_exception(mocker: MockerFixture, amqp: AMQP) -> None:
    mocker.patch("openqabot.amqp.get_submission_settings_data", side_effect=Exception("error"))
    with pytest.raises(Exception, match="error"):
        amqp.handle_submission(42, DEFAULT_SUBMISSION_TYPE, {"id": 1})


@pytest.mark.usefixtures("qem_project_job")
def test_handle_submission_not_matching_data(mocker: MockerFixture, amqp: AMQP) -> None:
    mocker.patch("openqabot.approver.get_single_submission")
    mocker.patch("openqabot.amqp.get_submission_settings_data", return_value=[0])
    mocker.patch("openqabot.amqp.compare_submission_data", return_value=False)
    fetch_openqa_results_mock = mocker.patch("openqabot.amqp.AMQP.fetch_openqa_results")

    amqp.handle_submission(42, DEFAULT_SUBMISSION_TYPE, {"id": 1})
    fetch_openqa_results_mock.assert_not_called()


def test_handle_submission_no_project_from_message(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture, amqp: AMQP
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.amqp")
    get_settings = mocker.patch("openqabot.amqp.get_submission_settings_data")

    # The job.done message carries no id, so the project cannot be recovered.
    amqp.handle_submission(42, DEFAULT_SUBMISSION_TYPE, {})

    assert "Job.done message without a job id, cannot determine its project" in caplog.text
    get_settings.assert_not_called()


def test_handle_submission_project_lookup_empty(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture, amqp: AMQP
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.amqp")
    mocker.patch("openqabot.openqa.OpenQAInterface.get_single_job", return_value=None)
    get_settings = mocker.patch("openqabot.amqp.get_submission_settings_data")

    amqp.handle_submission(42, DEFAULT_SUBMISSION_TYPE, {"id": 7})

    assert "openQA returned no data for job 7, cannot determine its project" in caplog.text
    get_settings.assert_not_called()


def test_handle_submission_project_lookup_job_not_found(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture, amqp: AMQP
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.amqp")
    mocker.patch(
        "openqabot.openqa.OpenQAInterface.get_single_job",
        side_effect=JobNotFoundError(7),
    )
    get_settings = mocker.patch("openqabot.amqp.get_submission_settings_data")

    amqp.handle_submission(42, DEFAULT_SUBMISSION_TYPE, {"id": 7})

    assert "Job 7 not found on openQA, cannot determine its project" in caplog.text
    get_settings.assert_not_called()


def test_handle_submission_project_lookup_api_error(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture, amqp: AMQP
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.amqp")
    mocker.patch(
        "openqabot.openqa.OpenQAInterface.get_single_job",
        side_effect=OpenQAClientError("openQA is down"),
    )
    get_settings = mocker.patch("openqabot.amqp.get_submission_settings_data")

    amqp.handle_submission(42, DEFAULT_SUBMISSION_TYPE, {"id": 7})

    assert "openQA API error when fetching job 7, cannot determine its project" in caplog.text
    get_settings.assert_not_called()


def test_handle_submission_project_lookup_missing_setting(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture, amqp: AMQP
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.amqp")
    mocker.patch(
        "openqabot.openqa.OpenQAInterface.get_single_job",
        return_value={"settings": {"FOO": "bar"}},
    )
    get_settings = mocker.patch("openqabot.amqp.get_submission_settings_data")

    amqp.handle_submission(42, DEFAULT_SUBMISSION_TYPE, {"id": 7})

    assert "Job 7 has no QEM_DASHBOARD_PROJECT, cannot determine its project" in caplog.text
    get_settings.assert_not_called()


def test_fetch_openqa_results_calls_post_result(mocker: MockerFixture, amqp: AMQP) -> None:
    job = {"id": 42}
    r = {"job_id": 42}
    message = job

    mocker.patch("openqabot.amqp.AMQP.filter_jobs", return_value=True)
    normalize_data_mock = mocker.patch("openqabot.amqp.AMQP.normalize_data_safe", return_value=r)
    post_result_mock = mocker.patch("openqabot.amqp.AMQP.post_result")
    get_jobs_mock = mocker.patch("openqabot.openqa.OpenQAInterface.get_jobs", return_value=[job])

    amqp.fetch_openqa_results(cast("Data", {}), message)
    post_result_mock.assert_called_once_with(r)
    normalize_data_mock.assert_called_once_with({}, job)
    get_jobs_mock.assert_called_once_with({})


def test_fetch_openqa_results_unfiltered(mocker: MockerFixture, amqp: AMQP) -> None:
    job = {"id": 42}
    message = job

    mocker.patch("openqabot.amqp.AMQP.filter_jobs", return_value=False)
    post_result_mock = mocker.patch("openqabot.amqp.AMQP.post_result")
    mocker.patch("openqabot.openqa.OpenQAInterface.get_jobs", return_value=[job])

    amqp.fetch_openqa_results(cast("Data", {}), message)
    post_result_mock.assert_not_called()


def test_fetch_openqa_results_key_error(mocker: MockerFixture, amqp: AMQP) -> None:
    job = {"id": 42}
    message = job

    mocker.patch("openqabot.amqp.AMQP.filter_jobs", return_value=True)
    mocker.patch("openqabot.amqp.AMQP.normalize_data_safe", return_value=None)
    post_result_mock = mocker.patch("openqabot.amqp.AMQP.post_result")
    mocker.patch("openqabot.openqa.OpenQAInterface.get_jobs", return_value=[job])

    amqp.fetch_openqa_results(cast("Data", {}), message)
    post_result_mock.assert_not_called()


def test_fetch_openqa_results_no_id(mocker: MockerFixture, amqp: AMQP) -> None:
    job = {"id": 42}
    r = {"job_id": 42}
    message = {"id": 43}

    mocker.patch("openqabot.amqp.AMQP.filter_jobs", return_value=True)
    mocker.patch("openqabot.amqp.AMQP.normalize_data_safe", return_value=r)
    post_result_mock = mocker.patch("openqabot.amqp.AMQP.post_result")
    mocker.patch("openqabot.openqa.OpenQAInterface.get_jobs", return_value=[job])

    amqp.fetch_openqa_results(cast("Data", {}), message)
    post_result_mock.assert_not_called()
