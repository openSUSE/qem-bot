# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test Submissions handle."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import call

import pytest
import requests

from openqabot.config import DEFAULT_SUBMISSION_TYPE
from openqabot.errors import NoRepoFoundError
from openqabot.types.baseconf import JobConfig
from openqabot.types.channels import Repos
from openqabot.types.submission import Submission
from openqabot.types.submissions import SubConfig, SubContext, Submissions
from openqabot.types.types import ArchVer

from .fixtures.submissions import MockSubmission

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


def _get_submissions_obj(
    test_config: dict | None = None, settings: dict | None = None, extrasettings: set | None = None
) -> Submissions:
    if test_config is None:
        test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {}}}}
    if settings is None:
        settings = {"VERSION": "15-SP3", "DISTRI": "SLES"}
    if extrasettings is None:
        extrasettings = set()
    return Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings=settings,
            config=test_config,
        ),
        extrasettings=extrasettings,
    )


def test_get_submissions_obj_coverage() -> None:
    # Trigger all branches in _get_submissions_obj
    _get_submissions_obj(test_config={"FLAVOR": {}}, settings={"V": "1"}, extrasettings=set())


@pytest.mark.parametrize(("rev_val", "fallback_val"), [(False, True), (True, None)])
def test_handle_submission_rev_coverage(mocker: MockerFixture, *, rev_val: bool, fallback_val: int | None) -> None:
    submissions_obj = _get_submissions_obj()
    sub = MockSubmission()
    mocker.patch("openqabot.types.submission.Submission.compute_revisions_for_product_repo", return_value=rev_val)
    mocker.patch("openqabot.types.submission.Submission.revisions_with_fallback", return_value=fallback_val)
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data={})
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_handle_submission_git_not_ongoing() -> None:
    sub_data = {
        "number": 123,
        "rr_number": 1,
        "project": "SUSE:Maintenance:123",
        "inReview": True,
        "isActive": False,
        "embargoed": False,
        "packages": ["foo"],
        "channels": ["SUSE:Updates:SLE-Product-SLES:15-SP3:x86_64"],
        "emu": False,
        "type": "git",
    }
    sub = Submission(sub_data)

    test_config = {"FLAVOR": {"AAA": {"archs": [""], "issues": {}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "", "DISTRI": None},
            config=test_config,
        ),
        extrasettings=set(),
    )

    ctx = SubContext(sub=sub, arch="", flavor="AAA", data={})
    cfg = SubConfig(ci_url=None, ignore_onetime=False)

    result = submissions_obj.handle_submission(ctx, cfg)
    assert result is None


def test_handle_submission_with_ci_url(mocker: MockerFixture) -> None:
    sub_data = {
        "number": 123,
        "rr_number": 1,
        "project": "SUSE:Maintenance:123",
        "inReview": True,
        "isActive": True,
        "inReviewQAM": True,
        "approved": False,
        "embargoed": False,
        "packages": ["foo"],
        "channels": ["SUSE:Updates:SLE-Product-SLES:15-SP3:x86_64"],
        "emu": False,
        "type": DEFAULT_SUBMISSION_TYPE,
    }
    sub = Submission(sub_data)

    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLE-Product-SLES:15-SP3"}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo="SLE-Product-SLES",
            product_version="15-SP3",
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    submissions_obj.singlearch = set()

    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url="http://my-ci.com/123", ignore_onetime=True)

    mocker.patch("openqabot.types.submission.get_max_revision", return_value=123)
    result = submissions_obj.handle_submission(ctx, cfg)

    assert result is not None
    assert result["openqa"]["__CI_JOB_URL"] == "http://my-ci.com/123"


def test_find_scheduled_job_non_list_response(mocker: MockerFixture) -> None:
    sub = MockSubmission(rev_fallback_value=42)
    sub.id = 1
    mocker.patch("openqabot.types.submissions.retried_requests.get").return_value.json.return_value = {"error": "foo"}
    ctx = SubContext(sub, "arch", "flavor", {})
    assert Submissions.find_scheduled_job(ctx, "ver", DEFAULT_SUBMISSION_TYPE) is None


