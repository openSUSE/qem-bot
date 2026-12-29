# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""OpenQA job result handling for product increment approval and publication."""

from __future__ import annotations

from itertools import chain, groupby
from operator import itemgetter
from typing import TYPE_CHECKING, Any

from openqabot.openqa import ENRICH_KEYS

if TYPE_CHECKING:
    from collections.abc import Callable

    import osc.core

OK_RESULTS = {"passed", "softfailed"}
FINAL_STATES = {"done", "cancelled"}


def evaluate_openqa_job_results(
    results: dict[str, dict[str, dict[str, Any]]],
    ok_jobs: set[int],
    jobs: list[dict[str, Any]],
    request: osc.core.Request,
    check_unique: Callable[[list[int], osc.core.Request], None],
) -> None:
    """Evaluate openQA job results, collecting ok job ids and job metadata."""
    for result, info in chain.from_iterable(results.get(s, {}).items() for s in FINAL_STATES):
        ids = info["job_ids"]
        common = {k: info.get(k) for k in ENRICH_KEYS}
        jobs.extend({**common, "id": j, "status": result} for j in ids)
        if result in OK_RESULTS:
            ok_jobs.update(ids)
        check_unique(ids, request)


def evaluate_list_of_openqa_job_results(
    list_of_results: list[dict[str, dict[str, dict[str, Any]]]],
    request: osc.core.Request,
    check_unique: Callable[[list[int], osc.core.Request], None],
) -> tuple[set[int], list[dict[str, Any]]]:
    """Evaluate a list of openQA job results."""
    ok_jobs: set[int] = set()
    jobs: list[dict[str, Any]] = []
    for results in list_of_results:
        evaluate_openqa_job_results(results, ok_jobs, jobs, request, check_unique)
    return (ok_jobs, jobs)


def generate_job_reasons(jobs: list[dict[str, Any]], openqa_url: str) -> list[str]:
    """Generate disapproval reasons grouped by non-ok openQA result."""
    failed = sorted((j for j in jobs if j["status"] not in OK_RESULTS), key=itemgetter("status", "id"))
    return [
        f"The following openQA jobs ended up with result '{res}':\n"
        + "\n".join(
            f" - {openqa_url}/tests/{j['id']} ({j.get('name') or 'Unknown'}) in group '{j.get('group') or 'Unknown'}'"
            for j in group
        )
        for res, group in groupby(failed, key=itemgetter("status"))
    ]


def collect_jobs(list_of_results: list[dict[str, dict[str, dict[str, Any]]]]) -> list[dict[str, Any]]:
    """Collect metadata of every job from all finished and pending states."""
    collected: list[dict[str, Any]] = []
    for results in list_of_results:
        for state, state_jobs in results.items():
            for result, info in state_jobs.items():
                status = result if state in FINAL_STATES else state
                common = {k: info.get(k) for k in ENRICH_KEYS}
                collected.extend({**common, "id": j, "status": status} for j in info["job_ids"])
    return collected
