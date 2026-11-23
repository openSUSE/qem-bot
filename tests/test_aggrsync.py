# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test aggregate sync."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, override
import logging
from unittest.mock import MagicMock

import pytest

from openqabot.aggrsync import AggregateResultsSync
from openqabot.errors import FetchJobsError
from openqabot.types.types import Data

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from pytest_mock import MockerFixture


class _RecordingExecutor(ThreadPoolExecutor):
    """Thread pool that records the arguments of every ``shutdown`` call."""

    def __init__(self) -> None:
        super().__init__(max_workers=1)
        self.shutdown_calls: list[dict[str, bool]] = []

    @override
    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        self.shutdown_calls.append({"wait": wait, "cancel_futures": cancel_futures})
        super().shutdown(wait=wait, cancel_futures=cancel_futures)
from openqabot.syncres import SyncOutcome


@pytest.fixture
def args(mocker: MockerFixture) -> MagicMock:
    args = mocker.Mock()
    args.configs = "configs"
    args.token = "token"
    args.dry = False
    return args


@pytest.fixture
def mock_read_products(mocker: MockerFixture) -> MagicMock:
    return mocker.patch("openqabot.aggrsync.read_products")


@pytest.fixture
def mock_openqa_interface(mocker: MockerFixture) -> MagicMock:
    return mocker.patch("openqabot.syncres.OpenQAInterface")


@pytest.mark.usefixtures("mock_openqa_interface")
def test_call(args: MagicMock, mock_read_products: MagicMock) -> None:
    mock_read_products.return_value = []
    sync = AggregateResultsSync(args)
    sync()


def test_call_with_results(
    args: MagicMock, mocker: MockerFixture, mock_read_products: MagicMock, mock_openqa_interface: MagicMock
) -> None:
    # Mock dependencies
    mock_read_products.return_value = ["product1"]
    mocker.patch(
        "openqabot.aggrsync.get_aggregate_settings_data",
        return_value=[mocker.Mock(spec=["settings_id"])],
    )

    mock_client = mock_openqa_interface.return_value
    mock_client.get_jobs.return_value = [{"id": 1, "group": "group", "clone_id": None, "result": "passed"}]

    sync = AggregateResultsSync(args)

    # Mock methods from base class SyncRes
    mocker.patch.object(sync, "filter_jobs", return_value=True)
    mocker.patch.object(sync, "normalize_data_safe", return_value={"job_id": 1, "status": "passed"})
    mock_post_result = mocker.patch.object(sync, "post_result", return_value=True)

    sync()

    mock_post_result.assert_called_once()


def test_aggregate_fetch_failure_names_product(
    args: MagicMock, mocker: MockerFixture, mock_read_products: MagicMock, mock_openqa_interface: MagicMock
) -> None:
    data = Data(0, "aggregate", 110, "Flavor", "x86_64", "linux", "15.5", "20260101-1", "ProductX")
    mock_read_products.return_value = ["ProductX"]
    mocker.patch("openqabot.aggrsync.get_aggregate_settings_data", return_value=[data])
    mock_client = mock_openqa_interface.return_value
    mock_client.get_jobs.side_effect = RuntimeError("Fetch failed")

    sync = AggregateResultsSync(args)
    with pytest.raises(FetchJobsError) as exc_info:
        sync()

    assert "aggregate ProductX settings 110 (linux 15.5 Flavor x86_64 build 20260101-1)" in str(exc_info.value)
    assert "Fetch failed" in str(exc_info.value)


@pytest.mark.usefixtures("mock_read_products")
def test_fetch_failure_cancels_pending_fetches(
    args: MagicMock, mocker: MockerFixture, mock_openqa_interface: MagicMock
) -> None:
    criteria = [
        Data(0, "aggregate", settings_id, "Flavor", "x86_64", "linux", "15.5", "1", "ProductX")
        for settings_id in (110, 111)
    ]
    mock_openqa_interface.return_value.get_jobs.side_effect = RuntimeError("Fetch failed")
    executor = _RecordingExecutor()
    mocker.patch("openqabot.syncres.ThreadPoolExecutor", return_value=executor)

    sync = AggregateResultsSync(args)
    with pytest.raises(FetchJobsError):
        sync.fetch_job_results(criteria)

    assert {"wait": True, "cancel_futures": True} in executor.shutdown_calls
def test_call_with_failed_posts_returns_error(
    args: MagicMock,
    mocker: MockerFixture,
    mock_read_products: MagicMock,
    mock_openqa_interface: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR)
    mock_read_products.return_value = ["product1"]
    mocker.patch(
        "openqabot.aggrsync.get_aggregate_settings_data",
        return_value=[mocker.Mock(spec=["settings_id"])],
    )
    mock_openqa_interface.return_value.get_jobs.return_value = [
        {"id": 1, "group": "group", "clone_id": None, "result": "passed"}
    ]
    sync = AggregateResultsSync(args)
    mocker.patch.object(sync, "filter_jobs", return_value=True)
    mocker.patch.object(sync, "normalize_data_safe", return_value={"job_id": 1, "status": "passed"})
    mocker.patch.object(sync, "post_results", return_value=SyncOutcome(failed=1, attempted=1))

    assert sync() == 1
    assert "Aggregate results sync incomplete: 1 of 1 job results failed after 1 attempts" in caplog.text
