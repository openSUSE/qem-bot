# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""OSC request helpers."""

from __future__ import annotations

from functools import cache
from logging import getLogger
from typing import TYPE_CHECKING

import osc.core

from openqabot import config

if TYPE_CHECKING:
    from argparse import Namespace

log = getLogger("bot.requests")


@cache
def get_obs_request_list(project: str, req_state: tuple, obs_url: str) -> list:
    """Get a list of requests from OBS."""
    return osc.core.get_request_list(obs_url, project, req_state=req_state)


def _matching_requests(project: str, relevant_states: list[str], obs_url: str) -> list[osc.core.Request]:
    log.debug(
        "Checking for product increment requests to be reviewed by %s for %s on %s",
        config.settings.obs_group,
        project,
        obs_url,
    )
    obs_requests = get_obs_request_list(project, tuple(relevant_states), obs_url)
    return list(
        {
            request.reqid: request
            for request in sorted(obs_requests, reverse=True)
            if any(
                review.by_group == config.settings.obs_group and review.state in relevant_states
                for review in request.reviews
            )
        }.values()
    )


def find_requests_in_project(project: str, relevant_states: list[str], obs_url: str) -> list[osc.core.Request]:
    """Find all relevant OBS requests within a project, newest first."""
    return _matching_requests(project, relevant_states, obs_url)


def find_request_in_project(project: str, relevant_states: list[str], obs_url: str) -> osc.core.Request | None:
    """Find the newest relevant OBS request within a project."""
    return next(iter(_matching_requests(project, relevant_states, obs_url)), None)


@cache
def _find_requests_on_obs_cached(
    request_id: int | None, *, accepted: bool, build_project: str, obs_url: str
) -> tuple[osc.core.Request, ...]:
    """Find product increment requests on OBS with hashable arguments."""
    relevant_states = ["new", "review"]
    if accepted:
        relevant_states.append("accepted")

    if request_id is None:
        requests = tuple(find_requests_in_project(build_project, relevant_states, obs_url))
    else:
        log.debug("Checking specified request %i", request_id)
        request = osc.core.Request.from_api(obs_url, request_id)
        requests = (request,) if request is not None else ()

    if not requests:
        states_str = "/".join(relevant_states)
        log.info(
            "Skipping approval: %s on %s: No relevant requests in states %s",
            build_project,
            obs_url,
            states_str,
        )
    for request in requests:
        log.info("Found product increment request on %s: %s", build_project, request.id)
        if hasattr(request.state, "to_xml"):
            log.debug(request.to_str())
    return requests


def find_requests_on_obs(args: Namespace, build_project: str, obs_url: str | None = None) -> list[osc.core.Request]:
    """Find all relevant product increment requests on OBS."""
    resolved_url = obs_url or config.settings.obs_url
    return list(
        _find_requests_on_obs_cached(
            args.request_id, accepted=args.accepted, build_project=build_project, obs_url=resolved_url
        )
    )


def find_request_on_obs(args: Namespace, build_project: str, obs_url: str | None = None) -> osc.core.Request | None:
    """Find the newest relevant product increment request on OBS."""
    requests = find_requests_on_obs(args, build_project, obs_url=obs_url)
    return requests[0] if requests else None


find_requests_on_obs.cache_clear = _find_requests_on_obs_cached.cache_clear  # ty: ignore[missing-attribute]
find_request_on_obs.cache_clear = _find_requests_on_obs_cached.cache_clear  # ty: ignore[missing-attribute]


def approve_obs_request(obs_url: str, reqid: int | str, msg: str) -> None:
    """Accept pending reviews for the configured OBS group on a request."""
    try:
        request = osc.core.Request.from_api(obs_url, int(reqid))
        matching_reviews = [
            r for r in request.reviews if r.by_group == config.settings.obs_group and r.state in {"new", "review"}
        ]
        count = len(matching_reviews)
    except Exception:
        log.warning("Failed to fetch request %s from API to count pending reviews", reqid, exc_info=True)
        count = 1

    # Workaround: OBS processes review state transitions individually per group.
    # If duplicate review requests exist for our group, we must accept all of
    # them individually to clear the pending badges and unblock release.
    for _ in range(max(1, count)):
        osc.core.change_review_state(
            apiurl=obs_url,
            reqid=str(reqid),
            newstate="accepted",
            by_group=config.settings.obs_group,
            message=msg,
        )
