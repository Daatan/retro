"""Credibility cutover — get_credibility_weight() sourced from the
resolution-informed shadow board instead of the legacy vault
(docs/ORACLE_VARIABLES.md §9, retro #337).

The flag ships OFF, so the first test here is the regression guard that the
default path is untouched; the rest exercise the flag-ON path.
"""

from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from forecast_api import leaderboard
from forecast_api.config import settings
from forecast_api.leaderboard import _weight_from_brier, get_credibility_weight


@pytest.fixture
def vault(monkeypatch):
    """Populate the legacy vault cache with a strongly-scored source."""
    monkeypatch.setattr(leaderboard, "_cache", {"ynet": {"skill_conservative": 10.0}})


@pytest.fixture
def shadow(monkeypatch):
    """Populate the resolution-shadow cache. Returns a setter for the global
    scoreable-resolution count so each test can sit either side of the gate."""
    board = {
        # brier 0.05 over 40 resolutions — a genuinely accurate outlet
        "sharp": {"id": "sharp", "brier_score": 0.05, "predictions": 40},
        # brier 0.55 over 40 — consistently confidently wrong
        "wrong": {"id": "wrong", "brier_score": 0.55, "predictions": 40},
        # brier 0.25 — uninformed / always hedging
        "hedger": {"id": "hedger", "brier_score": 0.25, "predictions": 40},
        # present in the vault too, so "replace, not blend" is observable
        "ynet": {"id": "ynet", "brier_score": 0.55, "predictions": 40},
    }
    monkeypatch.setattr(leaderboard, "_shadow_cache", board)
    monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", True)

    def set_total(n):
        monkeypatch.setattr(leaderboard, "_shadow_total_resolutions", n)

    set_total(settings.resolution_shadow_min_global_predictions)
    return set_total


class TestFlagOff:
    def test_default_is_off(self):
        assert settings.resolution_shadow_credibility_enabled is False

    def test_vault_path_is_untouched(self, vault):
        # 1.0 + 10.0/25.0 — the legacy transform, unchanged.
        assert get_credibility_weight("ynet") == pytest.approx(1.4)

    def test_unknown_source_is_neutral(self, vault):
        assert get_credibility_weight("never-seen") == 1.0


class TestGlobalGate:
    def test_under_the_gate_everything_is_neutral(self, shadow):
        shadow(settings.resolution_shadow_min_global_predictions - 1)
        assert get_credibility_weight("sharp") == 1.0
        assert get_credibility_weight("wrong") == 1.0

    def test_at_the_gate_scores_apply(self, shadow):
        shadow(settings.resolution_shadow_min_global_predictions)
        assert get_credibility_weight("sharp") > 1.0
        assert get_credibility_weight("wrong") < 1.0


class TestShadowWeighting:
    def test_accurate_source_is_boosted_and_wrong_source_penalised(self, shadow):
        assert get_credibility_weight("sharp") > 1.0 > get_credibility_weight("wrong")

    def test_uninformed_brier_is_exactly_neutral(self, shadow):
        """0.25 is the uninformed prior — shrinking it toward itself is a no-op,
        so a hedger lands on exactly 1.0 regardless of how much history it has."""
        assert get_credibility_weight("hedger") == pytest.approx(1.0)

    def test_source_with_no_resolution_history_is_neutral_not_vault(self, shadow, vault):
        assert get_credibility_weight("never-seen") == 1.0

    def test_vault_is_never_consulted_under_the_flag(self, shadow, vault):
        """'ynet' scores 1.4 from the vault but is a poor performer on real
        resolutions. Under the flag it must be penalised, not rescued by a
        2022 backtest — this is the 'replace, not blend' guarantee."""
        assert get_credibility_weight("ynet") < 1.0

    def test_malformed_board_row_falls_back_to_neutral(self, shadow, monkeypatch):
        monkeypatch.setattr(leaderboard, "_shadow_cache", {
            "no-brier": {"id": "no-brier", "predictions": 40},
            "no-count": {"id": "no-count", "brier_score": 0.05},
            "zero-count": {"id": "zero-count", "brier_score": 0.05, "predictions": 0},
        })
        assert get_credibility_weight("no-brier") == 1.0
        assert get_credibility_weight("no-count") == 1.0
        assert get_credibility_weight("zero-count") == 1.0


