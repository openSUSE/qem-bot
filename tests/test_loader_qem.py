# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test loader QEM."""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
import requests

from openqabot import dashboard
from openqabot.config import DEFAULT_SUBMISSION_TYPE, settings
from openqabot.errors import LoaderQemError
from openqabot.loader.qem import (
    NoAggregateResultsError,
    NoSubmissionResultsError,
    get_active_submissions,
    get_aggregate_results,
    get_aggregate_settings,
    get_aggregate_settings_data,
    get_single_submission,
    get_submission_results,
    get_submission_settings,
    get_submission_settings_data,
    get_submissions,
    get_submissions_approver,
    post_job,
    update_incident_reason,
    update_job,
    update_submission,
    update_submissions,
)
from openqabot.types.submission_key import SubmissionKey
from openqabot.types.types import Data
from openqabot.utils import MAX_RESPONSE_CHARS

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.fixture
def mock_get_json(mocker: MockerFixture) -> MagicMock:
    return mocker.patch("openqabot.loader.qem.dashboard.get_json")


@pytest.fixture
def mock_patch(mocker: MockerFixture) -> MagicMock:
    return mocker.patch("openqabot.loader.qem.dashboard.patch")


@pytest.fixture
def mock_put(mocker: MockerFixture) -> MagicMock:
    return mocker.patch("openqabot.loader.qem.dashboard.put")


