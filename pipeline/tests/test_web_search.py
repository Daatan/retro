"""Unit tests for web_search.py — no network calls, no API keys required.

Enforced, not just asserted: see the retro#708 fixture below.

Source-level tests (SQL text, OAuth scope, global declaration order) read the
file as plain text and require no dependencies beyond the stdlib.

Runtime tests (Tavily 432 flag, GDELT circuit breaker) import the module and
are skipped automatically when optional deps (httpx, google-cloud-bigquery)
are not installed in the test environment.
"""

import ast
import inspect
import logging
import re
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Locate the source file — works regardless of cwd
# ---------------------------------------------------------------------------

_SRC = (Path(__file__).parent.parent / "src" / "tm" / "web_search.py").resolve()
assert _SRC.exists(), f"web_search.py not found at {_SRC}"
_SOURCE = _SRC.read_text()


# ---------------------------------------------------------------------------
# Marker: skip if the module can't be imported (missing deps)
# ---------------------------------------------------------------------------

def _can_import() -> bool:
    try:
        import httpx  # noqa: F401
        return True
    except ImportError:
        return False


needs_deps = pytest.mark.skipif(not _can_import(), reason="httpx / pipeline deps not installed")


# ---------------------------------------------------------------------------
# retro#708 — make this file's own first line true: "no API keys required"
#
# `_secret()` reads the process env (only the env since Daatan/platform#108; before
# that it fell back to SSM, and a full local run made ~700 live lookups). A
# developer's shell can still hold real provider keys, and a resolvable
# NEWS_INDEXER_URL puts news-indexer at the head of the chain, which is why the
# Google-CSE ordering test once failed here and passed in CI. `_fresh_ws()` blanks
# every registered credential, so tests see them absent unless they set one.
# ---------------------------------------------------------------------------


def _fresh_ws():
    """Import web_search with reset globals, and with every provider credential BLANK.

    Re-importing re-runs the module's `_secret()` calls, which read the env — so on a
    machine with real credentials the module comes back with live provider keys and
    the chain under test is not the chain CI runs. That is not hypothetical: it made
    `TestGoogleCseProvider::test_runs_before_serpapi_when_configured` fail locally and
    pass in CI for months (retro#708), because news-indexer is step 0 of the chain and
    only appears when `NEWS_INDEXER_URL` resolves.

    So "reset globals" now means reset *all* of them. Every test that wants a provider
    configured already sets its key explicitly (the news-indexer tests set
    `ws.NEWS_INDEXER_URL` themselves), which is the only way a test should ever get one:
    ambient credentials are the environment leaking into the assertion. Driven off
    `ws._SECRET_GLOBALS` rather than a list here, so a provider added tomorrow is
    neutralised without anyone remembering to come back.
    """
    for key in list(sys.modules):
        if "tm.web_search" in key:
            del sys.modules[key]
    import tm.web_search as ws
    assert ws._SECRET_GLOBALS, "no _secret() calls registered — has the secret loading changed?"
    for name in ws._SECRET_GLOBALS:
        setattr(ws, name, None)
    # The machine's own hardware is ambient too: on a GCE VM, BigQuery would come up through
    # ADC with no key (platform#81). Tests that want GCE point this at a file themselves.
    ws._DMI_PRODUCT_NAME_FILE = "/nonexistent/dmi-product-name"
    return ws


# ---------------------------------------------------------------------------
# Syntax & import checks
# ---------------------------------------------------------------------------

class TestSyntax:
    def test_file_parses_as_valid_python(self):
        """Source must parse without SyntaxError."""
        ast.parse(_SOURCE, filename=str(_SRC))

    def test_global_before_use_in_search_articles(self):
        """
        Regression (PR #128): _GDELT_DOC_BROKEN_UNTIL and _GDELT_DOC_FAIL_COUNT
        were declared global inside an else-block *after* being read earlier in
        search_articles(). Python 3.12+ raises SyntaxError for that pattern.

        Verify that the global declaration for these names appears before any read
        of _GDELT_DOC_BROKEN_UNTIL within search_articles().
        """
        tree = ast.parse(_SOURCE)
        # The provider chain (and the GDELT global) now lives in _search_articles_chain;
        # search_articles is a thin wrapper that also warms the news-indexer cache.
        func = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_search_articles_chain"
        )
        func_src_lines = _SOURCE.splitlines()[func.lineno - 1 : func.end_lineno]
        func_src = "\n".join(func_src_lines)

        m_global = re.search(r"global\s+[^\n]*_GDELT_DOC_BROKEN_UNTIL", func_src)
        m_read   = re.search(r"_GDELT_DOC_BROKEN_UNTIL\s*-\s*time", func_src)
        assert m_global, "_search_articles_chain must declare _GDELT_DOC_BROKEN_UNTIL global"
        assert m_read,   "_search_articles_chain must read _GDELT_DOC_BROKEN_UNTIL"
        assert m_global.start() < m_read.start(), (
            "global declaration must appear before first read of _GDELT_DOC_BROKEN_UNTIL"
        )


# ---------------------------------------------------------------------------
# GDELT BQ SQL correctness (source-level, no import needed)
# ---------------------------------------------------------------------------

class TestGdeltBqSql:
    def _bq_function_src(self) -> str:
        tree = ast.parse(_SOURCE)
        func = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_search_gdelt_bq"
        )
        lines = _SOURCE.splitlines()[func.lineno - 1 : func.end_lineno]
        return "\n".join(lines)

    def _sql_block(self) -> str:
        """Extract only the SQL string literal from _search_gdelt_bq."""
        src = self._bq_function_src()
        # Grab everything between the triple-quoted sql = f""" ... """
        m = re.search(r'sql\s*=\s*f"""(.*?)"""', src, re.DOTALL)
        assert m, "_search_gdelt_bq must contain a sql = f\"\"\"...\"\"\" block"
        return m.group(1)

    def test_uses_gkg_partitioned_with_partition_time(self):
        """
        Regression (PRs #127-#130): only gkg_partitioned is DAY-partitioned by
        ingestion time. The legacy `gkg` table lacks _PARTITIONTIME; the `gkg_*`
        wildcard has no matching shards. Must use gkg_partitioned + _PARTITIONTIME.
        """
        sql = self._sql_block()
        assert "gkg_partitioned" in sql, "SQL must query gkg_partitioned"
        assert "_PARTITIONTIME" in sql, "SQL must use _PARTITIONTIME for partition pruning"
        assert "_PARTITIONDATE" not in sql, "SQL must NOT use _PARTITIONDATE"
        assert "gkg_*" not in sql, "SQL must NOT use wildcard gkg_*"

    def test_partition_bounds_use_timestamp(self):
        """_PARTITIONTIME bounds must use TIMESTAMP() with ISO date strings."""
        sql = self._sql_block()
        assert "TIMESTAMP(" in sql, "Partition bounds must use TIMESTAMP()"
        assert "DATE(" not in sql, "Partition bounds must not use DATE()"

    def test_uses_full_bigquery_oauth_scope(self):
        """
        Regression (PR #127): scope was bigquery.readonly — jobs.create
        requires the full bigquery scope.
        """
        tree = ast.parse(_SOURCE)
        func = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_get_bq_client"
        )
        lines = _SOURCE.splitlines()[func.lineno - 1 : func.end_lineno]
        src = "\n".join(lines)
        assert "bigquery.readonly" not in src, "Must not use read-only scope"
        assert re.search(r"auth/bigquery[\"']", src), "Must use full bigquery scope"


# ---------------------------------------------------------------------------
# Tavily 432 quota exhaustion (requires import)
# ---------------------------------------------------------------------------

@needs_deps
class TestTavily432:
    def _make_response(self, status_code: int, text: str = ""):
        resp = MagicMock()
        resp.status_code = status_code
        resp.text = text
        resp.raise_for_status.side_effect = Exception(f"HTTP {status_code}")
        return resp

    def test_432_sets_quota_exhausted_flag(self):
        """Tavily 432 (plan limit) must set _TAVILY_QUOTA_EXHAUSTED and raise."""
        ws = _fresh_ws()
        ws.TAVILY_API_KEY = "fake-key"
        ws._TAVILY_QUOTA_EXHAUSTED = False

        with patch("httpx.post", return_value=self._make_response(432)):
            with pytest.raises(RuntimeError, match="432"):
                ws._search_tavily("test query", limit=5)

        assert ws._TAVILY_QUOTA_EXHAUSTED is True

    def test_432_checked_before_generic_raise_for_status(self):
        """432 must be an explicit branch, not fall through to raise_for_status."""
        src = inspect.getsource(_fresh_ws()._search_tavily)
        assert src.index("432") < src.index("raise_for_status"), \
            "432 check must precede raise_for_status"

    def test_exhausted_flag_skips_provider_in_chain(self):
        """When _TAVILY_QUOTA_EXHAUSTED is True, search_articles must not call _search_tavily."""
        ws = _fresh_ws()
        ws._TAVILY_QUOTA_EXHAUSTED = True
        ws.TAVILY_API_KEY = "fake-key"

        called = []
        real_fn = ws._search_tavily

        def _spy(*a, **kw):
            called.append(True)
            return real_fn(*a, **kw)

        skip = RuntimeError("skip")
        with patch.multiple(ws,
            _search_tavily=_spy,
            _search_gdelt=MagicMock(side_effect=skip),
            _search_gdelt_bq=MagicMock(side_effect=skip),
            _search_serpapi_news=MagicMock(side_effect=skip),
            _search_brave_news=MagicMock(side_effect=skip),
            _search_brightdata=MagicMock(side_effect=skip),
            _search_nimbleway=MagicMock(side_effect=skip),
            _search_newsdata_io=MagicMock(side_effect=skip),
            _search_ddg_news=MagicMock(return_value=[]),
        ):
            ws.search_articles("test")

        assert not called, "_search_tavily must not be called when quota is exhausted"


# ---------------------------------------------------------------------------
# Exa provider (retro#987, requires import)
# ---------------------------------------------------------------------------