class TestWeightFromBrier:
    def test_shrinkage_protects_a_lucky_newcomer(self):
        """Two near-perfect calls must not buy the upper clamp. With prior_n=10
        the newcomer sits near neutral and earns its way out as n grows."""
        lucky = _weight_from_brier(0.01, 2)
        established = _weight_from_brier(0.01, 100)
        assert 1.0 < lucky < 1.15
        assert established > 1.3
        assert lucky < established

    def test_clamps_hold_at_both_ends(self, monkeypatch):
        monkeypatch.setattr(settings, "resolution_shadow_brier_slope", 100.0)
        assert _weight_from_brier(0.0, 10_000) == settings.resolution_shadow_weight_max
        assert _weight_from_brier(1.0, 10_000) == settings.resolution_shadow_weight_min

    def test_is_monotonic_in_accuracy(self):
        weights = [_weight_from_brier(b, 50) for b in (0.05, 0.15, 0.25, 0.35, 0.45)]
        assert weights == sorted(weights, reverse=True)


class TestLoadShadowFromDisk:
    def test_keys_the_board_list_by_source_id(self, tmp_path):
        board = tmp_path / "board.json"
        board.write_text(json.dumps([
            {"id": "bbc", "brier_score": 0.1, "predictions": 5},
            {"brier_score": 0.2, "predictions": 5},  # no id — dropped, not fatal
        ]))
        loaded = leaderboard._load_shadow_from_disk(board)
        assert set(loaded) == {"bbc"}

    def test_missing_board_is_empty_not_an_error(self, tmp_path):
        assert leaderboard._load_shadow_from_disk(tmp_path / "nope.json") == {}


class TestFallbackDefaultLogging:
    """retro#458 Phase 4: the frozen-credibility 1.0 fallback must be explicit
    in the logs, on both the legacy and shadow branches. Purely additive —
    every value assertion elsewhere in this file must stay unchanged; these
    tests only add caplog coverage of the new log event."""

    def test_legacy_branch_logs_on_unknown_source(self, vault, caplog):
        with caplog.at_level("INFO"):
            weight = get_credibility_weight("never-seen")
        assert weight == 1.0  # unchanged behavior
        assert "event=credibility_fallback_default" in caplog.text
        assert "source_id=never-seen" in caplog.text
        assert "branch=legacy" in caplog.text

    def test_legacy_branch_does_not_log_when_source_is_known(self, vault, caplog):
        with caplog.at_level("INFO"):
            weight = get_credibility_weight("ynet")
        assert weight == pytest.approx(1.4)  # unchanged behavior
        assert "event=credibility_fallback_default" not in caplog.text

    def test_shadow_branch_logs_under_the_global_gate(self, shadow, caplog):
        shadow(settings.resolution_shadow_min_global_predictions - 1)
        with caplog.at_level("INFO"):
            weight = get_credibility_weight("sharp")
        assert weight == 1.0  # unchanged behavior
        assert "event=credibility_fallback_default" in caplog.text
        assert "source_id=sharp" in caplog.text
        assert "branch=shadow" in caplog.text

    def test_shadow_branch_logs_when_source_absent_from_cache(self, shadow, caplog):
        with caplog.at_level("INFO"):
            weight = get_credibility_weight("never-seen")
        assert weight == 1.0  # unchanged behavior
        assert "event=credibility_fallback_default" in caplog.text
        assert "source_id=never-seen" in caplog.text
        assert "branch=shadow" in caplog.text

    def test_shadow_branch_logs_on_malformed_board_row(self, shadow, monkeypatch, caplog):
        monkeypatch.setattr(leaderboard, "_shadow_cache", {
            "no-brier": {"id": "no-brier", "predictions": 40},
        })
        with caplog.at_level("INFO"):
            weight = get_credibility_weight("no-brier")
        assert weight == 1.0  # unchanged behavior
        assert "event=credibility_fallback_default" in caplog.text
        assert "source_id=no-brier" in caplog.text
        assert "branch=shadow" in caplog.text

    def test_shadow_branch_does_not_log_when_score_applies(self, shadow, caplog):
        with caplog.at_level("INFO"):
            weight = get_credibility_weight("sharp")
        assert weight > 1.0  # unchanged behavior
        assert "event=credibility_fallback_default" not in caplog.text


