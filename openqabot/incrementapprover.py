# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Increment Approver."""

from __future__ import annotations

import os
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from enum import Enum, auto
from functools import lru_cache
from itertools import chain, groupby
from logging import getLogger
from operator import itemgetter
from pprint import pformat
from typing import TYPE_CHECKING, Any, cast

import osc.core
import requests

from openqabot import config
from openqabot.config import OBSOLETE_PARAMS
from openqabot.openqa import ENRICH_KEYS, OpenQAInterface
from openqabot.pc_helper import apply_public_cloud_settings

from .commenter import Commenter
from .errors import AmbiguousApprovalStatusError, PostOpenQAError
from .loader.buildinfo import load_build_info
from .loader.incrementconfig import GroupKey, IncrementConfig
from .priority import increment_priority
from .repodiff import Package, RepoDiff
from .requests import approve_obs_request, find_request_on_obs
from .types.increment import ApprovalStatus, BuildIdentifier, BuildInfo
from .types.pullrequest import OBSCommentable
from .utils import merge_dicts, unique_dicts

if TYPE_CHECKING:
    from argparse import Namespace


class JobState(Enum):
    """Job state of openQA jobs in product increments."""

    FINISHED = auto()
    PENDING = auto()
    NO_JOBS = auto()


log = getLogger("bot.increment_approver")
ok_results = {"passed", "softfailed"}
final_states = {"done", "cancelled"}

OpenQAResult = dict[str, dict[str, dict[str, Any]]]
OpenQAResults = list[OpenQAResult]
ScheduleParams = list[dict[str, str]]