@pytest.mark.parametrize("failure", ["json", "request"])
def test_find_scheduled_job_treats_api_error_as_placeholder(mocker: MockerFixture, failure: str) -> None:
    sub = MockSubmission(rev_fallback_value=42)
    sub.id = 1
    get = mocker.patch("openqabot.types.submissions.retried_requests.get")
    if failure == "json":
        get.return_value.json.side_effect = json.JSONDecodeError("msg", "doc", 0)
    else:
        get.side_effect = requests.exceptions.RequestException("boom")
    ctx = SubContext(sub, "arch", "flavor", {})
    assert Submissions.find_scheduled_job(ctx, "ver", DEFAULT_SUBMISSION_TYPE) == {}


def test_find_scheduled_job_recovers_after_error(mocker: MockerFixture) -> None:
    sub = MockSubmission(rev_fallback_value=42)
    sub.id = 1
    mocker.patch("openqabot.types.submissions.retried_requests.get").return_value.json.return_value = []
    ctx = SubContext(sub, "arch", "flavor", {})
    assert Submissions.find_scheduled_job(ctx, "ver", DEFAULT_SUBMISSION_TYPE) is None


def test_find_scheduled_job_no_revs(mocker: MockerFixture) -> None:
    sub = MockSubmission()
    sub.id = 1
    mocker.patch("openqabot.types.submissions.retried_requests.get").return_value.json.return_value = [{"id": 1}]
    mocker.patch.object(sub, "revisions_with_fallback", return_value=None)
    ctx = SubContext(sub, "arch", "flavor", {})
    assert Submissions.find_scheduled_job(ctx, "ver", DEFAULT_SUBMISSION_TYPE) is None


def test_find_scheduled_job_passes_project(mocker: MockerFixture) -> None:
    sub = MockSubmission(rev_fallback_value=42, project="SUSE:Maintenance:1")
    sub.id = 1
    get = mocker.patch("openqabot.types.submissions.retried_requests.get")
    get.return_value.json.return_value = []
    ctx = SubContext(sub, "arch", "flavor", {})
    assert Submissions.find_scheduled_job(ctx, "ver", DEFAULT_SUBMISSION_TYPE) is None
    assert get.call_args.kwargs["params"] == {"type": DEFAULT_SUBMISSION_TYPE, "project": "SUSE:Maintenance:1"}


def test_handle_submission_embargoed_skip() -> None:
    sub = MockSubmission()
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    # Patch filter_embargoed to return True
    submissions_obj.filter_embargoed = lambda _: True  # ty: ignore[invalid-assignment]
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data={})
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_handle_submission_staging_skip() -> None:
    sub = MockSubmission()
    sub.staging = True
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data={})
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    assert submissions_obj.handle_submission(ctx, cfg) is None

    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    data = {"packages": ["somepkg"]}
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=data)
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_handle_submission_excluded_packages_skip() -> None:
    sub = MockSubmission(id=1, contains_package_value=True)
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    data = {"excluded_packages": ["badpkg"]}
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=data)
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    assert submissions_obj.handle_submission(ctx, cfg) is None


@pytest.mark.parametrize("blocked", [True, False])
def test_should_skip_central_blocklist(*, blocked: bool) -> None:
    """should_skip honors the central blocklist after per-flavor package/channel checks pass."""
    sub = MockSubmission(id=1, ongoing=True, staging=False, contains_package_value=blocked)
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config={"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {}}}},
            global_excluded_packages=["kernel-livepatch"] if blocked else None,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data={})
    cfg = SubConfig(ci_url=None, ignore_onetime=True)
    matches = {"OS_TEST_ISSUES": [Repos("SLES", "15-SP3", "x86_64")]}
    assert submissions_obj.should_skip(ctx, cfg, matches) is blocked


def test_handle_submission_livepatch_kgraft(mocker: MockerFixture) -> None:
    sub = MockSubmission(
        id=1,
        livepatch=True,
        packages=["kernel-livepatch-foo"],
        channels=[Repos("SLES", "15-SP3", "x86_64")],
        rev_fallback_value=123,
    )

    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    mocker.patch.object(submissions_obj, "find_scheduled_job", return_value=None)

    result = submissions_obj.handle_submission(ctx, cfg)
    assert result is not None
    assert result["openqa"]["KGRAFT"] == "1"


