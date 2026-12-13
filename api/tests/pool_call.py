"""The optional arguments of `aggregate_pool`, switched off.

`aggregate_pool` has no defaults of its own (retro#1219): production fills every argument
from settings in `forecaster.pool_kwargs_for_ids`, and a default in the signature was a
second, different configuration that a direct caller got without asking.

A unit test of one rule still wants everything else off. `BARE_POOL` is that: no claim
context, no grouping, every optional rule disabled. These are the values the signature
used to default to, and they are NOT what production runs. A test that wants the production
configuration goes through `forecaster.pool_kwargs_for_ids`.

`aggregate_bare` is `aggregate_pool` over `BARE_POOL`, with the caller's arguments on top.
The rule-by-rule test files import it under the name `aggregate_pool`.
"""
from __future__ import annotations

from typing import Any, Optional

from forecast_api.aggregation import PoolAggregateResult, aggregate_pool

BARE_POOL: dict[str, Any] = dict(
    claim_direction=None,
    claim_deadline=None,
    settlement_event_dates=None,
    published_dates=None,
    claim_created_at=None,
    claim_archetype=None,
    settlement_revalidate=False,
    settlement_post_deadline_grace_days=14,
    settlement_event_agreement_days=-1,
    settlement_quality_floor=0.0,
    cluster_ids=None,
    cluster_downweight_exponent=0.0,
    event_key_ids=None,
    event_key_dependence_collapse=False,
    valve_weights=None,
    age_adjusted_weights=None,
    source_ids=None,
    max_source_share=1.0,
    harmonic_source_discount=False,
    source_strata_map=None,
    min_stratum_share=0.0,
    source_lineage_stratum_balance=False,
    evidence_window_lookback_days=-1,
    hazard_shadow_base_rate=None,
    hazard_shadow_half_life_fraction=0.5,
)


def aggregate_bare(*args: Any, **kwargs: Any) -> Optional[PoolAggregateResult]:
    return aggregate_pool(*args, **{**BARE_POOL, **kwargs})
