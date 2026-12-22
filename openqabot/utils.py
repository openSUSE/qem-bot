# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Utility functions."""

from __future__ import annotations

import logging
import os
import re
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

if TYPE_CHECKING:
    from .types.types import Data


ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")

#: Maximum number of HTTP response characters copied into an error log line.
MAX_RESPONSE_CHARS = 500


def create_logger(name: str) -> logging.Logger:
    """Create and configure a logger with a stream handler."""
    log = logging.getLogger(name)
    log.setLevel(logging.INFO)
    if log.handlers:
        return log
    handler = logging.StreamHandler()
    formatter = logging.Formatter(fmt="%(asctime)s %(levelname)-8s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    handler.setFormatter(formatter)
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    return log


def strip_ansi(text: str) -> str:
    """Strip ANSI escape sequences from text for resilient matching."""
    return ANSI_ESCAPE_RE.sub("", text)


def normalize_whitespace(text: str) -> str:
    """Collapse multiple spaces and normalize line endings for resilient comparison."""
    # Collapse multiple spaces into one
    text = re.sub(r" +", " ", text)
    # Strip leading/trailing whitespace from each line and the whole block
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def walk(data: list[Any] | dict[str, Any]) -> list[Any] | dict[str, Any]:
    """Recursively process edges and nodes in GraphQL-like dictionary structures."""
    if isinstance(data, list):
        for i, j in enumerate(data):
            data[i] = walk(j)
    if isinstance(data, dict):
        if len(data) == 1:
            if "edges" in data:
                return walk(data["edges"])
            if "node" in data:
                tmp = deepcopy(data["node"])
                del data["node"]
                data.update(tmp)
        for key in data:
            if isinstance(data[key], (list, dict)):
                data[key] = walk(data[key])
    return data


def normalize_results(result: str) -> str:
    """Normalize openQA job result string to dashboard-compatible status."""
    mapping = {
        "passed": "passed",
        "softfailed": "passed",
        "none": "waiting",
        "timeout_exceeded": "stopped",
        "incomplete": "stopped",
        "obsoleted": "stopped",
        "parallel_failed": "stopped",
        "skipped": "stopped",
        "parallel_restarted": "stopped",
        "user_cancelled": "stopped",
        "user_restarted": "stopped",
        "failed": "failed",
    }
    return mapping.get(result, "failed")


def compare_submission_data(sub: Data, message: dict[str, Any]) -> bool:
    """Compare a Data object with a dashboard message dictionary."""
    return all(
        key not in message or getattr(sub, key.lower()) == message[key]
        for key in ("BUILD", "FLAVOR", "ARCH", "DISTRI", "VERSION")
    )


def merge_dicts(dict1: dict[Any, Any], dict2: dict[Any, Any]) -> dict[Any, Any]:
    """Merge two dictionaries, supporting older Python versions."""
    # return `dict1 | dict2` supporting Python < 3.9 which does not yet support this operator
    copy = dict1.copy()
    copy.update(dict2)
    return copy


def get_obs_filter_params(pattern: str) -> dict[str, Any]:
    """Reduce data transfer by evaluating the 'REGEX' parameter at the source via 'jsontable'.

    References:
        * https://github.com/openSUSE/MirrorCache/blob/207d61237c0597f8f4ff9d7ad12c4f9cb5d5cd1f/lib/MirrorCache/Datamodule.pm#L309
        * https://github.com/openSUSE/MirrorCache/issues/349
        * https://github.com/openSUSE/MirrorCache/pull/334

    """
    return {"REGEX": pattern, "jsontable": 1}


def unique_dicts(dicts: list[dict[Any, Any]]) -> list[dict[Any, Any]]:
    """De-duplicate a list of dictionaries while preserving order."""
    seen: set[tuple[tuple[Any, Any], ...]] = set()
    unique = []
    for d in dicts:
        # Convert dict to sorted tuple of items for hashability.
        # This assumes values are hashable (strings, numbers, etc.)
        items = tuple(sorted(d.items()))
        if items not in seen:
            seen.add(items)
            unique.append(d)
    return unique


def number_of_retries(fallback: int = 3) -> int:
    """Determine the number of retries from environment or fallback."""
    return int(os.environ.get("QEM_BOT_RETRIES", 0 if "PYTEST_VERSION" in os.environ else fallback))


def make_retry_session(
    retries: int,
    backoff_factor: float,
    status_forcelist: frozenset[int] = frozenset({413, 429, 503}),
    allowed_methods: frozenset[str] = frozenset({"DELETE", "GET", "HEAD", "OPTIONS", "PUT", "TRACE"}),
    *,
    raise_on_status: bool = True,
) -> Session:
    """Create a requests session with retry capabilities."""
    adapter = HTTPAdapter(
        max_retries=Retry(
            number_of_retries(retries),
            backoff_factor=backoff_factor,
            status_forcelist=status_forcelist,
            allowed_methods=allowed_methods,
            raise_on_status=raise_on_status,
        ),
    )
    http = Session()
    http.mount("https://", adapter)
    http.mount("http://", adapter)

    return http


retry3 = make_retry_session(3, 2)
retry5 = make_retry_session(5, 1)
retry5_dashboard = make_retry_session(
    5,
    1,
    status_forcelist=frozenset({413, 429, 500, 502, 503, 504}),
    allowed_methods=frozenset({"DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "PUT", "TRACE"}),
    raise_on_status=False,
)
retry10 = make_retry_session(10, 0.1)
retry10_gitea = make_retry_session(10, 0.1, status_forcelist=frozenset({413, 429, 503}))


CONTACT_PATTERN = re.compile(
    r"^\s*(?:[rR]esponsible(?:\s+(?:[pP]erson|[tT]eam|[mM]aintainer))?|(?:[pP]erson|[tT]eam|[mM]aintainer)):\s+(.*)",
    re.MULTILINE,
)


def extract_contact_from_description(description: str | None) -> str | None:
    """Extract contact information from job group description."""
    if not isinstance(description, str):
        return None
    match = CONTACT_PATTERN.search(description)
    return match.group(1).strip() if match else None
