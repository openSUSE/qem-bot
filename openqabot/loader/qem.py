# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""QEM Dashboard loader."""

from __future__ import annotations

import sys
from http import HTTPStatus
from itertools import chain
from logging import getLogger
from operator import itemgetter
from pprint import pformat
from typing import TYPE_CHECKING, Any, NamedTuple

import requests

import openqabot.config as config_module
from openqabot import dashboard
from openqabot.errors import LoaderQemError, NoResultsError, SubmissionArgError
from openqabot.types.submission import Submission, sort_packages
from openqabot.types.submission_key import SubmissionKey
from openqabot.types.types import Data
from openqabot.utils import MAX_RESPONSE_CHARS

if TYPE_CHECKING:
    from collections.abc import Sequence

log = getLogger("bot.loader.qem")

INCREMENT_TYPE = "increment"


def _is_increment(incident: dict[str, Any]) -> bool:
    """Return whether a dashboard incident is a product increment."""
    return incident.get("type") == INCREMENT_TYPE


#: Columns of the dashboard's ``api/jobs`` schema. Anything else in a result
#: (e.g. ``submission_id``/``submission_type``, which only drive log messages)
#: is not part of the request body.
JOB_PAYLOAD_KEYS = (
    "incident_settings",
    "update_settings",
    "name",
    "job_group",
    "job_id",
    "group_id",
    "status",
    "distri",
    "flavor",
    "version",
    "arch",
    "build",
)
#: Identity fields of a job result, so a failed write can be traced without
#: dumping the whole openQA payload into the log.
JOB_SUMMARY_KEYS = (
    "job_id",
    "name",
    "distri",
    "flavor",
    "arch",
    "version",
    "build",
    "status",
    "incident_settings",
    "update_settings",
)


def _job_summary(data: dict[str, Any]) -> dict[str, Any]:
    """Return the identity fields of a job result for logging."""
    return {key: data[key] for key in JOB_SUMMARY_KEYS if key in data}


def _write_succeeded(response: requests.Response) -> bool:
    """Return whether the dashboard accepted a write."""
    return HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES


def _dashboard_error_reason(response: requests.Response) -> str:
    """Explain a failed dashboard write.

    The dashboard reports schema problems as ``errors`` entries carrying a path
    and a message. A 5xx, however, is rendered by the dashboard's own error
    handler, which can replace the real message with an opaque value such as
    ``HASH(0x...)``, so for server errors point at the dashboard logs instead.
    """
    if response.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR:
        return "dashboard internal error, see the dashboard logs for the cause"
    try:
        body = response.json()
    except ValueError:
        return ""
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, list) and errors:
        rendered = []
        for error in errors:
            if isinstance(error, dict):
                rendered.append(f"{error.get('path') or '<body>'}: {error.get('message', '')}")
            else:
                rendered.append(str(error))
        return "; ".join(rendered)
    if isinstance(body, dict) and body.get("error"):
        return str(body["error"])
    return ""


def _log_write_failure(action: str, response: requests.Response) -> None:
    """Log a rejected dashboard write with its reason and a bounded body."""
    reason = _dashboard_error_reason(response)
    log.error(
        "Dashboard API error: %s: HTTP %s%s; response: %r",
        action,
        response.status_code,
        f" ({reason})" if reason else "",
        response.text[:MAX_RESPONSE_CHARS],
    )


class SubReq(NamedTuple):
    """Dashboard submission, its release request and its identity fields.

    ``sub``, ``type`` and ``project`` together form the dashboard incident key;
    ``req`` is the OBS release request ID.
    """

    sub: int
    req: int
    type: str
    project: str
    url: str | None = None
    scm_info: str | None = None
    submission: Submission | None = None

    @classmethod
    def from_dashboard(cls, d: dict) -> SubReq | None:
        """Build a SubReq from a dashboard submission dict.

        Returns ``None`` and logs a warning only when the incident key fields
        (``number``, ``rr_number``, ``type``, ``project``) are missing, so one
        unaddressable incident cannot abort a batch approval run.

        A ``KeyError`` raised by ``Submission.create`` means the incident is
        addressable but its body lacks a field such as ``inReview`` or ``emu``.
        The incident is then kept with ``submission=None`` and an error is
        logged, mirroring how empty channels/packages already yield a usable
        ``SubReq`` without a ``Submission``: dropping it would silently remove
        a real approval from the batch.
        """
        if _is_increment(d):
            return None
        try:
            number = d["number"]
            rr_number = d["rr_number"]
            s_type = d["type"]
            project = d["project"]
        except KeyError as e:
            log.warning("Dashboard incident %s skipped: missing identity field %s", d.get("number"), e)
            return None

        try:
            submission = Submission.create(d)
        except KeyError:
            log.exception(
                "Dashboard incident %s:%s has incomplete data, continuing without submission details",
                s_type,
                number,
            )
            submission = None

        return cls(number, rr_number, s_type, project, d.get("url", ""), d.get("scm_info", ""), submission)


