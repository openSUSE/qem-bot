# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Repository URL computation for job settings.

Pure functions from a channel's repositories, published product set and architecture to
the repository URLs and product names openQA jobs read.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from http import HTTPStatus
from logging import getLogger
from typing import TYPE_CHECKING

import requests

from openqabot import config
from openqabot.types.channels import channel_kind
from openqabot.utils import retry10_gitea as retried_requests

if TYPE_CHECKING:
    from openqabot.types.channels import Repos

log = getLogger("bot.loader.repourl")

VERSION_TOKEN_REGEX = re.compile(r"\d+(?:\.\d+)*")


class _UnreadableListingError(Exception):
    """A repository listing OBS did not return, so the outcome must not be cached."""


@lru_cache(maxsize=2048)
def _listed_repo(project: str, repository: str) -> tuple[str, ...]:
    """Read the directory names of an OBS repository, raising when it fails."""
    url = f"{config.settings.obs_download_url}/{project.replace(':', ':/')}/{repository}/repo/"
    try:
        r = retried_requests.get(url, params={"jsontable": 1})
        r.raise_for_status()
        return tuple(entry["name"] for entry in r.json()["data"])
    except requests.exceptions.HTTPError as e:
        message = f"Repo ignored: Could not query repository '{repository}' of {project}: {e}"
        if e.response is not None and e.response.status_code == HTTPStatus.NOT_FOUND:
            log.info(message)
        else:
            log.warning(message)
    # Catching both because requests' JSONDecodeError might not inherit from json's
    except (json.JSONDecodeError, requests.exceptions.JSONDecodeError) as e:
        log.info("Invalid JSON document at '%s', ignoring: %s", url, e)
    except requests.exceptions.RequestException as e:
        log.warning("Product version unresolved: Could not read from '%s': %s", url, e)
    except (KeyError, TypeError) as e:
        log.debug("Unexpected repository listing at '%s': %s", url, e)
    raise _UnreadableListingError(project)


def repo_listing(project: str, repository: str) -> tuple[str, ...] | None:
    """Read the directory names of an OBS repository; None when the listing is unreadable.

    Only a readable listing is cached, so a project that OBS does not publish yet, or answers a
    transient error for, is retried instead of keeping its absence for the process lifetime.
    """
    try:
        return _listed_repo(project, repository)
    except _UnreadableListingError:
        return None


def clear_repo_listing_cache() -> None:
    """Drop the cached repository listings."""
    _listed_repo.cache_clear()


def split_repo_dir_name(name: str) -> tuple[str, str, str]:
    """Split a repository directory name such as `SLES-SAP-16.1-ppc64le` into product, version and arch."""
    name = name.rstrip("/")
    for suffix in ("-Debug", "-Source"):
        name = name.removesuffix(suffix)
    parts = name.split("-")
    version_index = next((index for index, part in enumerate(parts) if VERSION_TOKEN_REGEX.fullmatch(part)), None)
    return ("-".join(parts[:version_index]), parts[version_index], parts[-1]) if version_index else ("", "", "")


def published_products(obs_project: str, arch: str) -> frozenset[str]:
    """Return the products that an OBS project publishes for one architecture.

    An empty result also means that the listing could not be read, so callers keep their defaults.
    """
    names = repo_listing(obs_project, config.settings.obs_repo_type or "product") or ()
    return frozenset(
        product for product, _version, entry_arch in map(split_repo_dir_name, names) if product and entry_arch == arch
    )


def _own_product(repo: Repos) -> str:
    """Return the product a channel's subproject publishes, or "" for the families that name none."""
    kind = channel_kind(repo.product)
    return kind.product_of(repo.version) if kind and kind.filters_by_product else ""


def serves_product(repo: Repos, product_name: str) -> bool:
    """Return whether a channel serves the configured product.

    The published products decide it, because only they tell a subproject whose name embeds the
    version (`SL-Micro-6.1` publishes `SL-Micro`) from a foreign one (`SLES-NVIDIA` publishes
    itself). When they are unreadable, keep the conservative name comparison, so a transient OBS
    error cannot let a foreign channel into a repohash.
    """
    if published_products(f"{repo.product}:{repo.version}", repo.arch):
        return product_name in product_names_for_channel(repo, product_name)
    return product_name.startswith(_own_product(repo))


def product_names_for_channel(repo: Repos, product_repo: list[str] | str | None) -> list[str]:
    """Return the products whose repos a job reads from a channel's subproject.

    A configured `product_repo` list applies only to subprojects that publish the channel's own
    product, e.g. the `SLES` subproject serves `SLES`, `SLES-HA` and `SLES-SAP` while the
    `SLES-NVIDIA` subproject publishes only `SLES-NVIDIA`. Other channels read the product their
    subproject publishes, without a version embedded in the subproject name, e.g. `SL-Micro` for
    `SL-Micro-6.1`. The previous names stay when the listing is unreadable.
    """
    configured = [product_repo] if isinstance(product_repo, str) else list(product_repo or [])
    own = _own_product(repo)
    if not own or own in configured:
        return configured or [own]
    if not (published := published_products(f"{repo.product}:{repo.version}", repo.arch)):
        return configured or [own]
    if applicable := [product for product in configured if product in published]:
        return applicable
    if own in published:
        return [own]
    if prefix := max((product for product in published if own.startswith(f"{product}-")), key=len, default=""):
        log.debug("Channel %s publishes product %s, not %s", repo.version, prefix, own)
        return [prefix]
    log.debug("Channel %s publishes %s instead of the configured %s", repo.version, sorted(published), configured)
    return [own]


def channel_serves_product_repo(repo: Repos, product_repo: list[str] | str | None) -> bool:
    """Check whether a channel's subproject publishes one of the configured products.

    A codestream issue like `SLFO:1.3` matches the channels of every subproject of a PR, e.g. `SLES`
    and `SLES-NVIDIA`, but a job configured for `product_repo: [SLES]` must not read the
    `SLES-NVIDIA` repo and vice versa. Without a configured `product_repo` every channel serves.
    """
    configured = [product_repo] if isinstance(product_repo, str) else list(product_repo or [])
    return not configured or not set(configured).isdisjoint(product_names_for_channel(repo, product_repo))


def compute_repo_url_for_job_setting(
    base: str,
    repo: Repos,
    product_repo: list[str] | str | None,
    product_version: str | None,
) -> str:
    """Construct repository URLs for openQA job settings."""
    p_ver = product_version or repo.product_version
    repo_with_opts = repo._replace(product_version=p_ver)
    product_names = product_names_for_channel(repo, product_repo)
    return ",".join(repo_with_opts.compute_url(base, p, path="") for p in product_names)
