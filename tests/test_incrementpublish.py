# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test publication of product increment requests."""

from __future__ import annotations

import logging
from argparse import Namespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest
import requests
import responses

from openqabot.config import settings
from openqabot.incrementpublish import MAX_FAILED_WRITES, PUBLISH_FAILURE_EXIT_CODE, IncrementPublisher
from openqabot.loader.incrementconfig import IncrementConfig
from openqabot.types.increment import ApprovalStatus, BuildInfo

from .helpers import prepare_approver

if TYPE_CHECKING:
    import osc.core
    from pytest_mock import MockerFixture

    from openqabot.incrementapprover import IncrementApprover


def _response(status_code: int = 200, json_data: Any = None, text: str = "") -> MagicMock:
    response = MagicMock(spec=requests.Response)
    response.status_code = status_code
    response.text = text
    response.json.return_value = json_data
    return response


def _job(job_id: int, status: str, **overrides: Any) -> dict[str, Any]:
    job: dict[str, Any] = {
        "id": job_id,
        "status": status,
        "name": f"job-{job_id}",
        "group": "Maintenance: SLES 16 Core Incidents",
        "group_id": 10,
        "distri": "sle",
        "flavor": "Online-Increments",
        "version": "16.0",
        "arch": "x86_64",
        "build": "PI-1",
    }
    job.update(overrides)
    return job


def _status(
    *,
    publish: bool = True,
    jobs: list[dict[str, Any]] | None = None,
    approved: bool = False,
    priority: int = 0,
    packages: set[str] | None = None,
    project: str = "OBS:PROJECT:TEST",
    request_id: int = 42,
    obs_url: str = "",
) -> ApprovalStatus:
    return ApprovalStatus(
        cast("osc.core.Request", Namespace(reqid=request_id)),
        ok_jobs=set(),
        reasons_to_disapprove=[],
        processed_jobs=set(),
        builds=set(),
        jobs=[],
        obs_url=obs_url,
        publish=publish,
        collected_jobs=jobs or [],
        approved=approved,
        priority=priority,
        packages=packages or set(),
        project=project,
    )


def test_empty_publication_does_nothing(mocker: MockerFixture) -> None:
    mock_patch = mocker.patch("openqabot.incrementpublish.dashboard.patch")

    assert IncrementPublisher([_status(publish=False, jobs=[_job(1, "failed")])])() is True
    mock_patch.assert_not_called()


def test_enabled_publication_with_no_open_requests_syncs_empty_list(mocker: MockerFixture) -> None:
    mock_patch = mocker.patch("openqabot.incrementpublish.dashboard.patch", return_value=_response())
    mock_put = mocker.patch("openqabot.incrementpublish.dashboard.put")
    mock_get = mocker.patch("openqabot.incrementpublish.dashboard.get_json")

    assert IncrementPublisher([], enabled=True)() is True

    mock_patch.assert_called_once_with(
        "api/incidents",
        headers=settings.dashboard_token_dict,
        params={"type": "increment"},
        json=[],
    )
    mock_put.assert_not_called()
    mock_get.assert_not_called()


