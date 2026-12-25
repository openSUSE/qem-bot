# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""OBS project introspection: build results, multibuild flavors and productcompose.

Emits the channels and packages a submission builds; knows nothing about a forge.
"""

from __future__ import annotations

import functools
import re
import threading
import urllib.error
from concurrent import futures
from dataclasses import dataclass, field
from logging import getLogger
from typing import TYPE_CHECKING, Any, cast

import osc.core
import osc.util.xml
from osc.connection import http_GET
from osc.core import MultibuildFlavorResolver

from openqabot import config
from openqabot.loader.fixtures import read_utf8, read_xml
from openqabot.loader.parentbuild import parent_supported_archs
from openqabot.loader.productcompose import (
    ARCHS,
    get_productcompose_packages_per_arch,
    productcompose_package,
    safe_fake_project,
)
from openqabot.loader.repourl import repo_listing, split_repo_dir_name
from openqabot.types.channels.slfo import get_product_name, get_product_name_and_version_from_scmsync
from openqabot.types.submission_key import SubmissionKey

if TYPE_CHECKING:
    from collections.abc import Iterable

    from lxml import etree  # ty: ignore[unresolved-import]

log = getLogger("bot.loader.obs")

_build_results_executors: list[futures.ThreadPoolExecutor] = []
_build_results_executor_lock = threading.Lock()


def _shared_build_results_executor() -> futures.ThreadPoolExecutor:
    """Return the process-wide executor that fetches OBS build results, created once."""
    with _build_results_executor_lock:
        if not _build_results_executors:
            _build_results_executors.append(
                futures.ThreadPoolExecutor(
                    max_workers=config.settings.max_workers, thread_name_prefix="obs-build-results"
                )
            )
        return _build_results_executors[0]


@dataclass
class BuildResults:
    """Results of a build."""

    projects: set[str] = field(default_factory=set)
    successful: set[str] = field(default_factory=set)
    unpublished: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)
    unavailable: set[str] = field(default_factory=set)


OBS_PROJECT_SHOW_REGEX = re.compile(r".*/project/show/([^/\s\?\#\)]+)")


def get_product_version_from_repo_listing(project: str, product_name: str, repository: str) -> str:
    """Determine the product version by inspecting an OBS repository listing."""
    names = repo_listing(project, repository) or ()
    versions = (split_repo_dir_name(name)[1] for name in names if name.startswith(f"{product_name}-"))
    return next(filter(None, versions), "")


def _get_product_version(res: etree._Element, project: str, product_name: str) -> str:
    """Extract product version from scmsync element or repository listing."""
    # read product version from scmsync element if possible, e.g. 15.99
    scmsync_versions = (get_product_name_and_version_from_scmsync(e.text)[1] for e in res.findall("scmsync") if e.text)
    if product_version := next(filter(None, scmsync_versions), ""):
        return product_version

    # read product version from directory listing if the project is for a concrete product
    if product_name and config.settings.is_obs_product_enabled(product_name):
        return get_product_version_from_repo_listing(project, product_name, res.get("repository"))
    return ""


def add_channel_for_build_result(
    project: str,
    arch: str,
    product_name: str,
    res: etree._Element,
    projects: set[str],
) -> str:
    """Construct a channel string for a build result and add it to the project set."""
    channel = f"{project}:{arch}"
    if arch == "local":
        return channel

    product_version = _get_product_version(res, project, product_name)

    # append product version to channel if known; otherwise skip channel if this is for a concrete product
    if product_version:
        channel = f"{channel}#{product_version}"
    elif product_name:
        log.debug("Channel skipped: Product version for build result %s:%s could not be determined", project, arch)
        return channel

    projects.add(channel)
    return channel


def _update_scminfo(submission: dict[str, Any], res: etree._Element, project: str, product: str) -> None:
    """Update SCM info in the submission dict."""
    scm_key = f"scminfo_{product}" if product else "scminfo"
    for e in res.findall("scminfo"):
        found = e.text
        if found:
            existing = submission.get(scm_key)
            if existing and found != existing:
                msg = "PR %s: Inconsistent SCM info for project %s: found '%s' vs '%s'"
                log.warning(msg, SubmissionKey.from_submission_dict(submission), project, found, existing)
                continue
            submission[scm_key] = found


def _update_build_statuses(res: etree._Element, results: BuildResults) -> None:
    """Update successful and failed packages based on build status."""
    statuses = res.findall("status")
    results.successful.update(s.get("package") for s in statuses if s.get("code") == "succeeded")
    results.failed.update(s.get("package") for s in statuses if s.get("code") not in {"excluded", "succeeded"})


def add_build_result(
    submission: dict[str, Any],
    res: etree._Element,
    results: BuildResults,
) -> None:
    """Process a single build result and update submission and results."""
    project = res.get("project")
    product = get_product_name(project)

    _update_scminfo(submission, res, project, product)

    channel = add_channel_for_build_result(project, res.get("arch"), product, res, results.projects)

    if not config.settings.is_obs_product_enabled(product):
        return

    if res.get("state") != "published":
        results.unpublished.add(channel)
        return

    _update_build_statuses(res, results)


def get_multibuild_data(obs_project: str) -> str:
    """Fetch the multibuild configuration data of a project's productcompose package."""
    r = MultibuildFlavorResolver(config.settings.obs_url, obs_project, productcompose_package(obs_project))
    return cast("str", r.get_multibuild_data())