class JobAggr(NamedTuple):
    """Job and aggregate information."""

    id: int
    aggregate: bool
    with_aggregate: bool = False


class NoSubmissionResultsError(NoResultsError):
    """Raised when no submission results are found."""

    def __init__(self, sub: int) -> None:
        """Initialize the NoSubmissionResultsError class."""
        super().__init__(f"No submission test results found for {sub}")


class NoAggregateResultsError(NoResultsError):
    """Raised when no aggregate results are found."""

    def __init__(self, sub: int) -> None:
        """Initialize the NoAggregateResultsError class."""
        super().__init__(f"No aggregate test results found for {sub}")


def _dashboard_error_detail(response: requests.Response) -> str:
    """Extract the dashboard's error message from a failed response."""
    try:
        payload = response.json()
    except ValueError:
        return response.text
    if isinstance(payload, dict) and "error" in payload:
        return str(payload["error"])
    return response.text


def _get_submission(subkey: SubmissionKey) -> dict:
    """Fetch a single submission's raw data from the dashboard."""
    try:
        return dashboard.get_json(
            f"api/incidents/{subkey.number}",
            headers=config_module.settings.dashboard_token_dict,
            params=subkey.to_dashboard_params(),
        )
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == HTTPStatus.NOT_FOUND:
            return {"error": _dashboard_error_detail(e.response)}
        raise


def get_submissions(submission: str | None = None) -> list[Submission]:
    """Fetch all or a specific submission from the dashboard and wrap them in Submission objects.

    ``submission`` is given as ``<type>:<project>:<id>``; an unparsable value
    terminates the process with ``SystemExit``.
    """
    if submission:
        try:
            key = SubmissionKey.parse(submission)
        except SubmissionArgError as e:
            raise SystemExit(str(e)) from e
        res = _get_submission(key)
        if isinstance(res, dict) and "error" in res:
            log.error("Submission %s was not found on the QEM Dashboard or is invalid.", key)
            log.error("Dashboard error details: %s", res.get("error"))
            log.error("Please verify that the submission ID is correct and active on the dashboard.")
            sys.exit(1)
        submissions = [res]
    else:
        submissions = dashboard.get_json(
            "api/incidents",
            headers=config_module.settings.dashboard_token_dict,
            verify=not config_module.settings.insecure,
        )

    if "error" in submissions:
        raise LoaderQemError(submissions)

    return [sub for s in submissions if not _is_increment(s) if (sub := Submission.create(s))]


def get_active_submissions(submission_type: str | None = None) -> Sequence[tuple[int, str, str]]:
    """Fetch (number, project, type) of all active submissions from the dashboard.

    Incidents missing one of these identity fields are logged and skipped
    instead of raising, so a single malformed record cannot abort a batch
    results sync.
    """
    params = {}
    if submission_type:
        params["type"] = submission_type
    data = dashboard.get_json("api/incidents", headers=config_module.settings.dashboard_token_dict, params=params)

    active: set[tuple[int, str, str]] = set()
    for incident in data:
        if _is_increment(incident):
            continue
        try:
            active.add((incident["number"], incident["project"], incident["type"]))
        except KeyError as e:
            log.warning("Dashboard incident %s skipped: missing identity field %s", incident.get("number"), e)
    return list(active)


def get_submissions_approver() -> list[SubReq]:
    """Fetch submissions that are ready for QAM review."""
    submissions = dashboard.get_json("api/incidents", headers=config_module.settings.dashboard_token_dict)
    return [
        subreq
        for incident in submissions
        if incident.get("inReviewQAM")
        if (subreq := SubReq.from_dashboard(incident)) is not None
    ]


