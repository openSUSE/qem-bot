# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Aggregate type definition."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from itertools import chain
from logging import getLogger
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlencode

import requests

from openqabot import config, dashboard
from openqabot.errors import NoTestIssuesError, SameBuildExistsError
from openqabot.loader.repohash import merge_repohash
from openqabot.pc_helper import apply_public_cloud_settings
from openqabot.priority import openqa_priority

from .baseconf import BaseConf, JobConfig
from .channels import ChannelType, Repos, get_channel_type
from .types import ProdVer

if TYPE_CHECKING:
    from .submission import Submission

log = getLogger("bot.types.aggregate")

ALL_ISSUES_KEY = "TEST_ISSUES[]"

VALID_AGGREGATE_KEYS = frozenset({"FLAVOR", "archs", "onetime", "packages", "excluded_packages", "test_issues"})


def _submission_hash(submission: Submission, issues_arch: str, version: str) -> str:
    """Return the repohash component identifying a single submission.

    Incidents are keyed by ``(number, project, type)`` on the dashboard, so
    same-numbered submissions from different projects must hash differently.
    """
    revisions = submission.revisions_with_fallback(issues_arch, version)
    return f"{submission.type}:{submission.project}:{submission.id}:{revisions}"


class PostData(NamedTuple):
    """Data to be posted to dashboard."""

    test_submissions: defaultdict[str, list[Submission]]
    test_repos: defaultdict[str, list[str]]
    repohash: str
    build: str


