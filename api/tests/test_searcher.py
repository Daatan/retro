"""Tests for the /search wrapper and provider-health checks (searcher.py).

Covers two observability fixes:
  * run_search must capture the thread-local search provider *inside the worker
    thread* (reading it in the event-loop thread always returned "none").
  * _check_gdelt must surface GDELT's runtime circuit/cooldown state instead of a
    hardcoded "ok" that hid the Doc-API throttling.
"""

import time

import pytest
from pydantic import ValidationError

from forecast_api import searcher
from forecast_api.models import ProviderStatus, SearchRequest
from tm.web_search import SearchResult


class TestRunSearchProviderAttribution:
    async def test_captures_provider_from_worker_thread(self, monkeypatch):
        def fake_search(query, limit, date_from, date_to, min_results=0):
            # search_articles sets these thread-locals in the worker thread.
            searcher._ws._provider_local.name = "gdelt"
            searcher._ws._provider_local.chain = ["gdelt", "serpapi"]
            return [SearchResult(title="t", url="http://x", snippet="s")]

        monkeypatch.setattr(searcher._ws, "search_articles", fake_search)
        resp = await searcher.run_search(SearchRequest(query="ceasefire talks", limit=3))

        assert resp.provider == "gdelt"           # was "none" before the fix
        assert resp.provider_chain == ["gdelt", "serpapi"]
        assert resp.count == 1


class TestRunSearchDistillRetry:
    async def test_distills_and_retries_on_zero_results(self, monkeypatch):
        calls: list[str] = []

        def fake_search(q, limit, date_from, date_to, min_results=0):
            calls.append(q)
            if len(calls) == 1:  # verbatim → nothing
                searcher._ws._provider_local.name = "none"
                searcher._ws._provider_local.chain = ["gdelt", "ddg"]
                return []
            searcher._ws._provider_local.name = "ddg"  # distilled → hit
            searcher._ws._provider_local.chain = ["gdelt", "ddg"]
            return [SearchResult(title="t", url="http://x", snippet="s")]

        async def fake_distill(q):
            return "arab minister israel elections", {}

        monkeypatch.setattr(searcher._ws, "search_articles", fake_search)
        monkeypatch.setattr(searcher, "_distill_query", fake_distill)

        resp = await searcher.run_search(SearchRequest(query="לא יהיה אף שר ערבי בבחירות", distill=True))

        assert calls == ["לא יהיה אף שר ערבי בבחירות", "arab minister israel elections"]
        assert resp.distilled_query == "arab minister israel elections"
        assert resp.count == 1
        assert resp.provider == "ddg"

    async def test_no_distill_when_verbatim_has_results(self, monkeypatch):
        distill_calls = {"n": 0}

        def fake_search(q, limit, date_from, date_to, min_results=0):
            searcher._ws._provider_local.name = "ddg"
            searcher._ws._provider_local.chain = ["ddg"]
            return [SearchResult(title="t", url="http://x", snippet="s")]

        async def fake_distill(q):
            distill_calls["n"] += 1
            return "x", {}

        monkeypatch.setattr(searcher._ws, "search_articles", fake_search)
        monkeypatch.setattr(searcher, "_distill_query", fake_distill)

        resp = await searcher.run_search(SearchRequest(query="ECB interest rate decision"))
        assert resp.distilled_query is None
        assert distill_calls["n"] == 0   # not called when verbatim already returned results

    async def test_distill_disabled_skips_retry(self, monkeypatch):
        distill_calls = {"n": 0}

        def fake_search(q, limit, date_from, date_to, min_results=0):
            searcher._ws._provider_local.name = "none"
            searcher._ws._provider_local.chain = []
            return []

        async def fake_distill(q):
            distill_calls["n"] += 1
            return "x", {}

        monkeypatch.setattr(searcher._ws, "search_articles", fake_search)
        monkeypatch.setattr(searcher, "_distill_query", fake_distill)

        resp = await searcher.run_search(SearchRequest(query="anything at all here", distill=False))
        assert resp.distilled_query is None
        assert resp.count == 0
        assert distill_calls["n"] == 0


