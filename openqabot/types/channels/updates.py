# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Maintenance update channel family: `SUSE:Updates:` channels."""

from __future__ import annotations

from .base import ChannelKind, ChannelType, Repos, body_after_prefix, register

MIN_PARTS_AFTER_PREFIX = 2
MAX_PARTS_AFTER_PREFIX = 3
DEFAULT_ARCH = "x86_64"
# Channels of the development tools build service project carry no testable product
EXCLUDED_PRODUCTS = frozenset({"SLE-Module-Development-Tools-OBS"})


def _parse_channel(channel: str, prefix: str) -> Repos | None:
    """Parse `<prefix>:<product>:<version>[:<arch>]` into its repository."""
    parts = body_after_prefix(channel, prefix).split(":")
    if not MIN_PARTS_AFTER_PREFIX <= len(parts) <= MAX_PARTS_AFTER_PREFIX:
        return None
    product, version, arch = [*parts, DEFAULT_ARCH][:MAX_PARTS_AFTER_PREFIX]
    if product in EXCLUDED_PRODUCTS:
        return None
    return Repos(product, version, arch)


def _repo_url(repo: Repos, base: str, _product_name: str | None, arch: str, path: str, project: str | None) -> str:
    """Construct the repository URL of a maintenance channel."""
    url_base = f"{base}/{project.replace(':', ':/')}" if project else base
    return f"{url_base}/SUSE_Updates_{repo.product}_{repo.version}_{arch}/{path}"


KIND = register(
    ChannelKind(
        name="UPDATES",
        channel_type=ChannelType.UPDATES,
        prefixes=("SUSE:Updates",),
        parse_body=_parse_channel,
        repo_url=_repo_url,
    )
)
