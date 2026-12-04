"""Correlated-evidence clustering (retro#355).

``aggregate_pool`` treats every pool row as independent evidence. Many rows are
not: a single development ("sources say the Kremlin is considering a new wave")
is reported by twenty outlets, and pooling reads twenty echoes as twenty facts.
Per-article classification quality cannot fix this — however good the extractor
gets, N reports of one development are still one development. This module finds
the echoes; ``aggregation.cluster_downweight_factors`` decides what they are
worth.

**Lexical, not semantic, and deliberately so.** The issue sketch proposed reusing
news-indexer's pgvector near-dup machinery, but that lives in another service:
retro has no embedding dependency, and adding one buys a per-row API call on
every recompute plus a model whose drift would silently re-cluster history. The
gate harness (#350) replays past pools to measure this change; a
non-deterministic clusterer cannot be replayed. Shingle Jaccard is free, exact,
and reproducible forever. If it proves too blunt once there is enough resolved
evidence to measure against, the seam to swap it is this module's public
surface, not the estimator.

Single-linkage is the right transitivity here: A echoing B and B echoing C means
all three cover one development, even when A and C word it differently enough to
miss the pairwise bar.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

#: Words carry the signal; punctuation and case do not. Digits are kept — dates,
#: counts and place numbers are often exactly what makes two reports the same story.
_WORD_RE = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def shingles(text: str, size: int) -> frozenset[tuple[str, ...]]:
    """Overlapping word n-grams of ``text``.

    Word order matters for story identity — "Russia strikes Ukraine" and
    "Ukraine strikes Russia" share every unigram and are not the same story — so
    shingles, not a bag of words.

    Texts shorter than ``size`` words degrade to a single whole-text shingle
    rather than producing nothing: a two-word claim is still a claim, and
    returning an empty set would silently make it unclusterable.
    """
    toks = _tokens(text)
    if not toks:
        return frozenset()
    if len(toks) <= size:
        return frozenset({tuple(toks)})
    return frozenset(tuple(toks[i:i + size]) for i in range(len(toks) - size + 1))


def jaccard(a: frozenset, b: frozenset) -> float:
    """|A ∩ B| / |A ∪ B|, with the empty pair scoring 0.

    Two rows with no extractable text are *unknown*, not identical — scoring
    them 1.0 would cluster every text-less legacy row into one giant pseudo-story
    and downweight the lot.
    """
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


#: Number of equal-width bands the pairwise-similarity histogram is bucketed into.
#: Band ``b`` covers ``[b/10, (b+1)/10)``, with an exact 1.0 clamped into the last.
SIMILARITY_BANDS = 10


@dataclass(frozen=True)
class ClusterStats:
    """What one clustering pass observed, including everything BELOW the threshold.

    The cluster ids alone cannot distinguish the three ways a pool produces no
    echo, and those three mean opposite things:

    1. fewer than two rows — nothing to compare;
    2. rows present but text-less — structurally unclusterable, so the pass says
       nothing about the world, only about ``claims_detail`` coverage;
    3. genuinely comparable text that no pair matched — a real observation that
       live pools carry little lexical echo.

    Only (3) is evidence. Reporting just the clusters collapses all three to an
    identical silence, which is what made ``event=evidence_clusters`` produce a
    single line in a month of traffic and left the number uninterpretable.

    ``max_jaccard`` and ``histogram`` are the near-miss record. ``config.py`` says
    to tune ``cluster_jaccard_threshold`` "against the logged cluster structure" —
    but the log only ever fired ABOVE the threshold, so there was no data below it
    to lower the bar onto. That instruction was uncloseable until these fields
    existed.
    """

    #: Rows handed to the clusterer.
    rows: int
    #: Rows with a non-empty shingle set — the denominator that actually matters.
    textful: int
    #: Pairwise comparisons performed, i.e. ``C(textful, 2)``.
    pairs: int
    #: Highest similarity seen, threshold notwithstanding. 0.0 when no pairs.
    max_jaccard: float
    #: Counts per similarity band; sums to ``pairs``. See ``SIMILARITY_BANDS``.
    histogram: tuple[int, ...]


def cluster_texts(
    texts: Sequence[Optional[str]],
    *,
    threshold: float,
    shingle_size: int = 3,
) -> tuple[int, ...]:
    """Group indices whose texts report the same development.

    Returns one cluster id per input, ids assigned in first-appearance order so
    the output is stable under nothing but the input itself (no dict iteration
    order, no clock, no RNG) — the property the replay harness depends on.

    A row with no usable text is always its own singleton. That is the
    conservative reading: an unclusterable row keeps its full weight, so missing
    text can never *cost* a source its vote. Legacy pool rows written before
    ``claims_detail`` existed all land here.

    Thin wrapper over :func:`cluster_texts_with_stats` for callers that only want
    the grouping. The stats cost nothing extra to produce — see that function.
    """
    ids, _ = cluster_texts_with_stats(
        texts, threshold=threshold, shingle_size=shingle_size,
    )
    return ids


def cluster_texts_with_stats(
    texts: Sequence[Optional[str]],
    *,
    threshold: float,
    shingle_size: int = 3,
) -> tuple[tuple[int, ...], ClusterStats]:
    """:func:`cluster_texts`, plus what the pass saw below the threshold.

    **The statistics are free.** Every pair that shares at least one shingle is
    scored exactly, and the max and band counts are kept from those scores.

    **Only pairs sharing a shingle are scored (retro#1056).** A pair with no
    shingle in common has Jaccard exactly 0.0, which is below any positive
    threshold and lands in band 0. An inverted index (shingle -> earlier rows)
    finds the overlapping pairs and their intersection sizes. The 0.0 pairs are
    then counted into band 0 by subtraction from ``C(textful, 2)``. Ids,
    ``pairs``, ``max_jaccard`` and ``histogram`` are bit-identical to the
    all-pairs loop, whose cost was quadratic (~650k comparisons on a 1,150-row
    pool). ``tests/test_clustering.py`` pins the equivalence. ``threshold <= 0``
    would merge 0.0 pairs too, so that degenerate case keeps the all-pairs loop.

    Deliberately returns the stats rather than logging them. This module is the
    documented swap seam and the replay harness depends on it being pure and
    deterministic; the caller owns the log line, where the question hash lives.
    """
    n = len(texts)
    sets = [shingles(t, shingle_size) if t else frozenset() for t in texts]

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]  # path halving
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            # Lower index wins, so root identity never depends on visit order.
            parent[max(rx, ry)] = min(rx, ry)

    max_jaccard = 0.0
    histogram = [0] * SIMILARITY_BANDS
    textful = sum(1 for st in sets if st)
    pairs = textful * (textful - 1) // 2

    def record(score: float) -> None:
        nonlocal max_jaccard
        if score > max_jaccard:
            max_jaccard = score
        # An exact 1.0 would index one past the end; it belongs in the top band.
        histogram[min(int(score * SIMILARITY_BANDS), SIMILARITY_BANDS - 1)] += 1

    if threshold <= 0.0:
        for i in range(n):
            if not sets[i]:
                continue
            for j in range(i + 1, n):
                if not sets[j]:
                    continue
                score = jaccard(sets[i], sets[j])
                record(score)
                if score >= threshold:
                    union(i, j)
    else:
        postings: defaultdict[tuple[str, ...], list[int]] = defaultdict(list)
        scored = 0
        for i in range(n):
            a = sets[i]
            if not a:
                continue
            inter: Counter[int] = Counter()
            for sh in a:
                earlier = postings.get(sh)
                if earlier:
                    inter.update(earlier)
                postings[sh].append(i)  # only rows < i are ever in a posting
            for j, common in inter.items():
                # == jaccard(a, sets[j]): the same two ints, the same division.
                score = common / (len(a) + len(sets[j]) - common)
                scored += 1
                record(score)
                if score >= threshold:
                    union(i, j)
        histogram[0] += pairs - scored

    ids: dict[int, int] = {}
    out: list[int] = []
    for i in range(n):
        root = find(i)
        if root not in ids:
            ids[root] = len(ids)
        out.append(ids[root])

    stats = ClusterStats(
        rows=n,
        textful=sum(1 for s in sets if s),
        pairs=pairs,
        max_jaccard=max_jaccard,
        histogram=tuple(histogram),
    )
    return tuple(out), stats


# ── event-key clustering (retro#682) ─────────────────────────────────────────
#
# The Jaccard key above asks "did the extractor use the same words?". Measured over
# 19,926,967 pairwise comparisons in prod, **99.72% of pairs score below 0.1** and
# `max_jaccard` is exactly 0.0 in two thirds of pools — because pool rows are LLM
# paraphrases of twenty different outlets' prose, and two rows can describe one
# development while sharing almost no trigram. Lowering the threshold does not help:
# the [0.3,0.4) band holds 0.012% of pairs, the same order as what already fires.
#
# The event key asks a different question — "same (who, what, when)?" — and is
# paraphrase-invariant by construction. It reads the retro#313 facets, which were
# elicited but barely consumed before this.
#
# Reporting only: `cluster_downweight_exponent` stays 0.0 and the discount still runs
# off the Jaccard ids. This changes the key the seam will use *when* it turns on, not
# whether it turns on — that remains #355's December backtest (#403).

#: Leading noise that never distinguishes two entities.
_LEADING_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+")
#: Everything that is not a word character or an inter-word space.
_ENTITY_PUNCT_RE = re.compile(r"[^a-z0-9 ]+")

#: Deliberately tiny and hand-maintained. Every entry is a nation-state or institution
#: synonym where the merge is not a judgement call. It is NOT an attempt at entity
#: resolution: "Washington" for the US administration, "Number 10" for the UK PM's
#: office and the like are metonyms whose correctness depends on context, and guessing
#: wrong silently merges two developments into one. news-indexer's entity ids are the
#: Phase 2 escalation if string-level agreement proves insufficient — the plan says so,
#: and the measured 18.8% collapse rate says it is not needed yet.
_ENTITY_ALIASES = {
    "us": "united states", "usa": "united states", "u s": "united states",
    "u s a": "united states", "america": "united states",
    "uk": "united kingdom", "u k": "united kingdom",
    "britain": "united kingdom", "great britain": "united kingdom",
    "uae": "united arab emirates",
    "eu": "european union",
    "un": "united nations",
    "drc": "democratic republic of the congo",
    "north korea": "north korea", "dprk": "north korea",
    "south korea": "south korea", "rok": "south korea",
}


def _normalise_entity(value: Optional[str]) -> Optional[str]:
    """One actor or target, reduced to a comparable form.

    Multi-actor strings are split on commas, normalised individually and **sorted**, so
    "United States, Israel" and "Israel, the United States" produce one key. Sorting is
    what makes that deterministic; without it the key would depend on the order the
    extractor happened to list them in, which is not a fact about the world.
    """
    if not value:
        return None
    parts: list[str] = []
    for raw in str(value).split(","):
        text = _ENTITY_PUNCT_RE.sub(" ", raw.lower())
        text = " ".join(text.split())
        text = _LEADING_ARTICLE_RE.sub("", text).strip()
        if not text:
            continue
        parts.append(_ENTITY_ALIASES.get(text, text))
    if not parts:
        return None
    return ", ".join(sorted(set(parts)))


def _day_of(value: Optional[str]) -> Optional[str]:
    """The day component of a date string, by **slice rather than parse**.

    `published_date` is free text in the pool and does hold non-ISO junk (retro#714
    normalises it going forward, but stored rows keep whatever they were written with).
    A slice yields a stable, weird-but-consistent key for such a value; a parse raises,
    and an exception inside the clusterer would take down a `/forecast` request over a
    reporting-only measurement. Slicing also keeps this stdlib-deterministic, which the
    replay harness (#350/#403) depends on for the same reason `cluster_texts` does.
    """
    if not value:
        return None
    text = str(value).strip()[:10]
    return text or None


def event_key(
    actors: Optional[str], target: Optional[str], day: Optional[str],
) -> Optional[str]:
    """``(who, what, when)`` as one comparable string, or None if underdetermined.

    **All three parts are required.** The dyad alone is a *relationship*, not an event:
    on live pools the largest actor-target-only cluster is 171 rows on
    `united states -> iran`, which is months of coverage collapsed into one "story".
    With the discount enabled that would crush the pool to `n_eff ~ 1`. Adding the day
    splits that same group into 34 sub-clusters, largest 24.
    """
    a, t, d = _normalise_entity(actors), _normalise_entity(target), _day_of(day)
    if not (a and t and d):
        return None
    return f"{a}\x1f{t}\x1f{d}"


def _pick_claim_facets(claims_detail: Optional[Sequence]):
    """The facets of the claim that best represents the row.

    Highest ``claim_strength`` wins, ties broken by array position — deterministic, and
    the same rule the prod measurement behind this change used, so the numbers in
    `docs/ORACLE_VARIABLES.md` describe what actually ships.
    """
    best = None
    best_rank = None
    for i, c in enumerate(claims_detail or []):
        def _get(name, c=c):
            v = getattr(c, name, None)
            if v is None and isinstance(c, dict):
                v = c.get(name)
            return v

        if _get("event_actors") is None or _get("event_target") is None:
            continue
        try:
            strength = float(_get("claim_strength") or 0.0)
        except (TypeError, ValueError):
            strength = 0.0
        rank = (-strength, i)
        if best_rank is None or rank < best_rank:
            best_rank, best = rank, (
                _get("event_actors"), _get("event_target"), _get("event_date"),
            )
    return best


def event_key_for_row(
    claims_detail: Optional[Sequence],
    *,
    event_actors: Optional[str] = None,
    event_target: Optional[str] = None,
    settlement_event_date: Optional[str] = None,
    published_date: Optional[str] = None,
) -> Optional[str]:
    """The event key of one pool row, or None when it cannot be keyed.

    **Both weight sites must call this**, for the reason spelled out on
    :func:`cluster_text_for_claims`: `/forecast` and `/pool/aggregate` deriving a key
    differently would let a recompute re-cluster rows the live path already clustered
    (retro#404).

    Per-claim facets first, then the row-level columns as a fallback — measured on prod,
    the fallback lifts keyed rows from 5,403 to **6,886** (+27%) with the largest cluster
    unchanged at 24, so it is coverage for free.

    The date falls back to `published_date`, and that is not a detail: `event_date` is
    present on only 6% of voting rows ("omit entirely when the article states no date"),
    so requiring it would key 793 rows instead of ~6,900. Publication day is the right
    proxy — twenty outlets covering one development do so within a day or two of each
    other, which is precisely the shape being counted.
    """
    facets = _pick_claim_facets(claims_detail)
    if facets is not None:
        actors, target, edate = facets
    else:
        actors, target, edate = event_actors, event_target, settlement_event_date
    return event_key(
        actors or event_actors,
        target or event_target,
        edate or settlement_event_date or published_date,
    )


@dataclass(frozen=True)
class EventKeyStats:
    """What one event-key pass observed.

    Mirrors :class:`ClusterStats`' reason for existing: the cluster count alone cannot
    tell "no echo in a keyable pool" (a real observation) from "nothing was keyable"
    (a statement about facet coverage, not about the world).
    """

    #: Rows handed to the pass.
    rows: int
    #: Rows that produced a key at all — the denominator that matters.
    keyed: int
    #: Distinct keys among those rows.
    clusters: int
    #: Rows sitting in a cluster of two or more.
    echoed_rows: int
    #: Size of the largest cluster; 1 when nothing echoes.
    largest: int


def cluster_by_event_key(
    keys: Sequence[Optional[str]],
) -> tuple[tuple[int, ...], EventKeyStats]:
    """Group rows by exact key equality; unkeyed rows are singletons.

    No threshold and no pairwise loop — equality is the whole comparison, which is why
    this is O(n) where the Jaccard pass is O(n^2). Ids are assigned in first-appearance
    order so the output depends on nothing but the input, the property
    :func:`cluster_texts` documents and the replay harness requires.

    An unkeyed row keeps its own cluster and therefore its full weight — the same
    conservative direction the text clusterer takes for a row with no text. Missing
    facets must never cost a source its vote.
    """
    ids: dict[str, int] = {}
    counts: dict[int, int] = {}
    out: list[int] = []
    keyed = 0
    next_id = 0
    for k in keys:
        if k is None:
            # A row we cannot key is its own singleton, allocated in place so cluster
            # ids stay in first-appearance order across keyed and unkeyed rows alike.
            cid = next_id
            next_id += 1
        else:
            keyed += 1
            if k not in ids:
                ids[k] = next_id
                next_id += 1
            cid = ids[k]
        out.append(cid)
        counts[cid] = counts.get(cid, 0) + 1

    echoed = sum(n for n in counts.values() if n > 1)
    return tuple(out), EventKeyStats(
        rows=len(keys),
        keyed=keyed,
        clusters=len(counts),
        echoed_rows=echoed,
        largest=max(counts.values()) if counts else 0,
    )


def cluster_text_for_claims(
    claims_detail: Optional[Sequence], fallback: Optional[str] = None
) -> Optional[str]:
    """The text one pool row is clustered on.

    **Both weight sites must call this.** ``/forecast`` and ``/pool/aggregate``
    deriving cluster text differently would let a recompute re-cluster rows the
    live path already clustered — the same failure mode retro#404 guarded
    against for the relevance band table, and the reason the recompute path was
    given ``claims_detail`` at all (daatan#1264).

    Uses each claim's summary plus its verbatim quote: the summary is what the
    extractor thought the article said, the quote is what it actually said, and
    echo is visible in both.

    **``claims_detail`` is the only text either caller can supply today.** Neither
    ``SourceSignal`` nor ``PoolSourceInput`` carries a title, so both call sites pass
    ``fallback=None`` and a row without ``claims_detail`` is unclusterable — it stays a
    singleton at full weight. That is the safe direction (missing text can never *cost* a
    source its vote), but it does bound what ``event=evidence_clusters`` can currently
    observe: rows extracted before ``claims_detail`` existed contribute nothing to the
    measurement, and coverage grows only as the pool re-extracts.

    ``fallback`` is kept as the seam for that fix — adding a title to those models is the
    one change that would make legacy rows clusterable — but it is inert until something
    actually supplies one.
    """
    if not claims_detail:
        return fallback
    parts: list[str] = []
    for c in claims_detail:
        claim = getattr(c, "claim", None) or (c.get("claim") if isinstance(c, dict) else None)
        quote = getattr(c, "quote", None) or (c.get("quote") if isinstance(c, dict) else None)
        if claim:
            parts.append(str(claim))
        if quote:
            parts.append(str(quote))
    if not parts:
        return fallback
    return " ".join(parts)


# ── unified burst & parent-source clustering ─────────────────────────────────

_VOICE_PARENT_KINDS = frozenset({"quoted_person", "institution", "wire"})
_QUANT_CLASSES = frozenset({"cited_probability", "cited_share"})


def _field_of(obj: Any, name: str) -> Any:
    v = getattr(obj, name, None)
    if v is None and isinstance(obj, dict):
        v = obj.get(name)
    return v


def dominant_claim(claims_detail: Optional[Sequence[Any]]) -> Optional[Any]:
    """Return the claim with highest ``claim_strength`` (ties broken by index).

    Always reads per-claim fields from ``claims_detail`` rather than article-level
    rollups (``reduce_article`` nulls ``SourceSignal.voice`` whenever
    ``fact_signal is None``).
    """
    if not claims_detail:
        return None
    best = None
    best_rank = None
    for i, c in enumerate(claims_detail):
        try:
            strength = float(_field_of(c, "claim_strength") or 0.0)
        except (TypeError, ValueError):
            strength = 0.0
        rank = (-strength, i)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best = c
    return best


def extract_parent_signature(claims_detail: Optional[Sequence[Any]]) -> Optional[tuple[Any, ...]]:
    """Derive explicit parent-source signature pi(i) strictly from ``claims_detail``.

    - If dominant claim has ``voice.kind in {"quoted_person", "institution", "wire"}``
      and non-empty ``voice.attributed_to`` -> ``("voice", canon(attributed_to))``.
    - Else if dominant claim is ``cited_probability`` / ``cited_share`` or carries
      a ``quantity`` with both a canonical source/pollster name and numeric value ->
      ``("quant", canon(source), round(val, 2))``.
    - Otherwise -> ``None`` (no explicit parent signature).
    """
    claim = dominant_claim(claims_detail)
    if claim is None:
        return None

    voice = _field_of(claim, "voice")
    voice_kind = _field_of(voice, "kind") if voice is not None else None
    attributed_to = _field_of(voice, "attributed_to") if voice is not None else None
    canon_attr = _normalise_entity(attributed_to) if attributed_to else None

    if voice_kind in _VOICE_PARENT_KINDS and canon_attr:
        return ("voice", canon_attr)

    ev_class = _field_of(claim, "evidence_class")
    quantity = _field_of(claim, "quantity")
    if ev_class in _QUANT_CLASSES or quantity is not None:
        q_val = _field_of(quantity, "value") if quantity is not None else None
        q_src = _field_of(quantity, "source") if quantity is not None else None
        if q_val is None:
            q_val = _field_of(claim, "quantitative_estimate")
        src_name = _normalise_entity(q_src) if q_src else canon_attr
        if src_name and q_val is not None:
            try:
                return ("quant", src_name, round(float(q_val), 2))
            except (TypeError, ValueError):
                pass
    return None


def _parse_timestamp_seconds(value: Optional[str]) -> Optional[float]:
    """Parse an ISO-8601 datetime or YYYY-MM-DD date to UTC epoch seconds."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            dt = datetime(int(text[0:4]), int(text[5:7]), int(text[8:10]), tzinfo=timezone.utc)
            return dt.timestamp()
        norm = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):
        return None


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Pure-Python cosine similarity between two numeric vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na * nb)
    if denom <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / denom))