def test_dry_run_logs_payloads_without_writing(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.increment_publish")
    mock_patch = mocker.patch("openqabot.incrementpublish.dashboard.patch")
    mock_put = mocker.patch("openqabot.incrementpublish.dashboard.put")
    mock_get = mocker.patch("openqabot.incrementpublish.dashboard.get_json")
    status = _status(jobs=[_job(1, "failed")], approved=True, priority=780, packages={"SLES-16.0"})

    assert IncrementPublisher([status], dry=True)() is True

    mock_patch.assert_not_called()
    mock_put.assert_not_called()
    mock_get.assert_not_called()
    assert "Dry run: would publish increment 42" in caplog.text
    assert "'packages': ['SLES-16.0']" in caplog.text
    assert "Dry run: would publish increment settings" in caplog.text
    assert "Dry run: would publish increment job" in caplog.text


def test_publication_syncs_requests_settings_and_jobs(mocker: MockerFixture) -> None:
    mock_get = mocker.patch("openqabot.incrementpublish.dashboard.get_json")
    mock_get.side_effect = [
        [{"id": 7}],
        [{"job_id": 3}, {"job_id": 99}, {"job_id": 98, "obsolete": True}],
    ]
    mock_put = mocker.patch("openqabot.incrementpublish.dashboard.put")
    mock_put.side_effect = lambda route, **_kwargs: (
        _response(json_data={"message": "Ok", "id": 101 if _kwargs["json"]["arch"] == "aarch64" else 100})
        if route == "api/incident_settings"
        else _response(json_data={"message": "Ok"})
    )
    mock_patch = mocker.patch("openqabot.incrementpublish.dashboard.patch")
    mock_patch.return_value = _response(json_data={"message": "Ok"})
    jobs = [
        _job(4, "passed"),
        _job(3, "failed"),
        _job(2, "incomplete"),
        _job(1, "scheduled"),
        _job(5, "running", arch="aarch64"),
    ]
    status = _status(jobs=jobs, approved=True, priority=780, packages={"SLES-16.0"})

    assert IncrementPublisher([status])() is True

    incident_call = mock_patch.call_args_list[0]
    assert incident_call.args[0] == "api/incidents"
    assert incident_call.kwargs["params"] == {"type": "increment"}
    assert incident_call.kwargs["json"] == [
        {
            "number": 42,
            "rr_number": 42,
            "project": "OBS:PROJECT:TEST",
            "type": "increment",
            "packages": ["SLES-16.0"],
            "channels": [],
            "inReview": True,
            "inReviewQAM": True,
            "approved": True,
            "emu": False,
            "isActive": True,
            "embargoed": False,
            "priority": 780,
            "url": f"{settings.obs_web_url}/request/show/42",
        }
    ]
    put_routes = [call.args[0] for call in mock_put.call_args_list]
    assert put_routes[:2] == ["api/incident_settings", "api/incident_settings"]
    assert put_routes[2:] == ["api/jobs"] * 5
    job_payloads = {call.kwargs["json"]["job_id"]: call.kwargs["json"] for call in mock_put.call_args_list[2:]}
    assert [call.kwargs["json"]["job_id"] for call in mock_put.call_args_list[2:]] == [3, 2, 1, 5, 4]
    assert job_payloads[3]["status"] == "failed"
    assert job_payloads[2]["status"] == "stopped"
    assert job_payloads[1]["status"] == "waiting"
    assert job_payloads[1]["incident_settings"] == 100
    assert job_payloads[4]["status"] == "passed"
    assert job_payloads[5] == {
        "incident_settings": 101,
        "name": "job-5",
        "job_group": "Maintenance: SLES 16 Core Incidents",
        "job_id": 5,
        "group_id": 10,
        "status": "waiting",
        "distri": "sle",
        "flavor": "Online-Increments",
        "version": "16.0",
        "arch": "aarch64",
        "build": "PI-1",
    }
    obsolete_call = mock_patch.call_args_list[1]
    assert obsolete_call.args[0] == "api/jobs/99"
    assert obsolete_call.kwargs["json"] == {"obsolete": True}


def test_publication_skips_jobs_without_group_metadata(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.incrementpublish.dashboard.get_json", return_value=[])
    mock_put = mocker.patch("openqabot.incrementpublish.dashboard.put")
    mocker.patch("openqabot.incrementpublish.dashboard.patch", return_value=_response())
    job = _job(6, "failed", name=None, group=None, group_id=None)

    assert IncrementPublisher([_status(jobs=[job])])() is True
    mock_put.assert_not_called()


def test_publication_uses_custom_obs_web_url(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.incrementpublish.dashboard.get_json", return_value=[])
    mocker.patch("openqabot.incrementpublish.dashboard.put")
    mock_patch = mocker.patch("openqabot.incrementpublish.dashboard.patch", return_value=_response())

    assert IncrementPublisher([_status(obs_url="https://api.custom.obs")])() is True
    assert mock_patch.call_args_list[0].kwargs["json"][0]["url"] == ("https://build.custom.obs/request/show/42")


def test_request_sync_failure_stops_publication(mocker: MockerFixture) -> None:
    mock_patch = mocker.patch("openqabot.incrementpublish.dashboard.patch", return_value=_response(500, text="down"))
    mock_put = mocker.patch("openqabot.incrementpublish.dashboard.put")
    mock_get = mocker.patch("openqabot.incrementpublish.dashboard.get_json")

    assert IncrementPublisher([_status(jobs=[_job(1, "failed")])])() is False

    mock_patch.assert_called_once()
    mock_put.assert_not_called()
    mock_get.assert_not_called()


def test_request_exception_marks_publication_failed(mocker: MockerFixture) -> None:
    mock_patch = mocker.patch(
        "openqabot.incrementpublish.dashboard.patch", side_effect=requests.exceptions.ConnectionError("down")
    )

    assert IncrementPublisher([_status(jobs=[_job(1, "failed")])])() is False
    mock_patch.assert_called_once()


@pytest.mark.parametrize(
    ("side_effect", "expected_get_calls"),
    [
        ([requests.exceptions.ConnectionError("down")], 1),
        ([[{"id": 7}], requests.exceptions.ConnectionError("down")], 2),
    ],
    ids=["settings-read-fails", "jobs-read-fails"],
)
def test_read_failure_registers_failure_but_still_publishes(
    mocker: MockerFixture, side_effect: list[Any], expected_get_calls: int
) -> None:
    mock_get = mocker.patch("openqabot.incrementpublish.dashboard.get_json", side_effect=side_effect)
    mock_put = mocker.patch("openqabot.incrementpublish.dashboard.put")
    mock_put.side_effect = lambda route, **_kwargs: (
        _response(json_data={"id": 100}) if route == "api/incident_settings" else _response()
    )
    mock_patch = mocker.patch("openqabot.incrementpublish.dashboard.patch", return_value=_response())

    assert IncrementPublisher([_status(jobs=[_job(1, "failed")])])() is False
    assert mock_get.call_count == expected_get_calls
    assert [call.args[0] for call in mock_put.call_args_list] == ["api/incident_settings", "api/jobs"]
    assert mock_patch.call_count == 1


def test_stops_after_failed_writes(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    mocker.patch("openqabot.incrementpublish.dashboard.get_json", return_value=[])
    mock_put = mocker.patch("openqabot.incrementpublish.dashboard.put")
    mock_put.side_effect = lambda route, **_kwargs: (
        _response(json_data={"id": 100}) if route == "api/incident_settings" else _response(500, text="down")
    )
    mocker.patch("openqabot.incrementpublish.dashboard.patch", return_value=_response())
    jobs = [_job(job_id, "failed") for job_id in range(1, 6)]

    assert IncrementPublisher([_status(jobs=jobs)])() is False

    job_calls = [call for call in mock_put.call_args_list if call.args[0] == "api/jobs"]
    assert len(job_calls) == 3
    assert "stopped after 3 failed writes" in caplog.text


def test_failed_settings_skips_jobs_for_that_variant(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.incrementpublish.dashboard.get_json", return_value=[])
    mock_put = mocker.patch(
        "openqabot.incrementpublish.dashboard.put", return_value=_response(500, text="bad settings")
    )
    mocker.patch("openqabot.incrementpublish.dashboard.patch", return_value=_response())

    assert IncrementPublisher([_status(jobs=[_job(1, "failed")])])() is False

    assert [call.args[0] for call in mock_put.call_args_list] == ["api/incident_settings"]


@pytest.mark.parametrize("state", ["scheduled", "assigned", "setup", "running", "uploading"])
def test_pending_openqa_states_are_published_as_waiting(mocker: MockerFixture, state: str) -> None:
    mocker.patch("openqabot.incrementpublish.dashboard.get_json", return_value=[])
    mock_put = mocker.patch("openqabot.incrementpublish.dashboard.put")
    mock_put.side_effect = lambda route, **_kwargs: (
        _response(json_data={"id": 100}) if route == "api/incident_settings" else _response()
    )
    mocker.patch("openqabot.incrementpublish.dashboard.patch", return_value=_response())

    assert IncrementPublisher([_status(jobs=[_job(1, state)])])() is True
    job_call = next(call for call in mock_put.call_args_list if call.args[0] == "api/jobs")
    assert job_call.kwargs["json"]["status"] == "waiting"


def test_time_budget_stops_publication(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    mock_patch = mocker.patch("openqabot.incrementpublish.dashboard.patch")

    assert IncrementPublisher([_status(jobs=[_job(1, "failed")])], time_budget=-1)() is False

    mock_patch.assert_not_called()
    assert "time budget exceeded" in caplog.text


def test_failed_writes_guard_stops_each_publication_step() -> None:
    publisher = IncrementPublisher([_status(jobs=[_job(1, "failed")])])
    publisher.failed_writes = MAX_FAILED_WRITES

    assert publisher._write_response("patch", "api/incidents") is None  # ruff: ignore[private-member-access]
    assert publisher._get_json("api/incidents") is None  # ruff: ignore[private-member-access]
    assert publisher._ensure_settings(publisher.publications[0]) == {}  # ruff: ignore[private-member-access]
    publisher._publish_settings_and_jobs()  # ruff: ignore[private-member-access]
    assert publisher._write("patch", "api/incidents") is False  # ruff: ignore[private-member-access]


def test_obsolete_loop_stops_when_budget_ends(mocker: MockerFixture) -> None:
    publisher = IncrementPublisher([_status(jobs=[_job(1, "failed")])])
    mocker.patch.object(publisher, "_existing_job_ids", return_value={99})
    mocker.patch.object(
        publisher,
        "_ensure_settings",
        return_value={("16.0", "Online-Increments", "x86_64"): 100},
    )
    mocker.patch.object(publisher, "_can_continue", side_effect=[True, True, False])
    mock_write = mocker.patch.object(publisher, "_write", return_value=True)

    publisher._publish_settings_and_jobs()  # ruff: ignore[private-member-access]

    mock_write.assert_called_once()


def _prepare_publishing_approver(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    *,
    dry: bool = False,
    mock_results: bool = True,
) -> IncrementApprover:
    approver = prepare_approver(caplog)
    approver.args.dry = dry
    approver.config[0].publish_to_dashboard = True
    mocker.patch(
        "openqabot.incrementapprover.load_build_info",
        return_value={BuildInfo("sle", "SLES", "16.0", "Online-Increments", "x86_64", "139.1")},
    )
    if mock_results:
        mocker.patch.object(approver, "request_openqa_job_results", return_value=[])
    return approver


def test_approver_skips_publication_with_request_id(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    approver = _prepare_publishing_approver(caplog, mocker)
    approver.args.request_id = 42
    mock_request = mocker.Mock()
    mock_request.reqid = 42
    mock_request.actions = [Namespace(src_project="OBS:PROJECT:TEST")]
    mocker.patch("osc.core.Request.from_api", return_value=mock_request)
    mock_publish = mocker.patch("openqabot.incrementpublish.IncrementPublisher")

    assert approver() == 0
    mock_publish.assert_not_called()


def test_approver_publishes_enabled_request(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    approver = _prepare_publishing_approver(caplog, mocker)
    mock_publish = mocker.patch("openqabot.incrementpublish.IncrementPublisher")
    mock_publish.return_value.return_value = True

    assert approver() == 0

    mock_publish.assert_called_once()
    statuses = list(mock_publish.call_args.args[0])
    assert len(statuses) == 1
    assert statuses[0].project == "OBS:PROJECT:TEST"
    assert statuses[0].packages == {"SLES-16.0"}
    assert statuses[0].publish is True
    assert mock_publish.call_args.kwargs["dry"] is False
    assert mock_publish.call_args.kwargs["enabled"] is True


def test_approver_publishes_all_open_requests(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    approver = _prepare_publishing_approver(caplog, mocker)
    requests = [mocker.Mock(reqid=request_id) for request_id in (41, 42)]
    mocker.patch("openqabot.incrementapprover.find_requests_on_obs", return_value=requests)
    mock_publish = mocker.patch("openqabot.incrementpublish.IncrementPublisher")
    mock_publish.return_value.return_value = True

    assert approver() == 0
    statuses = list(mock_publish.call_args.args[0])
    assert sorted(status.request.reqid for status in statuses) == [41, 42]


def test_approver_dry_run_logs_via_publisher(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    approver = _prepare_publishing_approver(caplog, mocker, dry=True)
    mock_publish = mocker.patch("openqabot.incrementpublish.IncrementPublisher")
    mock_publish.return_value.return_value = True

    assert approver() == 0
    assert mock_publish.call_args.kwargs["dry"] is True


def test_approver_publication_failure_returns_unique_exit_code(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    approver = _prepare_publishing_approver(caplog, mocker)
    mock_publish = mocker.patch("openqabot.incrementpublish.IncrementPublisher")
    mock_publish.return_value.return_value = False

    assert approver() == PUBLISH_FAILURE_EXIT_CODE


def test_approver_catches_publication_exception(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    approver = _prepare_publishing_approver(caplog, mocker)
    mock_publish = mocker.patch("openqabot.incrementpublish.IncrementPublisher")
    mock_publish.return_value.side_effect = RuntimeError("boom")

    assert approver() == PUBLISH_FAILURE_EXIT_CODE
    assert "Increment publication failed" in caplog.text


def test_approver_approval_error_wins_over_publication_failure(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    approver = _prepare_publishing_approver(caplog, mocker)
    mocker.patch.object(approver, "process_request_for_config", return_value=1)
    mock_publish = mocker.patch("openqabot.incrementpublish.IncrementPublisher")
    mock_publish.return_value.return_value = False

    assert approver() == 1
    mock_publish.assert_called_once()


def test_approver_failed_build_listing_skips_publication(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    approver = _prepare_publishing_approver(caplog, mocker)
    mocker.patch("openqabot.incrementapprover.load_build_info", side_effect=requests.exceptions.ConnectionError("down"))
    mock_publish = mocker.patch("openqabot.incrementpublish.IncrementPublisher")
    mock_patch = mocker.patch("openqabot.incrementpublish.dashboard.patch")

    assert approver() == 1
    mock_publish.assert_not_called()
    mock_patch.assert_not_called()
    assert "Skipping increment publication because a build listing or request lookup failed" in caplog.text


def test_approver_failed_request_lookup_skips_publication(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    approver = _prepare_publishing_approver(caplog, mocker)
    mocker.patch(
        "openqabot.incrementapprover.find_requests_on_obs", side_effect=requests.exceptions.ConnectionError("down")
    )
    mock_publish = mocker.patch("openqabot.incrementpublish.IncrementPublisher")
    mock_patch = mocker.patch("openqabot.incrementpublish.dashboard.patch")

    assert approver() == 1
    mock_publish.assert_not_called()
    mock_patch.assert_not_called()
    assert "Could not read OBS requests" in caplog.text


@responses.activate
@pytest.mark.usefixtures("fake_ok_jobs")
def test_approver_approves_even_with_dashboard_down(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    approver = _prepare_publishing_approver(caplog, mocker, mock_results=False)
    mocker.patch(
        "openqabot.incrementpublish.dashboard.patch", side_effect=requests.exceptions.ConnectionError("dashboard down")
    )
    mock_change = mocker.patch("osc.core.change_review_state")

    assert approver() == PUBLISH_FAILURE_EXIT_CODE
    mock_change.assert_called_once()
    assert next(iter(approver.requests_to_approve.values())).approved is True


def test_publish_to_dashboard_config_defaults_to_off() -> None:
    config = IncrementConfig(distri="sle", version="16.0", flavor="Online-Increments")
    assert config.publish_to_dashboard is False
