"""Zero-leakage offline benchmark for burst collapse, concave Delta I_eff extremizing,
and the Study C falsification gate for polarization-adjusted uncontested silence.

Strictly adheres to Daatan/docs/decisions.md (2026-10-11):
  - Manifold data (`manifold_paper/snapshots.jsonl`) is EVALUATION ONLY — never tuned or fitted on.
  - All scalar hyperparameter selection (eta) runs strictly walk-forward on `daatan` resolved
    predictions with `resolved_at < t_eval`, filtering pool rows to `added_at <= t_eval` and
    `published_date < outcome_cutoff`, and passing `today=t_eval` / `ref_date=t_eval`.

Usage:
  uv run python scripts/measure_bursts_and_diversity.py --synthetic
  uv run python scripts/measure_bursts_and_diversity.py \\
      --pools path/to/pools.jsonl \\
      --pairs-csv ../../docs/audits/retro689-event-key-pairs-2026-09-10/pairs.csv \\
      --manifold-holdout ../manifold_paper/snapshots.jsonl \\
      --polymarket-holdout ../polymarket_paper/snapshots.jsonl
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

from forecast_api.aggregation import (
    aggregate_pool,
    clamp,
    classify_evidence_mechanism,
    event_key_collapse_factors,
    extremize_pooled_estimate,
    logit,
    recency_weight,
    relevance_weight,
    stance_to_prob,
)
from forecast_api.clustering import (
    cluster_burst_and_parent,
    cluster_by_event_key,
    cosine_similarity,
    event_key_for_row,
    extract_parent_signature,
)

# Pure defaults matching forecast_api.config.ApiSettings so the offline script
# runs without requiring ORACLE_API_KEY or any live environment variables.
_RECENCY_HALF_LIFE_DAYS = 7.0
_RECENCY_FLOOR = 0.02
_UNCLASSIFIED_CAP = 0.25
_RELEVANCE_WEIGHT_FLOOR = 0.05
_DECISIVENESS_FLOOR = 0.5
_THIN_CI_INFLATION = 0.5
_SETTLEMENT_MIN_SOURCES = 2
_SETTLEMENT_STANCE = 0.94
_LOGIT_CLAMP = 0.01
_POOL_DISPERSION_FLOOR = 0.05


# ── Metrics: Brier, Murphy (1973) REL/RES, Clipped Log-Loss, Cluster Bootstrap ──


def brier_score(probs: Sequence[float], outcomes: Sequence[int]) -> float:
    if not probs:
        return 0.0
    return sum((p - y) ** 2 for p, y in zip(probs, outcomes)) / len(probs)


def clipped_log_loss(probs: Sequence[float], outcomes: Sequence[int], eps: float = 0.01) -> float:
    if not probs:
        return 0.0
    total = 0.0
    for p, y in zip(probs, outcomes):
        pc = clamp(p, eps, 1.0 - eps)
        total += -(y * math.log(pc) + (1 - y) * math.log(1.0 - pc))
    return total / len(probs)


def murphy_decomposition(
    probs: Sequence[float], outcomes: Sequence[int], bins: int = 10,
) -> dict[str, float]:
    """Murphy (1973) Brier decomposition: Brier = REL - RES + UNC."""
    n = len(probs)
    if n == 0:
        return {"brier": 0.0, "rel": 0.0, "res": 0.0, "unc": 0.0}
    y_bar = sum(outcomes) / n
    unc = y_bar * (1.0 - y_bar)
    buckets: dict[int, list[tuple[float, int]]] = {}
    for p, y in zip(probs, outcomes):
        b = min(bins - 1, max(0, int(p * bins)))
        buckets.setdefault(b, []).append((p, y))
    rel = 0.0
    res = 0.0
    for items in buckets.values():
        nk = len(items)
        pk = sum(p for p, _ in items) / nk
        yk = sum(y for _, y in items) / nk
        rel += (nk / n) * ((pk - yk) ** 2)
        res += (nk / n) * ((yk - y_bar) ** 2)
    return {
        "brier": brier_score(probs, outcomes),
        "rel": rel,
        "res": res,
        "unc": unc,
    }


def cluster_bootstrap_ci(
    prediction_ids: Sequence[str],
    probs: Sequence[float],
    outcomes: Sequence[int],
    *,
    n_iter: int = 2000,
    seed: int = 42,
) -> tuple[float, float]:
    """2,000-iter cluster-bootstrap 95% CI on Brier score grouped by prediction_id."""
    if not prediction_ids:
        return (0.0, 0.0)
    by_pred: dict[str, list[tuple[float, int]]] = {}
    for pid, p, y in zip(prediction_ids, probs, outcomes):
        by_pred.setdefault(pid, []).append((p, y))
    clusters = list(by_pred.values())
    m = len(clusters)
    rng = random.Random(seed)
    samples: list[float] = []
    for _ in range(n_iter):
        sq_sum = 0.0
        cnt = 0
        for _ in range(m):
            cl = clusters[rng.randrange(m)]
            for p, y in cl:
                sq_sum += (p - y) ** 2
                cnt += 1
        samples.append(sq_sum / cnt if cnt else 0.0)
    samples.sort()
    lo_idx = int(0.025 * (n_iter - 1))
    hi_idx = int(0.975 * (n_iter - 1))
    return (samples[lo_idx], samples[hi_idx])


# ── Legacy Inverse-Simpson D_mech (Arm 3a competing candidate) ────────────────


def compute_legacy_d_mech_alpha(
    stances: Sequence[float],
    post_collapse_weights: Sequence[float],
    cluster_ids: Sequence[int],
    mechanism_categories: Sequence[Optional[int]],
    *,
    eta: float,
    alpha_max: float = 2.2,
    mass_floor: float = 0.5,
    clamp_eps: float = 0.01,
) -> float:
    """Arm 3a competing candidate: Inverse Simpson D_mech = (sum M_k)^2 / sum M_k^2."""
    groups: dict[int, list[int]] = {}
    for i, cid in enumerate(cluster_ids):
        groups.setdefault(cid, []).append(i)

    buckets = [0.0, 0.0, 0.0, 0.0]
    total_w = 0.0
    signed_sum = 0.0
    ev_mass = 0.0
    for members in groups.values():
        w_sum = sum(post_collapse_weights[i] for i in members)
        if w_sum <= 0.0:
            continue
        l_num = sum(
            post_collapse_weights[i] * logit(clamp(stance_to_prob(stances[i]), clamp_eps, 1.0 - clamp_eps))
            for i in members
        )
        l_mean = l_num / w_sum
        total_w += w_sum
        signed_sum += w_sum * (1.0 if l_mean > 0 else -1.0 if l_mean < 0 else 0.0)
        best_cat: Optional[int] = None
        best_rank: Optional[tuple[float, int]] = None
        for i in members:
            cat = mechanism_categories[i]
            if cat is None:
                continue
            rank = (-post_collapse_weights[i], cat)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_cat = cat
        if best_cat is not None and 1 <= best_cat <= 4:
            buckets[best_cat - 1] += w_sum
            ev_mass += w_sum

    if total_w <= 0.0 or ev_mass <= 0.0:
        return 1.0
    sum_sq = sum(m * m for m in buckets)
    d_mech = (ev_mass * ev_mass) / sum_sq if sum_sq > 0.0 else 1.0
    c_agree = (abs(signed_sum) / total_w) ** 2
    g_mass = min(1.0, ev_mass / mass_floor) if mass_floor > 0.0 else 1.0
    return min(alpha_max, 1.0 + max(0.0, eta) * max(0.0, d_mech - 1.0) * c_agree * g_mass)


# ── Study A: Echo Half-Life & retro689 pairs.csv Check ────────────────────────


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    text = str(ts).strip()
    if not text:
        return None
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            return datetime(int(text[:4]), int(text[5:7]), int(text[8:10]), tzinfo=timezone.utc)
        norm = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(norm)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def run_study_a_echo_density(
    pools: Sequence[dict[str, Any]],
    *,
    semantic_threshold: float = 0.82,
    bin_hours: Sequence[float] = (1.0, 6.0, 12.0, 24.0, 48.0, 72.0, 168.0),
) -> dict[str, Any]:
    """Measure within-pool same-sign cosine >= theta density vs. null across Delta t bins."""
    hit_bins = [0] * (len(bin_hours) + 1)
    null_bins = [0] * (len(bin_hours) + 1)
    total_pairs = 0
    for pool in pools:
        rows = [
            r for r in pool.get("sources", [])
            if r.get("published_date_source") in ("pushed", "feed")
            and r.get("embedding") is not None
            and _parse_iso(r.get("published_date")) is not None
        ]
        for i in range(len(rows)):
            ti = _parse_iso(rows[i]["published_date"])
            si = float(rows[i].get("stance", 0.0))
            ei = rows[i]["embedding"]
            if ti is None or si == 0.0:
                continue
            for j in range(i + 1, len(rows)):
                tj = _parse_iso(rows[j]["published_date"])
                sj = float(rows[j].get("stance", 0.0))
                ej = rows[j]["embedding"]
                if tj is None or sj == 0.0 or (si > 0) != (sj > 0):
                    continue
                dt_h = abs((tj - ti).total_seconds()) / 3600.0
                b_idx = len(bin_hours)
                for k, edge in enumerate(bin_hours):
                    if dt_h <= edge:
                        b_idx = k
                        break
                total_pairs += 1
                null_bins[b_idx] += 1
                if cosine_similarity(ei, ej) >= semantic_threshold:
                    hit_bins[b_idx] += 1

    total_hits = sum(hit_bins)
    ratios = []
    for k in range(len(bin_hours) + 1):
        p_hit = hit_bins[k] / total_hits if total_hits else 0.0
        p_null = null_bins[k] / total_pairs if total_pairs else 0.0
        ratios.append(round(p_hit / p_null, 3) if p_null > 0 else 0.0)
    return {
        "total_same_sign_intraday_pairs": total_pairs,
        "total_semantic_hits": total_hits,
        "bin_edges_hours": list(bin_hours),
        "density_ratio_hit_over_null": ratios,
    }


def evaluate_retro689_pairs(pairs_csv: Path) -> dict[str, Any]:
    """Evaluate unified burst+parent clustering agreement on retro689 pairs.csv."""
    if not pairs_csv.exists():
        return {"present": False, "path": str(pairs_csv)}
    total = 0
    agree = 0
    with pairs_csv.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            label_raw = (row.get("same_event") or row.get("label") or "").strip().lower()
            if label_raw not in ("1", "0", "true", "false", "yes", "no"):
                continue
            gold = label_raw in ("1", "true", "yes")
            ek_a = event_key_for_row(
                None,
                event_actors=row.get("actors_a") or row.get("event_actors_a"),
                event_target=row.get("target_a") or row.get("event_target_a"),
                published_date=row.get("date_a") or row.get("published_date_a"),
            )
            ek_b = event_key_for_row(
                None,
                event_actors=row.get("actors_b") or row.get("event_actors_b"),
                event_target=row.get("target_b") or row.get("event_target_b"),
                published_date=row.get("date_b") or row.get("published_date_b"),
            )
            pred = ek_a is not None and ek_a == ek_b
            total += 1
            if pred == gold:
                agree += 1
    return {
        "present": True,
        "pairs_evaluated": total,
        "agreement": round(agree / total, 4) if total else None,
    }


# ── Study B: Strict Walk-Forward Ablation (Arms 0, 1, 2, 3a, 3b) ──────────────


def _filter_zero_leakage(
    sources: Sequence[dict[str, Any]], t_eval: str, outcome_cutoff: Optional[str],
) -> list[dict[str, Any]]:
    t_eval_dt = _parse_iso(t_eval)
    cutoff_dt = _parse_iso(outcome_cutoff) if outcome_cutoff else t_eval_dt
    out: list[dict[str, Any]] = []
    for s in sources:
        added_dt = _parse_iso(s.get("added_at"))
        pub_dt = _parse_iso(s.get("published_date"))
        if t_eval_dt is not None and added_dt is not None and added_dt > t_eval_dt:
            continue
        if cutoff_dt is not None and pub_dt is not None and pub_dt >= cutoff_dt:
            continue
        out.append(s)
    return out


def score_pool_arm(
    pool: dict[str, Any],
    *,
    arm: str,
    eta: float = 0.0,
    semantic_threshold: float = 0.82,
    burst_window_hours: float = 48.0,
) -> Optional[float]:
    """Compute probability p* in [0.01, 0.99] for one pool snapshot under the named arm."""
    t_eval = str(pool["t_eval"])
    t_eval_day = t_eval[:10]
    rows = _filter_zero_leakage(pool.get("sources", []), t_eval, pool.get("outcome_cutoff"))
    if not rows:
        return None

    stances: list[float] = []
    weights: list[float] = []
    relevances: list[float] = []
    settled_flags: list[bool] = []
    published_dates: list[Optional[str]] = []
    settlement_dates: list[Optional[str]] = []
    source_ids: list[Optional[str]] = []
    event_keys: list[Optional[str]] = []
    parent_sigs: list[Optional[tuple[Any, ...]]] = []
    mech_cats: list[Optional[int]] = []
    embeddings: list[Optional[Sequence[float]]] = []

    for s in rows:
        stance = float(s["stance"])
        cred = float(s.get("credibility_weight", 1.0))
        rel = float(s.get("relevance_score", 0.8))
        ev_w = s.get("evidence_weight")
        if ev_w is None:
            ev_w = min(float(s.get("certainty", 0.5)), _UNCLASSIFIED_CAP)
        rweight = recency_weight(
            s.get("published_date"),
            t_eval_day,
            _RECENCY_HALF_LIFE_DAYS,
            floor=_RECENCY_FLOOR,
        )
        w = cred * float(ev_w) * rweight * relevance_weight(rel)
        stances.append(stance)
        weights.append(w)
        relevances.append(rel)
        settled_flags.append(bool(s.get("settled", False)))
        published_dates.append(s.get("published_date"))
        settlement_dates.append(s.get("settlement_event_date"))
        source_ids.append(s.get("source_id"))
        ek = event_key_for_row(
            s.get("claims_detail"),
            event_actors=s.get("event_actors"),
            event_target=s.get("event_target"),
            settlement_event_date=s.get("settlement_event_date"),
            published_date=s.get("published_date"),
        )
        event_keys.append(ek)
        parent_sigs.append(extract_parent_signature(s.get("claims_detail")))
        mech_cats.append(
            classify_evidence_mechanism(
                s.get("claims_detail"),
                evidence_class=s.get("evidence_class"),
                verified=s.get("verified"),
                is_occurrence=s.get("is_occurrence"),
                claim_created_at=pool.get("claim_created_at"),
                claim_deadline=pool.get("claim_deadline"),
            )
        )
        embeddings.append(s.get("embedding"))

    ek_ids, _ = cluster_by_event_key(event_keys)
    burst_ids, _ = cluster_burst_and_parent(
        stances,
        published_dates,
        parent_signatures=parent_sigs,
        event_keys=event_keys,
        categories=mech_cats,
        embeddings=embeddings,
        semantic_threshold=semantic_threshold,
        burst_window_hours=burst_window_hours,
    )

    common_kwargs: dict[str, Any] = dict(
        relevance_weight_floor=_RELEVANCE_WEIGHT_FLOOR,
        decisiveness_floor=_DECISIVENESS_FLOOR,
        thin_evidence_ci_inflation=_THIN_CI_INFLATION,
        defer_on_thin_evidence=False,
        settlement_min_sources=_SETTLEMENT_MIN_SOURCES,
        settlement_stance=_SETTLEMENT_STANCE,
        logit_clamp=_LOGIT_CLAMP,
        pool_dispersion_floor=_POOL_DISPERSION_FLOOR,
        claim_direction=pool.get("claim_direction"),
        claim_deadline=pool.get("claim_deadline"),
        claim_created_at=pool.get("claim_created_at"),
        claim_archetype=pool.get("claim_archetype"),
        settlement_event_dates=settlement_dates,
        published_dates=published_dates,
        source_ids=source_ids,
        today=t_eval_day,
    )

    if arm == "arm0_baseline":
        agg = aggregate_pool(
            stances, weights, relevances, settled_flags,
            event_key_ids=ek_ids, event_key_dependence_collapse=True, **common_kwargs,
        )
        return stance_to_prob(agg.mean) if (agg and agg.insufficient_reason is None) else None

    if arm == "arm1_naive_volume":
        agg = aggregate_pool(
            stances, weights, relevances, settled_flags,
            event_key_ids=ek_ids, event_key_dependence_collapse=True, **common_kwargs,
        )
        if agg is None or agg.insufficient_reason is not None:
            return None
        alpha = min(2.2, 1.0 + max(0.0, eta) * math.log(max(1, len(rows))))
        m_star, _, _, _ = extremize_pooled_estimate(
            agg.mean, agg.ci_low, agg.ci_high, agg.std,
            alpha=alpha, clamp_eps=_LOGIT_CLAMP,
        )
        return stance_to_prob(m_star)

    if arm == "arm2_burst_only":
        agg = aggregate_pool(
            stances, weights, relevances, settled_flags,
            burst_cluster_ids=burst_ids, burst_collapse_enabled=True, **common_kwargs,
        )
        return stance_to_prob(agg.mean) if (agg and agg.insufficient_reason is None) else None

    if arm == "arm3a_d_mech":
        agg = aggregate_pool(
            stances, weights, relevances, settled_flags,
            burst_cluster_ids=burst_ids, burst_collapse_enabled=True, **common_kwargs,
        )
        if agg is None or agg.insufficient_reason is not None:
            return None
        factors = event_key_collapse_factors(burst_ids, weights, True) or [1.0] * len(weights)
        post_w = [w * f for w, f in zip(weights, factors)]
        alpha = compute_legacy_d_mech_alpha(
            stances, post_w, burst_ids, mech_cats, eta=eta,
        )
        m_star, _, _, _ = extremize_pooled_estimate(
            agg.mean, agg.ci_low, agg.ci_high, agg.std,
            alpha=alpha, clamp_eps=_LOGIT_CLAMP,
        )
        return stance_to_prob(m_star)

    if arm == "arm3b_delta_i_eff":
        agg = aggregate_pool(
            stances, weights, relevances, settled_flags,
            burst_cluster_ids=burst_ids,
            burst_collapse_enabled=True,
            mechanism_categories=mech_cats,
            diversity_extremize_eta=eta,
            diversity_scale_s0=1.0,
            diversity_alpha_max=2.2,
            **common_kwargs,
        )
        return stance_to_prob(agg.mean) if (agg and agg.insufficient_reason is None) else None

    raise ValueError(f"Unknown arm: {arm}")


def run_walk_forward_ablation(
    pools: Sequence[dict[str, Any]],
    *,
    eta_grid: Sequence[float] = (0.0, 0.1, 0.2, 0.35, 0.5, 0.75),
    min_train: int = 5,
    n_bootstrap: int = 2000,
) -> dict[str, Any]:
    """Strict chronological walk-forward evaluation across Arms 0, 1, 2, 3a, 3b."""
    ordered = sorted(pools, key=lambda p: (str(p.get("resolved_at", "")), str(p.get("prediction_id", ""))))
    arms = ("arm0_baseline", "arm1_naive_volume", "arm2_burst_only", "arm3a_d_mech", "arm3b_delta_i_eff")
    results: dict[str, Any] = {}
    chosen_etas: dict[str, list[float]] = {a: [] for a in arms}

    for arm in arms:
        eval_pids: list[str] = []
        eval_probs: list[float] = []
        eval_y: list[int] = []

        for idx, pool in enumerate(ordered):
            t_eval = str(pool["t_eval"])
            past = [p for p in ordered[:idx] if str(p.get("resolved_at", "")) < t_eval]
            if arm in ("arm0_baseline", "arm2_burst_only") or len(past) < min_train:
                best_eta = 0.0
            else:
                best_eta = 0.0
                best_brier = float("inf")
                for cand_eta in eta_grid:
                    p_train: list[float] = []
                    y_train: list[int] = []
                    for tr in past:
                        pr = score_pool_arm(tr, arm=arm, eta=cand_eta)
                        if pr is not None:
                            p_train.append(pr)
                            y_train.append(int(tr["outcome"]))
                    if p_train:
                        bs = brier_score(p_train, y_train)
                        if bs < best_brier:
                            best_brier = bs
                            best_eta = cand_eta
            chosen_etas[arm].append(best_eta)
            prob = score_pool_arm(pool, arm=arm, eta=best_eta)
            if prob is not None:
                eval_pids.append(str(pool["prediction_id"]))
                eval_probs.append(prob)
                eval_y.append(int(pool["outcome"]))

        murphy = murphy_decomposition(eval_probs, eval_y)
        ci_lo, ci_hi = cluster_bootstrap_ci(eval_pids, eval_probs, eval_y, n_iter=n_bootstrap)
        results[arm] = {
            "n_scored": len(eval_probs),
            "brier": round(murphy["brier"], 5),
            "brier_ci95": [round(ci_lo, 5), round(ci_hi, 5)],
            "murphy_rel": round(murphy["rel"], 5),
            "murphy_res": round(murphy["res"], 5),
            "clipped_log_loss": round(clipped_log_loss(eval_probs, eval_y), 5),
            "final_eta": chosen_etas[arm][-1] if chosen_etas[arm] else 0.0,
        }

    return results


# ── Study C: Falsification Gate for Uncontested Silence ───────────────────────


def estimate_rebuttal_propensity(
    pools: Sequence[dict[str, Any]],
    *,
    as_of: str,
    tau_hours: float = 48.0,
    prior_k0: float = 15.0,
) -> dict[str, float]:
    """Empirical-Bayes shrunk rho_hat_s strictly from observations completed <= as_of - 48h."""
    cutoff = _parse_iso(as_of)
    if cutoff is None:
        return {}
    obs_limit = cutoff - timedelta(hours=tau_hours)
    counts: dict[str, list[int]] = {}  # source_id -> [contested, total]
    total_contested = 0
    total_claims = 0

    for pool in pools:
        rows = pool.get("sources", [])
        parsed = []
        for r in rows:
            dt = _parse_iso(r.get("published_date"))
            if dt is not None and dt <= cutoff:
                parsed.append((dt, r))
        for dt_i, ri in parsed:
            if dt_i > obs_limit:
                continue
            stance_i = float(ri.get("stance", 0.0))
            if abs(stance_i) < 0.30:
                continue
            sid = str(ri.get("source_id") or "unknown")
            contested = False
            for dt_j, rj in parsed:
                if rj is ri or dt_j < dt_i or (dt_j - dt_i).total_seconds() > tau_hours * 3600.0:
                    continue
                if str(rj.get("source_id") or "unknown") == sid:
                    continue
                if rj.get("evidence_class") == "opinion":
                    continue
                stance_j = float(rj.get("stance", 0.0))
                if (stance_i > 0) != (stance_j > 0) and abs(stance_j) >= 0.25:
                    contested = True
                    break
            c_pair = counts.setdefault(sid, [0, 0])
            c_pair[1] += 1
            total_claims += 1
            if contested:
                c_pair[0] += 1
                total_contested += 1

    global_rho = (total_contested / total_claims) if total_claims else 0.5
    return {
        sid: (c_n + prior_k0 * global_rho) / (n + prior_k0)
        for sid, (c_n, n) in counts.items()
    }


def run_study_c_falsification_gate(
    pools: Sequence[dict[str, Any]],
    *,
    tau_hours: float = 48.0,
    m0: float = 1.0,
) -> dict[str, Any]:
    """Compute uncontested-silence surprise U_i(48h) and test sign-accuracy lift."""
    u_vals: list[float] = []
    correct_vals: list[int] = []
    for pool in pools:
        t_eval = str(pool["t_eval"])
        outcome = int(pool["outcome"])
        rho_map = estimate_rebuttal_propensity(pools, as_of=t_eval, tau_hours=tau_hours)
        rows = _filter_zero_leakage(pool.get("sources", []), t_eval, pool.get("outcome_cutoff"))
        parsed = [(dt, r) for r in rows if (dt := _parse_iso(r.get("published_date"))) is not None]
        for dt_i, ri in parsed:
            if ri.get("evidence_class") not in ("reported_fact", "cited_probability", "cited_share"):
                continue
            n_after = sum(1 for dt_j, _ in parsed if dt_j > dt_i)
            if n_after < 3:
                continue
            stance_i = float(ri.get("stance", 0.0))
            if stance_i == 0.0:
                continue
            sid = str(ri.get("source_id") or "unknown")
            rho_s = rho_map.get(sid, 0.5)
            m_opp = sum(
                float(rj.get("evidence_weight") or 0.6)
                for dt_j, rj in parsed
                if dt_j > dt_i
                and (dt_j - dt_i).total_seconds() <= tau_hours * 3600.0
                and rj.get("evidence_class") != "opinion"
                and (float(rj.get("stance", 0.0)) > 0) != (stance_i > 0)
            )
            u_i = rho_s * (1.0 - math.exp(-1.0)) * math.exp(-m_opp / m0)
            u_vals.append(u_i)
            correct_vals.append(1 if ((stance_i > 0) == (outcome == 1)) else 0)

    n = len(u_vals)
    if n < 5:
        return {
            "n_eligible_claims": n,
            "passed_gate": False,
            "reason": "insufficient_sample_for_falsification_gate",
        }
    mean_u = sum(u_vals) / n
    mean_y = sum(correct_vals) / n
    cov = sum((u - mean_u) * (y - mean_y) for u, y in zip(u_vals, correct_vals))
    var_u = sum((u - mean_u) ** 2 for u in u_vals)
    slope = cov / var_u if var_u > 1e-12 else 0.0
    se = math.sqrt(max(1e-12, sum((y - (mean_y + slope * (u - mean_u))) ** 2 for u, y in zip(u_vals, correct_vals)) / max(1, n - 2)) / max(1e-12, var_u))
    z_stat = slope / se if se > 0 else 0.0
    return {
        "n_eligible_claims": n,
        "slope": round(slope, 5),
        "z_stat": round(z_stat, 3),
        "passed_gate": bool(slope > 0.0 and z_stat >= 1.96),
    }


# ── Synthetic Dataset Generator (Local Self-Test) ─────────────────────────────


def build_synthetic_pools(n_predictions: int = 24, seed: int = 7) -> list[dict[str, Any]]:
    """Deterministic synthetic pools with echo bursts + multi-mechanism corroboration."""
    rng = random.Random(seed)
    base_dt = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    pools: list[dict[str, Any]] = []
    for i in range(n_predictions):
        outcome = 1 if (i % 2 == 0) else 0
        sign = 1.0 if outcome == 1 else -1.0
        t_start = base_dt + timedelta(days=i * 3)
        t_eval = (t_start + timedelta(days=2)).strftime("%Y-%m-%dT12:00:00Z")
        resolved_at = (t_start + timedelta(days=3)).strftime("%Y-%m-%dT12:00:00Z")

        # 1 echoed burst (5 copies of the same wire/poll) + 2 genuinely independent mechanisms
        emb_burst = [1.0 if k == 0 else 0.0 for k in range(8)]
        emb_fact = [1.0 if k == 1 else 0.0 for k in range(8)]
        emb_off = [1.0 if k == 2 else 0.0 for k in range(8)]

        sources: list[dict[str, Any]] = []
        for copy_idx in range(5):
            sources.append({
                "stance": sign * 0.50,
                "certainty": 0.7,
                "credibility_weight": 1.0,
                "relevance_score": 0.8,
                "evidence_weight": 1.0,
                "evidence_class": "reported_fact",
                "published_date": (t_start + timedelta(hours=copy_idx)).strftime("%Y-%m-%dT%H:00:00Z"),
                "published_date_source": "pushed",
                "added_at": (t_start + timedelta(hours=copy_idx)).strftime("%Y-%m-%dT%H:00:00Z"),
                "source_id": f"telegram_echo_{copy_idx}",
                "embedding": emb_burst,
                "claims_detail": [{
                    "claim": "Echoed wire report",
                    "stance": sign * 0.50,
                    "certainty": 0.7,
                    "claim_strength": 0.8,
                    "evidence_class": "reported_fact",
                    "voice": {"kind": "wire", "attributed_to": "Reuters"},
                }],
            })

        # Independent corroboration on 75% of true-signal pools
        if rng.random() < 0.75:
            sources.append({
                "stance": sign * 0.55,
                "certainty": 0.8,
                "credibility_weight": 1.0,
                "relevance_score": 0.9,
                "evidence_weight": 4.0,
                "evidence_class": "cited_probability",
                "published_date": (t_start + timedelta(hours=18)).strftime("%Y-%m-%dT%H:00:00Z"),
                "published_date_source": "feed",
                "added_at": (t_start + timedelta(hours=18)).strftime("%Y-%m-%dT%H:00:00Z"),
                "source_id": "polymarket_ref",
                "embedding": emb_fact,
                "claims_detail": [{
                    "claim": "Market implies high odds",
                    "stance": sign * 0.55,
                    "certainty": 0.8,
                    "claim_strength": 0.9,
                    "evidence_class": "cited_probability",
                }],
            })
            sources.append({
                "stance": sign * 0.45,
                "certainty": 0.7,
                "credibility_weight": 1.0,
                "relevance_score": 0.8,
                "evidence_weight": 1.0,
                "evidence_class": "reported_fact",
                "published_date": (t_start + timedelta(hours=30)).strftime("%Y-%m-%dT%H:00:00Z"),
                "published_date_source": "feed",
                "added_at": (t_start + timedelta(hours=30)).strftime("%Y-%m-%dT%H:00:00Z"),
                "source_id": "official_spokesperson",
                "embedding": emb_off,
                "claims_detail": [{
                    "claim": "Ministry confirmed statement",
                    "stance": sign * 0.45,
                    "certainty": 0.7,
                    "claim_strength": 0.8,
                    "evidence_class": "reported_fact",
                    "voice": {"kind": "institution", "attributed_to": "Ministry of Defense"},
                }],
            })

        pools.append({
            "prediction_id": f"syn-{i:03d}",
            "t_eval": t_eval,
            "resolved_at": resolved_at,
            "outcome": outcome,
            "claim_created_at": (t_start - timedelta(days=5)).strftime("%Y-%m-%d"),
            "claim_deadline": (t_start + timedelta(days=30)).strftime("%Y-%m-%d"),
            "sources": sources,
        })
    return pools


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-leakage burst collapse & Delta I_eff benchmark.")
    parser.add_argument("--pools", type=Path, help="Path to exported daatan pools JSONL.")
    parser.add_argument("--pairs-csv", type=Path, help="Path to retro689 pairs.csv.")
    parser.add_argument("--manifold-holdout", type=Path, help="Locked zero-shot Manifold snapshots JSONL.")
    parser.add_argument("--polymarket-holdout", type=Path, help="Locked zero-shot Polymarket snapshots JSONL.")
    parser.add_argument("--synthetic", action="store_true", help="Run on deterministic synthetic benchmark pools.")
    parser.add_argument("--bootstrap-iters", type=int, default=2000)
    args = parser.parse_args(argv)

    if args.synthetic:
        pools = build_synthetic_pools()
    elif args.pools and args.pools.exists():
        pools = _load_jsonl(args.pools)
    else:
        parser.error("Provide --pools <path> or --synthetic")
        return 2

    report: dict[str, Any] = {
        "mode": "synthetic" if args.synthetic else "exported_pools",
        "n_pools": len(pools),
        "study_a_echo_density": run_study_a_echo_density(pools),
        "study_b_walk_forward": run_walk_forward_ablation(pools, n_bootstrap=args.bootstrap_iters),
        "study_c_silence_gate": run_study_c_falsification_gate(pools),
    }
    if args.pairs_csv:
        report["study_a_retro689_pairs"] = evaluate_retro689_pairs(args.pairs_csv)

    # Locked zero-shot holdout evaluation (NEVER tunes eta on Manifold/Polymarket)
    frozen_eta = report["study_b_walk_forward"]["arm3b_delta_i_eff"]["final_eta"]
    for label, holdout_path in (
        ("manifold_holdout_locked", args.manifold_holdout),
        ("polymarket_holdout_locked", args.polymarket_holdout),
    ):
        if holdout_path and holdout_path.exists():
            h_pools = _load_jsonl(holdout_path)
            h_res: dict[str, Any] = {}
            for arm in ("arm0_baseline", "arm2_burst_only", "arm3b_delta_i_eff"):
                pids, probs, ys = [], [], []
                for p in h_pools:
                    pr = score_pool_arm(p, arm=arm, eta=frozen_eta if arm == "arm3b_delta_i_eff" else 0.0)
                    if pr is not None and "outcome" in p:
                        pids.append(str(p.get("prediction_id", "")))
                        probs.append(pr)
                        ys.append(int(p["outcome"]))
                m = murphy_decomposition(probs, ys)
                ci = cluster_bootstrap_ci(pids, probs, ys, n_iter=args.bootstrap_iters)
                h_res[arm] = {
                    "n_scored": len(probs),
                    "brier": round(m["brier"], 5),
                    "brier_ci95": [round(ci[0], 5), round(ci[1], 5)],
                    "clipped_log_loss": round(clipped_log_loss(probs, ys), 5),
                    "frozen_eta": frozen_eta if arm == "arm3b_delta_i_eff" else 0.0,
                }
            report[label] = h_res

    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