def get_single_submission(submission_id: int, project: str, submission_type: str) -> list[SubReq]:
    """Fetch a single submission and wrap it in a list of SubReq objects.

    Returns an empty list when the dashboard does not know the submission (it
    answers with ``{"error": ...}``) or when the returned entry cannot be
    turned into a ``SubReq``.
    """
    submission = _get_submission(SubmissionKey(submission_type, project, submission_id))
    if isinstance(submission, dict) and "error" in submission:
        log.warning(
            "Submission %s:%s not found on the dashboard: %s",
            submission_type,
            submission_id,
            submission.get("error"),
        )
        return []
    subreq = SubReq.from_dashboard(submission)
    if subreq is None:
        log.warning(
            "Submission %s:%s (project %s) is missing required fields on the dashboard",
            submission_type,
            submission_id,
            project,
        )
        return []
    return [subreq]


def get_submission_settings(
    sub: int, project: str, submission_type: str, *, all_submissions: bool = False
) -> list[JobAggr]:
    """Fetch job settings associated with a submission."""
    params = {"project": project, "type": submission_type}
    settings = dashboard.get_json(
        f"api/incident_settings/{sub}", headers=config_module.settings.dashboard_token_dict, params=params
    )
    if not settings:
        raise NoSubmissionResultsError(sub)

    if not all_submissions:
        rrids = [i["settings"].get("RRID", None) for i in settings]
        rrid = sorted([r for r in rrids if r])
        if rrid:
            rrid = rrid[-1]
            settings = [s for s in settings if s["settings"].get("RRID", rrid) == rrid]

    return [JobAggr(i["id"], aggregate=False, with_aggregate=i["withAggregate"]) for i in settings]


def get_submission_settings_data(number: int, project: str, submission_type: str) -> Sequence[Data]:
    """Fetch job settings data for a submission and wrap them in Data objects."""
    log.debug("Fetching settings for submission %s:%s", submission_type, number)
    params = {"project": project, "type": submission_type}
    try:
        data = dashboard.get_json(
            "api/incident_settings/" + f"{number}", headers=config_module.settings.dashboard_token_dict, params=params
        )
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code in {HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND}:
            log.warning(
                "Submission %s:%s error: %s",
                submission_type,
                number,
                _dashboard_error_detail(e.response),
            )
            return []
        raise
    if "error" in data:
        log.warning(
            "Submission %s:%s error: %s",
            submission_type,
            number,
            data["error"],
        )
        return []

    return [
        Data(
            number,
            submission_type,
            d["id"],
            d["flavor"],
            d["arch"],
            d["settings"]["DISTRI"],
            d["version"],
            d["settings"]["BUILD"],
            "",
        )
        for d in data
    ]


def get_submission_results(sub: int, project: str, submission_type: str) -> list[dict[str, Any]]:
    """Fetch all test results associated with a submission."""
    settings = get_submission_settings(sub, project, all_submissions=False, submission_type=submission_type)

    def _get_job_data(job_aggr: JobAggr) -> list[dict[str, Any]]:
        """Fetch job data for a specific settings ID."""
        data = dashboard.get_json(
            "api/jobs/incident/" + f"{job_aggr.id}", headers=config_module.settings.dashboard_token_dict
        )
        if "error" in data:
            raise ValueError(data["error"])
        return data

    all_data = (_get_job_data(job_aggr) for job_aggr in settings)
    return list(chain.from_iterable(all_data))


def get_aggregate_settings(sub: int, project: str, submission_type: str) -> list[JobAggr]:
    """Fetch aggregate job settings associated with a submission."""
    params = {"project": project, "type": submission_type}
    settings = dashboard.get_json(
        f"api/update_settings/{sub}", headers=config_module.settings.dashboard_token_dict, params=params
    )
    if not settings:
        raise NoAggregateResultsError(sub)

    # we need a reverse sort due to doing a string comparison
    settings = sorted(settings, key=itemgetter("build"), reverse=True)
    # use all data from day (some jobs have set onetime=True)
    # which causes need to use data from both runs
    last_build = settings[0]["build"][:-2]
    return [JobAggr(i["id"], aggregate=True, with_aggregate=False) for i in settings if last_build in i["build"]]


def get_aggregate_settings_data(data: Data) -> Sequence[Data]:
    """Fetch aggregate job settings data for a product and architecture."""
    settings = dashboard.get_json(
        "api/update_settings",
        headers=config_module.settings.dashboard_token_dict,
        params={"product": data.product, "arch": data.arch},
    )
    if not settings:
        log.info("No aggregate settings found for product %s on arch %s", data.product, data.arch)
        return []

    log.debug("Resolving aggregate ID for data: %s", pformat(data))

    # use last three schedule
    return [data._replace(settings_id=s["id"], build=s["build"]) for s in settings[:3]]


