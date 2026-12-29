# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Publish open product increment requests to the QEM dashboard."""

from __future__ import annotations

import time
from dataclasses import dataclass
from http import HTTPStatus
from logging import getLogger
from pprint import pformat
from typing import TYPE_CHECKING, Any, cast

import requests

from openqabot import config, dashboard
from openqabot.utils import MAX_RESPONSE_CHARS, normalize_results

if TYPE_CHECKING:
    from collections.abc import Iterable

    from openqabot.types.increment import ApprovalStatus

log = getLogger("bot.increment_publish")

INCREMENT_TYPE = "increment"
PUBLISH_FAILURE_EXIT_CODE = 75
PUBLISH_TIME_BUDGET_SECONDS = 60.0
MAX_FAILED_WRITES = 3
PENDING_STATES = {"scheduled", "assigned", "setup", "running", "uploading"}
JOB_STATUS_PRIORITY = {"failed": 0, "stopped": 1, "waiting": 2, "passed": 3}


def publish_requests(
    statuses: Iterable[ApprovalStatus],
    *,
    dry: bool,
    enabled: bool,
    incomplete: bool,
    request_id: int | None,
) -> bool:
    """Publish open requests and return whether publication failed."""
    if request_id:
        return False
    if incomplete:
        log.warning("Skipping increment publication because a build listing or request lookup failed")
        return False
    try:
        return not IncrementPublisher(statuses, dry=dry, enabled=enabled)()
    except Exception:
        log.exception("Increment publication failed")
        return True


def _job_value(job: dict[str, Any], key: str) -> str:
    return str(job.get(key) or "")


def _job_key(job: dict[str, Any]) -> tuple[str, str, str]:
    return (_job_value(job, "version"), _job_value(job, "flavor"), _job_value(job, "arch"))


def _is_publishable(job: dict[str, Any]) -> bool:
    return bool(job.get("name") and job.get("group") and job.get("group_id"))


def _dashboard_status(status: str) -> str:
    if status in PENDING_STATES:
        return "waiting"
    return normalize_results(status)


@dataclass(frozen=True)
class Publication:
    """One open product increment request and its openQA jobs."""

    request_id: int
    project: str
    packages: list[str]
    approved: bool
    priority: int
    url: str
    jobs: list[dict[str, Any]]

    @classmethod
    def from_status(cls, status: ApprovalStatus) -> Publication:
        """Build the publication payload source from an approval status."""
        request_id = int(cast("int", status.request.reqid))
        obs_url = status.obs_url or config.settings.obs_url
        return cls(
            request_id=request_id,
            project=status.project,
            packages=sorted(status.packages),
            approved=status.approved,
            priority=status.priority,
            url=f"{obs_url.replace('api.', 'build.')}/request/show/{request_id}",
            jobs=list(status.collected_jobs),
        )

    def incident_payload(self) -> dict[str, Any]:
        """Return the dashboard incident payload for this request."""
        return {
            "number": self.request_id,
            "rr_number": self.request_id,
            "project": self.project,
            "type": INCREMENT_TYPE,
            "packages": self.packages,
            "channels": [],
            "inReview": True,
            "inReviewQAM": True,
            "approved": self.approved,
            "emu": False,
            "isActive": True,
            "embargoed": False,
            "priority": self.priority,
            "url": self.url,
        }

    def publishable_jobs(self) -> list[dict[str, Any]]:
        """Return the jobs that can be stored on the dashboard."""
        return [job for job in self.jobs if _is_publishable(job)]

    def settings_payloads(self) -> list[dict[str, Any]]:
        """Return the dashboard incident settings payloads for all job variants."""
        return [
            {
                "incident": self.request_id,
                "project": self.project,
                "type": INCREMENT_TYPE,
                "version": version,
                "flavor": flavor,
                "arch": arch,
                "withAggregate": False,
                "settings": {},
            }
            for version, flavor, arch in sorted({_job_key(job) for job in self.publishable_jobs()})
        ]