@needs_deps
class TestExa:
    def _resp(self, status_code: int, payload: dict | None = None):
        resp = MagicMock()
        resp.status_code = status_code
        resp.text = ""
        resp.json.return_value = payload or {}
        if status_code >= 400:
            resp.raise_for_status.side_effect = Exception(f"HTTP {status_code}")
        return resp

    @pytest.mark.parametrize("status", [401, 402, 403])
    def test_key_or_credit_error_sets_quota_flag(self, status):
        ws = _fresh_ws()
        ws.EXA_API_KEY = "fake-key"
        ws._EXA_QUOTA_EXHAUSTED = False
        with patch("httpx.post", return_value=self._resp(status)):
            with pytest.raises(RuntimeError, match=str(status)):
                ws._search_exa("test query", limit=5)
        assert ws._EXA_QUOTA_EXHAUSTED is True

    def test_429_is_transient_and_does_not_flag(self):
        ws = _fresh_ws()
        ws.EXA_API_KEY = "fake-key"
        ws._EXA_QUOTA_EXHAUSTED = False
        with patch("httpx.post", return_value=self._resp(429)):
            with pytest.raises(Exception, match="HTTP 429"):
                ws._search_exa("test query", limit=5)
        assert ws._EXA_QUOTA_EXHAUSTED is False

    def test_parses_results_and_request_shape(self):
        from datetime import datetime
        ws = _fresh_ws()
        ws.EXA_API_KEY = "fake-key"
        payload = {"results": [
            {"title": "Ceasefire holds", "url": "https://www.reuters.com/world/x",
             "publishedDate": "2026-10-19T08:00:00.000Z", "highlights": ["a", "b"]},
            {"title": None, "url": "https://apnews.com/y", "publishedDate": None},
            {"title": "no url"},
        ]}
        with patch("httpx.post", return_value=self._resp(200, payload)) as post:
            results = ws._search_exa(
                "Gaza ceasefire site:reuters.com", limit=25,
                date_from=datetime(2026, 10, 1),
            )
        body = post.call_args.kwargs["json"]
        assert body["category"] == "news"
        assert body["numResults"] == 10, "capped at the 10 results the base price covers"
        assert body["query"] == "Gaza ceasefire"
        assert body["includeDomains"] == ["reuters.com"]
        assert body["startPublishedDate"] == "2026-10-01T00:00:00Z"
        assert post.call_args.kwargs["headers"]["x-api-key"] == "fake-key"
        assert [r.url for r in results] == ["https://www.reuters.com/world/x", "https://apnews.com/y"]
        assert results[0].published_date == "2026-10-19"
        assert results[0].snippet == "a … b"
        assert results[1].title == ""

    def _chain_with(self, ws, winner: str):
        from tm.web_search import SearchResult
        ws.SERPAPI_API_KEY = ws.BRAVE_API_KEY = ws.EXA_API_KEY = ws.TAVILY_API_KEY = "fake"
        # Other tests persist their quota flags to disk; the re-import reloads them.
        ws._SERPAPI_QUOTA_EXHAUSTED = ws._BRAVE_QUOTA_EXHAUSTED = ws._TAVILY_QUOTA_EXHAUSTED = False
        hit = [SearchResult(title="t", url="http://x", snippet="s")]

        def mk(name):
            return MagicMock(return_value=(hit if name == winner else []))

        return patch.multiple(ws,
            _search_gdelt=mk("gdelt"),
            _search_gdelt_bq=mk("gdelt_bq"),
            _search_serpapi_news=mk("serpapi"),
            _search_brave_news=mk("brave"),
            _search_exa=mk("exa"),
            _search_tavily=mk("tavily"),
            _search_ddg_news=mk("ddg"),
        )

    def test_runs_after_brave_before_tavily(self):
        ws = _fresh_ws()
        ws._EXA_QUOTA_EXHAUSTED = False
        with self._chain_with(ws, winner="tavily"):
            ws.search_articles("test")
        chain = ws.get_last_search_provider_chain()
        assert chain.index("brave") < chain.index("exa") < chain.index("tavily")

    def test_exa_win_short_circuits_tavily(self):
        ws = _fresh_ws()
        ws._EXA_QUOTA_EXHAUSTED = False
        with self._chain_with(ws, winner="exa"):
            ws.search_articles("test")
        assert ws.get_last_search_provider() == "exa"
        assert "tavily" not in ws.get_last_search_provider_chain()

    def test_exhausted_flag_skips_provider(self):
        ws = _fresh_ws()
        ws._EXA_QUOTA_EXHAUSTED = True
        with self._chain_with(ws, winner="tavily"):
            ws.search_articles("test")
        assert "exa" not in ws.get_last_search_provider_chain()


# ---------------------------------------------------------------------------
# Trusted-sites last-resort fallback (requires import)
# ---------------------------------------------------------------------------

@needs_deps
class TestTrustedSitesFallback:
    def test_builds_batched_site_queries_and_dedups(self, monkeypatch):
        ws = _fresh_ws()
        from tm.web_search import SearchResult
        calls = []

        def fake_ddg(q, limit, date_from=None, date_to=None):
            calls.append(q)
            n = len(calls)
            # a unique result per batch + one shared URL across batches (dedup probe)
            return [SearchResult(title=f"t{n}", url=f"http://x/{n}", snippet="s"),
                    SearchResult(title="dup", url="http://dup", snippet="s")]

        monkeypatch.setattr(ws, "_search_ddg_news", fake_ddg)
        out = ws._search_trusted_sites("ceasefire talks", limit=5)

        assert all(q.startswith("ceasefire talks (") and "site:" in q and " OR " in q for q in calls)
        urls = [r.url for r in out]
        assert urls.count("http://dup") == 1, "results must be deduped across batches"
        assert len(out) <= 5

    def test_stops_early_once_limit_reached(self, monkeypatch):
        ws = _fresh_ws()
        from tm.web_search import SearchResult
        calls = []

        def fake_ddg(q, limit, date_from=None, date_to=None):
            calls.append(q)
            n = len(calls)
            return [SearchResult(title=f"{n}-{i}", url=f"http://x/{n}/{i}", snippet="s") for i in range(5)]

        monkeypatch.setattr(ws, "_search_ddg_news", fake_ddg)
        out = ws._search_trusted_sites("q", limit=5)
        assert len(calls) == 1, "first batch already met the limit → no further DDG calls"
        assert len(out) == 5

    def test_respects_max_batches(self, monkeypatch):
        ws = _fresh_ws()
        calls = {"n": 0}

        def fake_ddg(q, limit, date_from=None, date_to=None):
            calls["n"] += 1
            return []

        monkeypatch.setattr(ws, "_search_ddg_news", fake_ddg)
        out = ws._search_trusted_sites("q", limit=5)
        assert calls["n"] == ws._TRUSTED_SITES_MAX_BATCHES
        assert out == []

    def test_runs_after_ddg_before_gdelt_bq_when_all_empty(self):
        ws = _fresh_ws()
        ws.GCP_SA_KEY_JSON = "fake"  # so gdelt_bq would otherwise be tried
        from tm.web_search import SearchResult
        hit = [SearchResult(title="t", url="http://x", snippet="s")]
        bq_spy = MagicMock(return_value=hit)
        # Patch the FULL provider set empty (real keys may be loaded from secrets,
        # so an unpatched provider could actually serve and pre-empt the fallback).
        with patch.multiple(ws,
            _search_gdelt=MagicMock(return_value=[]),
            _search_serpapi_news=MagicMock(return_value=[]),
            _search_brave_news=MagicMock(return_value=[]),
            _search_tavily=MagicMock(return_value=[]),
            _search_brightdata=MagicMock(return_value=[]),
            _search_nimbleway=MagicMock(return_value=[]),
            _search_newsdata_io=MagicMock(return_value=[]),
            _search_ddg_news=MagicMock(return_value=[]),       # plain DDG empty
            _search_trusted_sites=MagicMock(return_value=hit),  # trusted serves
            _search_gdelt_bq=bq_spy,
        ):
            res = ws.search_articles("live query")
        assert res
        assert ws.get_last_search_provider() == "trusted_sites"
        assert not bq_spy.called, "trusted_sites must short-circuit before gdelt_bq"
        chain = ws.get_last_search_provider_chain()
        assert chain.index("trusted_sites") > chain.index("ddg")

    def test_skipped_when_earlier_provider_serves(self):
        ws = _fresh_ws()
        from tm.web_search import SearchResult
        hit = [SearchResult(title="t", url="http://x", snippet="s")]
        ts_spy = MagicMock(return_value=hit)
        with patch.multiple(ws,
            _search_ddg_news=MagicMock(return_value=hit),  # serves before trusted_sites
            _search_trusted_sites=ts_spy,
        ):
            ws.search_articles("q")
        assert not ts_spy.called


# ---------------------------------------------------------------------------
# Google Custom Search provider (requires import)
# ---------------------------------------------------------------------------

class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
    def raise_for_status(self):
        pass
    def json(self):
        return self._payload


# ---------------------------------------------------------------------------
# news-indexer provider (requires import)
# ---------------------------------------------------------------------------