class Aggregate(BaseConf):
    """Aggregate job configuration and processing."""

    def __init__(self, config: JobConfig) -> None:
        """Initialize the Aggregate class."""
        super().__init__(config)
        self._warn_unknown_keys(config.config)
        self.flavor = config.config["FLAVOR"]
        self.archs = config.config["archs"]
        self.onetime = config.config.get("onetime", False)
        self.packages = config.config.get("packages")
        self.excluded_packages = config.config.get("excluded_packages")
        self.test_issues = self.normalize_repos(config.config)

    def _warn_unknown_keys(self, config_dict: dict[str, Any]) -> None:
        """Warn about unrecognized aggregate keys to catch typos like a misspelled blocklist."""
        unknown_keys = set(config_dict) - VALID_AGGREGATE_KEYS
        if not unknown_keys:
            return
        if config.settings.strict_metadata:
            msg = f"Aggregate (product {self.product}): Unrecognized metadata keys {', '.join(sorted(unknown_keys))}"
            raise ValueError(msg)
        for key in unknown_keys:
            log.warning("Aggregate (product %s): Ignoring unknown metadata key %r", self.product, key)

    @staticmethod
    def normalize_repos(config: dict[str, Any]) -> dict[str, ProdVer]:
        """Normalize repository configuration from config.settings."""
        try:
            return {key: ProdVer.from_issue_channel(value) for key, value in config["test_issues"].items()}
        except KeyError as e:
            raise NoTestIssuesError from e

    def __repr__(self) -> str:
        """Return a string representation of the Aggregate."""
        return f"<Aggregate product: {self.product}>"

    @staticmethod
    def get_buildnr(repohash: str, old_repohash: str, build: str) -> str:
        """Determine the next build number based on current date and repohash."""
        if repohash == old_repohash:
            raise SameBuildExistsError

        today = datetime.now(tz=UTC).date().strftime("%Y%m%d")
        counter = int(build.rsplit("-", maxsplit=1)[-1]) + 1 if build.startswith(today) else 1
        return f"{today}-{counter}"

    def filter_submissions(self, submissions: list[Submission]) -> list[Submission]:
        """Filter out submissions that are not suitable for aggregate tests."""

        def is_valid(submission: Submission) -> bool:
            if any((submission.livepatch, submission.staging)):
                return False
            if self.filter_embargoed(self.flavor) and submission.embargoed:
                log.debug("Submission %s skipped: Embargoed and embargo-filtering enabled", submission)
                return False
            if self.packages is not None and not submission.contains_package(self.packages):
                log.debug("Submission %s skipped: No package in aggregate 'packages' allowlist", submission)
                return False
            if self.excluded_packages is not None and submission.contains_package(self.excluded_packages):
                log.debug("Submission %s skipped: Package in aggregate 'excluded_packages' blocklist", submission)
                return False
            if self.is_globally_excluded(submission):
                log.debug("Submission %s skipped: Package in central 'excluded_packages' blocklist", submission)
                return False
            return True

        return [s for s in submissions if is_valid(s)]

    def get_test_submissions_and_repos(
        self, valid_submissions: list[Submission], issues_arch: str
    ) -> tuple[defaultdict[str, list[Submission]], defaultdict[str, list[str]]]:
        """Group submissions and their repository URLs for testing."""
        test_submissions = defaultdict(list)
        test_repos = defaultdict(list)

        for sub in valid_submissions:
            for issue, template in self.test_issues.items():
                if Repos(template.product, template.version, issues_arch) in sub.channels:
                    test_submissions[issue].append(sub)
                    test_submissions[ALL_ISSUES_KEY].append(sub)

        for issue, subs in test_submissions.items():
            if issue == ALL_ISSUES_KEY:
                continue
            tmpl = issue.replace("ISSUES", "REPOS")
            test_repos[tmpl].extend(self._get_repo_url(sub, issue, issues_arch) for sub in subs)
        return test_submissions, test_repos

    def _get_repo_url(self, sub: Submission, issue: str, issues_arch: str) -> str:
        """Construct the repository URL for a submission."""
        product = self.test_issues[issue].product
        version = self.test_issues[issue].version
        base_url = f"{config.settings.download_maintenance}{sub.id}/SUSE_Updates_{product}_{version}"
        return f"{base_url}/" if get_channel_type(product) == ChannelType.OPENSUSE else f"{base_url}_{issues_arch}/"

    @staticmethod
    def _add_incident_data(full_post: dict[str, Any], data: PostData) -> None:
        """Add incident-specific data to the dashboard post."""
        for template, issues in data.test_submissions.items():
            full_post["openqa"][template] = ",".join(str(x.id) for x in issues)
            full_post["qem"]["incidents"] += issues
        for template, issues in data.test_repos.items():
            full_post["openqa"][template] = ",".join(issues)

        # Remove duplicates while preserving Submission objects. An incident is
        # identified by its number together with project and type, so numeric
        # ids that collide across projects must not be collapsed.
        seen = set()
        unique_incidents = []
        for sub in full_post["qem"]["incidents"]:
            key = (sub.id, sub.project, sub.type)
            if key not in seen:
                seen.add(key)
                unique_incidents.append(sub)
        full_post["qem"]["incidents"] = unique_incidents

    def _finalize_post(self, full_post: dict[str, Any], arch: str) -> None:
        """Finalize the dashboard post with metadata and summary information."""
        incident_url = config.settings.dashboard_url
        full_post["openqa"]["__DASHBOARD_INCIDENTS_URL"] = ",".join(
            f"{incident_url('incident', sub.id)}?{urlencode({'project': sub.project, 'type': sub.type})}"
            for sub in full_post["qem"]["incidents"]
        )
        full_post["openqa"]["__SMELT_INCIDENTS_URL"] = ",".join(
            f"{config.settings.smelt_url}/incident/{sub.id}"
            for sub in full_post["qem"]["incidents"]
            if sub.type == config.settings.default_submission_type
        )

        full_post["qem"]["settings"] = full_post["openqa"]
        full_post["qem"]["repohash"] = full_post["openqa"]["REPOHASH"]
        full_post["qem"]["build"] = full_post["openqa"]["BUILD"]
        full_post["qem"]["arch"] = arch
        full_post["qem"]["product"] = self.product
        full_post["qem"]["incidents"] = [
            {"number": sub.id, "project": sub.project, "type": sub.type} for sub in full_post["qem"]["incidents"]
        ]

    def create_full_post(
        self,
        arch: str,
        data: PostData,
        ci_url: str | None,
        settings_data: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Create the full post data for the dashboard."""
        openqa_data: dict[str, Any] = {"REPOHASH": data.repohash, "BUILD": data.build}
        full_post: dict[str, Any] = {
            "openqa": openqa_data,
            "qem": {"incidents": [], "settings": {}},
            "api": "api/update_settings",
        }
        if ci_url:
            full_post["openqa"]["__CI_JOB_URL"] = ci_url

        full_post["openqa"].update(settings_data)
        full_post["openqa"]["FLAVOR"] = self.flavor
        full_post["openqa"]["ARCH"] = arch
        full_post["openqa"]["_DEPRIORITIZEBUILD"] = 1

        if config.settings.deprioritize_limit is not None:
            full_post["openqa"]["_DEPRIORITIZE_LIMIT"] = config.settings.deprioritize_limit

        self._add_incident_data(full_post, data)

        if not full_post["qem"]["incidents"]:
            return None

        if max_prio := max(
            (s.priority for s in chain.from_iterable(data.test_submissions.values()) if s.priority is not None),
            default=0,
        ):
            full_post["openqa"]["_PRIORITY"] = openqa_priority(
                config.settings.aggregate_priority_offset, config.settings.aggregate_priority_scale, max_prio
            )

        self._finalize_post(full_post, arch)
        return full_post

    @staticmethod
    def _compute_repohash(
        test_submissions: defaultdict[str, list[Submission]],
        settings_data: dict[str, Any],
        issues_arch: str,
        test_issues: dict[str, ProdVer],
    ) -> str:
        submission_hashes: set[str] = {
            _submission_hash(sub, issues_arch, test_issues[issue].version)
            for issue, subs in test_submissions.items()
            if issue != ALL_ISSUES_KEY
            for sub in subs
        }
        setting_keys = ("PUBLIC_CLOUD_IMAGE_ID", "PUBLIC_CLOUD_TOOLS_IMAGE_BASE")
        setting_hashes: set[str] = {str(settings_data[key]) for key in setting_keys if settings_data.get(key)}
        return merge_repohash(sorted(submission_hashes | setting_hashes))

    def process_arch(
        self,
        arch: str,
        valid_submissions: list[Submission],
        ci_url: str | None,
        *,
        ignore_onetime: bool,
    ) -> dict[str, Any] | None:
        """Process a specific architecture for aggregate jobs."""
        # Temporary workaround for applying the correct architecture on jobs, which use a helper VM
        issues_arch = self.settings.get("TEST_ISSUES_ARCH", arch)

        test_submissions, test_repos = self.get_test_submissions_and_repos(valid_submissions, issues_arch)

        settings_data = apply_public_cloud_settings(self.settings.copy())
        if settings_data is None:
            return None

        repohash = self._compute_repohash(test_submissions, settings_data, issues_arch, self.test_issues)

        try:
            old_jobs = dashboard.get_json(
                "api/update_settings",
                params={"product": self.product, "arch": arch},
                headers=config.settings.dashboard_token_dict,
            )
        except requests.exceptions.JSONDecodeError:
            log.exception("Dashboard API error: Invalid JSON received for aggregate jobs")
            old_jobs = None
        except requests.exceptions.RequestException:
            log.exception("Dashboard API error: Could not fetch previous aggregate jobs")
            old_jobs = None

        if not old_jobs:
            log.info("No aggregate jobs found for %s on arch %s", self, arch)
            return None

        old_repohash = old_jobs[0].get("repohash", "") if old_jobs else ""
        old_build = old_jobs[0].get("build", "") if old_jobs else ""

        try:
            build = self.get_buildnr(
                repohash,
                old_repohash,
                old_build,
            )
        except SameBuildExistsError:
            log.info(
                "Aggregate for %s on %s skipped: A build with the same RepoHash already exists",
                self.product,
                arch,
            )
            return None

        if not ignore_onetime and (self.onetime and build.split("-")[-1] != "1"):
            return None

        return self.create_full_post(
            arch,
            PostData(test_submissions, test_repos, repohash, build),
            ci_url,
            settings_data,
        )

    def __call__(
        self,
        submissions: list[Submission],
        ci_url: str | None,
        *,
        ignore_onetime: bool = False,
    ) -> list[dict[str, Any]]:
        """Process all architectures and return a list of posts for the dashboard."""
        valid_submissions = self.filter_submissions(submissions)
        for s in valid_submissions:
            s.compute_revisions_for_product_repo(None, None)

        results = [
            self.process_arch(arch, valid_submissions, ci_url, ignore_onetime=ignore_onetime) for arch in self.archs
        ]

        return [res for res in results if res is not None]
