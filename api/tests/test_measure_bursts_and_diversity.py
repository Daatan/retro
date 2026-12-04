"""Tests for the zero-leakage offline benchmark script (measure_bursts_and_diversity.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import measure_bursts_and_diversity as bench  # noqa: E402


def test_zero_leakage_filter_drops_future_rows():
    sources = [
        {"added_at": "2026-06-01T10:00:00Z", "published_date": "2026-06-01T09:00:00Z", "stance": 0.5},
        {"added_at": "2026-06-05T10:00:00Z", "published_date": "2026-06-01T09:00:00Z", "stance": 0.8},
        {"added_at": "2026-06-01T10:00:00Z", "published_date": "2026-06-04T09:00:00Z", "stance": -0.5},
    ]
    kept = bench._filter_zero_leakage(sources, t_eval="2026-06-03T00:00:00Z", outcome_cutoff="2026-06-03T00:00:00Z")
    assert len(kept) == 1
    assert kept[0]["stance"] == 0.5


def test_synthetic_walk_forward_and_cli(capsys):
    rc = bench.main(["--synthetic", "--bootstrap-iters", "100"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "synthetic"
    assert payload["n_pools"] == 24
    wf = payload["study_b_walk_forward"]
    assert set(wf.keys()) == {
        "arm0_baseline",
        "arm1_naive_volume",
        "arm2_burst_only",
        "arm3a_d_mech",
        "arm3b_delta_i_eff",
    }
    for arm_metrics in wf.values():
        assert arm_metrics["n_scored"] == 24
        assert 0.0 <= arm_metrics["brier"] <= 1.0
        assert len(arm_metrics["brier_ci95"]) == 2
        assert arm_metrics["brier_ci95"][0] <= arm_metrics["brier_ci95"][1]
    assert payload["study_a_echo_density"]["total_semantic_hits"] > 0
    assert "passed_gate" in payload["study_c_silence_gate"]