@needs_deps
class TestNewsIndexerProvider:
    def test_inert_when_unconfigured(self, monkeypatch):
        """Both env vars absent → httpx never called, 'news_indexer' not in chain.
        This is the load-bearing guarantee: the block is a no-op until secrets
        are configured in Secrets Manager."""
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = None
        ws.NEWS_INDEXER_API_KEY = None
        called = []
        monkeypatch.setattr(ws.httpx, "get", lambda *a, **k: called.append(a) or (_ for _ in ()).throw(RuntimeError("must not be called")))
        with patch.multiple(ws,
            _search_gdelt=MagicMock(return_value=[]),
            _search_gdelt_bq=MagicMock(return_value=[]),
            _search_serpapi_news=MagicMock(return_value=[]),
            _search_brave_news=MagicMock(return_value=[]),
            _search_tavily=MagicMock(return_value=[]),
            _search_brightdata=MagicMock(return_value=[]),
            _search_nimbleway=MagicMock(return_value=[]),
            _search_newsdata_io=MagicMock(return_value=[]),
            _search_ddg_news=MagicMock(return_value=[]),
        ):
            ws.search_articles("test query")
        assert not called, "httpx.get must not be called when news-indexer is unconfigured"
        assert "news_indexer" not in ws.get_last_search_provider_chain()

    def test_runs_before_gdelt_when_configured(self, monkeypatch):
        """Configured + non-empty response → returns before GDELT; provider is 'news_indexer'."""
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        hit = [{"title": "T", "url": "http://x.com/1", "snippet": "S", "source": "x.com", "published_date": "2026-06-01"}]
        monkeypatch.setattr(ws.httpx, "get", lambda *a, **k: _FakeResp(200, hit))
        gdelt_spy = MagicMock(return_value=[])
        with patch.multiple(ws, _search_gdelt=gdelt_spy):
            res = ws.search_articles("some query")
        assert res
        assert res[0].url == "http://x.com/1"
        assert ws.get_last_search_provider() == "news_indexer"
        assert not gdelt_spy.called, "GDELT must not run when news-indexer returns hits"

    def test_falls_through_on_empty_list(self, monkeypatch):
        """Empty list response → fall through the chain (to GDELT Doc here, everything
        else empty); 'news_indexer' still appears in chain."""
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        from tm.web_search import SearchResult
        gdelt_hit = [SearchResult(title="G", url="http://g.com/1", snippet="gdelt")]
        monkeypatch.setattr(ws.httpx, "get", lambda *a, **k: _FakeResp(200, []))
        with patch.multiple(ws,
            _search_gdelt=MagicMock(return_value=gdelt_hit),
            _search_gdelt_bq=MagicMock(return_value=[]),
            _search_ddg_news=MagicMock(return_value=[]),
            _search_trusted_sites=MagicMock(return_value=[]),
        ):
            res = ws.search_articles("some query")
        assert res
        assert res[0].url == "http://g.com/1"
        assert ws.get_last_search_provider() == "gdelt"
        assert "news_indexer" in ws.get_last_search_provider_chain()

    # ── The /search contract (retro#459) ──────────────────────────────────────────────
    #
    # `SearchResult(**h)` turned news-indexer's response into a strict schema enforced by
    # TypeError, inside a bare `except Exception`. One added key upstream would take the
    # free first-in-chain provider offline for every retro caller, move the Oracul onto
    # paid SERP, and swap the local semantic index for GDELT keyword matching — with no
    # counter moving and only a WARNING line to show for it. news-indexer has already
    # widened the sibling `/context` payload twice (relevance/isPrediction, then
    # personId/outletId); daatan survived both only because Zod strips unknown keys.

    def test_documented_search_payload_shape_is_the_contract(self):
        """The five keys news-indexer's /search returns today. This test is the tripwire:
        if SearchResult's public fields change, check the other side of the wire before
        editing this set — the two repos have no shared schema to enforce it."""
        from tm.web_search import _SEARCH_RESULT_WIRE_FIELDS
        assert _SEARCH_RESULT_WIRE_FIELDS == {
            "title", "url", "snippet", "source", "published_date",
        }

    def test_unknown_key_does_not_take_the_provider_offline(self, monkeypatch, caplog):
        """The actual regression. An added upstream key must be ignored, not fatal —
        and must still be visible in the log, because it means the contract moved."""
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        hit = [{
            "title": "T", "url": "http://x.com/1", "snippet": "S",
            "source": "x.com", "published_date": "2026-06-01",
            "relevance": 0.82, "personId": "p-1",     # the next widening, whatever it is
        }]
        monkeypatch.setattr(ws.httpx, "get", lambda *a, **k: _FakeResp(200, hit))
        gdelt_spy = MagicMock(return_value=[])
        with caplog.at_level(logging.WARNING), patch.multiple(ws, _search_gdelt=gdelt_spy):
            res = ws.search_articles("some query")

        assert res and res[0].url == "http://x.com/1"
        assert ws.get_last_search_provider() == "news_indexer"
        assert not gdelt_spy.called, "an unknown key must not push us onto a paid provider"
        assert any("personId" in r.getMessage() for r in caplog.records), \
            "the widening must still be logged"

    def test_provider_drop_logs_at_error_not_warning(self, monkeypatch, caplog):
        """Losing this provider is a silent cost + quality change, so the one signal that
        exists has to be alarm-able. WARNING was not."""
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"

        def _boom(*a, **k):
            raise RuntimeError("connection reset")

        monkeypatch.setattr(ws.httpx, "get", _boom)
        with caplog.at_level(logging.DEBUG), patch.multiple(ws,
            _search_gdelt=MagicMock(return_value=[]),
            _search_gdelt_bq=MagicMock(return_value=[]),
            _search_serpapi_news=MagicMock(return_value=[]),
            _search_brave_news=MagicMock(return_value=[]),
            _search_tavily=MagicMock(return_value=[]),
            _search_brightdata=MagicMock(return_value=[]),
            _search_nimbleway=MagicMock(return_value=[]),
            _search_newsdata_io=MagicMock(return_value=[]),
            _search_ddg_news=MagicMock(return_value=[]),
        ):
            ws.search_articles("some query")

        drops = [r for r in caplog.records if "news_indexer failed" in r.getMessage()]
        assert drops, "the provider drop must be logged"
        assert all(r.levelno >= logging.ERROR for r in drops), \
            f"expected ERROR, got {[r.levelname for r in drops]}"

    def test_falls_through_on_http_error(self, monkeypatch):
        """Network/HTTP error → logged (at ERROR since retro#459), fall through to GDELT;
        no exception raised."""
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        from tm.web_search import SearchResult
        gdelt_hit = [SearchResult(title="G", url="http://g.com/1", snippet="gdelt")]
        monkeypatch.setattr(ws.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(Exception("connection refused")))
        with patch.multiple(ws,
            _search_gdelt=MagicMock(return_value=gdelt_hit),
            _search_gdelt_bq=MagicMock(return_value=[]),
            _search_ddg_news=MagicMock(return_value=[]),
            _search_trusted_sites=MagicMock(return_value=[]),
        ):
            res = ws.search_articles("some query")
        assert res
        assert ws.get_last_search_provider() == "gdelt"

    def test_passes_correct_params(self, monkeypatch):
        """Verifies URL, query param, limit, and x-api-key header are sent correctly."""
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "https://scrapper.daatan.com"
        ws.NEWS_INDEXER_API_KEY = "mykey"
        captured = {}
        def fake_get(url, *, params=None, headers=None, timeout=None):
            captured["url"] = url
            captured["params"] = params
            captured["headers"] = headers
            return _FakeResp(200, [{"title": "T", "url": "http://x.com", "snippet": "S", "source": "", "published_date": ""}])
        monkeypatch.setattr(ws.httpx, "get", fake_get)
        ws.search_articles("ukraine war", limit=5)
        assert captured["url"] == "https://scrapper.daatan.com/search"
        assert captured["params"] == {"q": "ukraine war", "limit": 5}
        assert captured["headers"].get("x-api-key") == "mykey"

    # ── Date-window post-filter (retro#559) ──────────────────────────────────────────
    #
    # news-indexer's /search accepts no date params and only holds recent articles, so a
    # caller's window was silently a no-op on this leg while every SERP leg honored it.
    # Backward-looking dated queries (resolution research, MCP search_news) got answered
    # with this week's coverage — the Brent-$100 resolution failure. The leg now
    # post-filters its hits to the requested window; zero survivors fall through to the
    # providers that can actually scope by date.

    def test_out_of_window_hits_fall_through(self, monkeypatch):
        """All ni hits outside the requested window → filtered to zero → falls through (GDELT Doc serves here)."""
        from datetime import datetime
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        from tm.web_search import SearchResult
        recent = [
            {"title": "T1", "url": "http://x.com/1", "snippet": "S", "source": "x.com", "published_date": "2026-08-19"},
            {"title": "T2", "url": "http://x.com/2", "snippet": "S", "source": "x.com", "published_date": "2026-08-18"},
        ]
        gdelt_hit = [SearchResult(title="G", url="http://g.com/1", snippet="gdelt")]
        monkeypatch.setattr(ws.httpx, "get", lambda *a, **k: _FakeResp(200, recent))
        with patch.multiple(ws,
            _search_gdelt=MagicMock(return_value=gdelt_hit),
            _search_gdelt_bq=MagicMock(return_value=[]),
            _search_ddg_news=MagicMock(return_value=[]),
            _search_trusted_sites=MagicMock(return_value=[]),
        ):
            res = ws.search_articles(
                "brent crosses 100", date_from=datetime(2026, 7, 20), date_to=datetime(2026, 7, 28),
            )
        assert res[0].url == "http://g.com/1"
        assert ws.get_last_search_provider() == "gdelt"
        assert "news_indexer" in ws.get_last_search_provider_chain()

    def test_in_window_hits_survive_and_undated_kept(self, monkeypatch):
        """Only in-window hits are returned; an undated hit keeps the benefit of the doubt."""
        from datetime import datetime
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        mixed = [
            {"title": "old", "url": "http://x.com/old", "snippet": "S", "source": "x.com", "published_date": "2026-06-01"},
            {"title": "in", "url": "http://x.com/in", "snippet": "S", "source": "x.com", "published_date": "2026-07-23"},
            {"title": "undated", "url": "http://x.com/undated", "snippet": "S", "source": "x.com", "published_date": ""},
        ]
        monkeypatch.setattr(ws.httpx, "get", lambda *a, **k: _FakeResp(200, mixed))
        gdelt_spy = MagicMock(return_value=[])
        with patch.multiple(ws, _search_gdelt=gdelt_spy):
            res = ws.search_articles(
                "q", date_from=datetime(2026, 7, 20), date_to=datetime(2026, 7, 28),
            )
        assert [r.url for r in res] == ["http://x.com/in", "http://x.com/undated"]
        assert ws.get_last_search_provider() == "news_indexer"
        assert not gdelt_spy.called

    def test_no_window_means_no_filter(self, monkeypatch):
        """Undated request → hits returned exactly as served, however old."""
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        old = [{"title": "old", "url": "http://x.com/old", "snippet": "S", "source": "x.com", "published_date": "2024-01-01"}]
        monkeypatch.setattr(ws.httpx, "get", lambda *a, **k: _FakeResp(200, old))
        res = ws.search_articles("q")
        assert [r.url for r in res] == ["http://x.com/old"]
        assert ws.get_last_search_provider() == "news_indexer"


# ---------------------------------------------------------------------------
# news-indexer cache-fill (warm /enqueue after a paid hit)
# ---------------------------------------------------------------------------

