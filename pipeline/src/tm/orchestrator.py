import asyncio
import json
import hashlib
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional
from enum import Enum

from rich.console import Console
from . import config as _config
from .config import settings
from .model_roles import BATCH_ROLES, model_config_lines
from .dedup import SimhashIndex
from .models import CellStatus, PredictionExtraction, is_negative_marker
from .article_text import MIN_INGEST_CHARS_SHORT
from .aggregator import aggregate_predictions, needs_aggregation, aggregate_article_predictions
from .archetype import select_extractor_model
from .runner import run_article, ArticleInput, PipelineResult
from .progress import update_cell, load_state
from .utils import KNOWN_SOURCE_IDS, predates_outcome
from .gnews_ingest import _is_stub_page
from .net_guard import GuardedAsyncClient, safe_get_async
from .crawler import _source_domain
from .build_info import git_sha, oracle_version
import httpx
from bs4 import BeautifulSoup

console = Console()

class SearchMode(str, Enum):
    mock = "mock"
    local_file = "local_file"
    api = "api"


# Version tag baked into extraction filenames ({hash}_{event}_{v}.json) and
# stored as `prompt_version` inside them. Bump when the extractor prompt
# changes materially — negative markers written under an older version are
# invalidated automatically (see _negative_marker_is_current).
EXTRACTION_PROMPT_VERSION = "v5"

# A cell that ends `failed` this many passes in a row is parked: the orchestrator skips it
# and the batch loop stops counting it as outstanding work. Without a cap, 6 permanently
# failing reuters/nyt cells kept `ec2_run.sh` in "retry immediately" mode — ~1,640 no-op
# atlas commits a day (retro#959). `--force-reextract` still reprocesses parked cells.
MAX_FAILED_ATTEMPTS = 3


# Gatekeeper failures that are a property of the *article*, not of the infrastructure: the
# same article fails the same way on every pass, so retrying only burns calls (retro#962 —
# 296 such errors, 6 cells re-failed on every pass). Matched on the runner's error text.
#   - Nova Micro rejects an article whose prompt exceeds its context window.
#   - Nova Micro echoes the JSON schema on a very long article and is cut at max_tokens.
#   - Gemini on Vertex AI rejects a prompt over its 1,048,576-token window (Daatan/platform#69:
#     the batch gate moved to Gemini 3.5 Flash-Lite on 2026-12-04, and one >1M-token article
#     turned two cells from no_predictions into failed).
#   - litellm's ContextWindowExceededError, its provider-neutral name for the same overflow.
# The input-side ones also get a negative marker (retro#1206): under `--retry-empty` the batch
# re-opens `no_predictions` cells, so without a marker the same oversized articles were sent again
# every cycle. The output-side one does not: a cut-off answer can come out shorter next time.
INPUT_TOO_LONG_ERROR_MARKERS = (
    "Input Tokens Exceeded",
    "The input token count exceeds the maximum number of tokens allowed",
    "ContextWindowExceededError",
)
UNPROCESSABLE_ERROR_MARKERS = (
    *INPUT_TOO_LONG_ERROR_MARKERS,
    "The output is incomplete due to a max_tokens length limit",
)


def unprocessable_reason(message: Optional[str]) -> Optional[str]:
    """The matching marker, or None. Recorded on the cell instead of the raw error text: that text
    embeds a fresh completion id and timestamp on every call, so under `--retry-empty` each pass
    rewrote `progress.json` and the loop kept pushing no-op atlas commits (retro#959)."""
    if not message:
        return None
    return next((m for m in UNPROCESSABLE_ERROR_MARKERS if m in message), None)


def is_unprocessable_error(message: Optional[str]) -> bool:
    return unprocessable_reason(message) is not None


def is_input_too_long_error(message: Optional[str]) -> bool:
    return any(m in (message or "") for m in INPUT_TOO_LONG_ERROR_MARKERS)