def test_handle_submission_no_issue_skip() -> None:
    sub = MockSubmission(id=1, channels=[], rev_fallback_value=123)

    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_handle_submission_required_issues_skip() -> None:
    sub = MockSubmission(id=1, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123)

    test_config = {
        "FLAVOR": {
            "AAA": {
                "archs": ["x86_64"],
                "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"},
                "required_issues": ["LTSS_TEST_ISSUES"],
            }
        }
    }
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_handle_submission_already_scheduled(mocker: MockerFixture) -> None:
    sub = MockSubmission(id=1, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123)

    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    mocker.patch.object(submissions_obj, "find_scheduled_job", return_value={})
    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_handle_submission_kernel_no_product_repo_skip(mocker: MockerFixture) -> None:
    sub = MockSubmission(id=1, livepatch=False, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123)

    test_config = {
        "FLAVOR": {
            "SomeKernel-Flavor": {
                "archs": ["x86_64"],
                "issues": {"NOT_PRODUCT_REPO": "SLES:15-SP3"},
            }
        }
    }
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(
        sub=sub,
        arch="x86_64",
        flavor="SomeKernel-Flavor",
        data=submissions_obj.flavors["SomeKernel-Flavor"],
    )
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    mocker.patch.object(submissions_obj, "find_scheduled_job", return_value=None)

    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_handle_submission_singlearch_no_aggregate(mocker: MockerFixture) -> None:
    sub = MockSubmission(
        id=1,
        packages=["singlepkg"],
        channels=[Repos("SLES", "15-SP3", "x86_64")],
        rev_fallback_value=123,
    )

    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings={"singlepkg"},
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    mocker.patch.object(submissions_obj, "find_scheduled_job", return_value=None)

    result = submissions_obj.handle_submission(ctx, cfg)
    assert result is not None
    assert result["qem"]["withAggregate"] is False


@pytest.mark.parametrize(
    "aggregate_check",
    [
        {"aggregate_check_true": ["OS_TEST_ISSUES"]},
        {"aggregate_check_false": ["OS_TEST_ISSUES"]},
        {"aggregate_check_false": ["SOMETHING_ELSE"]},
    ],
)
def test_handle_submission_should_aggregate_logic(mocker: MockerFixture, aggregate_check: dict) -> None:
    sub = MockSubmission(id=1, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123)
    flavor_data: dict[str, Any] = {
        "archs": ["x86_64"],
        "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"},
        "aggregate_job": False,
    }
    flavor_data.update(aggregate_check)

    test_config = {"FLAVOR": {"AAA": flavor_data}}
    submissions_obj = _get_submissions_obj(test_config=test_config)
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    mocker.patch.object(submissions_obj, "find_scheduled_job", return_value=None)

    result = submissions_obj.handle_submission(ctx, cfg)
    assert result is not None
    assert result["qem"]["withAggregate"] is False


def test_handle_submission_params_expand_forbidden(mocker: MockerFixture) -> None:
    sub = MockSubmission(id=1, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123)
    test_config = {
        "FLAVOR": {
            "AAA": {
                "archs": ["x86_64"],
                "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"},
                "params_expand": {"DISTRI": "forbidden"},
            }
        }
    }
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    mocker.patch.object(submissions_obj, "find_scheduled_job", return_value=None)

    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_handle_submission_pc_tools_image_fail(mocker: MockerFixture) -> None:
    sub = MockSubmission(id=1, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123)
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES", "PUBLIC_CLOUD_TOOLS_IMAGE_QUERY": "test"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    mocker.patch.object(submissions_obj, "find_scheduled_job", return_value=None)
    mocker.patch("openqabot.types.submissions.apply_pc_tools_image", return_value={})

    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_handle_submission_pc_pint_image_fail(mocker: MockerFixture) -> None:
    sub = MockSubmission(id=1, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123)
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES", "PUBLIC_CLOUD_PINT_QUERY": "test"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    mocker.patch.object(submissions_obj, "find_scheduled_job", return_value=None)
    mocker.patch(
        "openqabot.types.submissions.apply_publiccloud_pint_image", return_value={"PUBLIC_CLOUD_IMAGE_ID": None}
    )

    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_process_sub_context_norepfound(mocker: MockerFixture) -> None:
    sub = MockSubmission(id=1, project="project", packages=["pkg"])
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data={"archs": ["x86_64"]})
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    mocker.patch.object(submissions_obj, "handle_submission", side_effect=NoRepoFoundError)
    with pytest.raises(NoRepoFoundError):
        submissions_obj.process_sub_context(ctx, cfg)


