# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test increment approver scenarios."""

from __future__ import annotations

import logging
import re
from argparse import Namespace
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import osc.core
import pytest
import responses

from openqabot.config import settings
from openqabot.errors import AmbiguousApprovalStatusError
from openqabot.incrementapprover import IncrementApprover
from openqabot.loader.config import get_configs_from_path
from openqabot.loader.incrementconfig import IncrementConfig
from openqabot.types.increment import ApprovalStatus, BuildIdentifier, BuildInfo

from .helpers import (
    Action,
    ReviewState,
    format_increment_url,
    make_increment_build_params,
    prepare_approver,
    prepare_approver_with_additional_config,
    run_approver,
)

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.fixture
def fake_osc_request(mocker: MockerFixture) -> osc.core.Request:
    req = mocker.Mock(spec=osc.core.Request)
    req.reqid = "42"
    return req


@responses.activate
@pytest.mark.usefixtures("fake_ok_jobs", "fake_product_repo", "mock_osc")
def test_approval_if_there_are_only_ok_openqa_jobs(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    run_approver(mocker, caplog)
    assert (
        "Approving OBS request https://build.suse.de/request/show/42: All 2 openQA jobs have passed/softfailed"
        in caplog.messages[-1]
    )


@responses.activate
@pytest.mark.usefixtures("fake_ok_jobs", "fake_product_repo", "mock_osc")
def test_skipping_if_rescheduling(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    run_approver(mocker, caplog, reschedule=True)
    last_message = caplog.messages[-1]
    assert "have passed" not in last_message
    assert "Re-scheduling jobs for" in last_message


@responses.activate
@pytest.mark.usefixtures("fake_not_ok_jobs", "fake_ok_jobs", "fake_product_repo")
def test_skipping_with_failing_openqa_jobs_for_one_config(
    caplog: pytest.LogCaptureFixture, fake_openqa_url: str
) -> None:
    increment_approver = prepare_approver(caplog)
    increment_approver.config.append(increment_approver.config[0])
    increment_approver()
    last_message = caplog.messages[-1]
    assert "have passed" not in last_message
    reason = f"result 'failed':\n - {fake_openqa_url}/tests/21 (testname) in group 'Production'"
    assert reason in last_message


@responses.activate
@pytest.mark.usefixtures("fake_product_repo", "fakeget_package_diff")
def test_skipping_with_no_openqa_jobs_verifying_that_expected_scheduled_products_are_considered(
    caplog: pytest.LogCaptureFixture,
    fake_no_jobs_with_param_matching: list[responses.Response],
) -> None:
    increment_approver = prepare_approver_with_additional_config(caplog)
    increment_approver()
    for resp in fake_no_jobs_with_param_matching:
        assert resp.call_count == 1

    for arch in ("aarch64", "x86_64", "ppc64le", "s390x"):
        assert re.search(
            f"Skipping approval.*no relevant jobs.*SLESv16.0.*PI-139.1@{arch}.*Online-Increments", caplog.text
        )
    expected_log_message = R"Skipping approval.*no relevant jobs"
    expected_log_message += ".*SLESv16.0.*PI-139.1@x86_64.*Foo-Increments"
    expected_log_message += ".*SLESv16.0.*PI-139.1-additional-build@x86_64.*Additional-Foo-Increments"
    assert re.search(expected_log_message, caplog.text, re.DOTALL)
    assert re.search(r"Skipping approval.*no relevant jobs.*SLESv16.0.*PI-139.1@s390x.*Foo-Increments", caplog.text)
    assert (
        "Not approving OBS request https://build.suse.de/request/show/42 for the following reasons:"
        in caplog.messages[-1]
    )


@responses.activate
@pytest.mark.usefixtures("fake_product_repo", "fakeget_package_diff")
def test_skipping_with_only_jobs_of_additional_builds_present(
    caplog: pytest.LogCaptureFixture,
    fake_only_jobs_of_additional_builds_with_param_matching: list[responses.Response],
    fake_openqa_url: str,
) -> None:
    increment_approver = prepare_approver_with_additional_config(caplog)
    increment_approver()
    for resp in fake_only_jobs_of_additional_builds_with_param_matching:
        assert resp.call_count == 1

    assert re.search(r"Skipping approval.*no relevant jobs.*SLESv16.0.*PI-139.1@x86_64.*Online-Increments", caplog.text)
    assert re.search(r"Skipping approval.*no relevant jobs.*SLESv16.0.*PI-139.1@ppc64le.*Foo-Increments", caplog.text)
    assert (
        "Not approving OBS request https://build.suse.de/request/show/42 for the following reasons:"
        in caplog.messages[-1]
    )
    r_url = re.escape(f"{fake_openqa_url}/tests/21")
    reason = f"openQA jobs.*with result 'failed':\n - {r_url} \\(testname\\) in group 'Production'"
    assert re.search(reason, caplog.messages[-1])


@responses.activate
@pytest.mark.usefixtures("fake_no_jobs", "fake_product_repo")
def test_scheduling_with_no_openqa_jobs(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    ci_job_url = "https://some/ci/job/url"
    (errors, jobs) = run_approver(mocker, caplog, schedule=True, test_env_var=ci_job_url)
    assert re.search(r"Skipping approval.*no relevant jobs", caplog.text)
    assert errors == 0
    for arch in ["x86_64", "aarch64", "ppc64le", "s390x"]:
        expected_params = {
            "DISTRI": "sle",
            "VERSION": "16.0",
            "FLAVOR": "Online-Increments",
            "BUILD": "PI-139.1",
            "ARCH": arch,
            "PRODUCT": "SLES",
            "INCREMENT_REPO": format_increment_url("SLES", "16.0", arch),
            "SUBMISSION_ID": "increment:42",
            "__CI_JOB_URL": ci_job_url,
            "_ONLY_OBSOLETE_SAME_BUILD": "1",
            "_OBSOLETE": "1",
        }
        assert expected_params in jobs


def assert_run_with_extra_livepatching(errors: int, jobs: list, messages: list) -> None:
    assert "Skipping approval: There are no relevant jobs" in "".join(messages)
    assert errors == 0
    base_params = {
        "DISTRI": "sle",
        "VERSION": "16.0",
        "FLAVOR": "Online-Increments",
        "BUILD": "PI-139.1",
        "PRODUCT": "SLES",
        "SUBMISSION_ID": "increment:42",
        "FOO": "bar",
        "_PRIORITY": "420",
        "_OBSOLETE": "1",
        "_ONLY_OBSOLETE_SAME_BUILD": "1",
    }

    for arch in ["x86_64", "aarch64", "ppc64le"]:
        assert make_increment_build_params(base_params, arch) in jobs
    assert "s390x" not in (x["ARCH"] for x in jobs)

    def assert_livepatch(flavor: str, build_suffix: str, kernel_version: str) -> None:
        expected_params = base_params | {
            "FLAVOR": flavor,
            "BUILD": f"PI-139.1-{build_suffix}",
            "KERNEL_VERSION": kernel_version,
            "KGRAFT": "1",
        }
        assert make_increment_build_params(expected_params, "ppc64le") in jobs

    assert_livepatch("Default-qcow-Updates", "kernel-livepatch-default-6.12.0-160000.5", "6.12.0-160000.5")
    assert_livepatch("Base-RT-Updates", "kernel-livepatch-rt-6.12.0-160000.5", "6.12.0-160000.5")
    assert make_increment_build_params(base_params, "aarch64") in jobs


@responses.activate
@pytest.mark.usefixtures("fake_no_jobs", "fake_product_repo")
def test_scheduling_extra_livepatching_builds_with_no_openqa_jobs(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    path = Path("tests/fixtures/config-increment-approver/increment-definitions.yaml")
    configs = iter(
        get_configs_from_path(path, "product_increments", IncrementConfig.from_config_entry, load_defaults=False)
    )
    (errors, jobs) = run_approver(mocker, caplog, schedule=True, config=next(configs))
    assert_run_with_extra_livepatching(errors, jobs, caplog.messages)

    config = next(configs)
    config.packages.append("foobar")
    (errors, jobs) = run_approver(mocker, caplog, schedule=True, config=config)
    assert jobs == []
    assert "filtered out via 'packages' or 'archs'" in caplog.text


@responses.activate
@pytest.mark.usefixtures("fake_pending_jobs", "fake_product_repo")
def test_skipping_with_pending_openqa_jobs(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    run_approver(mocker, caplog)
    assert re.search(r"Skipping approval: Some jobs.*are in pending states \(running, scheduled\)", caplog.text)


@responses.activate
@pytest.mark.parametrize(
    ("job_stat", "expected"),
    [
        (
            {"done": {"passed": {"job_ids": [22]}, "softfailed": {"job_ids": [24]}}},
            [(22, "passed"), (24, "softfailed")],
        ),
        (
            {"scheduled": {"job1": {"job_ids": [1]}}, "running": {"job2": {"job_ids": [2]}}},
            [(1, "scheduled"), (2, "running")],
        ),
    ],
    ids=["finished", "pending"],
)
def test_process_build_info_collects_jobs_for_all_builds(
    caplog: pytest.LogCaptureFixture,
    fake_osc_request: osc.core.Request,
    fake_openqa_url_job_stat: str,
    job_stat: dict[str, Any],
    expected: list[tuple[int, str]],
) -> None:
    responses.add(responses.GET, fake_openqa_url_job_stat, json=job_stat)
    approver = prepare_approver(caplog)
    build_info = BuildInfo("sle", "SLES", "16.0", "Online-Increments", "x86_64", "139.1")
    status = ApprovalStatus(
        fake_osc_request,
        ok_jobs=set(),
        reasons_to_disapprove=[],
        processed_jobs=set(),
        builds=set(),
        jobs=[],
        obs_url=settings.obs_url,
    )

    approver.process_build_info(approver.config[0], build_info, fake_osc_request, status)

    assert sorted((job["id"], job["status"]) for job in status.collected_jobs) == expected


@responses.activate
@pytest.mark.usefixtures("fake_not_ok_jobs", "fake_product_repo")
def test_listing_not_ok_openqa_jobs(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture, fake_openqa_url: str
) -> None:
    run_approver(mocker, caplog)
    last_message = caplog.messages[-1]
    assert "The following openQA jobs ended up with result 'failed'" in last_message
    assert f"{fake_openqa_url}/tests/21" in last_message
    assert f"{fake_openqa_url}/tests/20" not in last_message


def test_evaluate_list_of_openqa_job_results(
    caplog: pytest.LogCaptureFixture, fake_osc_request: osc.core.Request, fake_openqa_url: str
) -> None:
    approver = prepare_approver(caplog)
    passed = {"job_ids": [1], "name": "testname", "group": "Production"}
    failed = {"job_ids": [2], "name": "testname", "group": "Production"}
    softfailed = {"job_ids": [3], "name": "testname", "group": "Production"}
    incomplete = {"job_ids": [4], "name": "testname", "group": "Production"}

    results = [
        {"done": {"passed": passed, "failed": failed}},
        {"done": {"softfailed": softfailed, "incomplete": incomplete}},
    ]
    ok_jobs, jobs = approver.evaluate_list_of_openqa_job_results(results, fake_osc_request)
    assert ok_jobs == {1, 3}
    assert len(jobs) == 4

    status = ApprovalStatus(
        fake_osc_request,
        ok_jobs,
        [],
        set(),
        set(),
        jobs,
        obs_url=settings.obs_url,
    )
    approver.handle_approval(status)

    f_reason = f"result 'failed':\n - {fake_openqa_url}/tests/2 (testname) in group 'Production'"
    i_reason = f"result 'incomplete':\n - {fake_openqa_url}/tests/4 (testname) in group 'Production'"
    assert f_reason in caplog.text
    assert i_reason in caplog.text


def test_check_unique_jobid_request_pair_all_jobs_unique(
    caplog: pytest.LogCaptureFixture, fake_osc_request: osc.core.Request
) -> None:
    approver = prepare_approver(caplog)
    approver.unique_jobid_request_pair[1] = 43
    approver.check_unique_jobid_request_pair([2], fake_osc_request)
    assert approver.unique_jobid_request_pair[2] == fake_osc_request.reqid


def test_check_unique_jobid_request_pair_ambiguity_found(
    caplog: pytest.LogCaptureFixture, fake_osc_request: osc.core.Request
) -> None:
    approver = prepare_approver(caplog)
    approver.unique_jobid_request_pair[1] = 43
    with pytest.raises(AmbiguousApprovalStatusError):
        approver.check_unique_jobid_request_pair([1], fake_osc_request)


def test_handle_approval_valid_request_id(caplog: pytest.LogCaptureFixture, fake_osc_request: osc.core.Request) -> None:
    approver = prepare_approver(caplog)
    status = ApprovalStatus(
        fake_osc_request,
        ok_jobs={1, 2},
        reasons_to_disapprove=[],
        processed_jobs=set(),
        builds=set(),
        jobs=[],
        obs_url=settings.obs_url,
    )

    approver.handle_approval(status)
    assert (
        "Approving OBS request https://build.suse.de/request/show/42: All 2 openQA jobs have passed/softfailed"
        in caplog.text
    )


def test_handle_approval_disapprove(caplog: pytest.LogCaptureFixture, fake_osc_request: osc.core.Request) -> None:
    approver = prepare_approver(caplog)
    status = ApprovalStatus(
        fake_osc_request,
        ok_jobs=set(),
        reasons_to_disapprove=["failed jobs"],
        processed_jobs=set(),
        builds=set(),
        jobs=[],
        obs_url=settings.obs_url,
    )

    approver.handle_approval(status)
    assert "Not approving OBS request https://build.suse.de/request/show/42 for the following reasons:" in caplog.text
    assert "failed jobs" in caplog.text


def make_test_config(suffix: str, product: str, arch: str) -> IncrementConfig:
    test_build_regex = (
        r"(?P<product>.*?)-(?P<version>[\d\.]+)-(?P<flavor>\D+[^\-]*?)-(?P<arch>[^\-]*?)-Build(?P<build>.*?)\.spdx.json"
    )
    return IncrementConfig(
        distri="any",
        version="any",
        flavor="any",
        project_base="",
        build_project_suffix=suffix,
        build_listing_sub_path="product",
        build_regex=test_build_regex,
        product_regex=f"^{product}$",
        flavor_suffix="Increments",
        version_regex=r"[\d.]+",
        archs={arch},
    )


def test_skipping_with_mismatching_package(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    """Test skipping when packages are filtered out."""
    # This should trigger line 431-432 in incrementapprover.py
    caplog.set_level("INFO")
    configs = [make_test_config("TEST", "SLES", "x86_64")]
    configs[0].packages = ["nonexistent-package"]

    with patch("openqabot.incrementapprover.load_build_info") as mock_load:
        mock_load.return_value = [BuildInfo("sle", "SLES", "16.0", "Online-Increments", "x86_64", "139.1")]

        approver = IncrementApprover(
            Namespace(
                dry=True,
                token="token",
                gitea_token=None,
                accepted=True,
                request_id=None,
                fake_data=True,
                schedule=False,
                reschedule=False,
                distri="any",
                version="any",
                flavor="any",
            )
        )
        req = mocker.Mock(spec=osc.core.Request)
        req.reqid = "42"
        # mock get_package_diff_from_repo to return empty diff
        mocker.patch.object(approver, "get_package_diff_from_repo", return_value=defaultdict(set))
        approver.process_request_for_config(req, configs[0], set(mock_load.return_value))

    assert "Skipping" in caplog.text
    assert "filtered out via 'packages' or 'archs' setting" in caplog.text


@pytest.fixture
def mock_osc_requests(mocker: MockerFixture) -> None:
    def fake_get_request_list(_url: str, project: str, **_kwargs: Any) -> list[osc.core.Request]:
        req = osc.core.Request()
        req.state = "review"  # ty: ignore[invalid-assignment]
        req.reviews = [ReviewState("review", "qam-openqa")]
        if "SL-Micro" in project:
            req.reqid = "399766"
        else:
            req.reqid = "399799"
        req.actions = [Action(tgt_project="TGT", src_project=project, src_package="PKG")]
        return [req]

    mocker.patch("osc.core.get_request_list", side_effect=fake_get_request_list)
    mocker.patch("osc.core.change_review_state")
    mocker.patch("osc.conf.get_config")

    def fake_from_api(_url: str, reqid: int) -> osc.core.Request:
        req = osc.core.Request()
        req.reqid = str(reqid)
        if str(reqid) == "399766":
            prj = "SUSE:SLFO:Products:SL-Micro:6.2:ToTest"
        else:
            prj = "SUSE:SLFO:Products:SLES:16.0:TEST"
        req.actions = [Action(tgt_project="TGT", src_project=prj, src_package="PKG")]
        return req

    mocker.patch("osc.core.Request.from_api", side_effect=fake_from_api)


@pytest.mark.usefixtures("mock_osc_requests")
def test_issue_194074_repro(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    config_sl_micro = make_test_config("SUSE:SLFO:Products:SL-Micro:6.2:ToTest", "SL-Micro", "x86_64")
    config_sles = make_test_config("SUSE:SLFO:Products:SLES:16.0:TEST", "SLES", "aarch64")

    build_info_sl_micro = BuildInfo("any", "SL-Micro", "6.2", "Default-qcow-Increments", "x86_64", "61.24")
    build_info_sles = BuildInfo("any", "SLES", "16.0", "Minimal-VM-Increments", "aarch64", "180.15")

    with (
        patch("openqabot.incrementapprover.load_build_info") as mock_load,
        patch("openqabot.openqa.OpenQAInterface.get_latest_scheduled_product_jobs") as mock_stats,
    ):
        mock_load.side_effect = lambda config, *_: (
            {build_info_sl_micro} if "SL-Micro" in config.product_regex else {build_info_sles}
        )
        mock_stats.side_effect = lambda p: {
            "done": {"failed": {"job_ids": [20724745 if p["build"] == "PI-61.24" else 20753853]}}
        }

        increment_approver = prepare_approver(caplog)
        increment_approver.config = [config_sl_micro, config_sles]
        increment_approver()

    log_399766 = [
        m
        for m in caplog.messages
        if "OBS request https://build.suse.de/request/show/399766" in m and "Not approving" in m
    ]
    assert len(log_399766) == 1
    assert "20724745" in log_399766[0]
    assert "20753853" not in log_399766[0]

    log_399799 = [
        m
        for m in caplog.messages
        if "OBS request https://build.suse.de/request/show/399799" in m and "Not approving" in m
    ]
    assert len(log_399799) == 1
    assert "20753853" in log_399799[0]
    assert "20724745" not in log_399799[0]


@pytest.mark.usefixtures("mock_osc_requests")
def test_issue_194074_specific_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    config_sl_micro = make_test_config("SUSE:SLFO:Products:SL-Micro:6.2:ToTest", "SL-Micro", "x86_64")
    config_sles = make_test_config("SUSE:SLFO:Products:SLES:16.0:TEST", "SLES", "aarch64")

    build_info_sl_micro = BuildInfo("any", "SL-Micro", "6.2", "Default-qcow-Increments", "x86_64", "61.24")

    with (
        patch("openqabot.incrementapprover.load_build_info") as mock_load,
        patch("openqabot.openqa.OpenQAInterface.get_latest_scheduled_product_jobs") as mock_stats,
    ):
        mock_load.return_value = {build_info_sl_micro}
        mock_stats.return_value = {"done": {"passed": {"job_ids": [20724745]}}}

        increment_approver = prepare_approver(caplog, request_id=399766)
        increment_approver.config = [config_sl_micro, config_sles]
        increment_approver()

    assert "Found product increment request on SUSE:SLFO:Products:SL-Micro:6.2:ToTest: 399766" in caplog.messages
    assert (
        "Approving OBS request https://build.suse.de/request/show/399766: All 1 openQA jobs have passed/softfailed"
        in caplog.messages
    )
    assert any(
        "Skipping config SUSE:SLFO:Products:SLES:16.0:TEST as it does not match request 399766" in m
        for m in caplog.messages
    )


@pytest.mark.usefixtures("mock_osc_requests")
def test_issue_194074_specific_request_sles(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    config_sl_micro = make_test_config("SUSE:SLFO:Products:SL-Micro:6.2:ToTest", "SL-Micro", "x86_64")
    config_sles = make_test_config("SUSE:SLFO:Products:SLES:16.0:TEST", "SLES", "aarch64")

    build_info_sles = BuildInfo("any", "SLES", "16.0", "Minimal-VM-Increments", "aarch64", "180.15")

    with (
        patch("openqabot.incrementapprover.load_build_info") as mock_load,
        patch("openqabot.openqa.OpenQAInterface.get_latest_scheduled_product_jobs") as mock_stats,
    ):
        mock_load.return_value = {build_info_sles}
        mock_stats.return_value = {"done": {"passed": {"job_ids": [20753853]}}}

        increment_approver = prepare_approver(caplog, request_id=399799)
        increment_approver.config = [config_sl_micro, config_sles]
        increment_approver()

    assert "Found product increment request on SUSE:SLFO:Products:SLES:16.0:TEST: 399799" in caplog.messages
    assert (
        "Approving OBS request https://build.suse.de/request/show/399799: All 1 openQA jobs have passed/softfailed"
        in caplog.messages
    )
    assert any(
        "Skipping config SUSE:SLFO:Products:SL-Micro:6.2:ToTest as it does not match request 399799" in m
        for m in caplog.messages
    )


def _devel_job(job_id: int, **kwargs: Any) -> dict[str, Any]:
    # group_id=9 matches config.settings.development_parent_group_id
    return {"id": job_id, "group": "Development", "group_id": 9, **kwargs}


def _prod_job(job_id: int, **kwargs: Any) -> dict[str, Any]:
    return {"id": job_id, "group": "Production", "group_id": 1, **kwargs}


@responses.activate
@pytest.mark.usefixtures("fake_product_repo", "mock_osc")
@pytest.mark.parametrize("schedule", [False, True], ids=["no_schedule", "schedule"])
def test_approval_if_failing_jobs_are_in_development_group(
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    fake_openqa_url_job_stat: str,
    schedule: bool,  # ruff: ignore[boolean-type-hint-positional-argument]
) -> None:
    responses.add(responses.GET, fake_openqa_url_job_stat, json={"done": {"failed": {"job_ids": [123], "group_id": 9}}})
    increment_approver = prepare_approver(caplog, schedule=schedule)
    # is_devel_group is called with group_id (int), unlike is_in_devel_group which takes a job dict
    increment_approver.client.get_jobs_by_ids = mocker.Mock(return_value=[_devel_job(123, result="failed")])
    increment_approver.client.is_devel_group = mocker.Mock(return_value=True)
    mock_post_iso = mocker.patch.object(increment_approver.client, "post_iso")
    mock_change_review = mocker.patch("osc.core.change_review_state")
    increment_approver()

    # regardless of schedule flag, filtered-out jobs must never trigger post_job
    mock_post_iso.assert_not_called()
    # All jobs filtered, so approval should proceed (no blocking failures)
    mock_change_review.assert_called_once()
    assert mock_change_review.call_args[1]["newstate"] == "accepted"
    assert "All 0 openQA jobs have passed/softfailed" in mock_change_review.call_args[1]["message"]
    assert "Approving OBS request https://build.suse.de/request/show/42:" in caplog.text
    assert "All jobs filtered for" in caplog.text
    assert "development groups ignored" in caplog.text
    assert "No jobs left for evaluation (all were filtered)" not in caplog.text
    assert "Scheduling jobs for" not in caplog.text


@responses.activate
@pytest.mark.usefixtures("fake_product_repo", "mock_osc")
@pytest.mark.parametrize(
    ("job", "expected_evaluated_jobs"),
    [
        pytest.param({"id": 456, "result": "passed"}, 1, id="job_without_group_metadata_is_evaluated"),
        pytest.param(_devel_job(456, result="passed"), 0, id="job_in_development_group_stays_filtered"),
    ],
)
def test_group_filtering_of_jobs_without_group_metadata(
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    fake_openqa_url_job_stat: str,
    job: dict[str, Any],
    expected_evaluated_jobs: int,
) -> None:
    # enrich_job_info fills ENRICH_KEYS with None for jobs outside any job group, as
    # produced by openqa-clone-job, so the devel filter must not choke on a null group
    responses.add(responses.GET, fake_openqa_url_job_stat, json={"done": {"passed": {"job_ids": [456]}}})
    mock_osc_approve = mocker.patch("osc.core.change_review_state")
    increment_approver = prepare_approver(caplog)
    increment_approver.client.get_jobs_by_ids = mocker.Mock(return_value=[job])
    increment_approver()

    mock_osc_approve.assert_called()
    assert (
        f"All {expected_evaluated_jobs} openQA jobs have passed/softfailed" in mock_osc_approve.call_args[1]["message"]
    )


@responses.activate
@pytest.mark.usefixtures("fake_product_repo", "mock_osc")
def test_approval_with_mixed_jobs_development_ignored(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture, fake_openqa_url_job_stat: str
) -> None:
    # poo#192355: openQA isos/job_stats resolves clones server-side and reports
    # only the latest job's result, so a passing (retried) job drives approval
    # here exactly like any other passing job; no clone-specific bot logic exists.
    responses.add(
        responses.GET,
        fake_openqa_url_job_stat,
        json={"done": {"failed": {"job_ids": [123], "group_id": 9}, "passed": {"job_ids": [456], "group_id": 1}}},
    )
    job_map = {123: _devel_job(123, result="failed"), 456: _prod_job(456, result="passed")}
    mock_osc_approve = mocker.patch("osc.core.change_review_state")
    increment_approver = prepare_approver(caplog)
    increment_approver.client.get_jobs_by_ids = mocker.Mock(
        side_effect=lambda ids: [job_map[jid] for jid in ids if jid in job_map]
    )
    increment_approver.client.is_devel_group = mocker.Mock(side_effect=lambda gid: gid == 9)
    increment_approver()

    mock_osc_approve.assert_called()
    _, kwargs = mock_osc_approve.call_args
    assert "All 1 openQA jobs have passed/softfailed" in kwargs["message"]
    assert (
        "Approving OBS request https://build.suse.de/request/show/42: All 1 openQA jobs have passed/softfailed"
        in caplog.text
    )


@responses.activate
@pytest.mark.usefixtures("fake_product_repo", "mock_osc")
def test_approval_if_running_jobs_are_in_development_group(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture, fake_openqa_url_job_stat: str
) -> None:
    responses.add(
        responses.GET,
        fake_openqa_url_job_stat,
        json={
            "running": {"some_job": {"job_ids": [123], "group": "Development"}},
            "done": {"passed": {"job_ids": [456], "group": "Production"}},
        },
    )
    job_map = {123: _devel_job(123, state="running"), 456: _prod_job(456, state="done", result="passed")}
    mock_osc_approve = mocker.patch("osc.core.change_review_state")
    increment_approver = prepare_approver(caplog)
    increment_approver.client.get_jobs_by_ids = mocker.Mock(
        side_effect=lambda ids: [job_map[jid] for jid in ids if jid in job_map]
    )
    increment_approver.client.is_in_devel_group = mocker.Mock(side_effect=lambda j: "Development" in j.get("group", ""))
    increment_approver()

    assert "All 1 openQA jobs have passed/softfailed" in caplog.text
    mock_osc_approve.assert_called()


def test_handle_approval_with_comment_flag(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture, fake_osc_request: osc.core.Request
) -> None:
    approver = prepare_approver(caplog)
    approver.comment = True
    approver.args.dry = False
    mock_replace = mocker.patch.object(approver.commenter, "osc_comment_on_request")
    mocker.patch.object(approver, "approve_on_obs")
    status = ApprovalStatus(
        fake_osc_request,
        ok_jobs={1, 2},
        reasons_to_disapprove=[],
        processed_jobs=set(),
        builds={BuildIdentifier("fake_build", "fake_distri", "fake_version")},
        jobs=[{"build": "fake_build", "distri": "fake_distri", "version": "fake_version", "status": "passed"}],
        obs_url=settings.obs_url,
    )

    approver.handle_approval(status)

    mock_replace.assert_called_once()
    args = mock_replace.call_args[0]
    assert args[0] == "42"
    assert args[2] == "passed"
    assert "fake_build" in args[1]
