"""The deterministic guard chain, one copy for both extraction lanes (retro#1118).

Every extraction runs the same ordered list of ``enforce_*`` / ``audit_*`` / ``flag_*`` checks
from :mod:`tm.extractor`, in two places:

* the live lane, ``forecast_api.forecaster._process_article`` (``/forecast``);
* the batch lane, :func:`tm.runner.run_article` (``truthmachine.service``).

Each lane used to carry its own hand-written copy of the chain, and the copies drifted: retro#553
(a guard live on one lane only) and PR#610 (``audit_fact_signal_sign_mismatch`` wired into the
batch lane only, although it was sized on live rows). Both lanes now call
:func:`apply_guard_chain`. A lane skips a step only when :data:`LANE_EXCLUSIONS` names it with a
reason, and ``api/tests/test_guard_chain_parity.py`` fails on any guard in ``tm.extractor`` that
is neither in :data:`GUARD_CHAIN` nor in :data:`ARTICLE_LEVEL_GUARDS`.

Each step resolves its guard on ``tm.extractor`` at call time, never at import, so
``monkeypatch.setattr(tm.extractor, "enforce_…", …)`` still reaches it. No step catches
exceptions: an error propagates to the lane, which handles it exactly as before (live: the
article becomes ``extract_error``; batch: the cell is marked failed).
"""
from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Callable, NamedTuple, Optional

from . import extractor as _x
from .models import PredictionExtraction

Predictions = list[PredictionExtraction]


class Lane(str, enum.Enum):
    LIVE = "live"    # forecast_api.forecaster._process_article — /forecast
    BATCH = "batch"  # tm.runner.run_article — truthmachine.service


@dataclass(frozen=True)
class GuardContext:
    """What the chain may read besides the predictions. Each lane fills it from its own inputs.

    ``event_name`` is the question on the live lane and the event's name on the batch lane.
    ``event_description`` is what ``audit_quote_provenance_mismatch`` compares quotes against:
    live passes ``resolution_criteria or question``, batch the event's description.
    The ``claim_*`` fields exist on the live lane only; batch leaves them None.
    """
    article_date: Optional[str]
    event_name: str
    event_description: str
    url: Optional[str]
    text: str
    claim_deadline: Optional[str] = None
    claim_direction: Optional[str] = None
    claim_created_at: Optional[str] = None
    claim_archetype: Optional[str] = None


class GuardStep(NamedTuple):
    name: str  # the tm.extractor function this step calls
    run: Callable[[Predictions, GuardContext], Predictions]


def _flag_claim_stance_sign_conflicts(p: Predictions, c: GuardContext) -> Predictions:
    # Observability only (retro#298). Both lanes always called it for its log lines and ignored
    # its return value; keep doing exactly that.
    _x.flag_claim_stance_sign_conflicts(p)
    return p