@pytest.mark.parametrize(
    ("inc_kwargs", "flavor_kwargs", "expected_prio"),
    [
        ({"emu": True, "staging": False}, {}, 30),
        ({"staging": False, "emu": False}, {}, 60),
        ({"staging": False, "emu": False}, {"override_priority": 50}, 50),
        ({}, {"override_priority": 100}, 100),
        ({"staging": False}, {"flavor": "Minimal"}, 55),
        ({"staging": False, "priority": 100}, {}, 325),
        ({"staging": False, "priority": 100}, {"flavor": "Minimal"}, 320),
        ({"staging": False, "emu": True, "priority": 100}, {}, 295),
        ({"priority": 200}, {}, 275),
        ({"priority": 650}, {}, 50),
        ({"priority": 1100}, {}, -175),
        ({}, {"override_priority": 0}, 0),
    ],
)
def test_handle_submission_priority_logic(
    mocker: MockerFixture, inc_kwargs: dict, flavor_kwargs: dict, expected_prio: int
) -> None:
    flavor = flavor_kwargs.pop("flavor", "AAA")
    sub = MockSubmission(id=1, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123, **inc_kwargs)
    flavor_data = {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"}}
    flavor_data.update(flavor_kwargs)
    test_config = {"FLAVOR": {flavor: flavor_data}}
    submissions_obj = _get_submissions_obj(test_config=test_config)
    ctx = SubContext(sub=sub, arch="x86_64", flavor=flavor, data=submissions_obj.flavors[flavor])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    mocker.patch.object(submissions_obj, "find_scheduled_job", return_value=None)
    result = submissions_obj.handle_submission(ctx, cfg)
    assert result is not None
    assert result["openqa"]["_PRIORITY"] == expected_prio


def test_handle_submission_pc_tools_image_success(mocker: MockerFixture) -> None:
    sub = MockSubmission(id=1, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123)
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES", "PUBLIC_CLOUD_TOOLS_IMAGE_QUERY": "test"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    mocker.patch.object(submissions_obj, "find_scheduled_job", return_value=None)
    mocker.patch(
        "openqabot.types.submissions.apply_pc_tools_image",
        return_value={"PUBLIC_CLOUD_TOOLS_IMAGE_BASE": "some_image"},
    )
    result = submissions_obj.handle_submission(ctx, cfg)
    assert result is not None
    assert result["openqa"]["PUBLIC_CLOUD_TOOLS_IMAGE_BASE"] == "some_image"

    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    mocker.patch(
        "openqabot.types.submissions.apply_publiccloud_pint_image",
        return_value={"PUBLIC_CLOUD_IMAGE_ID": "ami-12345"},
    )
    settings = {"PUBLIC_CLOUD_PINT_QUERY": "query"}
    result = submissions_obj.apply_pc_images(settings)
    assert result == {"PUBLIC_CLOUD_IMAGE_ID": "ami-12345"}


def test_handle_submission_no_revisions_return_none() -> None:
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {}}}}
    sub_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    sub = MockSubmission(id=1, rrid="RRID", revisions=None, channels=[])
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data={})
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    assert sub_obj.handle_submission(ctx, cfg) is None


def test_handle_submission_compute_revisions_fail() -> None:
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"I": "p:v"}}}}
    submissions_obj = _get_submissions_obj(test_config=test_config)
    sub = MockSubmission(compute_revisions_value=False, channels=[Repos("p", "v", "x86_64")])
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_handle_submission_revisions_fallback_none() -> None:
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"I": "p:v"}}}}
    submissions_obj = _get_submissions_obj(test_config=test_config)
    sub = MockSubmission(
        id=1,
        rrid="RRID",
        compute_revisions_value=True,
        rev_fallback_value=None,
        channels=[Repos("p", "v", "x86_64")],
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    assert submissions_obj.handle_submission(ctx, cfg) is None


def test_should_skip_embargoed(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    caplog.set_level(logging.INFO)
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )
    mocker.patch.object(submissions_obj, "filter_embargoed", return_value=True)
    sub = MockSubmission(id=1, rrid="RRID", revisions=None, channels=[], embargoed=True)
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data={})
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    assert submissions_obj.should_skip(ctx, cfg, {}) is True
    assert "Submission smelt:1 skipped: Embargoed and embargo-filtering enabled" in caplog.text