@needs_deps
class TestNewsIndexerWarm:
    """search_articles() feeds paid-provider results back into the news-indexer on-demand
    cache via POST /enqueue, so a future identical query is served locally with no SERP cost."""

    @staticmethod
    def _inline_threads(ws, monkeypatch):
        # Run the daemon-thread body synchronously so the POST is observable in-test.
        class _Inline:
            def __init__(self, target=None, **kw):
                self._t = target

            def start(self):
                if self._t:
                    self._t()

            def join(self, timeout=None):  # already ran inline
                pass

            def is_alive(self):
                return False

        monkeypatch.setattr(ws.threading, "Thread", _Inline)

    def test_warms_with_paid_provider_results(self, monkeypatch):
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        self._inline_threads(ws, monkeypatch)
        monkeypatch.setattr(ws, "get_last_search_provider", lambda: "gdelt")
        posts = []
        monkeypatch.setattr(ws.httpx, "post", lambda *a, **k: posts.append(k) or _FakeResp(200, {}))
        from tm.web_search import SearchResult
        results = [
            SearchResult(title="A", url="http://a.com/1", snippet="s"),
            SearchResult(title="B", url="http://b.com/2", snippet="s"),
        ]
        ws._warm_news_indexer(results)
        assert len(posts) == 1
        assert posts[0]["json"] == {"urls": ["http://a.com/1", "http://b.com/2"]}
        assert posts[0]["headers"]["x-api-key"] == "secret"

    def test_no_warm_when_news_indexer_served(self, monkeypatch):
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        self._inline_threads(ws, monkeypatch)
        monkeypatch.setattr(ws, "get_last_search_provider", lambda: "news_indexer")
        posts = []
        monkeypatch.setattr(ws.httpx, "post", lambda *a, **k: posts.append(1))
        from tm.web_search import SearchResult
        ws._warm_news_indexer([SearchResult(title="A", url="http://a.com/1", snippet="s")])
        assert not posts, "already-indexed results must not be re-enqueued"

    def test_inert_when_unconfigured(self, monkeypatch):
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = None
        ws.NEWS_INDEXER_API_KEY = None
        posts = []
        monkeypatch.setattr(ws.httpx, "post", lambda *a, **k: posts.append(1))
        from tm.web_search import SearchResult
        ws._warm_news_indexer([SearchResult(title="A", url="http://a.com/1", snippet="s")])
        assert not posts

    def test_post_failure_is_swallowed(self, monkeypatch):
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        self._inline_threads(ws, monkeypatch)
        monkeypatch.setattr(ws, "get_last_search_provider", lambda: "gdelt")

        def boom(*a, **k):
            raise RuntimeError("enqueue down")

        monkeypatch.setattr(ws.httpx, "post", boom)
        from tm.web_search import SearchResult
        ws._warm_news_indexer([SearchResult(title="A", url="http://a.com/1", snippet="s")])  # must not raise

    def test_non_list_results_never_break_search(self, monkeypatch):
        # A bare (non-iterable) result must not raise out of warming.
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        monkeypatch.setattr(ws, "get_last_search_provider", lambda: "gdelt")
        from tm.web_search import SearchResult
        ws._warm_news_indexer(SearchResult(title="A", url="http://a.com/1", snippet="s"))


# ---------------------------------------------------------------------------
# GDELT BigQuery fallback ordering (requires import)
# ---------------------------------------------------------------------------

@needs_deps
class TestGdeltBqFallbackOrder:
    """gdelt_bq is low-relevance (URL-slug, recency-ranked). It must run EARLY
    only for historical queries and as a LAST resort for live/recent ones, so it
    doesn't short-circuit the chain before the real news providers."""

    def _ws_with_one_result_provider(self, ws, winner: str):
        """Configure keys and patch the chain so only *winner* returns a result;
        every other provider returns []. Returns the SearchResult list it yields."""
        from tm.web_search import SearchResult
        # Test isolation: null the news-indexer provider so a resolvable secret on the dev box
        # doesn't let it intercept the live query (it runs first in the chain). Unset in CI.
        ws.NEWS_INDEXER_URL = None
        ws.NEWS_INDEXER_API_KEY = None
        ws.GCP_SA_KEY_JSON = "fake"
        ws.SERPAPI_API_KEY = "fake"
        ws._SERPAPI_QUOTA_EXHAUSTED = False
        hit = [SearchResult(title="t", url="http://x", snippet="s")]

        def mk(name):
            return MagicMock(return_value=(hit if name == winner else []))

        return patch.multiple(ws,
            _search_gdelt=mk("gdelt"),
            _search_gdelt_bq=mk("gdelt_bq"),
            _search_serpapi_news=mk("serpapi"),
            _search_tavily=mk("tavily"),
            _search_brave_news=mk("brave"),
            _search_brightdata=mk("brightdata"),
            _search_nimbleway=mk("nimbleway"),
            _search_newsdata_io=mk("newsdata"),
            _search_ddg_news=mk("ddg"),
        )

    def test_live_query_runs_gdelt_bq_after_ddg(self):
        """date_from=None (live forecast): gdelt_bq must be the absolute last
        resort — after the SERP providers AND after DDG, which returns relevant
        results (incl. Hebrew). gdelt_bq's low-relevance results must not
        short-circuit the chain before DDG."""
        ws = _fresh_ws()
        with self._ws_with_one_result_provider(ws, winner="gdelt_bq"):
            results = ws.search_articles("Israel Hamas ceasefire")
        assert results  # gdelt_bq still serves as the last resort when all else is empty
        chain = ws.get_last_search_provider_chain()
        assert ws.get_last_search_provider() == "gdelt_bq"
        assert "serpapi" in chain, "SERP providers must be attempted on a live query"
        assert "ddg" in chain, "DDG must be attempted on a live query"
        assert chain.index("gdelt_bq") > chain.index("serpapi"), \
            "gdelt_bq must come AFTER the SERP providers"
        assert chain.index("gdelt_bq") > chain.index("ddg"), \
            "gdelt_bq must come AFTER DDG (it is the absolute last resort)"

    def test_historical_query_uses_gdelt_bq_before_serp(self):
        """date_from older than the Doc window: gdelt_bq is the historical
        specialist and runs early, short-circuiting before the SERP providers."""
        from datetime import datetime, timedelta
        ws = _fresh_ws()
        old = datetime.utcnow() - timedelta(days=ws._GDELT_DOC_WINDOW_DAYS + 60)
        with self._ws_with_one_result_provider(ws, winner="gdelt_bq"):
            results = ws.search_articles("Assad regime falls", date_from=old)
        assert results
        chain = ws.get_last_search_provider_chain()
        assert ws.get_last_search_provider() == "gdelt_bq"
        assert "serpapi" not in chain, \
            "historical early gdelt_bq must short-circuit before the SERP providers"

    def test_gdelt_bq_not_tried_twice(self):
        """When the historical early path runs and returns empty, the late
        last-resort path must not call gdelt_bq again."""
        from datetime import datetime, timedelta
        ws = _fresh_ws()
        old = datetime.utcnow() - timedelta(days=ws._GDELT_DOC_WINDOW_DAYS + 60)
        # No provider returns anything → chain runs to the end.
        with self._ws_with_one_result_provider(ws, winner="__none__"):
            ws.search_articles("nothing matches", date_from=old)
        chain = ws.get_last_search_provider_chain()
        assert chain.count("gdelt_bq") == 1, "gdelt_bq must be attempted at most once"


# ---------------------------------------------------------------------------
# GDELT Doc circuit breaker (requires import)
# ---------------------------------------------------------------------------

@needs_deps
class TestGdeltBqAdcOnGce:
    """platform#81: no GCP_SA_KEY_JSON on the GCE Oracul. There BigQuery goes through ADC (the
    VM's own SA); everywhere else, the EC2 box included, behaviour is unchanged."""

    @staticmethod
    def _product(tmp_path, name: str) -> str:
        f = tmp_path / "product_name"
        f.write_text(name + "\n", encoding="utf-8")
        return str(f)

    def test_on_gce_reads_the_dmi_product_name(self, tmp_path):
        ws = _fresh_ws()
        ws._DMI_PRODUCT_NAME_FILE = self._product(tmp_path, "Google Compute Engine")
        assert ws._on_gce()
        ws._DMI_PRODUCT_NAME_FILE = self._product(tmp_path, "t4g.small")
        assert not ws._on_gce()
        ws._DMI_PRODUCT_NAME_FILE = str(tmp_path / "missing")
        assert not ws._on_gce(), "an unreadable product name must mean: not GCE"

    def test_bq_configured(self, tmp_path):
        ws = _fresh_ws()
        assert not ws.bq_configured(), "no key, not GCE: not configured (unchanged)"
        ws.GCP_SA_KEY_JSON = "{}"
        assert ws.bq_configured(), "a key: configured (unchanged)"
        ws.GCP_SA_KEY_JSON = None
        ws._DMI_PRODUCT_NAME_FILE = self._product(tmp_path, "Google Compute Engine")
        assert ws.bq_configured(), "no key on GCE: configured through ADC"

    def test_no_key_on_gce_builds_the_client_from_adc(self, tmp_path):
        ws = _fresh_ws()
        if not ws._BQ_AVAILABLE:
            pytest.skip("google-cloud-bigquery not installed")
        ws._DMI_PRODUCT_NAME_FILE = self._product(tmp_path, "Google Compute Engine")
        creds = object()
        with patch("google.auth.default", return_value=(creds, "daatan")) as adc, \
             patch.object(ws._bigquery, "Client") as client:
            got = ws._get_bq_client()
        assert got is client.return_value
        client.assert_called_once_with(credentials=creds, project="daatan")
        assert adc.call_args.kwargs["scopes"] == ["https://www.googleapis.com/auth/bigquery"]

    def test_adc_without_a_project_raises(self, tmp_path):
        ws = _fresh_ws()
        if not ws._BQ_AVAILABLE:
            pytest.skip("google-cloud-bigquery not installed")
        ws._DMI_PRODUCT_NAME_FILE = self._product(tmp_path, "Google Compute Engine")
        with patch("google.auth.default", return_value=(object(), None)), \
             patch.object(ws._bigquery, "Client") as client:
            with pytest.raises(RuntimeError, match="named no project"):
                ws._get_bq_client()
        client.assert_not_called()

    def test_a_key_wins_over_adc_on_gce(self, tmp_path):
        ws = _fresh_ws()
        if not ws._BQ_AVAILABLE:
            pytest.skip("google-cloud-bigquery not installed")
        ws._DMI_PRODUCT_NAME_FILE = self._product(tmp_path, "Google Compute Engine")
        ws.GCP_SA_KEY_JSON = '{"project_id": "from-the-key"}'
        key_creds = object()
        with patch("google.auth.default") as adc, \
             patch.object(ws._sa.Credentials, "from_service_account_info", return_value=key_creds), \
             patch.object(ws._bigquery, "Client") as client:
            ws._get_bq_client()
        adc.assert_not_called()
        client.assert_called_once_with(credentials=key_creds, project="from-the-key")

    def test_no_key_off_gce_still_raises(self):
        ws = _fresh_ws()
        if not ws._BQ_AVAILABLE:
            pytest.skip("google-cloud-bigquery not installed")
        with patch("google.auth.default") as adc:
            with pytest.raises(RuntimeError, match="not configured"):
                ws._get_bq_client()
        adc.assert_not_called()

    def _historical_chain(self, ws):
        from datetime import datetime, timedelta
        old = datetime.utcnow() - timedelta(days=ws._GDELT_DOC_WINDOW_DAYS + 60)
        with patch.multiple(ws, _search_gdelt=MagicMock(return_value=[]),
                            _search_gdelt_bq=MagicMock(return_value=[]),
                            _search_ddg_news=MagicMock(return_value=[])):
            ws.search_articles("Assad regime falls", date_from=old)
        return ws.get_last_search_provider_chain()

    def test_chain_tries_gdelt_bq_on_gce_without_a_key(self, tmp_path):
        ws = _fresh_ws()
        ws._DMI_PRODUCT_NAME_FILE = self._product(tmp_path, "Google Compute Engine")
        assert "gdelt_bq" in self._historical_chain(ws)

    def test_chain_skips_gdelt_bq_off_gce_without_a_key(self):
        ws = _fresh_ws()
        assert "gdelt_bq" not in self._historical_chain(ws)