class TestLeaderboardStalenessWarning:
    """retro#458 Phase 4: refresh_cache() should warn once per refresh when
    leaderboard.json's snapshot is older than the staleness threshold."""

    def _write_board_with_age(self, tmp_path, age_days):
        board = tmp_path / "leaderboard.json"
        board.write_text(json.dumps([{"id": "ynet", "skill_conservative": 1.0}]))
        old_time = time.time() - age_days * 86400
        os.utime(board, (old_time, old_time))
        return board

    def test_warns_when_snapshot_is_older_than_the_threshold(self, tmp_path, caplog, monkeypatch):
        monkeypatch.setattr(leaderboard, "_cache", {})
        monkeypatch.setattr(leaderboard, "_snapshot_mtime", None)
        board = self._write_board_with_age(tmp_path, leaderboard._STALE_THRESHOLD_DAYS + 5)
        with caplog.at_level("WARNING"):
            asyncio.run(leaderboard.refresh_cache(board))
        assert "event=credibility_leaderboard_stale" in caplog.text
        assert f"snapshot_date={leaderboard.leaderboard_snapshot_date()}" in caplog.text

    def test_does_not_warn_when_snapshot_is_fresh(self, tmp_path, caplog, monkeypatch):
        monkeypatch.setattr(leaderboard, "_cache", {})
        monkeypatch.setattr(leaderboard, "_snapshot_mtime", None)
        board = self._write_board_with_age(tmp_path, 1)
        with caplog.at_level("WARNING"):
            asyncio.run(leaderboard.refresh_cache(board))
        assert "event=credibility_leaderboard_stale" not in caplog.text

    def test_does_not_warn_when_the_file_is_missing(self, tmp_path, caplog, monkeypatch):
        monkeypatch.setattr(leaderboard, "_cache", {})
        monkeypatch.setattr(leaderboard, "_snapshot_mtime", None)
        with caplog.at_level("WARNING"):
            asyncio.run(leaderboard.refresh_cache(tmp_path / "nope.json"))
        assert "event=credibility_leaderboard_stale" not in caplog.text


class TestCredibilityKey:
    """retro#1263: the two boards are keyed differently, so the key follows the flag."""

    def test_flag_off_asks_the_vault_by_url_id(self, monkeypatch):
        monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", False)
        assert leaderboard.credibility_key("ynet", "ynet.co.il") == "ynet"

    def test_flag_on_asks_the_resolution_board_by_stored_name(self, monkeypatch):
        monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", True)
        assert leaderboard.credibility_key("ynet", "ynet.co.il") == "ynet.co.il"
        assert leaderboard.credibility_key("t.me", "Fixture Channel") == "Fixture Channel"