def test_should_skip_kernel_missing_repo(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config={"FLAVOR": {}},
        ),
        extrasettings=set(),
    )
    sub = MockSubmission(id=1, rrid="RRID", revisions=None, channels=[], livepatch=False)
    ctx = SubContext(sub=sub, arch="x86_64", flavor="Kernel-Default", data={})
    cfg = SubConfig(ci_url=None, ignore_onetime=False)
    matches = {"OTHER_ISSUE": [Repos("p", "v", "a")]}
    assert submissions_obj.should_skip(ctx, cfg, matches) is True
    assert "Kernel submission missing product repository" in caplog.text
    matches = {"OS_TEST_ISSUES": [Repos("p", "v", "a")]}
    assert submissions_obj.should_skip(ctx, cfg, matches) is False


@pytest.mark.parametrize(
    ("data", "matches", "expected", "log_msg"),
    [
        (
            {"aggregate_job": False, "aggregate_check_true": ["MATCH"]},
            {"MATCH", "OTHER"},
            False,
            "Submission smelt:1: Aggregate job not required",
        ),
        (
            {"aggregate_job": False, "aggregate_check_false": ["MISSING"]},
            {"OTHER"},
            False,
            "Submission smelt:1: Aggregate job not required",
        ),
        (
            {"aggregate_job": False, "aggregate_check_true": ["POS"], "aggregate_check_false": ["NEG"]},
            {"NEG"},
            True,
            None,
        ),
    ],
)
def test_is_aggregate_needed_logic(
    caplog: pytest.LogCaptureFixture, *, data: dict, matches: set, expected: bool, log_msg: str | None
) -> None:
    caplog.set_level(logging.INFO)
    submissions_obj = _get_submissions_obj(test_config={"FLAVOR": {}})
    sub = MockSubmission(id=1, rrid="RRID", revisions=None, channels=[])
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=data)
    assert submissions_obj.is_aggregate_needed(ctx, matches) is expected
    if log_msg:
        assert log_msg in caplog.text


def test_handle_submission_prevents_empty_incident_repo() -> None:
    arch, flavor, version = "x86_64", "Server-DVD-HA-Incidents", "15-SP7"
    config = {"FLAVOR": {flavor: {"archs": [arch], "issues": {"BASE_TEST_ISSUES": "SLE:any#15-SP7"}}}}
    subs = Submissions(JobConfig("SLE", None, "MISMATCH", {"VERSION": version, "DISTRI": "sle"}, config), set())

    sub = MockSubmission()
    sub.channels = [Repos("SLE", "any", arch, "15-SP7")]
    sub.revisions = {ArchVer(arch, "MISMATCH"): 12345}

    ctx = SubContext(sub, arch, flavor, subs.flavors[flavor])
    cfg = SubConfig(ci_url=None, ignore_onetime=True)

    res = subs.handle_submission(ctx, cfg)

    assert res is not None
    assert (
        res["openqa"]["INCIDENT_REPO"]
        == "http://%REPO_MIRROR_HOST%/ibs/SUSE:/Maintenance:/0/SUSE_Updates_SLE_any_x86_64"
    )


def test_handle_submission_packages_mismatch() -> None:
    sub = MockSubmission(id=1, contains_package_value=False)
    test_config = {"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {}}}}
    submissions_obj = Submissions(
        JobConfig(
            product="SLES",
            product_repo=None,
            product_version=None,
            settings={"VERSION": "15-SP3", "DISTRI": "SLES"},
            config=test_config,
        ),
        extrasettings=set(),
    )

    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data={"packages": ["foo"]})
    cfg = SubConfig(ci_url=None, ignore_onetime=False)

    assert submissions_obj.should_skip(ctx, cfg, {}) is True


_MATCHES = {"OS_TEST_ISSUES": [Repos("SLES", "15-SP3", "x86_64")]}