@needs_deps
class TestGdeltDocCircuitBreaker:
    def _patched_chain(self, ws, gdelt_side_effect):
        """Context manager: patches the full provider chain, only GDELT is configurable."""
        skip = RuntimeError("skip")
        return patch.multiple(ws,
            _search_gdelt=MagicMock(side_effect=gdelt_side_effect),
            _search_gdelt_bq=MagicMock(side_effect=skip),
            _search_serpapi_news=MagicMock(side_effect=skip),
            _search_tavily=MagicMock(side_effect=skip),
            _search_brave_news=MagicMock(side_effect=skip),
            _search_brightdata=MagicMock(side_effect=skip),
            _search_nimbleway=MagicMock(side_effect=skip),
            _search_newsdata_io=MagicMock(side_effect=skip),
            _search_ddg_news=MagicMock(return_value=[]),
        )

    def test_circuit_opens_after_threshold_failures(self):
        """After _GDELT_DOC_FAIL_THRESHOLD consecutive failures circuit opens."""
        ws = _fresh_ws()
        ws._GDELT_DOC_FAIL_COUNT = 0
        ws._GDELT_DOC_BROKEN_UNTIL = 0.0
        threshold = ws._GDELT_DOC_FAIL_THRESHOLD

        call_count = [0]

        def _fail(*a, **kw):
            call_count[0] += 1
            raise ConnectionError("simulated timeout")

        with self._patched_chain(ws, _fail):
            for _ in range(threshold):
                ws.search_articles("query")

            assert ws._GDELT_DOC_BROKEN_UNTIL > time.time(), "Circuit must be open"

            before = call_count[0]
            ws.search_articles("after circuit open")
            assert call_count[0] == before, "GDELT must not be called when circuit is open"

    def test_circuit_resets_on_success(self):
        """A successful GDELT result must reset the failure counter to 0."""
        ws = _fresh_ws()
        ws._GDELT_DOC_FAIL_COUNT = 1
        ws._GDELT_DOC_BROKEN_UNTIL = 0.0

        result = [ws.SearchResult(title="t", url="http://x.com", snippet="s")]

        with self._patched_chain(ws, result):
            ws.search_articles("query")

        assert ws._GDELT_DOC_FAIL_COUNT == 0


# ---------------------------------------------------------------------------
# Quota flag TTL — a sticky flag must not be a permanent one
# ---------------------------------------------------------------------------

@needs_deps
class TestQuotaFlagTTL:
    """Regression: a quota flag, once set, was persisted and never cleared by any code
    path — so one transient 429/401 disabled a provider permanently, across restarts."""

    def _isolate_state(self, ws, tmp_path):
        ws._QUOTA_STATE_PATH = tmp_path / "quota_exhausted.json"
        ws._QUOTA_SET_AT.clear()

    def test_flag_older_than_ttl_is_cleared(self, tmp_path):
        ws = _fresh_ws()
        self._isolate_state(ws, tmp_path)
        ws._SERPAPI_QUOTA_EXHAUSTED = True
        ws._QUOTA_SET_AT["serpapi"] = time.time() - ws._QUOTA_TTL_SECONDS - 1

        ws._expire_stale_quota_flags()

        assert ws._SERPAPI_QUOTA_EXHAUSTED is False
        assert "serpapi" not in ws._QUOTA_SET_AT

    def test_fresh_flag_is_kept(self, tmp_path):
        ws = _fresh_ws()
        self._isolate_state(ws, tmp_path)
        ws._SERPAPI_QUOTA_EXHAUSTED = True
        ws._QUOTA_SET_AT["serpapi"] = time.time()

        ws._expire_stale_quota_flags()

        assert ws._SERPAPI_QUOTA_EXHAUSTED is True

    def test_persist_stamps_set_at_for_newly_set_flag(self, tmp_path):
        """Callers assign the global directly; _persist_quota_state must supply the timestamp."""
        ws = _fresh_ws()
        self._isolate_state(ws, tmp_path)
        ws._BRAVE_QUOTA_EXHAUSTED = True

        ws._persist_quota_state()

        assert ws._QUOTA_SET_AT["brave"] == pytest.approx(time.time(), abs=5)

    def test_clearing_flag_drops_its_timestamp(self, tmp_path):
        ws = _fresh_ws()
        self._isolate_state(ws, tmp_path)
        ws._BRAVE_QUOTA_EXHAUSTED = True
        ws._persist_quota_state()

        ws._BRAVE_QUOTA_EXHAUSTED = False
        ws._persist_quota_state()

        assert "brave" not in ws._QUOTA_SET_AT

    def test_legacy_bool_file_gets_a_timestamp_so_it_can_expire(self, tmp_path):
        """The pre-TTL on-disk format has no timestamp. It must still be honoured on load
        (a real exhaustion shouldn't be forgotten), but must be stamped so the TTL can
        eventually clear it — the old format could pin a provider off forever."""
        ws = _fresh_ws()
        state = tmp_path / "quota_exhausted.json"
        state.write_text('{"serpapi": true, "brave": false}')
        ws._QUOTA_STATE_PATH = state
        ws._QUOTA_SET_AT.clear()

        ws._load_quota_state()

        assert ws._SERPAPI_QUOTA_EXHAUSTED is True
        assert ws._BRAVE_QUOTA_EXHAUSTED is False
        # Stamped as first-seen now — so it survives this sweep...
        assert ws._QUOTA_SET_AT["serpapi"] == pytest.approx(time.time(), abs=5)
        ws._expire_stale_quota_flags()
        assert ws._SERPAPI_QUOTA_EXHAUSTED is True

        # ...but is cleared once it ages past the TTL, which the old format never did.
        ws._QUOTA_SET_AT["serpapi"] = time.time() - ws._QUOTA_TTL_SECONDS - 1
        ws._expire_stale_quota_flags()
        assert ws._SERPAPI_QUOTA_EXHAUSTED is False

    def test_state_survives_a_round_trip(self, tmp_path):
        ws = _fresh_ws()
        self._isolate_state(ws, tmp_path)
        ws._TAVILY_QUOTA_EXHAUSTED = True
        ws._persist_quota_state()

        ws._TAVILY_QUOTA_EXHAUSTED = False
        ws._QUOTA_SET_AT.clear()
        ws._load_quota_state()

        assert ws._TAVILY_QUOTA_EXHAUSTED is True
        assert ws._QUOTA_SET_AT["tavily"] > 0

    def test_chain_sweeps_stale_flags(self, tmp_path):
        """search_articles must run the sweep, so a stale flag can't skip a provider."""
        src = inspect.getsource(_fresh_ws()._search_articles_chain)
        assert "_expire_stale_quota_flags()" in src


# ---------------------------------------------------------------------------
# Secret loading — _secret() fails open by design, but must fail LOUDLY
# ---------------------------------------------------------------------------

class TestSecretLoadingLogsLoudly:
    @needs_deps
    def test_secret_reads_the_env_only(self, monkeypatch):
        """Daatan/platform#108: env or nothing. An unset or empty var is no key, and the name
        is registered either way, so _log_unresolved_secrets() can name it."""
        ws = _fresh_ws()
        monkeypatch.delenv("SOME_TEST_ENV_VAR", raising=False)
        assert ws._secret("SOME_TEST_ENV_VAR") is None
        assert "SOME_TEST_ENV_VAR" in ws._SECRET_GLOBALS
        monkeypatch.setenv("SOME_TEST_ENV_VAR", "")
        assert ws._secret("SOME_TEST_ENV_VAR") is None
        monkeypatch.setenv("SOME_TEST_ENV_VAR", "v")
        assert ws._secret("SOME_TEST_ENV_VAR") == "v"
        ws._SECRET_GLOBALS.discard("SOME_TEST_ENV_VAR")

    def test_no_cloud_secret_store_fallback(self):
        """The SSM fallback is gone for good (platform#108): no SSM client, no parameter path."""
        assert 'client("ssm"' not in _SOURCE and "/retro/prod/secrets" not in _SOURCE
        assert "_refresh_keys_if_stale" not in _SOURCE

    @needs_deps
    def test_log_unresolved_secrets_reports_missing_keys(self, caplog):
        """_log_unresolved_secrets() must name every unresolved provider secret in one line."""
        ws = _fresh_ws()
        ws.BRIGHTDATA_API_KEY = None
        ws.SERPAPI_API_KEY = "present"

        caplog.clear()  # _fresh_ws() import may itself have logged real unresolved-secret warnings
        with caplog.at_level("WARNING", logger="tm.web_search"):
            ws._log_unresolved_secrets()

        messages = [r.message for r in caplog.records if r.levelname == "WARNING"]
        assert any("BRIGHTDATA_API_KEY" in m for m in messages)
        assert not any("SERPAPI_API_KEY" in m for m in messages)

    @needs_deps
    def test_gcp_key_is_not_missing_on_gce(self, caplog, tmp_path):
        """On a GCE VM BigQuery runs through ADC (platform#81), so an unset GCP_SA_KEY_JSON is
        not a disabled provider there and must not log as one; elsewhere it still does."""
        ws = _fresh_ws()
        for name in ws._SECRET_GLOBALS:
            setattr(ws, name, "present")
        ws.GCP_SA_KEY_JSON = None

        caplog.clear()
        with caplog.at_level("WARNING", logger="tm.web_search"):
            ws._log_unresolved_secrets()
        assert any("secret=GCP_SA_KEY_JSON" in r.getMessage() for r in caplog.records)

        dmi = tmp_path / "product_name"
        dmi.write_text("Google Compute Engine\n")
        ws._DMI_PRODUCT_NAME_FILE = str(dmi)
        caplog.clear()
        with caplog.at_level("WARNING", logger="tm.web_search"):
            ws._log_unresolved_secrets()
        assert not any(r.levelname == "WARNING" for r in caplog.records)

    @needs_deps
    def test_unresolved_secret_emits_structured_event_per_key(self, caplog):
        """retro#890: one `event=search_secret_missing` line per missing secret, none for present ones."""
        ws = _fresh_ws()
        for name in ws._SECRET_GLOBALS:
            setattr(ws, name, "present")
        ws.BRIGHTDATA_API_KEY = None
        ws.TAVILY_API_KEY = None

        caplog.clear()
        with caplog.at_level("WARNING", logger="tm.web_search"):
            ws._log_unresolved_secrets()

        events = [r.getMessage() for r in caplog.records
                  if "event=search_secret_missing" in r.getMessage()]
        assert sorted(events) == [
            "event=search_secret_missing secret=BRIGHTDATA_API_KEY",
            "event=search_secret_missing secret=TAVILY_API_KEY",
        ]

    @needs_deps
    def test_log_unresolved_secrets_silent_when_all_present(self, caplog):
        """No warning at all once every provider secret has resolved."""
        ws = _fresh_ws()
        for name in ws._SECRET_GLOBALS:  # every one, from the registry — see retro#708
            setattr(ws, name, "present")

        caplog.clear()  # _fresh_ws() import may itself have logged real unresolved-secret warnings
        with caplog.at_level("WARNING", logger="tm.web_search"):
            ws._log_unresolved_secrets()

        assert not any(r.levelname == "WARNING" for r in caplog.records)