class IncrementApprover:
    """Logic for approving product increments.

    This class handles the verification of product increment requests on OBS/IBS.
    It fetches test results from openQA based on scheduling parameters,
    filters out development jobs, and decides whether to approve or
    disapprove the request.
    """

    def __init__(self, args: Namespace) -> None:
        """Initialize the IncrementApprover class."""
        self.args = args
        self.client = OpenQAInterface()
        self.package_diff = {}
        self.requests_to_approve = {}
        # safeguard us from using same job ID for 2 requests
        self.unique_jobid_request_pair = {}
        self.config = IncrementConfig.from_args(args)
        self.comment = getattr(args, "comment", False)

        self.commenter = Commenter(args, submissions=[])
        # __call__ looks the request up via osc.core before handle_approval, which
        # then reloads for the instance that hosts the request it comments on
        config.load_osc_config()

    def check_unique_jobid_request_pair(self, jobids: list[int], request: osc.core.Request) -> None:
        """Check if certain openQA job was already used to verify certain request ID.

           By design it should not happen and means some bug needs investigation.

        Args:
            jobids (list[int]): list of openQA job IDs
            request (_type_): OBS request

        Raises:
            AmbiguousApprovalStatusError: raised when some job is used second time for different request ID

        """
        for jobid in jobids:
            self.unique_jobid_request_pair.setdefault(jobid, request.reqid)
            if self.unique_jobid_request_pair[jobid] != request.reqid:
                msg = (
                    f"Job ID {jobid} already used for request "
                    f"{self.unique_jobid_request_pair[jobid]}, but now requested for {request.reqid}"
                )
                raise AmbiguousApprovalStatusError(msg)

    @staticmethod
    @lru_cache(maxsize=128)
    def get_regex_match(pattern: str, string: str) -> re.Match | None:
        """Compile and match a regex pattern."""
        match = None
        try:
            match = re.search(pattern, string)
        except re.error:
            log.warning(
                "Pattern `%s` did not compile successfully. Considering as non-match and returning empty result.",
                pattern,
            )
        return match

    def _filter_jobs(self, jobs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Filter jobs within a state, removing those in devel groups."""
        return {name: info for name, info in jobs.items() if not self.client.is_in_devel_group(info)}

    def _filter_results(self, results: OpenQAResults) -> OpenQAResults:
        """Remove jobs belonging to development groups from openQA results."""
        return [{s: f for s, j in res.items() if (f := self._filter_jobs(j))} for res in results]

    def request_openqa_job_results(self, params: ScheduleParams, info_str: str) -> OpenQAResults:
        """Fetch results from openQA for the specified scheduling parameters."""
        log.debug("Checking openQA job results for %s", info_str)

        def fetch_stats(p: dict[str, Any]) -> OpenQAResult:
            return self.client.get_latest_scheduled_product_jobs({
                "distri": p["DISTRI"],
                "version": p["VERSION"],
                "flavor": p["FLAVOR"],
                "arch": p["ARCH"],
                "build": p["BUILD"],
            })

        with ThreadPoolExecutor(max_workers=config.settings.max_workers) as executor:
            stats = list(executor.map(fetch_stats, params))

        job_ids = [
            int(i)
            for stat in stats
            for jobs in stat.values()
            for info in jobs.values()
            for i in info.get("job_ids", [])
        ]
        job_map = {job["id"]: job for job in self.client.get_jobs_by_ids(job_ids)}

        res = [self.client.enrich_stats(stat, job_map) for stat in stats]

        log.debug("Job statistics:\n%s", pformat(res))
        return res

    @staticmethod
    def check_openqa_jobs(results: OpenQAResults, build_info: BuildInfo, params: ScheduleParams) -> JobState:
        """Check if all openQA jobs are finished."""
        actual_states = {state for result in results for state in result}
        pending_states = actual_states - final_states
        if len(actual_states) == 0:
            build_info.log_no_jobs(params)
            return JobState.NO_JOBS
        if len(pending_states):
            build_info.log_pending_jobs(pending_states)
            return JobState.PENDING
        return JobState.FINISHED

    def evaluate_openqa_job_results(
        self,
        results: OpenQAResult,
        ok_jobs: set[int],
        jobs: list[dict[str, Any]],
        request: osc.core.Request,
    ) -> None:
        """Evaluate openQA job results, collecting ok job ids and job metadata."""
        for result, info in chain.from_iterable(results.get(s, {}).items() for s in final_states):
            ids = info["job_ids"]
            common = {k: info.get(k) for k in ENRICH_KEYS}
            jobs.extend({**common, "id": j, "status": result} for j in ids)
            if result in ok_results:
                ok_jobs.update(ids)
            self.check_unique_jobid_request_pair(ids, request)

    def evaluate_list_of_openqa_job_results(
        self, list_of_results: OpenQAResults, request: osc.core.Request
    ) -> tuple[set[int], list[dict[str, Any]]]:
        """Evaluate a list of openQA job results."""
        ok_jobs: set[int] = set()
        jobs: list[dict[str, Any]] = []
        for results in list_of_results:
            self.evaluate_openqa_job_results(results, ok_jobs, jobs, request)
        return (ok_jobs, jobs)

    @staticmethod
    def collect_jobs(list_of_results: OpenQAResults) -> list[dict[str, Any]]:
        """Collect metadata of every job from all finished and pending states."""
        collected: list[dict[str, Any]] = []
        for results in list_of_results:
            for state, state_jobs in results.items():
                for result, info in state_jobs.items():
                    status = result if state in final_states else state
                    common = {k: info.get(k) for k in ENRICH_KEYS}
                    collected.extend({**common, "id": j, "status": status} for j in info["job_ids"])
        return collected

    def _generate_job_reasons(self, jobs: list[dict[str, Any]]) -> list[str]:
        """Generate disapproval reasons grouped by non-ok openQA result."""
        openqa_url = self.client.url.geturl()
        failed = sorted((j for j in jobs if j["status"] not in ok_results), key=itemgetter("status", "id"))
        return [
            f"The following openQA jobs ended up with result '{res}':\n"
            + "\n".join(
                f" - {openqa_url}/tests/{j['id']} ({j.get('name') or 'Unknown'}) "
                f"in group '{j.get('group') or 'Unknown'}'"
                for j in group
            )
            for res, group in groupby(failed, key=itemgetter("status"))
        ]

    def approve_on_obs(self, reqid: str, msg: str, obs_url: str) -> None:
        """Change the review state of a request on OBS to accepted."""
        if not self.args.dry:
            approve_obs_request(obs_url, reqid, msg)

    def handle_approval(self, approval_status: ApprovalStatus) -> int:
        """Process approval or disapproval based on job results."""
        # this approver runs sequentially; its thread pool only fetches openQA results,
        # so loading per request cannot race an osc request in flight
        if self.comment or not self.args.dry:
            config.load_osc_config(approval_status.obs_url)
        reasons_to_disapprove = approval_status.reasons_to_disapprove
        reqid = approval_status.request.reqid
        id_msg = f"OBS request {config.settings.obs_web_url}/request/show/{reqid}"

        all_reasons = reasons_to_disapprove + self._generate_job_reasons(approval_status.jobs)

        # Safeguard: only block if NO jobs were ever identified for this request.
        # If processed_jobs is set but ok_jobs is empty, it means all jobs were filtered
        # (e.g. development groups) and approval should proceed if there are no other blockers.
        if not all_reasons and not approval_status.ok_jobs and not approval_status.processed_jobs:
            all_reasons.append("No openQA jobs were found/checked for this request.")

        if self.comment and approval_status.builds:
            state = "passed" if not all_reasons else "failed"
            msg = self.commenter.summarize_message(OBSCommentable(reqid), approval_status.builds, approval_status.jobs)
            self.commenter.osc_comment_on_request(str(reqid), msg, state, obs_url=approval_status.obs_url)

        if not all_reasons:
            results_str = "/".join(sorted(ok_results))
            message = f"All {len(approval_status.ok_jobs)} openQA jobs have {results_str}"
            self.approve_on_obs(str(reqid), message, approval_status.obs_url)
            log.info("Approving %s: %s", id_msg, message)
        else:
            reasons_str = "\n\t".join(all_reasons)
            end_str = f"End of reasons for not approving {id_msg}"
            log.info("Not approving %s for the following reasons:\n\t%s\n%s", id_msg, reasons_str, end_str)
        return 0

    def _match_additional_build(
        self,
        package: Package,
        additional_build: dict[str, Any],
        build_info: BuildInfo,
    ) -> dict[str, str] | None:
        """Check if an additional build matches a package and return extra parameters."""
        if (archs := additional_build.get("archs")) and build_info.arch not in archs:
            return None

        if not (package_name_match := self._match_package_name_and_version(package, additional_build)):
            return None

        groups = package_name_match.groupdict()
        kernel_version = (groups.get("kernel_version") or "").replace("_", ".")

        buildname_parts = [
            f"PI-{build_info.build}",
            additional_build["build_suffix"],
            groups.get("kind"),
            kernel_version,
        ]

        params = {"BUILD": "-".join(str(part) for part in buildname_parts if part)}
        if kernel_version:
            params["KERNEL_VERSION"] = kernel_version

        return params | additional_build["settings"]

    def _match_package_name_and_version(self, package: Package, additional_build: dict[str, Any]) -> re.Match | None:
        """Match package name and version against regexes."""
        package_name_regex = additional_build.get("package_name_regex") or additional_build.get("regex", "")
        match = self.get_regex_match(package_name_regex, package.name)
        if match is None:
            return None
        package_version_regex = additional_build.get("package_version_regex")
        if package_version_regex is not None and not self.get_regex_match(package_version_regex, package.version):
            return None
        return match

    def extra_builds_for_package(
        self,
        package: Package,
        config_inc: IncrementConfig,
        build_info: BuildInfo,
    ) -> dict[str, str] | None:
        """Determine extra build parameters for a specific package."""
        if package.is_placeholder or package.is_initial_version or package.is_debug_asset:
            return None

        return next(
            (
                res
                for b in config_inc.additional_builds
                if (res := self._match_additional_build(package, b, build_info)) is not None
            ),
            None,
        )

    def extra_builds_for_additional_builds(
        self,
        package_diff: set[Package],
        config_inc: IncrementConfig,
        build_info: BuildInfo,
    ) -> list[dict[str, str]]:
        """Determine extra builds for all additional builds in the configuration."""

        def get_first_match(p: Package) -> tuple[dict[str, str], dict[str, Any]] | None:
            for b in config_inc.additional_builds:
                res = self._match_additional_build(p, b, build_info)
                if res is not None:
                    return res, b
            return None

        valid_packages = [p for p in package_diff if not (p.is_placeholder or p.is_initial_version or p.is_debug_asset)]
        matches = [m for p in valid_packages if (m := get_first_match(p)) is not None]
        extra_builds = [res for res, _ in matches]
        matched_ids = {id(b) for _, b in matches}

        for b in config_inc.additional_builds:
            if id(b) in matched_ids:
                continue
            suffix = b.get("build_suffix", "")
            regex = b.get("package_name_regex") or b.get("regex", "")
            log.info(
                "No additional jobs scheduled: additional build '%s' (regex: '%s') matched 0 packages in the repo diff",
                suffix,
                regex,
            )
        return extra_builds

    @staticmethod
    def populate_params_from_env(params: dict[str, str], env_var: str) -> None:
        """Populate parameters from an environment variable."""
        value = os.environ.get(env_var, "")
        if len(value) > 0:
            params["__" + env_var] = value

    @staticmethod
    def match_packages(package_diff: set[Package], packages_to_find: list[str]) -> bool:
        """Check if any of the packages to find are present in the package diff."""
        if len(packages_to_find) == 0:
            return True
        names_of_changed_packages = {p.name for p in package_diff}
        return any(package in names_of_changed_packages for package in packages_to_find)

    def get_package_diff_from_repo(self, build_url: str, ref_url: str) -> defaultdict[str, set[Package]]:
        """Compute package diff by comparing repositories."""
        diff_key = f"{build_url}:{ref_url}"
        if diff_key in self.package_diff:
            return self.package_diff[diff_key]

        log.debug("Computing repo diff between reference %s and build %s", ref_url, build_url)
        self.package_diff[diff_key] = RepoDiff(self.args).compute_diff(
            ref_url, build_url, repo_label_a="reference repository", repo_label_b="build repository"
        )[0]
        return self.package_diff[diff_key]

    def make_scheduling_parameters(
        self, config_inc: IncrementConfig, build_info: BuildInfo, request_id: int
    ) -> ScheduleParams:
        """Prepare scheduling parameters for a build."""
        params, _priority = self._make_scheduling_parameters(config_inc, build_info, request_id)
        return params

    def _make_scheduling_parameters(
        self, config_inc: IncrementConfig, build_info: BuildInfo, request_id: int
    ) -> tuple[ScheduleParams, int]:
        """Prepare scheduling parameters and the included update priority for a build."""
        base_params = {
            "DISTRI": build_info.distri,
            "VERSION": build_info.version,
            "FLAVOR": build_info.flavor,
            "ARCH": build_info.arch,
            "BUILD": f"PI-{build_info.build}",
            "PRODUCT": build_info.product,
            "SUBMISSION_ID": f"increment:{request_id}",
            **OBSOLETE_PARAMS,
        }
        IncrementApprover.populate_params_from_env(base_params, "CI_JOB_URL")
        param_url = config_inc.build_project_url(config.settings.download_base_url)
        diff_base_url = config_inc.build_project_url()
        repo_template = "/product/repo/{channel}-{version}-{arch}"
        increment_repos = []
        extra_params = []
        relevant_diff = set()
        has_reference_diff = False
        included_priority = 0
        for channel, refpath in config_inc.reference_repos.items():
            channel_url = repo_template.format(channel=channel, version=build_info.version, arch=build_info.arch)
            increment_repos.append(param_url + channel_url)

            if refpath is None:
                continue

            has_reference_diff = True
            channel_url = diff_base_url + channel_url
            ref_url = config_inc.to_url(refpath) + f"/{build_info.arch}/product"
            package_diff = self.get_package_diff_from_repo(channel_url, ref_url)
            relevant_diff.update(*package_diff.values())
        # schedule base params if package filter is empty for matching
        if IncrementApprover.match_packages(relevant_diff, config_inc.packages):
            extra_params.append({})
        # schedule additional builds based on changed packages
        extra_params.extend(self.extra_builds_for_additional_builds(relevant_diff, config_inc, build_info))
        if increment_repos:
            base_params["INCREMENT_REPO"] = ",".join(increment_repos)
        else:
            base_params["INCREMENT_REPO"] = param_url + repo_template.format(
                channel=build_info.product, version=build_info.version, arch=build_info.arch
            )
        if has_reference_diff:
            included_priority, openqa_priority = increment_priority(build_info, relevant_diff)
            base_params["_PRIORITY"] = openqa_priority
        base_params.update(config_inc.settings)
        return unique_dicts([merge_dicts(base_params, p) for p in extra_params]), included_priority

    def schedule_openqa_jobs(self, build_info: BuildInfo, params: ScheduleParams) -> int:
        """Schedule jobs on openQA."""
        error_count = 0
        for p in params:
            settings = apply_public_cloud_settings(p.copy()) or p
            log.info(
                "Scheduling jobs for %s%s", build_info.string_with_params(settings), f": {p}" if self.args.dry else ""
            )
            try:
                self.client.post_iso(settings)
            except PostOpenQAError:
                error_count += 1
        return error_count

    def _handle_not_ready_jobs(
        self,
        build_info: BuildInfo,
        params: ScheduleParams,
        *,
        openqa_jobs_ready: JobState,
        approval_status: ApprovalStatus,
        jobs_were_filtered: bool = False,
    ) -> int:
        """Manage disapproval reasons and optional rescheduling for incomplete openQA results.

        Args:
            build_info (BuildInfo): Metadata regarding the product and build version.
            params (ScheduleParams): The parameters required to identify or schedule openQA jobs.
            openqa_jobs_ready (JobState): Job state.
            approval_status (ApprovalStatus): The status container updated with disapproval reasons.
            jobs_were_filtered (bool): Controls if some jobs were filtered which would mean that we
                should exclude them from approval status.

        Returns:
            int: The number of failed job postings if rescheduling is performed; otherwise 0.

        """
        info_str = build_info.format_multi_build(params)
        if openqa_jobs_ready is JobState.PENDING:
            approval_status.reasons_to_disapprove.append(f"Not all jobs ready for {info_str}")
            return 0

        if jobs_were_filtered:
            log.info("All jobs filtered for %s (development groups ignored)", info_str)
            return 0

        approval_status.reasons_to_disapprove.append(f"No jobs scheduled for {info_str}")
        return self.schedule_openqa_jobs(build_info, params) if self.args.schedule else 0

    def process_build_info(
        self,
        config_inc: IncrementConfig,
        build_info: BuildInfo,
        request: osc.core.Request,
        approval_status: ApprovalStatus,
    ) -> int:
        """Process a single build and update its approval status."""
        params, included_priority = self._make_scheduling_parameters(config_inc, build_info, cast("int", request.reqid))

        if not params:
            log.info("Skipping %s for %s, filtered out via 'packages' or 'archs' setting", config_inc, build_info)
            return 0
        approval_status.priority = max(approval_status.priority, included_priority)

        def _k(p: dict[str, str]) -> tuple[str, str, str, str, str, str]:
            return p["DISTRI"], p["VERSION"], p["FLAVOR"], p["ARCH"], p["BUILD"], p.get("PRODUCT", "")

        params = [p for p in params if _k(p) not in approval_status.processed_jobs]
        for p in params:
            approval_status.processed_jobs.add(_k(p))

        if not params:
            return 0

        info_str = build_info.format_multi_build(params)
        log.debug(
            "Prepared scheduling parameters: %s\nRequesting openQA job results for "
            "OBS request %s/request/show/%s for %s",
            params,
            config.settings.obs_web_url,
            request.reqid,
            info_str,
        )
        unfiltered_results = self.request_openqa_job_results(params, info_str)
        filtered_results = self._filter_results(unfiltered_results)
        approval_status.collected_jobs.extend(self.collect_jobs(filtered_results))

        if self.args.reschedule:
            approval_status.reasons_to_disapprove.append(f"Re-scheduling jobs for {info_str}")
            return self.schedule_openqa_jobs(build_info, params)

        openqa_jobs_ready = self.check_openqa_jobs(filtered_results, build_info, params)
        if openqa_jobs_ready is JobState.FINISHED:
            ok_jobs, jobs = self.evaluate_list_of_openqa_job_results(filtered_results, request)
            builds = {BuildIdentifier.from_params(p) for p in params if "BUILD" in p}
            approval_status.add(ok_jobs, [], builds, jobs)
            return 0

        return self._handle_not_ready_jobs(
            build_info,
            params,
            openqa_jobs_ready=openqa_jobs_ready,
            approval_status=approval_status,
            jobs_were_filtered=unfiltered_results != filtered_results,
        )

    def _get_approval_status(self, request: osc.core.Request, obs_url: str) -> ApprovalStatus:
        """Get or create the approval status for an OBS request."""
        request_id = request.reqid
        if request_id in self.requests_to_approve:
            return self.requests_to_approve[request_id]

        status = ApprovalStatus(request, set(), [], set(), set(), [], obs_url)
        self.requests_to_approve[request_id] = status
        return status

    def process_request_for_config(
        self,
        request: osc.core.Request | None,
        config_inc: IncrementConfig,
        build_infos: set[BuildInfo],
        obs_url: str | None = None,
    ) -> int:
        """Process an OBS request for a specific configuration."""
        if request is None:
            return 0

        approval_status = self._get_approval_status(request, obs_url or config.settings.obs_url)
        error_count = 0
        found_relevant_build = False
        for build_info in build_infos:
            if not config_inc.accepts_build_info(build_info):
                continue
            found_relevant_build = True
            error_count += self.process_build_info(config_inc, build_info, request, approval_status)

        if not found_relevant_build:
            approval_status.reasons_to_disapprove.append(
                f"No builds found for config {config_inc} in {config_inc.build_project()}"
            )
        return error_count

    def __call__(self) -> int:
        """Run the increment approval process."""
        error_count = 0
        # --request-id is an explicit, ad-hoc operator override: the caller is expected to
        # know which OBS instance hosts that request, so per-config obs_url is not applied here.
        single_request = (
            osc.core.Request.from_api(config.settings.obs_url, self.args.request_id) if self.args.request_id else None
        )

        grouped_configs: dict[GroupKey, list[IncrementConfig]] = defaultdict(list)
        for config_inc in self.config:
            if single_request and single_request.actions[0].src_project != config_inc.build_project():
                log.debug(
                    "Skipping config %s as it does not match request %s project %s",
                    config_inc.build_project(),
                    self.args.request_id,
                    single_request.actions[0].src_project,
                )
                continue
            grouped_configs[config_inc.group_key].append(config_inc)

        for configs in grouped_configs.values():
            rep_config = configs[0]
            try:
                build_infos = load_build_info(
                    rep_config,
                    rep_config.build_regex,
                    self.get_regex_match,
                )
            except requests.exceptions.RequestException:
                log.exception(
                    "Skipping %d increment config(s) for %s: Could not read build listing",
                    len(configs),
                    rep_config.build_project(),
                )
                error_count += len(configs)
                continue
            resolved_obs_url = rep_config.obs_url or config.settings.obs_url
            request = find_request_on_obs(self.args, rep_config.build_project(), obs_url=resolved_obs_url)
            for config_inc in configs:
                error_count += self.process_request_for_config(request, config_inc, build_infos, resolved_obs_url)

        for request in self.requests_to_approve.values():
            error_count += self.handle_approval(request)
        return error_count