@pytest.mark.parametrize(
    "matched",
    [
        pytest.param({}, id="dashboard-error-placeholder"),
        pytest.param({"settings": {"_PRIORITY": 325}}, id="stored-priority-unchanged"),
    ],
)
def test_should_skip_reprioritization_skips_unchanged_priority(mocker: MockerFixture, matched: dict[str, Any]) -> None:
    obj, ctx, _ = _reprio_ctx(325, 100)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    openqa_client = mocker.patch("openqabot.types.reprioritize._openqa_client")
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    openqa_client.assert_not_called()
    put.assert_not_called()


def test_should_skip_dry_run_logs_would_reprioritize(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.types.reprioritize")
    sub = MockSubmission(id=1, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123, staging=False)
    submissions_obj = _get_submissions_obj(
        test_config={"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"}}}}
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    mocker.patch.object(
        Submissions,
        "find_scheduled_job",
        return_value={
            "settings": {
                "_PRIORITY": 300,
                "BUILD": ":smelt:1:pkg",
                "DISTRI": "SLES",
                "FLAVOR": "AAA",
                "ARCH": "x86_64",
                "VERSION": "15-SP3",
                "REPOHASH": 123,
            },
            "flavor": "AAA",
            "arch": "x86_64",
            "version": "15-SP3",
        },
    )
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.dry = True
    client.get_scheduled_jobs_by_build.return_value = [
        {
            "id": 11,
            "priority": 356,
            "settings": {"FLAVOR": "AAA", "ARCH": "x86_64", "VERSION": "15-SP3", "REPOHASH": "123"},
        }
    ]
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")

    assert submissions_obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True
    assert any("Would reprioritize openQA job 11 from 356 to 116" in m for m in caplog.messages)
    client.get_scheduled_jobs_by_build.assert_called_once_with(
        ":smelt:1:pkg", distri="SLES", version="15-SP3", flavor="AAA", arch="x86_64"
    )
    client.set_priority.assert_not_called()
    put.assert_not_called()


def test_should_skip_no_candidate_when_not_scheduled(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.types.submissions")
    sub = MockSubmission(id=1, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123, staging=False)
    submissions_obj = _get_submissions_obj(
        test_config={"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"}}}}
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=submissions_obj.flavors["AAA"])
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=None)

    assert submissions_obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is False
    assert not any("Reprioritization candidate" in m for m in caplog.messages)


def _scheduled_job(job_id: int, priority: int | None, repohash: str = "123") -> dict[str, Any]:
    return {
        "id": job_id,
        "priority": priority,
        "settings": {"FLAVOR": "AAA", "ARCH": "x86_64", "VERSION": "15-SP3", "REPOHASH": repohash},
    }


def _reprio_ctx(
    stored: int | None = None, priority: int | None = None
) -> tuple[Submissions, SubContext, dict[str, Any]]:
    sub = MockSubmission(id=1, channels=[Repos("SLES", "15-SP3", "x86_64")], rev_fallback_value=123, priority=priority)
    obj = _get_submissions_obj(
        test_config={"FLAVOR": {"AAA": {"archs": ["x86_64"], "issues": {"OS_TEST_ISSUES": "SLES:15-SP3"}}}}
    )
    ctx = SubContext(sub=sub, arch="x86_64", flavor="AAA", data=obj.flavors["AAA"])
    settings = {
        "_PRIORITY": stored,
        "BUILD": ":smelt:1:pkg",
        "DISTRI": "SLES",
        "FLAVOR": "AAA",
        "ARCH": "x86_64",
        "VERSION": "15-SP3",
        "REPOHASH": 123,
    }
    matched = {
        "id": 7,
        "incident": 1,
        "project": "SUSE:Maintenance:1",
        "type": "smelt",
        "arch": "x86_64",
        "flavor": "AAA",
        "version": "15-SP3",
        "withAggregate": False,
        "settings": settings,
    }
    return obj, ctx, matched