# ---------------------------------------------------------------------------
# retro#562 — date windows must survive to the SERP providers, and relative
# dates must be filterable
# ---------------------------------------------------------------------------

class TestGoogleTbs:
    """_google_tbs builds a cdr range for either or both bounds — a
    date_to-only window (the born-true pre-creation research leg) must not
    silently drop the restriction (retro#562)."""

    @needs_deps
    def test_date_to_only_builds_cd_max(self):
        from datetime import datetime
        ws = _fresh_ws()
        assert ws._google_tbs(None, datetime(2026, 7, 23)) == "cdr:1,cd_max:7/23/2026"

    @needs_deps
    def test_date_from_only_builds_cd_min(self):
        from datetime import datetime
        ws = _fresh_ws()
        assert ws._google_tbs(datetime(2026, 6, 1), None) == "cdr:1,cd_min:6/1/2026"

    @needs_deps
    def test_both_bounds(self):
        from datetime import datetime
        ws = _fresh_ws()
        assert ws._google_tbs(datetime(2026, 6, 1), datetime(2026, 7, 23)) == (
            "cdr:1,cd_min:6/1/2026,cd_max:7/23/2026"
        )

    @needs_deps
    def test_no_bounds_is_none(self):
        ws = _fresh_ws()
        assert ws._google_tbs(None, None) is None


class TestRelativeDates:
    """SerpAPI returns '1 day ago'-style dates; _filter_by_date's
    %Y-%m-%d parse treated them as unparseable (kept), making the post-filter
    inert on exactly the legs that needed it (retro#562). Fixtures use a
    frozen `now` so they don't decay."""

    @staticmethod
    def _now():
        from datetime import datetime
        return datetime(2026, 8, 20, 12, 0, 0)

    @needs_deps
    def test_absolutizes_days_weeks_months(self):
        ws = _fresh_ws()
        now = self._now()
        assert ws._absolutize_relative_date("1 day ago", now=now) == "2026-08-19"
        assert ws._absolutize_relative_date("3 weeks ago", now=now) == "2026-07-30"
        assert ws._absolutize_relative_date("2 months ago", now=now) == "2026-06-21"
        assert ws._absolutize_relative_date("5 hours ago", now=now) == "2026-08-20"

    @needs_deps
    def test_passes_through_absolute_and_unknown(self):
        ws = _fresh_ws()
        now = TestRelativeDates._now()
        assert ws._absolutize_relative_date("2026-07-22", now=now) == "2026-07-22"
        assert ws._absolutize_relative_date("Jul 22, 2026", now=now) == "Jul 22, 2026"
        assert ws._absolutize_relative_date("", now=now) == ""

    @needs_deps
    def test_brave_results_carry_an_absolute_date(self, monkeypatch):
        """/search hands the date on as is, and daatan refuses "15 hours ago" as undated (retro#1308)."""
        ws = _fresh_ws()
        monkeypatch.setattr(ws, "datetime", _FrozenDatetime)
        ws.BRAVE_API_KEY = "fake"
        ages = ["15 hours ago", "2 days ago", "October 2, 2026", None]
        items = [{"title": "t", "url": f"https://example.com/{i}", "age": a} for i, a in enumerate(ages)]
        response = MagicMock(status_code=200, json=lambda: {"results": items})
        monkeypatch.setattr(ws.httpx, "get", lambda *a, **k: response)

        dates = [r.published_date for r in ws._search_brave_news("q", 10)]

        assert dates == ["2026-08-20", "2026-08-18", "October 2, 2026", None]

    @needs_deps
    def test_filter_by_date_drops_fresh_relative_results_from_historical_window(self, monkeypatch):
        """The live repro: a strictly historical window (date_to only) answered
        with results dated '1 day ago' must filter them out, not keep them."""
        ws = _fresh_ws()
        monkeypatch.setattr(ws, "datetime", _FrozenDatetime)
        results = [
            ws.SearchResult(title="fresh", url="https://a", snippet="", source="a",
                            published_date="1 day ago"),
            ws.SearchResult(title="historical", url="https://b", snippet="", source="b",
                            published_date="2026-07-20"),
            ws.SearchResult(title="undated", url="https://c", snippet="", source="c",
                            published_date=""),
        ]
        out = ws._filter_by_date(results, None, _FrozenDatetime(2026, 7, 23))
        titles = [r.title for r in out]
        assert "fresh" not in titles       # 2026-08-19 > 2026-07-23 → dropped
        assert "historical" in titles
        assert "undated" in titles         # benefit of the doubt preserved


from datetime import datetime as _real_datetime


class _FrozenDatetime(_real_datetime):
    """datetime whose now() is pinned — keeps relative-date fixtures from decaying."""
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 8, 20, 12, 0, 0)