def get_aggregate_results(sub: int, project: str, submission_type: str) -> list[dict[str, Any]]:
    """Fetch all aggregate test results associated with a submission."""
    settings = get_aggregate_settings(sub, project, submission_type=submission_type)

    def _get_job_data(job_aggr: JobAggr) -> list[dict[str, Any]]:
        """Fetch job data for a specific aggregate settings ID."""
        data = dashboard.get_json(
            "api/jobs/update/" + f"{job_aggr.id}", headers=config_module.settings.dashboard_token_dict
        )
        if "error" in data:
            raise ValueError(data["error"])
        return data

    all_data = (_get_job_data(job_aggr) for job_aggr in settings)
    return list(chain.from_iterable(all_data))


def _sort_record_packages(record: dict[str, Any]) -> None:
    if packages := record.get("packages"):
        record["packages"] = sort_packages(packages)


def _patch_submissions(
    route: str, data: list[dict[str, Any]] | dict[str, Any], query_params: dict[str, Any], retry: int
) -> int:
    while retry >= 0:
        retry -= 1
        try:
            ret = dashboard.patch(
                route, headers=config_module.settings.dashboard_token_dict, params=query_params, json=data
            )
        except requests.exceptions.RequestException:
            log.exception("QEM Dashboard API request failed")
            return 1
        if ret.status_code == HTTPStatus.OK:
            log.info("QEM Dashboard submissions updated successfully")
        else:
            log.error("QEM Dashboard submission sync failed: Status %s", ret.status_code)
            error_text = ret.text
            if len(error_text):
                log.error("QEM Dashboard error response: %s", error_text)
            continue
        return 0
    return 2


def update_submissions(data: list[dict[str, Any]], **kwargs: Any) -> int:  # ruff: ignore[any-type]
    """Synchronize submission records with the dashboard.

    The dashboard deactivates every submission of the synced types that is
    missing from ``data``, Gitea PRs only within the projects present in
    ``data``. Use ``update_submission`` to update a single submission instead.
    """
    for record in data:
        _sort_record_packages(record)
    return _patch_submissions("api/incidents", data, kwargs.get("params", {}), kwargs.get("retry", 0))


def update_submission(record: dict[str, Any], *, retry: int = 0) -> int:
    """Update a single submission record on the dashboard, leaving all other submissions untouched."""
    _sort_record_packages(record)
    return _patch_submissions(f"api/incidents/{record['number']}", record, {}, retry)


def post_job(data: dict[str, Any]) -> bool:
    """Create a new job record on the dashboard."""
    payload = {key: data[key] for key in JOB_PAYLOAD_KEYS if key in data}
    try:
        result = dashboard.put("api/jobs", headers=config_module.settings.dashboard_token_dict, json=payload)
    except requests.exceptions.RequestException:
        log.exception("QEM Dashboard API request failed while posting job %s", _job_summary(data))
        return False
    if not _write_succeeded(result):
        _log_write_failure(f"Could not post job {data.get('job_id')}", result)
        return False
    return True


def update_job(job_id: int, data: dict[str, Any]) -> bool:
    """Update an existing job record on the dashboard.

    Return ``True`` only when the dashboard accepted the update.
    """
    try:
        result = dashboard.patch(f"api/jobs/{job_id}", headers=config_module.settings.dashboard_token_dict, json=data)
    except requests.exceptions.RequestException:
        log.exception("QEM Dashboard API request failed while updating job %s", job_id)
        return False
    if not _write_succeeded(result):
        _log_write_failure(f"Could not update job {job_id}", result)
        return False
    return True


def update_incident_reason(incident_number: int, project: str, submission_type: str, reason: str | None = None) -> bool:
    """Update the rejection reason for a submission on the dashboard.

    The dashboard addresses an incident by its ``(number, project, type)`` key,
    so ``project`` and ``submission_type`` are required.

    Return ``True`` only when the dashboard accepted the update.
    """
    params = {"project": project, "type": submission_type}
    try:
        result = dashboard.patch(
            f"api/incidents/{incident_number}/rejection_reason",
            headers=config_module.settings.dashboard_token_dict,
            params=params,
            json={"rejection_reason": reason},
        )
    except requests.exceptions.RequestException:
        log.exception("QEM Dashboard API request failed while updating the rejection reason of %s", incident_number)
        return False
    if not _write_succeeded(result):
        _log_write_failure(f"Could not update rejection reason for incident {incident_number}", result)
        return False
    return True