def _supported_packages(packages_per_arch: dict[str, frozenset[str]]) -> set[str]:
    """Return every package the productcompose lists for at least one architecture."""
    return set().union(*packages_per_arch.values())


def _archs_supporting_packages(
    relevant_archs: set[str],
    packages: frozenset[str],
    packages_per_arch: dict[str, frozenset[str]],
) -> set[str] | None:
    """Return archs supporting at least one package, or None when no package is known."""
    if not packages:
        return None
    return {arch for arch in relevant_archs if packages & packages_per_arch.get(arch, frozenset())}


def _combined_archs(
    relevant_archs: set[str],
    compose_supported: set[str] | None,
    parent_supported: set[str] | None,
) -> set[str]:
    """Combine productcompose and parent support, keeping archs either source still supports."""
    if compose_supported is None and parent_supported is None:
        return relevant_archs
    return (compose_supported or set()) | (parent_supported or set())


def _load_multibuild_data(obs_project: str, *, fake_data: bool) -> str | None:
    if not safe_fake_project(obs_project, fake_data=fake_data):
        return None
    try:
        return read_utf8(f"_multibuild-124-{obs_project}.xml") if fake_data else get_multibuild_data(obs_project)
    except OSError as e:
        log.warning("Could not determine relevant architectures for %s: %s", obs_project, e)
        return None


def determine_relevant_archs(
    obs_project: str,
    *,
    packages: list[str] | None = None,
    fake_data: bool,
) -> set[str] | None:
    """Determine the relevant architectures of an OBS project from its multibuild flavors and productcompose.

    The `_multibuild` file of `000productcompose` is read and every architecture from `ARCHS` that
    a flavor name ends with is considered relevant.

    Build results may list archs (e.g. `local` or `ppc64le`) as published even though no repos exist
    for them. Considering those would cause problems later on (e.g. when computing the repohash), so
    only the archs found in the flavors are kept.

    When `packages` are given, productcompose support and parent PR build results are combined: an
    architecture is kept when productcompose lists at least one known package for it or when the
    parent build results do not exclude every package unknown to productcompose. An architecture is
    dropped only when neither source supports any package. When no architecture is supported at all,
    all architectures are kept instead of none.

    Packages that the productcompose does not list under any architecture, e.g. source packages like
    `kernel-livepatch-SLE16_Update_0` that only exist as built binaries, are checked against the build
    results of the parent PR project. Without productcompose data every package is checked there.

    Returns:
        The set of relevant architectures, or None if the multibuild data could not be retrieved.

    """
    if (multibuild_data := _load_multibuild_data(obs_project, fake_data=fake_data)) is None:
        return None
    flavors = MultibuildFlavorResolver.parse_multibuild_data(multibuild_data)
    relevant_archs = {arch for flavor in flavors for arch in ARCHS if flavor.endswith(arch)}
    known_packages: frozenset[str] = frozenset()
    compose_supported: set[str] | None = None
    unknown_packages = packages or []
    if packages and (packages_per_arch := get_productcompose_packages_per_arch(obs_project, fake_data=fake_data)):
        supported_packages = _supported_packages(packages_per_arch)
        known_packages = frozenset(packages) & supported_packages
        compose_supported = _archs_supporting_packages(relevant_archs, known_packages, packages_per_arch)
        unknown_packages = [pkg for pkg in packages if pkg not in supported_packages]
    parent_supported = parent_supported_archs(relevant_archs, unknown_packages, obs_project, fake_data=fake_data)
    supported = _combined_archs(relevant_archs, compose_supported, parent_supported)
    if not supported:
        log.warning(
            "No arch for %s supports any PR package, keeping %s unfiltered", obs_project, sorted(relevant_archs)
        )
    else:
        if dropped := relevant_archs - supported:
            dropped_s = sorted(dropped)
            for active, pkgs, reason in (
                (compose_supported, known_packages, "are listed for other architectures"),
                (parent_supported, unknown_packages, "are excluded in the parent project"),
            ):
                if active is not None:
                    log.info("Skipping archs %s for %s: packages %s %s", dropped_s, obs_project, sorted(pkgs), reason)
        relevant_archs = supported
    log.debug("Relevant archs for %s: %s", obs_project, sorted(relevant_archs))
    return relevant_archs