class TestNewsIndexerTopUp:
    """`min_results` (retro#822): when news-indexer serves fewer hits than the caller's floor,
    the paid legs run too and their *new* URLs are appended — index hits first, dedup by URL,
    capped at `limit`. Default 0 keeps first-non-empty-provider-wins."""

    _HITS = [
        {"title": "N1", "url": "http://ni.com/1", "snippet": "s", "source": "ni.com", "published_date": "2026-09-12"},
        {"title": "N2", "url": "http://ni.com/2", "snippet": "s", "source": "ni.com", "published_date": "2026-09-12"},
    ]

    @staticmethod
    def _ws_with_index_and_serpapi(monkeypatch, index_hits):
        ws = _fresh_ws()
        ws.NEWS_INDEXER_URL = "http://ni.local"
        ws.NEWS_INDEXER_API_KEY = "secret"
        ws.SERPAPI_API_KEY = "s"
        ws._SERPAPI_QUOTA_EXHAUSTED = False
        monkeypatch.setattr(ws.httpx, "get", lambda *a, **k: _FakeResp(200, index_hits))
        return ws

    @staticmethod
    def _serp(ws, *urls):
        return [ws.SearchResult(title=u, url=u, snippet="s") for u in urls]

    def test_default_min_results_keeps_short_circuit(self, monkeypatch):
        ws = self._ws_with_index_and_serpapi(monkeypatch, self._HITS)
        serp_spy = MagicMock(return_value=self._serp(ws, "http://paid.com/1"))
        with patch.multiple(ws, _search_gdelt=MagicMock(return_value=[]),
                            _search_gdelt_bq=MagicMock(return_value=[]),
                            _search_serpapi_news=serp_spy):
            res = ws.search_articles("brent crude", limit=10)
        assert [r.url for r in res] == ["http://ni.com/1", "http://ni.com/2"]
        assert not serp_spy.called
        assert ws.get_last_search_provider() == "news_indexer"

    def test_thin_index_is_topped_up_from_paid(self, monkeypatch):
        ws = self._ws_with_index_and_serpapi(monkeypatch, self._HITS)
        TestNewsIndexerWarm._inline_threads(ws, monkeypatch)
        posts = []
        monkeypatch.setattr(ws.httpx, "post", lambda *a, **k: posts.append(k) or _FakeResp(200, {}))
        serp_spy = MagicMock(return_value=self._serp(
            ws, "http://ni.com/2", "http://paid.com/1", "http://paid.com/2", "http://paid.com/3"))
        with patch.multiple(ws, _search_gdelt=MagicMock(return_value=[]),
                            _search_gdelt_bq=MagicMock(return_value=[]),
                            _search_serpapi_news=serp_spy):
            res = ws.search_articles("brent crude", limit=4, min_results=5)
        # index first, duplicate dropped, capped at limit
        assert [r.url for r in res] == ["http://ni.com/1", "http://ni.com/2", "http://paid.com/1", "http://paid.com/2"]
        assert serp_spy.call_count == 1
        assert ws.get_last_search_provider() == "news_indexer+serpapi"
        chain = ws.get_last_search_provider_chain()
        assert chain[0] == "news_indexer" and "serpapi" in chain and chain.count("news_indexer") == 1
        # only the top-up slice is warmed — the base is already indexed
        assert len(posts) == 1
        assert posts[0]["json"] == {"urls": ["http://paid.com/1", "http://paid.com/2"]}

    def test_index_meeting_floor_skips_paid(self, monkeypatch):
        ws = self._ws_with_index_and_serpapi(monkeypatch, self._HITS)
        serp_spy = MagicMock(return_value=self._serp(ws, "http://paid.com/1"))
        with patch.multiple(ws, _search_gdelt=MagicMock(return_value=[]),
                            _search_gdelt_bq=MagicMock(return_value=[]),
                            _search_serpapi_news=serp_spy):
            res = ws.search_articles("brent crude", limit=10, min_results=2)
        assert len(res) == 2
        assert not serp_spy.called
        assert ws.get_last_search_provider() == "news_indexer"

    def test_empty_index_runs_chain_once(self, monkeypatch):
        """0 index hits already fall through to paid in the first pass — no second pass,
        and the provider is the plain paid name, not a combined one."""
        ws = self._ws_with_index_and_serpapi(monkeypatch, [])
        serp_spy = MagicMock(return_value=self._serp(ws, "http://paid.com/1"))
        with patch.multiple(ws, _search_gdelt=MagicMock(return_value=[]),
                            _search_gdelt_bq=MagicMock(return_value=[]),
                            _search_serpapi_news=serp_spy):
            res = ws.search_articles("brent crude", limit=10, min_results=5)
        assert [r.url for r in res] == ["http://paid.com/1"]
        assert serp_spy.call_count == 1
        assert ws.get_last_search_provider() == "serpapi"

    def test_paid_adds_nothing_new_keeps_index_provider(self, monkeypatch):
        ws = self._ws_with_index_and_serpapi(monkeypatch, self._HITS)
        TestNewsIndexerWarm._inline_threads(ws, monkeypatch)
        posts = []
        monkeypatch.setattr(ws.httpx, "post", lambda *a, **k: posts.append(1))
        serp_spy = MagicMock(return_value=self._serp(ws, "http://ni.com/1", "http://ni.com/2"))
        with patch.multiple(ws, _search_gdelt=MagicMock(return_value=[]),
                            _search_gdelt_bq=MagicMock(return_value=[]),
                            _search_serpapi_news=serp_spy):
            res = ws.search_articles("brent crude", limit=10, min_results=5)
        assert [r.url for r in res] == ["http://ni.com/1", "http://ni.com/2"]
        assert serp_spy.called
        assert ws.get_last_search_provider() == "news_indexer"
        assert "serpapi" in ws.get_last_search_provider_chain()
        assert not posts

    def test_search_capturing_passes_min_results(self, monkeypatch):
        ws = self._ws_with_index_and_serpapi(monkeypatch, self._HITS)
        serp_spy = MagicMock(return_value=self._serp(ws, "http://paid.com/1"))
        with patch.multiple(ws, _search_gdelt=MagicMock(return_value=[]),
                            _search_gdelt_bq=MagicMock(return_value=[]),
                            _search_serpapi_news=serp_spy):
            res, provider, chain = ws.search_capturing("brent crude", 10, None, None, min_results=5)
        assert len(res) == 3
        assert provider == "news_indexer+serpapi"
        assert "serpapi" in chain

    # ── retro#824: time budget + clamp ─────────────────────────────────────────

    def test_min_results_above_limit_is_clamped(self, monkeypatch):
        """Floor > limit would run the paid pass on every call and slice it all away."""
        ws = self._ws_with_index_and_serpapi(monkeypatch, self._HITS)
        serp_spy = MagicMock(return_value=self._serp(ws, "http://paid.com/1"))
        with patch.multiple(ws, _search_gdelt=MagicMock(return_value=[]),
                            _search_gdelt_bq=MagicMock(return_value=[]),
                            _search_serpapi_news=serp_spy):
            res = ws.search_articles("brent crude", limit=2, min_results=20)
        assert len(res) == 2
        assert not serp_spy.called
        assert ws.get_last_search_provider() == "news_indexer"

    def test_slow_paid_pass_returns_index_hits_within_budget(self, monkeypatch):
        """The paid pass overruns `_TOPUP_BUDGET_S`: index hits come back alone, provider
        stays `news_indexer`, the chain records the timeout, nothing is warmed, and the
        abandoned worker stops at the deadline instead of walking the rest of the chain."""
        import threading
        ws = self._ws_with_index_and_serpapi(monkeypatch, self._HITS)
        ws._TOPUP_BUDGET_S = 0.05
        posts = []
        monkeypatch.setattr(ws.httpx, "post", lambda *a, **k: posts.append(1))
        finished = threading.Event()

        def slow_serp(*a, **k):
            time.sleep(0.3)
            finished.set()
            return []  # empty, so the straggler walks on and meets the deadline check

        ddg_spy = MagicMock(return_value=[])
        with patch.multiple(ws, _search_gdelt=MagicMock(return_value=[]),
                            _search_gdelt_bq=MagicMock(return_value=[]),
                            _search_serpapi_news=slow_serp,
                            _search_ddg_news=ddg_spy,
                            _search_trusted_sites=MagicMock(return_value=[])):
            t0 = time.monotonic()
            res = ws.search_articles("brent crude", limit=10, min_results=5)
            elapsed = time.monotonic() - t0
            assert finished.wait(2), "straggler never finished"
            time.sleep(0.05)  # let it run past the deadline check that follows serpapi
        assert elapsed < 0.25
        assert [r.url for r in res] == ["http://ni.com/1", "http://ni.com/2"]
        assert ws.get_last_search_provider() == "news_indexer"
        assert ws.get_last_search_provider_chain() == ["news_indexer", "topup_timeout"]
        assert not posts
        assert not ddg_spy.called

    def test_chain_deadline_skips_every_leg(self, monkeypatch):
        ws = _fresh_ws()
        ws.SERPAPI_API_KEY = "s"
        ws._SERPAPI_QUOTA_EXHAUSTED = False
        gdelt_spy = MagicMock(return_value=self._serp(ws, "http://gdelt.com/1"))
        serp_spy = MagicMock(return_value=self._serp(ws, "http://paid.com/1"))
        ddg_spy = MagicMock(return_value=self._serp(ws, "http://ddg.com/1"))
        with patch.multiple(ws, _search_gdelt=gdelt_spy, _search_serpapi_news=serp_spy,
                            _search_ddg_news=ddg_spy):
            res = ws._search_articles_chain(
                "brent crude", 10, skip_news_indexer=True, deadline=time.monotonic() - 1,
            )
        assert res == []
        assert not gdelt_spy.called and not serp_spy.called and not ddg_spy.called
        assert ws.get_last_search_provider() == "none"
        assert ws.get_last_search_provider_chain() == []

    def test_topup_pass_skips_gdelt(self, monkeypatch):
        """retro#826: the paid-only second pass never runs GDELT Doc — it eats ~7 s of the
        budget and has served nothing on the /search path."""
        ws = self._ws_with_index_and_serpapi(monkeypatch, self._HITS)
        TestNewsIndexerWarm._inline_threads(ws, monkeypatch)
        monkeypatch.setattr(ws.httpx, "post", lambda *a, **k: _FakeResp(200, {}))
        gdelt_spy = MagicMock(return_value=self._serp(ws, "http://gdelt.com/1"))
        serp_spy = MagicMock(return_value=self._serp(ws, "http://paid.com/1"))
        with patch.multiple(ws, _search_gdelt=gdelt_spy,
                            _search_gdelt_bq=MagicMock(return_value=[]),
                            _search_serpapi_news=serp_spy):
            res = ws.search_articles("brent crude", limit=10, min_results=5)
        assert [r.url for r in res][-1] == "http://paid.com/1"
        assert not gdelt_spy.called
        assert ws.get_last_search_provider() == "news_indexer+serpapi"
        assert ws.get_last_search_provider_chain() == ["news_indexer", "serpapi"]

    def test_first_pass_still_runs_gdelt(self, monkeypatch):
        """The first pass still reaches GDELT Doc — now at the tail, after DDG/trusted_sites."""
        ws = self._ws_with_index_and_serpapi(monkeypatch, [])
        gdelt_spy = MagicMock(return_value=self._serp(ws, "http://gdelt.com/1"))
        with patch.multiple(ws, _search_gdelt=gdelt_spy, _search_serpapi_news=MagicMock(return_value=[]),
                            _search_ddg_news=MagicMock(return_value=[]),
                            _search_trusted_sites=MagicMock(return_value=[])):
            res = ws.search_articles("brent crude", limit=10, min_results=5)
        assert [r.url for r in res] == ["http://gdelt.com/1"]
        assert ws.get_last_search_provider() == "gdelt"

    def test_no_deadline_leaves_chain_unchanged(self, monkeypatch):
        ws = _fresh_ws()
        ws.SERPAPI_API_KEY = "s"
        ws._SERPAPI_QUOTA_EXHAUSTED = False
        serp_spy = MagicMock(return_value=self._serp(ws, "http://paid.com/1"))
        with patch.multiple(ws, _search_gdelt=MagicMock(return_value=[]), _search_serpapi_news=serp_spy):
            res = ws._search_articles_chain("brent crude", 10, skip_news_indexer=True)
        assert [r.url for r in res] == ["http://paid.com/1"]
        assert ws.get_last_search_provider_chain() == ["serpapi"]

    def test_gdelt_doc_runs_after_trusted_sites_before_bq(self, monkeypatch):
        """retro#990: GDELT Doc sits at the tail — after every keyed leg, DDG and
        trusted_sites — and still ahead of the live-query gdelt_bq last resort."""
        ws = _fresh_ws()
        ws.SERPAPI_API_KEY = "s"
        ws._SERPAPI_QUOTA_EXHAUSTED = False
        ws.GCP_SA_KEY_JSON = "{}"
        ws._GDELT_DOC_BROKEN_UNTIL = 0.0
        ws._GDELT_COOLDOWN_UNTIL = 0.0
        with patch.multiple(ws, _search_serpapi_news=MagicMock(return_value=[]),
                            _search_ddg_news=MagicMock(return_value=[]),
                            _search_trusted_sites=MagicMock(return_value=[]),
                            _search_gdelt=MagicMock(return_value=[]),
                            _search_gdelt_bq=MagicMock(return_value=[])):
            ws._search_articles_chain("brent crude", 10, skip_news_indexer=True)
        assert ws.get_last_search_provider_chain() == [
            "serpapi", "ddg", "trusted_sites", "gdelt", "gdelt_bq",
        ]

    def test_keyed_leg_short_circuits_before_gdelt_doc(self, monkeypatch):
        ws = _fresh_ws()
        ws.SERPAPI_API_KEY = "s"
        ws._SERPAPI_QUOTA_EXHAUSTED = False
        gdelt_spy = MagicMock(return_value=self._serp(ws, "http://gdelt.com/1"))
        with patch.multiple(ws, _search_gdelt=gdelt_spy,
                            _search_serpapi_news=MagicMock(return_value=self._serp(ws, "http://paid.com/1"))):
            res = ws._search_articles_chain("brent crude", 10, skip_news_indexer=True)
        assert [r.url for r in res] == ["http://paid.com/1"]
        assert not gdelt_spy.called


# ---------------------------------------------------------------------------
# Provider chain pin (retro#1117): order, first-non-empty-wins, fallback on a
# failure, key / quota gating and the deadline, for every leg after the
# news-indexer. Written against the hand-unrolled chain and kept unchanged when
# the uniform legs moved into `_CHAIN_LEGS`, so it is the proof the move changed
# nothing on the request path.
# ---------------------------------------------------------------------------