class TestCheckGdeltHealth:
    async def test_reports_cooldown(self, monkeypatch):
        monkeypatch.setattr(searcher._ws, "_GDELT_DOC_BROKEN_UNTIL", 0.0)
        monkeypatch.setattr(searcher._ws, "_GDELT_COOLDOWN_UNTIL", time.time() + 30)
        st = await searcher._check_gdelt()
        assert st.status == "cooldown"
        assert st.exhausted is True

    async def test_reports_circuit_open(self, monkeypatch):
        monkeypatch.setattr(searcher._ws, "_GDELT_DOC_BROKEN_UNTIL", time.time() + 120)
        monkeypatch.setattr(searcher._ws, "_GDELT_COOLDOWN_UNTIL", 0.0)
        st = await searcher._check_gdelt()
        assert st.status == "circuit_open"
        assert st.exhausted is True

    async def test_ok_when_idle(self, monkeypatch):
        monkeypatch.setattr(searcher._ws, "_GDELT_DOC_BROKEN_UNTIL", 0.0)
        monkeypatch.setattr(searcher._ws, "_GDELT_COOLDOWN_UNTIL", 0.0)
        st = await searcher._check_gdelt()
        assert st.status == "ok"
        assert st.exhausted is False


class TestCheckGdeltBq:
    """platform#81: /search/health reports GDELT BigQuery as configured on a GCE VM with no key
    (ADC, the VM's own SA), and as before everywhere else."""

    async def test_no_key_off_gce_is_not_configured(self, monkeypatch, tmp_path):
        monkeypatch.setattr(searcher._ws, "GCP_SA_KEY_JSON", None)
        monkeypatch.setattr(searcher._ws, "_DMI_PRODUCT_NAME_FILE", str(tmp_path / "missing"))
        st = await searcher._check_gdelt_bq()
        assert st.status == "not_configured" and st.configured is False

    async def test_no_key_on_gce_is_configured(self, monkeypatch, tmp_path):
        f = tmp_path / "product_name"
        f.write_text("Google Compute Engine\n", encoding="utf-8")
        monkeypatch.setattr(searcher._ws, "GCP_SA_KEY_JSON", None)
        monkeypatch.setattr(searcher._ws, "_DMI_PRODUCT_NAME_FILE", str(f))
        monkeypatch.setattr(searcher._ws, "_BQ_AVAILABLE", True)
        st = await searcher._check_gdelt_bq()
        assert st.configured is True and st.status == "ok"


class TestHealthIncludesTrustedSites:
    async def test_trusted_sites_present_and_not_counted_as_usable(self, monkeypatch):
        # Avoid network: stub the providers that would hit live credit APIs, and
        # null the key-only providers so they report not_configured fast.
        async def _na():
            return ProviderStatus(configured=False, exhausted=False, status="not_configured")
        for fn in ("_check_serpapi",):
            monkeypatch.setattr(searcher, fn, _na)
        for k in ("TAVILY_API_KEY", "EXA_API_KEY", "BRAVE_API_KEY", "BRIGHTDATA_API_KEY",
                  "NIMBLEWAY_API_KEY", "NEWSDATA_API_KEY", "GCP_SA_KEY_JSON"):
            monkeypatch.setattr(searcher._ws, k, None)
        # GDELT circuit/cooldown clear → its check is local (no network).
        monkeypatch.setattr(searcher._ws, "_GDELT_DOC_BROKEN_UNTIL", 0.0)
        monkeypatch.setattr(searcher._ws, "_GDELT_COOLDOWN_UNTIL", 0.0)

        resp = await searcher.run_search_health()

        assert "trusted_sites" in resp.providers
        assert resp.providers["trusted_sites"].status == "ok"
        # The key-less last-resort fallbacks must not inflate usable_count.
        assert "ddg" in resp.providers
        assert resp.usable_count == sum(
            1 for k, p in resp.providers.items()
            if k not in ("ddg", "trusted_sites") and p.configured and not p.exhausted and p.status == "ok"
        )


class TestRunSearchMinResults:
    async def test_min_results_is_forwarded_to_search(self, monkeypatch):
        seen: list[int] = []

        def fake_search(q, limit, date_from, date_to, min_results=0):
            seen.append(min_results)
            searcher._ws._provider_local.name = "news_indexer+serpapi"
            searcher._ws._provider_local.chain = ["news_indexer", "gdelt", "serpapi"]
            return [SearchResult(title="t", url="http://x", snippet="s")]

        monkeypatch.setattr(searcher._ws, "search_articles", fake_search)
        resp = await searcher.run_search(SearchRequest(query="brent crude", limit=15, min_results=8))
        assert seen == [8]
        assert resp.provider == "news_indexer+serpapi"

    def test_min_results_defaults_to_zero_and_is_bounded(self):
        assert SearchRequest(query="brent crude").min_results == 0
        with pytest.raises(ValidationError):
            SearchRequest(query="brent crude", min_results=31)