def test_get_submissions_simple(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [
        {
            "id": 1,
            "number": 1,
            "rr_number": 123,
            "project": "project",
            "inReview": True,
            "isActive": True,
            "inReviewQAM": True,
            "approved": False,
            "embargoed": False,
            "channels": ["SUSE:Updates:SLE-Module-Basesystem:15-SP4:x86_64"],
            "packages": ["bar"],
            "emu": False,
        }
    ]

    res = get_submissions()

    assert len(res) == 1
    assert res[0].id == 1
    mock_get_json.assert_called_once_with(
        "api/incidents", headers=settings.dashboard_token_dict, verify=not settings.insecure
    )


def test_get_submissions_skips_increment(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [
        {**_FULL_INCIDENT, "type": "smelt"},
        {**_FULL_INCIDENT, "number": 2, "rr_number": 211815, "type": "increment"},
    ]

    res = get_submissions()

    assert [submission.id for submission in res] == [1]


def test_get_submissions_single_skips_increment(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.loader.qem._get_submission", return_value={**_FULL_INCIDENT, "type": "increment"})

    assert get_submissions("increment:PRJ1:1") == []


def test_get_submissions_on_submission_returns_single_submission(mocker: MockerFixture) -> None:
    get_sub_mock = mocker.patch("openqabot.loader.qem._get_submission")
    get_submissions("git:myproject:42")
    get_sub_mock.assert_called_once_with(SubmissionKey("git", "myproject", 42))


def test_get_submissions_on_submission_error_exits(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.loader.qem._get_submission", return_value={"error": "Incident not found"})
    mock_exit = mocker.patch("sys.exit", side_effect=SystemExit)
    mock_log = mocker.patch("openqabot.loader.qem.log.error")
    with pytest.raises(SystemExit):
        get_submissions("git:myproject:42")
    mock_exit.assert_called_once_with(1)
    mock_log.assert_any_call(
        "Submission %s was not found on the QEM Dashboard or is invalid.", SubmissionKey("git", "myproject", 42)
    )


def test_get_submissions_passes_project_to_dashboard(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = {**_FULL_INCIDENT, "number": 42}

    res = get_submissions("git:myproject:42")

    assert len(res) == 1
    mock_get_json.assert_called_once_with(
        "api/incidents/42",
        headers=settings.dashboard_token_dict,
        params={"type": "git", "project": "myproject"},
    )


def test_get_submissions_invalid_submission_arg_exits() -> None:
    with pytest.raises(SystemExit):
        get_submissions("not-a-valid-submission")


def test_get_submissions_error(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = {"error": "some error"}
    with pytest.raises(LoaderQemError):
        get_submissions()


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"error": "Incident not found"}, "Incident not found"),
        (["unexpected"], "raw body"),
        (ValueError("no json"), "raw body"),
    ],
)
def test_get_submissions_not_found_error_detail(
    mock_get_json: MagicMock,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    payload: object,
    expected: str,
) -> None:
    response = mocker.Mock(status_code=HTTPStatus.NOT_FOUND)
    response.text = "raw body"
    if isinstance(payload, Exception):
        response.json.side_effect = payload
    else:
        response.json.return_value = payload
    mock_get_json.side_effect = requests.exceptions.HTTPError(response=response)
    caplog.set_level(logging.ERROR, logger="bot.loader.qem")
    mocker.patch("sys.exit", side_effect=SystemExit)

    with pytest.raises(SystemExit):
        get_submissions("git:myproject:42")

    assert f"Dashboard error details: {expected}" in caplog.text


@pytest.mark.parametrize("status_code", [HTTPStatus.INTERNAL_SERVER_ERROR, None])
def test_get_submissions_http_error_propagates(
    mock_get_json: MagicMock,
    mocker: MockerFixture,
    status_code: HTTPStatus | None,
) -> None:
    response = None if status_code is None else mocker.Mock(status_code=status_code)
    mock_get_json.side_effect = requests.exceptions.HTTPError(response=response)

    with pytest.raises(requests.exceptions.HTTPError):
        get_submissions("git:myproject:42")


def test_get_submissions_create_none(mock_get_json: MagicMock, mocker: MockerFixture) -> None:
    mock_get_json.return_value = [
        {
            "id": 1,
            "number": 1,
            "rr_number": 123,
            "project": "project",
            "inReview": True,
            "isActive": True,
            "inReviewQAM": True,
            "approved": False,
            "embargoed": False,
            "channels": ["SUSE:Updates:SLE-Module-Basesystem:15-SP4:x86_64"],
            "packages": ["bar"],
            "emu": False,
        }
    ]

    mocker.patch("openqabot.loader.qem.Submission.create", return_value=None)
    res = get_submissions()
    assert len(res) == 0


def test_get_active_submissions(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [
        {"number": 1, "project": "PRJ1", "type": "git"},
        {"number": 2, "project": "PRJ2", "type": "git"},
    ]

    res = get_active_submissions(submission_type="git")

    assert len(res) == 2
    assert set(res) == {(1, "PRJ1", "git"), (2, "PRJ2", "git")}
    mock_get_json.assert_called_once_with(
        "api/incidents", headers=settings.dashboard_token_dict, params={"type": "git"}
    )


def test_get_active_submissions_skips_increment(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [
        {"number": 1, "project": "PRJ1", "type": "git"},
        {"number": 2, "project": "PRJ2", "type": "increment"},
    ]

    res = get_active_submissions()

    assert res == [(1, "PRJ1", "git")]


def test_get_active_submissions_skips_incident_without_identity(
    mock_get_json: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.loader.qem")
    mock_get_json.return_value = [
        {"number": 1, "type": "git"},
        {"number": 2, "project": "PRJ2", "type": "git"},
    ]

    res = get_active_submissions(submission_type="git")

    assert res == [(2, "PRJ2", "git")]
    assert "Dashboard incident 1 skipped: missing identity field 'project'" in caplog.text


_FULL_INCIDENT: dict = {
    "number": 1,
    "rr_number": 123,
    "inReviewQAM": True,
    "inReview": True,
    "isActive": True,
    "approved": False,
    "embargoed": False,
    "project": "PRJ1",
    "channels": ["SUSE:Updates:SLE-Module-Development-Tools:15-SP4:x86_64"],
    "packages": ["pkg1"],
    "emu": False,
}


def test_get_submissions_approver(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [
        {**_FULL_INCIDENT, "type": "gitea", "url": "http://foo.bar", "scm_info": "foo"},
        {"number": 2, "rr_number": 124, "inReviewQAM": False},
    ]

    res = get_submissions_approver()

    assert len(res) == 1
    assert res[0].sub == 1
    assert res[0].req == 123
    assert res[0].type == "gitea"
    assert res[0].url == "http://foo.bar"
    assert res[0].scm_info == "foo"
    assert res[0].submission is not None


def test_get_submissions_approver_skips_increment(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [
        {**_FULL_INCIDENT, "type": "smelt"},
        {**_FULL_INCIDENT, "number": 2, "rr_number": 211815, "type": "increment"},
    ]

    res = get_submissions_approver()

    assert [subreq.sub for subreq in res] == [1]


def test_get_submissions_approver_skips_malformed_incident(
    mock_get_json: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.loader.qem")
    malformed = {k: v for k, v in {**_FULL_INCIDENT, "type": "gitea"}.items() if k != "project"}
    mock_get_json.return_value = [
        malformed,
        {**_FULL_INCIDENT, "type": "gitea", "url": "http://foo.bar", "scm_info": "foo"},
    ]

    res = get_submissions_approver()

    assert len(res) == 1
    assert res[0].sub == 1
    assert "skipped: missing identity field 'project'" in caplog.text


def test_get_submissions_approver_keeps_incident_without_submission_details(
    mock_get_json: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR, logger="bot.loader.qem")
    incomplete = {k: v for k, v in {**_FULL_INCIDENT, "type": "gitea"}.items() if k != "embargoed"}
    mock_get_json.return_value = [incomplete]

    res = get_submissions_approver()

    assert len(res) == 1
    assert res[0].sub == 1
    assert res[0].submission is None
    assert "has incomplete data, continuing without submission details" in caplog.text


def test_get_single_submission(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = {
        **_FULL_INCIDENT,
        "type": DEFAULT_SUBMISSION_TYPE,
        "url": "http://foo.bar",
        "scm_info": "foo_commit",
    }

    res = get_single_submission(1, "PRJ1", submission_type=DEFAULT_SUBMISSION_TYPE)

    assert len(res) == 1
    assert res[0].sub == 1
    assert res[0].req == 123
    assert res[0].type == DEFAULT_SUBMISSION_TYPE
    assert res[0].project == "PRJ1"
    assert res[0].url == "http://foo.bar"
    assert res[0].scm_info == "foo_commit"
    assert res[0].submission is not None
    mock_get_json.assert_called_once_with(
        "api/incidents/1",
        headers=settings.dashboard_token_dict,
        params={"project": "PRJ1", "type": DEFAULT_SUBMISSION_TYPE},
    )


def test_get_single_submission_skips_increment(mock_get_json: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="bot.loader.qem")
    mock_get_json.return_value = {**_FULL_INCIDENT, "type": "increment"}

    res = get_single_submission(1, "PRJ1", submission_type="increment")

    assert res == []
    assert "is missing required fields on the dashboard" in caplog.text


def test_get_single_submission_not_found(mock_get_json: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="bot.loader.qem")
    mock_get_json.return_value = {"error": "Incident not found"}

    res = get_single_submission(1, "SUSE:Maintenance:1", submission_type=DEFAULT_SUBMISSION_TYPE)

    assert res == []
    assert "not found on the dashboard" in caplog.text
    mock_get_json.assert_called_once_with(
        "api/incidents/1",
        headers=settings.dashboard_token_dict,
        params={"type": DEFAULT_SUBMISSION_TYPE, "project": "SUSE:Maintenance:1"},
    )


def test_get_single_submission_missing_required_fields(
    mock_get_json: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.loader.qem")
    mock_get_json.return_value = {"number": 1, "type": DEFAULT_SUBMISSION_TYPE}

    res = get_single_submission(1, "SUSE:Maintenance:1", submission_type=DEFAULT_SUBMISSION_TYPE)

    assert res == []
    assert "is missing required fields on the dashboard" in caplog.text


def test_get_submission_settings_no_settings(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = []

    with pytest.raises(NoSubmissionResultsError):
        get_submission_settings(1, "SUSE:Maintenance:1", submission_type=DEFAULT_SUBMISSION_TYPE)


def test_get_submission_settings_all_submissions(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [
        {"id": 1, "settings": {"RRID": 1}, "withAggregate": False},
        {"id": 2, "settings": {"RRID": 2}, "withAggregate": False},
    ]

    res = get_submission_settings(1, "SUSE:Maintenance:1", DEFAULT_SUBMISSION_TYPE, all_submissions=True)

    assert len(res) == 2
    assert res[0].id == 1
    assert res[1].id == 2


def test_get_submission_settings_multiple_rrids(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [
        {"id": 1, "settings": {"RRID": 1}, "withAggregate": False},
        {"id": 2, "settings": {"RRID": 2}, "withAggregate": False},
        {"id": 3, "settings": {}, "withAggregate": False},
    ]

    res = get_submission_settings(1, "SUSE:Maintenance:1", DEFAULT_SUBMISSION_TYPE, all_submissions=False)

    assert len(res) == 2
    assert res[0].id == 2
    assert res[1].id == 3


def test_get_submission_settings_no_rrids(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [
        {"id": 1, "settings": {}, "withAggregate": False},
        {"id": 2, "settings": {}, "withAggregate": False},
    ]

    res = get_submission_settings(1, "SUSE:Maintenance:1", DEFAULT_SUBMISSION_TYPE, all_submissions=False)

    assert len(res) == 2


def test_get_submission_settings_with_project(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [{"id": 1, "settings": {"RRID": 1}, "withAggregate": False}]

    get_submission_settings(1, "SUSE:Maintenance:1", submission_type=DEFAULT_SUBMISSION_TYPE)

    mock_get_json.assert_called_once_with(
        "api/incident_settings/1",
        headers=settings.dashboard_token_dict,
        params={"type": DEFAULT_SUBMISSION_TYPE, "project": "SUSE:Maintenance:1"},
    )


def test_get_submission_settings_data(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [
        {
            "id": 1,
            "flavor": "flavor",
            "arch": "arch",
            "settings": {"DISTRI": "distri", "BUILD": "build"},
            "version": "version",
        }
    ]

    res = get_submission_settings_data(1, "SUSE:Maintenance:1", submission_type=DEFAULT_SUBMISSION_TYPE)

    assert len(res) == 1
    assert res[0].submission == 1
    assert res[0].settings_id == 1
    assert res[0].flavor == "flavor"
    assert res[0].arch == "arch"
    assert res[0].distri == "distri"
    assert res[0].version == "version"
    assert res[0].build == "build"
    mock_get_json.assert_called_once_with(
        "api/incident_settings/1",
        headers=settings.dashboard_token_dict,
        params={"project": "SUSE:Maintenance:1", "type": DEFAULT_SUBMISSION_TYPE},
    )


def test_get_submission_settings_data_with_project(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [
        {
            "id": 1,
            "flavor": "flavor",
            "arch": "arch",
            "settings": {"DISTRI": "distri", "BUILD": "build"},
            "version": "version",
        }
    ]

    res = get_submission_settings_data(1, "SUSE:Maintenance:1", submission_type=DEFAULT_SUBMISSION_TYPE)

    assert len(res) == 1
    mock_get_json.assert_called_once_with(
        "api/incident_settings/1",
        headers=settings.dashboard_token_dict,
        params={"type": DEFAULT_SUBMISSION_TYPE, "project": "SUSE:Maintenance:1"},
    )


def test_get_submission_settings_data_error(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = {"error": "foo"}

    res = get_submission_settings_data(1, "SUSE:Maintenance:1", DEFAULT_SUBMISSION_TYPE)

    assert len(res) == 0


@pytest.mark.parametrize("status_code", [HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND])
def test_get_submission_settings_data_http_error_returns_empty(
    mock_get_json: MagicMock,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    status_code: HTTPStatus,
) -> None:
    response = mocker.Mock(status_code=status_code)
    response.json.return_value = {"error": "missing submission"}
    mock_get_json.side_effect = requests.exceptions.HTTPError(response=response)
    caplog.set_level(logging.WARNING, logger="bot.loader.qem")

    res = get_submission_settings_data(1, "SUSE:Maintenance:1", DEFAULT_SUBMISSION_TYPE)

    assert res == []
    assert f"Submission {DEFAULT_SUBMISSION_TYPE}:1 error: missing submission" in caplog.text


@pytest.mark.parametrize("status_code", [HTTPStatus.INTERNAL_SERVER_ERROR, None])
def test_get_submission_settings_data_http_error_propagates(
    mock_get_json: MagicMock,
    mocker: MockerFixture,
    status_code: HTTPStatus | None,
) -> None:
    response = None if status_code is None else mocker.Mock(status_code=status_code)
    mock_get_json.side_effect = requests.exceptions.HTTPError(response=response)

    with pytest.raises(requests.exceptions.HTTPError):
        get_submission_settings_data(1, "SUSE:Maintenance:1", DEFAULT_SUBMISSION_TYPE)


def test_get_submission_results(mock_get_json: MagicMock, mocker: MockerFixture) -> None:
    mock_get_json.return_value = [{"foo": "bar"}]
    mock_settings = mocker.patch("openqabot.loader.qem.get_submission_settings", return_value=[MagicMock(id=1)])

    res = get_submission_results(1, "SUSE:Maintenance:1", DEFAULT_SUBMISSION_TYPE)

    assert len(res) == 1
    assert res[0]["foo"] == "bar"
    mock_settings.assert_called_once_with(
        1, "SUSE:Maintenance:1", all_submissions=False, submission_type=DEFAULT_SUBMISSION_TYPE
    )
    mock_get_json.assert_called_once_with("api/jobs/incident/1", headers=settings.dashboard_token_dict)


def test_get_submission_results_error(mock_get_json: MagicMock, mocker: MockerFixture) -> None:
    mock_get_json.return_value = {"error": "foo"}
    mocker.patch("openqabot.loader.qem.get_submission_settings", return_value=[MagicMock(id=1)])

    with pytest.raises(ValueError, match="foo"):
        get_submission_results(1, "SUSE:Maintenance:1", DEFAULT_SUBMISSION_TYPE)


def test_get_aggregate_settings_no_settings(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = []

    with pytest.raises(NoAggregateResultsError):
        get_aggregate_settings(1, "SUSE:Maintenance:1", submission_type=DEFAULT_SUBMISSION_TYPE)


def test_get_aggregate_settings(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [{"id": 1, "build": "20220101-1"}]

    res = get_aggregate_settings(1, "SUSE:Maintenance:1", DEFAULT_SUBMISSION_TYPE)

    assert len(res) == 1
    assert res[0].id == 1
    assert res[0].aggregate


def test_get_aggregate_settings_with_project(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [{"id": 1, "build": "20220101-1"}]

    get_aggregate_settings(1, "SUSE:Maintenance:1", submission_type=DEFAULT_SUBMISSION_TYPE)

    mock_get_json.assert_called_once_with(
        "api/update_settings/1",
        headers=settings.dashboard_token_dict,
        params={"type": DEFAULT_SUBMISSION_TYPE, "project": "SUSE:Maintenance:1"},
    )


def test_get_aggregate_settings_data(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [{"id": 1, "build": "build"}]
    data = Data(0, "aggregate", 0, "flavor", "arch", "distri", "version", "build", "product")
    res = get_aggregate_settings_data(data)

    assert len(res) == 1
    assert res[0].settings_id == 1
    mock_get_json.assert_called_once_with(
        "api/update_settings",
        headers=settings.dashboard_token_dict,
        params={"product": "product", "arch": "arch"},
    )


def test_get_aggregate_results(mock_get_json: MagicMock, mocker: MockerFixture) -> None:
    mock_get_json.return_value = [{"foo": "bar"}]
    mock_settings = mocker.patch("openqabot.loader.qem.get_aggregate_settings", return_value=[MagicMock(id=1)])

    res = get_aggregate_results(1, "SUSE:Maintenance:1", DEFAULT_SUBMISSION_TYPE)

    assert len(res) == 1
    assert res[0]["foo"] == "bar"
    mock_settings.assert_called_once_with(1, "SUSE:Maintenance:1", submission_type=DEFAULT_SUBMISSION_TYPE)
    mock_get_json.assert_called_once_with("api/jobs/update/1", headers=settings.dashboard_token_dict)


def test_get_aggregate_results_error(mock_get_json: MagicMock, mocker: MockerFixture) -> None:
    mock_get_json.return_value = {"error": "foo"}
    mocker.patch("openqabot.loader.qem.get_aggregate_settings", return_value=[MagicMock(id=1)])

    with pytest.raises(ValueError, match="foo"):
        get_aggregate_results(1, "SUSE:Maintenance:1", DEFAULT_SUBMISSION_TYPE)


def test_get_aggregate_settings_data_none(mock_get_json: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(20)  # INFO
    mock_get_json.return_value = []
    data = Data(0, "aggregate", 0, "flavor", "arch", "distri", "version", "build", "product")
    res = get_aggregate_settings_data(data)
    assert res == []
    assert "No aggregate settings found for product product on arch arch" in caplog.text


def test_update_submissions_success(mock_patch: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    mock_patch.return_value.status_code = 200

    res = update_submissions([{}])
    assert res == 0
    assert len(caplog.records) == 1
    assert caplog.records[0].levelname == "INFO"
    assert "QEM Dashboard submissions updated successfully" in caplog.records[0].message


def test_update_submissions_reorders_packages(mock_patch: MagicMock) -> None:
    mock_patch.return_value.status_code = 200
    data = [{"packages": ["dtb-aarch64", "kernel-default", "kernel-syms"]}]
    update_submissions(data)
    assert mock_patch.call_args.kwargs["json"][0]["packages"][0] == "kernel-default"


def test_update_submissions_request_exception(mock_patch: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    mock_patch.side_effect = requests.exceptions.RequestException
    res = update_submissions([{}])
    assert res == 1
    assert len(caplog.records) == 1
    assert caplog.records[0].levelname == "ERROR"
    assert "QEM Dashboard API request failed" in caplog.records[0].message


def test_update_submissions_unsuccessful_with_error_text(
    mock_patch: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    mock_patch.return_value.status_code = 500
    mock_patch.return_value.text = "error message"

    res = update_submissions([{}])
    assert res == 2
    assert "QEM Dashboard submission sync failed: Status 500" in caplog.text
    assert "QEM Dashboard error response: error message" in caplog.text


def test_update_submissions_unsuccessful_no_text(mock_patch: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(40)  # ERROR
    mock_patch.return_value.status_code = 500
    mock_patch.return_value.text = ""
    res = update_submissions([{}])
    assert res == 2
    assert "QEM Dashboard submission sync failed: Status 500" in caplog.text
    assert "QEM Dashboard error response" not in caplog.text


@pytest.mark.parametrize(("status_code", "expected"), [(200, 0), (500, 2)])
def test_update_submission_patches_only_its_record(mock_patch: MagicMock, status_code: int, expected: int) -> None:
    mock_patch.return_value.status_code = status_code
    mock_patch.return_value.text = ""
    record = {"number": 42, "packages": ["dtb-aarch64", "kernel-default", "kernel-syms"]}

    assert update_submission(record) == expected
    mock_patch.assert_called_once_with(
        "api/incidents/42", headers=settings.dashboard_token_dict, params={}, json=record
    )
    assert record["packages"][0] == "kernel-default"


def test_post_job_success(mock_put: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    mock_put.return_value.status_code = 200

    post_job({})
    assert "error" not in caplog.text


def test_post_job_unsuccessful(mock_put: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    mock_put.return_value.status_code = 400
    mock_put.return_value.text = "Error message"

    post_job({})
    assert "Error message" in caplog.text


def test_post_job_request_exception(mock_put: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    mock_put.side_effect = requests.exceptions.RequestException
    post_job({})
    assert "QEM Dashboard API request failed" in caplog.text


def test_post_job_returns_success_flag(mock_put: MagicMock) -> None:
    mock_put.return_value.status_code = 200
    assert post_job({}) is True
    mock_put.return_value.status_code = 400
    mock_put.return_value.text = "Error message"
    assert post_job({}) is False
    mock_put.side_effect = requests.exceptions.RequestException
    assert post_job({}) is False


def test_post_job_sends_only_schema_fields(mock_put: MagicMock) -> None:
    mock_put.return_value.status_code = 200
    post_job({"job_id": 1, "status": "passed", "submission_id": 5, "submission_type": "smelt"})
    assert mock_put.call_args.kwargs["json"] == {"job_id": 1, "status": "passed"}


def test_post_job_request_exception_logs_job_summary(mock_put: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    mock_put.side_effect = requests.exceptions.RequestException
    post_job({"job_id": 42, "name": "job", "submission_id": 5})
    assert "while posting job" in caplog.text
    assert "'job_id': 42" in caplog.text
    assert "submission_id" not in caplog.text


@pytest.mark.parametrize(
    ("status_code", "body", "expected"),
    [
        (500, {"errors": [{"path": "/x", "message": "HASH(0x1)"}]}, "dashboard internal error, see the dashboard logs"),
        (400, {"errors": [{"path": "/job_id", "message": "Missing property."}]}, "(/job_id: Missing property.)"),
        (400, {"errors": [{"message": "Bad"}]}, "(<body>: Bad)"),
        (400, {"errors": ["plain", {"path": "/a", "message": "m"}]}, "(plain; /a: m)"),
        (400, {"error": "Something broke"}, "(Something broke)"),
        (400, {"errors": []}, "HTTP 400; response:"),
        (400, ["not", "a", "dict"], "HTTP 400; response:"),
        (400, ValueError("no json"), "HTTP 400; response:"),
    ],
)
def test_post_job_unsuccessful_reason(
    mock_put: MagicMock,
    caplog: pytest.LogCaptureFixture,
    status_code: int,
    body: object,
    expected: str,
) -> None:
    caplog.set_level(logging.ERROR)
    mock_put.return_value.status_code = status_code
    mock_put.return_value.text = "raw body"
    if isinstance(body, Exception):
        mock_put.return_value.json.side_effect = body
    else:
        mock_put.return_value.json.return_value = body

    assert post_job({"job_id": 7}) is False
    assert "Could not post job 7" in caplog.text
    assert f"HTTP {status_code}" in caplog.text
    assert expected in caplog.text
    assert "'raw body'" in caplog.text


def test_post_job_truncates_logged_response(mock_put: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    mock_put.return_value.status_code = 400
    mock_put.return_value.text = "x" * (MAX_RESPONSE_CHARS + 100)
    mock_put.return_value.json.side_effect = ValueError
    post_job({})
    assert "x" * MAX_RESPONSE_CHARS in caplog.text
    assert "x" * (MAX_RESPONSE_CHARS + 1) not in caplog.text


def test_update_job_success(mock_patch: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    mock_patch.return_value.status_code = 200

    update_job(1, {})
    assert "error" not in caplog.text


def test_update_job_unsuccessful(mock_patch: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    mock_patch.return_value.status_code = 400
    mock_patch.return_value.text = "Error message"
    caplog.set_level(logging.ERROR)

    update_job(1, {})
    assert "Error message" in caplog.text


def test_update_job_returns_success_flag(mock_patch: MagicMock) -> None:
    mock_patch.return_value.status_code = 200
    assert update_job(1, {}) is True
    mock_patch.return_value.status_code = 400
    mock_patch.return_value.text = "Error message"
    assert update_job(1, {}) is False
    mock_patch.side_effect = requests.exceptions.RequestException
    assert update_job(1, {}) is False


def test_update_job_request_exception(mock_patch: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    mock_patch.side_effect = requests.exceptions.RequestException
    update_job(1, {})
    assert "QEM Dashboard API request failed" in caplog.text


def test_update_incident_reason_success(mock_patch: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    mock_patch.return_value.status_code = 200

    update_incident_reason(1, "project", DEFAULT_SUBMISSION_TYPE, "reason")
    assert "error" not in caplog.text


def test_update_incident_reason_unsuccessful(mock_patch: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    mock_patch.return_value.status_code = 400
    mock_patch.return_value.text = "Error message"
    caplog.set_level(logging.ERROR)

    update_incident_reason(1, "project", DEFAULT_SUBMISSION_TYPE, "reason")
    assert "Error message" in caplog.text


def test_update_incident_reason_returns_success_flag(mock_patch: MagicMock) -> None:
    mock_patch.return_value.status_code = 200
    assert update_incident_reason(1, "project", DEFAULT_SUBMISSION_TYPE, "reason") is True
    mock_patch.return_value.status_code = 400
    mock_patch.return_value.text = "Error message"
    assert update_incident_reason(1, "project", DEFAULT_SUBMISSION_TYPE, "reason") is False
    mock_patch.side_effect = requests.exceptions.RequestException
    assert update_incident_reason(1, "project", DEFAULT_SUBMISSION_TYPE, "reason") is False


def test_update_incident_reason_request_exception(mock_patch: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    mock_patch.side_effect = requests.exceptions.RequestException
    update_incident_reason(1, "project", DEFAULT_SUBMISSION_TYPE, "reason")
    assert "QEM Dashboard API request failed" in caplog.text


def test_get_active_submissions_with_type(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [{"number": 123, "project": "SUSE:Maintenance:123", "type": DEFAULT_SUBMISSION_TYPE}]
    res = get_active_submissions(submission_type=DEFAULT_SUBMISSION_TYPE)
    assert res == [(123, "SUSE:Maintenance:123", DEFAULT_SUBMISSION_TYPE)]
    mock_get_json.assert_called_once_with(
        "api/incidents", headers=settings.dashboard_token_dict, params={"type": DEFAULT_SUBMISSION_TYPE}
    )


def test_get_active_submissions_no_type(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = [{"number": 123, "project": "SUSE:Maintenance:123", "type": DEFAULT_SUBMISSION_TYPE}]
    res = get_active_submissions()
    assert res == [(123, "SUSE:Maintenance:123", DEFAULT_SUBMISSION_TYPE)]
    mock_get_json.assert_called_once_with("api/incidents", headers=settings.dashboard_token_dict, params={})


def test_get_single_submission_with_type(mock_get_json: MagicMock) -> None:
    mock_get_json.return_value = {**_FULL_INCIDENT, "number": 123, "rr_number": 456, "type": DEFAULT_SUBMISSION_TYPE}
    res = get_single_submission(123, "PRJ1", submission_type=DEFAULT_SUBMISSION_TYPE)
    assert len(res) == 1
    assert res[0].sub == 123
    assert not res[0].url
    assert not res[0].scm_info
    assert res[0].submission is not None
    mock_get_json.assert_called_once_with(
        "api/incidents/123",
        headers=settings.dashboard_token_dict,
        params={"project": "PRJ1", "type": DEFAULT_SUBMISSION_TYPE},
    )


def test_dashboard_put(mocker: MagicMock) -> None:
    mock_put = mocker.patch("openqabot.dashboard.retried_requests.put")

    mock_response = mocker.Mock()
    mock_response.status_code = 200
    mock_put.return_value = mock_response

    route = "api/incident/123"
    payload = {"status": "approved"}
    headers = {"Authorization": "Token secret"}

    response = dashboard.put(route, json=payload, headers=headers)

    expected_url = dashboard.settings.dashboard_url(route)
    mock_put.assert_called_once_with(
        expected_url, json=payload, headers=headers, timeout=dashboard.settings.url_timeout
    )

    assert response.status_code == 200
    assert response == mock_response


def test_dashboard_get_json(mocker: MagicMock) -> None:
    mock_get = mocker.patch("openqabot.dashboard.retried_requests.get")

    mock_response = mocker.Mock()
    mock_response.json.return_value = {"number": 42}
    mock_get.return_value = mock_response

    route = "api/incidents/123"
    headers = {"Authorization": "Token secret"}

    assert dashboard.get_json(route, headers=headers) == {"number": 42}

    mock_get.assert_called_once_with(
        dashboard.settings.dashboard_url(route), headers=headers, timeout=dashboard.settings.url_timeout
    )


def test_dashboard_get_json_raises_on_non_2xx_and_does_not_cache(mocker: MagicMock) -> None:
    mock_get = mocker.patch("openqabot.dashboard.retried_requests.get")
    failed = mocker.Mock()
    failed.raise_for_status.side_effect = requests.exceptions.HTTPError(response=failed)
    success = mocker.Mock()
    success.json.return_value = {"number": 42}
    mock_get.side_effect = [failed, success]
    route = "api/incidents/123"

    with pytest.raises(requests.exceptions.HTTPError):
        dashboard.get_json(route)

    failed.json.assert_not_called()
    assert dashboard.get_json(route) == {"number": 42}
    assert mock_get.call_count == 2


def test_dashboard_patch(mocker: MagicMock) -> None:
    mock_patch = mocker.patch("openqabot.dashboard.retried_requests.patch")

    mock_response = mocker.Mock()
    mock_response.status_code = 200
    mock_patch.return_value = mock_response

    route = "api/incident/123"
    payload = {"status": "approved"}
    headers = {"Authorization": "Token secret"}

    response = dashboard.patch(route, json=payload, headers=headers)

    mock_patch.assert_called_once_with(
        dashboard.settings.dashboard_url(route), json=payload, headers=headers, timeout=dashboard.settings.url_timeout
    )

    assert response.status_code == 200
    assert response == mock_response