class IncrementPublisher:
    """Best-effort dashboard publication of open product increment requests."""

    def __init__(
        self,
        statuses: Iterable[ApprovalStatus],
        *,
        dry: bool = False,
        enabled: bool = False,
        time_budget: float = PUBLISH_TIME_BUDGET_SECONDS,
    ) -> None:
        """Initialize the publisher from approval statuses."""
        self.dry = dry
        self.enabled = enabled
        self.deadline = time.monotonic() + time_budget
        self.failed = False
        self.failed_writes = 0
        self.publications = [Publication.from_status(status) for status in statuses if status.publish]

    def __call__(self) -> bool:
        """Publish all enabled requests and return whether every write succeeded."""
        if not self.publications and not self.enabled:
            return True
        if self.dry:
            self._log_dry_run()
            return True
        if not self._can_continue():
            return False
        if not self._write("patch", "api/incidents", params={"type": INCREMENT_TYPE}, json=self._incident_payloads()):
            return False
        self._publish_settings_and_jobs()
        return not self.failed

    def _incident_payloads(self) -> list[dict[str, Any]]:
        return [publication.incident_payload() for publication in self.publications]

    def _log_dry_run(self) -> None:
        for publication in self.publications:
            log.info(
                "Dry run: would publish increment %s: %s",
                publication.request_id,
                pformat(publication.incident_payload()),
            )
            for settings in publication.settings_payloads():
                log.info("Dry run: would publish increment settings: %s", pformat(settings))
            for job in publication.publishable_jobs():
                log.info("Dry run: would publish increment job: %s", pformat(self._job_payload(job, None)))

    def _publish_settings_and_jobs(self) -> None:
        existing_jobs: dict[int, set[int]] = {}
        settings_by_request: dict[int, dict[tuple[str, str, str], int]] = {}
        for publication in self.publications:
            if not self._can_continue():
                return
            existing_jobs[publication.request_id] = self._existing_job_ids(publication)
            settings_by_request[publication.request_id] = self._ensure_settings(publication)

        jobs = [
            (publication, job)
            for publication in self.publications
            for job in publication.publishable_jobs()
            if _job_key(job) in settings_by_request[publication.request_id]
        ]
        jobs.sort(key=lambda item: JOB_STATUS_PRIORITY[_dashboard_status(item[1]["status"])])
        for publication, job in jobs:
            if not self._can_continue():
                return
            settings_id = settings_by_request[publication.request_id][_job_key(job)]
            self._write("put", "api/jobs", json=self._job_payload(job, settings_id))

        for publication in self.publications:
            current = {int(job["id"]) for job in publication.jobs}
            for job_id in sorted(existing_jobs[publication.request_id] - current):
                if not self._can_continue():
                    return
                self._write("patch", f"api/jobs/{job_id}", json={"obsolete": True})

    def _existing_job_ids(self, publication: Publication) -> set[int]:
        settings = self._get_json(
            f"api/incident_settings/{publication.request_id}",
            params={"project": publication.project, "type": INCREMENT_TYPE},
        )
        if settings is None:
            return set()
        job_ids: set[int] = set()
        for setting in settings:
            jobs = self._get_json(f"api/jobs/incident/{setting['id']}")
            if jobs is None:
                continue
            job_ids.update(int(job["job_id"]) for job in jobs if not job.get("obsolete"))
        return job_ids

    def _ensure_settings(self, publication: Publication) -> dict[tuple[str, str, str], int]:
        ids: dict[tuple[str, str, str], int] = {}
        for payload in publication.settings_payloads():
            if not self._can_continue():
                break
            response = self._write_response("put", "api/incident_settings", json=payload)
            if response is None:
                continue
            ids[payload["version"], payload["flavor"], payload["arch"]] = int(response.json()["id"])
        return ids

    @staticmethod
    def _job_payload(job: dict[str, Any], settings_id: int | None) -> dict[str, Any]:
        return {
            "incident_settings": settings_id,
            "name": str(job["name"]),
            "job_group": str(job["group"]),
            "job_id": int(job["id"]),
            "group_id": int(job["group_id"]),
            "status": _dashboard_status(job["status"]),
            "distri": _job_value(job, "distri"),
            "flavor": _job_value(job, "flavor"),
            "version": _job_value(job, "version"),
            "arch": _job_value(job, "arch"),
            "build": _job_value(job, "build"),
        }

    def _can_continue(self) -> bool:
        if self.failed_writes >= MAX_FAILED_WRITES:
            log.error("Increment publication stopped after %d failed writes", self.failed_writes)
            self.failed = True
            return False
        if time.monotonic() >= self.deadline:
            log.error("Increment publication stopped: time budget exceeded")
            self.failed = True
            return False
        return True

    def _register_failure(self) -> None:
        self.failed = True
        self.failed_writes += 1

    def _write(self, method: str, route: str, **kwargs: Any) -> bool:  # ruff: ignore[any-type]
        return self._write_response(method, route, **kwargs) is not None

    # dashboard client wrappers take untyped request kwargs
    def _write_response(self, method: str, route: str, **kwargs: Any) -> requests.Response | None:  # ruff: ignore[any-type]
        if not self._can_continue():
            return None
        try:
            response = getattr(dashboard, method)(route, headers=config.settings.dashboard_token_dict, **kwargs)
        except requests.exceptions.RequestException:
            log.exception("Increment publication request failed: %s %s", method, route)
            self._register_failure()
            return None
        if HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
            return response
        log.error(
            "Increment publication request failed: %s %s: HTTP %s; response: %r",
            method,
            route,
            response.status_code,
            response.text[:MAX_RESPONSE_CHARS],
        )
        self._register_failure()
        return None

    # dashboard client wrapper takes untyped request kwargs and returns decoded JSON
    def _get_json(self, route: str, **kwargs: Any) -> Any:  # ruff: ignore[any-type]
        if not self._can_continue():
            return None
        try:
            return dashboard.get_json(route, headers=config.settings.dashboard_token_dict, **kwargs)
        except requests.exceptions.RequestException:
            log.exception("Increment publication read failed: %s", route)
            self._register_failure()
            return None
