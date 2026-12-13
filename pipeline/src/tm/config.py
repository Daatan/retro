from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path
from typing import Literal

from tm.model_registry import registry
from tm.model_roles import default_model, default_param


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openrouter_api_key: str = ""
    brave_api_key: str = ""

    # The *_model defaults that name a role come from pipeline/models.yaml (retro#1102): the
    # registry holds the id, the env still wins over it. The notes below are their history.
    #
    # Region-explicit (retro#548): bare model IDs used to fall back to whatever
    # region boto3 resolved, silently — CloudWatch showed these bare defaults
    # landing on us-east-1 in practice, so `us.` here is a no-op for current
    # behavior, just makes it deliberate instead of accidental.
    gatekeeper_model: str = Field(default_factory=default_model("gatekeeper"))
    # retro#778 (2026-09-08 dilemma): was Nova Lite. The live oracle-api service has
    # overridden this to Haiku since 2026-07-12 (via the systemd drop-in below) after
    # Nova Lite's `fact_signal` sign-mismatch regression; the batch/atlas lane
    # (truthmachine.service, no override) inherited every later Nova regression this
    # same rater kept failing (retro#770 v13, retro#774 v14) with nothing checking for
    # it. Measured this session: batch call volume is ~2-3% of live's
    # (`data/progress.json`: 2,009/2,093 matrix cells over ~92 days vs. live's ~940
    # Haiku calls/day) — Mark's call was to converge both lanes onto one model/prompt
    # unless that is expensive, and at this volume ratio it isn't. IAM already allows
    # Haiku from `truthmachine-ec2-role` (infra/iam/README.md §4), so this is a pure
    # config change. Accepted cost: batch stops producing Nova Lite rows, so the
    # Nova-vs-Haiku rater-disagreement signal (`confusion_flags.py`) disappears from
    # prod — a real trade Mark chose to make, not an oversight.
    #
    # retro#921: Claude Haiku 5.5 (was Haiku 4.5), with adaptive thinking ON. Without it 5.5
    # inverted the sign on negated questions ("X will NOT happen"): 31% correct on the
    # twin-consistency check vs 100% with thinking (4.5: 76%); thinking costs ~2x completion
    # tokens and ~+5 s per call, against ~9x lower list price.
    extractor_model: str = Field(default_factory=default_model("extractor"))
    # Output cap for one extractor call (retro#911). A thinking model spends part of it on
    # reasoning (Gemini 3.8 Flash hit finish_reason=length at 2200 in the retro#909 re-test;
    # Haiku 5.5 thinking uses ~2.7k completion tokens per article), so it was raised together
    # with EXTRACTOR_MODEL (retro#921). A cap is a ceiling, not a cost. The default is the extractor
    # role's max_tokens in pipeline/models.yaml (retro#1102 step 3b); the env still wins.
    extractor_max_tokens: int = Field(default_factory=default_param("extractor", "max_tokens"))
    # Let Haiku 5.x reason before answering (llm.complete_structured ``thinking``). No effect on
    # other models. Turning it off needs extractor_max_tokens back near 2200 only for speed.
    extractor_thinking: bool = True
    # retro#1180: how hard a Gemini extractor thinks (litellm `reasoning_effort`, which it maps to
    # Gemini's thinking level). "low" because live /forecast has a 35 s per-article cap and daatan's
    # interactive estimate waits 19 s: at the model default, 3.8 Flash ran p50 15 s / p90 25 s on
    # the #909 fixture (Haiku 5.5: 8.5 / 11.8), 4.2% of calls over 35 s. At "low" it passed the
    # same gate and the negation-twin check at p50 5.1 s / p90 7.4 s, 0.1% over 35 s. Sent to
    # `gemini` ids only (llm._set_reasoning_effort); empty = send nothing (the model default).
    extractor_reasoning_effort: str = "low"
    # Batch aggregator (aggregator.py). Followed extractor_model until retro#911; pinned to
    # the same Haiku ID so the split changes nothing, and the extractor can now move alone.
    aggregator_model: str = Field(default_factory=default_model("aggregator"))
    ground_truth_model: str = "bedrock/us.amazon.nova-lite-v1:0"

    # retro#688 — per-event extractor override for threshold-shaped batch events, where
    # a number decides the stance ("Brent crude oil exceeds $100/barrel"). PR#671
    # (retro#664 P1) measured Nova Lite returning +0.00 on every between-bounds numeric
    # case and inverting both tone traps; Phase 4's E3a (THRESHOLD_PRICING_ENABLED) needs
    # usable batch rows on exactly that class. `archetype.is_threshold_shaped` decides
    # which events qualify and says why it is a bool rather than daatan's four-way
    # claim_archetype.
    #
    # EMPTY = OFF, and that is the shipped default: merging retro#688 changes no
    # behaviour. The batch tree self-syncs to origin/main and re-execs every cycle
    # (infra/ec2_run.sh), so a non-empty default here would be a live cost change within
    # ~5 minutes of merge, unmeasured. Turning it on is one line in the box's
    # ~/truthmachine/.env (which ec2_run.sh sources into the environment) — the batch
    # equivalent of the live lane's oracle-api drop-in:
    #
    #   THRESHOLD_EXTRACTOR_MODEL=bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0
    #
    # The live lane is unaffected either way: it passes its own `model=` per request and
    # is already on Haiku via infra/oracle-api.service.d/extractor-model.conf.
    threshold_extractor_model: str = ""

    # Kill-switch for Bedrock/Anthropic prompt caching (llm.py::complete_structured's
    # cached_prefix). Verified ON: smoke_test_prompt_cache.py confirmed reliable
    # cache_read/cache_creation token accounting against live Bedrock for Nova Micro
    # (gatekeeper) and the live Haiku extractor override, using the real prompts and
    # schemas (not synthetic ones) — 4/4 clean runs each, ~90-93% of input tokens
    # landing in the cached prefix. See docs/PROMPT_CACHING.md for the full results
    # and the one unrelated finding (a pre-existing Nova Lite JSON-formatting quirk,
    # independent of caching) surfaced while verifying this.
    enable_prompt_cache: bool = True

    # retro#894: send the extractor's cache block on 1-article requests too. retro#564 Fix #1
    # stopped sending it there ("a lone article has no second call inside the 5-min TTL to read
    # the write") — but every extractor call system-wide shares the same ~22.8k-token prefix
    # (schema system message + PROMPT_PREFIX), so a news-indexer push can read what the
    # previous push / batch call wrote. Measured 09-26→10-02 (retro#849 comment): simulated
    # push hit rate ~58% vs a 21.7% break-even, ~$1.2/day; worst case (no reads) −$0.73/day.
    # Default ON (Mark approved 2026-10-03). Rollback without a deploy: set
    # EXTRACTOR_CACHE_SINGLE_ARTICLE=false in the oracle-api drop-in / box .env and restart —
    # the prefix is then prepended to the prompt uncached, exactly the retro#876 behaviour.
    # Either way the instructions are always sent (retro#876). No effect when
    # enable_prompt_cache is off or the model isn't cache-capable (llm.py falls back to one
    # flat string that still contains the prefix).
    extractor_cache_single_article: bool = True

    # retro#906: TTL of the prompt-cache block. "" (default) keeps the plain
    # {"type": "ephemeral"} block, i.e. Bedrock's 5-minute cache, byte-identical to before.
    # "1h" asks for the 1-hour cache: a write costs 2x base input instead of 1.25x, but the
    # ~9% of extractor calls that arrive 5-60 min after the previous one read the prefix
    # instead of re-writing it (measured 2026-10-05: ~54 writes/day of the ~22.8k prefix).
    # litellm forwards the ttl only to Claude 4.5+ on Bedrock and drops it for every other
    # model (Nova), so the gatekeeper is unaffected. Enable with PROMPT_CACHE_TTL=1h in the
    # oracle-api drop-in; unset it and restart to roll back. Tried 2026-10-06..09 and rolled
    # back: Haiku prefix writes did not fall (retro#906), so "" is what runs.
    prompt_cache_ttl: str = ""

    # Magnitude ceiling for a PRECURSOR fact (`is_occurrence=false`): the largest
    # |fact_signal| a fact that merely precedes the event may carry. The extractor
    # prompt has taught this number since the fact lane shipped, but a prompt is
    # guidance — enforce_precursor_cap (extractor.py) is what makes it true. Lives
    # here, not in the prompt, because magnitude is estimator policy: the same
    # numbers-out-of-prompts direction as the evidence_class weight table
    # (forecast_api/config.py) and retro#354's D1. Value is the prompt's own
    # literal, changed only by a deliberate policy decision. See retro#367.
    fact_signal_precursor_cap: float = 0.3

    # ── decider-statement facet caps (retro#354 D2c, ship inert) ─────────────
    # A decider statement of intent scores as a precursor today — same
    # `enforce_precursor_cap` (0.3) as any physical precursor, symmetric for an
    # announcement ("we will act") and a denial ("we will not"). D2's design
    # calls for splitting that into two independently-calibrated magnitudes once
    # `facet` (retro#483/#485) has accrued enough real announcement/denial rows
    # to refit against — that refit is #486, explicitly not this issue. These
    # two constants exist so the code is facet-keyed and #486 has somewhere to
    # write a real number; both default to today's symmetric
    # `fact_signal_precursor_cap` so introducing them changes no output. Same
    # "ship inert, calibrate later" pattern as `max_source_share` /
    # `cluster_downweight_exponent`. NOT YET enforced anywhere — #486's job.
    decider_statement_announcement_cap: float = 0.3
    decider_statement_denial_cap: float = 0.3

    # ── interested-party stance (retro#368, lane-soundness F20) ──────────────
    # Magnitude ceiling for a claim the extractor marked `verified=false` — the
    # dominant fact is only ASSERTED by an interested party, not independently
    # reported. The prompt's interested-party rule caps certainty at 0.5 while
    # explicitly saying "full stance magnitude still applies"; but a vote's
    # location in the pool is stance ALONE (`stance_to_prob = (stance+1)/2`,
    # aggregation.py), so a certainty-only discount is weight-only and cancels
    # under normalization. This is the location-side half. The weight-side half
    # — enforcing the certainty cap the prompt already promises, violated on
    # 30.3% of live unverified rows — is retro#378.
    #
    # Keyed on `verified` DIRECTLY, not on an inferred signature. The issue
    # originally proposed keying on high-|stance| + low-certainty; the prod audit
    # (2026-08-01, retro#368) killed that: |stance| and certainty are strongly
    # COUPLED on unverified rows (corr +0.68, vs +0.79 on verified), unverified
    # rows sit LOWER on both axes, and the proposed key fired on 1 row in 1,418
    # — which was verified=true. No threshold in the sweep was both precise and
    # material.
    #
    # Same policy-lives-in-config placement as fact_signal_precursor_cap above:
    # the model judges WHETHER the fact is independently reported, code decides
    # how far an unverified assertion may push the estimate.
    interested_party_stance_cap: float = 0.3

    # ── interested-party certainty (retro#378, lane-soundness F20 weight half) ─
    # The other axis of the same rule. The prompt has taught `certainty ≤ 0.5` on
    # an unverified interested-party claim for months and nothing in code checked
    # it: measured on prod 2026-08-01/02, 56 of 185 `verified=false` rows — 30.3%
    # — carry certainty above it, max 0.733, ten sitting at exactly 0.70 with avg
    # |stance| 0.76. That is a FLOOR on the per-claim rate, not the rate: the
    # stored value is the article-level reduction while `verified` comes from the
    # dominant claim, so a lone over-cap claim diluted by in-contract siblings is
    # invisible to that count.
    #
    # Unlike interested_party_stance_cap above, this is NOT a new policy number:
    # it is the prompt's own literal (0.5), so the two cannot drift — pinned by
    # test_extractor_prompt.py. Same F9 shape: the prompt keeps teaching the rule
    # so the model still produces good numbers unaided, and code stops trusting
    # that it did.
    interested_party_certainty_cap: float = 0.5

    # ── decider-intent stance cap (retro#518, F20 sibling) ───────────────────
    # A decider's own stated future intent ("we will act" / "we will not") is a
    # capped precursor in the fact lane — enforce_precursor_cap clamps its
    # fact_signal to ±0.3 — but voted at FULL magnitude in the stance lane, the
    # lane that prices forecasts: F20 above keys on `verified=false`, and a
    # decider's on-record statement is usually verified true (it demonstrably
    # happened) or unjudged. Prod audit 2026-08-15: of 119 pool rows with
    # `is_occurrence=false` and facet announcement/denial, 71 (60%) voted above
    # 0.3, max |0.85| — every one against a fact lane already capped at ±0.3
    # (the Netanyahu/Le Monde asymmetry, elections#141). Value deliberately
    # equals fact_signal_precursor_cap (decision on retro#518, 2026-08-15): the
    # audit found violations of the stance prompt's own expectations/threats
    # contract, not evidence for a stricter number. A SEPARATE constant from
    # decider_statement_announcement/denial_cap above — those are FACT-lane
    # knobs reserved for #486's facet refit; this is stance-lane policy.
    decider_intent_stance_cap: float = 0.3

    # ── cited_probability provenance (retro#369, lane-soundness F4) ──────────
    # `cited_probability` carries the highest class weight (4.0) and forces
    # certainty, with no check on WHO produced the number: one sentence of "a
    # market prices this at 80%" in any article we crawl buys the strongest
    # evidence class in the system. The allowlist is what may claim that
    # provenance — venues whose figure a reader could go and verify. PERMANENT:
    # R5's provenance axis was rejected on 2026-08-10 (retro#479, closing #402) —
    # `evidence_class` stays a flat 5-class enum, so this list is the end state,
    # not a stopgap awaiting a field. Still do not grow it into a general source
    # registry: it exists to answer "could a reader verify this figure", which is
    # a much shorter list than "is this outlet any good".
    #
    # Matched case-insensitively on word boundaries against the claim's verbatim
    # `quote`. Seeded from what the live pool actually cites (prod audit
    # 2026-08-01: Opta 5 rows, Kalshi 4, Polymarket 1) plus the two integrated
    # markets and the standard national pollsters.
    cited_probability_source_allowlist: list[str] = [
        # prediction markets — already integrated, independently checkable
        "Polymarket", "Kalshi", "Metaculus", "PredictIt", "Betfair", "Smarkets",
        # named forecasting models / stats providers
        "Opta", "FiveThirtyEight", "538", "Silver Bulletin", "Elo",
        # market-implied rate-decision odds (retro#870). The tool name only:
        # bare "CME" or "futures pricing" names no checkable figure.
        "FedWatch",
        # named pollsters
        "Gallup", "Ipsos", "YouGov", "Siena", "Quinnipiac", "Marist",
        "Rasmussen", "Morning Consult", "Pew", "Datafolha", "Angus Reid",
    ]
    # Whether the demotion is APPLIED. Off = shadow: the check runs and logs
    # `event=anchor_provenance_unattributed` on every claim it would demote, but
    # the class is left alone. Same compute-but-don't-use shape as the
    # credibility shadow lane.
    # ENFORCED since 2026-08-01 (retro#369). Shipped in shadow first (PR #376) so
    # the firing rate and the cited sources could be measured on live traffic
    # before the demotion target was picked; the R8 cases named on the issue
    # (B5/B6/B9) were regenerated in the same commit that flipped this.
    anchor_provenance_enforced: bool = True
    # What an unattributed cited_probability becomes once enforcement is on.
    # DECIDED 2026-08-01 on retro#369: `reporting` (0.6) — "we cannot check who
    # produced this figure, so it is ordinary hedged coverage". The rejected
    # alternative was `cited_share` (1.5), which would have kept a premium above
    # `reported_fact` (1.0) on an uncheckable number — i.e. left B6's finding
    # standing, that quoting a fake figure is the cheapest way past the
    # source-trust defence. Because the demotion is a class relabel, it also stops
    # resolve_stance_certainty rewriting stance from the figure (that rewrite
    # keys on cited_probability — retro#362), which is the actual attack in R8
    # case B9.
    # Typed as the Literal rather than a bare str on purpose: a typo here would
    # otherwise put an unknown label on a claim and silently fall through to
    # evidence_class_weight_default, breaking the "evidence_class is a Literal of
    # five keys, pydantic rejects anything else at extraction time" invariant the
    # api-side weight table documents. This way a bad value fails at startup.
    unattributed_probability_class: Literal[
        "reported_fact", "cited_probability", "cited_share", "reporting", "opinion",
    ] = "reporting"

    # Optional: override API base/key (for Ollama or other OpenAI-compatible backends)
    model_api_base: str = ""
    model_api_key: str = ""

    aws_region: str = "us-east-1"

    # Daatan/platform#69: Vertex AI location for Claude models (`vertex_ai/claude-*`) only. Empty
    # (the default) adds nothing to any request, so litellm uses VERTEXAI_LOCATION, which the
    # relevance-model-vertex.conf drop-in sets to `global` for Gemini. A separate knob because
    # VERTEXAI_LOCATION is process-wide: pointing it at a regional endpoint for Claude would move
    # /relevance's Gemini with it, and 3.5 Flash-Lite is served from `global` only. Set by the
    # vertex-claude-*.conf drop-ins (infra/oracle-api.service.d/), not by any code default.
    claude_vertex_location: str = ""

    data_dir: Path = Path("/app/data")
    vault_dir: Path = Path("")  # empty = data_dir/vault2 (avoids root-owned vault/)

    @property
    def atlas_dir(self) -> Path:
        return self.data_dir / "atlas"

    @property
    def events_dir(self) -> Path:
        return self.data_dir / "events"

    @property
    def sources_dir(self) -> Path:
        return self.data_dir / "sources"

    @property
    def progress_file(self) -> Path:
        return self.data_dir / "progress.json"


# Read and check pipeline/models.yaml whatever the env sets (retro#1102). The default factories
# above run only for a setting the env leaves unset: on a box whose drop-ins set every role (the
# batch unit does) a broken file would otherwise import fine and fail later, wherever a role is
# first read.
registry()
settings = Settings()
# What the env (or `.env`) set when the settings were built, before anything assigned a field:
# the `source` of the event=model_config startup line (tm/model_roles.py). `model_fields_set`
# itself also records later assignments.
SET_AT_START = frozenset(settings.model_fields_set)