@pytest.mark.parametrize(
    ("stored", "priority", "expected_target", "expected_stored"),
    [
        pytest.param(300, 100, 381, 325, id="delta-applied-preserving-throttling"),
        pytest.param(323, 100, None, None, id="delta-below-min-prio-delta-skipped"),
        pytest.param(None, None, 366, 60, id="no-stored-priority-uses-default-baseline"),
    ],
)
def test_should_skip_reprioritizes_scheduled_job(
    mocker: MockerFixture,
    *,
    stored: int | None,
    priority: int | None,
    expected_target: int | None,
    expected_stored: int | None,
) -> None:
    obj, ctx, matched = _reprio_ctx(stored, priority)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.dry = False
    client.get_scheduled_jobs_by_build.return_value = [
        {
            "id": 11,
            "priority": 356,
            "settings": {"FLAVOR": "AAA", "ARCH": "x86_64", "VERSION": "15-SP3", "REPOHASH": "123"},
        },
        {
            "id": 12,
            "priority": 156,
            "settings": {"FLAVOR": "AAA", "ARCH": "x86_64", "VERSION": "15-SP3", "REPOHASH": "999"},
        },
        {
            "id": 13,
            "priority": None,
            "settings": {"FLAVOR": "AAA", "ARCH": "x86_64", "VERSION": "15-SP3", "REPOHASH": "123"},
        },
    ]
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")
    put.return_value.status_code = 200

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    if expected_target is None:
        client.set_priority.assert_not_called()
        put.assert_not_called()
        return
    client.set_priority.assert_called_once_with(11, expected_target)
    payload = put.call_args.kwargs["json"]
    assert payload["settings"]["_PRIORITY"] == expected_stored
    assert "id" not in payload


def test_should_skip_reprioritization_without_build_skips_openqa(mocker: MockerFixture) -> None:
    obj, ctx, matched = _reprio_ctx(300, 100)
    matched["settings"].pop("BUILD")
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.dry = False
    mocker.patch("openqabot.types.reprioritize.dashboard.put")

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    client.get_scheduled_jobs_by_build.assert_not_called()


def test_should_skip_reprioritization_skips_dashboard_update_without_applied_job(mocker: MockerFixture) -> None:
    obj, ctx, matched = _reprio_ctx(300, 100)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.dry = False
    client.set_priority.return_value = False
    client.get_scheduled_jobs_by_build.return_value = [
        {
            "id": 11,
            "priority": 350,
            "settings": {"FLAVOR": "AAA", "ARCH": "x86_64", "VERSION": "15-SP3", "REPOHASH": "123"},
        }
    ]
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    client.set_priority.assert_called_once()
    put.assert_not_called()


@pytest.mark.parametrize(
    ("status", "raises", "expected_log"),
    [
        pytest.param(500, False, "Dashboard update failed with status 500", id="non-2xx-logged"),
        pytest.param(200, True, "Dashboard update failed: could not store", id="request-error-logged"),
    ],
)
def test_should_skip_reprioritization_logs_dashboard_update_failure(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture, status: int, *, raises: bool, expected_log: str
) -> None:
    caplog.set_level(logging.INFO, logger="bot.types.submissions")
    obj, ctx, matched = _reprio_ctx(300, 100)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.dry = False
    client.get_scheduled_jobs_by_build.return_value = [
        {
            "id": 11,
            "priority": 356,
            "settings": {"FLAVOR": "AAA", "ARCH": "x86_64", "VERSION": "15-SP3", "REPOHASH": "123"},
        }
    ]
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")
    put.return_value.status_code = status
    put.return_value.text = "boom"
    if raises:
        put.side_effect = requests.exceptions.RequestException("boom")

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    assert any(expected_log in message for message in caplog.messages)
    assert client.set_priority.call_args_list == [call(11, 381), call(11, 356)]


def test_should_skip_reprioritization_keeps_stored_priority_without_scheduled_job(
    mocker: MockerFixture,
) -> None:
    obj, ctx, matched = _reprio_ctx(300, 100)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.dry = False
    client.get_scheduled_jobs_by_build.return_value = []
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    client.set_priority.assert_not_called()
    put.assert_not_called()