# Order matters. Why each step sits where it does (the full story is at each guard's definition
# in tm/extractor.py and in docs/ORACLE_VARIABLES.md):
GUARD_CHAIN: tuple[GuardStep, ...] = (
    # Log-only, on the model's raw output, before anything below rewrites stance/settled (retro#298).
    GuardStep("flag_claim_stance_sign_conflicts", _flag_claim_stance_sign_conflicts),
    # Before any date is compared, redo relative dates ("on Friday") in code: a +/-1 day miss
    # against a date ON the deadline flips the sign (retro#267).
    GuardStep("enforce_relative_date_resolution",
              lambda p, c: _x.enforce_relative_date_resolution(p, c.article_date)),
    # A quoted betting price sets the stance (retro#1252). Before every correction below, so
    # the date checks and the caps have the last word on it.
    GuardStep("enforce_betting_price", lambda p, c: _x.enforce_betting_price(p)),
    # The model reports the date; arithmetic decides the sign.
    GuardStep("enforce_deadline_arithmetic",
              lambda p, c: _x.enforce_deadline_arithmetic(p, c.claim_deadline, c.claim_direction)),
    # A settlement must be anchored to a date the outcome occurred. After deadline arithmetic, so
    # settled-but-weak stances keep their sign correction. claim_created_at (retro#704) is None on
    # the batch lane: a retroactive event has no question-creation date, and None fails open, as
    # it did when batch passed two arguments.
    GuardStep("enforce_settlement_event_date",
              lambda p, c: _x.enforce_settlement_event_date(p, c.article_date, c.claim_created_at)),
    # A figure dated after the article is a forecast, not an observation (retro#935).
    GuardStep("enforce_quantity_observed_date",
              lambda p, c: _x.enforce_quantity_observed_date(p, c.article_date)),
    # Precursor facts capped at |0.3| (retro#367), before anything reads fact_signal.
    GuardStep("enforce_precursor_cap", lambda p, c: _x.enforce_precursor_cap(p)),
    # cited_probability must name a checkable source (retro#369). Before the interested-party
    # caps, so their log lines carry the resolved class.
    GuardStep("enforce_anchor_provenance", lambda p, c: _x.enforce_anchor_provenance(p)),
    # An interested party's unverified assertion: stance cap (retro#368), certainty cap (retro#378).
    GuardStep("enforce_interested_party_stance_cap",
              lambda p, c: _x.enforce_interested_party_stance_cap(p)),
    GuardStep("enforce_interested_party_certainty",
              lambda p, c: _x.enforce_interested_party_certainty(p)),
    # A decider's own stated future intent (retro#518).
    GuardStep("enforce_decider_intent_stance_cap",
              lambda p, c: _x.enforce_decider_intent_stance_cap(p)),
    # Two-named-actor questions: does the fact dyad agree with the stance sign (retro#401)?
    GuardStep("enforce_winner_entity_consistency",
              lambda p, c: _x.enforce_winner_entity_consistency(p, c.event_name)),
    # A settlement whose own fact lane points the other way is neutralised (retro#545). After
    # every demotion above, so rows they took out of the net stay out.
    GuardStep("enforce_settlement_fact_signal_agreement",
              lambda p, c: _x.enforce_settlement_fact_signal_agreement(p)),
    # An article cut off by a paywall casts no settlement vote (retro#1135). After the fact-lane
    # check, which reads settled rows only and must still neutralise a contradictory one.
    GuardStep("enforce_teaser_settlement", lambda p, c: _x.enforce_teaser_settlement(p, c.text)),
    # Log-only from here on. The same sign disagreement on any strong-stance claim (retro#602);
    # after the settled-only enforcement, so a neutralised row cannot also fire.
    GuardStep("audit_fact_signal_sign_mismatch", lambda p, c: _x.audit_fact_signal_sign_mismatch(p)),
    # retro#545 slice ii: a named actor missing from the fact dyad.
    GuardStep("audit_named_entity_dyad_mismatch",
              lambda p, c: _x.audit_named_entity_dyad_mismatch(p, c.event_name)),
    # retro#545: a "quote" that restates the question/event instead of article text.
    GuardStep("audit_quote_provenance_mismatch",
              lambda p, c: _x.audit_quote_provenance_mismatch(p, c.event_name, c.event_description)),
    # retro#770 class 3: settled=true at an extreme stance on an opinion URL.
    GuardStep("audit_settled_on_opinion_content",
              lambda p, c: _x.audit_settled_on_opinion_content(p, c.url)),
    # retro#590: a passed scheduled deadline with no event_date confirming the outcome.
    GuardStep("audit_scheduled_deadline_unconfirmed",
              lambda p, c: _x.audit_scheduled_deadline_unconfirmed(
                  p, c.article_date, c.claim_deadline, c.claim_archetype)),
    # retro#770 suggestion 3: a claim from a pushed lead-in fragment or teaser.
    GuardStep("audit_pushed_title_fragment",
              lambda p, c: _x.audit_pushed_title_fragment(p, c.url, c.text)),
)

# Steps a lane skips on purpose, each with its reason. Anything not listed here runs on both.
LANE_EXCLUSIONS: dict[Lane, dict[str, str]] = {
    Lane.LIVE: {},
    Lane.BATCH: {
        "enforce_deadline_arithmetic": (
            "needs claim_deadline/claim_direction; a retroactive batch event poses no single "
            "dated binary question with a direction (omitted from runner.py since retro#428)"
        ),
        "audit_scheduled_deadline_unconfirmed": (
            "needs claim_deadline/claim_archetype, which the batch per-event schema does not "
            "carry (retro#590)"
        ),
    },
}

# Guards in tm.extractor that are deliberately NOT chain steps. They judge the article as a whole,
# after the chain, from values the chain does not produce.
ARTICLE_LEVEL_GUARDS: dict[str, str] = {
    "audit_author_lean_sign_mismatch": (
        "compares author_lean with the article's claim-weighted stance, which only the live lane "
        "computes; called by forecaster._process_article after the chain (retro#326)"
    ),
}


def apply_guard_chain(predictions: Predictions, ctx: GuardContext, *, lane: Lane) -> Predictions:
    """Run every :data:`GUARD_CHAIN` step that ``lane`` does not exclude, in order."""
    skip = LANE_EXCLUSIONS[lane]
    for step in GUARD_CHAIN:
        if step.name not in skip:
            predictions = step.run(predictions, ctx)
    return predictions
