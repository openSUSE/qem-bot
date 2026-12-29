# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test OpenQA Client."""

import json
import logging
import re
from typing import Any, cast
from unittest.mock import patch

import pytest
import requests
import responses
from openqa_client.exceptions import ConnectionError as OpenQAConnectionError
from openqa_client.exceptions import RequestError
from pytest_mock import MockerFixture
from responses import matchers

from openqabot.config import settings
from openqabot.errors import JobNotFoundError, PostOpenQAError
from openqabot.openqa import OpenQAInterface as oQAI


@pytest.fixture
def fake_osd_rsp(fake_openqa_url: str) -> None:
    responses.add(
        responses.POST,
        re.compile(fake_openqa_url),
        json={"bar": "foo"},
        status=200,
    )


@pytest.fixture
def fake_responses_failing_job_update() -> None:
    responses.add(
        responses.PATCH,
        f"{settings.qem_dashboard_url}api/jobs/42",
        body="updated job",
        status=200,
        match=[matchers.json_params_matcher({"obsolete": False})],  # should *not* match
    )
    responses.add(
        responses.PATCH,
        f"{settings.qem_dashboard_url}api/jobs/42",
        body="job not found",  # we pretend the job update fails
        status=404,
        match=[matchers.json_params_matcher({"obsolete": True})],
    )


@pytest.mark.parametrize(
    ("return_or_schedule", "setting_enabled", "expect_flag"),
    [
        (False, True, False),
        (True, False, False),
        (True, True, True),
    ],
)
@responses.activate
def test_post_iso_return_or_schedule_flag(
    mocker: MockerFixture,
    fake_openqa_url: str,
    *,
    return_or_schedule: bool,
    setting_enabled: bool,
    expect_flag: bool,
) -> None:
    mocker.patch.object(settings, "return_or_schedule", new=setting_enabled)
    responses.add(responses.POST, re.compile(fake_openqa_url), json={"scheduled_product_id": 42}, status=200)
    client = oQAI()
    client.retries = 0
    result = client.post_iso({"foo": "bar"}, return_or_schedule=return_or_schedule)
    assert result == {"scheduled_product_id": 42}
    assert responses.calls
    body = str(responses.calls[0].request.body)
    assert ("_RETURN_OR_SCHEDULE=1" in body) is expect_flag


def test_post_iso_reused_error_is_returned(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.openqa")
    mocker.patch.object(settings, "return_or_schedule", new=True)
    client = oQAI()
    client.retries = 0
    reused = {
        "scheduled_product_id": 7,
        "reused": True,
        "status": "fatal_error",
        "error": "no templates found for product sle-16.0-x86_64",
    }
    error = RequestError("POST", "no.where", 400, json.dumps(reused))
    with patch("openqabot.openqa.OpenQA_Client.openqa_request", side_effect=error):
        result = client.post_iso({"foo": "bar"}, return_or_schedule=True)
    assert result == reused
    assert any("openQA reused scheduled product 7" in msg for msg in caplog.messages)


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        json.dumps({"reused": False}),
    ],
)
def test_post_iso_unusable_error_payload_raises(mocker: MockerFixture, text: str) -> None:
    mocker.patch.object(settings, "return_or_schedule", new=True)
    client = oQAI()
    client.retries = 0
    error = RequestError("POST", "no.where", 400, text)
    with patch("openqabot.openqa.OpenQA_Client.openqa_request", side_effect=error), pytest.raises(PostOpenQAError):
        client.post_iso({"foo": "bar"}, return_or_schedule=True)


@responses.activate
def test_post_job_failed(caplog: pytest.LogCaptureFixture, fake_openqa_url: str) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.openqa")
    client = oQAI()
    client.retries = 0
    with pytest.raises(PostOpenQAError):
        client.post_iso({"foo": "bar"})

    assert f"openqa-cli api --host {fake_openqa_url} -X post isos foo=bar" in caplog.messages
    error = RequestError("POST", "no.where", 500, "no text")
    with patch("openqabot.openqa.OpenQA_Client.openqa_request", side_effect=error), pytest.raises(PostOpenQAError):
        client.post_iso({"foo": "bar"})
    assert any("openQA API error" in m for m in caplog.messages)
    assert any("Job POST failed for settings" in m for m in caplog.messages)


