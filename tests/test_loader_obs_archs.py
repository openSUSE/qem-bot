# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test OBS arch determination."""

import logging
from urllib.error import URLError

import pytest
from pytest_mock import MockerFixture

from openqabot.config import settings
from openqabot.loader import obs

PROJ = "SUSE:SLFO:1.1.99:PullRequest:124:SLES"
PARENT = "SUSE:SLFO:1.1.99:PullRequest:124"
UNKNOWN_PACKAGE = "kernel-livepatch-SLE16_Update_0"


def _prepare_parent_check(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.loader.obs.read_utf8", return_value="xml")
    mocker.patch(
        "openqabot.loader.obs.MultibuildFlavorResolver.parse_multibuild_data",
        return_value=["sles_x86_64", "sles_aarch64"],
    )
    mocker.patch("openqabot.loader.obs.ARCHS", {"x86_64", "aarch64"})
    mocker.patch(
        "openqabot.loader.obs.get_productcompose_packages_per_arch",
        return_value={"x86_64": frozenset({"systemd"}), "aarch64": frozenset({"systemd"})},
    )


def test_determine_relevant_archs_success(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.loader.obs.read_utf8", return_value="xml")
    mocker.patch(
        "openqabot.loader.obs.MultibuildFlavorResolver.parse_multibuild_data",
        return_value=["prod_x86_64", "prod_offline_aarch64", "other_flavor"],
    )
    mocker.patch("openqabot.loader.obs.ARCHS", ["x86_64", "aarch64"])
    res = obs.determine_relevant_archs("project", fake_data=True)
    assert res == {"x86_64", "aarch64"}


def test_determine_relevant_archs_not_fake(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.loader.obs.get_multibuild_data", return_value="xml")
    mocker.patch(
        "openqabot.loader.obs.MultibuildFlavorResolver.parse_multibuild_data",
        return_value=["sles_x86_64"],
    )
    mocker.patch("openqabot.loader.obs.ARCHS", ["x86_64"])
    res = obs.determine_relevant_archs("project", fake_data=False)
    assert res == {"x86_64"}


def test_determine_relevant_archs_exception(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    mocker.patch("openqabot.loader.obs.get_multibuild_data", side_effect=URLError("oops"))
    res = obs.determine_relevant_archs("project", fake_data=False)
    assert res is None
    assert "Could not determine relevant architectures for project: <urlopen error oops>" in caplog.text


def test_get_multibuild_data(mocker: MockerFixture) -> None:
    mocker.patch("osc.core.meta_get_packagelist", return_value=["000productcompose-nvidia", "kernel-default"])
    mock_resolver = mocker.patch("openqabot.loader.obs.MultibuildFlavorResolver")
    mock_resolver.return_value.get_multibuild_data.return_value = "data"

    assert obs.get_multibuild_data("proj") == "data"

    mock_resolver.assert_called_with(settings.obs_url, "proj", "000productcompose-nvidia")


def test_determine_relevant_archs_of_a_project_with_a_flavored_productcompose(mocker: MockerFixture) -> None:
    mocker.patch("osc.core.meta_get_packagelist", return_value=["000productcompose-nvidia"])
    mock_resolver = mocker.patch("openqabot.loader.obs.MultibuildFlavorResolver")
    mock_resolver.parse_multibuild_data.return_value = ["nvidia_x86_64", "nvidia_aarch64"]
    mocker.patch(
        "openqabot.loader.obs.get_productcompose_packages_per_arch",
        return_value={"x86_64": frozenset({"kernel-default"}), "aarch64": frozenset({"kernel-64kb"})},
    )

    res = obs.determine_relevant_archs(
        "SUSE:SLFO:1.3:PullRequest:10936:SLES-NVIDIA", packages=["kernel-64kb"], fake_data=False
    )

    assert res == {"aarch64"}
    mock_resolver.assert_called_with(
        settings.obs_url, "SUSE:SLFO:1.3:PullRequest:10936:SLES-NVIDIA", "000productcompose-nvidia"
    )


def test_determine_relevant_archs_drops_unsupported_arch(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.loader.obs")
    proj = "SUSE:SLFO:1.1.99:PullRequest:124:SLES"
    assert obs.determine_relevant_archs(proj, packages=["kernel-64kb"], fake_data=True) == {"aarch64"}
    assert (
        "Skipping archs ['x86_64'] for " + proj + ": packages ['kernel-64kb'] are listed for other architectures"
    ) in caplog.text


@pytest.mark.parametrize(
    ("packages", "expected"),
    [
        (["systemd"], {"x86_64"}),
        (["kernel-default"], {"x86_64", "aarch64"}),
        (["nonexistent"], {"x86_64", "aarch64"}),
        (["systemd", "kernel-default"], {"x86_64", "aarch64"}),
        (["systemd", "nonexistent"], {"x86_64"}),
    ],
    ids=["single_arch", "all_archs", "unknown_package_kept", "partial_support_kept", "known_plus_unknown"],
)
def test_determine_relevant_archs_filtering(mocker: MockerFixture, packages: list[str], expected: set[str]) -> None:
    mocker.patch("openqabot.loader.obs.read_utf8", return_value="xml")
    mocker.patch(
        "openqabot.loader.obs.MultibuildFlavorResolver.parse_multibuild_data",
        return_value=["sles_x86_64", "sles_aarch64"],
    )
    mocker.patch("openqabot.loader.obs.ARCHS", {"x86_64", "aarch64"})
    pc_map = {
        "x86_64": frozenset({"systemd", "kernel-default"}),
        "aarch64": frozenset({"kernel-default"}),
    }
    mocker.patch("openqabot.loader.obs.get_productcompose_packages_per_arch", return_value=pc_map)
    res = obs.determine_relevant_archs("proj", packages=packages, fake_data=True)
    assert res == expected


def test_determine_relevant_archs_keeps_archs_supporting_any_package() -> None:
    proj = "SUSE:SLFO:1.1.99:PullRequest:124:SLES"
    res = obs.determine_relevant_archs(proj, packages=["kernel-default", "kernel-64kb"], fake_data=True)
    assert res == {"x86_64", "aarch64"}


@pytest.mark.parametrize(
    ("unknown_code", "expected"),
    [
        ("succeeded", {"s390x", "x86_64"}),
        ("excluded", {"x86_64"}),
    ],
    ids=["unknown_package_supported", "unknown_package_excluded"],
)
def test_determine_relevant_archs_combines_productcompose_and_parent_support(
    mocker: MockerFixture,
    unknown_code: str,
    expected: set[str],
) -> None:
    mocker.patch("openqabot.loader.obs.read_utf8", return_value="xml")
    mocker.patch(
        "openqabot.loader.obs.MultibuildFlavorResolver.parse_multibuild_data",
        return_value=["sles_x86_64", "sles_s390x"],
    )
    mocker.patch("openqabot.loader.obs.ARCHS", {"x86_64", "s390x"})
    mocker.patch(
        "openqabot.loader.obs.get_productcompose_packages_per_arch",
        return_value={
            "x86_64": frozenset({"kernel-default-base"}),
            "s390x": frozenset({"kernel-zfcpdump"}),
        },
    )
    mocker.patch(
        "openqabot.loader.parentbuild.get_parent_statuses",
        return_value=frozenset({
            ("x86_64", "kernel-source:kernel-default", "succeeded"),
            ("s390x", "kernel-source:kernel-default", unknown_code),
        }),
    )
    res = obs.determine_relevant_archs(
        PROJ,
        packages=["kernel-default-base", "kernel-source:kernel-default"],
        fake_data=True,
    )
    assert res == expected


def test_determine_relevant_archs_keeps_all_when_parent_excludes_every_package(
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.loader.obs")
    _prepare_parent_check(mocker)
    mocker.patch(
        "openqabot.loader.parentbuild.get_parent_statuses",
        return_value=frozenset({
            ("aarch64", UNKNOWN_PACKAGE, "excluded"),
            ("x86_64", UNKNOWN_PACKAGE, "excluded"),
        }),
    )
    res = obs.determine_relevant_archs(PROJ, packages=[UNKNOWN_PACKAGE], fake_data=True)
    assert res == {"aarch64", "x86_64"}
    assert f"No arch for {PROJ} supports any PR package" in caplog.text


def test_determine_relevant_archs_productcompose_unavailable(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.loader.obs.read_utf8", return_value="xml")
    mocker.patch(
        "openqabot.loader.obs.MultibuildFlavorResolver.parse_multibuild_data",
        return_value=["sles_x86_64"],
    )
    mocker.patch("openqabot.loader.obs.ARCHS", {"x86_64"})
    mocker.patch("openqabot.loader.obs.get_productcompose_packages_per_arch", return_value=None)
    res = obs.determine_relevant_archs("proj", packages=["systemd"], fake_data=True)
    assert res == {"x86_64"}


def test_determine_relevant_archs_invalid_project(caplog: pytest.LogCaptureFixture) -> None:
    bad_proj = "SUSE:PullRequest:1:proj/../bad"
    assert obs.determine_relevant_archs(bad_proj, fake_data=True) is None
    assert f"Invalid project name {bad_proj}" in caplog.text


def test_determine_relevant_archs_drops_parent_excluded_arch(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="bot.loader.obs")
    _prepare_parent_check(mocker)
    mocker.patch(
        "openqabot.loader.parentbuild.get_parent_statuses",
        return_value=frozenset({("aarch64", UNKNOWN_PACKAGE, "excluded"), ("x86_64", UNKNOWN_PACKAGE, "succeeded")}),
    )
    assert obs.determine_relevant_archs(PROJ, packages=[UNKNOWN_PACKAGE], fake_data=True) == {"x86_64"}
    assert (
        f"Skipping archs ['aarch64'] for {PROJ}: packages ['{UNKNOWN_PACKAGE}'] are excluded in the parent project"
    ) in caplog.text


def test_determine_relevant_archs_warns_about_undecided_arch(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.loader.parentbuild")
    _prepare_parent_check(mocker)
    mocker.patch(
        "openqabot.loader.parentbuild.get_parent_statuses",
        return_value=frozenset({("x86_64", UNKNOWN_PACKAGE, "excluded")}),
    )
    assert obs.determine_relevant_archs(PROJ, packages=[UNKNOWN_PACKAGE], fake_data=True) == {"aarch64"}
    assert f"Parent build results of {PARENT} do not report every package" in caplog.text


@pytest.mark.parametrize(
    ("project", "packages"),
    [(PROJ, ["systemd"]), ("project", [UNKNOWN_PACKAGE])],
    ids=["packages_known_to_compose", "project_without_parent"],
)
def test_determine_relevant_archs_parent_untouched(mocker: MockerFixture, project: str, packages: list[str]) -> None:
    _prepare_parent_check(mocker)
    parent_statuses = mocker.patch("openqabot.loader.parentbuild.get_parent_statuses")
    obs.determine_relevant_archs(project, packages=packages, fake_data=True)
    parent_statuses.assert_not_called()


def test_determine_relevant_archs_parent_checks_only_unknown_packages(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="bot.loader.parentbuild")
    _prepare_parent_check(mocker)
    mocker.patch(
        "openqabot.loader.parentbuild.get_parent_statuses",
        return_value=frozenset({
            ("aarch64", UNKNOWN_PACKAGE, "succeeded"),
            ("x86_64", UNKNOWN_PACKAGE, "succeeded"),
        }),
    )
    res = obs.determine_relevant_archs(PROJ, packages=["systemd", UNKNOWN_PACKAGE], fake_data=True)
    assert res == {"aarch64", "x86_64"}
    assert "do not report every package" not in caplog.text


def test_determine_relevant_archs_parent_checks_all_packages_without_compose(mocker: MockerFixture) -> None:
    _prepare_parent_check(mocker)
    mocker.patch("openqabot.loader.obs.get_productcompose_packages_per_arch", return_value=None)
    mocker.patch(
        "openqabot.loader.parentbuild.get_parent_statuses",
        return_value=frozenset({
            ("aarch64", "systemd", "excluded"),
            ("x86_64", "systemd", "succeeded"),
        }),
    )
    assert obs.determine_relevant_archs(PROJ, packages=["systemd"], fake_data=True) == {"x86_64"}


def test_determine_relevant_archs_parent_unreadable(mocker: MockerFixture) -> None:
    _prepare_parent_check(mocker)
    mocker.patch("openqabot.loader.parentbuild.get_parent_statuses", return_value=None)
    assert obs.determine_relevant_archs(PROJ, packages=[UNKNOWN_PACKAGE], fake_data=True) == {"aarch64", "x86_64"}