def is_build_result_relevant(res: etree._Element, relevant_archs: set[str] | None) -> bool:
    """Check if a build result is relevant for the current product and architecture."""
    if config.settings.obs_repo_type and res.get("repository") != config.settings.obs_repo_type:
        log.debug(
            "Build result %s ignored. Expected obs_repo_type='%s' does not match with actual '%s' from repo",
            res.get("project"),
            config.settings.obs_repo_type,
            res.get("repository"),
        )
        return False
    arch = res.get("arch")
    return arch == "local" or relevant_archs is None or arch in relevant_archs


@dataclass(frozen=True)
class _ProjectBuildResults:
    """Build results of one OBS project, gathered on a worker thread."""

    project: str
    archs: set[str] | None
    results: list[etree._Element]
    unreadable: bool = False


def _get_project_results(obs_project: str, *, fake_data: bool) -> list[etree._Element] | None:
    """Fetch the build results of an OBS project, None when OBS does not answer with them."""
    build_info_url = osc.core.makeurl(config.settings.obs_url, ["build", obs_project, "_result"])
    if fake_data:
        return read_xml("build-results-124-" + obs_project).getroot().findall("result")
    try:
        return osc.util.xml.xml_parse(http_GET(build_info_url)).getroot().findall("result")
    except urllib.error.HTTPError:
        log.info("Build results for project %s unreadable, skipping: %s", obs_project, build_info_url)
        return None


def _fetch_obs_url_data(
    url: str,
    *,
    packages: list[str],
    fake_data: bool,
) -> _ProjectBuildResults | None:
    """Fetch the build results of the OBS project behind a submission URL, None for an unrelated URL."""
    if not (project_match := OBS_PROJECT_SHOW_REGEX.search(url)):
        return None
    obs_project = project_match.group(1)
    log.debug("Checking OBS project %s", obs_project)
    relevant_archs = determine_relevant_archs(obs_project, packages=packages, fake_data=fake_data)

    if (project_results := _get_project_results(obs_project, fake_data=fake_data)) is None:
        return _ProjectBuildResults(obs_project, relevant_archs, [], unreadable=True)
    return _ProjectBuildResults(obs_project, relevant_archs, project_results)


def _process_fetched_data(
    submission: dict[str, Any],
    results: BuildResults,
    fetched: Iterable[_ProjectBuildResults | None],
) -> None:
    """Fold the fetched build results into the submission, in the calling thread only."""
    for project_results in fetched:
        if project_results is None:
            continue

        if project_results.unreadable:
            results.unavailable.add(project_results.project)
            continue

        for res in project_results.results:
            if is_build_result_relevant(res, project_results.archs):
                add_build_result(submission, res, results)


def _update_submission_from_results(submission: dict[str, Any], results: BuildResults) -> None:
    """Update submission dictionary with aggregated build results."""
    if results.unpublished:
        log.info(
            "PR %s: Some repos not published yet: %s",
            SubmissionKey.from_submission_dict(submission),
            ", ".join(results.unpublished),
        )
    if results.failed:
        log.info(
            "PR %s: Some packages failed: %s", SubmissionKey.from_submission_dict(submission), ", ".join(results.failed)
        )

    submission.update({
        "failed_or_unpublished_packages": sorted(results.failed | results.unpublished | results.unavailable),
        "successful_packages": sorted(results.successful),
    })

    channels = submission.setdefault("channels", [])
    channels.extend(result for result in sorted(results.projects) if result not in channels)

    if not submission.get("scminfo") and (
        len(config.settings.obs_products_set),
        "all" in config.settings.obs_products_set,
    ) == (1, False):
        submission["scminfo"] = submission.get("scminfo_" + next(iter(config.settings.obs_products_set)), "")


def add_build_results(submission: dict[str, Any], obs_urls: list[str], *, fake_data: bool) -> None:
    """Aggregate build results from multiple OBS URLs into a submission.

    Hands the workers a copy of the submission's packages and keeps their results
    in URL order, so a submission whose channels disagree still folds deterministically.
    All submissions share one executor bounded by settings.max_workers, so concurrent
    runs reuse its threads instead of multiplying pools per submission.
    """
    results = BuildResults()
    fetch = functools.partial(_fetch_obs_url_data, packages=list(submission["packages"]), fake_data=fake_data)

    fetched = _shared_build_results_executor().map(fetch, obs_urls)
    _process_fetched_data(submission, results, fetched)
    _update_submission_from_results(submission, results)