def test_post_job_no_templates_is_skipped(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.openqa")
    client = oQAI()
    client.retries = 0
    text = '{"count":0,"error":"no templates found for product sle-16.0-x86_64"}'
    error = RequestError("POST", "no.where", 404, text)
    with patch("openqabot.openqa.OpenQA_Client.openqa_request", side_effect=error):
        client.post_iso({"foo": "bar"})  # must not raise PostOpenQAError
    assert any("no openQA templates for product" in m for m in caplog.messages)
    assert not any("Traceback" in m for m in caplog.messages)


@responses.activate
@pytest.mark.usefixtures("fake_osd_rsp")
def test_post_job_passed(caplog: pytest.LogCaptureFixture, fake_openqa_url: str) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.openqa")
    client = oQAI()
    client.post_iso({"foo": "bar"})

    assert f"openqa-cli api --host {fake_openqa_url} -X post isos foo=bar" in caplog.messages
    assert len(responses.calls) == 1
    assert responses.calls
    calls = cast("Any", responses.calls)
    assert calls[0].request.headers["User-Agent"] == "python-OpenQA_Client/qem-bot/1.0.0"
    assert calls[0].response.json() == {"bar": "foo"}


@responses.activate
@pytest.mark.usefixtures("fake_responses_failing_job_update")
def test_handle_job_not_found(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.openqa")
    client = oQAI()
    client.handle_job_not_found(42)
    assert len(caplog.messages) == 2
    assert len(responses.calls) == 1
    assert "Job 42 not found on openQA, marking as obsolete on dashboard" in caplog.messages
    assert any("job not found" in m for m in caplog.messages)  # the 404 fixture is supposed to match


def test_get_methods_handle_errors_gracefully() -> None:
    client = oQAI()
    error = RequestError("GET", "no.where", 500, "no text")
    with patch("openqabot.openqa.OpenQA_Client.openqa_request", side_effect=error):
        assert client.get_job_comments(42) == []
        assert not client.get_single_job(42)
        assert client.get_jobs_by_ids([1, 2]) == []
        assert client.get_older_jobs(42, 0) == {"data": []}


def test_get_single_job_raise_errors_job_not_found() -> None:
    client = oQAI()
    error = RequestError("GET", "no.where", 404, "not found")
    with (
        patch("openqabot.openqa.OpenQA_Client.openqa_request", side_effect=error),
        pytest.raises(JobNotFoundError, match="Job 42 not found on openQA"),
    ):
        client.get_single_job(42, raise_errors=True)


def test_get_single_job_raise_errors_other_error() -> None:
    client = oQAI()
    error = RequestError("GET", "no.where", 500, "no text")
    with (
        patch("openqabot.openqa.OpenQA_Client.openqa_request", side_effect=error),
        pytest.raises(RequestError),
    ):
        client.get_single_job(42, raise_errors=True)


@responses.activate
def test_get_jobs_by_ids(fake_openqa_url: str) -> None:
    client = oQAI()
    mock_jobs = [{"id": 1}, {"id": 2}]
    responses.add(
        responses.GET,
        f"{fake_openqa_url}/api/v1/jobs",
        json={"jobs": mock_jobs},
        status=200,
        match=[matchers.query_param_matcher({"ids": "1,2"})],
    )

    assert client.get_jobs_by_ids([2, 1, 2]) == mock_jobs
    assert client.get_jobs_by_ids([]) == []


def test_get_job_comments_request_exception(caplog: pytest.LogCaptureFixture) -> None:
    client = oQAI()
    with patch(
        "openqabot.openqa.OpenQA_Client.openqa_request",
        side_effect=requests.exceptions.RequestException("Request failed"),
    ):
        assert client.get_job_comments(42) == []
    assert "openQA API error when fetching comments for job 42" in caplog.text


def test_is_in_devel_group_allow_development_groups() -> None:
    """Test is_in_devel_group when allow_development_groups is True."""
    client = oQAI()
    # Settings expects a string or None
    with patch("openqabot.config.settings.allow_development_groups", "1"):
        # Should return False regardless of group name if allowed
        assert not client.is_in_devel_group({"group": "Devel Group"})
        assert not client.is_in_devel_group({"group": "Production"})


def test_is_in_devel_group_no_group_id() -> None:
    """Test is_in_devel_group when no group_id is present and not matching name."""
    client = oQAI()
    with patch("openqabot.config.settings.allow_development_groups", None):
        # No group_id and no "Devel"/"Test" in name -> should return False
        assert not client.is_in_devel_group({"group": "Production"})
        # No group_id but "Devel" in name -> should return True
        assert client.is_in_devel_group({"group": "Devel Group"})


@responses.activate
def test_get_job_group_info_success(fake_openqa_url: str) -> None:
    """Test get_job_group_info returns group data on success."""
    group_data = [{"id": 42, "name": "TestGroup", "description": "Test description"}]
    responses.add(
        responses.GET,
        f"{fake_openqa_url}/api/v1/job_groups/42",
        json=group_data,
        status=200,
    )
    client = oQAI()
    result = client.get_job_group_info(42)
    assert result == {"id": 42, "name": "TestGroup", "description": "Test description"}


@responses.activate
def test_get_job_group_info_empty_response(fake_openqa_url: str) -> None:
    """Test get_job_group_info returns None on empty response."""
    responses.add(responses.GET, f"{fake_openqa_url}/api/v1/job_groups/42", json=[], status=200)
    client = oQAI()
    result = client.get_job_group_info(42)
    assert result is None


@responses.activate
def test_get_job_group_info_error(fake_openqa_url: str, caplog: pytest.LogCaptureFixture) -> None:
    """Test get_job_group_info returns None on API error."""
    caplog.set_level(logging.ERROR, logger="bot.openqa")
    responses.add(
        responses.GET,
        f"{fake_openqa_url}/api/v1/job_groups/42",
        json={"error": "not found"},
        status=404,
    )
    client = oQAI()
    result = client.get_job_group_info(42)
    assert result is None
    assert "openQA API error when fetching job group 42" in caplog.text


@pytest.fixture
def fake_job_group_10_api(fake_openqa_url: str) -> None:
    """Mock openQA job group 10."""
    responses.add(
        responses.GET,
        f"{fake_openqa_url}/api/v1/job_groups/10",
        json=[{"parent_id": 50}],
        status=200,
    )


@responses.activate
@pytest.mark.usefixtures("fake_job_group_10_api")
def test_enrich_job_info() -> None:
    """Test enrich_job_info with various inputs."""
    job_map = {
        1: {
            "id": 1,
            "group": "Group1",
            "group_id": 10,
            "distri": "dist",
            "version": "1.0",
            "build": "123",
        },
        2: {
            "id": 2,
            "group": "Devel: Test",
            "group_id": 11,
            "distri": "dist",
            "version": "1.0",
            "build": "123",
        },
    }

    # Successful enrichment (filters out job 2 because it's in a devel group)
    info = {"job_ids": [1, 2], "other": "data"}
    client = oQAI()
    enriched = client.enrich_job_info(info, job_map)
    assert enriched["job_ids"] == [1]
    assert enriched["group"] == "Group1"
    assert enriched["group_id"] == 10
    assert enriched["distri"] == "dist"
    assert enriched["other"] == "data"

    # Only devel jobs in job_ids
    info_devel_only = {"job_ids": [2], "other": "data"}
    enriched_devel_only = client.enrich_job_info(info_devel_only, job_map)
    assert enriched_devel_only["job_ids"] == [2]
    assert enriched_devel_only["group"] == "Devel: Test"
    assert enriched_devel_only["group_id"] == 11

    # Missing job_ids
    info2 = {"other": "data"}
    assert client.enrich_job_info(info2, job_map) == info2

    # Job ID not in map
    info3 = {"job_ids": [3]}
    assert client.enrich_job_info(info3, job_map) == info3


@responses.activate
@pytest.mark.usefixtures("fake_job_group_10_api")
def test_enrich_stats() -> None:
    """Test enrich_stats properly traverses the stats structure."""
    job_map = {1: {"id": 1, "group": "G1", "group_id": 10, "distri": "d", "version": "v", "build": "b"}}
    stats = {
        "passed": {"job1": {"job_ids": [1], "result": "passed"}},
        "failed": {"job2": {"job_ids": [2], "result": "failed"}},
    }

    client = oQAI()
    enriched = client.enrich_stats(stats, job_map)
    assert enriched["passed"]["job1"]["group"] == "G1"
    assert "group" not in enriched["failed"]["job2"]


@pytest.mark.parametrize(
    ("dry", "status", "expect_applied", "expect_not_found"),
    [
        pytest.param(True, None, True, False, id="dry-run-skips-request"),
        pytest.param(False, None, True, False, id="success"),
        pytest.param(False, 404, False, True, id="job-gone-marks-obsolete"),
        pytest.param(False, 500, False, False, id="other-error-logged"),
    ],
)
def test_set_priority_outcomes(
    mocker: MockerFixture,
    *,
    dry: bool,
    status: int | None,
    expect_applied: bool,
    expect_not_found: bool,
) -> None:
    client = oQAI()
    client.dry = dry
    client.retries = 0
    request = mocker.patch("openqabot.openqa.OpenQA_Client.openqa_request")
    if status is not None:
        request.side_effect = RequestError("POST", "no.where", status, "text")
    handle_not_found = mocker.patch.object(client, "handle_job_not_found")

    assert client.set_priority(42, 60) is expect_applied
    assert request.called is (not dry)
    assert handle_not_found.called is expect_not_found


def test_set_priority_posts_prio_parameter(mocker: MockerFixture) -> None:
    client = oQAI()
    client.retries = 3
    request = mocker.patch("openqabot.openqa.OpenQA_Client.openqa_request")
    assert client.set_priority(42, 60)
    request.assert_called_once_with("POST", "jobs/42/prio", data={"prio": 60}, retries=3)


def test_set_priority_connection_error_returns_false(mocker: MockerFixture) -> None:
    client = oQAI()
    client.retries = 0
    request = mocker.patch(
        "openqabot.openqa.OpenQA_Client.openqa_request",
        side_effect=OpenQAConnectionError(requests.exceptions.ConnectionError()),
    )
    handle_not_found = mocker.patch.object(client, "handle_job_not_found")

    assert client.set_priority(42, 60) is False
    request.assert_called_once()
    handle_not_found.assert_not_called()


def test_get_scheduled_jobs_by_build_queries_and_drops_devel_groups(mocker: MockerFixture) -> None:
    client = oQAI()
    client.retries = 2
    jobs = [{"id": 1, "group_id": 10}, {"id": 2, "group_id": 20}]
    request = mocker.patch("openqabot.openqa.OpenQA_Client.openqa_request", return_value={"jobs": jobs})
    mocker.patch.object(client, "is_in_devel_group", side_effect=lambda job: job["id"] == 2)

    assert client.get_scheduled_jobs_by_build(":smelt:1:pkg", distri="SLES", version="15-SP3", flavor="AAA") == [
        {"id": 1, "group_id": 10}
    ]
    request.assert_called_once_with(
        "GET",
        "jobs",
        {
            "scope": "relevant",
            "latest": "1",
            "state": "scheduled",
            "build": ":smelt:1:pkg",
            "distri": "SLES",
            "version": "15-SP3",
            "flavor": "AAA",
            "limit": 1000,
            "offset": 0,
        },
        retries=2,
    )


def test_get_scheduled_jobs_by_build_paginates(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.openqa.SCHEDULED_JOBS_PAGE", 2)
    client = oQAI()
    pages = [{"jobs": [{"id": 1}, {"id": 2}]}, {"jobs": [{"id": 3}]}]
    request = mocker.patch("openqabot.openqa.OpenQA_Client.openqa_request", side_effect=pages)
    mocker.patch.object(client, "is_in_devel_group", return_value=False)

    jobs = client.get_scheduled_jobs_by_build(":smelt:1:pkg")
    assert jobs is not None
    assert [job["id"] for job in jobs] == [1, 2, 3]
    assert [invocation.args[2]["offset"] for invocation in request.call_args_list] == [0, 2]


def test_get_scheduled_jobs_by_build_empty_page_returns_empty(mocker: MockerFixture) -> None:
    client = oQAI()
    mocker.patch("openqabot.openqa.OpenQA_Client.openqa_request", return_value={})

    assert client.get_scheduled_jobs_by_build(":smelt:1:pkg") == []


def test_get_scheduled_jobs_by_build_ignores_non_mapping_entries(mocker: MockerFixture) -> None:
    client = oQAI()
    mocker.patch("openqabot.openqa.OpenQA_Client.openqa_request", return_value={"jobs": ["broken", {"id": 1}]})
    mocker.patch.object(client, "is_in_devel_group", return_value=False)

    assert client.get_scheduled_jobs_by_build(":smelt:1:pkg") == [{"id": 1}]


def test_get_scheduled_jobs_by_build_request_error_returns_none() -> None:
    client = oQAI()
    error = RequestError("GET", "no.where", 500, "no text")
    with patch("openqabot.openqa.OpenQA_Client.openqa_request", side_effect=error):
        assert client.get_scheduled_jobs_by_build(":smelt:1:pkg") is None


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OpenQAConnectionError(requests.exceptions.ConnectionError()), id="openqa-client-connection"),
        pytest.param(requests.exceptions.ConnectionError(), id="requests-connection"),
        pytest.param(requests.exceptions.Timeout(), id="requests-timeout"),
    ],
)
def test_get_scheduled_jobs_by_build_connection_error_returns_none(error: Exception) -> None:
    client = oQAI()
    with patch("openqabot.openqa.OpenQA_Client.openqa_request", side_effect=error):
        assert client.get_scheduled_jobs_by_build(":smelt:1:pkg") is None


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(RequestError("GET", "no.where", 500, "no text"), id="request-error"),
        pytest.param(OpenQAConnectionError(requests.exceptions.ConnectionError()), id="connection-error"),
    ],
)
def test_is_devel_group_propagates_api_error(mocker: MockerFixture, error: Exception) -> None:
    client = oQAI()
    mocker.patch("openqabot.openqa.OpenQA_Client.openqa_request", side_effect=error)

    with pytest.raises(type(error)):
        client.is_devel_group(10)


def test_get_scheduled_jobs_by_build_tolerates_group_lookup_error(mocker: MockerFixture) -> None:
    client = oQAI()
    mocker.patch("openqabot.openqa.OpenQA_Client.openqa_request", return_value={"jobs": [{"id": 1, "group_id": 10}]})
    mocker.patch.object(client, "is_in_devel_group", side_effect=RequestError("GET", "no.where", 500, "no text"))

    assert client.get_scheduled_jobs_by_build(":smelt:1:pkg") is None
