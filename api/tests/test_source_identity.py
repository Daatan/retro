"""retro#1263: one resolution-board source per outlet, on both sides of the board."""
from __future__ import annotations

import json
from collections import defaultdict

import pytest

from forecast_api import forecaster, leaderboard
from forecast_api.config import settings
from forecast_api.resolution_scorer import rescore_from_disk
from forecast_api.source_identity import OUTLETS, canonical_source


@pytest.mark.parametrize(("name", "board_name"), [
    ("ynetnews.com", "ynet.co.il"),
    ("Ynetnews", "ynet.co.il"),
    ("www.ynet.co.il", "ynet.co.il"),
    ("aljazeera.net", "aljazeera.com"),
    ("bbc.co.uk", "bbc.com"),
    ("BBC", "bbc.com"),
    ("uk.news.yahoo.com", "yahoo.com"),
    ("finance.yahoo.com", "yahoo.com"),
    ("edition.cnn.com", "cnn.com"),
    ("news.walla.co.il", "walla.co.il"),
    ("en.globes.co.il", "globes.co.il"),
    ("The Washington Post", "washingtonpost.com"),
    ("Reuters", "reuters.com"),
])
def test_names_of_one_outlet_share_its_board_name(name, board_name):
    assert canonical_source(name) == board_name


@pytest.mark.parametrize("name", [
    "jpost.com", "Fixture Channel", "t.me", "notyahoo.com", "ynet.co.il.example", "bbc.com.tr", "",
])
def test_other_names_are_unchanged(name):
    assert canonical_source(name) == name


def test_a_canonical_name_is_never_another_outlets_alias():
    aliases = {a for names in OUTLETS.values() for a in names}
    assert not aliases & set(OUTLETS)
    assert len(aliases) == sum(len(names) for names in OUTLETS.values())


def test_every_domain_the_vault_map_groups_is_merged_here_too():
    groups: dict[str, set[str]] = defaultdict(set)
    for domain, sid in forecaster._DOMAIN_MAP.items():
        groups[sid].add(domain)
    for sid, domains in groups.items():
        if len(domains) > 1:
            assert len({canonical_source(d) for d in domains}) == 1, (sid, domains)


def _record(pid, outcome, sources):
    return {"prediction_id": pid, "outcome": outcome, "resolved_at": "2026-12-01T00:00:00Z",
            "sources": [{"source": s, "stance": st, "evidence_class": "reporting"} for s, st in sources]}


def test_the_replay_scores_one_outlet_once_per_resolution(tmp_path):
    ledger, board = tmp_path / "feedback.jsonl", tmp_path / "board.json"
    ledger.write_text("\n".join(json.dumps(r) for r in [
        _record("p1", True, [("ynet.co.il", 0.8), ("ynetnews.com", 0.4), ("jpost.com", -0.5)]),
        _record("p2", False, [("ynetnews.com", -0.6), ("jpost.com", 0.2)]),
    ]) + "\n")
    rescore_from_disk(ledger, board)
    entries = {e["id"]: e for e in json.loads(board.read_text())}

    assert set(entries) == {"ynet.co.il", "jpost.com"}
    ynet = entries["ynet.co.il"]
    # Two resolutions, three articles: the two editions' rows on p1 are averaged into one vote.
    assert (ynet["predictions"], ynet["articles"]) == (2, 3)
    p1 = ((0.8 + 0.4) / 2 + 1) / 2
    p2 = (-0.6 + 1) / 2
    assert ynet["brier_score"] == pytest.approx(((p1 - 1) ** 2 + p2 ** 2) / 2, abs=1e-4)


def test_the_flag_on_lookup_asks_by_the_outlets_board_name(monkeypatch):
    monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", True)
    assert leaderboard.credibility_key("ynet", "ynetnews.com") == "ynet.co.il"
    assert leaderboard.credibility_key("t.me", "Fixture Channel") == "Fixture Channel"
    monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", False)
    assert leaderboard.credibility_key("ynet", "ynetnews.com") == "ynet"