class TestLiveRowsFindTheirBoardEntry:
    """retro#1263: the resolution board is keyed by the name daatan stores for a row, which is
    the forecast's own `source_name`. Each row, run through /forecast with the real lookup,
    must get its board entry's weight. Asked by URL id, the first two rows below missed (an
    aliased domain, a Telegram channel) and fell back to 1.0."""

    BOARD = {
        "ynet.co.il": {"id": "ynet.co.il", "brier_score": 0.10, "predictions": 40},
        "Fixture Channel": {"id": "Fixture Channel", "brier_score": 0.40, "predictions": 30},
        "plain-outlet.test": {"id": "plain-outlet.test", "brier_score": 0.15, "predictions": 20},
    }
    ARTICLES = (
        ("https://www.ynet.co.il/news/article/f1263a", "ynet.co.il", "Ynet dispatch"),
        ("https://t.me/fixturechannel/1263", "Fixture Channel", "Channel post"),
        ("https://plain-outlet.test/f1263", "", "Plain outlet report"),
    )

    @staticmethod
    def _patch_pipeline(monkeypatch, asked):
        from forecast_api import forecaster
        from tm.models import ExtractionOutput, GatekeeperOutput, PredictionExtraction

        async def fake_gate(**kwargs):
            return (GatekeeperOutput(is_prediction=True, reason="fixture gate",
                                     prediction_count_estimate=1, relevance_score=1.0),
                    {"total_tokens": 0})

        async def fake_extract(**kwargs):
            return (ExtractionOutput(predictions=[PredictionExtraction(
                quote="Fixture quote.", claim="Fixture claim.", stance=0.4, certainty=0.6)]),
                {"total_tokens": 0})

        def recording_weight(key):
            asked.append(key)
            return get_credibility_weight(key)

        monkeypatch.setattr(forecaster, "check_is_prediction", fake_gate)
        monkeypatch.setattr(forecaster, "extract_predictions", fake_extract)
        monkeypatch.setattr(forecaster, "get_credibility_weight", recording_weight)
        return forecaster

    async def _run(self, monkeypatch, question):
        from forecast_api.models import ArticleInput, ForecastRequest

        asked: list[str] = []
        forecaster = self._patch_pipeline(monkeypatch, asked)
        body = "Fixture article body; the gatekeeper and extractor are stubbed. " * 4
        resp = await forecaster.run_forecast(ForecastRequest(question=question, articles=[
            ArticleInput(url=url, title=title, snippet="Fixture snippet, long enough to use.",
                         source=source, published_date="2026-12-20", text=f"{title}. {body}")
            for url, source, title in self.ARTICLES
        ]))
        return resp, asked

    async def test_flag_on_every_row_gets_its_board_weight(self, shadow, monkeypatch):
        monkeypatch.setattr(leaderboard, "_shadow_cache", dict(self.BOARD))
        resp, asked = await self._run(monkeypatch, "[F1263-on] Will the event occur?")

        by_name = {s.source_name: s for s in resp.sources}
        assert set(by_name) == set(self.BOARD)
        for name, entry in self.BOARD.items():
            want = round(_weight_from_brier(entry["brier_score"], entry["predictions"]), 3)
            assert by_name[name].credibility_weight == pytest.approx(want)
            assert by_name[name].credibility_weight != 1.0
        # Both call sites (the syndication dedupe and the row's weight) ask by the emitted name.
        assert asked and set(asked) == set(by_name)

    async def test_flag_off_keeps_the_vault_lookup_by_url_id(self, monkeypatch, vault):
        monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", False)
        resp, asked = await self._run(monkeypatch, "[F1263-off] Will the event occur?")

        weights = {s.source_name: s.credibility_weight for s in resp.sources}
        assert weights == {"ynet.co.il": pytest.approx(1.4), "Fixture Channel": 1.0, "plain-outlet.test": 1.0}
        assert set(asked) == {"ynet", "t.me", "plain-outlet.test"}