@dataclass(frozen=True)
class BurstClusterStats:
    """Summary of one unified burst & parent-source clustering pass."""

    rows: int
    clusters: int
    echoed_rows: int
    largest: int
    parent_merges: int
    semantic_merges: int
    event_key_merges: int


@dataclass
class _BurstCluster:
    members: list[int]
    sign: int
    t_root: Optional[float]
    parent_sigs: set[tuple[Any, ...]]
    event_keys: set[str]
    categories: set[int]
    precomputed_ids: set[str]


def _stance_sign(stance: float) -> int:
    if stance > 0.0:
        return 1
    if stance < 0.0:
        return -1
    return 0


def cluster_burst_and_parent(
    stances: Sequence[float],
    published_dates: Sequence[Optional[str]],
    *,
    parent_signatures: Sequence[Optional[tuple[Any, ...]]],
    event_keys: Sequence[Optional[str]],
    categories: Optional[Sequence[Optional[int]]] = None,
    embeddings: Optional[Sequence[Optional[Sequence[float]]]] = None,
    burst_cluster_ids: Optional[Sequence[Optional[str]]] = None,
    semantic_threshold: float = 0.82,
    burst_window_hours: float = 48.0,
) -> tuple[tuple[int, ...], BurstClusterStats]:
    """Build a single unified partition {B_1, ..., B_G} that subsumes event_key.

    Rows are processed in deterministic chronological order. Two same-sign rows
    merge unless they carry conflicting non-empty parent-source signatures pi(i) != pi(j):
      1. Cross-time explicit parent-source match: pi(i) == pi(j) != None.
      2. Pre-computed ingest burst id match (within burst_window_hours of t_root when dated).
      3. Semantic-temporal burst around t_root = min_{m in B_g} t_m (prevents multi-day
         chaining): 0 <= t_j - t_root <= burst_window_hours and exists m in B_g with
         cosine(e_m, e_j) >= semantic_threshold.
      4. Deterministic event_key fallback (subsuming event_key_collapse_factors so no
         double-collapse occurs).

    Cluster IDs are assigned in first-appearance order of the input indices (0..N-1).
    """
    n = len(stances)
    if n == 0:
        return (), BurstClusterStats(0, 0, 0, 0, 0, 0, 0)

    timestamps = [_parse_timestamp_seconds(d) for d in published_dates]
    window_secs = max(0.0, burst_window_hours) * 3600.0
    order = sorted(range(n), key=lambda i: (timestamps[i] is None, timestamps[i] or 0.0, i))

    clusters: list[_BurstCluster] = []
    parent_merges = 0
    semantic_merges = 0
    event_key_merges = 0

    for j in order:
        sign_j = _stance_sign(stances[j])
        t_j = timestamps[j]
        pi_j = parent_signatures[j] if j < len(parent_signatures) else None
        ek_j = event_keys[j] if j < len(event_keys) else None
        cat_j = categories[j] if (categories is not None and j < len(categories)) else None
        emb_j = embeddings[j] if (embeddings is not None and j < len(embeddings)) else None
        bcid_j = (
            burst_cluster_ids[j]
            if (burst_cluster_ids is not None and j < len(burst_cluster_ids))
            else None
        )

        if sign_j == 0:
            clusters.append(_BurstCluster(
                members=[j],
                sign=0,
                t_root=t_j,
                parent_sigs={pi_j} if pi_j is not None else set(),
                event_keys={ek_j} if ek_j is not None else set(),
                categories={cat_j} if cat_j is not None else set(),
                precomputed_ids={bcid_j} if bcid_j is not None else set(),
            ))
            continue

        matched_cluster: Optional[_BurstCluster] = None
        match_kind: Optional[str] = None

        for cl in clusters:
            if cl.sign != sign_j:
                continue
            # Explicit parent-source contradiction guard: never merge two distinct named parents.
            if pi_j is not None and cl.parent_sigs and pi_j not in cl.parent_sigs:
                continue

            # 1. Cross-time parent-source merge
            if pi_j is not None and pi_j in cl.parent_sigs:
                matched_cluster = cl
                match_kind = "parent"
                break

            # 2. Precomputed ingest burst id merge (root-anchored when timestamps present)
            if bcid_j is not None and bcid_j in cl.precomputed_ids:
                if t_j is None or cl.t_root is None or (0.0 <= t_j - cl.t_root <= window_secs):
                    matched_cluster = cl
                    match_kind = "semantic"
                    break

            # 3. Root-anchored semantic-temporal burst merge
            if (
                emb_j is not None
                and t_j is not None
                and cl.t_root is not None
                and 0.0 <= (t_j - cl.t_root) <= window_secs
            ):
                if any(
                    embeddings is not None
                    and embeddings[m] is not None
                    and cosine_similarity(embeddings[m], emb_j) >= semantic_threshold  # type: ignore[arg-type]
                    for m in cl.members
                ):
                    matched_cluster = cl
                    match_kind = "semantic"
                    break

            # 4. Deterministic event_key fallback (subsumes event_key_collapse_factors)
            if ek_j is not None and ek_j in cl.event_keys:
                if cat_j is None or not cl.categories or cat_j in cl.categories:
                    matched_cluster = cl
                    match_kind = "event_key"
                    break

        if matched_cluster is not None:
            matched_cluster.members.append(j)
            if t_j is not None and (matched_cluster.t_root is None or t_j < matched_cluster.t_root):
                matched_cluster.t_root = t_j
            if pi_j is not None:
                matched_cluster.parent_sigs.add(pi_j)
            if ek_j is not None:
                matched_cluster.event_keys.add(ek_j)
            if cat_j is not None:
                matched_cluster.categories.add(cat_j)
            if bcid_j is not None:
                matched_cluster.precomputed_ids.add(bcid_j)
            if match_kind == "parent":
                parent_merges += 1
            elif match_kind == "semantic":
                semantic_merges += 1
            elif match_kind == "event_key":
                event_key_merges += 1
        else:
            clusters.append(_BurstCluster(
                members=[j],
                sign=sign_j,
                t_root=t_j,
                parent_sigs={pi_j} if pi_j is not None else set(),
                event_keys={ek_j} if ek_j is not None else set(),
                categories={cat_j} if cat_j is not None else set(),
                precomputed_ids={bcid_j} if bcid_j is not None else set(),
            ))

    row_to_cluster_idx: dict[int, int] = {}
    for c_idx, cl in enumerate(clusters):
        for m in cl.members:
            row_to_cluster_idx[m] = c_idx

    # Assign IDs in first-appearance order of original indices 0..n-1
    id_map: dict[int, int] = {}
    out: list[int] = []
    for i in range(n):
        c_idx = row_to_cluster_idx[i]
        if c_idx not in id_map:
            id_map[c_idx] = len(id_map)
        out.append(id_map[c_idx])

    sizes = [len(cl.members) for cl in clusters]
    echoed = sum(sz for sz in sizes if sz > 1)
    return tuple(out), BurstClusterStats(
        rows=n,
        clusters=len(clusters),
        echoed_rows=echoed,
        largest=max(sizes) if sizes else 0,
        parent_merges=parent_merges,
        semantic_merges=semantic_merges,
        event_key_merges=event_key_merges,
    )
