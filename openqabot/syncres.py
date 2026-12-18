# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Sync result base class."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from logging import getLogger
from pprint import pformat
from typing import TYPE_CHECKING, Any, NamedTuple

from .config import settings
from .errors import FetchJobsError
from .loader.qem import post_job
from .openqa import OpenQAInterface
from .utils import normalize_results

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import SimpleNamespace

    from .types.types import Data

log = getLogger("bot.syncres")

#: Abort a result sync after this many dashboard writes failed in a row: the
#: dashboard is broken, and posting the remaining jobs would only flood the log
#: and keep hammering an already failing service.
MAX_CONSECUTIVE_FAILURES = 25


class SyncOutcome(NamedTuple):
    """Result of posting a batch of job results to the dashboard."""

    failed: int
    attempted: int


class SyncRes:
    """Base class for results synchronization."""

    operation = "null"

    def __init__(self, args: SimpleNamespace) -> None:
        """Initialize the SyncRes class."""
        self.dry: bool = args.dry
        self.client = OpenQAInterface()

    @classmethod
    def normalize_data(cls, data: Data, job: dict[str, Any]) -> dict[str, Any]:
        """Normalize openQA job data for the dashboard."""
        ret = {}
        ret["job_id"] = job["id"]
        ret["incident_settings"] = data.settings_id if cls.operation == "submission" else None
        ret["update_settings"] = data.settings_id if cls.operation == "aggregate" else None
        ret["submission_id"] = data.submission
        ret["submission_type"] = data.submission_type
        ret["name"] = job["name"]
        ret["distri"] = data.distri
        ret["group_id"] = job["group_id"]
        ret["job_group"] = job["group"]
        ret["version"] = data.version
        ret["arch"] = data.arch
        ret["flavor"] = data.flavor
        ret["status"] = normalize_results(job["result"])
        ret["build"] = data.build

        return ret

    def fetch_job_results(self, criteria: Sequence[Data]) -> dict[Data, list[dict[str, Any]]]:
        """Fetch openQA jobs for all criteria with a shared thread pool.

        A failed fetch names the affected settings entry so CI logs identify what
        could not be synced instead of dying with a context-free traceback.
        """
        results: dict[Data, list[dict[str, Any]]] = {}
        with ThreadPoolExecutor(max_workers=settings.max_workers) as executor:
            future_data = {executor.submit(self.client.get_jobs, data): data for data in criteria}
            for future in as_completed(future_data):
                data = future_data[future]
                try:
                    results[data] = future.result()
                except Exception as ex:
                    # the block exit waits for every pending fetch, which with many
                    # settings entries delays the report past an external timeout
                    executor.shutdown(wait=True, cancel_futures=True)
                    raise FetchJobsError(data, self.operation, ex) from ex
        return results

    def normalize_data_safe(self, key: Data, job: dict[str, Any]) -> dict[str, Any] | None:
        """Safely normalize data, skipping the job and logging the missing field on failure."""
        try:
            return self.normalize_data(key, job)
        except KeyError as e:
            log.warning("Skipping job %s: openQA job data missing field %s", job.get("id"), e)
            return None

    def filter_jobs(self, data: dict[str, Any]) -> bool:
        """Filter out invalid/development jobs from results."""
        # The dashboard requires a job group (``job_group`` and ``group_id`` are
        # non-nullable), so a job outside any group can never be stored.
        if not data.get("group") or not data.get("group_id"):
            log.debug("Skipping job %s: no job group", data.get("id"))
            return False

        if data["clone_id"]:
            log.debug("Skipping job %s: Already has a clone %s", data["id"], data["clone_id"])
            return False

        if self.client.is_in_devel_group(data):
            log.debug("Skipping job %s: Belongs to development group '%s'", data["id"], data["group"])
            return False

        return True

    def post_result(self, result: dict[str, Any]) -> bool:
        """Post job results to the dashboard and return whether posting succeeded.

        Intentional skips (dry run, no openQA configuration) count as success.
        """
        sub_id = ""
        if result.get("incident_settings"):
            sub_id = (
                f" for submission {result.get('submission_type', settings.default_submission_type)}:"
                f"{result.get('submission_id', 'unknown')}"
            )
        elif result.get("update_settings"):
            sub_id = " for aggregate"

        log.debug(
            "Syncing %s job %s%s: Status %s",
            self.operation,
            result["job_id"],
            sub_id,
            result["status"],
        )
        log.debug("Full post data: %s", pformat(result))
        if self.dry:
            log.debug("Dry run: Skipping dashboard update")
            return True
        if not self.client:
            log.warning("openQA client not configured - skipping dashboard update")
            return True

        return post_job(result)

    def post_results(self, results: list[dict[str, Any]]) -> SyncOutcome:
        """Post results, stopping early when the dashboard is clearly broken.

        Intentional skips (dry run, no openQA configuration) count as success.
        """
        failed = attempted = consecutive = 0
        for index, result in enumerate(results):
            attempted = index + 1
            if self.post_result(result):
                consecutive = 0
                continue
            failed += 1
            consecutive += 1
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                log.error(
                    "Aborting %s result sync after %s consecutive dashboard failures; "
                    "%s of %s results were not posted and will be retried on the next run",
                    self.operation,
                    consecutive,
                    len(results) - attempted,
                    len(results),
                )
                break
        return SyncOutcome(failed=failed, attempted=attempted)
