#!/usr/bin/env python3
# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Deterministic offline CPU workloads for profiling qem-bot with fast-anything."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, cast

# Add project root to sys.path to allow imports from openqabot
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openqabot import config, yaml12
from openqabot.approver import deduplicate_jobs_by_scenario, sanitize_comment_text
from openqabot.loader import gitea
from openqabot.repodiff import RepoDiff
from openqabot.types.aggregate import Aggregate
from openqabot.types.channels import Repos
from openqabot.types.types import ProdVer
from openqabot.utils import walk

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from openqabot.types.submission import Submission


_RESULTS_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "responses"
_SHUFFLE_MULTIPLIER = 2_654_435_761
_UINT32_MASK = 0xFFFFFFFF
_DEFAULT_DOWNLOAD_BASE_URL = "http://%REPO_MIRROR_HOST%/ibs"
_DEFAULT_OBS_GROUP = "qam-openqa"
_DEFAULT_CHANNEL_KINDS = {"SLFO": ("SUSE:SLFO", "SLFO"), "OPENSUSE": ("openSUSE",)}


def _pin_settings() -> None:
    config.settings.download_maintenance_base_url = None
    config.settings.download_base_url = _DEFAULT_DOWNLOAD_BASE_URL
    config.settings.git_review_bot = None
    config.settings.obs_group = _DEFAULT_OBS_GROUP
    config.settings.channel_kinds = _DEFAULT_CHANNEL_KINDS


def _scaled(base: int, scale: float) -> int:
    return max(1, int(base * scale))