class TestShadowCacheFollowsTheFiles:
    """retro#1263: an ingest rescores the board in one gunicorn worker; the other must pick it
    up from disk instead of keeping the old board until the daily refresh."""

    @pytest.fixture
    def files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(leaderboard, "_shadow_cache", {})
        monkeypatch.setattr(leaderboard, "_shadow_total_resolutions", 0)
        monkeypatch.setattr(leaderboard, "_shadow_mtimes", None)
        board, ledger = tmp_path / "board.json", tmp_path / "feedback.jsonl"
        board.write_text(json.dumps([{"id": "a.test", "brier_score": 0.1, "predictions": 20}]))
        ledger.write_text("")
        return board, ledger

    async def test_unchanged_files_are_not_reread(self, files):
        board, ledger = files
        await leaderboard.refresh_shadow_cache(board, ledger)
        assert await leaderboard.refresh_shadow_cache_if_changed(board, ledger) is False
        assert set(leaderboard._shadow_cache) == {"a.test"}

    async def test_a_board_written_elsewhere_is_picked_up(self, files):
        board, ledger = files
        await leaderboard.refresh_shadow_cache(board, ledger)
        board.write_text(json.dumps([{"id": "b.test", "brier_score": 0.1, "predictions": 20}]))
        later = time.time() + 5
        os.utime(board, (later, later))
        assert await leaderboard.refresh_shadow_cache_if_changed(board, ledger) is True
        assert set(leaderboard._shadow_cache) == {"b.test"}

    async def test_a_worker_that_never_loaded_the_board_loads_it(self, files):
        board, ledger = files
        assert await leaderboard.refresh_shadow_cache_if_changed(board, ledger) is True
        assert set(leaderboard._shadow_cache) == {"a.test"}

    async def test_the_loop_reloads_after_a_change(self, files):
        board, ledger = files
        await leaderboard.refresh_shadow_cache(board, ledger)
        task = asyncio.create_task(leaderboard.shadow_refresh_loop(board, ledger, interval_seconds=0.01))
        try:
            board.write_text(json.dumps([{"id": "c.test", "brier_score": 0.1, "predictions": 20}]))
            later = time.time() + 5
            os.utime(board, (later, later))
            for _ in range(200):
                if "c.test" in leaderboard._shadow_cache:
                    break
                await asyncio.sleep(0.01)
        finally:
            task.cancel()
        assert set(leaderboard._shadow_cache) == {"c.test"}


class TestStartupWithTheFlagOn:
    """retro#1263: the flag-on branch of the app's startup is the first thing a switch runs."""

    def test_startup_loads_the_board_and_starts_the_watch(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        from forecast_api import main as api_main

        board, ledger = tmp_path / "board.json", tmp_path / "feedback.jsonl"
        board.write_text(json.dumps([{"id": "ynet.co.il", "brier_score": 0.1, "predictions": 40}]))
        ledger.write_text("")
        monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", True)
        monkeypatch.setattr(settings, "resolution_leaderboard_path", board)
        monkeypatch.setattr(settings, "resolution_feedback_path", ledger)
        monkeypatch.setattr(leaderboard, "_shadow_cache", {})
        monkeypatch.setattr(leaderboard, "_shadow_total_resolutions", 0)
        monkeypatch.setattr(leaderboard, "_shadow_mtimes", None)
        started: list[tuple] = []
        real_loop = api_main.shadow_refresh_loop

        def recording_loop(*args, **kwargs):
            started.append(args)
            return real_loop(*args, **kwargs)

        monkeypatch.setattr(api_main, "shadow_refresh_loop", recording_loop)
        with TestClient(api_main.app):
            assert set(leaderboard._shadow_cache) == {"ynet.co.il"}
            assert started == [(board, ledger)]
        assert leaderboard._shadow_mtimes is not None

    def test_an_unreadable_board_does_not_stop_a_worker_booting(self, tmp_path, monkeypatch, caplog):
        """gunicorn halts the service when a worker fails to boot; a half-written board must not do that."""
        from fastapi.testclient import TestClient

        from forecast_api import main as api_main

        board, ledger = tmp_path / "board.json", tmp_path / "feedback.jsonl"
        board.write_text('[{"id": "ynet.co.il", "brier_')
        ledger.write_text("")
        monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", True)
        monkeypatch.setattr(settings, "resolution_leaderboard_path", board)
        monkeypatch.setattr(settings, "resolution_feedback_path", ledger)
        monkeypatch.setattr(leaderboard, "_shadow_cache", {})
        monkeypatch.setattr(leaderboard, "_shadow_total_resolutions", 0)
        monkeypatch.setattr(leaderboard, "_shadow_mtimes", None)
        with caplog.at_level("ERROR"), TestClient(api_main.app) as client:
            assert client.get("/health").status_code == 200
            assert leaderboard.get_credibility_weight("ynet.co.il") == 1.0
        assert "Resolution-shadow refresh failed at startup" in caplog.text
        # Nothing was recorded as read, so the watch loop's first check reads the board again.
        assert leaderboard._shadow_mtimes is None
