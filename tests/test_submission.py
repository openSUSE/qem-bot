# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test Submission."""

from __future__ import annotations

import logging
from copy import deepcopy
from typing import TYPE_CHECKING, Any, NoReturn
from unittest.mock import MagicMock

import pytest

from openqabot.errors import EmptyChannelsError, EmptyPackagesError, NoRepoFoundError
from openqabot.loader.repohash import RepoOptions
from openqabot.types.channels import Repos
from openqabot.types.submission import Submission, sort_packages
from openqabot.types.types import ArchVer

from .fixtures.submissions import MockSubmission

if TYPE_CHECKING:
    from collections.abc import Generator

    from pytest_mock import MockerFixture

test_data = {
    "approved": False,
    "channels": [
        "SUSE:Updates:openSUSE-SLE:15.4",
        "SUSE:Updates:SLE-Module-Development-Tools-OBS:15-SP4:aarch64",
        "SUSE:Updates:SLE-Module-Development-Tools-OBS:15-SP4:x86_64",
        "SUSE:SLE-15-SP4:Update",
        "SUSE:Updates:SLE-Module-Public-Cloud:15-SP4:x86_64",
        "SUSE:Updates:SLE-Module-Public-Cloud:15-SP4:aarch64",
    ],
    "emu": False,
    "inReview": True,
    "inReviewQAM": True,
    "isActive": True,
    "number": 24618,
    "packages": ["some", "package", "name"],
    "project": "SUSE:Maintenance:24618",
    "rr_number": 274060,
    "embargoed": True,
    "priority": 600,
}


@pytest.mark.parametrize(
    ("packages", "expected_first"),
    [
        pytest.param(
            [
                "dtb-aarch64",
                "dtb-armv7l",
                "kernel-64kb",
                "kernel-debug",
                "kernel-default",
                "kernel-default-base",
                "kernel-docs",
                "kernel-kvmsmall",
                "kernel-livepatch-SLE15-SP6_Update_29",
                "kernel-lpae",
                "kernel-obs-build",
                "kernel-obs-qa",
                "kernel-source",
                "kernel-syms",
                "kernel-zfcpdump",
            ],
            "kernel-default",
            id="kernel source wins over arch/flavor variants",
        ),
        pytest.param(["nginx"], "nginx", id="single package unchanged"),
        pytest.param(["curl", "libcurl4", "libcurl-devel"], "curl", id="devel subpackage demoted"),
        pytest.param(["foo-devel", "foo-debuginfo"], "foo-devel", id="all-demoted falls back to shortest"),
        pytest.param(["bbb", "aaa"], "aaa", id="alphabetical tie-break for determinism"),
    ],
)
def test_sort_packages_representative_first(packages: list[str], expected_first: str) -> None:
    assert sort_packages(packages)[0] == expected_first


@pytest.fixture
def mock_good(mocker: MockerFixture) -> Generator[None]:
    def fake(*_args: Any, **_kwargs: Any) -> int:
        return 12345

    return mocker.patch("openqabot.types.submission.get_max_revision", side_effect=fake)