@pytest.mark.parametrize(
    ("settings", "client_called"),
    [
        pytest.param(None, True, id="settings-null-queried-but-not-stored"),
        pytest.param({"_PRIORITY": "325"}, False, id="stored-priority-as-text-reads-as-unchanged"),
        pytest.param({"_PRIORITY": None}, True, id="stored-priority-null-treated-as-absent"),
        pytest.param({"_PRIORITY": "not-a-number"}, True, id="stored-priority-unparsable-treated-as-absent"),
        pytest.param({"_PRIORITY": {"nested": 1}}, True, id="stored-priority-mapping-treated-as-absent"),
    ],
)
def test_should_skip_reprioritization_tolerates_malformed_row(
    mocker: MockerFixture, settings: dict[str, Any] | None, *, client_called: bool
) -> None:
    obj, ctx, matched = _reprio_ctx(300, 100)
    matched["settings"] = settings
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client")
    client.return_value.get_scheduled_jobs_by_build.return_value = None
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    assert client.called is client_called
    put.assert_not_called()


def test_should_skip_reprioritization_ignores_job_without_usable_id(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.types.reprioritize")
    obj, ctx, matched = _reprio_ctx(300, 100)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.dry = False
    client.get_scheduled_jobs_by_build.return_value = [
        {"id": None, "priority": 356, "settings": _scheduled_job(1, 356)["settings"]}
    ]
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")
    put.return_value.status_code = 200

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    client.set_priority.assert_not_called()
    assert any("without a usable id or priority" in message for message in caplog.messages)
    assert put.call_args.kwargs["json"]["settings"]["_PRIORITY"] == 325


def test_should_skip_reprioritization_stores_nothing_when_openqa_query_fails(mocker: MockerFixture) -> None:
    obj, ctx, matched = _reprio_ctx(300, 100)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.dry = False
    client.get_scheduled_jobs_by_build.return_value = None
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    client.set_priority.assert_not_called()
    put.assert_not_called()


def test_should_skip_reprioritization_skips_other_openqa_instances(mocker: MockerFixture) -> None:
    obj, ctx, matched = _reprio_ctx(300, 100)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.__bool__.return_value = False
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    client.get_scheduled_jobs_by_build.assert_not_called()
    client.set_priority.assert_not_called()
    put.assert_not_called()


def test_should_skip_reprioritization_restores_jobs_after_failed_write(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    obj, ctx, matched = _reprio_ctx(300, 100)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.dry = False
    client.get_scheduled_jobs_by_build.return_value = [_scheduled_job(11, 356), _scheduled_job(12, 200)]
    client.set_priority.side_effect = [True, False, True]
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    assert client.set_priority.call_args_list == [call(11, 381), call(12, 225), call(11, 356)]
    put.assert_not_called()
    assert any("Could not reprioritize openQA job 12, it keeps priority 200" in m for m in caplog.messages)


def test_should_skip_reprioritization_logs_failed_restore(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    obj, ctx, matched = _reprio_ctx(300, 100)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.dry = False
    client.get_scheduled_jobs_by_build.return_value = [_scheduled_job(11, 356), _scheduled_job(12, 200)]
    client.set_priority.side_effect = [True, False, False]
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    put.assert_not_called()
    assert any("Could not restore priority 356 of openQA job 11" in m for m in caplog.messages)


def test_should_skip_reprioritization_skips_job_already_at_target(mocker: MockerFixture) -> None:
    obj, ctx, matched = _reprio_ctx(None, 650)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    mocker.patch("openqabot.types.reprioritize.settings.min_prio_delta", 0)
    client = mocker.patch("openqabot.types.reprioritize._openqa_client").return_value
    client.dry = False
    client.get_scheduled_jobs_by_build.return_value = [_scheduled_job(11, 50)]
    put = mocker.patch("openqabot.types.reprioritize.dashboard.put")
    put.return_value.status_code = 200

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    client.set_priority.assert_not_called()
    assert put.call_args.kwargs["json"]["settings"]["_PRIORITY"] == 50


def test_should_skip_continues_when_reprioritization_raises(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    obj, ctx, matched = _reprio_ctx(300, 100)
    mocker.patch.object(Submissions, "find_scheduled_job", return_value=matched)
    mocker.patch("openqabot.types.reprioritize.scheduled", side_effect=requests.exceptions.ConnectionError("boom"))

    assert obj.should_skip(ctx, SubConfig(ci_url=None, ignore_onetime=False), _MATCHES) is True

    assert any("Reprioritizing submission smelt:1 failed, scheduling continues" in m for m in caplog.messages)