def _digest(payload: object) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _workload_approver_dedup(scale: float) -> tuple[object, dict[str, object]]:
    scenario_count = _scaled(1500, scale)
    jobs: list[dict] = []
    next_id = 1_000_000
    for index in range(scenario_count):
        for clone in range(1 + index % 3):
            jobs.append({
                "job_id": next_id,
                "name": f"scenario-{index:05d}",
                "status": "passed" if clone else "failed",
            })
            next_id += 1 + ((index * 7 + clone * 3) % 5)
    for index in range(_scaled(scenario_count // 100, scale)):
        jobs.append({"job_id": next_id, "status": "failed"})
        next_id += 1 + index % 3
    jobs.sort(key=lambda job: (int(job["job_id"]) * _SHUFFLE_MULTIPLIER) & _UINT32_MASK)
    result = deduplicate_jobs_by_scenario(jobs)
    payload = sorted(
        result,
        key=lambda job: (str(job.get("name", "")), int(job.get("job_id", -1))),
    )
    return payload, {"jobs": len(jobs), "returned": len(result), "scenarios": scenario_count}


def _workload_approver_sanitize(scale: float) -> tuple[object, dict[str, object]]:
    unit = "abc\x01\x1b[31mdef\r\n\t中文" * 120
    source = (unit * 20)[:24_000]
    text_count = _scaled(120, scale)
    texts = [source + str(index) for index in range(text_count)]
    results = [sanitize_comment_text(text) for text in texts]
    return results, {"texts": len(texts), "chars": sum(len(text) for text in texts)}


def _workload_utils_walk(scale: float) -> tuple[object, dict[str, object]]:
    item_count = _scaled(6000, scale)
    tree: dict = {
        "data": {
            "edges": [
                {
                    "node": {
                        "index": index,
                        "edges": [{"node": {"name": f"node-{index}-{child}", "value": child}} for child in range(3)],
                    },
                }
                for index in range(item_count)
            ],
        },
    }
    result = walk(tree)
    return {"result": result, "mutated": tree}, {"items": item_count}


class _StubSubmission:
    """Minimal submission shape for aggregate CPU workloads."""

    def __init__(self, index: int, channels: list[Repos]) -> None:
        self.id = 100_000 + index
        self.channels = channels


def _workload_aggregate_groups(scale: float) -> tuple[object, dict[str, object]]:
    issue_count = 10
    submission_count = _scaled(800, scale)
    issues = {f"UPDATES:ISSUES:{index}": ProdVer(f"SLES-{index}", "15-SP6") for index in range(issue_count)}
    channel_repos = [Repos(f"SLES-{index}", "15-SP6", "x86_64") for index in range(issue_count)]
    stub_submissions = [
        _StubSubmission(index, channel_repos[index % issue_count :] + channel_repos[: index % issue_count])
        for index in range(submission_count)
    ]
    submissions: list[Submission] = cast("list[Submission]", stub_submissions)
    aggregate = object.__new__(Aggregate)
    aggregate.test_issues = issues
    groups, repos = aggregate.get_test_submissions_and_repos(submissions, "x86_64")
    payload = {
        "groups": {key: sorted(sub.id for sub in subs) for key, subs in groups.items()},
        "repos": {key: sorted(values) for key, values in repos.items()},
    }
    return payload, {"issues": issue_count, "submissions": submission_count}


def _primary_xml(package_count: int, prefix: str) -> bytes:
    parts = ['<metadata xmlns="http://linux.duke.edu/metadata/common">']
    for index in range(package_count):
        arch = "x86_64" if index % 3 else "aarch64"
        parts.append(
            f'<package type="rpm"><name>{prefix}-{index % 500}-{index}</name><arch>{arch}</arch>'
            f'<version epoch="0" ver="{index % 17}.0" rel="{index % 5}"/></package>'
        )
    parts.append("</metadata>")
    return "".join(parts).encode()


class _MemoryRepoDiff(RepoDiff):
    """RepoDiff that serves generated repository metadata from memory."""

    def __init__(self, repos: dict[str, bytes]) -> None:
        super().__init__(None)
        self._repos = repos

    def load_repodata(self, url: str, *, repo_label: str) -> bytes:
        """Return generated repository metadata for the requested URL."""
        del repo_label
        return self._repos[url]


def _workload_repodiff_parse(scale: float) -> tuple[object, dict[str, object]]:
    package_count = _scaled(12_000, scale)
    ref_xml = _primary_xml(package_count, "pkg")
    build_xml = ref_xml.replace(b'ver="1.0"', b'ver="2.0"')
    repo_diff = _MemoryRepoDiff({"ref": ref_xml, "build": build_xml})
    packages_ref = repo_diff.load_packages("ref", repo_label="ref")
    packages_build = repo_diff.load_packages("build", repo_label="build")
    diff, count = RepoDiff.compute_diff_for_packages("ref", packages_ref, "build", packages_build)
    payload = {
        "diff": sorted(
            (arch, package.name, package.epoch, package.version, package.rel)
            for arch, packages in diff.items()
            for package in packages
        ),
        "count": count,
        "parsed": sum(len(packages) for packages in packages_ref.values()),
    }
    return payload, {"diff": count, "packages": package_count}


def _yaml_document(entry_count: int) -> str:
    bases = "".join(f"base{index}: &base{index} {{k: base{index}, x: {index}}}\n" for index in range(5))
    entries = "".join(
        f"entry{index}: &entry{index}\n  <<: *base{index % 5}\n  k: own{index}\n  list: [a, b, c, d, e, f]\n"
        for index in range(entry_count)
    )
    return bases + entries


def _workload_yaml12_load(scale: float) -> tuple[object, dict[str, object]]:
    document_count = _scaled(40, scale)
    entry_count = 100
    documents = [_yaml_document(entry_count) for _ in range(document_count)]
    parsed = [yaml12.load(document) for document in documents]
    return parsed, {"documents": document_count, "entries": entry_count}


class _FixtureFiles:
    """Load the public response fixtures once per workload invocation."""

    def __init__(self) -> None:
        reviews_text = (_RESULTS_DIR / "reviews-124.json").read_text(encoding="utf8")
        files_text = (_RESULTS_DIR / "files-124.json").read_text(encoding="utf8")
        self.reviews: list = json.loads(reviews_text)
        self.files: list = json.loads(files_text)


def _workload_gitea_parse(scale: float) -> tuple[object, dict[str, object]]:
    fixtures = _FixtureFiles()
    review_count = _scaled(2000, scale)
    review_calls = _scaled(80, scale)
    reviews = [fixtures.reviews[index % len(fixtures.reviews)] for index in range(review_count)]
    review_results = []
    for _ in range(review_calls):
        submission: dict = {}
        count = gitea.add_reviews(submission, reviews)
        review_results.append((
            submission["approved"],
            submission["inReviewQAM"],
            submission["inReview"],
            count,
        ))
    file_count = _scaled(2000, scale)
    file_calls = _scaled(40, scale)
    files = [fixtures.files[index % len(fixtures.files)] for index in range(file_count)]
    package_sets = []
    for _ in range(file_calls):
        submission = {"packages": []}
        gitea.add_packages_from_files(submission, {}, files, fake_data=True)
        package_sets.append(sorted(set(submission["packages"])))
    return {
        "packages": package_sets,
        "reviews": review_results,
    }, {"review_calls": review_calls, "reviews": review_count, "files": file_count}


_WORKLOADS: dict[str, Callable[[float], tuple[object, dict[str, object]]]] = {
    "aggregate-groups": _workload_aggregate_groups,
    "approver-dedup": _workload_approver_dedup,
    "approver-sanitize": _workload_approver_sanitize,
    "gitea-parse": _workload_gitea_parse,
    "repodiff-parse": _workload_repodiff_parse,
    "utils-walk": _workload_utils_walk,
    "yaml12-load": _workload_yaml12_load,
}


def run_workload(name: str, scale: float = 1.0) -> dict[str, object]:
    """Run one deterministic workload and return its digest and summary."""
    _pin_settings()
    payload, summary = _WORKLOADS[name](scale)
    return {"workload": name, "digest": _digest(payload), "summary": summary}


def main(argv: Sequence[str] | None = None) -> int:
    """Run a workload from the command line and print stable JSON output."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workload", choices=sorted(_WORKLOADS))
    parser.add_argument("--scale", type=float, default=1.0, help="Scale generated workload size")
    args = parser.parse_args(argv)
    if args.scale <= 0:
        parser.error("--scale must be positive")
    sys.stdout.write(json.dumps(run_workload(args.workload, args.scale), sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