@pytest.fixture
def mock_ex(mocker: MockerFixture) -> Generator[None]:
    def fake(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise NoRepoFoundError

    return mocker.patch("openqabot.types.submission.get_max_revision", side_effect=fake)


@pytest.mark.usefixtures("mock_good")
def test_sub_normal() -> None:
    sub = Submission(test_data)

    assert not sub.livepatch
    assert not sub.emu
    assert not sub.staging
    assert sub.embargoed
    assert str(sub) == "smelt:24618"
    assert repr(sub) == "<Submission: smelt:SUSE:Maintenance:24618:274060>"
    assert sub.id == 24618
    assert sub.rrid == "SUSE:Maintenance:24618:274060"
    assert sub.is_gitea is False
    assert sub.format_link("Label", "http://url", "http://img") == "[Label](http://url)"
    assert sub.format_link("Label", "http://url") == "[Label](http://url)"
    assert sub.format_link("Label", "http://url?a=1&b=2") == "[Label](http://url?a=1&amp;b=2)"
    sub_git = Submission({**test_data, "type": "git"})
    assert sub_git.is_gitea is True
    assert sub_git.format_link("Label", "http://url", "http://img") == "[![Label](http://img)](http://url)"
    assert sub_git.format_link("Label", "http://url") == "[Label](http://url)"
    assert sub_git.format_link("Label", "http://url?a=1&b=2") == "[Label](http://url?a=1&b=2)"
    assert sub.channels == [
        Repos(product="openSUSE-SLE", version="15.4", arch="x86_64"),
        Repos(product="SLE-Module-Public-Cloud", version="15-SP4", arch="x86_64"),
        Repos(product="SLE-Module-Public-Cloud", version="15-SP4", arch="aarch64"),
    ]
    assert sub.contains_package(["foo", "bar", "some"])
    assert not sub.contains_package(["foo", "bar"])


@pytest.mark.usefixtures("mock_good")
def test_sub_normal_livepatch() -> None:
    modified_data = deepcopy(test_data)
    modified_data["packages"] = ["kernel-livepatch"]
    sub = Submission(modified_data)

    assert sub.livepatch


@pytest.mark.usefixtures("mock_ex")
def test_sub_norepo() -> None:
    sub = Submission(test_data)
    assert sub.revisions_with_fallback("x86_64", "15-SP4") is None


@pytest.mark.usefixtures("mock_good")
def test_sub_nopackage() -> None:
    bad_data = deepcopy(test_data)
    bad_data["packages"] = []
    with pytest.raises(EmptyPackagesError):
        Submission(bad_data)


@pytest.mark.usefixtures("mock_good")
def test_sub_nochannels() -> None:
    bad_data = deepcopy(test_data)
    bad_data["channels"] = []
    with pytest.raises(EmptyChannelsError):
        Submission(bad_data)


@pytest.mark.usefixtures("mock_good")
def test_sub_channels_of_no_known_family_are_ignored() -> None:
    bad_data = deepcopy(test_data)
    bad_data["channels"] = [
        "SUSE:SLE-15-SP4:Update:x86_64",
        "home:okurz:branches:SLES:15-SP4:x86_64",
    ]

    with pytest.raises(EmptyChannelsError):
        Submission(bad_data)


@pytest.mark.usefixtures("mock_good")
def test_sub_nochannels2() -> None:
    bad_data = deepcopy(test_data)
    bad_data["channels"] = [
        "SUSE:SLE-15-SP4:Update",
        "SUSE:Updates:SLE-Module-Development-Tools-OBS:15-SP4:x86_64",
        "SUSE:Updates:SLE-Module-SUSE-Manager-Server:15-SP4:aarch64",
    ]
    with pytest.raises(EmptyChannelsError):
        Submission(bad_data)


@pytest.mark.usefixtures("mock_good")
def test_sub_null_elements_ignored() -> None:
    data = deepcopy(test_data)
    data["channels"].append(None)  # ty: ignore
    data["packages"].append(None)  # ty: ignore
    sub = Submission(data)
    # The null elements should just be ignored, and valid ones remain
    assert Repos(product="openSUSE-SLE", version="15.4", arch="x86_64") in sub.channels
    assert "some" in sub.packages
    assert None not in sub.packages


def test_sub_create(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)

    # Test EmptyChannelsError
    bad_data = deepcopy(test_data)
    bad_data["channels"] = []
    assert Submission.create(bad_data) is None
    assert "ignored: No channels found for project" in caplog.text

    # Test EmptyPackagesError
    caplog.clear()
    bad_data = deepcopy(test_data)
    bad_data["packages"] = []
    assert Submission.create(bad_data) is None
    assert "ignored: No packages found for project" in caplog.text


@pytest.mark.usefixtures("mock_good")
def test_sub_revisions() -> None:
    submission = Submission(test_data)
    assert submission.revisions_with_fallback("x86_64", "15-SP4")
    assert submission.revisions_with_fallback("aarch64", "15-SP4")

    unversioned_data = deepcopy(test_data)
    unversioned_data["channels"] = [
        "SUSE:Updates:SLE-Module-HPC:12:x86_64",
    ]
    submission = Submission(unversioned_data)
    assert submission.revisions_with_fallback("x86_64", "12")
    assert submission.revisions_with_fallback("x86_64", "12-SP5")
    assert not submission.revisions_with_fallback("aarch64", "12")
    assert not submission.revisions_with_fallback("aarch64", "12-SP5")


@pytest.mark.usefixtures("mock_good")
def test_slfo_channels_and_revisions() -> None:
    slfo_data = deepcopy(test_data)
    slfo_data["project"] = "SUSE:SLFO"
    slfo_data["channels"] = [
        "SUSE:SLFO:1.1.99:PullRequest:166:SLES:x86_64#15.99",
        "SUSE:SLFO:1.1.99:PullRequest:166:SLES:aarch64#15.99",
    ]
    expected_channels = [
        Repos("SUSE:SLFO", "1.1.99:PullRequest:166:SLES", "x86_64", "15.99"),
        Repos("SUSE:SLFO", "1.1.99:PullRequest:166:SLES", "aarch64", "15.99"),
    ]
    expected_revisions = {
        ArchVer("aarch64", "15.99"): 12345,
        ArchVer("x86_64", "15.99"): 12345,
    }
    submission = Submission(slfo_data)
    submission.compute_revisions_for_product_repo(None, None)
    assert submission.channels == expected_channels
    assert submission.revisions == expected_revisions


def test_sub_rev_multiple_repos(mocker: MockerFixture) -> None:
    data: Any = deepcopy(test_data)
    data["channels"].append("SUSE:Updates:SLE-Module-Basesystem:15-SP4:x86_64")
    sub = Submission(data)
    mock_get_max = mocker.patch("openqabot.types.submission.get_max_revision", return_value=123)
    sub.compute_revisions_for_product_repo(None, None)
    grouped = next(
        call.args[0]
        for call in mock_get_max.call_args_list
        if call.args[1] == "x86_64" and call.args[0][0].version == "15-SP4"
    )
    assert [repo.product for repo in grouped] == ["SLE-Module-Public-Cloud", "SLE-Module-Basesystem"]


def test_sub_rev_no_repo_found(mocker: MockerFixture) -> None:
    sub = Submission(test_data)
    mocker.patch("openqabot.types.submission.get_max_revision", return_value=0)
    assert not sub.compute_revisions_for_product_repo(None, None)


def test_sub_repr_no_rrid() -> None:
    data = deepcopy(test_data)
    data["rr_number"] = None  # ty: ignore[invalid-assignment]
    sub = Submission(data)
    assert repr(sub) == f"<Submission: smelt:{data['project']}>"


def test_sub_is_livepatch_false() -> None:
    data = deepcopy(test_data)
    data["packages"] = ["kernel-default", "kernel-livepatch"]
    sub = Submission(data)
    assert not sub.livepatch


def test_sub_rev_product_repo_list(mocker: MockerFixture) -> None:
    sub = Submission(test_data)
    mock_get_max = mocker.patch("openqabot.types.submission.get_max_revision", return_value=123)
    sub.compute_revisions_for_product_repo(["repo1", "repo2"], None)
    # options is the 4th positional argument (index 3)
    assert mock_get_max.call_args[0][3].product_name == "repo2"


def test_sub_rev_keeps_a_subproject_with_an_embedded_version(mocker: MockerFixture) -> None:
    channels = [Repos("SUSE:SLFO", "1.3:PullRequest:10936:SL-Micro-6.1", "x86_64", "6.1")]
    mocker.patch("openqabot.loader.repourl.published_products", return_value=frozenset({"SL-Micro"}))
    mock_get_max = mocker.patch("openqabot.types.submission.get_max_revision", return_value=123)

    assert Submission.rev(channels, "products/SLFO", RepoOptions("SL-Micro", "6.1")) == {ArchVer("x86_64", "6.1"): 123}

    assert mock_get_max.call_args[0][0] == channels


def test_sub_rev_skips_a_channel_of_a_foreign_product(mocker: MockerFixture) -> None:
    channels = [Repos("SUSE:SLFO", "1.3:PullRequest:10936:SLES-NVIDIA", "x86_64", "16.1")]
    mocker.patch("openqabot.loader.repourl.published_products", return_value=frozenset({"SLES-NVIDIA"}))
    mocker.patch("openqabot.types.submission.get_max_revision")

    with pytest.raises(NoRepoFoundError):
        Submission.rev(channels, "products/SLFO", RepoOptions("SLES", "16.1"))


def test_sub_rev_non_matching_version(mocker: MockerFixture) -> None:
    data = deepcopy(test_data)
    data["channels"] = ["SUSE:Updates:Product:unknown:x86_64"]
    sub = Submission(data)
    mocker.patch("openqabot.types.submission.get_max_revision", return_value=123)
    sub.compute_revisions_for_product_repo(None, None)
    assert sub.revisions is not None
    assert ArchVer("x86_64", "unknown") in sub.revisions


def test_sub_rev_empty_channels() -> None:
    sub = MagicMock(spec=Submission)
    sub.id = 123
    sub.channels = []
    sub.rev_cache_params = None
    sub.rev_logged = False
    sub.project = "project"
    sub.compute_revisions_for_product_repo = Submission.compute_revisions_for_product_repo.__get__(sub, Submission)
    sub.rev = Submission.rev
    assert not sub.compute_revisions_for_product_repo(None, None)


def test_revisions_with_fallback_no_revisions(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    sub = Submission(test_data)
    mocker.patch.object(sub, "compute_revisions_for_product_repo")
    caplog.set_level(logging.DEBUG, logger="bot.types.submission")
    assert sub.revisions_with_fallback("x86_64", "15-SP4") is None
    assert "Submission smelt:24618: No revisions available" in caplog.text


def test_slfo_channels_edge_cases(caplog: pytest.LogCaptureFixture, mocker: MockerFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.types.submission")
    slfo_data = deepcopy(test_data)
    slfo_data["channels"] = [
        "SUSE:SLFO:1.1.99:PullRequest:166:SLES:x86_64#15.99",  # normal
        "SUSE:SLFO:too_short",  # too short, line 58
        "SUSE:SLFO:1.1.99:PullRequest:166:UNKNOWN:x86_64#15.99",  # unknown product, line 64
    ]

    mocker.patch("openqabot.config.settings.obs_products", "SLES")

    submission = Submission(slfo_data)
    submission.log_skipped()

    assert "Submission smelt:24618: Product UNKNOWN is not in considered products" in caplog.text

    caplog.clear()
    mocker.patch("openqabot.config.settings.obs_products", "all")
    submission = Submission(slfo_data)
    submission.log_skipped()
    assert "Product UNKNOWN is not in considered products" not in caplog.text

    caplog.clear()
    mocker.patch("openqabot.config.settings.obs_products", "")
    # Need a channel with no product name
    slfo_data_no_prod = deepcopy(test_data)
    slfo_data_no_prod["channels"] = ["SUSE:SLFO:1.1.99:PullRequest:166:x86_64#15.99"]
    submission = Submission(slfo_data_no_prod)
    assert len(submission.channels) == 1
    assert submission.channels[0].product == "SUSE:SLFO"


def test_compute_revisions_cache_hit(mocker: MockerFixture) -> None:
    submission = Submission(test_data)
    submission.rev_cache_params = (None, None, None)
    submission.revisions = {"some": "data"}  # ty: ignore[invalid-assignment]

    # Should return True without calling rev
    mock_rev = mocker.patch.object(submission, "rev")
    assert submission.compute_revisions_for_product_repo(None, None)
    mock_rev.assert_not_called()


@pytest.mark.usefixtures("mock_good")
def test_compute_revisions_cache_hit_none(mocker: MockerFixture) -> None:
    submission = Submission(test_data)
    # Trigger setting cache params
    submission.compute_revisions_for_product_repo(None, None)
    submission.revisions = None
    # Should return False without calling rev
    mock_rev = mocker.patch.object(submission, "rev")
    assert not submission.compute_revisions_for_product_repo(None, None)
    mock_rev.assert_not_called()


def test_submission_create_empty_packages(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    data = deepcopy(test_data)
    data["packages"] = []  # This triggers EmptyPackagesError

    sub = Submission.create(data)
    assert sub is None
    assert "Submission smelt:24618 ignored: No packages found for project" in caplog.text


def test_compute_revisions_logging_once(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    data = deepcopy(test_data)

    sub = Submission(data)
    # Mock rev to raise NoRepoFoundError
    mocker.patch.object(sub, "rev", side_effect=NoRepoFoundError("test error"))

    # First call should log
    assert not sub.compute_revisions_for_product_repo(None, None)
    assert "RepoHash calculation failed for project SUSE:Maintenance:24618: test error" in caplog.text
    caplog.clear()

    # Second call with same params (cache hit)
    assert not sub.compute_revisions_for_product_repo(None, None)
    assert "RepoHash calculation failed" not in caplog.text

    # Third call with different params (bypass cache, but already logged)
    assert not sub.compute_revisions_for_product_repo("different", "params")
    assert "RepoHash calculation failed" not in caplog.text


def test_sub_rev_limit_archs(mocker: MockerFixture) -> None:
    data = deepcopy(test_data)
    data["channels"] = [
        "SUSE:Updates:SLE-Module-Public-Cloud:15-SP4:x86_64",
        "SUSE:Updates:SLE-Module-Public-Cloud:15-SP4:aarch64",
    ]
    sub = Submission(data)
    mock_get_max = mocker.patch("openqabot.types.submission.get_max_revision", return_value=123)
    # limit_archs only includes x86_64, aarch64 should be skipped
    sub.compute_revisions_for_product_repo(None, None, limit_archs={"x86_64"})
    # verify get_max_revision was called only once (for x86_64)
    assert mock_get_max.call_count == 1
    assert mock_get_max.call_args[0][1] == "x86_64"


def test_log_skipped_twice(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    data = deepcopy(test_data)
    sub = Submission(data)
    sub.skipped_products.add("UNKNOWN")

    sub.log_skipped()
    assert "Product UNKNOWN is not in considered products" in caplog.text
    caplog.clear()

    # Second call should return early
    sub.log_skipped()
    assert "Product UNKNOWN is not in considered products" not in caplog.text


def test_rev_filtering_non_sensible_combinations(mocker: MockerFixture) -> None:
    # A submission with both SLES and SL-Micro channels
    data = deepcopy(test_data)
    data["project"] = "SLFO"
    data["channels"] = [
        "SUSE:SLFO:1.2:PullRequest:1696:SLES:x86_64#16.0",
        "SUSE:SLFO:1.2:PullRequest:1696:SL-Micro:x86_64#6.2",
    ]
    sub = Submission(data)

    mock_get_max = mocker.patch("openqabot.types.submission.get_max_revision", return_value=123)

    # If we request SLES 16.0, SL-Micro 6.2 should be filtered out
    assert sub.compute_revisions_for_product_repo("SLES", "16.0")
    # Should be called once for SLES
    assert mock_get_max.call_count == 1
    # Check that lrepos passed to get_max_revision only contains SLES
    lrepos = mock_get_max.call_args[0][0]
    assert len(lrepos) == 1
    assert "SLES" in lrepos[0][1]

    # Use a fresh submission for next check to avoid cache
    sub2 = Submission(data)
    mock_get_max.reset_mock()

    # If we request SL-Micro 6.2, SLES 16.0 should be filtered out
    assert sub2.compute_revisions_for_product_repo("SL-Micro", "6.2")
    assert mock_get_max.call_count == 1
    lrepos = mock_get_max.call_args[0][0]
    assert len(lrepos) == 1
    assert "SL-Micro" in lrepos[0][1]


def test_rev_excludes_foreign_channels_of_a_gitea_submission(mocker: MockerFixture) -> None:
    data = deepcopy(test_data)
    data["project"] = "products/SLFO"
    data["channels"] = [
        "SUSE:SLFO:1.2:PullRequest:1696:SLES:x86_64#16.0",
        "SUSE:SLFO:1.2:PullRequest:1697:SL-Micro:x86_64#16.0",
    ]
    sub = Submission(data)
    mock_get_max = mocker.patch("openqabot.types.submission.get_max_revision", return_value=123)

    assert sub.compute_revisions_for_product_repo("SLES", "16.0")

    assert mock_get_max.call_count == 1
    assert [repo.version for repo in mock_get_max.call_args.args[0]] == ["1.2:PullRequest:1696:SLES"]


def test_rev_filtering_slfo_no_compatible_repos(mocker: MockerFixture) -> None:
    data = deepcopy(test_data)
    data["project"] = "SLFO"
    data["channels"] = [
        "SUSE:SLFO:1.2:PullRequest:1696:SLES:x86_64#16.0",
    ]
    sub = Submission(data)

    mocker.patch("openqabot.types.submission.get_max_revision", return_value=123)

    # Should raise NoRepoFoundError (caught by compute_revisions_for_product_repo returning False)
    # because the only repo is SLES but we want SL-Micro
    assert not sub.compute_revisions_for_product_repo("SL-Micro", "16.0")


def test_mock_submission_revisions_fallback_none() -> None:
    # Coverage for line 44 in tests/fixtures/submissions.py
    sub = MockSubmission(revisions=None)
    assert sub.revisions_with_fallback("arch", "ver") is None


def test_mock_submission_contains_package_none() -> None:
    # Coverage for line 49 in tests/fixtures/submissions.py
    sub = MockSubmission(packages=["pkg1"])
    assert sub.contains_package(["pkg1"]) is True
    assert sub.contains_package(["other"]) is False


@pytest.mark.parametrize(
    ("packages", "requires", "expected"),
    [
        pytest.param(["kernel-default-devel"], ["kernel-default"], True, id="prefix-match-default"),
        pytest.param(["kernel-default-devel"], ["=kernel-default"], False, id="exact-miss"),
        pytest.param(["kernel-default"], ["=kernel-default"], True, id="exact-match"),
        pytest.param(["kernel-default", "foo"], ["=foo", "=bar"], True, id="exact-any"),
        pytest.param(["kernel-livepatch-tools"], ["kernel-livepatch"], False, id="prefix-tools-exception"),
        pytest.param(["kernel-livepatch-tools"], ["=kernel-livepatch-tools"], False, id="exact-tools-exception"),
        pytest.param(["pkg"], ["=exact", "pre"], False, id="mixed-no-match"),
        pytest.param(["prefixed-pkg"], ["=exact", "pre"], True, id="mixed-prefix-match"),
    ],
)
def test_contains_package_exact_and_prefix(packages: list[str], requires: list[str], *, expected: bool) -> None:
    """'=' entries match exactly; others match by prefix; kernel-livepatch-tools stays excluded."""
    sub = MockSubmission(packages=packages)
    assert Submission.contains_package(sub, requires) is expected
