# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test SubResultsSync."""

import logging
from collections.abc import Generator
from types import SimpleNamespace

import pytest
import responses
from openqa_client.exceptions import RequestError
from pytest_mock import MockerFixture

from openqabot.config import settings
from openqabot.errors import FetchJobsError
from openqabot.subsyncres import SubResultsSync
from openqabot.syncres import SyncOutcome

openqa_url = (
    "http://instance.qa/api/v1/jobs?scope=relevant&latest=1&flavor=FakeFlavor&distri=linux&build=123"
    "&version=13.3&arch=arch"
)


@pytest.fixture
def get_a_s(mocker: MockerFixture) -> Generator[None]:
    return mocker.patch("openqabot.subsyncres.get_active_submissions", return_value=[(100, None, None)])


@pytest.fixture
def mock_dashboard_settings() -> None:
    data = [
        {
            "id": 110,
            "flavor": "FakeFlavor",
            "arch": "arch",
            "settings": {"DISTRI": "linux", "BUILD": "123"},
            "version": "13.3",
        },
    ]
    responses.add(method="GET", url=f"{settings.qem_dashboard_url}api/incident_settings/100", json=data)


@pytest.fixture
def args() -> SimpleNamespace:
    return SimpleNamespace(dry=False, token="ToKeN")


def prepare_syncer(caplog: pytest.LogCaptureFixture, args: SimpleNamespace) -> SubResultsSync:
    caplog.set_level(logging.INFO)
    return SubResultsSync(args)


@responses.activate
@pytest.mark.usefixtures("get_a_s", "mock_dashboard_settings")
def test_fetch_failure_names_settings(
    caplog: pytest.LogCaptureFixture, args: SimpleNamespace, mocker: MockerFixture
) -> None:
    mocker.patch(
        "openqabot.openqa.OpenQAInterface.get_jobs",
        side_effect=RequestError("GET", "http://instance.qa/api/v1/jobs", 502, "Bad Gateway"),
    )

    syncer = prepare_syncer(caplog, args)

    with pytest.raises(FetchJobsError) as exc_info:
        syncer()

    assert "submission None:100 settings 110 (linux 13.3 FakeFlavor arch build 123)" in str(exc_info.value)
    assert "Bad Gateway" in str(exc_info.value)


@responses.activate
@pytest.mark.usefixtures("get_a_s", "mock_dashboard_settings")
def test_clone_dry(caplog: pytest.LogCaptureFixture, args: SimpleNamespace) -> None:
    data = {
        "jobs": [
            {
                "name": "FakeName",
                "id": 1234,
                "distri": "linux",
                "group_id": 10,
                "group": "Devel FakeGroup",
                "result": "passed",
                "clone_id": 1234,
            },
        ],
    }
    responses.add(method="GET", url=openqa_url, json=data)

    syncer = prepare_syncer(caplog, args)

    ret = syncer()
    assert ret == 0
    assert caplog.messages == [
        "Synchronizing results for 1 active submissions...",
        "Fetched 1 total jobs from openQA.",
        "Submission results sync completed: Synced 0 job results to the dashboard",
    ]


@responses.activate
@pytest.mark.usefixtures("get_a_s", "mock_dashboard_settings")
def test_nogroup_dry(caplog: pytest.LogCaptureFixture, args: SimpleNamespace) -> None:
    data = {
        "jobs": [
            {
                "name": "FakeName",
                "id": 1234,
                "distri": "linux",
                "group_id": 10,
                "result": "passed",
                "clone_id": False,
            },
        ],
    }
    responses.add(method="GET", url=openqa_url, json=data)

    syncer = prepare_syncer(caplog, args)

    ret = syncer()
    assert ret == 0
    assert caplog.messages == [
        "Synchronizing results for 1 active submissions...",
        "Fetched 1 total jobs from openQA.",
        "Submission results sync completed: Synced 0 job results to the dashboard",
    ]


@responses.activate
@pytest.mark.usefixtures("get_a_s", "mock_dashboard_settings")
def test_devel_fast_dry(caplog: pytest.LogCaptureFixture, args: SimpleNamespace) -> None:
    data = {
        "jobs": [
            {
                "name": "FakeName",
                "id": 1234,
                "distri": "linux",
                "group_id": 10,
                "group": "Devel FakeGroup",
                "result": "passed",
                "clone_id": False,
            },
        ],
    }
    responses.add(
        method="GET",
        url=openqa_url,
        json=data,
    )

    syncer = prepare_syncer(caplog, args)

    ret = syncer()
    assert ret == 0
    assert caplog.messages == [
        "Synchronizing results for 1 active submissions...",
        "Fetched 1 total jobs from openQA.",
        "Submission results sync completed: Synced 0 job results to the dashboard",
    ]


@responses.activate
@pytest.mark.usefixtures("get_a_s", "mock_dashboard_settings")
def test_devel_dry(caplog: pytest.LogCaptureFixture, args: SimpleNamespace) -> None:
    data = {
        "jobs": [
            {
                "name": "FakeName",
                "id": 1234,
                "distri": "linux",
                "group_id": 10,
                "group": "FakeGroup",
                "result": "passed",
                "clone_id": False,
            },
        ],
    }
    responses.add(method="GET", url=openqa_url, json=data)
    data = [{"parent_id": 9}]
    responses.add(method="GET", url="http://instance.qa/api/v1/job_groups/10", json=data)

    syncer = prepare_syncer(caplog, args)

    ret = syncer()
    assert ret == 0
    assert caplog.messages == [
        "Synchronizing results for 1 active submissions...",
        "Fetched 1 total jobs from openQA.",
        "Submission results sync completed: Synced 0 job results to the dashboard",
    ]


@responses.activate
@pytest.mark.usefixtures("get_a_s", "mock_dashboard_settings")
def test_passed_dry(caplog: pytest.LogCaptureFixture, args: SimpleNamespace) -> None:
    data = {
        "jobs": [
            {
                "name": "FakeName",
                "id": 1234,
                "distri": "linux",
                "group_id": 10,
                "group": "FakeGroup",
                "result": "passed",
                "clone_id": False,
            },
        ],
    }
    responses.add(method="GET", url=openqa_url, json=data)
    data = [{"parent_id": 100}]
    responses.add(method="GET", url="http://instance.qa/api/v1/job_groups/10", json=data)

    syncer = prepare_syncer(caplog, args)

    ret = syncer()
    assert ret == 0
    assert caplog.messages == [
        "Synchronizing results for 1 active submissions...",
        "Fetched 1 total jobs from openQA.",
        "openQA client not configured - skipping dashboard update",
        "Submission results sync completed: Synced 1 job results to the dashboard",
    ]


@responses.activate
@pytest.mark.usefixtures("get_a_s", "mock_dashboard_settings")
def test_failed_posts_return_error(caplog: pytest.LogCaptureFixture, args: Namespace, mocker: MockerFixture) -> None:
    data = {
        "jobs": [
            {
                "name": "FakeName",
                "id": 1234,
                "distri": "linux",
                "group_id": 10,
                "group": "FakeGroup",
                "result": "passed",
                "clone_id": False,
            },
        ],
    }
    responses.add(method="GET", url=openqa_url, json=data)
    responses.add(method="GET", url="http://instance.qa/api/v1/job_groups/10", json=[{"parent_id": 100}])

    syncer = prepare_syncer(caplog, args)
    mocker.patch.object(syncer, "post_results", return_value=SyncOutcome(failed=1, attempted=1))

    assert syncer() == 1
    assert "Submission results sync incomplete: 1 of 1 job results failed after 1 attempts" in caplog.text