class Orchestrator:
    def __init__(self, data_dir: Path, mode: SearchMode = SearchMode.mock, force_reextract: bool = False, retry_empty: bool = False):
        self.data_dir = data_dir
        self.mode = mode
        self.force_reextract = force_reextract
        self.retry_empty = retry_empty
        _vault_default = str(settings.vault_dir) if settings.vault_dir != Path("") else str(data_dir / "vault2")
        self.vault_dir = Path(os.environ.get("VAULT_DIR", _vault_default))
        self.atlas_dir = data_dir / "atlas"
        self.events_dir = data_dir / "events"
        self.sources_dir = data_dir / "sources"
        self.raw_ingest_dir = data_dir / "raw_ingest"
        
        for d in [self.vault_dir / "articles", self.vault_dir / "extractions", self.raw_ingest_dir]:
            d.mkdir(parents=True, exist_ok=True)

        self._simhash_idx = SimhashIndex(self.vault_dir)

        self._oracle_url = os.environ.get("ORACLE_URL", "https://oracle.daatan.com").rstrip("/")
        self._oracle_key = os.environ.get("ORACLE_API_KEY", "")

    def get_article_hash(self, text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @staticmethod
    def _load_extraction_file(path: Path) -> Optional[dict]:
        """Parse a vault2/extractions JSON file; None when unreadable/corrupt
        (the caller then falls through to a fresh extraction, self-healing the
        cache instead of crashing on it)."""
        try:
            with open(path, "r") as f:
                return json.load(f)
        except Exception as e:  # noqa: BLE001 - logged, fail-open
            console.print(f"    [dim red]Unreadable extraction cache {path.name}: {e}[/dim red]")
            return None

    @staticmethod
    def _negative_marker_is_current(ext_data: dict, extractor_model: str) -> bool:
        """A negative marker only suppresses re-extraction while the models and
        prompt version that produced it are still the ones configured — the
        'unless the prompt or model changed' invalidation of docs#57 item 2.

        ``extractor_model`` is the model THIS row would run against now, which since
        retro#688 is not necessarily ``settings.extractor_model``: a threshold-shaped
        event routes elsewhere. Comparing a routed row against the global instead would
        declare its marker stale on every cycle — a permanent re-extraction loop on
        exactly the rows the routing exists to protect, and the expensive model is the
        one it would loop on."""
        return (
            ext_data.get("prompt_version") == EXTRACTION_PROMPT_VERSION
            and ext_data.get("extractor_model") == extractor_model
            and ext_data.get("gatekeeper_model") == settings.gatekeeper_model
        )

    async def get_full_text(self, url: str) -> str:
        console.print(f"    [dim]Scraping full text from: {url}[/dim]")
        try:
            async with GuardedAsyncClient(timeout=15.0) as client:
                response = await safe_get_async(client, url)
                if response.status_code == 200:
                    soup = BeautifulSoup(response.text, "html.parser")
                    for s in soup(["script", "style", "nav", "footer", "header"]):
                        s.extract()
                    return soup.get_text(separator=" ", strip=True)
        except Exception as e:  # noqa: BLE001 - logged, fail-open
            console.print(f"    [dim red]Scrape failed: {str(e)}[/dim red]")
        return ""

    async def run_event(self, event_id: str):
        event_path = self.events_dir / f"{event_id}.json"
        if not event_path.exists():
            return
        
        with open(event_path, "r") as f:
            event = json.load(f)
        
        outcome_date = datetime.strptime(event["outcome_date"], "%Y-%m-%d")
        window_days = event.get("predictive_window_days", 14)
        start_date = outcome_date - timedelta(days=window_days)
        
        console.print(f"[bold cyan]Processing Event:[/bold cyan] {event['name']} ({event_id})")

        source_files = sorted(list(self.sources_dir.glob("*.json")))
        for source_file in source_files:
            with open(source_file, "r") as f:
                source = json.load(f)
            
            if source["id"] not in KNOWN_SOURCE_IDS:
                continue

            state = load_state()
            cell = state.get(event_id, source["id"])
            skip_statuses: tuple[CellStatus, ...]
            if self.force_reextract or self.retry_empty:
                skip_statuses = (CellStatus.done,)
            else:
                skip_statuses = (CellStatus.done, CellStatus.no_predictions)
            if cell.status in skip_statuses:
                continue
            if (
                cell.status == CellStatus.failed
                and cell.failed_attempts >= MAX_FAILED_ATTEMPTS
                and not self.force_reextract
            ):
                continue

            console.print(f"  [bold]Source:[/bold] {source['name']}")

            articles = await self.search_articles(source, event, start_date, outcome_date)

            if not articles:
                if cell.status != CellStatus.failed:
                    update_cell(event_id, source["id"], CellStatus.no_predictions)
                continue

            # Track whether any article hit an infra-level error (timeout,
            # exception, runner-set error). The final cell-status branch
            # below uses this to distinguish "genuinely no predictions found"
            # from "we don't know — something broke". Without this, any
            # non-TimeoutError exception bubbling out of process_article
            # would abort the whole cell loop, skipping the final status
            # write and leaving the cell stuck at whatever in-progress state
            # runner.py last set.
            had_errors = False
            # First error text per cell, so a `failed` cell records *why*
            # (retro#962: the final update_cell below used to overwrite the
            # runner's per-article error with None).
            first_error: Optional[str] = None
            # Deterministic per-article failures (see UNPROCESSABLE_ERROR_MARKERS): they do not
            # make the cell `failed`, which would retry them forever.
            unprocessable_error: Optional[str] = None
            for raw_art in articles:
                try:
                    result = await asyncio.wait_for(
                        self.process_article(raw_art, event, source),
                        timeout=300,
                    )
                    if result is not None and result.error:
                        if is_unprocessable_error(result.error):
                            unprocessable_error = unprocessable_error or unprocessable_reason(result.error)
                        else:
                            had_errors = True
                            first_error = first_error or result.error
                except asyncio.TimeoutError:
                    console.print("    [bold red]Article timeout (300s), skipping[/bold red]")
                    had_errors = True
                    first_error = first_error or "Article timeout (300s)"
                except Exception as e:  # noqa: BLE001 - logged, fail-open
                    console.print(
                        f"    [bold red]Article exception ({type(e).__name__}): {e}[/bold red]"
                    )
                    had_errors = True
                    first_error = first_error or f"{type(e).__name__}: {e}"
                await asyncio.sleep(3)

            self._write_cell_signal(event["id"], source["id"])
            # Final cell status is derived from two signals:
            #   1. Did any article actually write predictions to disk? (has_predictions)
            #   2. Did any article hit an infra-level error? (had_errors)
            # Precedence: predictions-on-disk wins — partial success is still
            # success, even if other articles in the cell errored. Without
            # predictions, had_errors routes to `failed` (visible in the
            # atlas as a real problem) vs `no_predictions` (genuine empty
            # result — e.g. gatekeeper rejected everything).
            cell_dir = self.atlas_dir / event_id / source["id"]
            has_predictions = any(
                json.loads(f.read_text()).get("predictions")
                for f in cell_dir.glob("entry_*.json")
                if f.exists()
            ) if cell_dir.exists() else False
            if has_predictions:
                total_preds = sum(
                    len(json.loads(f.read_text()).get("predictions", []))
                    for f in cell_dir.glob("entry_*.json")
                    if f.exists()
                )
                update_cell(event_id, source["id"], CellStatus.done, prediction_count=total_preds)
            else:
                if had_errors:
                    update_cell(
                        event_id,
                        source["id"],
                        CellStatus.failed,
                        error=(first_error or "unknown error (no message recorded)")[:500],
                        failed_attempts=cell.failed_attempts + 1,
                    )
                elif unprocessable_error:
                    # Every article that errored is unprocessable by the gate (too long): record
                    # why, but do not retry — the result would be identical.
                    update_cell(
                        event_id,
                        source["id"],
                        CellStatus.no_predictions,
                        error=f"unprocessable article: {unprocessable_error}",
                    )
                else:
                    update_cell(event_id, source["id"], CellStatus.no_predictions)

    async def search_articles(self, source: dict, event: dict, start: datetime, end: datetime) -> List[dict]:
        if self.mode == SearchMode.local_file:
            return self.local_file_search(source["id"], event["id"], start, end)

        if self.mode == SearchMode.api:
            domain = _source_domain(source)
            keywords = event.get("search_keywords", [])
            query = " ".join(keywords[:3]) + f" site:{domain}"
            raw = await self._oracle_search(query, 10, start, end)

            # GDELT BigQuery (used for events >90 days old) ignores site: filters
            # and returns articles from any domain. Enforce domain match here so
            # articles from wrong sources never land in the wrong Atlas cell.
            domain_matched = [
                r for r in raw
                if domain in r.get("url", "")
            ]
            if len(raw) > 0 and len(domain_matched) == 0:
                console.print(f"    [dim]Oracul returned {len(raw)} results but none from {domain} — skipping[/dim]")

            articles = []
            for res in domain_matched[:5]:
                if not res.get("url") or not res.get("published_at"):
                    continue
                full_text = await self.get_full_text(res["url"])
                if len(full_text) > MIN_INGEST_CHARS_SHORT:
                    res["text"] = full_text
                    articles.append(res)
            return articles

        return []

    async def _oracle_search(
        self, query: str, limit: int, date_from: datetime, date_to: datetime
    ) -> List[dict]:
        if not self._oracle_key:
            console.print("    [yellow]ORACLE_API_KEY not set — skipping Oracle search[/yellow]")
            return []
        payload = {
            "query": query,
            "limit": limit,
            "date_from": date_from.strftime("%Y-%m-%d"),
            "date_to": date_to.strftime("%Y-%m-%d"),
            "enrich_snippets": False,
        }
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                r = await client.post(
                    f"{self._oracle_url}/search",
                    headers={"x-api-key": self._oracle_key, "Content-Type": "application/json"},
                    json=payload,
                )
                r.raise_for_status()
                data = r.json()
        except Exception as e:  # noqa: BLE001 - logged, fail-open
            console.print(f"    [dim red]Oracul /search failed: {e}[/dim red]")
            return []

        results = []
        for item in data.get("results", []):
            pub = item.get("published_date", "")
            results.append({
                "headline": item.get("title", ""),
                "text": "",
                "published_at": pub,
                "author": "Unknown",
                "url": item.get("url", ""),
            })
        console.print(f"    [dim]Oracul /search: {len(results)} results[/dim]")
        return results

    def local_file_search(
        self, source_id: str, event_id: str,
        start: Optional[datetime] = None, end: Optional[datetime] = None,
    ) -> List[dict]:
        articles = []
        search_path = self.raw_ingest_dir / source_id / event_id
        if search_path.exists():
            for art_file in search_path.glob("*.json"):
                with open(art_file, "r") as f:
                    art = json.load(f)
                url = art.get("url", "")
                text = art.get("text", "")
                # Anti-lookahead: locally-staged articles bypass the web ingest's
                # date filter, so enforce the predictive window here too. Drop any
                # article published after the outcome (leak) or before the window.
                pub = art.get("published_at", "")
                if pub:
                    try:
                        pub_dt = datetime.fromisoformat(pub[:10])
                    except (ValueError, TypeError):
                        pub_dt = None
                    if pub_dt is not None:
                        if end is not None and pub_dt > end:
                            console.print(f"    [yellow]Dropping post-outcome article ({pub[:10]}): {url[:60]}[/yellow]")
                            continue
                        if start is not None and pub_dt < start:
                            console.print(f"    [dim]Skipping pre-window article ({pub[:10]}): {url[:60]}[/dim]")
                            continue
                # Skip liveblogs (day-long rolling updates starting with photo captions)
                if "liveblog" in url.lower():
                    console.print(f"    [dim]Skipping liveblog: {url[:60]}[/dim]")
                    continue
                # Skip very short articles (paywalled stubs)
                if len(text) < 500:
                    console.print(f"    [dim]Skipping stub ({len(text)} chars): {art.get('headline','')[:50]}[/dim]")
                    continue
                # Skip known paywall redirect pages (e.g. Bloomberg Mercury)
                if _is_stub_page(text):
                    console.print(f"    [dim]Skipping known stub page: {art.get('headline','')[:50]}[/dim]")
                    continue
                articles.append(art)
        return articles

    async def process_article(self, raw_art: dict, event: dict, source: dict) -> Optional[PipelineResult]:
        text = raw_art["text"]
        if len(text) < 500:
            console.print(f"    [dim]Skipping empty/stub article ({len(text)} chars)[/dim]")
            return None
        art_hash = self.get_article_hash(text)

        # retro#688: which extractor this event routes to. None = the configured global.
        # Computed once here and used for BOTH the run and every provenance/staleness
        # comparison below, so the model a row claims and the model it ran on cannot
        # diverge.
        routed_model = select_extractor_model(event.get("name"))
        effective_model = routed_model or settings.extractor_model

        # Near-duplicate detection: if a semantically-similar article was already
        # processed, reuse its extraction rather than calling the LLM again.
        canonical_hash = self._simhash_idx.find_near_duplicate(text)
        if canonical_hash and canonical_hash != art_hash:
            canonical_extract = self.vault_dir / "extractions" / f"{canonical_hash}_{event['id']}_{EXTRACTION_PROMPT_VERSION}.json"
            if canonical_extract.exists():
                canonical_data = self._load_extraction_file(canonical_extract)
                if canonical_data is not None and is_negative_marker(canonical_data):
                    if self._negative_marker_is_current(canonical_data, effective_model):
                        # Near-duplicate of an article the gatekeeper rejected (or that
                        # yielded nothing) under the current models — same verdict applies.
                        console.print(f"    [dim]Near-duplicate of {canonical_hash[:8]} — negative marker, skipping[/dim]")
                        return None
                    # Stale marker (prompt/model changed) — fall through to normal processing
                elif canonical_data is not None:
                    console.print(f"    [dim]Near-duplicate of {canonical_hash[:8]} — reusing extraction[/dim]")
                    self.create_atlas_link(event["id"], source["id"], canonical_hash, canonical_extract, raw_art, event.get("outcome_date", ""))
                    return None
            # Canonical extraction doesn't exist yet for this event (or is stale/corrupt)
            # — fall through to normal processing

        vault_path = self.vault_dir / "articles" / f"{art_hash}.json"
        if not vault_path.exists():
            with open(vault_path, "w") as f:
                json.dump(raw_art, f, indent=2)
            self._simhash_idx.add(art_hash, text)
            self._simhash_idx.save()
        
        model_v = EXTRACTION_PROMPT_VERSION
        extract_path = self.vault_dir / "extractions" / f"{art_hash}_{event['id']}_{model_v}.json"

        if extract_path.exists() and not self.force_reextract:
            cached = self._load_extraction_file(extract_path)
            if cached is not None and is_negative_marker(cached):
                if self._negative_marker_is_current(cached, effective_model):
                    # Gate-rejected / no-prediction under the current models — the
                    # whole point of docs#57 item 2: don't re-run the LLM every cycle.
                    console.print(f"    [dim]Negative marker ({cached.get('status')}) for {art_hash[:8]} — skipping[/dim]")
                    return None
                console.print(f"    [yellow]Stale negative marker for {art_hash[:8]} (prompt/model changed) — re-extracting[/yellow]")
                # fall through to a fresh extraction
            elif cached is not None:
                self.create_atlas_link(event["id"], source["id"], art_hash, extract_path, raw_art, event.get("outcome_date", ""))
                return None
            # cached is None (unreadable file): fall through and re-extract
        elif extract_path.exists() and self.force_reextract:
            console.print(f"    [yellow]--force-reextract: re-running LLM for {art_hash[:8]}[/yellow]")

        article_input = ArticleInput(
            text=text,
            source_id=source["id"],
            source_name=source["name"],
            article_date=raw_art["published_at"],
            event_id=event["id"],
            event_name=event["name"],
            event_description=event.get("llm_referee_criteria", ""),
            journalist=raw_art.get("author"),
            article_url=raw_art.get("url")
        )
        
        result = await run_article(article_input, extractor_model=routed_model)

        if result.error:
            console.print(f"    [bold red]Runner Error:[/bold red] {result.error}")
        
        if result.extraction:
            preds = result.extraction.predictions
            console.print(f"    [green]Success![/green] Extracted {len(preds)} predictions.")

            # Article-level aggregation: collapse conflicting predictions into one
            if needs_aggregation(preds):
                stances = [p.stance for p in preds]
                spread = max(stances) - min(stances)
                console.print(f"    [yellow]Stance spread {spread:.2f} → aggregating {len(preds)} predictions[/yellow]")
                try:
                    agg = await aggregate_article_predictions(
                        preds,
                        event_name=event["name"],
                        source_name=source["name"],
                        article_date=article_input.article_date,
                    )
                    result.extraction.predictions = [agg]
                    console.print(f"    [cyan]Aggregated to 1 prediction (stance={agg.stance:.2f})[/cyan]")
                except Exception as e:  # noqa: BLE001 - logged, fail-open
                    console.print(f"    [dim red]Article aggregation failed, keeping originals: {e}[/dim red]")

            try:
                with open(extract_path, "w") as f:
                    data = {
                        "status": "done",
                        "extraction": result.extraction.model_dump(),
                        "prompt_version": model_v,
                        "extractor_model": result.extractor_model or effective_model,
                        "gatekeeper_model": settings.gatekeeper_model,
                        "gatekeeper_reason": result.gatekeeper_reason,
                        "run_date": datetime.now().isoformat(),
                        # Which code produced this record (retro#744). Provenance
                        # only — not a skip key, see _negative_marker_is_current.
                        "oracle_version": oracle_version(),
                        "git_sha": git_sha()
                    }
                    json.dump(data, f, indent=2)
                console.print(f"    [dim]Saved to vault: {extract_path}[/dim]")
                self.create_atlas_link(event["id"], source["id"], art_hash, extract_path, raw_art, event.get("outcome_date", ""))
            except Exception as e:  # noqa: BLE001 - logged, fail-open
                console.print(f"    [bold red]Failed to save to vault:[/bold red] {str(e)}")
        elif result.error is None or is_input_too_long_error(result.error):
            # Definitive negative outcome (docs#57 item 2): the gatekeeper rejected
            # the article, or the gate passed but extraction produced nothing. Write
            # a marker so the next cycle skips the LLM instead of re-judging the same
            # article every 5 minutes. An article longer than the model's context window
            # is as definitive (retro#1206): the marker goes stale when a model changes,
            # which is the only thing that could make it fit. Every other error
            # deliberately writes NOTHING — it must stay retryable.
            if result.error:
                status = "input_too_long"
            else:
                status = "gate_rejected" if not result.is_prediction else "no_predictions"
            console.print(f"    [yellow]Extraction resulted in 0 predictions ({status}).[/yellow]")
            try:
                with open(extract_path, "w") as f:
                    json.dump({
                        "status": status,
                        "extraction": None,
                        "prompt_version": model_v,
                        "extractor_model": result.extractor_model or effective_model,
                        "gatekeeper_model": settings.gatekeeper_model,
                        "gatekeeper_reason": result.gatekeeper_reason,
                        "run_date": datetime.now().isoformat(),
                        # Which code produced this record (retro#744). Provenance
                        # only — not a skip key, see _negative_marker_is_current.
                        "oracle_version": oracle_version(),
                        "git_sha": git_sha()
                    }, f, indent=2)
                console.print(f"    [dim]Negative marker saved: {extract_path}[/dim]")
            except Exception as e:  # noqa: BLE001 - logged, fail-open
                console.print(f"    [bold red]Failed to save negative marker:[/bold red] {str(e)}")
        else:
            console.print("    [yellow]Extraction resulted in 0 predictions (error — will retry).[/yellow]")

        return result

    def _write_cell_signal(self, eid: str, sid: str):
        """Aggregate all predictions for this cell and write cell_signal.json."""
        cell_dir = self.atlas_dir / eid / sid
        if not cell_dir.exists():
            return
        all_predictions: list[PredictionExtraction] = []
        for entry_file in cell_dir.glob("entry_*.json"):
            try:
                data = json.loads(entry_file.read_text())
                for p in data.get("predictions", []):
                    all_predictions.append(PredictionExtraction(**p))
            except Exception as e:  # noqa: BLE001 - skip an unreadable or malformed entry file (logged)
                console.print(f"    [dim red]Unreadable entry {entry_file.name} in {eid}/{sid}: {e}[/dim red]")
                continue
        if not all_predictions:
            return
        try:
            signal = aggregate_predictions(all_predictions)
            (cell_dir / "cell_signal.json").write_text(
                json.dumps(signal.model_dump(), indent=2, ensure_ascii=False)
            )
        except Exception as e:  # noqa: BLE001 - logged, fail-open
            console.print(f"    [dim red]cell_signal failed {eid}/{sid}: {e}[/dim red]")

    def create_atlas_link(self, eid: str, sid: str, art_hash: str, extract_path: Path, raw_art: dict, event_date: str = ""):
        # Anti-lookahead backstop. local_file_search filters the window on the
        # search path, but create_atlas_link is also reached via the near-duplicate
        # reuse and cached-extraction paths, which bypass that filter. A "prediction"
        # published after the outcome leaks future knowledge into the source's
        # credibility score, so refuse to write it here regardless of how we got here.
        # (predates_outcome is permissive on missing/unparseable dates — the 3-day
        # reactive-window trim stays in backtest.filter_by_window, where it belongs.)
        article_date = raw_art.get("published_at", "")
        if event_date and not predates_outcome(article_date, event_date):
            console.print(
                f"    [yellow]Anti-lookahead: dropping post-outcome article "
                f"({article_date[:10]} > {event_date[:10]}) for {eid}/{sid}[/yellow]"
            )
            return
        link_dir = self.atlas_dir / eid / sid
        link_dir.mkdir(parents=True, exist_ok=True)
        link_path = link_dir / f"entry_{art_hash[:8]}.json"
        with open(extract_path, "r") as f:
            ext_data = json.load(f)

        # Defensive: a negative marker (docs#57 item 2) has no extraction — it
        # must never become an atlas entry. Callers already filter; this is the
        # backstop for any future path that reaches here with a marker.
        if is_negative_marker(ext_data) or ext_data.get("extraction") is None:
            console.print(f"    [dim]Not linking negative marker {extract_path.name} into atlas[/dim]")
            return

        link_data = {
            "article_hash": art_hash,
            "extraction_id": f"{art_hash}_{eid}_v1",
            "headline": raw_art.get("headline", "N/A"),
            "article_url": raw_art.get("url", ""),
            "author": raw_art.get("author", ""),
            "article_date": raw_art["published_at"],
            "event_date": event_date,
            "extractor_model": ext_data.get("extractor_model", ""),
            "gatekeeper_model": ext_data.get("gatekeeper_model", ""),
            "gatekeeper_reason": ext_data.get("gatekeeper_reason", ""),
            "predictions": ext_data["extraction"].get("predictions", []),
        }
        with open(link_path, "w") as f:
            json.dump(link_data, f, indent=2)

async def main():
    import argparse

    parser = argparse.ArgumentParser(description="TruthMachine Orchestrator")
    parser.add_argument("mode", nargs="?", default="mock",
                        choices=["mock", "local_file", "api"],
                        help="Search mode (default: mock)")
    parser.add_argument("--force-reextract", action="store_true",
                        help="Ignore vault cache and re-run LLM extraction for all articles. "
                             "Use after updating the extractor prompt.")
    parser.add_argument("--retry-empty", action="store_true",
                        help="Re-run Oracul search for cells marked no_predictions. "
                             "Vault LLM cache is preserved (unlike --force-reextract).")
    parser.add_argument("--events", nargs="+", default=None,
                        help="Specific event IDs to process (default: all in data/events/)")
    args = parser.parse_args()

    mode = SearchMode(args.mode)
    data_dir = Path(os.environ.get("DATA_DIR", "/app/data"))

    console.print(f"[bold green]TruthMachine Orchestrator — {mode.value} mode[/bold green]")
    # retro#1102: the batch lane's models and their source, one line per role. Plain print: rich
    # wraps long lines, and nothing configures logging here.
    for line in model_config_lines(BATCH_ROLES, {"tm": settings}, {"tm": _config.SET_AT_START}):
        print(line, flush=True)
    if args.force_reextract:
        console.print("[yellow]--force-reextract: vault cache will be ignored[/yellow]")
    if args.retry_empty:
        console.print("[yellow]--retry-empty: re-searching no_predictions cells (vault cache preserved)[/yellow]")

    orch = Orchestrator(data_dir, mode=mode, force_reextract=args.force_reextract, retry_empty=args.retry_empty)

    # Auto-discover events from data/events/ or use CLI filter
    if args.events:
        events = args.events
    else:
        events = sorted(p.stem for p in (data_dir / "events").glob("*.json"))

    console.print(f"Processing {len(events)} events...")
    for eid in events:
        await orch.run_event(eid)


if __name__ == "__main__":
    asyncio.run(main())
