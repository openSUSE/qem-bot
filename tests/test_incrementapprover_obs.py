# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test increment approver OBS."""

from __future__ import annotations

import logging
from argparse import Namespace
from typing import TYPE_CHECKING
from unittest.mock import patch
from urllib.parse import urlparse

import osc.core
import pytest
import responses

from openqabot.config import BUILD_REGEX, OBS_GROUP, settings
from openqabot.incrementapprover import IncrementApprover
from openqabot.requests import (
    find_request_in_project,
    find_request_on_obs,
    find_requests_in_project,
    get_obs_request_list,
)
from openqabot.types.increment import ApprovalStatus

from .helpers import (
    ReviewState,
    fake_get_request_list,
    fake_osc_get_config,
    prepare_approver,
    run_approver,
)

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@responses.activate
@pytest.mark.usefixtures("fake_product_repo")
def test_specified_obs_request_not_found_skips_approval(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    def fake_request_from_api(apiurl: str, reqid: int) -> None:
        assert apiurl == settings.obs_url
        assert reqid == 43

    mocker.patch("osc.core.Request.from_api", side_effect=fake_request_from_api)
    run_approver(mocker, caplog, request_id=43)
    assert "Checking specified request 43" in caplog.messages
    expected_msg = (
        f"Skipping approval: OBS:PROJECT:TEST on {settings.obs_url}: No relevant requests in states new/review/accepted"
    )
    assert expected_msg in caplog.messages


@responses.activate
@pytest.mark.usefixtures("fake_product_repo")
def test_specified_obs_request_found_renders_request(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    def fake_request_from_api(apiurl: str, reqid: int) -> osc.core.Request:
        assert apiurl == settings.obs_url
        assert reqid == 43
        req = mocker.Mock(spec=osc.core.Request)
        req.reqid = 43
        req.state = mocker.Mock()
        req.state.to_xml.return_value = True
        req.reviews = [ReviewState("review", OBS_GROUP)]
        req.to_str.return_value = "<request />"
        return req

    mocker.patch("osc.core.Request.from_api", side_effect=fake_request_from_api)
    approver = prepare_approver(caplog, request_id=43)
    find_request_on_obs(approver.args, "foo")
    assert "Checking specified request 43" in caplog.text
    assert "<request />" in caplog.text


@responses.activate
@pytest.mark.usefixtures("fake_product_repo")
def testfind_request_on_obs_with_request_id(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    def fake_request_from_api(apiurl: str, reqid: int) -> osc.core.Request:
        assert apiurl == settings.obs_url
        assert reqid == 43
        req = mocker.Mock(spec=osc.core.Request)
        req.reqid = 43
        req.state = mocker.Mock()
        req.state.to_xml.return_value = True
        req.reviews = [ReviewState("review", OBS_GROUP)]
        req.to_str.return_value = "<request />"
        return req

    mocker.patch("osc.core.Request.from_api", side_effect=fake_request_from_api)
    approver = prepare_approver(caplog, request_id=43)
    find_request_on_obs(approver.args, "foo")
    assert "Checking specified request 43" in caplog.text
    assert "<request />" in caplog.text


@responses.activate
@pytest.mark.usefixtures("fake_product_repo")
def testfind_request_on_obs_caching(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    mock_get_requests = mocker.patch("osc.core.get_request_list", side_effect=fake_get_request_list)
    mocker.patch("osc.conf.get_config", side_effect=fake_osc_get_config)

    approver = prepare_approver(caplog)

    res1 = find_request_on_obs(approver.args, "OBS:PROJECT:TEST")
    assert mock_get_requests.call_count == 1
    assert res1
    assert res1.reqid == 42

    res2 = find_request_on_obs(approver.args, "OBS:PROJECT:TEST")
    assert mock_get_requests.call_count == 1
    assert res1 == res2

    mock_get_requests.return_value = []
    get_obs_request_list.cache_clear()
    find_request_on_obs(approver.args, "OBS:PROJECT:OTHER")
    assert mock_get_requests.call_count == 2


def testhandle_approval_dry(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    caplog.set_level(logging.INFO)
    args = Namespace(
        dry=True,
        token="token",
        gitea_token=None,
        openqa_instance=urlparse("http://instance.qa"),
        accepted=True,
        request_id=None,
        project_base="BASE",
        build_project_suffix="TEST",
        distri="sle",
        version="any",
        flavor="any",
        schedule=False,
        reschedule=False,
        build_listing_sub_path="product",
        build_regex=BUILD_REGEX,
        product_regex=".*",
        fake_data=True,
        packages=[],
        archs=set(),
        settings={},
        additional_builds=[],
    )
    with (
        patch("osc.conf.get_config") as mock_get_config,
        patch("openqabot.config.settings.obs_url", "https://api.suse.de"),
    ):
        approver = IncrementApprover(args)
        req = mocker.Mock(spec=osc.core.Request)
        req.reqid = 123
        status = ApprovalStatus(
            req,
            ok_jobs={1},
            reasons_to_disapprove=[],
            processed_jobs=set(),
            builds=set(),
            jobs=[],
            obs_url="https://api.suse.de",
        )
        mock_osc_change = mocker.patch("osc.core.change_review_state")

        mock_get_config.reset_mock()
        approver.handle_approval(status)
        mock_get_config.assert_not_called()
        mock_osc_change.assert_not_called()
        assert (
            "Approving OBS request https://build.suse.de/request/show/123: All 1 openQA jobs have passed/softfailed"
            in caplog.text
        )


def testapprove_on_obs_dry(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    approver = prepare_approver(caplog)
    approver.args.dry = True
    mock_osc_change = mocker.patch("osc.core.change_review_state")
    approver.approve_on_obs("123", "msg", settings.obs_url)
    mock_osc_change.assert_not_called()


def testapprove_on_obs_uses_passed_obs_url(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    """approve_on_obs must use the explicit obs_url, not the global default, e.g. for internal IBS projects."""
    approver = prepare_approver(caplog)
    mock_from_api = mocker.patch(
        "osc.core.Request.from_api",
        return_value=mocker.Mock(reviews=[ReviewState("review", settings.obs_group)]),
    )
    mock_osc_change = mocker.patch("osc.core.change_review_state")
    custom_url = "https://api.custom.obs"
    approver.approve_on_obs("123", "msg", custom_url)
    mock_from_api.assert_called_once_with(custom_url, 123)
    assert mock_osc_change.call_args.kwargs["apiurl"] == custom_url
    assert custom_url != settings.obs_url


def testhandle_approval_no_jobs_safeguard(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    approver = prepare_approver(caplog)
    req = mocker.Mock(spec=osc.core.Request)
    req.reqid = 123
    status = ApprovalStatus(
        req,
        ok_jobs=set(),
        reasons_to_disapprove=[],
        processed_jobs=set(),
        builds=set(),
        jobs=[],
        obs_url=settings.obs_url,
    )

    approver.handle_approval(status)
    assert "No openQA jobs were found/checked for this request." in caplog.text
    assert "Not approving OBS request https://build.suse.de/request/show/123 for the following reasons:" in caplog.text


def testhandle_approval_reloads_osc_config_for_status_obs_url(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    """The request's obs_url, not settings.obs_url, must reach the osc config."""
    approver = prepare_approver(caplog)
    mock_get_config = mocker.patch("osc.conf.get_config")
    req = mocker.Mock(spec=osc.core.Request)
    req.reqid = 123
    custom_url = "https://api.custom.obs"
    status = ApprovalStatus(
        req,
        ok_jobs=set(),
        reasons_to_disapprove=[],
        processed_jobs=set(),
        builds=set(),
        jobs=[],
        obs_url=custom_url,
    )

    approver.handle_approval(status)
    mock_get_config.assert_called_once_with(override_apiurl=custom_url)


def test_init_loads_osc_config_for_configured_obs_url(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    """The constructor calls the osc config loader without an override."""
    mock_load = mocker.patch("openqabot.config.load_osc_config")

    prepare_approver(caplog)

    mock_load.assert_called_once_with()


@responses.activate
@pytest.mark.usefixtures("fake_product_repo")
def testfind_request_on_obs_not_accepted(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    approver = prepare_approver(caplog)
    approver.args.accepted = False
    mock_get_list = mocker.patch("openqabot.requests.get_obs_request_list", return_value=[])
    find_request_on_obs(approver.args, "project")
    assert mock_get_list.call_args[0][1] == ("new", "review")
    assert find_request_in_project("project", ["new", "review"], settings.obs_url) is None


def test_find_requests_in_project_skips_requests_without_matching_review(mocker: MockerFixture) -> None:
    request = mocker.Mock()
    request.reviews = [ReviewState("review", "other-group")]
    mocker.patch("openqabot.requests.get_obs_request_list", return_value=[request])

    assert find_requests_in_project("project", ["new", "review"], settings.obs_url) == []


@responses.activate
@pytest.mark.usefixtures("fake_product_repo")
def test_find_request_on_obs_with_custom_obs_url(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    approver = prepare_approver(caplog)
    mock_get_list = mocker.patch("openqabot.requests.get_obs_request_list", return_value=[])
    find_request_on_obs(approver.args, "project", obs_url="https://api.custom.obs")
    assert mock_get_list.call_args[0][0] == "project"
    assert mock_get_list.call_args[0][2] == "https://api.custom.obs"
    assert (
        "Skipping approval: project on https://api.custom.obs: No relevant requests in states new/review/accepted"
        in caplog.messages
    )


def test_call_passes_resolved_obs_url_to_find_request_on_obs(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    """__call__ must resolve IncrementConfig.obs_url per group and forward it, not just the global default."""
    approver = prepare_approver(caplog)
    custom_url = "https://api.custom.obs"
    approver.config[0].obs_url = custom_url
    mock_find = mocker.patch("openqabot.incrementapprover.find_requests_on_obs", return_value=[])
    mocker.patch("openqabot.incrementapprover.load_build_info", return_value=set())

    approver()

    assert mock_find.call_args.kwargs["obs_url"] == custom_url


def test_process_request_for_config_stores_resolved_obs_url_in_approval_status(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    """The obs_url used to find a request must be carried into its ApprovalStatus for later approval/comment."""
    approver = prepare_approver(caplog)
    req = mocker.Mock(spec=osc.core.Request)
    req.reqid = "999"
    custom_url = "https://api.custom.obs"
    mocker.patch.object(approver, "get_package_diff_from_repo", return_value={})

    approver.process_request_for_config(req, approver.config[0], set(), obs_url=custom_url)

    assert approver.requests_to_approve["999"].obs_url == custom_url


@pytest.mark.parametrize(
    ("reviews", "expected_calls"),
    [
        ([ReviewState("review", settings.obs_group)], 1),
        (
            [
                ReviewState("review", settings.obs_group),
                ReviewState("review", settings.obs_group),
                ReviewState("new", settings.obs_group),
            ],
            3,
        ),
        ([], 1),
        (
            [
                ReviewState("review", settings.obs_group),
                ReviewState("review", "other-group"),
                ReviewState("accepted", settings.obs_group),
            ],
            1,
        ),
    ],
    ids=[
        "one_pending_review",
        "three_pending_reviews",
        "no_pending_reviews_fallback_to_1",
        "one_pending_matching_others_ignored",
    ],
)
def test_approve_on_obs_duplicate_reviews(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    reviews: list[ReviewState],
    expected_calls: int,
) -> None:
    approver = prepare_approver(caplog)
    approver.args.dry = False

    req = mocker.Mock()
    req.reviews = reviews
    mock_from_api = mocker.patch("osc.core.Request.from_api", return_value=req)
    mock_change_state = mocker.patch("osc.core.change_review_state")

    approver.approve_on_obs("123", "msg", settings.obs_url)

    mock_from_api.assert_called_once_with(settings.obs_url, 123)
    assert mock_change_state.call_count == expected_calls
    for call in mock_change_state.call_args_list:
        assert call.kwargs["apiurl"] == settings.obs_url
        assert call.kwargs["reqid"] == "123"
        assert call.kwargs["newstate"] == "accepted"
        assert call.kwargs["by_group"] == settings.obs_group
        assert call.kwargs["message"] == "msg"


def test_approve_on_obs_exception_fallback(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    approver = prepare_approver(caplog)
    approver.args.dry = False

    mock_from_api = mocker.patch("osc.core.Request.from_api", side_effect=Exception("API failure"))
    mock_change_state = mocker.patch("osc.core.change_review_state")

    approver.approve_on_obs("123", "msg", settings.obs_url)

    mock_from_api.assert_called_once_with(settings.obs_url, 123)
    mock_change_state.assert_called_once()
    assert "Failed to fetch request 123 from API to count pending reviews" in caplog.text