# (chain name, key global, quota-flag global, search function), in chain order.
_PIN_KEYED_LEGS = [
    ("serpapi", "SERPAPI_API_KEY", "_SERPAPI_QUOTA_EXHAUSTED", "_search_serpapi_news"),
    ("brave", "BRAVE_API_KEY", "_BRAVE_QUOTA_EXHAUSTED", "_search_brave_news"),
    ("exa", "EXA_API_KEY", "_EXA_QUOTA_EXHAUSTED", "_search_exa"),
    ("tavily", "TAVILY_API_KEY", "_TAVILY_QUOTA_EXHAUSTED", "_search_tavily"),
    ("newsdata", "NEWSDATA_API_KEY", "_NEWSDATA_QUOTA_EXHAUSTED", "_search_newsdata_io"),
    ("brightdata", "BRIGHTDATA_API_KEY", "_BRIGHTDATA_QUOTA_EXHAUSTED", "_search_brightdata"),
    ("nimbleway", "NIMBLEWAY_API_KEY", "_NIMBLEWAY_QUOTA_EXHAUSTED", "_search_nimbleway"),
]
_PIN_LEG_FUNCS = {name: fn for name, _key, _flag, fn in _PIN_KEYED_LEGS}
_PIN_LEG_FUNCS |= {
    "ddg": "_search_ddg_news",
    "trusted_sites": "_search_trusted_sites",
    "gdelt": "_search_gdelt",
    "gdelt_bq": "_search_gdelt_bq",
}
_PIN_ORDER = list(_PIN_LEG_FUNCS)
_PIN_LEG_LINE = re.compile(r"(\w+) (empty|failed) \d+ms: (.*)")


@needs_deps
class TestProviderChainPinned:
    Q = "brent crude"
    LIMIT = 7

    def _arm(self, ws, monkeypatch, outcomes=None):
        """Every leg configured and reachable. Each search function appends
        (leg, args, kwargs) to ONE shared list, so the order is recorded by the test,
        not read back from the chain's own bookkeeping. *outcomes* maps a leg to what
        it does: a list is returned, an exception raised, a callable called. Default: []."""
        outcomes = outcomes or {}
        ws.NEWS_INDEXER_URL = ws.NEWS_INDEXER_API_KEY = None
        for _name, key, flag, _fn in _PIN_KEYED_LEGS:
            setattr(ws, key, "k")
            setattr(ws, flag, False)
        ws._QUOTA_SET_AT.clear()  # no persisted timestamp may revive or expire a flag
        ws.GCP_SA_KEY_JSON = "{}"
        ws._GDELT_DOC_FAIL_COUNT = 0
        ws._GDELT_DOC_BROKEN_UNTIL = 0.0
        ws._GDELT_COOLDOWN_UNTIL = 0.0
        calls: list = []

        def make(name):
            def fake(*args, **kwargs):
                calls.append((name, args, kwargs))
                out = outcomes.get(name, [])
                if isinstance(out, BaseException):
                    raise out
                return out() if callable(out) else out
            return fake

        for name, fn in _PIN_LEG_FUNCS.items():
            monkeypatch.setattr(ws, fn, make(name))
        return calls

    @staticmethod
    def _leg_lines(caplog, kind):
        out = []
        for r in caplog.records:
            m = _PIN_LEG_LINE.fullmatch(r.getMessage())
            if m and m.group(2) == kind:
                out.append((m.group(1), r.levelno, m.group(3)))
        return out

    def test_all_empty_walks_every_leg_once_in_order(self, monkeypatch, caplog):
        from datetime import datetime, timedelta
        ws = _fresh_ws()
        calls = self._arm(ws, monkeypatch)
        # Inside the Doc API window, so gdelt_bq is the live-query last resort, not the early leg.
        date_to = datetime.utcnow()
        date_from = date_to - timedelta(days=5)
        with caplog.at_level(logging.DEBUG, logger="tm.web_search"):
            res = ws._search_articles_chain(self.Q, self.LIMIT, date_from=date_from, date_to=date_to)
        assert res == []
        assert calls == [(n, (self.Q, self.LIMIT, date_from, date_to), {}) for n in _PIN_ORDER]
        assert ws.get_last_search_provider_chain() == _PIN_ORDER
        assert ws.get_last_search_provider() == "none"
        assert self._leg_lines(caplog, "empty") == [(n, logging.DEBUG, self.Q) for n in _PIN_ORDER]
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [
            f"All search providers exhausted — no articles found for: {self.Q}",
        ]

    @pytest.mark.parametrize("winner", _PIN_ORDER)
    def test_first_non_empty_leg_wins(self, winner, monkeypatch):
        ws = _fresh_ws()
        hit = [ws.SearchResult(title="t", url=f"http://{winner}/1", snippet="s")]
        calls = self._arm(ws, monkeypatch, {winner: hit})
        res = ws._search_articles_chain(self.Q, self.LIMIT)
        upto = _PIN_ORDER[: _PIN_ORDER.index(winner) + 1]
        assert res == hit
        assert [c[0] for c in calls] == upto
        assert ws.get_last_search_provider() == winner
        assert ws.get_last_search_provider_chain() == upto

    @pytest.mark.parametrize("failing", _PIN_ORDER[:-1])
    def test_a_failing_leg_logs_a_warning_and_the_next_leg_runs(self, failing, monkeypatch, caplog):
        ws = _fresh_ws()
        nxt = _PIN_ORDER[_PIN_ORDER.index(failing) + 1]
        hit = [ws.SearchResult(title="t", url="http://next/1", snippet="s")]
        calls = self._arm(ws, monkeypatch, {failing: RuntimeError(f"boom-{failing}"), nxt: hit})
        with caplog.at_level(logging.DEBUG, logger="tm.web_search"):
            res = ws._search_articles_chain(self.Q, self.LIMIT)
        upto = _PIN_ORDER[: _PIN_ORDER.index(nxt) + 1]
        assert res == hit
        assert [c[0] for c in calls] == upto
        assert ws.get_last_search_provider() == nxt
        assert ws.get_last_search_provider_chain() == upto
        assert self._leg_lines(caplog, "failed") == [(failing, logging.WARNING, f"boom-{failing}")]

    def test_every_leg_failing_still_walks_the_whole_chain(self, monkeypatch, caplog):
        ws = _fresh_ws()
        calls = self._arm(ws, monkeypatch, {n: RuntimeError(f"boom-{n}") for n in _PIN_ORDER})
        with caplog.at_level(logging.DEBUG, logger="tm.web_search"):
            res = ws._search_articles_chain(self.Q, self.LIMIT)
        assert res == []
        assert [c[0] for c in calls] == _PIN_ORDER
        assert ws.get_last_search_provider() == "none"
        assert self._leg_lines(caplog, "failed") == [(n, logging.WARNING, f"boom-{n}") for n in _PIN_ORDER]

    @pytest.mark.parametrize("how", ["key_none", "key_empty", "quota_flag"])
    @pytest.mark.parametrize("leg", _PIN_KEYED_LEGS, ids=[leg[0] for leg in _PIN_KEYED_LEGS])
    def test_a_keyed_leg_without_key_or_with_quota_flag_is_left_out(self, leg, how, monkeypatch):
        name, key, flag, _fn = leg
        ws = _fresh_ws()
        calls = self._arm(ws, monkeypatch)
        if how == "quota_flag":
            setattr(ws, flag, True)
        else:
            setattr(ws, key, None if how == "key_none" else "")
        ws._search_articles_chain(self.Q, self.LIMIT)
        expected = [n for n in _PIN_ORDER if n != name]
        assert [c[0] for c in calls] == expected
        assert ws.get_last_search_provider_chain() == expected

    @pytest.mark.parametrize("n_unkeyed", range(len(_PIN_KEYED_LEGS) + 1))
    def test_the_first_enabled_leg_notices_a_passed_deadline(self, n_unkeyed, monkeypatch, caplog):
        """The key/quota gate runs before the deadline check, so a leg that is off never
        names the deadline; the first enabled one does, and the chain returns [] there."""
        ws = _fresh_ws()
        calls = self._arm(ws, monkeypatch)
        for _name, key, _flag, _fn in _PIN_KEYED_LEGS[:n_unkeyed]:
            setattr(ws, key, None)
        with caplog.at_level(logging.INFO, logger="tm.web_search"):
            res = ws._search_articles_chain(self.Q, self.LIMIT, deadline=time.monotonic() - 1)
        assert res == [] and calls == []
        assert ws.get_last_search_provider_chain() == []
        assert ws.get_last_search_provider() == "none"
        leg = _PIN_ORDER[n_unkeyed]
        assert [r.getMessage() for r in caplog.records if "event=search_deadline" in r.getMessage()] == [
            f"event=search_deadline leg={leg} skipped_rest=1 query={self.Q!r}",
        ]

    def test_a_deadline_passing_mid_chain_stops_at_the_next_leg(self, monkeypatch, caplog):
        from types import SimpleNamespace
        ws = _fresh_ws()
        clock = {"now": 0.0}

        def serpapi_runs_late():
            clock["now"] = 100.0
            return []

        calls = self._arm(ws, monkeypatch, {"serpapi": serpapi_runs_late})
        monkeypatch.setattr(ws, "time", SimpleNamespace(
            monotonic=lambda: clock["now"], perf_counter=time.perf_counter,
            time=time.time, sleep=time.sleep,
        ))
        with caplog.at_level(logging.INFO, logger="tm.web_search"):
            res = ws._search_articles_chain(self.Q, self.LIMIT, deadline=50.0)
        assert res == []
        assert [c[0] for c in calls] == ["serpapi"]
        assert ws.get_last_search_provider_chain() == ["serpapi"]
        assert [r.getMessage() for r in caplog.records if "event=search_deadline" in r.getMessage()] == [
            f"event=search_deadline leg=brave skipped_rest=1 query={self.Q!r}",
        ]


@needs_deps
def test_chain_leg_table_matches_the_module_registries():
    """`_CHAIN_LEGS` holds global NAMES, so a typo would only surface as a KeyError on the
    request path. Every name must resolve, and the keyed legs must be exactly the providers
    the quota-flag TTL sweep knows about, with keys loaded through `_secret()`."""
    ws = _fresh_ws()
    for leg in ws._CHAIN_LEGS:
        assert callable(getattr(ws, leg.search)), leg
        for name in (leg.key, leg.quota_flag):
            assert name is None or hasattr(ws, name), (leg, name)
    keyed = [leg for leg in ws._CHAIN_LEGS if leg.key is not None]
    assert {leg.name: leg.quota_flag for leg in keyed} == ws._QUOTA_FLAG_GLOBALS
    assert {leg.key for leg in keyed} <= set(ws._SECRET_GLOBALS)
