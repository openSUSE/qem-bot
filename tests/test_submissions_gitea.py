# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test Submissions Gitea."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import responses

from openqabot.config import settings as global_settings
from openqabot.types.baseconf import JobConfig
from openqabot.types.channels import Repos
from openqabot.types.submissions import Submissions
from openqabot.types.types import ArchVer

from .fixtures.submissions import MockSubmission

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


def _assert_gitea_settings(
    result: dict,
    *,
    arch: str,
    flavor: str,
    sub_id: int,
    sub_type: str,
    product_ver: str,
    repo_hash: int,
    expected_repo: str,
    distri: str,
) -> None:
    qem = result["qem"]
    assert qem["arch"] == arch
    assert qem["flavor"] == flavor
    assert qem["incident"] == sub_id
    assert qem["version"] == product_ver
    assert qem["withAggregate"]

    expected_settings = {
        "ARCH": arch,
        "BASE_TEST_ISSUES": str(sub_id),
        "BUILD": f":{sub_type}:{sub_id}:pkg",
        "DISTRI": distri,
        "FLAVOR": flavor,
        "INCIDENT_ID": sub_id,
        "SUBMISSION_ID": f"{sub_type}:{sub_id}",
        "INCIDENT_REPO": f"{expected_repo}-{arch}/",
        "REPOHASH": repo_hash,
        "VERSION": f"{product_ver}:git-{sub_id}",
    }

    for s in [result["openqa"], qem["settings"]]:
        actual = {k: s[k] for k in expected_settings}
        assert actual == expected_settings


@responses.activate
def test_gitea_submissions() -> None:
    # declare fields of Repos used in this test
    product = "SUSE:SLFO"  # "product" is used to store the name of the codestream in Gitea-based submissions …
    version = "1.1.99:PullRequest:166:SLES"  # … and version is the full project including the product
    archs = ["x86_64", "aarch64"]
    product_ver = "15.99"

    # declare meta-data
    settings = {"VERSION": product_ver, "DISTRI": "sles"}
    issues = {"BASE_TEST_ISSUES": "SLFO:1.1.99#15.99"}
    flavor = "AAA"
    test_config = {"FLAVOR": {flavor: {"archs": archs, "issues": issues, "versioned_by_submission": True}}}

    # no jobs scheduled yet on the dashboard
    responses.add(responses.GET, f"{global_settings.qem_dashboard_url}api/incident_settings/42", json=[])

    # create a Git-based submission
    sub = MockSubmission(type="git")
    sub.id = 42
    repo_hash = 12345
    sub.channels = [Repos(product, version, arch, product_ver) for arch in archs]
    sub.revisions = {ArchVer(arch, product_ver): repo_hash for arch in archs}

    # compute openQA/dashboard settings for submission and check results
    subs = Submissions(JobConfig("SLFO", None, None, settings, test_config), set())
    subs.singlearch = set()
    expected_repo = "http://%REPO_MIRROR_HOST%/ibs/SUSE:/SLFO:/1.1.99:/PullRequest:/166:/SLES/product/repo/SLES-15.99"
    res = subs(submissions=[sub], ci_url="", ignore_onetime=False)
    assert len(res) == len(archs)
    for arch, result in zip(archs, res, strict=True):
        _assert_gitea_settings(
            result,
            arch=arch,
            flavor=flavor,
            sub_id=sub.id,
            sub_type=sub.type,
            product_ver=product_ver,
            repo_hash=repo_hash,
            expected_repo=expected_repo,
            distri=settings["DISTRI"],
        )


def test_gitea_repo_url_of_other_product_channel(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.loader.repourl.published_products", return_value=frozenset({"SLES-NVIDIA"}))
    subs = Submissions(JobConfig("SLFO", ["SLES"], "16.1", {}, {"FLAVOR": {}}), set())
    sub = MockSubmission(type="git")
    channel = Repos("SUSE:SLFO", "1.3:PullRequest:10936:SLES-NVIDIA", "aarch64", "16.1")

    url = subs.make_repo_url(sub, channel)

    expected_repo = (
        f"{global_settings.download_base_url}/SUSE:/SLFO:/1.3:/PullRequest:/10936:/SLES-NVIDIA"
        "/product/repo/SLES-NVIDIA-16.1-aarch64/"
    )
    assert url == expected_repo


@pytest.mark.parametrize(
    ("product_repo", "expected_product"),
    [
        (["SLES"], "SLES"),
        (["SLES-NVIDIA"], "SLES-NVIDIA"),
    ],
)
@responses.activate
def test_gitea_incident_repo_only_of_configured_product(
    mocker: MockerFixture, product_repo: list[str], expected_product: str
) -> None:
    def published(obs_project: str, _arch: str) -> frozenset[str]:
        return frozenset({obs_project.rsplit(":", 1)[-1]})

    mocker.patch("openqabot.loader.repourl.published_products", side_effect=published)
    responses.add(responses.GET, f"{global_settings.qem_dashboard_url}api/incident_settings/11023", json=[])
    settings = {"VERSION": "16.1", "DISTRI": "sle"}
    test_config = {"FLAVOR": {"AAA": {"archs": ["aarch64"], "issues": {"OS_TEST_ISSUES": "SLFO:1.3"}}}}
    sub = MockSubmission(type="git")
    sub.id = 11023
    sub.channels = [
        Repos("SUSE:SLFO", f"1.3:PullRequest:11023:{product}", "aarch64", "16.1") for product in ("SLES", "SLES-NVIDIA")
    ]
    sub.revisions = {ArchVer("aarch64", "16.1"): 12345}
    subs = Submissions(JobConfig("SLFO", product_repo, "16.1", settings, test_config), set())
    subs.singlearch = set()

    res = subs(submissions=[sub], ci_url="", ignore_onetime=False)

    expected_repo = (
        f"{global_settings.download_base_url}/SUSE:/SLFO:/1.3:/PullRequest:/11023:/{expected_product}"
        f"/product/repo/{expected_product}-16.1-aarch64/"
    )
    assert [r["openqa"]["INCIDENT_REPO"] for r in res] == [expected_repo]
