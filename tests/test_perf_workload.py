# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Tests for the deterministic offline profiling workload harness."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from types import ModuleType

TEST_SCALE = 0.1
SMOKE_SCALE = 0.001

WORKLOADS = (
    (
        "aggregate-groups",
        "7d661807df13d2edcef2571d7c5a61d97f590c2d708e848e533c40c72d0ce0cd",
        {"issues": 10, "submissions": 80},
    ),
    (
        "approver-dedup",
        "923fee8967effa9bee5f7953a3330873554bf4546e4928360d0335f4e0648f1c",
        {"jobs": 301, "returned": 151, "scenarios": 150},
    ),
    (
        "approver-sanitize",
        "0ff97e74045e7943db789fff99a614e1e045a2edbbbec7980f9e21f6f42c1cd8",
        {"chars": 288014, "texts": 12},
    ),
    (
        "gitea-parse",
        "507325f974a0a37b601027d01027eeb726ec4db06c9d7f54c242aa0178857a93",
        {"files": 200, "review_calls": 8, "reviews": 200},
    ),
    (
        "repodiff-parse",
        "dacbea6501da8fa4b09eed76dc7d342e35f3619e6a25730298030bfe1538dc19",
        {"diff": 71, "packages": 1200},
    ),
    (
        "utils-walk",
        "cb63e160a187481ca066146648cde415b0cf6ed31c85d7fd9d4be0c351b0a2f3",
        {"items": 600},
    ),
    (
        "yaml12-load",
        "85fff73b1605d61c3a1adcfa26835cea6e0788ea6db026b14dad728cb5c3ea35",
        {"documents": 4, "entries": 100},
    ),
)


def _load_perf_workload() -> ModuleType:
    path = Path(__file__).resolve().parent.parent / "scripts" / "perf_workload.py"
    spec = importlib.util.spec_from_file_location("perf_workload_under_test", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def perf_workload() -> ModuleType:
    return _load_perf_workload()


@pytest.mark.parametrize(("workload_name", "expected_digest", "expected_summary"), WORKLOADS)
def test_run_workload_is_deterministic(
    perf_workload: Any,
    workload_name: str,
    expected_digest: str,
    expected_summary: dict[str, int],
) -> None:
    first = perf_workload.run_workload(workload_name, TEST_SCALE)
    second = perf_workload.run_workload(workload_name, TEST_SCALE)
    assert first == second
    assert first["workload"] == workload_name
    assert first["digest"] == expected_digest
    assert first["summary"] == expected_summary


def test_run_workload_pins_ambient_settings(perf_workload: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = perf_workload.config.settings
    ambient = (
        ("download_base_url", "http://wrong.invalid"),
        ("download_maintenance_base_url", "http://wrong.invalid/ibs"),
        ("git_review_bot", "wrong-review-bot"),
        ("obs_group", "wrong-group"),
        ("channel_kinds", {"OPENSUSE": ("SLES",)}),
    )
    for workload_name, expected_digest, _ in WORKLOADS:
        for name, value in ambient:
            monkeypatch.setattr(settings, name, value)
        assert perf_workload.run_workload(workload_name, TEST_SCALE)["digest"] == expected_digest


def test_main_prints_json(capsys: pytest.CaptureFixture[str], perf_workload: Any) -> None:
    exit_code = perf_workload.main(["--scale", str(SMOKE_SCALE), "approver-sanitize"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 0
    assert result["workload"] == "approver-sanitize"
    assert not captured.err


def test_main_rejects_non_positive_scale(capsys: pytest.CaptureFixture[str], perf_workload: Any) -> None:
    with pytest.raises(SystemExit):
        perf_workload.main(["--scale", "0", "approver-sanitize"])
    assert "--scale must be positive" in capsys.readouterr().err
