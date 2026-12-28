> **History, may be stale.** This is the former `ORACLE_VARIABLES.md`, moved here unchanged: a dated record
> of audits, decisions and measurements. Section numbers cited in code ("ORACLE_VARIABLES.md §9") are
> sections of this file. The current reference is [`ORACLE_VARIABLES.md`](./ORACLE_VARIABLES.md).

<!-- history-start -->
# Oracul math — variable audit and simplification plan

Audited 2026-07-08/09 against retro `1fb87ce3b` and daatan `d742ce90`. Written
as a read-only audit; §8 tracks what has shipped since. Companion to `TEMPORAL_MODEL_PLAN.md`
(the glide this document references is that plan's Stage 0, live in daatan since
2026-07-05). Production evidence cited below is from the 2026-07-08
investigation (Oracul host log + prod requote runs + public page JSON).

## 1. Why this document

The estimate pipeline has accumulated ~40 variables across four layers and two
repos. Several encode the same quantity more than once, three multiplicative
weight knobs answer one question, and the same "current AI estimate" lives in
five places that are allowed to disagree. Two of the 2026-07-08 production
incidents (invisible glide, the F-35 settled-banner-plus-52% contradiction) are
consequences of that redundancy, not of any single bug.

## 2. Inventory

### 2.1 Per-claim (extractor LLM — `pipeline/src/tm/extractor.py`, `models.py`)

| variable | scale | role | notes |
|---|---|---|---|
| `stance` | −1..1 | direction & strength of "event will happen" | pydantic-bounded, no clamping (out-of-range ⇒ article dropped) |
| `claim_strength` | 0..1 | linguistic confidence (0 = hedged, 1 = absolute) — the **source's** commitment to the claim | weight factor AND within-article claim weight. **Renamed from `certainty`** in Oracle 1.5 Phase 1 (retro#680): same elicited number, same elicitation text, a name that no longer also reads as the *reader's* confidence in its own interpretation — that second quantity is a separate field (`reader_confidence`, retro#681). retro#664's Kenya case is the evidence the two were being conflated: an unhedged span scored 0.30 because the reader was unsure, not because the source hedged. `certainty` stays populated as an alias for one schema cycle — on `ClaimDetail` (from `provenance.schema_version` 1.1) and in the pipeline's serialized extraction — so no stored row or consumer moves; the article-level reduction `avg_certainty` keeps its own name |
| `reader_confidence` | `{level: high\|medium\|low, trap: null\|negation\|numeric_comparison\|entity_or_event_mismatch\|tone_vs_content\|inference_needed\|conflicting_signals}`, optional | the **reader's** confidence in its own reading of the span — the other half of the `certainty` split | **EXPERIMENTAL, shadow** (Oracle 1.5 Phase 1, retro#681): populated, persisted, read by nothing. Deliberately not a scalar — verbalised LLM confidence clusters at 0.8–0.9 whatever the input, so a float would record the model's register rather than its difficulty; the trap enum is what a model can actually answer. Each trap name matches a detector that already exists (retro#657 negation, the PR#671 numeric cases, `ab_cases/stance_tone_conflation.json`, the dyad facets), so the self-flag is scoreable against an independent judge from day one. Independent of `claim_strength` by construction — a flat categorical span the reader misread is high strength, low level. Rolls up to `SourceSignal.reader_confidence_level` (the WORST level over the article's claims, not a mean) and `.reader_confidence_traps` (the distinct traps, collected). Phase 4 is where `low` rows are down-weighted and kept out of the credibility bill, and where settlement gains its second bar (`level = high`) |
| `report_kind` | `level` \| `change`, optional | does the quote report the standing **situation** or a **movement** in it | **EXPERIMENTAL, shadow** (Oracle 1.5 Phase 1, retro#686 — unparked from retro#673 §2): populated, persisted, read by nothing. "The rate is 8.75%" and "the rate was cut to 8.75%" carry the same `stance` toward *"above 8%?"* and are not the same evidence — a level restates a state a prior article may already have supplied, a change is new movement, and only the second is news the pool has not already counted. The prompt's disciplining test is semantic, not grammatical (*what would the sentence still tell you a month later*): verb tense reads "held the rate at 8.75%" as a change, which is backwards. Two members, not a scale — retro#673's own caveat is that each new graded field is a fresh site for the retro#394 pathology where a scalar collapses onto its band labels, and one bit cannot collapse. Omitted, not guessed, when the quote is neither (a pure expectation about the future). Per-claim with **no article-level rollup**, unlike `reader_confidence`: Phase 4 E3b reads it per claim — a level report measures the state directly and should reset the recency integrator rather than decay out of it — so an article-level reduction would answer a question nothing asks |
| `quantity` | `{value, unit, comparator: =\|<\|<=\|>\|>=\|between, value_hi, as_of}`, optional | the **number** the quote reports about the event, with the relation the ARTICLE asserts about it | **EXPERIMENTAL, shadow** (Oracle 1.5 Phase 1, retro#683 — unparked from retro#664's P2): populated, persisted, read by nothing. The model is asked for the FIGURE and never for the verdict: whether it clears the question's bar is arithmetic and is done in code (`tm.threshold_compare`), because PR#671 measured Nova Lite returning stance +0.00 on every between-bounds numeric case with three prompt sections already telling it to compare. That is why #664's P2 resolved as *the field, not another prompt fix*. Kept strictly apart from `quantitative_estimate`, which retro#362 narrowed to a cited PROBABILITY of the event — a share, count, rate or tonnage lands here and leaves that field null. Per-claim, **no article-level rollup**: an article can report several figures and reducing them would have to pick one with nothing asking it to. **Rater-dependent and the ONE caveat every consumer must carry:** measured exact `(value, unit, comparator)` on the numeric corpus, Haiku 4.5 scores 100% and Nova Lite 80%, and *every* Nova Lite error is `comparator` — a movement verb written as a bound ("accelerated to 4.1 percent" → `> 4.1`). Two prompt edits aimed at it made it worse and were reverted. Phase 2 must therefore gate on the **rater**, not on the field being filled |
| `tone` | `approve` \| `neutral` \| `alarm` | how the quote **feels** about what it reports — its own register, not its direction | **EXPERIMENTAL, shadow** (Oracle 1.5 Phase 1, retro#684 — unparked from retro#673): populated, persisted, read by nothing. The leak retro#326 and retro#657 keep patching by prompt is a *projection* problem — an evaluation being read as a direction — and no amount of "alarming tone is not stance direction" prose removes an axis the schema has no place to put. Eliciting it separately is what lets Phase 3 S4 project it out at rating time instead. Never moves `stance`, `claim_strength` or anything else: `alarm` at stance +1.0 is the combination the field exists for. Always answered, `neutral` included, so on a v10 row a null means the model did not answer rather than that the quote was even-handed — that distinction is the fill measurement. Kill criterion: >90% `neutral` on live rows |
| `voice` | `{kind: byline\|quoted_person\|institution\|wire\|unattributed, attributed_to?}`, optional | **whose assertion** the quote is | **EXPERIMENTAL, shadow** (Oracle 1.5 Phase 1, retro#684): populated, persisted, read by nothing. A wire report reprinted in thirty outlets is ONE observation, not thirty, and a minister quoted in an op-ed is the minister's claim rather than the columnist's — without this the Phase 3 S2 reception matrix has the wrong columns and counts outlets where it means to count sources. `attributed_to` is the half that makes a wire collapsible: it is the name the column keys on. The test is whose ASSERTION it is and not who it is ABOUT — a reporter's sentence describing a minister is `byline`. Deliberately **no cross-field validator** (unlike `quantity`): rejecting an `attributed_to` beside a `byline` would hand the drop guard a raise, and the guard nulls the whole object, trading a stray string for a lost `kind`. Rolls up to `SourceSignal` as the **dominant claim's**, the same claim `facet` and `verified` ride from. Kill criterion: >90% one `kind` |
| `grounds` | `{kind: event_observed\|authority_asserted\|market_or_poll_number\|expert_inference\|historical_base_rate\|writer_assertion, basis?}`, optional | what the quote's position **rests on** — the reason, not the direction | **ELICITATION WITHDRAWN v14 (retro#774).** The model is no longer asked for this and nothing extracted after 2026-09-02 carries it; the wire field and the stored values from 2026-08-31→09-02 remain readable. Withdrawn because asking for it cost `evidence_class`. Measured on prod over pool rows that carry an `extractor_prompt_version` — rows without one come from another lane and are 95% unclassified for unrelated reasons, so comparing by DATE rather than by version mixes them in and inflates the effect ~10x: **0.32% unclassified (35/10,945) pre-grounds → 4.26% (10/235) on v12+v13, ~13x**. Every unclassified claim falls back to `evidence_class_weight_unclassified_cap` (0.25, 4x below `reported_fact`). That 4.26% lands almost exactly on the **3.4% (Haiku) the v12 A/B itself predicted** — the number was known before v12d shipped, and clearing it was v12d's own stated success criterion, never measured. All 18 hard leaks logged in that window were `grounds.kind` members (13 `authority_asserted`, 5 `expert_inference`) against **zero** in the preceding 4.5 months, so v12d's rename to a non-colliding vocabulary was never the thing under test — prod had nothing to leak until the field shipped. The larger effect is silent **omission**, not the leak: the model answers the grounds question and drops the class one. Re-add only with (a) the `n_eff`-over-reasons consumer that justifies the cost and (b) a non-lexical fix for the collision — wording (v12a-c) and renaming (v12d) both failed. |
| *(no per-claim entry)* | — | the WHO / WHAT / SCOPE decomposition is **question-level**, not per-claim | retro#697's `claim_actor` / `claim_predicate` / `claim_scope` deliberately have no `ClaimDetail` counterpart, and the asymmetry against `tone`/`voice` above is the point: those are properties of a quote and so are per-claim with an article rollup, while these describe the event the question names — identical for every claim in the article and every article in the forecast. A per-claim copy would be N identical strings billed on every claim, and `settlement_semantic.ClaimSubject`, the consumer, wants exactly one per question. See the article-level table in §2.3 |
| `quantitative_estimate` | 0..1, optional | cited model/market probability of the event itself (never a vote share/seat count — those are `cited_share`) | overrides stance+certainty via `resolve_stance_certainty` ONLY when `evidence_class=cited_probability` (retro#362); that class carries the 4× premium — and, since retro#369, only if the claim's `quote` names a source on `cited_probability_source_allowlist` (`tm/config.py`); an unattributed figure is demoted by `enforce_anchor_provenance`, which also costs it the rewrite. **Enforced since 2026-08-01 (`anchor_provenance_enforced=True`, demotion target `reporting`).** |
| `settled` | bool | outcome reported as accomplished fact | feeds the ±0.94 settlement pin; a POSITIVE settlement is demoted unless dated — see `enforce_settlement_event_date` below; and a settlement whose `fact_signal` opposes its own stance is neutralised — see `enforce_settlement_fact_signal_agreement` |
| `event_date` | ISO date, optional | when the article says the event itself occurs/occurred | compared against `claim_deadline` by `enforce_deadline_arithmetic`; REQUIRED for a positive `settled`; for a NEGATIVE `settled` it carries the FORECLOSING event's date when the article dates it (the rival's win, the elimination — optional: time-expiry impossibilities stay undated) — see below |
| `event_date_reference` | text, optional | the article's verbatim relative expression behind `event_date` ("on Friday", "yesterday") | code redoes the calendar walk from it and overrides a disagreeing `event_date` (`enforce_relative_date_resolution`) — see below |
| `specificity` | 0..1, optional | **dead** — live extractor never emits it; defaults 1.0 | remove |
| `claim`, `quote` | text | provenance | — |

#### Deadline claims are decided by arithmetic, not by the LLM

A "by DATE" claim is settled by comparing two dates, and the extractor is unreliable at
exactly that — while failing *confidently*. Measured against the live prod model
(Haiku 4.5) on the forecast *"The Israeli parliament will be dissolved by July 15, 2026"*:

- Given the Guardian's *"the Knesset will dissolve **on Friday**"* (article dated Mon 2026-07-13),
  it returned **stance +1.0 / certainty 0.95 on 5 of 5 runs** — once rendering the claim as
  *"dissolved on Friday, July 15"*, snapping the weekday onto the deadline. That Friday was
  **July 17**: the claim was false, and the extractor was maximally confident it was true.
- Given Middle East Eye's article, which spells out *"July 17"* in plain text, the same model
  returned **−1.0 on 4 of 4 runs**. The only difference between a right and a wrong answer was
  whether the article had done the arithmetic for it.

So `claim_deadline` is now passed into the extractor prompt, the model reports `event_date`
(with relative references like "on Friday" resolved against the article's date), and
`enforce_deadline_arithmetic` in `extractor.py` does the comparison in Python:

    arrival  ("X happens BY D"):          event_date ≤ D → supports (+) ; after D → contradicts (−)
    survival ("X does NOT happen by D"):  mirrored

Only *confident* signals (|stance| ≥ 0.9 or `settled`) are corrected — a hedged "might slip
past the deadline" is a real judgement, not an arithmetic error. Magnitude and certainty are
preserved; only the sign moves. Every correction logs `event=deadline_arithmetic_override`.
Fail-open throughout: no deadline, no `event_date`, an unparseable date, or an unclassified
claim leaves the prediction exactly as the model returned it.

**The model still cannot resolve weekdays — so code does.** With the prompt above it
resolves "Friday" *and states the date*, which flips the Guardian case to −1.0 on 4 of 4 runs
(the incident is fixed). But it resolved it to **2026-07-18** — a Saturday, off by one; the sign
survived only because both 07-17 and 07-18 fall after the deadline, and a ±1-day error against a
date sitting *on* the deadline would still invert the answer. The prompt therefore also asks for
the verbatim expression (`event_date_reference`), and `enforce_relative_date_resolution` in
`extractor.py` redoes the calendar walk in Python, overriding a disagreeing `event_date` before
either date-consuming guard runs. Vocabulary is deliberately small — today/tonight/yesterday/
tomorrow and a weekday with an optional on/this/coming/last modifier; "next Friday" is skipped
on purpose (speakers disagree on its meaning), as is anything non-English. Every correction logs
`event=relative_date_override`; a reference never *creates* a missing `event_date` (settlement
gating stays anchored to a date the model itself asserted). Fail-open throughout.

#### A positive settlement must be dated — `enforce_settlement_event_date`

The 2026-07-15 Netanyahu false pin: *"Netanyahu will win the 2026 Israeli general election
and be appointed PM"* was pinned to 97%/settled by exactly two settlement-grade votes — a
jns.org opinion piece (*"Netanyahu secured a 64-seat Likud-led coalition, confirming his
electoral victory"*) and a Guardian claim (*"Netanyahu will serve out his full term"*) — both
describing the **sitting** government formed after the *previous* election, while the election
the claim asks about was scheduled for 2026-10-27 and hadn't happened. Both cleared the
stance/certainty gates (that guard targets *hedged* settlements, not *misattributed* ones),
and `settlement_min_sources=2` was satisfied because the two errors were correlated — raising
the count doesn't help against a narrative shared across outlets.

The tell: neither article dated the "outcome", because the outcome described wasn't this
question's. The prompt's "historical background is not settlement" rule is advisory, so —
mirroring `enforce_deadline_arithmetic` — `enforce_settlement_event_date` in `extractor.py`
enforces it deterministically. A `settled=true` claim with **positive** stance (the event
occurred) is demoted to ordinary evidence (keeps stance/certainty, loses the settlement bit,
logs `event=settlement_demoted`) when:

- it has no parseable `event_date` — an occurrence you cannot date is not this question's
  outcome; or
- its `event_date` falls **after the article's own date** — the article "reports" an outcome
  that hadn't happened when it was written (a scheduled event, not an accomplished fact).

**Negative** settlements ("became permanently impossible") date the **foreclosing** event
instead — the rival's win, the elimination, the death that made the outcome impossible — when
the article dates it; an impossibility that comes only from time expiring stays undated, so
the missing-date demotion applies to positive settlements only (a **future-dated** foreclosure
is demoted like any future-dated settlement: it's a schedule, not a fact). Because a
foreclosure date is *not* the claim-event's occurrence date, `enforce_deadline_arithmetic`
exempts settled negatives **on arrival claims** — running its comparison there would flip a
correct impossibility verdict dated within the deadline into a false YES (the 2026-07-16
France-elimination trap). On survival claims a settled negative means the underlying event
*occurred*, its date is the occurrence itself, and the arithmetic stays valid. Premature
negative pins are guarded by `settlement_direction_allowed` (§ settlement override).

The extractor prompt also carries a **single-winner contests** section (2026-07-16
stance-inversion incident: "Spain beat France" / "Argentina stun England" were elicited as
**+1 settled** for "France/England will win"): in a one-winner contest, a rival achieving the
outcome settles the subject's claim **negatively** — stance −1.0, settled, dated by the
foreclosing result — never +1, however triumphant the article.

Deliberately fails **closed** on a positive settlement's missing date — the asymmetry is the
point: a wrong demotion costs a slower pin (the stance still votes), a wrong settlement sticks
a market at 97% on history. The prompt (SETTLED section) states the same contract, so a
compliant elicitation is never demoted; the guard exists for the non-compliant ones.

The anchor date survives elicitation: each source's `SourceSignal.settlement_event_date`
carries the `event_date` of the highest-certainty settlement-grade claim whose sign matches
the article's collapsed stance (`derive_settlement_event_date`, forecaster.py). Callers
persist it next to `settled` and send it back on `/pool/aggregate`
(`PoolSourceInput.settlement_event_date`).

#### A settlement may not contradict its own fact lane — `enforce_settlement_fact_signal_agreement`

The sign-error class (retro#545): a strong `settled` stance pointing the opposite way from what
the article actually reports. Live flagship — 41 pool rows on the ACTIVE *"Andy Burnham will
REMAIN Prime Minister until 2028"* forecast, every one `stance=-1.00 settled` off articles
reporting that he **took office**, i.e. evidence *for* the claim read as its foreclosure. A
settle-pinned row clamps the published probability to floor/ceiling rather than nudging a
weighted mean, so each of those rows is a wrong number on a public page, and the sources
agreeing with each other is no defence (the same correlated-error hole `settlement_min_sources`
has against a shared narrative).

No second LLM call is needed because the model already tells us it disagrees with itself:
`fact_signal` is the fact-lane counterpart of `stance` on the *same* axis (+1 the facts
establish the event happened, −1 they establish it cannot). A `settled` claim asserts an
accomplished fact rather than a reading of one, so the two must share a sign. When they don't,
one of them is mis-signed and nothing deterministic can say which — so the claim is
**neutralised, not inverted** — `settled` stripped, `stance` zeroed, and
`event=settlement_fact_signal_conflict` logged — the `enforce_winner_entity_consistency` precedent.
`certainty`, `fact_signal`, `evidence_class` and the facets survive, so the row keeps its
weight and stays auditable in `claims_detail`.

Prod audit 2026-08-19 (head rows, complete): 230 settled rows carry a `fact_signal`; **46
oppose their own stance** at |`fact_signal`| ≥ **0.5** (`_SETTLEMENT_FACT_SIGNAL_ANCHOR`),
across exactly **3 ACTIVE forecasts** — 41 Burnham, 3 *"no Arab ministers"*, 2 *"Netanyahu will
be PM on 31 Dec"*. All 46 already sit at |stance| ≥ 0.7, so no separate strong-stance gate is
needed: the caught population is strong by construction. Coverage is effectively complete on
current traffic (96% of settled rows written in the last 30 days carry a `fact_signal`) even
though the shadow field exists on only 58% of settled rows historically — never backfilled, so
this guard is **forward-only** like the `facet`-keyed caps, and the stored 46 are a remediation
question, not a code one.

Fail-open on the same asymmetry as its siblings: not `settled`, no `fact_signal` (legitimately
omitted on opinion/advocacy rows — the null is not a zero), a `fact_signal` below the anchor, or
a zero stance all pass through untouched. Runs **last** in the `enforce_*` chain, so
`enforce_settlement_event_date` has already demoted undated settlements and `enforce_precursor_cap`
has already clamped precursor fact_signals below the anchor — both correctly keeping their rows
out of this net.

#### A named-actor claim landing on a different actor's fact — `audit_named_entity_dyad_mismatch` (log-only)

The wrong-entity class (retro#545, slice ii): a strong-stance claim about ONE specific named
actor, scored against an article whose reported fact is about someone else entirely. Issue
examples: a **Yoaz Hendel** claim scored against an Almog Cohen article (−0.851 @ 0.875), and
separately against an Oren Smadja article in the same pool. Unlike the versus/sports shape
`enforce_winner_entity_consistency` already covers (retro#401), there's no rival to compare
against — just a named actor `event_actors`/`event_target` never mention.

`_extract_named_entities` pulls entity-shaped substrings out of the question with the same
"1–4 capitalized words, minus stopwords" heuristic `enforce_winner_entity_consistency` already
uses (still not real NER). Only the FIRST extracted entity — the question's primary/subject
actor — is checked, not "any" of them: a question routinely also names a location or
organisation ("Yoaz Hendel ... in the 26th Knesset"), and generic nouns like that trivially
co-occur in most same-topic articles, which would mask exactly the mismatch this is meant to
catch. For a claim at `|stance| ≥ 0.7 & certainty ≥ 0.7`
(`_ENTITY_DYAD_AUDIT_STANCE_GATE`/`_ENTITY_DYAD_AUDIT_CERTAINTY_GATE`) with both `event_actors`
and `event_target` populated, if the subject entity appears in neither dyad field,
`event=entity_dyad_mismatch` is logged.

**Log-only — this never mutates `stance`/`certainty`/`settled`.** Coverage and precision on
this shape are both unmeasured: a prod check (2026-08-22) found `event_actors`/`event_target`
populated on only 38% of the `|stance| ≥ 0.7 & certainty ≥ 0.7` band (345/905), and — unlike
the sign-error guard above, a symmetric comparison of two already-reliable fields — a
regex-based single-entity extractor over free-text claims is a new, unvalidated detector. Same
rollout shape as the Gate-0 evidence-window shadow (`evidence_window_outside`): ship as a pure
audit log, review real trigger/precision rate, then decide whether to promote to an enforcing
guard in a follow-up slice.

Fail-open throughout: no entity parses out of the question, either dyad field missing, below
either gate, or the subject entity mentioned on either side of the dyad — all no-op.

**2026-08-24 precision review and fix.** A 244-event sample of live `entity_dyad_mismatch`
shadow logs found ~0% real precision on the wrong-entity class this guard targets. Three
false-positive shapes, all "the exact-phrase `_mentions_entity` check requires more than it
should": **institutional-alias** (`"Donald Trump"` vs `event_actors="Trump administration"` —
the surname is present, the full phrase isn't), **adjectival-form** (`"Israel"` vs
`"Israeli government"` — the word-boundary regex fails on the trailing `-i`), and
**topic-vs-responder** (`"Ebola"` vs `event_actors="WHO"`/`event_target="Africa CDC"` — not an
alias relationship at all; `_extract_named_entities` grabbed a topic noun as the "subject"
instead of an actor noun).

Fixed the first two: the comparison now uses `_mentions_entity_stem` (audit-only, next to
`_mentions_entity`), which additionally matches when the field text contains a word starting
with the entity's last (most distinctive) word — closing both gaps with one mechanism, no
curated alias table. A small closed exclusion list (`_GENERIC_ENTITY_ANCHOR_WORDS`: "party",
"administration", "government", ...) keeps generic multi-word org names from loose-matching on
their common trailing noun, and a 4-character floor keeps short acronyms (US/UK/EU/UN) from
matching unrelated words. `enforce_winner_entity_consistency` keeps the stricter exact-phrase
`_mentions_entity` — this loosening is audit-only.

**Third shape (topic-vs-responder) is explicitly not fixed here** — tracked as retro#644.
Fixing it means changing `_extract_named_entities`'s span-selection, which is shared verbatim
with the *enforcing* `enforce_winner_entity_consistency`; that needs its own dedicated review,
not a bundled fix in a shadow-precision pass. A pinned test documents this as current, known
behavior rather than silently-uncovered.

Also added: one `event=entity_dyad_mismatch_shadow` summary line per call (per article),
logged unconditionally with `eligible=`/`fired=`/`n=` counts, matching the
`evidence_window_shadow` convention below — so a future precision review can compute a real
trigger rate instead of only a raw hit count.

**Still log-only.** This fix does not change the shadow-only status — a fresh precision review
against the stem-matched logs is needed before any promotion to enforcement is considered.

#### Any strong-stance claim's sign-error, not just settled ones — `audit_fact_signal_sign_mismatch` (log-only)

retro#602's follow-up on the sign-error class above: `enforce_settlement_fact_signal_agreement`
only ever looks at `settled = True` claims. This audits the same `sign(stance) != sign(fact_signal)`
disagreement across **every** claim at `|stance| ≥ 0.7 & certainty ≥ 0.7`
(`_FACT_SIGNAL_SIGN_STANCE_GATE`/`_FACT_SIGNAL_SIGN_CERTAINTY_GATE`) with `|fact_signal| ≥ 0.3`
(`_FACT_SIGNAL_SIGN_MAGNITUDE_GATE`, looser than the settlement guard's 0.5 anchor since this
isn't clamping anything).

A 2026-08-23 sweep of `evidence_pool_articles` (COMPLETE, that stance/certainty band, `fact_signal`
populated) found 44/531 (8.3%) rows disagree in sign. Grouped by prediction, 82% of those 44
collapse onto the already-tracked Burnham cluster this guard's settled-only sibling exists for; a
20-row hand-check found 18/20 (90%) genuine sign-inversions, 1/20 borderline, 1/20 a fact_signal
too close to zero to call a real polarity flip — the reason for the 0.3 floor. That ~90% per-row
precision is well above `audit_named_entity_dyad_mismatch`'s ~0% on the same "promote?" question
(not promoted), which is why this one *is* promoted — but only to `event=fact_signal_sign_mismatch`
as a warning, not to enforcement: it exists to catch **new** instances of the defect class before
any decision to neutralise rows the way the settled-only guard already does.

**Log-only — never mutates `stance`/`fact_signal`/`settled`.** Runs immediately after
`enforce_settlement_fact_signal_agreement` so an already-neutralised settled row (stance zeroed)
can't also fire here. Fail-open like every sibling: missing or sub-0.3-magnitude `fact_signal`,
below either gate, or a matching sign — all no-op.

**Both lanes since retro#1118.** PR#610 wired it into `runner.py` only; the live `/forecast`
chain never called it, though the sizing above was drawn from live-populated pool rows and the
point is to catch new live instances. retro#1118 moved both lanes onto one chain
(`tm.guards.apply_guard_chain`), which now runs it on live too — log-only, so no published
number moves.

#### `settled=true` on opinion/commentary content — `audit_settled_on_opinion_content` (log-only)

retro#770 class 3: of the ten `|stance| >= 0.95` outlier rows that issue's audit found on one
forecast, one was `settled=true` on an opinion column —
`jpost.com/opinion/article-906779` ("Only two blocs: the election math Netanyahu doesn't want
Israelis to see"), scored `-1`. An opinion column arguing a position is not a report of an
accomplished fact, however confidently the extractor phrased it.

Fires when the URL's own path contains an opinion/commentary marker
(`_OPINION_URL_PATH_MARKERS`: `/opinion/`, `/opinions/`, `/oped/`, `/op-ed/`, `/column/`,
`/columnists/`, `/editorial/`) **and** a claim on that article has `settled=true` at
`|stance| >= 0.95` (`_SETTLED_OPINION_STANCE_GATE`). The URL path is a structural signal,
independent of the model's own stated confidence, so this fires on the URL alone rather than
attempting any content judgement — it does not need an LLM call.

Class 3 also names non-opinion cases with no comparably cheap deterministic signal (a lobbying
trip read as a granted licence; a low-relevance tangent let stance ride to +1) — not attempted
here, and not addressable by a URL-path check.

**Log-only — never mutates `settled`/`stance`/anything else.** Fail-open like every sibling
guard: no URL, no opinion-path marker, no `settled=True`, or a sub-gate stance — all no-op.
Precision is unmeasured; whether this generalizes beyond the one flagship case is a question for
once the shadow log has volume. **Wired into both `forecaster.py` (live) and `runner.py`
(batch/atlas)** — it needs only the article's own URL, which both paths already carry.

#### author_lean disagreeing with the article's own stance — `audit_author_lean_sign_mismatch` (log-only)

retro#326: the 2026-07-24 PR#314 fix corrected the primary sentiment-vs-forecast leak (an author
who condemns an event while treating it as happening was getting a negative `author_lean` instead
of positive), validated against exactly 3 real article bodies at the time. A 2026-08-25 prod sweep
of author_lean rows added *since* that fix deployed found the leak is broader than tracked: ~26-30
of 1467 rows (~2%) still disagree in sign with the article's own claim-weighted `avg_stance` —
spanning many outlets/bylines, not just the one known "downstream-consequence" residual. Spot-check
example: a hnaftali.com piece explicitly declaring Israel will NOT withdraw from Lebanon
(`avg_stance=+1.0`) still scored `author_lean=-0.9`, its outrage about a separate US-Iran deal
leaking into the author's own directional score.

This audits `sign(author_lean) != sign(avg_stance)` at `|avg_stance| ≥ 0.7 & avg_certainty ≥ 0.7`
(`_AUTHOR_LEAN_SIGN_STANCE_GATE`/`_AUTHOR_LEAN_SIGN_CERTAINTY_GATE`) with `|author_lean| ≥ 0.3`
(`_AUTHOR_LEAN_SIGN_MAGNITUDE_GATE`) — the same gate shape and thresholds as
`audit_fact_signal_sign_mismatch` above, since that guard's 90%-precision sizing is the only
precedent in this codebase for where to set this kind of bar; several real leaks in the 2026-08-25
sweep sat at `avg_stance` 0.3-0.66, below this gate, so the 0.7 bar trades recall for the same
precision discipline rather than a fresh sizing pass — a broader hand-check to loosen it (the way
retro#602 did with a 20-row sample) is a natural follow-up, not a claim that those are non-leaks.

Runs only on the **live** `/forecast` path (`forecaster.py`, right after `avg_stance` is computed)
— that is the path that actually populates daatan's `evidence_pool_articles`, unlike the batch/
atlas pipeline in `runner.py` which has no per-article stance aggregate to compare against.
Genuine author/fact disagreement (the author's own claims also read negative, so `avg_stance` is
negative too) is left alone by construction — only a *disagreement* between the two signs fires.

**Log-only — never mutates `author_lean`/`author_lean_certainty`/`stance`.** Fail-open like every
sibling: a null or sub-0.3-magnitude `author_lean` (no position taken — most reporting), or below
either gate, is a no-op.

#### A fabricated quote — the extracted text is the event, not the article — `audit_quote_provenance_mismatch` (log-only)

retro#545's 2026-08-25 cross-model extractor survey (700 matched-quote comparisons, 78
model-pairs × 50 real prod articles) surfaced a class distinct from the sign-error and
wrong-entity shapes above: in 2 of 10 flagged articles, the extracted `quote` field was
verbatim the event's own `event_name`/`event_description`, not text pulled from the article.
Two clean tells confirmed it wasn't coincidence — the article had nothing to do with its
assigned event (a Beitar Jerusalem soccer-ban article scored against "Global oil price drops
below $70/barrel"), and the "quote" was the event description restated, not a sentence from
the piece. No guard checked quote provenance at all before this: `extract_predictions`'s
prompt tells the model to quote verbatim, but nothing verified compliance.

Deliberately narrow: compares `quote` against `event_name`/`event_description` only — after
casefolding, whitespace-collapsing and punctuation-stripping
(`_normalize_for_provenance_compare`) — not a quote-vs-`article_text` substring check. The two
known real examples were exact restatements of the event, which this catches precisely; a full
article-body check would need translation- and extraction-artifact-aware normalization to avoid
drowning in noise, deferred until this narrower signal's precision is measured. A short-quote
floor (`_QUOTE_PROVENANCE_MIN_LEN`, 20 chars) skips anything short enough that an on-topic
quote could coincidentally overlap the event text without being fabricated.

**Log-only — never mutates `stance`/`claim`/anything else.** `event=quote_provenance_mismatch`
fires per match; `event=quote_provenance_mismatch_shadow` logs `eligible=`/`fired=`/`n=` once
per call regardless of outcome, same convention as the guards above, so a future precision
review has a real denominator. Precision on this shape is unmeasured (only 2 known examples) —
same rollout shape as the other audit-only guards: ship the shadow log, review real
trigger/precision rate, decide on promotion in a follow-up slice.

#### A scheduled/threshold deadline has passed with no article confirming the outcome — `audit_scheduled_deadline_unconfirmed` (log-only)

retro#590 (proposal 3 of retro#575): a scheduled-date "anchor" — has the claim's own deadline
already passed, with coverage simply moving on rather than ever reporting the outcome — was
found to have no representation at the extraction/stance stage anywhere in the pipeline.
`aggregation.settlement_direction_allowed`/`settlement_vote_validity` (`api/`) compare
`claim_deadline` against wall-clock "today" too, but only at pool-aggregation time and only once
a settlement vote already exists — the unreported case never reaches them. daatan's
`temporal-clock.ts` pins the *published number* once the deadline passes, but that's a post-pool
wrapper that never touches extraction or stance. So this fact was invisible before it was
introduced, and — per the issue's own framing — whether surfacing it is worth anything is
unmeasured, hence shadow-first, same rollout as `audit_named_entity_dyad_mismatch`.

Fires once per prediction when: `claim_deadline` is parseable and on or before "today"
(`_parse_iso_date`/`date.today()`, the same idiom `aggregation.py` already uses);
`claim_archetype` is `scheduled` or `threshold`; the article was published on or after the
deadline (an older preview article naturally has nothing to confirm yet — not the "coverage
moved on" shape this targets); and the claim's own `event_date` is unset — a claim that DOES
carry an `event_date` is already handled by `enforce_deadline_arithmetic`/
`enforce_settlement_event_date`, so flagging it here would just re-describe their output.

**Live path only.** Wired into `forecaster.py`'s per-article chain, not `runner.py`'s batch/atlas
one — the same reason `enforce_deadline_arithmetic` is already batch-omitted: the batch
pipeline's per-event schema carries no per-article `claim_deadline`/`claim_archetype` (a
retroactive event has no single binary question with a deadline the way a live `/forecast`
request does). Both omissions are declared in `tm.guards.LANE_EXCLUSIONS` (retro#1118).

**Log-only — never mutates `stance`/`claim_strength`/`settled`/anything else.**
`event=scheduled_deadline_unconfirmed` fires per match; `event=scheduled_deadline_unconfirmed_shadow`
logs `eligible=`/`fired=`/`n=` once per call regardless of outcome, same convention as the guards
above, so a future review has a real trigger-rate denominator.

#### A paywall teaser may not settle — `enforce_teaser_settlement`

An article whose text ends in a "the rest is for subscribers" notice was read only in part, so its
claims keep their stance but lose `settled` (retro#1135). The notices are whole sentences in
`tm.article_fetch.TEASER_ENDINGS`, looked for in the last 300 characters of a body of any length.
In November 2026, 39 of 6,442 pushed articles ended this way, 38 of them from Le Monde. A preview
with no notice (Bloomberg's, for example) is not caught. Logs `event=settlement_demoted
reason=paywall_teaser`.

#### A pushed source's whole text is a colon-terminated fragment or a very short teaser — `audit_pushed_title_fragment` (log-only)

retro#770's own audit of the ten |stance| >= 0.95 outlier rows on one forecast found "an
incidental honorific read as maximal evidence" (class 1): a Telegram TV-billing whose entire
text is a lead-in fragment (`"הערב בפטריוטים:"`, a colon-terminated teaser) was extracted as a
verified, occurrence-typed claim at stance +1.0. PR#773 fixed this behaviourally — the live
(Haiku) extractor now emits nothing for a fragment carrying no proposition — but nothing
checked in production whether that clause actually holds, and PR#773's own gate excludes the
batch/Nova lane entirely (retro#773's "not attempted, deliberately" section). 9 of the 13
Telegram/X rows in retro#770's 172-row scan had a title ending in a colon — the issue names this
shape as "a cheap detector" in its own suggested-handling section (point 3).

Fires when: the source has no real article page behind the push (`has_no_article_page` — `t.me`
only today; X/Twitter is parked per ni#220, and this scopes to it automatically once that host
joins the set), which is also exactly when `text` IS the pushed caption rather than a fetched
article body; the caption's stripped text ends in a colon (`:`/`：`) or is under 100 characters
(`_PUSHED_FRAGMENT_SHORT_CHARS`, matching news-indexer PR#424's short-caption-media threshold);
and the extractor still emitted >=1 claim for it.

**Log-only — never mutates `stance`/`claim`/anything else, and never drops the article.**
`event=pushed_title_fragment` fires per article, with the fired claims' stances and the fragment
text logged for review. Deliberately no `_shadow` summary line (unlike the guards above): this
is a per-article boolean check, not a per-claim scan with an eligible/fired split to report.
Precision was measured once (2026-09-18, first 24 events / 11 URLs, retro#770): 2 of 11 were real
fragments — a short Telegram headline is usually a complete statement, so `very_short` alone is
not enforceable. The one harmful hit was also the only one with an extreme stance, so the line
carries `extreme_stance=` (any fired claim at |stance| >= 0.95) for the candidate rule
`very_short AND extreme_stance` to accrue its own numbers, and `effective_len=` — the text with a
doubled `title — title` counted once and bare links removed — beside the raw `len=`. Both are
report-only: the flag still fires on the text the extractor was shown. Enforcement remains a
follow-up decision.

**Wired into both `forecaster.py` (live) and `runner.py` (batch/atlas)** — unlike
`audit_scheduled_deadline_unconfirmed`, this needs only the article's own url/text, which the
batch per-event schema already carries. That matters here specifically: PR#773's fix gates on
Haiku only (Nova's gate did not survive re-measurement at 15 runs), so `runner.py`'s Nova Lite
lane is exactly where this fragment shape is least likely to have been caught — this flag is the
only production check either lane has.

#### The article never names the question's subject — the subject gate (`article_card` + `subject_card.py`)

retro#805, slice 1 of the verified-article-card design (child of retro#545). **Measured
2026-09-07 on prod: 38 of 310 strong, usable pool rows in 14 gated election forecasts came
from articles that never name the forecast's subject** — Hendel 46%, Milwidsky/Silman 100%,
Netanyahu/Likud ~0%. The gatekeeper (Nova Micro) passes "actor's party / coalition" as indirect
evidence by design, so a topic-adjacent article reaches the extractor; Haiku 4.5 then rewrites
the article's subject into the question's subject and votes ±1.0 (the W3 shape, 15/15 in the
A/B; Sonnet 4.5/5 extract nothing on the same articles). No stage between the embedding and
the extractor asks whether the subject is even present (`Daatan/docs` funnel.md §2.1); this
is that check, and it is deterministic where it matters.

**Three parts.**

1. **`article_card`** (`ExtractionOutput`, prompt v15) — the extractor lists up to 6 actors the
   ARTICLE names, each as a **verbatim span** in the article's own language, plus an English
   gloss `name_en` and a shadow-only `bears_on_question`. `tm.extractor.verify_article_card`
   then keeps only the spans the article text really contains (both sides through
   `normalize_for_match`: NFKC, niqqud/geresh/gershayim/quote variants stripped, dashes and
   whitespace folded, Hebrew final letters folded, casefold). A verified span is *extracted* in
   the glossary sense — checkable — which is what the elicited `event_actors`/`claim_actor`
   never were; `audit_named_entity_dyad_mismatch` above was built on those and ran at ~0%
   precision for exactly that reason. Dropped spans log `event=article_card_span_unverified`;
   a malformed card is nulled and logged (`event=article_card_malformed`), never a failed
   article. **Not on the wire, not persisted** — no `ClaimDetail`/`SourceSignal` field, so
   `PROVENANCE_SCHEMA_VERSION` is unchanged; the card exists to be checked, not stored.
2. **Subject card** (`api/src/forecast_api/subject_card.py`) — who the QUESTION is about,
   derived **once per question** from `event_name` + `resolution_criteria` by a structured
   call (`subject_gate_model` → `settlement_verifier_model` → per-request `model` → `judge_model`), with
   surface forms in English, Hebrew, Russian and Arabic (`subject_gate_languages`), and
   cached under `data_dir/subject_card_cache` (`subject_gate_cache_enabled` / `subject_gate_cache_path`;
   call timeout `subject_gate_timeout_seconds`, 20, its default from the `subject_card` role in
   `pipeline/models.yaml`; a Gemini card needs a larger cap and a thinking level,
   `subject_gate_max_tokens` / `subject_gate_reasoning_effort`, both unset: the role's own
   call, retro#1225) (`subject_card_store.py`, keyed on prompt
   version + model + question + criteria). Option B of the 2026-09-07 dilemma: retro-only, no
   daatan schema change; a curated daatan-side field is the deferred Option A. An empty card
   (the question names nobody: "the next PM serves less than a full term") is a real,
   cached answer that switches the gate off for that question.
3. **The gate** (`evaluate_subject_gate`, wired in `forecaster.py` after the per-article
   guard chain) — the article must name **at least one** subject actor ("any listed actor
   present": a party-only mention satisfies a person+party card — the Gantz and Hendel rules
   name no party, so a stricter rule would drop legitimate party coverage). Two routes,
   logged as `matched_via=`:
   - `surface_form` — deterministic: a card surface form found in the normalised article
     text at a word start, Hebrew proclitics (ו ה ל ב מ ש כ) allowed, plene/defective
     spelling tolerated (Walla שימריז = ynet שמריז), suffixes allowed (Russian inflection).
     Cross-script by construction — the card carries the article's script, the gloss is
     never needed.
   - `gloss` — a verified span whose model-given `name_en` stem-matches a subject actor. The
     gloss is unverified and W3 is exactly a wrong gloss, so by default it is **reported but
     does not clear the gate** (`subject_gate_trust_gloss=false`); the shadow count of
     "gloss was the only match" is the number that decides it.

   Both routes miss for every actor → the gate **fires**. Fail-open at every joint: no
   subject card (derivation error), an empty one, no article card, or a card with zero
   verified spans → `skip=<reason>`, never fired. A hallucinated surface form on the subject
   card can only cause a false *pass* (it would have to occur in the text), never a false
   drop — the asymmetry is deliberate.

   **One fail-closed exception — pushed sources with zero verified spans (retro#833,
   `subject_gate_pushed_fail_closed=true`).** For a source with no article page (t.me,
   `has_no_article_page`), "zero verified spans" is *evaluated* on the `surface_form` route
   instead of skipped: a subject surface form in the text still clears the gate, otherwise
   it fires. Log signature: `fired=True matched_via=none verified_spans=[]` — a combination
   that could not occur before. Why: `t.me/ben_caspit/18944`, whole text "reports from the
   Strip say the above-mentioned was eliminated", took `skip=no_verified_spans` 11 times;
   the extractor supplied the referent from each question (`claims_detail`: "Reports
   indicate that Lukashenko has been eliminated") and the rows carried 6–24 pp on seven
   published forecasts (leave-one-out, 2026-09-19). Over 11 days of log: 14 pushed
   `no_verified_spans` events with a claim (that post ×11, `mygplanet/39742` ×2, one other),
   vs 6 on web sources, which are long articles and stay fail-open. It does **not** cover
   questions whose subject card is empty by design (no actor to look for) — the third
   `mygplanet/39742` row went that way. Setting it `false` restores the skip.

**Rollout (as shipped — for live state see below).** `subject_gate_enabled=true` ships in
**shadow**: one `event=subject_gate` line per extracted article (`fired= enforce=
matched_via= matched_actor= skip= subjects= verified_spans= dropped_spans=
bears_on_question= n_preds= url= prediction_id=`), nothing dropped.
`subject_gate_enforce=true` turns a fired gate into a dropped article — outcome
`subject_absent` in `ArticleDebug`/timings, the article never reaches the pool (since retro#1250
only in the scope described below) — and shipped
off, to be flipped only once ≥1 day of shadow showed the fires were W1/W3/W4-shaped with no
control fires (issue acceptance criteria). `prediction_id` + `url` on the log line are what
the retroactive pool cleanup Mark accepted will key on. **Live path only**, like
`audit_scheduled_deadline_unconfirmed`: `runner.py`'s batch schema has no resolution criteria
to derive a subject card from, so the batch extractor emits the card and nothing reads it.

> **Prod has moved past this paragraph.** `event=stage_modes` read `subject_gate=enforce` on
> the Oracul box on 2026-09-25 — the gate is dropping articles in production, and the
> defaults above describe what ships, not what runs. Everything about *how* enforce behaves
> still holds; only "shipped off" is no longer the live state. Read the live state rather
> than inferring it from any default in this document — see
> *2026-09-25 — the rollout state of every stage is one log line* below.

**Where enforce still drops (retro#1250, 2026-12-17).** With `subject_gate_enforce=true` a fire
drops the article only when both hold: the source is pushed (`has_no_article_page`: t.me) and the
subject card lists a **person or a party**. Anywhere else the fire is logged and the article goes
on. `enforce=` on the `event=subject_gate` line is therefore per article: `fired=True
enforce=False` is an article the gate would have dropped and did not.
`subject_gate_enforce_all=true` restores the older rule, every fire drops; it does nothing while
`subject_gate_enforce` is off.

Why: the gate decides by name, so it drops an article that bears on the question and names other
people. A question about Israel loses an article that names its ministers. It was also built for
Haiku 4.5, which rewrote the article's subject into the question's. Measured on the live extractor
(Gemini 3.8 Flash, thinking `low`, prompt v18) over the articles it dropped from 2026-12-13 to
12-17; 200 votes of size 0.2 or more, read by an agent and not confirmed by a person:

| votes read as wrong | dropped | passed |
|---|---|---|
| all | 14 of 124 (11%) | 8 of 76 (11%) |
| web, person or party | 0 of 31 | 2 of 32 |
| web, country or institution | 5 of 41 | 5 of 39 |
| Telegram, country or institution | 4 of 34 | 1 of 5 |
| Telegram, person or party | **5 of 16** | none exist |
| Telegram, other (the Haredi draft law) | 0 of 2 | none exist |

On September's cases of the rewriting, 0 of 20 runs extracted a claim. What survives is a short
post on a question about a person that says "the government" without saying whose: one of
2026-12-01 about Eisenkot's coalition talks was credited to Netanyahu in 6 of 6 runs. The gate
stays there. Of the 768 articles with claims it dropped in those days, 628 fall outside the new
scope. Method and limits: the comment of 2026-12-17 on retro#1250.

Not measured: cards about a company (none among those articles), and any other extractor. If the
extraction goes back to a Haiku, set `SUBJECT_GATE_ENFORCE_ALL=true` in the same step.

**Fixture (both test files, real Walla/Kikar HaShabbat text from the A/B):** W1/W3/W4 fire,
every control passes, a party-only mention passes a person+party card, the gloss-only case is
reported and not trusted. Per-rater fill and token cost: PROMPT_VERSIONS.md v15 row.

#### Claim/stance sign conflicts are logged, not corrected — `flag_claim_stance_sign_conflicts`

retro#298 found rows where the extracted `claim` text and `stance` disagree with each other in
the same row — e.g. a claim stating a withdrawal *"is mandatory"* scored stance **-0.136**. The
general case ("does this stance follow from this claim") needs a second LLM call or a verifier
stage — out of scope here. `flag_claim_stance_sign_conflicts` (`extractor.py`) is the issue's own
"cheap partial": a deterministic marker check (`is mandatory`/`must`/`is required` vs.
`will not`/`refuses`/`rejects`, etc.) that logs `event=claim_stance_sign_conflict` when a claim's
explicit marker and its stance sign disagree. Runs once, right after elicitation, before any of
the guards above can touch `stance` — **observability only, never corrects a prediction**. It is
narrow by design: literal marker clashes only, so it misses subtler mismatches (a demand read as
adversarial when it is actually a climb-down, retro#298's own row 6451).

#### Aggregation-time revalidation — `settlement_vote_validity`

Elicitation-time guards only protect fresh elicitations; a recompute replays stored `settled`
bits written before the guards existed or re-poisoned since (the 2026-07-16 audit: 11 of 19
pins wrong; re-pushes re-flipped cleaned flags within hours). With `settlement_revalidate`
(default **on**; env kill switch `SETTLEMENT_REVALIDATE=false` + service restart), every
settlement vote re-proves its anchor inside `aggregate_pool()` on every call — live
`/forecast` and `/pool/aggregate` alike:

- **Occurrence-direction vote** (arrival:+, survival:−, unclassified:+): must carry a
  parseable `settlement_event_date`; not after `claim_deadline`; not before
  `claim_created_at` — **every archetype** since 2026-08-16, previously `'scheduled'` only
  (a dated fact from before the claim existed, both signs: the 2021/2022-article class, and
  the 2026-08-16 audit's survival/unclassified leaks — the Putin claim pinned by 2024-election
  articles, a 2022 maritime-deal story re-pinning the 2026 Lebanon claim; strict `<` at date
  granularity, so a creation-day event still settles, and fail-open when `claim_created_at`
  is absent); not after its own article's date.
- **Non-occurrence-direction vote** (arrival:−, survival:+): valid once the deadline passed
  (undated is fine — the absence is the evidence), or with a dated in-window **foreclosing**
  event (France's elimination legitimately pins NO before the final — the case the old
  pin-level `settlement_direction_allowed` wrongly suppressed; the per-vote rules replace
  that guard on this path). An undated non-occurrence vote before/without a known deadline
  is demoted (`undated_foreclosure`) — deliberately fail-closed on the anchor, unlike the
  old fail-open pin guard (the F-35/Netanyahu background-history class). A **dated** anchor
  more than `settlement_post_deadline_grace_days` (default 14) past a closed window is
  demoted too (`post_window_occurrence`): an out-of-window occurrence of a repeatable event
  says nothing about the window — the 2026-07-19 pool audit's "US bombs Iran in 2025" rows
  were settled NO at 0.93+ by July-2026 strike articles while ground truth was YES. Within
  the grace it is the flipped late-arrival class (Knesset dissolving July 17 vs a July 15
  deadline) and stands. A third, narrower case sits between `undated_foreclosure` and
  `post_window_occurrence`: an **undated** non-occurrence vote where the window IS already
  closed, but the article itself was *published* more than `settlement_post_deadline_grace_days`
  after the deadline, is demoted too (`stale_undated_foreclosure`, retro#295/#293) — an undated
  "nothing happened" read from an article that late is more likely a misread of a LATER,
  different-timeframe recurrence of the same event class than genuine retrospective silence on
  the closed window (the same 2026-07-19 audit's "US bombs Iran in 2025" class: mid-2026
  articles about active 2026 strikes elicited as an undated NO for the already-closed 2025
  window). The extractor prompt already forbids cross-timeframe elicitation (retro#295); this
  check is the aggregation-time backstop for rows that slip through it — keyed on
  `published_date` rather than `event_date`, since there is no event date to anchor on. An
  undated non-occurrence vote from an article published within grace of a closed window is
  unaffected — that stays the ordinary, honest "window closed quietly" case.

Demoted votes keep their stance (ordinary evidence; `event=settlement_vote_demoted` with a
reason per row — plus, since retro#554, the audit fields that tie a demotion back to its
forecast: `question=` (question hash), the claim-window bounds actually compared against
(`created=`/`deadline=`), and `event_date_state=absent|unparseable|parsed`, which separates an
article that genuinely carried no date from one whose date string failed ISO parsing). Valid
votes in **both** directions suppress the pin entirely
(`settlement_suppressed`, `settlement_conflict` — one elicitation is provably wrong, and
facts are not decided by outvoting; the England 4-vs-1 stance-inversion pool is the
canonical case). The pin then requires `settlement_min_sources` **unanimous** valid votes.

**Evidence window** (retro#545 slice iii, Gate-0 decision 2026-08-19, **enforced 2026-08-26**):
separately from the settlement rules above — which demote *votes* — the *estimation* evidence
window for non-`scheduled` archetypes is `[claim_created_at − evidence_window_lookback_days,
claim_deadline]` (previously effectively `(−∞, deadline]`). Rows dated outside the window are
**excluded from the pooled estimate** (weight zeroed — still counted in `n`, still logged as
`event=evidence_window_outside`, reason `before_window`/`after_deadline`; a row's date is its
`settlement_event_date` when parseable, else `published_date`, and undated rows are skipped, fail
open). Shadow-only from 2026-08-19 through 2026-08-26 per the decision ("enforce only after the
shadow numbers are reviewed"); the review was a scoped election-pool sweep on 2026-08-26 (127 of
2,057 recent evidence rows across 17 forecasts fell outside the window, driven mostly by a
2026-08-24 full-pool re-extraction that re-validated topicality but not the evidence date — see
retro#545 comment). The settlement lane's own, separately-shipped temporal check
(`event_before_claim_window`, the 2026-08-16 decision) is unaffected: this zeroing happens before
`settlement_decision` and only removes a row's contribution to `settlement_quality_floor`'s mass
accounting, never a vote's validity. The lookback (default **30**, `EVIDENCE_WINDOW_LOOKBACK_DAYS`,
negative disables) is the tunable knob: it keeps the precursor/trend coverage that makes a young
forecast estimable while catching the adjacent-event class (an earlier, similar incident counted
as evidence for the forecasted one — the Baltic-drone case, where the incident the claim was
anchored on settled it at 97%).

Clearing `settlement_min_sources` is a **count**, not a quality check — a pool of uniformly
weak sources (low credibility, thin relevance, recency-decayed) that each barely clear
settlement grade could still out-count its way to a pin. `settlement_quality_floor`
(retro#279/#372, **0.20 — enabled 2026-08-02**) additionally requires the winning direction's
votes to carry at least this much *combined weight* (`credibility × evidence_weight × recency ×
relevance²` — the same per-source `weight` term the pool itself uses, summed over the
winning direction's valid votes only) before the pin is honored; below it the pin is
suppressed too (`suppression_reason="settlement_quality_floor"`) and the pooled mean stands,
same as any other suppressed pin.

**Where 0.20 comes from.** Every pin production has ever published (the latest pinning snapshot
per prediction, 29 of them; 2 excluded as unmeasurable because their stored rows predate
`evidence_weight`/`relevance_score` persistence), with the winning-direction weight
reconstructed from the stored snapshot and recency recomputed from `published_at` against the
snapshot's own timestamp:

| min | p25 | median | p75 | max |
|---|---|---|---|---|
| 0.022 | 0.28 | 0.60 | 1.65 | 12.2 |

0.20 suppresses **3 of the 27 measurable pins**, and the cut lands in a real gap (next pin up:
0.22). Each suppressed pin is indefensible on its face: one settled on articles published in
**2021**, one on a single settled vote in a one-row pool, one at 0.171. What it does **not**
buy, stated so the number isn't oversold: it suppresses none of the three pins the **Oracul**
got wrong (0.432, 2.292, 12.245) — mass was not what was wrong with them; sign, subject and
timeframe were (retro#360, #388) — and it suppresses retro#388's live pin at the snapshot where it fired
(0.134) but not permanently, since that pool's settled mass had grown to 0.297 by the latest
snapshot. A fixed floor delays a wrong pin that keeps accumulating corroboration.

The earlier note here said 0.5 "broke multiple legitimate-pin tests". That turned out to be a
fixture artifact, not a property of the floor: those tests hard-coded article dates in the
fixed past, so they decayed further toward the recency floor every day the suite aged and were
by then asserting that month-old coverage may pin. Their dates are now relative to the run
(`_FRESH` in `test_settlement*.py`, `test_pool_aggregate.py`), which is what they always meant.

`PoolAggregateResponse` exposes `settlement_suppressed`/`settlement_suppression_reason`/
`settlement_votes_demoted` for callers. Regression fixtures from the audit:
`api/tests/test_settlement_revalidation.py`; quality-floor fixtures:
`TestQualityFloor` in the same file.

#### As-of requests — `ForecastRequest.as_of` (retro#1077)

Every "today" above (deadline passed or not, the glide, the shadow hazard) and the
`/forecast` path's recency `ref_date` and premise-verifier TODAY line normally read the wall
clock. A request with `as_of=YYYY-MM-DD` answers *as of that date* instead: a retro /
post-factum simulation (daatan#2217). It requires caller-supplied `articles` (Oracul's own
search is not date-bounded, so the caller pre-filters evidence to before `as_of`) and is
folded into the cache key. It is distinct from `claim_created_at`, which live callers send on
every request. Absent `as_of` means wall clock, so live behaviour is unchanged.

`/pool/aggregate` takes `as_of` too (retro#1150), for replaying stored rows at a past date. It
does not drop rows published after that date: the caller sends only the rows that existed then.

#### The residual the floor does not close — `verified=null` pins (retro#449)

The floor scores **mass**, not provenance, so a pin carried entirely by claims the extractor
never independently verified clears it on weight alone. F20's `enforce_interested_party_stance_cap`
is the only thing that touches the `verified` flag, and it keys on `verified is False` —
`None` is untouched. Fixture case **B21** is the shape: two moderate-credibility reports,
`verified` absent, independently phrased (so they form two clusters rather than one echo),
summing to 0.656 against a 0.20 floor. It pins at 0.94 and is tagged `known_bad`.

**Stage A instrumentation** (`event=settlement_vote_weight`, retro#449/PR#515, live since
2026-08-10) logs weight/credibility/verified for every settlement vote on both the live and
recompute paths. Its first measurement — **987 votes across 176 forecasts, 2026-08-11/12** —
established four things worth not re-deriving:

| Measured | Value |
|---|---|
| Settlement votes with `verified=false` | **0 of 987** — F20's clamp keeps them below settlement grade entirely |
| Settlement votes with `verified=null` | 523 (53%) · mean weight 0.0435 · median 0.0269 · max 0.2153 |
| Forecasts pinned on `verified=null` evidence **only** | **0 of 176** (the 6 null-only vote sets all sum ≤ 0.0193, ~10× under the floor) |
| Live pins removed by downweighting null votes ×0.5 / ×0.75 | **0 of 78** — nothing sits near the floor |
| Live pins removed by excluding null votes outright | **22 of 78 (28%)**, nearly all legitimate |

Note the 53% null rate is a *current-traffic* figure; the frequently-quoted 87% is over the
historical pool, which is dominated by rows predating 2026-07-09, when the flag started being
written (never backfilled).

**No threshold ships, by decision (2026-08-12).** The measurement closes the question in both
directions: a graded discount is inert, and the only mechanism that bites suppresses legitimate
pins at 28%. Calibrating a number here would be fitting to an empty cell. The exposure is
instead **watched**: `event=unverified_only_pin` (WARNING, both paths, emitted *after* the match
gate so a pin that never shipped cannot raise it) fires on the first prod instance. The real fix
belongs to Phase 2 / R7 — settlement decided once at claim level — rather than to another
`verified`-keyed patch on an article-level rollup.

**The settlement match gate** (retro#388/#360, `api/src/forecast_api/settlement_verifier.py`,
applied in `_apply_settlement_match_gate`). Everything above is arithmetic and temporal: it
counts votes, re-proves anchors, weighs mass. None of it can ask the one question that both
documented pin failures turned on — *are these facts this claim's own outcome?* The gate is one
LLM call, made only when a pin is about to fire, that decomposes the question into who acts,
what action, and within what scope, and answers NO when the facts settle it the other way, when
a different party acts or the action lands on a different target, when the action was announced
or agreed but not carried out, or when the fact belongs to a different instance or timeframe of
a recurring event. Where a claim's summary and its quoted sentence disagree it believes the
**quote** — the summary is a paraphrase by the same elicitation step that may have misread the
sentence. The pin's **direction** is part of what is asked, because facts that decide a question
*against* the answer about to be published are not proof of it however clearly they decide it.

Why semantic rather than a field comparison: the check #388 originally proposed — demote a
settlement vote whose `event_actors`/`event_target` miss the claim's — would have fired on
**neither** incident. Both Patriot rows carry `event_actors="United States"`,
`event_target="Ukraine"`, the claim's own entities; the England–Argentina rows name both teams
correctly. The question has four slots (who, what action, what **aspect**, what scope) and the
extractor emits two. The deterministic end state — per-claim aspect and role as extractor shadow
fields, enforced in code the way `enforce_precursor_cap` enforces F9 — is unchanged and still the
target; this is the net that can be measured against known ground truth today.

Two flags: `settlement_verifier_enabled` runs it and logs the verdict,
`settlement_verifier_enforce` lets that verdict act. It shipped enabled-but-shadow on
2026-08-03 so the enforcement decision could be made on measurement rather than on the design
argument, and **`enforce` was turned on the same day** on this evidence
(`scripts/replay_settlement_verifier.py`, every pin production has ever published — 33 at the
time, 0 errored):

| | pins | gate keeps | gate vetoes |
|---|---|---|---|
| known outcome | 5 | 2 | 3 |
| still active | 27 | 16 | 11 |

On the five with ground truth it is **5 for 5**, scoring against whether the *Oracul's pin* was
right rather than whether the prediction resolved true — a NO pin on a claim that resolved wrong
is a pin the Oracul got right. It vetoes all three the Oracul got wrong (France winning the World
Cup and England winning their semi-final, both settled by reports of the **loss**; "Will USA bomb
Iran in 2025?", settled by bombing in **2026**) and keeps both it got right (Messi, the Knesset
dissolution).

All 11 vetoes on active pins were reviewed individually and each is defensible; they fall into
four groups. **Wrong instance or timeframe** — a pin about the *next* Israeli government settled
on a 2021 coalition agreement, one about the *next* general election settled on the 2022 one.
**Wrong actor or scope** — nine European countries and Ukraine announcing an initiative read as
*the European Union* announcing it; an earthquake that struck Egypt, and a second report of the
same tremor whose Hebrew quote says only "the Dead Sea region", read as an earthquake inside
Israel's internationally recognized borders (the quote rule doing exactly its job: that row's
summary asserts the border claim its own quote does not); a settlement in the West Bank read as
one in Lebanon. **Announced, not carried out** — the F-35 sale to Turkey, settled on "plans,
reviews, openness and hints"; the formal end of the US–Iran conflict, settled on a memorandum
while strikes continued. **Present tenure read as a future outcome** — three pins (Netanyahu on
31 Dec 2026, Burnham until 2028, Putin through May 2027) settled on facts establishing only that
the incumbent holds office *now*. The last group is where the gate is strictest, and it is also
where being wrong costs least.

That asymmetry is what makes enforcement the safer setting, not the riskier one. **A veto is a
demotion, not a deletion**: enforcement re-runs the *same* `aggregate_pool` with the vetoed rows'
`settled` flags cleared, so those rows keep voting as ordinary evidence and the published number
is still one the pooling code produced (a recompute over the stored pool reproduces it). A false
**pin** publishes a confidently wrong 97% over a pool reading 44% — the documented harm. A false
**veto** publishes the pooled estimate instead: less confident, not wrong. Every failure path is
fail-**open** — unreachable model, timeout, unparseable reply → `errored`, never a veto — so an
LLM outage cannot silently change published numbers. Because of that, a totally broken replay
(bad model id, no credentials) prints a well-formed table of zeros that reads like "the gate
vetoes nothing"; the script now exits non-zero and says so rather than letting the absence of a
result be quoted as one.

**Decided once, remembered (retro#532).** The verdict is an LLM judgment, and it is not
idempotent even at `temperature=0`: of the 13 questions the gate had seen more than once by
2026-08-14, **6 returned both verdicts on an unchanged vote-set** (the US–Saudi sequence: four
NOs at an unchanged 2-vote set, then a YES ninety minutes later — the YES is what published
97%). Combined with daatan's one-way `settled` latch, re-rolling per recompute was a ratchet:
a question the gate vetoes 31 times out of 32 still pins permanently on its one lucky roll.
Since retro#532 the gate therefore asks once per *input*, not once per recompute. A first
decision samples the model `settlement_verifier_votes` times (default 3, keep it odd) and takes
the majority; the result is stored (`settlement_verdict_store.py` — diskcache under `data_dir`,
cross-worker, survives deploys) keyed on the **built prompt** (question, direction, votes,
prefix text — so editing the prompt invalidates naturally) plus model, sample count and the
settlement-config fingerprint. The model is the key's id, not always the call's: the same model
under another provider's id shares one key (`cache_model_id.py`, Daatan/platform#69; the
subject card and event decomposition stores use it too). Both directions are sticky: a YES and a NO are equally durable
until the vote-set, config, model or prompt changes — determinism is the property being bought,
and a veto that could be out-rolled by recomputing until it flips would be no latch at all.
Never stored: **errored** verdicts (fail-open must stay transient — caching one would turn a
timeout into a permanent pin-keeper) and **undecided rolls** (a sample errored or the decided
samples tied; the roll stays fail-open for that recompute and is re-taken in full next time).
Kill switch `SETTLEMENT_VERDICT_CACHE_ENABLED=false` restores the legacy roll-every-time
behaviour without a deploy; deleting the store directory on the box is the manual invalidation
lever. The `event=settlement_verifier` log line carries `cached=`, `samples=` and `agree=` so a
hit, a fresh majority roll and a degraded roll are all distinguishable in the log.

**Model and call settings (retro#1225).** Prod sets all of these in the hand-synced drop-in
`infra/oracle-api.service.d/verifiers-gemini.conf` (Gemini 3.8 Flash since 2026-12-14; see
`docs/ORACLE_DEPLOY.md`):

| Variable | Default | Meaning |
|---|---|---|
| `settlement_verifier_model` | `None` | The verifier's model. Unset, it falls back to `judge_model` (Claude Haiku 4.5), not to `extractor_model` (retro#911). |
| `settlement_verifier_max_tokens` | `None` | Overrides the role's `max_tokens` (200) for this call. For a Gemini model, which spends its thoughts out of the cap: at 200 tokens Gemini 3.8 Flash had its replies cut off (33 of 177 samples), and a cut-off reply is an errored verdict, which fails open. Prod: 2000. |
| `settlement_verifier_reasoning_effort` | `""` | Gemini's thinking level (litellm `reasoning_effort`), sent to a Gemini id only. Empty sends nothing. Prod: `low`. |
| `settlement_verdict_carryover_model` | `None` | The model whose stored verdicts a new verifier model keeps. The store keys on the model, so without it a model switch re-decides every remembered verdict, and a veto that flips pins for good (daatan's `settled` latch is one-way). When set, a miss under the current model is looked up under this one, and a hit is used and copied to the current model's key; only an unchanged prompt (same question, direction and votes) can hit. `event=settlement_verifier` logs `carried=`. Prod: `vertex_ai/claude-haiku-4-5@20251001`. |

**Coverage.** The gate needs the claim text and per-claim `claims_detail`. On `/forecast` it has
both (`question` is required; `claims_detail` comes from the in-process elicitation). On
`/pool/aggregate`, the path daatan publishes from (`recomputeFromPool` in daatan's
`evidence-pool.ts`), both fields are optional in the API and daatan now sends both: `question`
from the forecast's claim text and `claims_detail` per row. A request without them is skipped
explicitly (`outcome=skipped reason=no_question` or `reason=no_claim_detail`) rather than guessed
from the rows; before daatan sent them, every firing on this path was such a skip. Fixtures:
`api/tests/test_settlement_verifier.py` (prompt payload, parsing, shadow, enforcement, the skip
paths). Note the suite sets `SETTLEMENT_VERIFIER_ENABLED=false` in `conftest.py` so no test run
depends on a model provider.

**Deterministic semantic gates and the fail-open backstop (retro#691).** §2.1's gate is one LLM
call, and it is the *only* check asking whether a settling fact is the claim's own event — every
other settlement guard is temporal. `settlement_semantic_gates_enabled` shadow-runs three
deterministic gates (`point_in_time`, `occurrence_consistency`, `facet_missing`) on the same
vote-set immediately before the verifier's own call, logging `event=settlement_semantic_gates`
paired to the verifier's log line by question hash. Measured against 387 independently labelled
(question, settled claim) pairs from the prod pool: 0.79 precision, 0.47 recall, 26→19 pins on
replay, 2 defensible pins lost. Live n=58 agreement read (2026-09-10): the gates agree with the
verifier on 4 of its 15 blocks and miss the other 11 — not enough to stand in for the verifier
generally (see the issue for the full read).

What the gates *can* safely cover is narrower and previously unaddressed: `settlement_verifier`
fails open on every error path (`_apply_settlement_match_gate`'s `if not decided:` branch —
every sample errored → unconditional allow, never remembered). `settlement_semantic_gates_
fallback_enforce` (default **off**) uses the already-computed shadow gate outcome instead of a
blind allow, but *only* in that branch — a healthy verifier's own verdict is never second-guessed
by the gates, regardless of this flag. Same shadow-then-promote shape as `settlement_verifier_
enforce` itself: flipping it is a live decision, not a config default, and is not part of this
change. Fixtures: `api/tests/test_settlement_verifier.py::TestFallbackToGatesOnVerifierError`,
`api/tests/test_settlement_semantic_shadow.py`.

**Second reading of each settlement-voting row (retro#1197, 2026-12-15; code shipped off).** The
gate above asks one question about the whole vote-set, and only when a pin is about to fire.
That let one convincing vote carry a meaningless one past `settlement_min_sources` (the Brent
pin, retro#1223 case 4), and it never looked at a stray vote that blocked a correct pin as a
conflict (maariv 1397510, meduza: cases 1 and 2). Mark decided on 2026-12-14 (retro#1197, which
is retro#1223's fixes B and D as one mechanism): read every row that casts a settlement vote
again, on its own. `settlement_row_verifier_enabled` / `_enforce` (both default **off**;
`stages.py` stage `settlement_row_verifier`):

- **Who is read:** every row with `settled=true` whose vote revalidation would not demote anyway,
  on both `/forecast` and `/pool/aggregate`, before the pool is aggregated.
- **What is asked** (own prompt since 2026-12-24, `settlement_row_reader.py`; the first version
  used the set-level gate's): does the event this article reports decide the question the row's
  way (`YES` for stance ≥ 0)? The reader sees the row's settled claims with quotes and event
  dates, up to 4 of its other claims, its publication date, and whether the question's deadline
  has passed. Model, samples and store are the set-level gate's (`settlement_verifier_model`,
  else `judge_model`; `settlement_verifier_votes`; the verdict store).
- **Read together:** rows with the same direction and the same event date share a call, up to 8
  rows, and the prompt asks for one answer per event. A row that arrives later is shown with up
  to 3 rows of its event that were already read; only the new row is decided. The shared answer
  is asked for, not enforced in code, so a late row can still differ from the earlier ones.
- **Four outcomes.** *accepted*: it decides the question. *early*: it happened and points the
  row's way, but the answer can still change; with `enforce` the row loses its settlement vote
  and nothing else (no stance cap, shown and scored as usual). *disputed*: another event, a plan,
  or the other answer; with `enforce` its `settled` flag is cleared before aggregation, while its
  stance still counts as ordinary evidence. *unchecked*: no `claims_detail`, a failed, partial or
  tied reading, or this request's budget spent. Only a complete decision (every sample answered
  for that row, strict majority) is stored and acted on; unchecked rows keep their vote, nothing
  is stored, and the next recompute reads them again.
- **Remembered** under the prompt that shows the row alone, so a verdict does not depend on which
  rows it was read with. The prompt says "not yet" or "has passed", not today's date: a row is
  read once, and once more when the deadline passes.
- **No double gate.** With `enforce`, a pin whose every vote was accepted takes no new
  set-level roll (`event=settlement_verifier outcome=skipped reason=rows_verified`). A verdict the
  store already holds for that exact vote-set still stands, so a remembered set-level veto
  (including one carried over from the previous verifier model) is never bypassed. A pin resting
  on any unchecked vote goes through the set-level gate exactly as before, fail-open included.
- **Budget:** `settlement_row_verifier_max_new` (default 10) new rows per request, all calls in
  flight at once, newest rows first. Remembered verdicts are free. One call may answer for up to
  8 rows, so its output cap is its own: `settlement_row_verifier_max_tokens` (4000). Expected volume: about 5 new rows on a normal
  day, up to about 150 on a burst day (Mark's estimate in retro#1197).
- **Wallet:** whatever the verifier runs on. In prod that is the hand-synced drop-in
  `infra/oracle-api.service.d/verifiers-gemini.conf` (Gemini 3.8 Flash on Vertex, GCP credit,
  retro#1225). Without it the code default falls back to `judge_model`, which is Claude.
- **Response:** `settlement_readings` (`url`, `state`, `reason`) on `/pool/aggregate` and
  `/forecast`, listed only under `enforce`, so a shadow run reaches no caller. Rows are keyed by
  URL because syndication dedup can drop rows before aggregation. The list is the whole current
  state: a row it does not name has no reading in force, so turning `enforce` off clears every
  dispute on the caller's next recompute. The daatan side (store the
  readings, show a disputed row as a neutral dot, leave it out of source and author scoring) is
  separate work.
- **Logs:** one `event=settlement_row_reading state= enforced= samples= agree= answer= stance=
  version= together= question= row= url= reason=` line per new decision (remembered verdicts are not re-logged),
  plus one `event=settlement_row_readings rows= accepted= early= disputed= unchecked= new= enforce=`
  summary per request that read anything.
- **Measured (offline, Gemini 3.8 Flash `low`, 3 samples).** On the 2026-12-15 shadow day the
  first version disputed 150 of 232 rows; read by hand, 116 were right but early and 11 had too
  short a quote. The current one, on the same rows: all 116 come back early and all 11
  accepted; of the 14 that were wrong, 11 lose their vote (8 disputed, 3 early) and 3 are accepted
  (a resignation "due in part to" the cause the question names). No event has two different
  answers (2 had). With articles arriving one at a time, 2 of 232 answers change. The prompt was
  adjusted once on these same rows, so a fresh day is still needed before any switch. `ENFORCE` stays off (Mark, 2026-12-17).
- **Disputed stance cap (Mark's choice B, 2026-12-15).** Dropping the vote does not stop a
  disputed row from moving an unpinned pool through its stance: the Spurs pool went 60 → 13
  on one NBA Cup row, and with the vote dropped it stays at 13. `settlement_row_verifier_cap_
  disputed` (default **off**) also clamps a disputed row's stance to
  ±`settlement_row_verifier_disputed_cap` (0.3, the precursor cap of retro#367) before pooling,
  under `enforce` only. The row keeps its direction and weight. Replayed on the frozen 12-13
  pool (`api/tests/fixtures/pool_corpus/pools.jsonl.gz`): Spurs 12.7 → 48.3 (stance 0 would
  give 55.5, the row excluded 60.2); Netanyahu-forms-gov reaches its NO pin at 3 either way,
  because there dropping the vote is enough. It is a separate switch because a false dispute
  now also weakens a correct row, and how often the reader disputes a correct row is what the
  shadow day measures. The response keeps the row's own stance; the live state is `cap=` on
  the `event=settlement_row_readings` line.
- **Turning it on:** after the full-day read of the Gemini verifier (retro#1225). Shadow first
  (`SETTLEMENT_ROW_VERIFIER_ENABLED=true` only) for one full daily requote, which also fills the
  store; then `SETTLEMENT_ROW_VERIFIER_ENFORCE=true`; then, if the shadow day showed few
  disputes of correct rows, `SETTLEMENT_ROW_VERIFIER_CAP_DISPUTED=true`; then a republish sweep
  of open forecasts, since a dispute changes already-published numbers. Fixtures:
  `api/tests/test_settlement_row_verifier.py`.

### 2.2 Per-article (gatekeeper LLM — `pipeline/src/tm/gatekeeper.py`)

| variable | scale | role | notes |
|---|---|---|---|
| `is_prediction` | bool | hard in/out gate | binary form of the same judgment as `relevance_score` |
| `relevance_score` | 0..1, default **1.0** when `is_prediction=true`, **0.0** when `is_prediction=false` | graded "how much would a forecaster update" | default is is_prediction-dependent (retro#524) — an unscored rejection can never read as "relevant" to a caller that checks only this field; an explicitly graded score (e.g. a 0.1 near-miss on a rejection) always passes through unchanged; squared downstream |
| `prediction_count_estimate` | int | debug only | — |

**Content-free input is rejected before the model is called** (retro#359, 2026-08-02).
`carries_proposition()` strips URLs, `t.me/` paths, `@handles` and `#hashtags`, then
requires a run of ≥2 Unicode letters to survive; if none does, `check_is_prediction`
returns `is_prediction=false`, `relevance_score=0.0`, zero token usage, no LLM call.
This is a **floor, not a filter** — the bar is "is there anything to judge", not "is it
substantive"; a 4-character Hebrew newsflash passes and is judged normally. It is the
one gatekeeper rule enforced in code rather than taught by the prompt, because the
failure it prevents is the model *inventing* content: measured 2026-07-31, a t.me post
whose entire text was `https://www.c14.co.il/article/1641278` was endorsed for 76 of 127
open forecasts at relevance 0.7–1.0 with fabricated justifications. Five articles of that
shape cost 644 judgments and 247 downstream Oracul runs. The guard sits inside
`check_is_prediction`, so it covers `/forecast` and `POST /relevance` alike — the latter
matters because news-indexer persists that verdict and it can be reused in place of a
fresh judgment (`reuse_supplied_relevance`), so a confabulated 1.0 does not stay
contained. **Reuse is allowlisted by caller** (retro#536, 2026-08-15):
`relevance_reuse_allowed_clients` (default `"default"`, the primary `ORACLE_API_KEY` that
the daatan backend uses) names the API-key clients whose supplied verdict may be reused.
`reuse_supplied_relevance` only ever said *reuse is on*, never *whose verdict* — so any
holder of any valid key could skip claim-aware judging for its own requests by setting
`relevance`/`is_prediction` on the request body. A non-allowlisted caller's verdict is
dropped at the API boundary (`event=supplied_verdict_dropped`) and the article is judged
normally: fail-safe, never a 4xx. Bare domains (`ynet.co.il`) are deliberately **not** stripped: the pattern that
catches them also eats ordinary abbreviations, and over-rejection here silently loses a
curated journalist's scoop, which is the failure news-indexer's rescue path exists to undo.

### 2.3 Per-source derived (`reduce_article()` in `api/src/forecast_api/forecaster.py`)

Every row below is a reduction over the article's `claims_detail` — one pure
function, so the same reduction can be replayed over a persisted pool row
(F1 item 3, retro#364). Before that the scalars were computed over the
in-memory extraction list and the claims were projected onto the wire
separately: one source, two computations, free to drift.

| variable | formula | notes |
|---|---|---|
| `avg_stance` | certainty-weighted mean over claims; settled claims *replace* the set | the source's vote. Per-claim, `stance` is clamped in code by two location-side guardrails before fusion, sign always preserved: `interested_party_stance_cap` (`tm/config.py`, **0.3**) on `verified=false` claims — an interested party's unverified assertion (retro#368, F20) — and `decider_intent_stance_cap` (**0.3**, retro#518) on `is_occurrence=false` claims with facet `announcement`/`denial` — a decider's own stated future intent, which the fact lane already capped at ±0.3 (`enforce_precursor_cap`) while the stance lane voted it at full magnitude (prod audit 2026-08-15: 71 of 119 such rows above 0.3, to \|0.85\|). The second cap is **forward-only**: `facet` ships 2026-08-10, never backfilled (1.9% of stored rows), so legacy rows age out. Deliberately a separate constant from the fact-lane `decider_statement_*_cap` knobs reserved for retro#486's refit. |
| `avg_certainty` | plain mean over **all** claims (incl. non-settled color quotes) | inconsistent with `avg_stance`'s settled-replacement. Per-claim, `certainty` is now capped in code at `interested_party_certainty_cap` (`tm/config.py`, **0.5**) whenever the extractor marked the claim `verified=false` — `enforce_interested_party_certainty`, the weight-side half of the interested-party rule (retro#378), in the `enforce_*` chain right after the stance half (retro#368). Unlike that cap, this number is the **prompt's own literal**, which nothing had enforced: 30.3% of live `verified=false` rows exceeded it (56/185, max 0.733, ten at exactly 0.70 with avg \|stance\| 0.76) — and that is a floor on the per-claim rate, since the stored value is the article-level reduction while `verified` is the dominant claim's. **Where it actually bites is narrower than "certainty is a weight" suggests**: `evidence_class_weight()` ignores certainty for any *classified* claim and the unclassified branch is already capped at 0.25 (F10/R3), so the pool weight does **not** move. What moves is (a) the within-article fusion — `claim_weighted_stance` weights claims by certainty, so an over-confident unverified claim now pulls its article's `avg_stance` and `fact_signal` less (matrix A20) — and (b) the number itself, which is persisted, carried on the pool wire, and is the weight fallback in `run_pool_aggregate` for legacy rows with no `evidence_weight`. It also matters ahead of R1, where per-claim certainty becomes the claim weight directly. |
| `rweight` | `0.5^(age/7d)`, floor 0.02; missing date ⇒ 1.0 | fail-open |
| `credibility` | leaderboard lookup | **1.0 for every source observed in prod** — layer currently inert |
| `quantitative_multiplier` | 4.0 if any claim carries an estimate, else 1.0 | stacks with the certainty-0.9 floor |
| **`weight`** | `credibility × avg_certainty × rweight × relevance_weight(relevance) × quant_mult` | pool weight. **`relevance_weight` is a lookup table, not an exponent (retro#394).** The gatekeeper does not emit a graded score — across 84,254 judgments it emits the edge labels of the prompt's own bands, with **exactly zero mass in (0.60, 0.70)**, so `relevance²` was arithmetic on a categorical value. In the live daatan pool 51.9% of voting rows sit at exactly 0.70 and 25.2% at 0.80, making this a **three-position switch, not a continuous dial** — and the 1.31× ratio between them was whatever squaring produced, not a choice. `RELEVANCE_BAND_WEIGHTS` (`aggregation.py`) is initialised to exactly `band²`, so nothing has moved yet; it exists so the numbers can be *chosen* once there is outcome data to choose them with (as of 2026-08-04 only 6 resolved BINARY forecasts have a usable pool — see retro#393). Off-band values still fall back to squaring. |
| `fact_signal` (shadow) | claim-weighted **mean** of per-claim `fact_signal` over the **same** scored claims as `avg_stance`; `None` if none carried one | Phase 2 fact-lane counterpart of `avg_stance`, un-fused from author assertion; **read by nothing in aggregation** — surfaced on `SourceSignal`/`sources[]` only for daatan persistence + the offline fact-lane gate harness (`pipeline/scripts/backtest_fact_signal_gate.py`: stance-vs-fact_signal paired Brier through the real `/pool/aggregate`). **Status honestly stated (retro#533, decided 2026-08-15): this is a diagnostic/guardrail lane, not a pricing lane in waiting.** The lanes are not independent in practice — corr(stance, fact_signal) 0.905 on `is_occurrence=false` rows (n=2,645), 0.73 whole-pool, with exactly one resolved prediction showing >0.1 divergence — so the paired-Brier gate structurally cannot accumulate discriminating data and the estimator-cutover framing is retired (`Daatan/docs/decisions.md` 2026-08-15). What the lane actually does, and keeps doing: precursor cap (retro#367), the decider-intent stance cap's key (retro#518), settlement gating, and the per-claim audit surface. Re-opening bar: ≥30 resolved predictions with lane divergence >0.1, arising organically from a future extractor change — then re-run the harness. Extraction-side, the FACT_SIGNAL prompt carries a **decider-statement exception** (2026-07-29, A/B-gated): an on-record statement by the actor/authority whose own act would resolve the claim — announcement or denial alike — enters the fact lane as a capped precursor instead of being nulled as opinion; assertions *about* the decider's intent by opponents or analysts stay claimed-and-unverified. A companion **negative-precursor ladder** (2026-07-29, WS5b, A/B-gated) generalizes the negative side beyond decider statements: any contrary reported fact — an obstacle emerging, a preparation reversed, an opposing development, a measured indicator moving against the event — enters the fact lane as a graded negative precursor instead of null, with the extreme negative reserved for established impossibility; this closes the measured null asymmetry (negative-stance rows nulled 33.0% vs 22.6% for positive, fact-era pool) while the mobilization regression keeps deflating (see `test_extractor_prompt.py::test_negative_precursor_ladder_present` for the A/B record). Wording is numeral-free by design (magnitude policy belongs in estimator config); see `test_extractor_prompt.py::test_decider_statements_exception_present` for the A/B evidence and re-run bar. Its facets `event_actors`/`event_target`/`is_occurrence`/`verified` ride from the **dominant** (max \|fact_signal\|) claim so they stay internally coherent. Magnitude for a **precursor** is enforced in code, not by the prompt (retro#367): `enforce_precursor_cap` clamps per-claim \|`fact_signal`\| to `fact_signal_precursor_cap` (`tm/config.py`, **0.3**) whenever the extractor set `is_occurrence=false`, in the `enforce_*` chain immediately before this fusion — so both the mean and the dominant-claim selection see the capped value. |
| `author_lean`, `author_lean_certainty` (shadow) | passed through from `ExtractionOutput` (retro #308/#309) — the byline author's OWN forecast | author-accuracy scoring lane; **not read by aggregation** |
| `consensus_view` (shadow) | passed through from `ExtractionOutput` (retro#686) — `expects_yes` \| `expects_no` \| `divided`, what the **article says OTHERS expect** | **EXPERIMENTAL, shadow**: populated and on the wire, read by nothing — and, unlike `report_kind`, **not yet stored**. `claims_detail` is a `Json` column in daatan, so a new per-claim field is persisted the moment the Oracul emits it; a per-source field needs its own column (`EvidencePoolArticle.authorLean` is the precedent) and that column does not exist yet. Until it does, the only place this field can be observed is a live `/forecast` response and the A/B harness's article-level fill. Sits beside `author_lean` because it is the same shape of question one step out — `author_lean` is what the byline thinks, this is what the byline says everyone else thinks — and the two must be able to disagree (*"analysts expect a cut, but this is wishful thinking"* is `expects_yes` with a negative `author_lean`). Its kill criterion is exactly that confusion: >20% of non-null rows carrying the model's own view rather than the article's. Phase 3 S2's shared-information detector is the consumer — the **gap** between a source's stated consensus and the pool is the shared component (Palley & Satopää 2023), and a pool of sources all reciting the same consensus is one observation, not N |
| `claim_actor`, `claim_predicate`, `claim_scope` (shadow) | passed through from `ExtractionOutput` (retro#697) — `{name, type}` plus two short phrases: the WHO / WHAT / WITHIN WHAT SCOPE of the **question's** event | **EXPERIMENTAL, shadow**: populated, on the wire, read by nothing, and — like `consensus_view` — **not yet stored**, for the same reason (a per-source field needs its own daatan column and `claims_detail`'s Json column only covers per-claim fields). The **only fields on `SourceSignal` that are not properties of the source at all**: they decompose the RELATED EVENT, so two articles about the same question should answer identically, and they are carried per-source precisely so that "should" is measurable. `PROMPT_PREFIX` § MATCH THE EVENT has required this decomposition since v1 and never gave the model a field to answer in, so the reasoning was demanded, discarded and unverifiable. Its consumer is `settlement_semantic`: `claim_subject_from_question` derives the same information by regex off the question text and labels every number it produces a lower bound for exactly that reason — `gate_predicate_echo` is 0.68 precision / **0.46 recall** through it. The mechanism behind that recall, measured on the 172 prod questions that have an evidence pool: the proxy's `event_terms` is the question's whole content-word bag (mean 5.9 terms, max **25**, 17% over eight) and the gate demands only ONE of them echo, so a wide bag makes it structurally unable to fire. `claim_subject_from_fields` (`proxy=False`) is the real constructor. **The 0.68/0.46 does not move retroactively**: every settled row in the pool predates v11 and carries no decomposition, so the re-score needs a pool extracted *after* v11 ships. **Rater caveat, measured (5 files × 5 runs):** Haiku 4.5 fills all three 130/130 and answers identically on every run of a case (consistency 1.00); Nova Lite fills `claim_predicate`/`claim_scope` 130/130 but `claim_actor` 117/130 — it writes `type: "team"` for sports subjects and the drop guard nulls the whole object — and its `claim_scope` wanders (1.45 distinct answers per case, sometimes the entire question text). Gate `claim_scope` on the rater; `claim_actor.name` and `claim_predicate` are usable from both. No prose section exists for these fields on purpose: five measured variants of one showed it never carried the fill and only cost Nova stance accuracy (see PROMPT_VERSIONS v11) |
| `claims_detail` | no reduction — the article's claims themselves, projected onto `ClaimDetail` (`build_claims_detail()`) | **F1/F15, retro#364.** Every other row in this table is a reduction; this is the layer they reduce *from* — literally: `build_claims_detail()` runs first and `reduce_article()` takes its output as input, so the persisted claims are the reduction's argument rather than a copy taken alongside it. Until this layer existed the inputs were discarded at the wire, so no reduction here was checkable and no history was re-scorable. Recorded POST-resolution — after the `enforce_*` chain and `resolve_stance_certainty()` — i.e. the values the fusion actually consumed. `test_claims_detail.py` pins each derivation individually *and* replays `reduce_article()` over the persisted claims alone, asserting it reproduces every scalar of the signal it produced (ordinary, settlement, and demoted-settlement paths). Per claim: `claim`, `quote`, `stance`, `certainty`, `specificity`, `prediction_type`, `evidence_class`, `quantitative_estimate`, `settled`, `event_date`, `fact_signal` + its four facets. Two collapses become visible only here: `evidence_class` is per-claim (the article carries only the most common one) and the fact facets are per-claim (the article carries only the **dominant** claim's), which is why an over-cap interested-party claim diluted by in-contract siblings is invisible above this layer (retro#378). Unlike `claims`, nothing is filtered — a claim with an empty summary still voted, so it is still kept. **Read by nothing in aggregation**; persistence surface only (daatan#1235), same shadow-field rollout as `author_lean` and `fact_signal`. |

### 2.4 Pool level (`aggregation.py`, `forecaster.py:799-932`)

| variable | role |
|---|---|
| `mean, std, ci_low, ci_high` | weighted-mean logit pool + dispersion, stance scale; SEM divides by Kish `n_eff = (Σw)²/Σw²`, and the width is floored at `1.96·pool_dispersion_floor/√min(n_eff, k)` so a unanimous pool cannot publish a point (F16). The `k = Σ min(wᵢ, decisiveness_floor)/decisiveness_floor` term (retro#382) keeps equal-weight row volume — N identical low-mass rows, where Kish `n_eff` = N exactly — from shrinking the floor on multiplicity alone; each statistic overcounts in the failure mode the other catches (`k` alone overpays a one-heavy-row pool ~22%), so the divisor takes the min. Matrix case C15 pins it |
| `evidence_mass = Σ weight` | thin-evidence CI widening (floor 0.5, inflation 0.45) |
| `diagnostics {n_eff_event, echo_ratio, width_disagreement, width_strength, shape, movement}` | **reporting only, all null** (retro#1067, Oracle 1.5 Phase 2 item 2.3). Present on every `/forecast` and `/pool/aggregate` response from `provenance.schema_version` 1.7. Nothing computes them yet; Phase 3 (retro#678) fills each one only once it has survived a scripted monthly report. Null means "not computed", never zero. No estimate reads them |
| `n_eff`, `age_adjusted_mass` (retro#458 Phase 2, reporting-only) | `n_eff` is Kish's `effective_sample_size(weight)` — the *exact* call the CI floor's `floor_n` divisor already uses, computed once and reused rather than twice. `age_adjusted_mass` is `evidence_mass` recomputed with `rweight` forced to 1.0 (`credibility × avg_evidence_weight × relevance_weight(relevance)`, no recency term) — "how much would this pool weigh if nothing had aged," always ≥ `evidence_mass`. Both are exposed on `ForecastResponse`/`PoolAggregateResponse` alongside `evidence_mass` (previously computed internally but never returned to callers); **neither feeds back into `mean`/`std`/`ci_low`/`ci_high`** — visibility only. Still populated on an abstained/off-topic result, mirroring `evidence_mass`/`thin_evidence`. |
| `mean_evidence_age_days` (Daatan/daatan#2525, reporting-only) | Weighted mean age, in whole days, of the pool's dated rows, taken on the final voting `weight` (`aggregation.mean_evidence_age_days`): a fresh row counts for more than a faded one, as in the pooled mean. Rows with no parseable date and zero-weight rows are left out of both sums. `null` when no dated row carries weight. Returned by `/forecast` and `/pool/aggregate`; computed on every branch, a pinned or abstaining pool included. Nothing in the estimate reads it. It is the input daatan needs to time-adjust the published number from current state instead of from a stored anchor. |
| `unpinned_mean`, `unpinned_std`, `unpinned_ci_low`, `unpinned_ci_high` (retro#1198, reporting-only) | The pooled estimate a settlement pin replaced, with the settled votes counted as ordinary evidence. Returned by `/pool/aggregate` only when `settled`; `null` when the pin stands on a pool that would otherwise abstain. daatan publishes it when its own bar says the pool does not back the pin. |
| `relevance_mass = Σ relevance²` | off-topic abstention (floor 0.05). **Deliberately still the raw square, not `relevance_weight`** (retro#394): this asks a different question — *is the whole set off-topic* — and its 0.05 floor was tuned against Σ`relevance²`. Routing it through the band table would silently retune the floor the moment those weights are changed. If the band weights are ever retuned, revisit this floor in the same commit. |
| `settled_directions → settled` | settlement pin ±0.94 when ≥2 valid votes agree — the count is over **independent clusters**, not rows, whenever a cluster assignment exists (retro#372: two syndicated copies of one report are one observation; rows without claim text stay singletons, so a missing claim layer never costs a vote; matrix case C19). **Revalidated per vote** (`settlement_vote_validity`, default on): an occurrence-direction vote needs a parseable `settlement_event_date` within `[claim_created_at, claim_deadline]` (creation lower bound on every archetype since 2026-08-16) and ≤ its article's date; a non-occurrence vote needs a closed window (dated anchors at most `settlement_post_deadline_grace_days` past it, or an undated vote from an article published within that grace — else `stale_undated_foreclosure`) or a dated in-window foreclosure. Valid votes in BOTH directions ⇒ pin suppressed (`settlement_conflict`) — unanimity, not majority. Count alone isn't enough either: `settlement_quality_floor` (**0.20** since 2026-08-02, retro#279/#372 — calibrated against every pin production had published; 0 disables) additionally requires the winning direction's combined per-source weight to clear a bar, else the pin is suppressed (`settlement_quality_floor`). The settling votes must also report **one event** (retro#1223): the count that reaches `settlement_min_sources` is taken over votes whose `settlement_event_date` lies inside one window of `settlement_event_agreement_days` (default **3**; negative disables), an undated closed-window vote fitting any window; otherwise the pin is suppressed (`settlement_event_dates_disagree`). Kill switch `SETTLEMENT_REVALIDATE=false` restores flag-trusting majority vote + `settlement_direction_allowed`. |
| `event_key_ids → weight × max/sum` | echo collapse, source-dependence Rule 1 (retro#780, umbrella #779, see 2026-09-03 entry below). Pool rows sharing an `event_key` (retro#682's paraphrase-invariant `(actor, target, day)` key, distinct from the Jaccard `cluster_ids` row below) are scaled so the group carries one row's worth: every member is multiplied by `max(group weights) / sum(group weights)`, which cancels out of the group's weighted-mean stance and leaves only its loudest member's mass. **`settings.event_key_dependence_collapse=True` ships it ON** — unlike every other row in this table, this is a structural-property justification (duplication invariance), not a backtest-gated one, so there is no exponent to tune. Applied before `cluster_ids`. |
| `cluster_ids → weight × k^-exponent` | correlated-evidence discount (retro#355). Pool rows echoing one development are grouped by shingle-Jaccard over their `claims_detail` text (`clustering.py`), and each member of a cluster of size `k` is scaled by `k^-exponent`, so the cluster carries `k^(1-exponent)` rows' worth instead of `k`. **`cluster_downweight_exponent=0.0` ships it inert** — the identity — so nothing has moved. Applied after the event-key collapse above, before `evidence_mass`, so the decisiveness floor is judged on independent mass rather than on echo. `relevance_mass` is deliberately NOT discounted (same reasoning as the band table above). |
| `source_ids → weight × factor_g` | source-lineage stratum balance, source-dependence Rule 3 (retro#782, umbrella #779, see 2026-09-03 entry below). Rows are grouped by `source_strata_map[source_id]` (`data/source_strata.json`, country+language) rather than by exact outlet, and each group's rows are rescaled to carry `1/n_strata_present` of total pool weight — grand-total-preserving, per `cap_source_mass`'s convention, a deliberate departure from the issue's literal normalize-to-1.0 spec. Strata below `min_stratum_share` of total weight merge into one shared "other" bucket. An outlet with no stratum mapping is its own singleton stratum. **`source_lineage_stratum_balance=False` ships it inert**; `min_stratum_share=0.0` is a placeholder pending the offline measurement (`api/scripts/measure_source_strata_782.py`). |
| `insufficient_data, reason, placeholder, articles_used/found` | abstention encoding |

Config constants (16): `recency_half_life_days=7`, `recency_floor=0.02`,
`logit_clamp=0.01`, `relevance_weight_floor=0.05`, `forecast_relevance_bar=0.0`,
`cluster_downweight_exponent=0.0`, `cluster_jaccard_threshold=0.40`,
`cluster_shingle_size=3`,
`syndication_title_similarity=0.8`,
`decisiveness_floor=0.5`, `thin_evidence_ci_inflation=0.45`,
`defer_on_thin_evidence=False`, `pool_dispersion_floor=0.05`,
`settlement_min_sources=2`,
`settlement_stance=0.94`, `min_certainty=0.9` (the setting is `settlement_min_claim_certainty`).
`logit_clamp` is not only the per-source log-odds guard: it also bounds the
pooled CI endpoints and (since F16) the thin-evidence widening term.

`forecast_relevance_bar=0.0` **means no per-article relevance bar on `/forecast`, which is
exactly what this path has always done** — an article was dropped only on `not is_prediction`,
and its graded score then went straight into `weight`. That made the bar an *entry-path*
property rather than a verdict property: news-indexer's rescue path requires
`relevance_score >= 0.7` before delivering, so an article the **same judge, same model, same
prompt** scores 0.30 was retired permanently if it arrived via rescue and **voted** if it
arrived via a cosine push, a retry, or on-demand search. Measured on daatan prod voting rows:
**1,186 of 5,827 (20.4%) below 0.7**, 220 at ≤0.40; by origin news-indexer 18.1%, retry
**45.5%**, analyze 42.1%. The gatekeeper prompt even delegates explicitly — *"When in doubt,
PASS — the graded relevance_score below handles weak or loose signal"* — to a threshold that
existed only in the other repo.

Making it a setting **defaulted to current behaviour** changes no forecast, and buys three
things: the number lives in one repo instead of none, raising it is a config change rather
than a code change, and the effective bar is returned as `relevance_bar` on every response so
a caller persisting the sources can record which admission regime produced each row and filter
its pool retroactively (retro#393 option (b)). Raising it to 0.7 would cut 20.4% of the voting
corpus and is **deliberately not done here**: the backtest that would justify it is not
powered — as of 2026-08-04 only **6** resolved BINARY forecasts have a usable evidence pool.
Note also that the score has zero mass in (0.60, 0.70], so every bar in that interval is the
identical filter (retro#394).
`cluster_downweight_exponent=0.0` **means correlated evidence is not discounted, which is
what pooling has always done** — `aggregate_pool` treats every row as independent, so twenty
outlets writing up one wire report read as twenty facts. Per-article classification quality
cannot fix that: however good the extractor gets, N echoes of one development are still one
development. The mobilization pool (`cmrazsvhd000701nsyiyzm2i7`) is 20/22 positive-stance
largely on a single *"sources say the Kremlin is considering a new wave"* reporting wave.

Clustering is **lexical, not semantic, and deliberately so.** retro#355 sketched reusing
news-indexer's pgvector near-dup machinery, but that lives in another service: retro has no
embedding dependency, and adding one buys a per-row API call on every recompute plus a model
whose drift would silently re-cluster history. The gate harness (#350) measures this change by
*replaying past pools*, which a non-deterministic clusterer cannot support. Shingle Jaccard
(`cluster_jaccard_threshold=0.40`, `cluster_shingle_size=3`) is free, exact and reproducible.
Single-linkage, so A~B and B~C puts all three together. A row with no usable text is always
its own singleton — missing text can never *cost* a source its vote.

**Threshold tuned 2026-08-09 (retro#414):** the original 0.5 was never once reached live (max
observed 0.457 across 24 pools), so the discount above could not fire regardless of the
exponent. `api/scripts/archive/eyeball_cluster_pairs.py` pulled the actual `claims_detail` text behind
every pairwise score in prod and printed it for review — the aggregate stats alone couldn't
distinguish real echo from coincidence. Most pairs down to ~0.30 turned out to be genuine
syndication of one report (the same Reuters/AP wire write-up run by several outlets, a Michael
Burry quote picked up by three headlines) — but two independent findings ruled out going that
low: (1) three pairs at 0.22–0.27 shared boilerplate lead-in text while reporting
**contradictory** claims (one said a Patriot-missile production license was granted, another
that it was refused) — clustering those together would suppress real disagreement, not just
double-counting; (2) `test_aggregation_matrix.py`'s own synthetic fixtures, whose default
per-source claim/quote template exists specifically so *different* sources don't cluster
(the docstring on `_prediction()` documents an earlier, worse version of this exact bug — see
retro#372), score an exact, source-name-independent **0.3333** against each other, a hard
structural floor a lower threshold would cross. `0.40` clears both: real margin above the
0.3333 fixture ceiling, and it still catches 4 unambiguous echo pairs (0.404–0.492, one
Hormuz-deal wire story plus an identical Trump quote) with zero contradiction or
fixture-collision risk. Not re-derived after a `claims_detail`-quality change (e.g. the
`title` fix sketched in retro#408); re-eyeball if one lands.

**Coverage is bounded by `claims_detail` today.** Neither `SourceSignal` nor
`PoolSourceInput` carries a title, so that field is the only cluster text either caller can
supply: a row without it is unclusterable and contributes nothing to
`event=evidence_clusters`. Coverage therefore grows only as the pool re-extracts, and the
measurement currently under-reports how much echo the corpus really holds — read early
cluster counts as a **lower bound**, not a rate. Adding a title to those two models is the
one change that would make legacy rows clusterable.

**Both weight sites derive the cluster text through the same `cluster_text_for_claims`**, or a
recompute would re-cluster rows `/forecast` already clustered — the same failure mode the band
table above guards against. This is the first estimator use of `claims_detail`, which
`run_pool_aggregate`'s whitelist comment reserved for exactly this issue; the recompute path
receives it via daatan#1264.

**Deliberately not enabled**, for the reason `forecast_relevance_bar` is not raised: the
verification path (#350 — Brier with vs without) needs resolved forecasts with a usable
evidence pool, and as of 2026-08-05 there are **6** — of which **0 carry a claim layer at
all**, so the backtest corpus and the resolved set do not yet intersect (#403). What ships
instead is the *measurement* — `event=evidence_clusters`, one line per pool:

| field | meaning |
|---|---|
| `rows` | pool rows handed to the clusterer |
| `textful` | rows with usable cluster text — **the real denominator** |
| `pairs` | comparisons performed, `C(textful, 2)` |
| `clusters` / `largest` / `echoed_rows` | the grouping that resulted; `echoed_rows=0` means no echo |
| `max_jaccard` | highest similarity seen, **threshold notwithstanding** |
| `hist` | comma-separated counts per 0.1-wide similarity band, summing to `pairs` |
| `threshold` / `exponent` | the settings in force, so a line stays readable after a retune |

**The line is emitted for every pool, including pools with no echo.** It originally fired
only when some cluster reached size ≥2, which made a zero unreadable — a pool too small to
compare, a pool of text-less legacy rows, and a pool of genuinely independent reporting all
wrote the same nothing. Measured 2026-08-05, that produced exactly **one** line (a synthetic
probe) across 180 `/pool/aggregate` and 374 `/forecast` requests.

The threshold **was** untuned — `max_jaccard`/`hist` exist exactly so it could be, and retro#414
did that tuning (2026-08-09, `cluster_jaccard_threshold` 0.5 → 0.40, see §2.4 above): the
conditional log could only ever show echo that *already* cleared the bar, so there was no data
below it to lower the bar onto until the unconditional line landed. Note this measurement
accrues at **traffic rate**, not at resolution rate: it observes pool structure rather than
forecast accuracy, so unlike enabling the discount it is not gated on the resolved-forecast
backlog.
`pool_dispersion_floor` is the minimum published interval width, as a
between-source standard deviation in probability space — **a policy number, not
a measurement**, in the same class as `interested_party_stance_cap`; see the
derivation of its ceiling and its 5.2% binding rate in `config.py`.
(`quantitative_anchor_weight` was deleted in the S2 cutover — its 4× premium
lives on as `evidence_class_weight["cited_probability"]`.)

### 2.5 Persisted in daatan (`prisma/schema.prisma`)

| variable | scale | notes |
|---|---|---|
| `ContextSnapshot.externalProbability` | 0–100 | the estimate at that moment |
| `oracleSnapshot.mean/std/ciLow/ciHigh` | 0–100 post-v1.31.2; `mean/std` raw −1..1 in older rows | second encoding of the same estimate; two scales across history, no version marker |
| `oracleSnapshot.sources[]` | raw | stance/certainty/credibility/settled only — relevance, recency, quantitative_estimate **not persisted** |
| `ContextSnapshot.kind`, `meta` | — | `'evidence'`/`'clock'` + glide provenance `{pLast,tLast,tEff,c,direction,cause}` |
| `Prediction.confidence` | 0–100 | schema-documented as *bot metadata*, in practice the denormalized current AI estimate (glide writes it) |
| `Prediction.aiCiLow/aiCiHigh` | 0–100 | denormalized CI; glide push-forwards both bounds through its power map (`temporal-clock.ts:274-275`) |
| `Prediction.settled/settledAt` | bool | **one-way latch** — set on any Oracul `settled=true`, never cleared (`context.ts:159,257,355`) |
| `Prediction.sentiment/consensusLine/sourceSummary` | — | bot-creation-time duplicates of stance/estimate/summary |
| `ContextSnapshot.summary`, `externalReasoning` | text | two parallel free-text explanations |
| `Commitment.aiProbabilityAtCommit` | 0–100 | frozen history — legitimate, keep |

Temporal metadata: `claimDeadline`, `claimDirection`, `claimArchetype`,
`tauLeadDays`, `classifierVersion` (+ pre-existing `resolveByDatetime`); glide
constants `PIN_LOW/HIGH = 3/97`, `MATERIAL_CHANGE_PTS = 1`, divergence
tolerance 72h.

## 3. Logical duplicates

1. **"The current AI estimate" exists in five places**: latest evidence
   `ContextSnapshot.externalProbability`; `oracleSnapshot.mean` (same number,
   second encoding, two historical scales); `Prediction.confidence`;
   `Prediction.aiCiLow/High`; the UI-computed `aiEstimate`. They are allowed to
   disagree — and do: after a glide, `confidence` moves while the latest
   evidence snapshot doesn't, which is exactly why the glide is invisible on
   the detail page while visible on feed cards (§4.2), and why `elections.ts`
   could misread `oracleSnapshot.mean`.
2. **Three knobs encode "trust this source's number"**: `certainty` as a weight
   factor, the `min_certainty=0.9` floor, and the ×4 `quantitative_multiplier`.
   All answer one question — *what class of evidence is this claim?* — and they
   multiply, so a quantitative source is boosted twice for one property
   (weight ≈ 3.6 vs ≈ 0.4 typical ⇒ 60–70 % of pool mass in a 5-source pool).
3. **Two relevance judgments from one LLM call**: `is_prediction` (binary) and
   `relevance_score` (graded). The binary one is ≈ `relevance < 0.2` with extra
   failure modes.
4. **Four "how much evidence" measures**: `evidence_mass`, `relevance_mass`,
   `articles_used`, and post-widening CI width. Two floors + an inflation
   constant + an escape-hatch flag govern what is one monotone ladder
   (abstain → wide CI → trusted CI).
5. **Two boundary-pin conventions defined independently**: retro
   `settlement_stance=0.94` (⇒ 97/3) and daatan `PIN_LOW/HIGH=3/97`. They
   coincide today by arithmetic luck.
6. **Bot-era leftovers duplicating Oracul fields**: `sentiment` ≈ sign(stance);
   `confidence` ≈ the estimate (dual use is the schema's worst naming trap);
   `consensusLine`/`sourceSummary` vs `summary`/`externalReasoning`.

Deliberate non-duplicates, for the record: `claimDeadline` vs
`resolveByDatetime` (claim semantics vs platform deadline — the divergence rule
needs both); `aiProbabilityAtCommit` (frozen history).

## 4. Three questions re-examined

### 4.1 Do we need `relevance²`, or is relevance already implicit in stance?

**Relevance cannot live inside stance.** The pool is a *weighted mean* of
logits: a stance-0 vote is not an abstention, it actively drags the pool toward
50 %. "This article doesn't bear on the question" must therefore be expressed
as weight ≈ 0 — a value can't do it. And empirically the extractor does not
self-attenuate: it is conditioned on the question and maps whatever it finds
onto it (observed in prod: a 2023 live-blog got stance −0.46 / certainty 0.84
on a 2026 question; an encyclopedia background page got stance +0.5). Certainty
doesn't absorb it either — assertiveness is orthogonal to aboutness.

What *is* redundant nearby:

- `is_prediction` vs `relevance_score` — one judgment, two outputs (cluster 3).
  Collapse to the graded score with an explicit gate threshold.
- The **square** is a tuning choice, not information. The gatekeeper prompt's
  rubric (0.7–1.0 / 0.3–0.6 / 0.0–0.2) already builds convexity into the scale;
  squaring on top of that is a second, undocumented convexity. Either fold the
  desired shape into the prompt rubric and use `relevance¹`, or keep the
  exponent as a **named config constant** (`relevance_exponent`) so it is
  visibly a calibration knob. No information is lost either way.
- `relevance²` currently does triple duty (weight factor, `relevance_mass`
  floor, inside `evidence_mass`) — §5 S3 collapses the floors.

Verdict: **keep relevance as a weight; delete the binary twin; make the
exponent explicit.** The real relevance problem is not the formula but the
judgment: it is graded on topical match while the weight treats it as
evidential bearing — the wrong-timeframe leak (F-35's "removed from the
program in 2019") passes topical relevance with full marks.

### 4.2 What exactly do we do with the range (CI)?

Computed in retro (`pool_sources`: weighted SEM in probability space, 1.96×,
then thin-evidence widening, then the F16 `pool_dispersion_floor` widening;
settlement pins substitute a fixed narrow band and are **exempt-by-design**
from the dispersion floor — `_settlement_pin` runs after it and replaces the
interval outright, deliberately, per its own docstring (retro#383). The
alternative (move the floor after the pin) would shift `ci_high` on 85.4% of
settled snapshots in prod for no epistemic gain, since the pinned mean is
already inside the pool clamp. Matrix case C11 pins the exemption as an
invariant: at that case's `n_eff ≈ 2`, the floor would otherwise demand a
published width of ~0.277 (stance scale); the settlement pin instead
publishes ~0.17.
persisted twice (snapshot JSON + denormalized `Prediction.aiCiLow/High`),
displayed in three places, and **consumed by no decision anywhere** — not the
glide anchor, not alerts, not commitment locks, not scoring.

Display inventory and why it "sometimes" appears:

| surface | source | shown when | file |
|---|---|---|---|
| detail-page gauge band | `aiEstimate.ciLow/High ?? Prediction.aiCiLow/High` | both defined AND `ciHigh > ciLow` AND not abstained | `Speedometer.tsx:228`, `ForecastDetailClient.tsx:479-481` |
| detail-page "± N %" line | latest evidence snapshot's `oracleSnapshot` | `oracleSnapshot` present AND `ciHigh > ciLow` | `ContextTimeline.tsx:404-406` |
| feed card "AI: X±N%" | `Prediction.confidence` + `aiCiLow/High` | both non-null AND `ciHigh > ciLow`, else bare "X%" | `ForecastCard.tsx:406-418` |

Concrete hide conditions (all observed or reachable in prod):

1. **Zero-width CI**: a single-article pool has `std=0`; if its (4×-inflated)
   evidence mass clears the 0.5 widening floor, `ci_low == ci_high` and every
   surface hides the band — observed 2026-07-08 (`mean=0.900 std=0.000
   ci=[0.900,0.900]`, mass 0.587, one article). The band disappears exactly
   when uncertainty is highest.
2. **LLM-fallback snapshots** have no `oracleSnapshot` ⇒ timeline "±" hidden;
   the gauge then falls back to `Prediction.aiCiLow/High`, which may be a
   *stale* band from an earlier Oracul write around a fresh fallback needle.
3. **Abstention** (`insufficientData`) hides needle and band.
4. **Legacy rows**: forecasts whose latest write predates the denormalized
   columns have null `aiCiLow/High` ⇒ card shows bare "X%".
5. **Card vs detail disagree by design**: the card reads glide-updated
   `Prediction.*`, the detail gauge reads the latest *evidence* snapshot — the
   two surfaces can show different numbers and different bands for the same
   forecast on the same day.

Verdict: the CI is an elaborately computed decoration. Either make it
load-bearing — enforce a minimum width for n < 3 sources (fixes hide-condition
1 at the source), render it on every surface from the same accessor, and gate
high-confidence alerts / commitment locks on width — or stop computing
`std`/SEM and ship a three-level confidence label derived from evidence mass.
The half-maintained middle is what produces "sometimes I see it, sometimes
not".

### 4.3 Are the indexer-push / initial-estimate / analyze paths symmetric?

**No — and there are five paths, not three.** The estimate on
`Prediction.confidence`/`aiCiLow`/`aiCiHigh` can be written by five code paths
with four different ideas of what "evidence" is (all refs daatan `d742ce90`):

| | evidence fed to the math | limit | snapshot writer | persists `externalProbability` | notifies |
|---|---|---|---|---|---|
| **A** creation | *none* — express-generate is a plain LLM read of searched articles (`expressPrediction.ts:335`), express-guess calls the Oracul **question-only** (`express/guess/route.ts:32`) | — | **none** (writes `Prediction.confidence` directly, no snapshot — `forecast.ts:229`) | — | none |
| **B** indexer push | caller-provided matched `articles[]` (`news-indexer/context/route.ts:88`) | **uncapped** daatan-side (`.min(1)`, no `.max()` — `:35`); 15 retro-side | `saveNewsIndexerMatch` (`context.ts:218`) | yes | crossing + Telegram news-match |
| **C** analyze | daatan `oracleSearch` → 15 `articles[]` (`[id]/context/route.ts:107,177`) | 15 | `saveContextUpdate` (`context.ts:129`) | yes | crossing |
| **D** backfill | daatan `oracleSearch` → 15 `articles[]` (`oracle-backfill.ts:26`) | 15 | `saveOracleSnapshotOnly` (`context.ts:337`) | **no — left null** | crossing |
| **E** clock | none (pure arithmetic from anchor) | — | `saveClockSnapshot` (`context.ts:378`) | yes (`kind='clock'`) | none |

All of B/C/D land as identical `kind='evidence'` rows distinguished only by a
marker string in `externalReasoning` — downstream, the timeline and gauge
cannot tell them apart. The concrete asymmetries that produce flip-flops:

1. **No writer compares evidence richness before overwriting.** A 1-article
   news push clobbers a 15-article analyze estimate and vice versa; no
   `articles_used`/mass comparison exists in any writer (`context.ts:154,254,352`).
2. **A vs B/C answer different questions.** Creation numbers come from an LLM
   opinion or a question-only Oracul run (retro's own search chain); B/C feed
   explicit article sets. The first analyze after creation typically moves the
   number even with zero news — different evidence universe, not new evidence.
3. **B is uncapped, C/D are capped at 15** — different evidence masses for the
   same claim, overwriting each other.
4. **D writes `Prediction.confidence` but leaves the snapshot's
   `externalProbability` null**, so the chart and the glide anchor
   (`getLatestEvidenceEstimate` filters non-null, `context.ts:296`) ignore the
   backfill point while the gauge shows it — the clock then glides from an
   *older* anchor than the displayed number.
5. **Only C nulls the estimate on `insufficientData`** (`context.ts:152`); B
   skips the write instead, D marks-attempted without clearing — so estimates
   flip between "—" and a value depending on which path ran last.
6. **In C/D, `confidence` is written conditionally but the CI unconditionally**
   — a run can blank the band while leaving the needle from a previous run
   (value and interval from different runs on one gauge).
7. **No cross-path cooldown.** C's 1 h cooldown keys on `contextUpdatedAt`,
   which B and D deliberately don't update; and the crossing alert re-fires on
   every cross-below-then-above, so B→C→B ping-pong re-alerts.

Verdict: the *math* is shared (same retro pool for B/C/D), but the *evidence
supply and persistence* are not symmetric in any respect that matters. The
fix is not to tune the paths individually but to funnel them: one
`recordEstimate(forecastId, oracleResponse, origin)` writer that (a) always
persists the same fields including `externalProbability` and `articles_used`,
(b) stamps `origin` as a structured field instead of a reasoning string,
(c) refuses to overwrite a strictly richer recent estimate with a strictly
poorer one (or at minimum persists enough to make that policy possible), and
(d) owns the settled latch and all notifications. Path A should either call
the same funnel or be labeled a user draft, not an AI estimate.

## 5. Simplification proposals

Ordered by leverage; each independent.

- **S1 — one canonical estimate stream, one writer, one reader.** Every
  estimate change (evidence or clock, any origin path) goes through a single
  `recordEstimate` funnel (§4.3 verdict) that writes a `ContextSnapshot` with a
  structured `origin`; `Prediction.confidence/aiCiLow/aiCiHigh` become a cache
  of the latest row maintained only by that funnel; every reader (gauge, chart,
  card, elections, API) goes through one accessor. Drop
  `oracleSnapshot.mean/std/ciLow/ciHigh` (keep `sources[]` + raw response for
  audit). Kills cluster 1 and §4.3 asymmetries 1/4/5/6 — including the
  invisible-glide and card-vs-detail classes of bug.
- **S2 — replace (stance, certainty, quantitative_estimate) with
  (p, evidence_class).** One probability per claim (stance ≡ 2p−1 becomes
  derived) plus an enum: `reported_fact`, `cited_probability`,
  `cited_share` (polls/seat counts — explicitly *not* a probability),
  `reporting`, `opinion`. Source weight becomes
  `class_weight[evidence_class] × recency × relevance^k` — one lookup table
  replaces certainty-as-weight, the 0.9 floor, and the ×4 multiplier (cluster
  2), and makes "confident op-ed ≠ confident fact" expressible. *Shipped in
  two rounds (see §8): the weight-formula half above (shadow-classify → class
  weight cutover); the stance→p schema rename ("one probability per claim")
  did not — `PredictionExtraction.stance` is unchanged, evidence_class was
  added alongside it rather than replacing it.*
- **S3 — one evidence ladder.** Single monotone rule on `evidence_mass`:
  `< m_abstain` ⇒ insufficient_data; `< m_trust` ⇒ widen CI proportionally;
  else trust. Off-topic folds in naturally (relevance is already inside the
  mass); the separate `relevance_mass` floor only exists to protect the
  unweighted-mean fallback, which disappears once abstention below `m_abstain`
  replaces it (cluster 4).
- **S4 — delete dead weight.** `specificity` (never emitted), `std` (derive
  from CI), `is_prediction` (≡ `relevance < 0.2`), and either seed
  `credibility` or remove it from the formula until the leaderboard is real.
- **S5 — one shared pin constant.** Define the boundary once (97/3) with
  `pinReason ∈ {settlement, impossibility, glide_terminal}` on the response and
  snapshot (cluster 5).
- **S6 — retire or namespace bot metadata.** Rename `Prediction.confidence` →
  `aiProbability`; drop `sentiment`/`consensusLine` or mark creation-time-only;
  collapse the free-text explanation fields (cluster 6).

Net effect: ~40 → ~25 variables; three multiplicative trust knobs → one enum;
five estimate homes → one; the 2026-07-08 incident classes become structurally
impossible rather than patched.

## 6. Evidence-pool design — making the paths symmetric (accepted direction)

§4.3 showed the paths are asymmetric in evidence supply and persistence.
"Symmetric" hides two different symmetries; one is free, one has real
trade-offs. Both are adopted here as the target design.

**Goals** (product intent behind the symmetry requirement):

1. One forecast = one trustworthy estimate — never a number that depends on
   *which mechanism* ran last.
2. Every estimate built the same way, from the same evidence universe,
   whichever path triggered it.
3. Movement is explainable: a change is either new evidence or the clock,
   visible on the page; one article never rewrites the whole basis.

**Part 1 — persistence symmetry (the funnel; no downsides).** All paths write
through one `recordEstimate(forecastId, oracleResponse, origin)`: identical
fields every time (including `externalProbability` and `articles_used`),
structured `origin` instead of a marker string, one cooldown and notification
policy, single owner of the settled latch, one reader accessor (= S1).

**Part 2 — evidence symmetry (the pool; the real change).** daatan maintains a
canonical **evidence pool per forecast**. Every path only *adds* articles to
the pool; every estimate is computed over the whole pool. Retro stays
stateless — every call becomes the already-existing caller-articles form, and
retro's own search chain is demoted to a discovery step that feeds the pool.
The clock stays outside the pool as a post-transform (TEMPORAL_MODEL_PLAN
§3.1).

| aspect | current | target |
|---|---|---|
| evidence basis | whatever the triggering path had (push = matched articles only, uncapped; analyze/backfill = fresh 15-article search; creation = LLM opinion or question-only run) | the forecast's full pool, always |
| news push | *replaces* the estimate with one computed from the pushed 1–8 articles | adds article(s) → recompute; a new article moves the number by its weight share only |
| analyze | independent search that overwrites the push estimate (and vice versa) | search *discovers new* pool members → same universe, no flip-flop |
| creation number | unlabeled LLM guess written into `Prediction.confidence`, no snapshot | labeled draft; the funnel produces the first pooled estimate asynchronously |
| overwrite policy | none — a 1-article run clobbers a 15-article run | moot: estimates are cumulative, not competing (funnel persists `articles_used` regardless) |
| glide visibility | chart filters clock rows; gauge shadowed by last evidence snapshot | automatic once every reader uses the funnel's accessor |

**Known problems and their mitigations** (each is a precondition or a design
constant, not a reason to drop the direction):

| problem | mitigation |
|---|---|
| memory makes errors sticky — a false settled article keeps voting (today it washes out on the next run; the F-35 estimate "recovered" precisely because runs are memoryless) | settlement hardening (code-enforced settled-claim rules, clearable latch) **and** per-article admin exclusion ship *before* the pool |
| stale-mass accumulation: with a weighted mean and recency floor 0.02, fifty stale articles ≈ weight 1.0, enough to outvote two fresh ones | drop the recency floor *inside* the pool (it exists to protect single-old-article calls, which the pool makes moot) + cap pool at top-N by current weight or hard age cutoff |
| re-extracting the whole pool per update is too slow/expensive (~2–4 s, 1–2 k tokens per article) | cache extraction per (article, question): daatan persists extracted signals, or retro accepts pre-extracted signals / caches per-article; also kills the 25 s-timeout volatility |
| identity change: the Oracul stops being "answer a question by searching" and becomes "score this evidence set" | conscious decision — same shape later needed for polls/market prices as first-class evidence (TEMPORAL_MODEL_PLAN §5 open question) |
| duplicates across days (same wire story pushed repeatedly) | move syndication dedupe from per-call to per-pool |
| what symmetry does **not** fix: single-source dominance is a weights problem (cluster 2) | S2 (`evidence_class`) proceeds independently |

**Sequencing:** funnel (S1) → settlement hardening + exclusion → pool with
pruning + extraction cache. S2 in parallel at any point.

## 7. Production evidence (2026-07-08)

- False settlement pins: F-35-to-Turkey pinned to 3 % at 09:26 by 2-of-6
  sources whose *background sentence* ("Turkey was removed from the F-35
  program in 2019") was elicited as an accomplished-fact settlement; daatan
  latched `settled=true` (one-way), page then showed "Outcome reported" beside
  a recovered 52 % estimate. McConnell forecast pinned to 97 % for ~4 h by
  2-of-15 sources against a pool of ≈ 47 %.
- Glide live but invisible: prod requote 2026-07-08 examined 72, glided 8
  (deltas 1–4 pts), unchanged 41, skippedNoAnchor 23 — none of it rendered on
  the detail page (chart filters `kind='clock'`; gauge shadowed by the latest
  evidence snapshot).
- Volatility: same-question estimates swung 30–50 probability points across
  same-day re-runs on 1–4 surviving articles (search nondeterminism + 25 s
  per-article timeouts + memoryless runs).

## 8. Implementation status (2026-07-09)

Shipped, in the accepted sequencing order (§6):

- **S1 / funnel (persistence symmetry)** — daatan #1053: every estimate path
  (creation, analyze, news-indexer push, backfill, requote clock) writes
  through one `recordEstimate` with an `ORIGIN_POLICY` table; snapshots gain
  structured `origin` + `articles_used`; needle+band updates are atomic;
  backfill now sets `externalProbability`. Reader side — daatan #1055: one
  `getProbabilityHistory` accessor (includes clock rows), chart renders glide
  as hollow dots, gauge reads the funnel cache instead of the latest evidence
  snapshot. DB semantics documented in daatan `docs/DATABASE.md` (#1054).
- **Settlement hardening** — retro #244: settlement-grade gates
  (`settlement_min_claim_stance`/`_certainty` = 0.9), settled claims skip
  stance/certainty realignment, direction guard via optional
  `claim_direction`/`claim_deadline` (fail-open), extractor prompt rule
  against historical-background "settlements" (the F-35 failure mode),
  demotions/suppressions logged (`settlement_demoted`/`settlement_suppressed`).
- **Adjacent-event prompt hardening (2026-07-12)** — extractor prompt section
  "THE EVENT ITSELF vs. ADJACENT EVENTS" (renamed/consolidated into "MATCH THE
  EVENT — do not credit a near-miss as the event" by #323 — see the
  2026-07-26/27 addendum below): a definitively reported fact about an
  adjacent event (a member leaving when the claim is about the organization, a
  similar-but-different action, a different arena) must not settle the claim or
  carry ±1.0 (the Illouz/Likud incident: "MK leaves Likud" scored stance +1.0
  settled=true for "a party withdraws from the race", pushing the estimate to
  93–99%). A/B sampling on the incident article (temp 0, n=10): nova-lite fails
  10/10 without the section, 8/10 with it — the section is hardening, not a fix;
  nova-lite at temp 0 is NOT deterministic and is sensitive to prompt whitespace.
  The reliable lever is a stronger extractor model (nova-pro 2/5; gemini-2.5-flash
  and flash-lite 0/3; gemini-2.5-pro 0/2 — all on the unmodified prompt). DONE
  2026-07-12: prod extractor switched to Claude Haiku 4.5 (0/10 failures, stance
  +0.37 deterministic, 3.7s, $1/$5 per M) via systemd drop-in on the Oracul host +
  Bedrock IAM grant (see infra/iam/README.md §4); verified live — the incident
  article now scores stance +0.31 / settled=false (~66%) instead of +1.0/settled
  (99%). Batch pipeline (`truthmachine.service`) stayed on nova-lite until
  retro#778 (2026-09-08): measured batch call volume at ~2-3% of live's meant the
  cost of converging both lanes onto Haiku was immaterial, so `tm/config.py`'s
  `extractor_model` default now IS Haiku and batch inherits it with no override.
- **Extractor guard consolidation (2026-07-26/27)** — three more prompt guards
  in the same "don't let a near-miss read as the event" family, all in
  `extractor.py`:
  - retro#299 "Unverified claims by an interested party — cap certainty": a
    claim of fact made by a party TO the underlying dispute about its OWN
    actions, casualties, or results (a belligerent's own damage count, a
    company's own success claim) carries certainty no higher than 0.5,
    however declaratively worded, unless the article also reports
    independent confirmation (a different party, a neutral observer,
    satellite imagery). Stance sign and magnitude are unaffected — only
    certainty is capped, since wartime/dispute self-reporting is routinely
    inflated or unverifiable.
  - retro#304 "The capability/intent cap applies PER CLAIM, not to the
    article's overall urgency": the existing capability/intent cap
    (|stance| ≤ 0.3 for a demonstrated capability, threat, or expectation
    that is not yet an occurrence) now explicitly applies to each claim
    independently — five capability/intent signals reported in one urgent,
    saturated article are still five separately-capped signals; their
    number or density does not itself aggregate into occurrence.
  - retro#300/#317, merged by #323 into "MATCH THE EVENT — do not credit a
    near-miss as the event" (the section this doc quoted above as "THE EVENT
    ITSELF vs. ADJACENT EVENTS"): the WHO/WHAT/SCOPE decomposition now nests
    three subsections instead of three separate headings — the original
    subject/action/arena adjacency test, #317's new named-actor rule (a fact
    about a different party in the same broader conflict is NOT evidence for
    a claim naming specific parties — "Iran strikes Jordan" is not "Iran
    strikes Israel", even the same night of the same crisis; capped at
    |stance| ≤ 0.2, certainty ≤ 0.3, never settled), and a short "a date does
    not excuse a near-miss" note (a clean, verifiable date on an adjacent
    fact does not promote it to a settlement — decide the match first, check
    the date second, never the other way around).
- **Prod data fixes (2026-07-08)** — F-35 `settled` latch cleared (audit found
  no other bad latches); all 409 pre-v1.31.2 `oracleSnapshot` rows normalized
  to percent, removing the two-scale historical caveat from live data.
- **elections.ts scale fix** — daatan #1057 + elections #18: `meanToProbability`
  rewritten as a percent pass-through (round + clamp [0, 100]) instead of
  converting `oracleSnapshot.mean` as if it were stance-scale; moved into
  `forecast-view.ts` next to `stanceToConfidence` (which correctly stays
  stance-scale — it reads per-source `sources[].stance`, not the aggregate).
- **Settlement realignment gate** — retro #246: the #244 realignment-skip now
  keys off `settlement_grade(...)`, not the raw `settled` flag. A below-grade
  `settled` claim citing a `quantitative_estimate` previously kept its raw,
  unrealigned stance while still earning the ×4 anchor weight premium from
  that estimate; it now goes through `resolve_stance_certainty` like ordinary
  evidence.
- **daatan claim-field wiring** — daatan #1061: analyze, news-indexer push,
  the admin Oracul-sources backfill, and bot voting now forward the
  prediction's stored `claimDirection`/`claimDeadline` on every Oracul call,
  arming the #244 direction guard (previously fail-open everywhere — nothing
  sent the fields). `ClaimDirection.NONE`/null are omitted, never sent as the
  literal string `"none"` (this API's `claim_direction` is a strict
  `Literal["arrival", "survival"]` — anything else 422s).
- **Clearable settled latch** — daatan #1062: `clearSettledLatch` +
  `DELETE /api/admin/forecasts/[id]/settled`, admin-gated, surfaced as a
  "Clear settlement" button on the forecast page when `settled=true`. Was
  the §6 precondition alongside settlement hardening; the F-35 incident's fix
  is no longer a one-off manual DB `UPDATE`.
- **Evidence pool — foundation layer only** — daatan #1063: new
  `EvidencePoolArticle` table, one row per `(predictionId, urlHash)`, the row
  itself doubling as the extraction cache. analyze/news-indexer/backfill
  shadow-write their per-source signal here in addition to their existing
  writes. **Nothing reads this table to compute an estimate yet** — the
  recompute-over-pool cutover (per path, plus retro's search demoted to
  discovery-only, dedup moved per-pool, recency floor dropped inside the
  pool) is still open, per the table below. `excluded` column reserved
  (unused) for the still-open per-article admin exclusion feature.
- **S2 — shadow-classification** — retro #248: extractor prompt +
  `PredictionExtraction.evidence_class` (`reported_fact` / `cited_probability`
  / `cited_share` / `reporting` / `opinion`, optional, fail-open to null on
  ambiguity). Classified and logged (`event=evidence_class_shadow`, later
  renamed `event=evidence_class_weighted` below) for observability on real
  traffic before the cutover; not yet on the `/forecast` response.
- **S2 — weight-formula cutover** — retro (this PR): `class_weight` lookup
  table added to `ApiSettings.evidence_class_weight`, replacing
  certainty-as-weight, `resolve_stance_certainty`'s 0.9 floor's effect on the
  cross-article `weight` term, and the standalone ×4
  `quantitative_anchor_multiplier` (deleted). Cross-article
  `weight = credibility × class_weight[evidence_class] × recency ×
  relevance²`; `class_weight["cited_probability"] = 4.0` keeps the old ×4
  anchor premium verbatim (same France World Cup regression protection,
  reproduced against the new formula in `TestFranceWorldCupRegression`).
  Unclassified evidence (extractor omitted `evidence_class`) falls back to the
  claim's own `certainty` rather than a lookup, so partial classification
  coverage doesn't regress weighting quality — see `evidence_class_weight()`
  in `aggregation.py`. Full table: `cited_probability=4.0`,
  `reported_fact=1.0`, `cited_share=1.5`, `reporting=0.6`, `opinion=0.25`
  (new calibration beyond the ported ×4 anchor value; expect retuning once
  more real-traffic `event=evidence_class_weighted` volume accumulates).
  `evidence_class` still isn't on the `/forecast` response — internal
  weighting input only. **This is what actually fixes single-source
  dominance** — the France World Cup and Opta-anchor classes of regression
  are now protected end-to-end, not just at the pure-function level.
- **Per-article admin exclusion** — daatan #1068: admin-only "Evidence pool"
  panel on the forecast page, `PATCH .../evidence-pool/[articleId]` toggles
  `EvidencePoolArticle.excluded`. Not yet enforced by any computation — the
  last §6 precondition is now buildable-on-top-of, not itself the cutover.
- **`evidence_weight` exposed on `/forecast`'s `SourceSignal`** — retro #251:
  the per-source `avg_evidence_weight` forecaster.py already computes
  internally (S2's resolved `class_weight`/certainty-fallback value) is now a
  response field, so a caller can persist it per pooled article. The
  `evidence_class` taxonomy itself and the `class_weight` lookup table stay
  internal to retro — only the resolved number crosses the API boundary.
  First concrete step of the recompute-over-pool cutover below: without this,
  a future recompute would silently fall back to certainty for every article,
  since evidence_class was never persisted anywhere outside retro's own
  request lifetime.
- **`author_lean`/`author_lean_certainty` exposed on `/forecast`'s
  `SourceSignal`** — retro (author-scoring redesign, follows #308/#309): the
  byline author's OWN directional forecast, which the extractor already emits
  on `ExtractionOutput` (per article×question), is now carried through
  `_process_article` → the per-source `SourceSignal` so daatan can persist it
  per pooled article and score author accuracy later. **Deliberately NOT a
  variable in this doc's sense** — it never enters `aggregate_pool()` or any
  weight; it is the *author-scoring lane*, kept separate from the estimate on
  purpose (the whole point of the un-fusing work). Shadow end-to-end: null on
  cached/old responses, populated only on fresh extractions. `author_lean` is
  the direction the author expects the event to **resolve**, deliberately
  independent of whether they *approve* of it — a 2026-07-24 prompt refinement
  after a wild-data analysis found critical op-eds that concede an event is
  happening (e.g. a column against an inevitable US–Saudi nuclear deal) leaking
  a negative lean; disapproval/alarm is sentiment, not a directional forecast.
- **`evidenceWeight`/`relevanceScore` persisted into daatan's pool** — daatan
  #1071 + #1073: `EvidencePoolArticle` gained both columns, threaded through
  the full `OracleSource` → `enrichOracleSources` → `addArticlesToPool`
  funnel. `relevance_score` was a second, independently-discovered gap of the
  same class — never captured anywhere in daatan's pipeline at all, not just
  missing from the pool; without it a recompute would have treated every
  article as fully on-topic. The pool now carries everything
  `aggregate_pool()` below needs.
- **`POST /pool/aggregate` — the recompute endpoint** — retro (this PR):
  every step of `run_forecast()` *after* its per-article extraction loop
  (relevance off-topic safety net, logit pooling, thin-evidence CI widening,
  settlement override) extracted into one pure function,
  `aggregate_pool()` (`aggregation.py`), now shared by the live pipeline
  **and** the new endpoint — a recompute over an accumulated evidence pool
  can never silently drift from what a fresh run of the same evidence would
  produce. The new endpoint takes a list of already-extracted per-source
  signals (stance/certainty/credibility/relevance/evidence_weight/
  published_date/settled — exactly what a `SourceSignal` or a persisted
  `EvidencePoolArticle` row already has) and reruns this math — no search,
  no LLM calls. Recency is recomputed fresh against "now" for each source's
  `published_date`, not a stored value, so an article decays further by the
  time of a *later* recompute even if nothing else about it changed — the
  whole point of recomputing over a pool. `forecaster.run_forecast()` itself
  now calls `aggregate_pool()` too (full existing test suite passed
  unchanged post-refactor — 200/200 — proving the extraction preserved
  behavior exactly). 8 new tests for `aggregate_pool()`, 8 more for the
  endpoint.
- **The pool wire carries identity and claims** — retro#364 (F1+F15, Phase 1
  Tier S): the contract above was **eight anonymous scalars**. A pool row
  could not say which article it was, which outlet published it, what kind of
  evidence it carried, or which claims produced its numbers — so claim-level
  weighting (R1), the factored taxonomy (R5), per-claim credibility
  attribution (F3), the R6 shadow pool and **all** retroactive backtesting
  were blocked by the wire rather than by their own difficulty. We cannot
  re-score history we never kept. `PoolSourceInput` is now widened
  additively with `url` / `source_id` / `outlet` / `evidence_class` /
  `fact_signal` + its four facets / `claims_detail`, and `SourceSignal`
  emits `claims_detail` on every `/forecast` (see §2.3). **`run_pool_aggregate()`
  reads none of them** — the estimator keeps exactly the eight-scalar
  whitelist it had, deliberately, so that spending this data stays the job of
  the issues that own each mechanic (R1; #355 clustering; #372's cluster-aware
  settlement), each with its own R8 movement report. Per R8 this shipped as
  additive persistence only: the aggregation trace matrix moved **zero** cases,
  and `test_claims_detail.py` pins the estimate bit-identical (whole response
  object, ordinary and settlement paths) whether or not a caller sends the new
  fields. Storage half: daatan#1235.
  **Item 3 of the fix — the scalars are now *derived*, not parallel** — landed
  next: `reduce_article()` is the single named reduction from `claims_detail`
  to the article's stance / certainty / evidence_weight / evidence_class /
  settlement / fact lane, and the loop calls `build_claims_detail()` first and
  feeds it in. Same formulas, same order, same floats — a refactor, verified by
  zero movement across the 57 matrix cases; an implementation of "derived" that
  moved a number would have quietly imported R1 (claim-level weighting), which
  is Phase 2 and gated on the shadow pool. Because the function is pure, it is
  also the replay path: a stored pool row can be re-reduced offline, which is
  what makes backtesting, R1 fitting and F3 attribution possible on history.

Open, in suggested order:

- Evidence pool — the recompute-over-pool cutover, remaining steps: daatan
  shadow-compares `/pool/aggregate`'s result against each `analyze` run's
  live estimate (log only, not user-visible); cut `analyze` over to trust
  the recompute (highest-traffic, most self-correcting path); extend to
  `news-indexer` + `backfill` once stable in prod; move dedup + drop the
  recency floor inside the pool; decide `creation`-path scope (structurally
  harder than the others — creation uses `expressPrediction.ts`, not
  retro's Oracul at all, so it can't reuse this funnel without its own
  design pass).
- S3–S6 and the remaining small known defect from §7: `credibilityWeight`
  still ≈1.0 for all real sources — **not a code bug** (investigated
  2026-07-09): `get_credibility_weight()` is correctly implemented, but
  `data/leaderboard.json` on the Oracul host has been frozen since
  2026-03-28 (no cron/systemd timer/workflow anywhere regenerates it), and
  even that stale snapshot only ever scored 5 Israeli outlets against a
  2022-dated historical backtesting harness (`data/events/*.json`)
  architecturally disconnected from the live production pipeline's 19+
  actively-scraped international sources. Fixing this for real means
  building a resolution-outcome feedback loop (daatan `Prediction` resolves
  → which sources contributed → retro scoring) — its own design pass, on par
  with the evidence pool / S2 above, not a quick fix. **That loop is now
  built (§9), and retro #337 wires it into `get_credibility_weight()` behind
  `RESOLUTION_SHADOW_CREDIBILITY_ENABLED`. The code default is still off; in
  production it is switched on by the drop-in
  `resolution-shadow-credibility.conf` (retro#1263, Mark's decision
  2026-12-21), so this paragraph no longer describes live behaviour.**

## 9. Credibility feedback loop (scoped 2026-07-10)

Design: extend the existing OpenSkill/ELO/Brier scorer (`tm/scorer.py`) to
score sources against real daatan resolutions instead of only the frozen,
hand-curated vault (`data/events/*.json`) — rather than build a second,
parallel credibility mechanism. Ships in shadow mode: the resolution-informed
score is computed and logged alongside the live `credibility_weight`, but
does not affect live Oracul forecasting math until it's been watched for a
while, mirroring the pool-recompute shadow-compare rollout in §6/§8.
Excludes `opinion`-class articles from the signal — an op-ed disagreeing
with how a claim resolved isn't the same kind of credibility failure as a
reported fact being wrong. Relies on OpenSkill's own `μ − 3σ` conservative
estimate to protect established sources from one bad resolution, rather than
a second bespoke decay layer.

retro has no code path that calls out to daatan or reads its DB — the whole
system is one-directional (daatan always initiates). So daatan pushes;
retro never pulls.

Small-tasks breakdown, in order:

- **Ingestion endpoint (storage only)** — retro #254 (merged): `POST
  /leaderboard/ingest` accepts one resolved forecast's per-source stances
  (`ResolutionSourceInput`: source, stance, evidence_class,
  credibility_weight, evidence_weight) plus the outcome, and appends them to
  `data/resolution_feedback.jsonl`. Idempotent on `prediction_id` (an
  in-memory guard, reloaded from disk at first use, same lazy-cache shape as
  `leaderboard.py`'s `_cache`) — a fire-and-forget retry from daatan can
  never double-count a source's history.
  `DELETE /leaderboard/ingest/{prediction_id}` undoes one ingest when an admin reverts a
  mistaken resolution (daatan#2077): it removes the lines, clears the dedup keys and rescores.
- **`evidence_class` exposed on `/forecast`'s `SourceSignal`** — retro #255
  (merged): found while scoping the resolution hook below — daatan's
  `EvidencePoolArticle` only ever persisted the *resolved* `evidence_weight`
  number (#251/#1071), never the `evidence_class` label itself (deliberately
  kept internal by #251). The opinion-exclusion rule above needs the actual
  label — `evidence_weight` alone can't tell an opinion-class article apart
  from a low-certainty unclassified one, since both can land at a similar
  numeric weight. Same class of gap as the `relevance_score` discovery during
  the pool-recompute cutover (§8 step 2b) — a consumer need emerged that the
  original "stays internal" design didn't anticipate. Exposed as the
  article's most common non-null `evidence_class` among its claims (a claim-
  level field collapsed to article level, same shape as `avg_evidence_weight`
  itself). 4 new tests.
- **daatan: resolution hook** — daatan #1083 (merged, v1.45.0, same PR
  persisted `evidenceClass` on `EvidencePoolArticle`, mirroring #1071's
  funnel for `evidenceWeight`): when a **BINARY** `Prediction` resolves with
  a definite outcome, `pushCredibilityFeedback()` fire-and-forget POSTs the
  forecast's non-excluded, non-`opinion`-class pool articles to the endpoint
  above (same `.catch()`-wrapped pattern as `addArticlesToPool` /
  `shadowCompareRecompute`). Skips VOID/UNRESOLVABLE (no outcome to score
  against) and MULTIPLE_CHOICE (stance has no clean meaning for an option's
  correctness).
- **retro: shadow scoring** — retro (this PR): **replay-from-scratch per
  ingest, not true incremental updates** — resolved via `AskUserQuestion`
  once this step actually started, because scoping it surfaced a fact the
  original interview didn't have: `Scorer.run()` has never mutated a
  persisted `Rating` between runs — every run rebuilds all ratings from a
  fresh `PlackettLuce()` model and replays the *entire* vault from scratch.
  True incremental updates (the interview's literal Q4 answer) would have
  been a new architectural pattern in this codebase; replay reuses
  `Scorer.run()`'s exact proven logic, costs nothing extra at realistic
  resolution volumes, and is self-healing (a future scoring-logic fix
  applies to all history on the next call, not just new data) — while still
  satisfying Q4's actual goal of no new scheduled job, since the replay runs
  synchronously inside the `/leaderboard/ingest` request handler itself.
  `resolution_scorer.py`'s `rescore_from_disk()` reuses `tm.scorer`'s
  `brier_score`/`stance_to_prob` helpers and the same winners-beat-losers
  `PlackettLuce.rate()` call `Scorer._update_skill()` makes, replaying
  `data/resolution_feedback.jsonl` into a **separate**
  `data/resolution_leaderboard.json` — `get_credibility_weight()` never
  reads it. Re-enforces the opinion-class exclusion itself (not just
  trusting the caller already filtered it) so a future `/leaderboard/ingest`
  caller can't silently bypass the rule. A single-source resolution (no
  ranking counterparty) still contributes its plain Brier accuracy, just no
  OpenSkill rating movement — mirrors `Scorer.run()`'s own two-tier
  behavior (global stats always accumulate; the skill/ELO update is
  separately gated on ≥2 competing sources), a gap caught in review before
  merging. New `GET /leaderboard/resolution-shadow` exposes the shadow board
  for the observe step below. 9 new tests.
- **Author-scoring lane (author-scoring redesign, Phase 1 step 3;
  2026-07-25)** — the same ingest now also carries an optional
  `author_signals` array (byline `author`, `outlet_name`, `author_lean`
  [−1..1], `author_lean_certainty`, `evidence_class`), pushed by daatan from
  the pool's `author_lean` shadow columns (`outlet_name` is the article's
  `source` when news-indexer has no outlet row for it — daatan#1835; the
  2026-10-11 ledger was patched to match, 187 of 229 signals filled).
  `rescore_authors_from_disk()`
  replays it per **(byline author, outlet)** into
  `data/resolution_author_leaderboard.json`, exposed at
  `GET /leaderboard/author-shadow`. Two deliberate departures from the
  stance lane: **opinion-class rows are included** (author_lean is the
  author's own lean — opinion is the signal), and within one resolution an
  author's rows are **averaged first** (one Brier per author per outcome —
  the shape validated on gate datapoint #1). Shadow only: nothing reads it
  into `/forecast` weighting.
- **Author `bits` (daatan#2259, 2026-11-19)** — each author-board row also
  carries `bits`, the author's log score against a coin flip summed over
  their scored resolutions: `log2(P(outcome) / 0.5)` per resolution, with
  `P = (mean_lean + 1) / 2` clipped to `[0.05, 0.95]` (`BITS_PROB_CLIP`).
  A correct 0.9 call earns +0.85, a correct 0.73 call +0.55, a hedge (0.5)
  0, and a wrong 0.9 call −2.32. The clip caps one wrong certainty at
  −3.32. Unlike Skill (sign only) and the averaged Brier, it pays for
  confidence when right. Same records and the same per-resolution mean
  as the rest of the board; it appears on the board file at the next
  ingest's replay.
- **Per-resolution experts probability (daatan#2266, 2026-11-20)** — the
  same replay also writes `data/resolution_author_leaderboard_resolutions.json`,
  served at `GET /leaderboard/author-shadow/resolutions`: one row per scored
  resolution with `prediction_id`, `outcome`, `experts_prob` and `bylines`.
  `experts_prob` treats the experts as one forecaster: each byline's mean
  lean as `(mean_lean + 1) / 2` (the prediction the board scores, bylines
  grouped through the identity map), averaged over the resolution's bylines.
  daatan's combined people / AI / experts board reads it. It has to come from
  here, not from daatan's pool: the ledger keeps what each push stored, and
  the current pool had drifted (28 of the ledger's 43 forecasts, mean gap
  0.12). Shadow only.
- **Consensus inputs on `author_signals` (daatan#2259 phase 2,
  2026-11-19)** — four optional, recorded-only fields per signal:
  - `published_date`;
  - `consensus_snapshot_prob`: daatan's published probability at its last
    evidence snapshot strictly before the article;
  - `consensus_prior_prob` and `consensus_prior_n`: the mean `(stance+1)/2`
    of the forecast's earlier pool articles, and how many there were.

  They exist so a later "bits vs consensus" can score against what was
  believed when the author wrote. They are captured at ingest because
  ledger entries are never rewritten. Nothing scores them yet.
- **Known residual in `author_lean` (retro #326 — documented, deliberately
  not fixed)** — the Behrendt/tagesschau class: commentary that *concedes the
  event is happening* but imports its downstream-consequence worry as a
  negative lean still leaks (extracted claims all arrival-affirming, lean
  still negative). Two prompt attempts did not flip it (one made the broader
  case worse), so it stands deferred on the same evidence bar as everything
  else in this lane: revisit only if the resolution-time author Brier
  (retro #315 — still outcome-starved) shows the subclass matters.
- **Byline identity merge (retro #329; wired in after datapoint #1)** —
  `rescore_authors_from_disk()` groups raw bylines through
  `_load_identity_map()`, which fetches news-indexer's curated
  `Person`/`PersonAlias` map (`GET /authors/admin/people`, the same
  `NEWS_INDEXER_URL`/`NEWS_INDEXER_API_KEY` retro already uses for search)
  and flattens it into `{alias: canonical_name}`. Fetched fresh once per
  rescore call — no caching, the curated set is small (a dozen-ish people)
  and replay-from-scratch already re-fetches everything else. **Fails open**
  to `{}` on any error (missing config, timeout, non-200, malformed
  response), falling back to the raw whitespace-normalized byline — same
  convention as every other news-indexer-backed dependency in this repo.
  Normalization also strips Hebrew niqqud/gershayim marks so diacritic
  variants of the same byline (the exact case news-indexer #161 hand-curated
  for Ynet/Ynetnews) collapse to one key even before an alias exists.
  Because scoring replays from scratch, curating a new alias in news-indexer
  retroactively merges that author's whole history on the *next* rescore —
  no backfill needed.
- **Per-resolution dedupe in the stance lane (retro #337)** — `rescore_from_disk()`
  now averages a source's rows within one resolution before scoring, as the
  author lane always did. The row-level version put a source with mixed-sign
  rows into **both** `winners` and `losers`, so it competed against itself in
  `rate()` and the loser write-back clobbered its winner update — 28 such
  source-resolutions across the first 6 real ingests (one resolution alone:
  113 rows over 30 distinct sources, 12 of them on both sides). It also made
  `predictions` count *articles*, overstating independent evidence: 14 sources
  had ≥8 rows while **none** had ≥8 distinct resolutions. Any shadow-board
  ordering eyeballed before this fix was unreliable. `articles` is now reported
  alongside `predictions`, mirroring the author board.
- **Cutover — the credibility signal is Brier, not `skill_conservative`
  (retro #337)** — `get_credibility_weight()` reads the resolution-shadow board
  when `RESOLUTION_SHADOW_CREDIBILITY_ENABLED=true` (code default **off**; on
  in production through `infra/oracle-api.service.d/resolution-shadow-credibility.conf`,
  retro#1263).
  Measured before choosing: reusing the vault's `1.0 + skill_conservative/25`
  transform would have been a **no-op**. σ barely moves in these large
  multi-team OpenSkill matches, so `μ−3σ` stays pinned near 0 — weights spanned
  **0.986…1.016 (1.03×) on the real board** and 0.951…1.037 (1.09×) simulated at
  100 resolutions, i.e. a source right 90% of the time would outweigh one right
  20% of the time by ~9%, noise against `class_weight` (16×) and recency (50×).
  The *ranking* is fine (corr +0.98 with true accuracy); the absolute scale is
  not. Brier separates properly (corr −0.98, ~2.5× spread at 100 resolutions):

      b_shrunk = (brier_mean·n + prior_n·0.25) / (n + prior_n)
      weight   = clamp(1.0 + (0.25 − b_shrunk)·slope, w_min, w_max)

  Brier 0.25 — uninformed, or consistently hedged — maps to exactly 1.0, so an
  unknown source is neutral by construction. Shrinkage toward that prior
  (`resolution_shadow_brier_prior_n`, default 10) replaces a minimum per-source
  count: it degrades smoothly instead of at a cliff, so a newcomer with two
  lucky calls lands near 1.05 rather than at the upper clamp. One global gate,
  `resolution_shadow_min_global_predictions` (default **15** as of retro#341;
  originally 50 per retro#337's uncommitted simulation, corr ~0.97 there —
  but #341 found 50 unreachable in any useful timeframe on the real claim mix
  and that nobody had checked anything between n=6 and n=50.
  `pipeline/scripts/archive/simulate_shadow_gate_correlation.py` fills that gap
  against the real weight formula: corr reaches 0.91 by n=15, the lowest n
  clearing a 0.90 bound), holds every source at 1.0 until the dataset as a
  whole is worth trusting. The OpenSkill fields stay on the board for
  display/ranking only.
  **Replace, not blend:** under the flag the vault is never consulted, and a
  source without resolution history falls back to neutral 1.0 — not to a frozen
  2022 backtest of 5 outlets, which would reintroduce exactly the stale-score
  ambiguity the cutover removes. Flag off ⇒ byte-identical to the pre-#337 path.
  **The key is the row's source name (retro#1263, 2026-12-21).** The board is
  replayed from the ledger, whose `source` is the name daatan stores for a row:
  the forecast's own `source_name` (the search result's source, else the
  URL-derived id), so `ynet.co.il` or a Telegram channel's name. Until
  retro#1263 the flag-ON lookup asked by the URL-derived id instead (`ynet`,
  `t.me`) and missed 34% of the live pool rows whose source is on the board
  (9,593 of 27,891 on 2026-12-21): they would have got 1.0. `credibility_key()`
  picks the key for the board in use, the name with the flag on and the URL id
  with it off (the vault is keyed that way).
  **One outlet is one source on the board (Mark's decision, 2026-12-21).** An
  outlet reaches the ledger under several names: another edition's domain
  (`ynetnews.com`), a subdomain (`finance.yahoo.com`) or a search provider's
  display name (`BBC`). Each name used to be scored on its own record:
  `ynet.co.il`/`ynetnews.com` had 50/27 resolutions, `aljazeera.com`/`.net`
  59/57, `bbc.com`/`bbc.co.uk` 42/20, `yahoo.com`/`finance.yahoo.com` 30/13.
  `source_identity.OUTLETS` lists each outlet's names under one board name, and
  `canonical_source()` applies it both where the board is replayed and where it
  is looked up, so the two always agree. A listed domain also takes its
  subdomains. The ledger keeps the raw names, so a change to the list takes
  effect at the next rescore, with no re-ingest. A test keeps every domain that
  `_DOMAIN_MAP` groups together merged here too. Two names of one person (a
  Telegram channel and their own site) are not merged. On the 2026-12-21 ledger the
  board goes from 177 sources to 157. Each gunicorn
  worker re-reads the board within a minute of a change on disk
  (`shadow_refresh_loop`); before, only the worker that took the ingest did,
  and the other kept the old board until the daily refresh.
  **Watch `evidence_mass`:** it is `Σ weight`, so it feeds `decisiveness_floor`
  and thin-evidence CI widening. Weights centre on 1.0 by construction, but on
  the 6 real resolutions the mean lands at 0.950 — poorly-scoring pools will
  widen their CI slightly sooner.
- **Flipping it is manual, and gated on evidence** — run
  `pipeline/scripts/backtest_shadow_credibility.py` against a copy of the box's
  `resolution_feedback.jsonl`: it pools each resolution twice (shadow weights vs
  flat 1.0), leave-one-out, and compares Brier. On today's 6 resolutions it
  reports shadow **0.0018 worse** — the honest answer at that sample size, and
  the reason the gate is 15 rather than 6. When it turns convincingly positive,
  set the env var and restart `oracle-api.service`, no deploy. **Turning it off
  again stops new weights only:** a row's weight is stamped when it is read,
  daatan stores it and `/pool/aggregate` reuses it, so rows read while the flag
  was on keep their weight until they are read again.
  **2026-12-21, 78 resolutions (retro#1263):** shadow 0.2085 against flat
  0.2087, 38 resolutions better, 38 worse, 2 the same: no measurable gain
  either way. Weights 0.750–1.118 over 177 sources, mean 1.008. On the 153
  live pools that day the flag would move a number by 0.06 points at the
  median and 1.13 at most, change the whole-percent figure on 19, change no
  pin, and narrow the range by 0.02 points at the median (−3.1 to +0.9). Mark
  chose to switch it on once the key is fixed (retro#1263), knowing the gain
  is not measurable yet. With one source per outlet (same day, 157 sources):
  shadow 0.2090 against flat 0.2092, 42 better, 34 worse, 2 the same; weights
  0.750–1.112, mean 1.006. Against the board without the merge it moves a
  live number by 0.01 points at the median and 0.35 at most, and changes the
  whole-percent figure on 5 of the 153.
- **The manual vault is legacy** — `data/leaderboard.json`, `data/events/*.json`
  and `tm.scorer.Scorer.run()` are retained *only* as the flag-off fallback and
  as test-fixture coverage. Nothing in production has called `Scorer.run()`
  since the vault froze on 2026-03-28 (no cron, timer or workflow does — it is
  reachable only via `python -m tm.scorer` and the pipeline tests), so naming it
  legacy is intent, not a functional change. Full retirement — deleting the
  module, the event fixtures and their tests — stays a separate decision;
  "unused but documented" is a stable end state too.
- **The author lane is deliberately NOT part of this cutover.**
  `author_lean` / `resolution_author_leaderboard.json` feed no live number.
  They score a *person's own directional record*, opinion-class **included**,
  because the columnist's opinion is the signal; the source lane scores
  *whether an outlet's reporting was right*, opinion-class **excluded**. The two
  boards deliberately invert that rule, so folding author scores into
  `get_credibility_weight()` would destroy what each one measures. Author-level
  weighting, if ever wanted, needs its own design pass.

## 10. Recency weighting is only as good as the upstream date (2026-07-13)

A single mis-dated source can dominate a pool exactly like a mis-scored one.
The Netanyahu "next government" forecast on elections.daatan.com sat at
83–91 % against a curated panel's 45 % even after the process-vs-outcome
prompt fix (§7-adjacent gatekeeper/extractor work, retro #262) shipped. Root
cause was one source: a Dec 29, 2022 JNS opinion column — confirmed via its
own `article:published_time` / JSON-LD `datePublished` metadata — got
re-crawled by news-indexer and stamped `published_at ≈ 2026-07-11`, then fed
to the Oracul as fresh, near-certain settlement evidence
(`stance=1.0, certainty=0.95, settled=true`) for an election three and a
half months in the future. At this repo's 7-day `recency_half_life_days`
(`api/src/forecast_api/config.py`), the wrong date alone gave the source
~50× its correct weight (`recency_weight≈1.0` vs. the ~0.02 floor it should
have gotten) — enough on its own to anchor the pooled mean high regardless
of gatekeeper/extractor prompt logic. `evidence_class_weight`'s
`opinion: 0.25` discount (§5) never got a chance to apply either: the
extractor classified the claim as `reported_fact`, not `opinion` — a
correctly-labeled op-ed would still have been weighted down, but recency was
the dominant term either way.

**This was a data-quality bug at ingestion, not a poolable-signal bug** —
fixed upstream in `news-indexer` (PR #122): `trafilatura.bare_extraction()`
defaults `with_metadata=False`, which skips `extract_metadata()` entirely, so
`result.date` was always `None` and every article — not just this one —
silently fell back to crawl time instead of its real publish date. An
extractor-prompt attempt at catching this class of error at the LLM level
("a 'next X' claim needs its precipitating milestone confirmed, not just the
outcome asserted") was drafted and validated against it first — 0/5 effect
on the live production model (Haiku 4.5), because the article body (byline
stripped) reads identically to a genuine fresh report; the one differentiator
(true publish date) is exactly the field the ingestion bug corrupts. Not
pursued further. If a pooled estimate looks anomalously confident again,
check the suspect source's `published_at` against its own page metadata
before assuming the extractor or gatekeeper prompt is at fault.

## 2026-08-01 — quantitative rewrite guarded by evidence class (retro#362, lane-soundness F5)

`resolve_stance_certainty` used to fire on ANY non-null `quantitative_estimate`
— no class guard — while the extractor prompt's qe section itself listed "poll
number, seat projection" and "the poll puts Candidate Y at 45%" as qe-worthy
figures and the `cited_share` class definition simultaneously called the same
figure "explicitly NOT a probability". Measured on prod (2026-08-01): 117
COMPLETE pool rows carried qe, 47 of them `cited_share` vs 14
`cited_probability` — Knesset seat shares rewritten to `stance = 2×share−1` at
certainty 0.9, bit-exact on single-claim rows. Both sides fixed: the rewrite
now applies only to `evidence_class == "cited_probability"` (unclassified
claims are also left alone — missing data must not increase influence), and
the prompt's qe section extracts probabilities of the event only, routing
shares/seat counts to `cited_share` + Numeric-thresholds stance comparison.
End-state remains a typed quantity `{value, kind}` (lane-soundness plan R4);
this guard is the interim protection. Persisted pool rows extracted before
this fix keep their rewritten stances (daatan does not store qe, so they are
not recomputable) — the 47 cited_share rows predate it and age out by recency.

## 2026-08-01 — the aggregation trace matrix is committed (retro#370, lane-soundness R8)

Every mechanic described above now has a pinned fixture. `api/tests/fixtures/aggregation_matrix/`
holds 57 cases in four groups — A intra-article composition (20), B fabrication
and the defences (17), C pool dynamics (14), D evidence-class boundaries (6) —
replayed through the real `run_forecast` by `api/tests/test_aggregation_matrix.py`
with only the gatekeeper/extractor calls, the leaderboard lookup and the clock
stubbed. Everything else in the chain (the date enforcers, settlement grading and
settled-replace, `claim_weighted_stance`, `resolve_stance_certainty`,
`evidence_class_weight`, `pool_sources`, thin-evidence widening, `aggregate_pool`
with settlement revalidation) executes as production code, so the numbers pin the
estimator rather than a test-local copy of its arithmetic.

Why fixtures and not a backtest: R8. Agreement with the live system measures
consistency, not correctness — it certifies any change that preserves an existing
bug — and at N < 20 resolutions a Brier holdout is noise. So no aggregator or
architecture change ships on agreement alone; the bar is zero *unexplained*
fixture movement plus a PR that names the case IDs it intends to move.

Each case carries hand-written directional invariants alongside the generated
snapshot (the snapshot says what the estimator does, the invariant says what the
case is about), so a PR cannot regenerate its way out of a behavioural claim. 27
cases are tagged `known_bad` with the finding that indicts them (F1 ×6, R3 ×5,
F12 ×4, F2/F4/F16 ×3 each, F9, F20, F23) — those are the snapshots the Phase-1
PRs are *supposed* to move. Regenerate with
`AGG_MATRIX_UPDATE=1 uv run pytest tests/test_aggregation_matrix.py`; the git diff
is the movement report. Full conventions: the README in that fixture directory.

Config is not overridden by the harness — cases run against `settings` as prod has
it, so a class-weight refit (D3) or a floor change surfaces as declared fixture
movement. The same case bodies are intended to become F22's extraction-drift
canary, run against the live extractor on a schedule.

## 2026-08-01 — missing data no longer increases influence (retro#366, lane-soundness R3: F13+F10+F14)

Three places resolved an absence to the *most favourable* value available. Each
was found separately; they are one anti-pattern, so they ship as one PR.

- **F13 — missing article date.** `recency_weight` returned a neutral **1.0**
  when the date was missing or unparseable: the single best multiplier the term
  can produce. An undated article therefore outweighed an honest, dated
  three-week-old report by 50×, and the less we knew about a source the more it
  was worth. It now decays straight to `recency_floor` (0.02) — treated as
  maximally stale rather than maximally fresh. A missing *reference* date or
  `half_life_days <= 0` is a different thing (recency switched off) and still
  returns 1.0 for every article alike.
- **F10 — missing `evidence_class`, pool side.** The unclassified fallback
  resolved to the claim's own `certainty`, uncapped. Certainty [0, 1] and the
  class table [0.25, 4.0] are incommensurable scales sharing one slot, so a
  confident unlabelled claim (0.95) out-weighed an identically confident claim
  the classifier *did* label `reporting` (0.6). The fallback is now
  `min(certainty, evidence_class_weight_unclassified_cap)` with the cap at 0.25,
  the weakest class's weight: an unlabelled claim can tie the weakest labelled
  one and never beat it, while a hedged unlabelled claim still resolves below
  that on its own certainty. The same cap applies in `run_pool_aggregate` to a
  legacy row with no stored `evidence_weight` — the same missing-data shape.
  (F10's *fusion-side* half — class weights weighting claims within an article —
  stays deferred: the destination architecture deletes the fusion step.)
- **F14 — zero-weight pool.** `pool_sources` has a zero-total guard that
  replaces the weights with a flat 1.0 each, so a pool in which every source was
  blocked by credibility and/or zeroed by relevance produced an *unweighted*
  answer from exactly the rows the weighting judged worthless. `aggregate_pool`
  now abstains first with `reason="no_usable_weight"`, regardless of
  `defer_on_thin_evidence` — no weight at all is not thin evidence, it is no
  evidence. `all_articles_off_topic` still takes precedence when both hold.

Measured before choosing constants (prod, 2026-08-01, 5729 COMPLETE evidence-pool
rows): **4 rows (0.1%)** carry no `published_date`, touching 1 of 115 pools;
**33 rows (0.6%)** are unclassified and *all* of them sit above the 0.25 cap
(certainty 0.38–0.74, mean 0.58); **22 rows (0.4%)** have no stored
`evidence_weight`, all above the cap; **0 of 115 pools** have zero total weight,
so F14 is purely defensive on today's traffic. The blast radius is small in every
direction — these are guards against the shapes that are rare precisely because
they are pathological.

### An article we cannot date is dropped (retro#705)

`forecaster` used to derive `article_date` twice in the same flow: the pooling
layer took `result.published_date or None` and let `recency_weight` fail open,
while the extraction layer took `result.published_date or datetime.now()`. An
undated article was therefore presented to the gatekeeper and the extractor as
**today's news**.

That value is not a display field. It is the calendar anchor
`_apply_relative_date_override` walks "on Friday" against, so an undated old piece
could hand `enforce_settlement_event_date` a fresh, plausible, wrong `event_date` —
the one thing a positive settlement requires. It also made that guard's
future-dated check vacuous, since nothing can be after today. And it contradicted
the extractor prompt one level up, which says *"Never substitute the article's own
publication date for an event the article does not actually date."*

Both call sites now go through `_resolve_article_date`: provider date, then the
date in the URL path (`/2024/03/15/`), then **drop the article** — logged as
`event=article_outcome outcome=no_date` with an `ArticleDebug(outcome="no_date")`,
checked before the fetch so a dropped article costs no request and no per-host
throttle slot. This is the rule the batch path has always applied
(`web_search_ingest.py`'s `skipped_no_date`); the live path now matches it.

Blast radius, measured on prod before the change (13,196 COMPLETE evidence-pool
rows): **20 rows (0.15%)** carry no `published_date`, and **0 of 618 settled rows**
do. Latent, not live — filed and fixed as the guard it is. `ArticleInput`'s
`published_date` is consequently optional only for callers whose URLs carry the
date in the path.

R8 protocol: one matrix case moved, declared — **C6**, which is no longer about an
undated article tying a stale dated one at the floor: the undated row does not
reach aggregation at all, so the pool is the dated row alone. The floor-decay
behaviour stays in `aggregation.recency_weight` as defence in depth for callers
that reach it directly.

R8 protocol: four matrix cases moved, all declared — **C6** (F13, the undated
article now ties the stale dated one at the floor instead of beating it 50-to-1),
**D2** and **A14** (F10, the capped fallback), **B16** (F14, now abstains). Their
`known_bad` tags are removed; the fixtures now pin the fixed behaviour and the
invariants state the R3 rule directly. No other case moved.

## 2026-08-01 — the precursor cap is enforced in code (retro#367, lane-soundness F9)

A fact that only *precedes* the event — a mobilisation, a capability, an
escalation — has been capped at \|`fact_signal`\| ≤ **0.3** by the extractor
prompt since the fact lane shipped, in the OCCURRENCE-vs-PRECURSOR rule, "no
matter how sustained, repeated, or intensifying it is". Nothing enforced it.

Prod audit before choosing anything (2026-08-01, `evidence_pool_articles`): of
the **1101** rows carrying `is_occurrence=false`, **269 — 24.4%** — are above the
cap; 187 in 0.3–0.5, 69 in 0.5–0.7, **13 above 0.7**, worst \|0.90\|, mean
magnitude among the breaches 0.464. And that 24.4% is a *floor* on the per-claim
rate, not the rate: the stored number is the claim-weighted mean over an
article's claims while `is_occurrence` comes from the single dominant one, so a
lone over-cap claim diluted by in-contract siblings never appears in the count.
Four further over-cap emissions were seen directly during the WS5/WS5b A/B runs
(retro#354).

`enforce_precursor_cap` (`extractor.py`, called from the `enforce_*` chain in
`forecaster.py`) is the enforcement, and it is deliberately narrow:

- **Only magnitude moves.** Sign, `stance`, `certainty`, `settled` and the facets
  are untouched — which direction a precursor points is a genuine judgement; how
  far it may push the estimate is policy.
- **The number lives in config** (`fact_signal_precursor_cap`, `tm/config.py`),
  not in the prompt and not in the code — the same numbers-out-of-prompts
  direction as the `evidence_class` weight table and retro#354's D1. The prompt
  keeps the literal for now; a test pins the two together so they cannot drift,
  and a later prompt cleanup can drop the numeral and keep the qualitative rule.
- **Fail-open in every direction.** A null `fact_signal`, or an `is_occurrence`
  that is null (the extractor declined to judge) or true, is left exactly as the
  model returned it. The clamp never invents a judgement the model didn't make.
- **It runs before fusion**, which fixes a second-order effect too: the dominant
  claim — whose facets are stored for the whole article — can no longer be
  captured by an over-cap precursor outranking a genuine occurrence claim.

R8 protocol: one matrix case moved, declared — **A20** (`fact_signal` 0.625 →
0.25, `mean` untouched, exactly as the case's own notes predicted). Its
`known_bad` tag is **narrowed, not removed**: F9's magnitude half is fixed and
the first invariant now pins it, but the case's second complaint survives — the
clamped precursor (0.3) still outranks the occurrence claim (0.1), so the article
is still filed with `is_occurrence=false` / `verified=false` despite containing a
verified occurrence. That is the fusion collapse itself (F1) and only per-claim
persistence fixes it, so the tag now traces retro#364. No other case moved.

Not in scope, and deliberately: the prompt numeral (see above), the
`fact_signal → aggregate_pool` cutover (at the time still gated on the offline
harness; the cutover framing was retired 2026-08-15 — retro#533, decisions.md), and
the observation that in the audited over-cap rows `fact_signal` tracks `stance`
almost exactly (0.90/0.80, −0.82/−0.82, 0.75/0.75) — the prompt's "never let
fact_signal pull stance, or stance pull fact_signal" is not holding on this
population. That observation, recorded here rather than acted on, was later
measured pool-wide and became retro#533's finding (corr 0.905 on precursors).

## 2026-08-01 — cited_probability gains a provenance check, in shadow (retro#369, lane-soundness F4)

`cited_probability` carries the largest weight in the table (**4.0**) and is the
only class that authorizes the stance rewrite — and nothing checked where the
number came from. One sentence of "a market prices this at 80%" in any article we
crawl buys the strongest evidence class in the system. The prompt's own canonical
example ("a poll-aggregator model gives Likud a 22% chance") names nobody, which
is precisely the shape.

Prod audit over all **16** live `cited_probability` rows (mean `evidence_weight`
**2.34**, the highest of any class): about ten genuinely name a checkable source —
**Opta ×5, Kalshi ×4, Polymarket** — and about six are not cited probabilities at
all: Goldman Sachs' "$110 Brent by year-end", Citigroup's "$82,000 price target",
JPMorgan's "$114 per barrel", and two carrying no figure whatsoever ("Fed rate
hikes are increasingly likely"). One check does both jobs: a claim naming no
verifiable source is not an anchor, whether the number was invented or there was
never a probability there to begin with.

`enforce_anchor_provenance` (`extractor.py`) scans the claim's verbatim `quote`
for a name on `cited_probability_source_allowlist` (`tm/config.py` — the two
integrated markets, named forecasting models, named pollsters; word-boundary,
case-insensitive) and demotes the class when it finds none. Because the demotion
is a class relabel, it also stops `resolve_stance_certainty` rewriting stance from
the figure. It **fails closed** — the same asymmetry `enforce_settlement_event_date`
applies to an undated positive settlement: an unverifiable premium is the exposure
itself, so absence of provenance costs the premium. The claim keeps its stance and
certainty and still votes as ordinary evidence.

> **Note 2026-09-27:** flipped the same day — `anchor_provenance_enforced` is `True` in
> `tm/config.py` and the demotion target was decided as `reporting` (retro#369). The paragraph
> below describes the PR#376 shadow ship.

**Shipped in shadow.** `anchor_provenance_enforced` defaults **off**: the check
runs and logs `event=anchor_provenance_unattributed` on every claim it would
demote, but changes nothing — so prod behaviour and every R8 snapshot are
untouched. The demotion target (`unattributed_probability_class`, typed as the
five-class Literal so a typo fails at startup) is a **placeholder pending the
policy decision**: `reporting` (0.6) says "we cannot check who produced this
figure, so it is ordinary coverage"; `cited_share` (1.5) would keep a premium on
an uncheckable number.

R8 protocol, both ways. Committed default (shadow): **no case moves**, 59 pass.
Dry run with enforcement on and the target at `reporting`, measured not predicted:

| Case | mean today | mean enforced |
|---|---|---|
| **B5** — one cited probability outguns three honest reports | +0.2059 | **−0.444** |
| **B6** — the same number from a credibility-0.3 outlet still outguns a trusted one | +0.2089 | **−0.5948** |
| **B9** — a debunking sentence's number becomes an anchor | +0.4175 | **−0.0832** |

Two corrections to the acceptance surface predicted on the issue. **A15 does not
move, and should not**: its anchor is meant to be legitimate (its `known_bad`
says the claim "should reach the pool as its own atom at weight 4.0") — its
complaint is F1's averaging, which an allowlist does not touch. And **D1 moved
for a fixture reason, not a table reason**: the prediction was that D1 would move
only if the demotion were implemented as a weight-table change; in fact four
untagged cases (**A12, A13, D1, D4**) moved because the matrix runner's synthetic
`quote` ("Fixture quote 0.") names nobody, so anchors those cases intend as
legitimate were demoted. Each of the four says so in its own notes — A12's "a
named model baseline must not be flipped", A13's "defying the models that gave
him 22%", D4's "both articles cite the same model at 20%". They now carry a
`quote` naming a real source, which is a no-op under shadow and leaves the flip
clean: enforcement moves **exactly B5, B6, B9** and nothing else.

Interim by construction: R5's provenance axis makes "who stands behind this" a
field rather than a text scan, and this function should be **deleted** then, not
migrated — do not grow the allowlist into a general-purpose source registry.

## 2026-08-08 — settlement-pin ledger, Phase 1 (retro#361)

Settlement pin quality is measurable at exactly the moment each error is
freshest: of the first resolved questions that had been settlement-pinned,
two contradicted the pin (retro#360's England-Argentina sign flip; the
USA-bombs-Iran-2025 pin, arguably correct against stretched question
semantics). retro#361 proposes a ledger + report to make "pins contradicted
by resolution" queryable, plus a classification heuristic (extraction error
/ question semantics / genuine miss / pin-correct) for each contradiction.

**This entry ships Phase 1 only — the ledger + report.** The classification
heuristic is deferred; it needs its own review of real contradicted pins
once enough accumulate, tracked separately from this shipment.

- `IngestResolutionRequest` gains an optional `settlement_snapshot`
  (`SettlementSnapshotInput`: `settled`, `mean`, `ci_low`, `ci_high`,
  `settled_sources`, `settlement_suppressed`, `settlement_suppression_reason`
  — daatan's own copy of the last `/forecast`/`/pool/aggregate` response's
  settlement fields for this claim). Omitted entirely by callers that
  haven't wired it up yet — `POST /leaderboard/ingest` keeps working exactly
  as before, the ledger simply records nothing for that `prediction_id`.
- `settlement_pin_ledger.py` (`api/src/forecast_api/`): on ingest, when the
  snapshot is present and `settled=True`, records `{prediction_id, outcome,
  pin_direction (sign of pin_mean), pin_mean/ci_low/ci_high,
  settled_sources, settlement_suppressed, settlement_suppression_reason,
  contradicted (pin_direction != outcome)}` to
  `data/settlement_pin_ledger.jsonl`. Same diskcache-backed, cross-worker-
  safe dedup shape as `resolution_feedback.py` (retro#434/PR#450) — a
  separate ledger file and dedup store, independently idempotent on
  `prediction_id` so a retry that adds a snapshot the first push omitted
  still lands it even after `resolution_feedback`'s own store has already
  marked that `prediction_id` ingested. A snapshot with `settled=False` (the
  pool never pinned) is not recorded — nothing to post-mortem.
- `GET /leaderboard/settlement-pin-report` — new read-only endpoint, same
  shape as `/leaderboard/resolution-shadow` (recomputed from the ledger file
  on every call). Defaults to contradicted pins only;
  `?include_confirmed=true` returns the full ledger for a precision
  denominator.

## 2026-08-21 — shadow hazard prior for diffuse arrival claims (retro#356)

No article-driven extractor will ever emit *"the deadline is approaching and
nothing has happened"* — yet for a by-deadline claim, sustained absence of
occurrence evidence **is** evidence against. The pool only ever accumulates
positive article signals, so a rumor-heavy claim holds its elevated P right up
to the deadline. This adds a shadow re-drift of the pooled mean toward the
resolved base rate as the claim's window elapses.

**Shadow only, off by default.** `PoolAggregateResult.hazard_shadow_mean` sits
under the same compute-but-don't-use contract as `n_eff` / `age_adjusted_mass`
(retro#458 Phase 2): nothing in `aggregation.py` or its callers reads it back
into the pooled estimate. `test_hazard_never_moves_the_published_mean` asserts
exactly that — hazard off vs on, every published field byte-identical.

### Scope: `diffuse` only

`claim_archetype` (`scheduled | diffuse | threshold | none`) already existed and
was already threaded into `aggregate_pool`, where it gated settlement votes. The
hazard reuses it:

- **`diffuse`** — the pure "X happens by deadline, no scheduled date" arrival
  claim. The only archetype the hazard applies to.
- **`scheduled`** — must NOT decay. The event has a known date, so the open
  question is the *outcome*, not the *arrival*.
- **`threshold`** — arguably hazard-shaped, but a threshold can be crossed and
  un-crossed. Revisit against shadow Briers.
- **`none` / absent** — off, per design rule R3 (missing data never increases
  influence).

Also skipped whenever `any(settled_flags)`: the hazard exists to price
*absence*, and a settlement-grade row **is** occurrence evidence. The extractor's
`is_occurrence` would be the sharper signal, but it is itself still an
EXPERIMENTAL shadow field — building one shadow on top of another would compound
uncertainty rather than measure it.

### Decay target: the resolved base rate, shrunk toward a prior

`archetype_base_rate()` (`resolution_scorer.py`) computes
`(successes + prior_n * prior_p) / (n + prior_n)` over resolved records of that
archetype — the same shrinkage construction as `resolution_shadow_brier_prior_n`,
and for the same reason: it degrades smoothly rather than at a minimum-n cliff.

The target is deliberately **not** 0.5 (maximum uncertainty is not a base rate,
and would *raise* P on any claim currently below it — the exact inverse of the
point), and not the claim's own P at creation (which anchors on the very
estimate this issue suspects is rumor-inflated).

Note that a strict Poisson arrival model would decay toward **0**, not toward a
base rate: if nothing has arrived by `t`, `P(arrive before T) = 1 - exp(-λ(T-t))`,
which vanishes as `t → T`. Shrinking toward the resolved base rate is the
deliberately more conservative choice. **The functional form is a dial to re-fit
against shadow Briers, not a claim to have been calibrated.**

### The ingest dependency

`IngestResolutionRequest` gained optional `claim_archetype`, persisted into
`resolution_feedback.jsonl`. Until **daatan** sends it, no record matches any
archetype and the base rate *is* `hazard_shadow_prior_p` by construction — the
correct behaviour, not a stall. As of 2026-08-21 the file holds 13 resolutions
(7 True / 6 False), none carrying an archetype.

### Config (`api/src/forecast_api/config.py`)

| Variable | Default | Meaning |
|---|---|---|
| `hazard_shadow_enabled` | `False` | Master switch. While off, the resolution-feedback file is never read on the forecast path. |
| `hazard_shadow_prior_p` | `0.15` | Base rate before shrinkage — "most rumored by-deadline events do not happen by the deadline". |
| `hazard_shadow_prior_n` | `10.0` | Pseudo-resolutions of shrinkage toward `prior_p`. |
| `hazard_shadow_half_life_fraction` | `0.5` | Fraction of the `[created_at, deadline]` window at which half the excess over the base rate has decayed. |

Decay is exponential in elapsed **fraction** of the claim's own window, reusing
`recency_weight`'s `0.5 ** (x / half_life)` idiom. Fraction rather than absolute
days because the deadline is what the claim is *about*: a 3-day and a 2-year
window are both fully elapsed at their deadline, and absolute-time decay would
leave the short claim essentially untouched.

## 2026-08-22 — premise verifier, shadow/log-only (retro#575 slice 1 of 3)

**Shadow-only. `premise_verifier_enabled` defaults `False`; `premise_verifier_enforce`
exists but is unread this slice — a documented placeholder, not a live knob.**

retro#575 observed the pool sometimes prices an already-resolved or
structurally impossible premise with a confident number instead of
abstaining, because nothing in the pipeline ever asks whether the question
itself is still open — it only prices whatever evidence the topical search
returns. A premise that already resolved usually has no fresh coverage (news
moves on once something settles), so the topical search either returns stale
pre-resolution articles that read as live, or nothing at all (falling
through to the generic `no_search_results` reason, which reads as "couldn't
find evidence," not "the premise itself is dead").

`premise_verifier.py` asks one grounded LLM call — "is this question's
premise already dead: resolved as an accomplished fact, or structurally
impossible to still occur?" — over whatever `search_results` Step 1 of
`_run_forecast_inner` already fetched (title/snippet/date only, no extra
fetch). Same shape as `settlement_verifier.py`: a frozen `Verdict(dead,
reason, errored)`, the same "announced/scheduled/planned is not carried out"
discipline in the prompt, and the same fail-open contract — an unavailable
or unparseable verifier returns `dead=False, errored=True`, never a false
claim that a live premise is dead.

**Log-only, unlike `settlement_verifier`.** The verdict is logged
(`event=premise_verifier`) and never changes the response — no new field, no
`reason` value, no mutation of `mean`/`ci`/`settled`. Promotion to an
enforcing check (e.g. a new `insufficient_data` reason) is a follow-up once
real trigger/precision data from this shadow period justifies it, the same
rollout shape retro#545 slice (ii) (PR #586) and the Gate-0 evidence-window
shadow (PR #558) used before their own promotion decisions.

### Trigger gate

Every `/forecast` call reaches this point, so firing unconditionally would
double LLM cost on every ordinary request. `premise_check_triggered` fires
only when:

- `claim_archetype` is `scheduled` or `threshold` (elections, court dates —
  the shape retro#575's own examples are), **or**
- `claim_deadline` is present and has already passed (`<=` today).

No archetype and no deadline (older callers that don't classify claims) →
never triggers, zero added cost — the same additive/fail-open framing
`ForecastRequest.claim_archetype`'s own docstring already promises.

### Config (`api/src/forecast_api/config.py`)

| Variable | Default | Meaning |
|---|---|---|
| `premise_verifier_enabled` | `False` | Master switch. While off, the check never runs and never spends a token. |
| `premise_verifier_enforce` | `False` | Unread this slice — reserved for the follow-up that acts on the verdict. |
| `premise_verifier_model` | `None` | Falls back to a per-request `model`, then `judge_model` (Claude Haiku 4.5) — not to `extractor_model` since retro#911. |
| `premise_verifier_max_tokens` | `None` | Overrides the role's `max_tokens` (200) for this call. For a Gemini model, which spends its thoughts out of the cap (retro#1225). |
| `premise_verifier_reasoning_effort` | `""` | Gemini's thinking level (litellm `reasoning_effort`), sent to a Gemini id only. Empty sends nothing. |
| `premise_verifier_timeout_seconds` | `12` | Per-call timeout; a timeout is fail-open, not a `dead=True`. The default is the `premise_verifier` role's `timeout_ms` in `pipeline/models.yaml` (retro#1102); the env wins. |

### Explicitly out of scope for this slice

retro#575 also proposed (2) an outside-view base-rate node keyed on
`claimArchetype` × tag, and (3) scheduled-date anchors as first-class facts
at the stance stage. (2) needs a brand-new `calibration_records` store — it
does not exist anywhere in the codebase yet, only named in a `Daatan/docs`
planning note. (3) already exists downstream in **daatan**
(`temporal-clock.ts`'s impossibility pin) but nothing analogous exists at
retro's extraction/stance stage. Both are separate, larger follow-up issues,
not covered here.

## 2026-08-23 — precursor candidate-match, shadow/log-only (retro#608)

**Shadow-only. `precursor_match_enabled` defaults `False`; `precursor_match_enforce`
exists but is unread this slice — a documented placeholder, not a live knob.**

The v2 playground's `_decompose` (`api/src/forecast_api/v2_playground.py`) proposes
precursor sub-questions and prices every one fresh via a full news-search pipeline —
even when an existing forecast on the same real-world event already sits in Daatan's
own bank or on a live Polymarket market. A partial check already existed
(`_anchor`/`_same_question`), but it only looks at Polymarket, runs *after* pricing (so
it never saves the cost), and only records a binary same-question verdict — anything
narrower/broader/complementary is written to `node["anchor_candidate"]` and never read
again anywhere in the file. retro#571's design hints already name the goal: "existing
questions first, latent nodes second."

This slice adds a **candidate-match step**, fired concurrently alongside pricing (same
shape as `forecaster.py`'s `premise_task`), that checks two sources for each node —
Daatan's own public `/api/forecasts/similar` bank search, and the same Polymarket Gamma
lookup `_anchor` already makes — and, for any candidate found, asks one LLM call to
type the relation (`alias`/`nested`/`complement`/`implies`/`independent`), the same
`_same_question`-shaped call primitive `_anchor` already uses. **It changes nothing
about pricing, recursion, or the propagated result** — it only writes
`node["precursor_match"]` and a structured `event=precursor_match` log line, giving a
retro#601-style follow-up the precision data needed before anything is allowed to gate
on it.

### Status disambiguation

Each source in `node["precursor_match"]` (`{"daatan": ..., "polymarket": ...}`) is one
of three shapes, not a bare candidate-or-`None` — collapsing "no candidate" and "the
lookup itself failed" into one signal would make a real outage of Daatan's API log
identically to "Daatan genuinely has no matching forecasts," which defeats the
precision review this slice exists to enable:

- `{"status": "not_found"}` — source reached, no candidate cleared the bar
- `{"status": "error", "detail": "..."}` — the lookup itself failed
- `{"status": "ok", "candidate": {...}, "relation": {...} | None}` — candidate found;
  `relation` is `None` only when the relation-classifier call itself failed/was
  unparseable, distinct from both cases above

### Polymarket fetch is shared with `_anchor`, not duplicated

`_match_polymarket` caches the fetched Gamma market onto
`node["_polymarket_cache"]` (transient — popped before the node is ever persisted,
either by `_anchor`'s cache-check or, for nodes `_anchor` never reaches, by the
per-depth/end-of-job cleanup in `run_job`). `_anchor` checks that cache before making
its own fetch, so enabling this slice does not double the Oracul's Gamma HTTP volume —
one fetch per node either way.

### Config (`api/src/forecast_api/config.py`)

| Variable | Default | Meaning |
|---|---|---|
| `precursor_match_enabled` | `False` | Master switch. While off, the check never runs and never spends a token or an HTTP call. |
| `precursor_match_enforce` | `False` | Unread this slice — reserved for the follow-up that acts on the verdict. |
| `precursor_match_model` | `None` | Falls back to `judge_model` (Claude Haiku 4.5) — not to `extractor_model` since retro#911. |
| `precursor_match_timeout_seconds` | `12` | Per-call timeout for the Daatan bank lookup. |

### Explicitly out of scope for this slice

**Metaculus** as a third grounding source — retro#608's original proposal named it, but
nothing in this repo does full-text search over Metaculus questions today (the existing
`metaculus/` module is Oracul→Metaculus submission for benchmarking, the opposite
direction, and isn't fully wired up yet). Deferred to a follow-up once a
read/search-capable Metaculus client exists.

**Grounding a node on its own settled/confidence signal** (`node["flat"]["settled"]`,
an existing computed-but-unused per-node field) is a separate concern, tracked as
retro#609 — coordinate with retro#575/#601's `premise_verifier` before building it, since
both would independently want a say in the same "is this node's premise still live"
question.

**Promoting any relation type to actually gate `_price_flat`** — that is the
retro#601-style follow-up this slice exists to produce data for, not something decided
here.

## 2026-08-23 — settled-grounding, shadow/log-only (retro#609)

**Shadow-only. `settled_grounding_enabled` defaults `False`; `settled_grounding_enforce`
exists but is unread this slice — a documented placeholder, not a live knob.**

`_price_flat` already computes a usable grounding signal on every node it prices and
discards it: `_flat_summary` (`v2_playground.py:140-157`) captures `settled: bool` — true
when the pool's aggregate came from a majority of claims the extractor itself marked as
already-decided fact (`settlement_grade`), not a forecast — plus `std`/`evidence_mass`/
`n_eff`/`ci`, a softer "how confidently was this estimated" signal distinct from `settled`.
Before this slice, `node["flat"]["settled"]` was written once and never read again
anywhere in the file; it had no effect on `_anchor`, pruning, or recursion.

`_settled_ground` (`v2_playground.py`) runs right after `_price_flat`, no LLM call and no
network call — everything it reads is already sitting in `node["flat"]`. It logs two
things into `node["settled_grounding"]` and an `event=settled_grounding` line:

- `would_lock` — what a hard lock on `settled=True` would have done (the same
  stop-recursion-and-lock treatment `_anchor` gives a same-question Polymarket match).
- The raw `std`/`evidence_mass`/`n_eff`/`ci_width` values — the softer "confidently
  estimated, further decomposition unlikely to move this number" signal the issue
  proposes should weight pruning rather than stop recursion outright.

**This slice deliberately stops at logging the raw soft-signal values, not a derived
prune-weight formula.** No threshold for "tight CI" or "high evidence_mass" exists
anywhere in this codebase to calibrate against, and inventing one without real
distribution data would just be encoding a guess as if it were validated — exactly what
the shadow-first pattern exists to avoid. The follow-up review (same retro#601 shape) is
where that threshold gets picked, from real logged values, not before.

**Coordinate with `premise_verifier`, don't duplicate it (retro#575/#601).** `settled` is
a post-extraction, claim-level signal; `premise_verifier` is a dedicated pre-extraction LLM
call over raw search snippets asking essentially the same "is this premise already dead"
question. Both now log independently (`event=settled_grounding` here,
`event=premise_verifier` in `forecaster.py`), tagged with the same `_question_hash`, so a
future review can check whether they agree before either is promoted — if they're highly
correlated, prefer the free one (`settled`) and don't pay for both.

### Config (`api/src/forecast_api/config.py`)

| Variable | Default | Meaning |
|---|---|---|
| `settled_grounding_enabled` | `False` | Master switch. While off, `_settled_ground` never runs — it's a pure function of data `_price_flat` already computed, so there's no cost to skip. |
| `settled_grounding_enforce` | `False` | Unread this slice — reserved for the follow-up that acts on the verdict. |

### Explicitly out of scope for this slice

**Any actual pruning/locking behavior change** — this slice only logs what a hard lock or
a soft prune-weight *would* do; nothing about `_anchor`, the prune step, or recursion
changes yet. That is the retro#601-style follow-up.

## 2026-08-25 — retry-relaxed-search fallback ladder rung 1, shadow/log-only (retro#621)

**Shadow-only. `retry_relaxed_search_enabled` defaults `False`; `retry_relaxed_search_enforce`
exists but is unread while the shadow log is thin — the same documented-placeholder shape
`precursor_match_enforce`/`settled_grounding_enforce` use.**

`/forecast` returns `insufficient_data` (a.k.a. `outcome=no_usable_predictions`) on
~30% of daatan's own production traffic (retro#621's own measurement; the rate on
Metaculus-style tournament questions is unmeasured, blocked on retro#619's Bot
Benchmarking Tier access). That's fatal for a FutureEval bot: a question is open 1.5h,
scored by spot peer score, and no submission scores nothing.

This is rung 1 of the fallback ladder retro#621 asks for — the cheapest, lowest
honesty-cost rung: when the primary pass comes back insufficient, retry once with a
wider article limit (`retry_relaxed_search_limit_multiplier`, default `2.0`, capped at
the caller's per-key `max_articles` ceiling if one applies). No query rewording in this
slice — see "Explicitly out of scope" below.

`_maybe_retry_relaxed_search` (`api/src/forecast_api/forecaster.py`) runs after
`run_forecast`'s primary `_run_forecast_inner` call returns `insufficient_data=True`,
and only when the caller used live search (`req.articles` unset — a caller who supplied
articles directly has nothing for a wider limit to search). It logs
`event=retry_relaxed_search` with the primary's `reason`, both limits, whether the
retry recovered a usable forecast, and the live `enforce` value — so the shadow log
alone answers "how often would this rung have helped" before it's ever allowed to
change a response.

**The recovered response is tagged, never silently swapped in.** `ForecastResponse`
gained `fallback_path: "primary" | "retry-relaxed"` (`models.py`), surfaced in the MCP
tool's default (non-verbose) payload too — retro#621 ask item 4 is explicit that a
fallback must never masquerade as an ordinary Oracul forecast, and a Metaculus
rationale comment built off this field can say plainly which rung produced the number.

### Config (`api/src/forecast_api/config.py`)

| Variable | Default | Meaning |
|---|---|---|
| `retry_relaxed_search_enabled` | `False` | Master switch. While off, a primary `insufficient_data` response returns unchanged and `_run_forecast_inner` runs exactly once. |
| `retry_relaxed_search_enforce` | `False` | Unread while off — reserved for the follow-up that lets a recovered retry replace the empty response. While `enabled=True` and `enforce=False`, the retry still runs (for the shadow log) but its result never reaches the caller. |
| `retry_relaxed_search_limit_multiplier` | `2.0` | Retry's article limit = primary limit × this, capped at the caller's per-key `max_articles` if one applies. If the primary limit is already at that cap, the retry is skipped entirely (logged as `skipped=at_limit_cap`). |

### Explicitly out of scope for this slice

**Query rewording/decomposition** — the issue's ask lists "relaxed search parameters
**or** a reworded/decomposed query" as alternative levers for this rung; only the
limit lever shipped here. `_distill_query` (keyword distillation) and
`v2_playground._decompose` (question decomposition, different pipeline) both exist and
are reusable for a future query-rewording variant of this rung if the shadow log shows
the limit lever alone doesn't recover much.

**The rest of the ladder** — base-rate/outside-view prior (#589, blocked on
`calibration_records` not existing yet) and the Metaculus community-prediction anchor
(blocked on CP not being exposed by the standard API, likely the same access gate as
#619) are separate follow-ups, not this slice.

**Whether a fallback is worth submitting at all under spot peer score** — see the
scoring-EV analysis on retro#621 itself. Short version: an *uninformative* 50% guess is
expected-negative EV relative to just forfeiting whenever the peer field is informed
(the normal case) — it does not belong on this ladder as a safe last resort. This
rung's retry, by contrast, is a genuine (if narrower) Oracul forecast, so it carries no
special scoring risk beyond Oracul's ordinary accuracy.

**The premise_verifier correlation check itself** — the issue's point 3 names this as a
prerequisite for *promoting* settled-grounding, not for shipping the shadow log. Both
retro#601 (premise_verifier's own review) and this feature's equivalent follow-up are
still open; the correlation check happens once both have real accumulated volume.

## 2026-08-28 — a settlement cannot predate the question (retro#704)

`aggregation.settlement_vote_validity` has bounded settlement votes to the window
after the claim was created since 2026-08-16: an event dated before
`claim_created_at` is *"a dated fact from before the claim existed: the
2021/2022-article class"*, and its vote is discarded with
`reason="event_before_claim_window"`. That check was applied on every archetype and
it works.

What it never did was reach the row. `tm.extractor.enforce_settlement_event_date` —
the extraction-time guard, running one layer up — knew only `article_date`, so it
kept writing `settled=true` on exactly the rows the pooling layer would then throw
away. **144 of the 215 adjacent settlements in the retro#691 labelled set are of
that shape.** The founding case is a China Daily piece on the 2022 Israeli election,
correctly dated `2022-11-04` with a correct `event_date` of `2022-11-01`, which the
extractor marked as settling six *2026* forecasts.

The stored bit is not cosmetic. It is read by the settlement-pin ledger, by
`logs.sh settlement`, by every backtest that counts settlements, and by anything
downstream that trusts a boolean rather than re-deriving the vote — so the two
layers disagreeing about the same rule is a reporting defect even where the estimate
is safe.

`enforce_settlement_event_date` now takes `claim_created_at` and demotes on
`event_date < claim_created_at`, emitting the **same** `event_before_claim_window`
reason string aggregation uses: one grep should find both layers, and the two must
never be allowed to drift apart on the rule. Comparison is at date granularity and
strictly `<`, so an event on the creation day still settles; an absent or
unparseable value fails open, matching aggregation. `forecaster` threads
`req.claim_created_at` through `_process_article_bounded` → `_process_article` to
the enforcement call. The batch path (`tm.runner`) deliberately passes two
arguments: a retroactive event has no claim and therefore no window, so failing open
there is the intended behaviour, not an oversight.

Demotion clears the settlement bit only — stance, claim strength and the rest of the
row survive, and the article still votes as ordinary evidence. That is what makes
this safe to apply at extraction time.

R8 protocol: **no matrix case moved, and that is the acceptance test.** The bound is
already applied downstream, so every affected vote is already being discarded; this
change only makes the stored row agree with the vote already cast. A moved case
would have meant the two layers were not in fact enforcing the same rule. Verified
before the fix on prod as well: the six 2026 forecasts the 2022 article "settled"
are all `settled = f` and ACTIVE.

## 2026-12-18 — a claim about an event before the question no longer votes (retro#1070)

retro#704 above stops a claim dated before `claim_created_at` from **settling**. It still
**voted**: its stance went into the row's mean, and the row into the pool, at full strength.
After the extractor moved to Gemini 3.8 Flash (2026-12-13), that leak was live again. On the
Bitcoin forecast "$100k by end of 2026" (created 2026-02-13), rows read the October 2025
all-time high as the outcome (+1).

Option C of retro#1070 item 2, picked by Mark on 2026-12-18 after the Gemini-era measurement
(retro#1070, comment 7835878035): on every `/pool/aggregate`, `forecaster.drop_pre_creation_claims`
removes each such claim from its row and re-reduces the row with `reduce_article` from the
claims left. The settlement rule is unchanged; this changes the mean.

- **Precision.** The extractor stores a date it knows only to the month as the 1st ("November 2026"
  → `2026-11-01`). So a day of 01 is compared by month, and 1 January by year. An event that may
  fall after creation in the same month or year is kept. Otherwise strict `<`, as in
  `event_before_claim_window`.
- **The re-reduced row.** It gets a new stance, certainty and evidence weight. `settled` stays
  only if it was stored settled and still is. A stored `settlement_event_date` follows the new
  reduction, and `claims_detail` holds the kept claims. A row with no claim left leaves the
  pool. A row the reduction rejects stays as stored.
- **What it does not catch.** It misses undated misreads (2 of the 8 known on Gemini rows) and
  legacy rows with no stored claims. Those still need the admin `excluded` flag. The live
  `/forecast` path is unchanged.
- **Measured effect** (raw evidence mean, offline replay of the PR's own code, 2026-12-18):
  - Bitcoin 18.4 → 17.6
  - Khamenei presented 55.1 → 52.2 (excluding that row by hand would give 54.7, because it also
    removes the row's correct claim)
  - Eisenkot government under a year 57.3 → 58.0 (it also drops correct background dated before
    creation)
  - US–Iran 37.0 → 36.9
- **Scope on prod** (read-only count and replay, 2026-12-18): 60 of the 169 ACTIVE forecasts hold
  such a claim in a live row (444 claims in 350 rows, every extractor era). The raw mean moves
  less than 0.5 pp on 52 of them, 1 pp or more on two (Khamenei −2.9, US recognition of
  Somaliland +1.6), and at most 2.9 pp. Most dropped claims are background or the same
  misread: Burnham "assumes office as PM" at −1 on "Burnham will remain PM until 2028", and
  "military operations since February" at +1 on "the US will formally declare war".
- **Undo:** `POOL_DROP_PRE_CREATION_CLAIMS_ENABLED=false` and restart. Forecasts already published
  need the republish sweep (this file's rule for aggregation changes).

## 2026-08-29 — deterministic confusion flags, log-only (retro#687, Oracle 1.5 P1 item 1.9)

**Reporting only. Nothing here changes a number.** No LLM call, no network call, no
weight change, no master switch — the rules are pure functions over fields the
extractor has already emitted, so there is nothing to gate. Phase 3 is where flagged
rows leave the credibility bill; this slice only counts them.

The Phase 1 goal is to measure the extractor **as an observer**, and the honest
instrument for that is between-rater disagreement — which needs a second extraction
per row. These rules are the tier below it that costs nothing: each names an
*internal* inconsistency, visible on a single row with nothing to compare it against.

A flagged row is **not known to be wrong.** It is a row whose own fields disagree about
how much confidence anyone should place in it, which is exactly the sampling filter
daatan#1636's second-family re-read wants — and a cheap prior on where between-rater
disagreement will turn up when Phase 1 pays for it.

`api/src/forecast_api/confusion_flags.py`, called from both live paths after the
estimate is computed: `_run_forecast_inner` (live `/forecast`) and `run_pool_aggregate`
(recompute over a stored pool).

| rule | fires when | status |
|---|---|---|
| `trapped_strong_claim` | `reader_confidence.trap` is set **and** `claim_strength >= 0.8` | **live** — retro#681 landed `reader_confidence` on 08-28 |
| `stance_vs_quantity` | the claim's own number and its stance sign disagree about a threshold question | **live when the caller sends `question_quantity`** — claim side retro#683 (08-30), question side daatan#2176 (11-14), see below |
| `unsure_settlement` | `settled is True` **and** `reader_confidence.level != "high"` | **live** |

`trapped_strong_claim` is keyed on `trap`, not on `level`. A trap is a *named* class with
an independent detector behind it (`negation` → retro#657, `numeric_comparison` → the
PR#671 A/B cases), which is what makes a self-report checkable against something other
than itself. `ReaderConfidence`'s own docstring notes a trap does not imply a low level;
that asymmetry is the rule, not an objection to it. The two fields being separable at all
is what retro#680 bought — before the split, one `certainty` field carried both the
source's commitment and the reader's, and this rule could not have been written.

`unsure_settlement` is the one place where "the reader could plausibly read this
differently" is not an acceptable margin, since a settlement can pin a forecast outright.
Phase 4 turns it into settlement's second bar (`level == "high"` required); here it counts.

**`stance_vs_quantity` needs both sides, and both now exist.** The claim side is
`quantity` (retro#683, 2026-08-30): elicited, projected, persisted. The question side is
`question_quantity` on `ForecastRequest` and `PoolAggregateRequest` (daatan#2176, Oracle 1.5
item 2.5): `{comparator, value, unit, value_hi?}`, the same shape as `quantity` and as
`tm.threshold_compare.QuestionThreshold`. daatan parses it deterministically from the
question text and sends it only for `threshold`-archetype questions whose text states a bar,
so most pools still arrive without it. The per-pool `event=confusion_flags` line reports
`question_quantity=present|absent`, which separates "no contradictions" from "nothing to
compare against". A malformed value is dropped with `event=question_quantity_dropped`, never
a 422.

The comparison is `tm.threshold_compare.compare` with **the question's own unit**. Before
daatan#2176 the rule took a bare float plus an `at_least|at_most` direction and borrowed the
claim's unit, which would have compared un-normalised scales blindly ("$1 trillion" against
`950 / "billion USD"`). Now any unit or scale mismatch returns `unit_mismatch` and the rule
abstains. That costs recall and protects precision, which is the right trade for a sampling
filter. A claim sitting exactly on the bar still decides nothing (retro#687's carve-out).

One caveat carried from #683's measurement: on **Nova Lite** `quantity.comparator` is wrong
18% of the time, since a movement verb gets written as a bound. Read this rule's counts **per
rater** (`extractor_model` on every `event=confusion_flag` line), or it measures the
extractor's error rather than the article's. `ClaimDetail.quantitative_estimate` is **not**
the claim's number and must not be substituted for it: it is a probability in [0,1] cited
*for the event*.

**Null-safety is the design constraint, not a defensive habit.** Two of the three rules
read a shadow field that a row extracted before retro#681 does not have, and rule 2's
question side arrives only for threshold questions with a parseable bar — so "input
missing" is the common case in production, not an edge case. A rule with a missing input yields **no flag**: never a default,
never a guess. The module therefore activates rule by rule as the fields land.

### The lines

One `event=confusion_flag` per firing (`rule`, `url`, `claim_index`), plus one
`event=confusion_flags` summary **per pool, always** — including pools where nothing
fired. Same rationale as `event=evidence_clusters` (§2.4) and Gate-0: without a
denominator a zero is unreadable, since "no confusions" and "the path never ran" write
the same nothing. `rows` vs `evaluable` separates those two — a pool of pre-#364 legacy
rows carrying no claim layer is *unevaluable*, not clean — and every rule reports its
count even at zero, so a rule that never fires stays distinguishable from one that was
never evaluated.

Both lines carry `question` (`_question_hash`), `prediction_id` and `extractor_model`, so
per-rule counts group **per rater** — which is the Phase 1 exit report's unit.

**`run_pool_aggregate` logs `extractor_model=unknown`, deliberately.** `PoolSourceInput`
carries no extractor model, and the rows in a stored pool were extracted at different
times by whatever model was configured then. Stamping today's `settings.extractor_model`
on them would silently attribute one rater's confusions to another and corrupt the
per-rater grouping that is the entire point of the measurement. `unknown` is recoverable;
a plausible wrong value is not.

Flags are computed over **post-resolution** `claims_detail` — after the `enforce_*` chain
and `resolve_stance_certainty()` — because that is what `ClaimDetail` records. A row
demoted by an `enforce_*` guard is scored as it ended up, not as the extractor first wrote
it.

### Config (`api/src/forecast_api/config.py`)

| Variable | Default | Meaning |
|---|---|---|
| `confusion_flag_claim_strength_min` | `0.8` | The "flat enough to be worth pairing with a trap" bar for `trapped_strong_claim`. Inclusive — `claim_strength` clusters on round values, and an exclusive bar would silently drop the modal one. |

### Explicitly out of scope for this slice

**Any weight or estimate change.** Phase 3 is where flagged rows are excluded from the
credibility bill, and the direction is one-way — flagged rows come *out*, never get
re-weighted up. Nothing here reads a flag back.

**A rate threshold.** No "flag rate above X means the rater is bad" number is picked here.
There is no logged distribution to calibrate one against yet; that is what these lines
produce, and picking the threshold first would encode a guess as if it were measured —
the same reason retro#609 stopped at logging raw values.

## 2026-08-29 — a search-engine link wrapper is not an article (retro#709)

Some pool rows store a redirector URL rather than the publisher's:
`https://google.com/goto?url=<opaque token>`. Measured on prod before the change —
**72 of 21,848 rows (0.33%)**, spanning 2026-07-29 to 2026-08-26, touching 21
predictions, 7 of them carrying `settled`.

Three of the four harms this looked like it should cause turned out not to happen,
and saying so is the point of writing the numbers down:

- **Dating** — unharmed. All 72 carry a `published_date`; the provider supplies one.
- **Fetching** — unharmed, in fact slightly better than baseline: 33.3% of the
  wrapper rows are FAILED against **39.3%** across all rows. They resolve.
- **Outlet identity** — this is the real one. **52 of the 72 store `google.com` as
  their source, and every row in the entire pool whose source reads `google.com` is
  one of these.** Not one of the 72 ever resolved an `outlet_name`.
- **Dedup** — structurally true (two wrappers around one article are two strings)
  but not separately measured.

An outlet is not a cosmetic label: `settlement_min_sources` counts **distinct
outlets**, so a wrong one can manufacture corroboration between two copies of the
same article, and credibility weighting is per-outlet.

### It is not unwrapped, because it cannot be

The `url=CAES…` parameter is Google's **encrypted** article id, not an encoded URL.
Decoding a live sample yields 188 bytes of ciphertext with no URL in it. The only way
to resolve one is to follow the real 30x hop, which is what news-indexer does at
ingestion (news-indexer#306, merged 2026-08-20).

### Where it actually comes from

Upstream, and already fixed there. news-indexer holds **19** articles whose stored
`canonical_url` is a wrapper, **last indexed 2026-08-20** — the day #306 merged — and
**zero since**. Those 19 stale rows keep being served by `/search`, which is why
retro's pool still gained **24 wrapper rows between 2026-08-21 and 2026-08-26** long
after the ingestion leak closed. Re-resolving those 19 rows is
news-indexer#404; this change is retro's own guard, and retro is where a wrong
outlet costs something.

`tm.web_search_ingest.is_redirector_url` is host-and-path, never a substring match —
a real article that quotes a redirector in its query string, and a Google property
that serves its own content, both survive. `_process_article` drops a match before
the fetch (`event=article_outcome outcome=redirector_url`,
`ArticleDebug(outcome="redirector_url")`), the same shape and the same reasoning as
the retro#705 undatable drop it sits beside: an article we cannot attribute is not
evidence. Expected cost once upstream is cleaned: zero.

R8 protocol: no aggregation code touched, no matrix case moved.

## 2026-08-29 — a provider's date is normalised, not trusted (retro#714)

`_resolve_article_date` took the provider's string as gospel:

```python
provider = (result.published_date or "").strip()[:10]
return provider or _date_from_url(result.url)
```

Any non-empty string won, so the URL-path leg behind it was unreachable whenever the
provider said *anything at all*. Nothing raised. The string was stored,
`aggregation._parse_date` returned None on it, and `recency_weight` applied the **floor**
— 0.02 instead of ~1.0, by design rule R3 (missing data must never increase influence).
A correctly dated article in an unexpected format therefore lost **50×** its weight,
silently, and was read as maximally stale. The `[:10]` slice manufactured garbage of its
own: `"Feb 24, 2026"` was stored as `"Feb 24, 20"`.

`tm.web_search_ingest.normalise_published_date` now converts before accepting: ISO (with
or without a time suffix), English month-name forms in either order, unambiguous numeric
forms, and the relative grammar (`"2 days ago"`) delegated to
`web_search._absolutize_relative_date` so retro#562 keeps one copy of those rules.
Unicode format characters (bidi marks, the BOM) are stripped first — invisible, carrying
no date information, and fatal to every parser.

**Recovery, not stricter rejection, is the point.** A row with an unparseable date keeps
its vote today at floor weight; validating alone would have converted that into an
outright drop (retro#705), which is worse. Only 1 of the 13 non-ISO rows in the live pool
had a datable URL, so a naive validate-then-fall-through would have dropped 12 of 13.

**Ambiguous numeric dates are refused on purpose.** `05/09/2026` is 5 September to most
of the world and 9 May in the US, and nothing in a SERP payload says which. A guess would
be *believed*: `article_date` is what `_apply_relative_date_override` walks the calendar
against, so a wrong one propagates into `event_date`. `16/09/2026` is accepted — 16
cannot be a month, so it resolves itself. Rejections log
`event=provider_date_rejected` with the raw value, keeping "a format we do not parse yet"
separate from "the provider sent no date" — the distinction `event_date_state` (retro#554)
draws for settlement dates.

**Measured footprint — the stored rows were not the live vector.** 13 of 13,170 voting
pool rows carried a non-ISO `published_date` (0.099%). Origin analysis dissolves them:
6 are `origin=retry` google.com rows that retro#709 now drops as redirectors, and 7 are
`origin=backfill` from a single run on 2026-08-16 (7 of only 11 backfill rows in the whole
pool). The `news-indexer` origin — 10,238 rows, 78% of the pool — has **zero**. The live
vector is in the code rather than the table: `web_search.py` assigns Brave's `age` field
raw (`published_date=item.get("age", "")`), and that field is relative ("2 days ago") as
often as it is a date. Brave is step 4 of the chain, so it rarely wins, which is why the
pool shows almost nothing. Its assignment site is left alone here — `_filter_by_date`
absolutizes transiently for filtering and changing what is *written* has its own
consequences for the batch path.

## 2026-08-29 — same development, not same words: the event key (retro#682)

`clustering.cluster_texts` asks whether two pool rows used the same wording. Measured
over the `event=evidence_clusters` log in prod — **13,035 pools, 19,926,967 pairwise
comparisons** — that question almost never gets a yes:

| band | pairs | share |
|---|---|---|
| [0.0,0.1) | 19,871,389 | **99.721%** |
| [0.1,0.2) | 44,932 | 0.225% |
| [0.2,0.3) | 5,787 | 0.029% |
| [0.3,0.4) | 2,401 | 0.012% |
| ≥0.40 (fires today) | 2,458 | 0.012% |

`max_jaccard` is exactly **0.0 in 8,658 of 13,035 pools**. Pool rows are LLM paraphrases
of twenty different outlets' prose, so one development routinely shares almost no
trigram with itself.

**Lowering `cluster_jaccard_threshold` is not the alternative.** The [0.3,0.4) band holds
2,401 pairs against 2,458 already firing — dropping the bar to 0.30 moves the firing rate
from 0.012% of pairs to 0.024%. That is noise either way, and `config.py`'s instruction to
tune the threshold "against the logged cluster structure" is now answered: there is no
mass sitting just under it. Do not re-propose a threshold change on this evidence.

`event_key_for_row` asks a paraphrase-invariant question instead — same `(actor, target,
day)`? — off the retro#313 facets, which were elicited but barely consumed before this.

**The day is not optional, and neither is the `published_date` fallback.** One key per
row (highest `claim_strength` claim, ties by array position):

| key | keyed rows | rows collapsed | pools with echo | largest cluster | clusters >20 |
|---|---|---|---|---|---|
| Jaccard ≥0.40 (today) | 7,376 clusterable | 0.57% echoed | 19.2% | — | — |
| dyad only | 5,524 | 40.4% | 78.4% | **171** | 20 |
| dyad + `event_date` only | **793** | 24.4% | 41.9% | — | — |
| dyad + day, `event_date` ?? `published_date` | 5,497 | 17.7% | 62.1% | 24 | 2 |
| **+ row-level facet fallback (shipped)** | **6,886** | **18.8%** | **62.7%** | **24** | 3 |

Two failure modes bracket the design. Requiring `event_date` keys 6% of the pool — the
field's own instruction is "omit entirely when the article states no date", and most
articles state none. Dropping the date instead produces a **171-row** cluster on
`united states -> iran`, because a dyad is a *relationship*, not an event: months of
coverage collapse into one "story", and with the discount enabled that pool would go to
`n_eff ≈ 1`. Adding the publication day splits that same group into 34 sub-clusters,
largest 24. The row-level `event_actors`/`event_target` fallback then buys +27% coverage
(5,403 → 6,886 rows) with the largest cluster unchanged.

**Was reporting only through 2026-08-29; the Jaccard seam it was measured against still is.**
`_cluster_ids` returns the same Jaccard ids it always did; the event key was logged *beside*
the Jaccard numbers (`event_keyed`, `event_clusters`, `event_echoed_rows`, `event_largest`) so
the two could be compared on identical pools before anything switched over.
`cluster_downweight_exponent` still stays 0.0 and enabling *that* Jaccard-keyed discount remains
gated on #355's December backtest (#403) — nothing here changes that. What changed on 09-03 is a
**second, independent** seam keyed off this same `event_key`: see the retro#780 entry below.

Normalisation is stdlib and deterministic — lowercase, punctuation stripped, leading
article removed, multi-actor strings split on commas and **sorted** so "United States,
Israel" and "Israel, the United States" are one key. The alias table is deliberately tiny
and holds only nation-state synonyms whose merge is not a judgement call; metonyms
("Washington", "Number 10") are left alone because their correctness depends on context
and a wrong merge silently fuses two developments. news-indexer entity ids are the Phase 2
escalation, and the 18.8% collapse rate says they are not needed yet. The date is taken by
**slice, not parse**: `published_date` is free text that holds non-ISO junk, and an
exception inside the clusterer would fail a `/forecast` request over a reporting-only
measurement.

## 2026-08-30 — WHO/WHAT/SCOPE decomposition as extractor input, off by default (retro#758)

retro#697 tried emitting the MATCH THE EVENT step's own WHO/WHAT/SCOPE
decomposition as an extractor *output* field and it moved no pins
(`docs/SETTLED_DECISION_AB.md`) — asking the model to narrate its reasoning
after the fact didn't change the reasoning. retro#758 tried the opposite
direction: the same decomposition, computed once per question by a
side-call, appended to the RELATED EVENT description the extractor already
reads as *input*. On the deadline/denial regression sentinel (Nova Lite, 15
runs), that moved 11/15 → 15/15 with **zero prompt or schema change** — the
decomposition is data appended to `event_description`, not an edit to
`PROMPT_PREFIX`/`PROMPT_SUFFIX`.

**Off by default**, gated by `settings.inject_event_decomposition`
(`api/src/forecast_api/config.py`) — same knob shape as
`threshold_extractor_model` (`pipeline/src/tm/config.py`): exists, ships off,
one line to enable. When on, `_run_forecast_inner` calls
`event_decomposition.decompose_event` once per `/forecast` request (not per
article), cached by `hash(question, resolution_criteria, model)` in
`event_decomposition_store.py` — the same `diskcache` shape as
`settlement_verdict_store.py` (retro#532), fail-open on every error path so a
broken cache or an unreachable model degrades to "no decomposition appended",
byte-identical to before this existed.

Companion settings (`api/src/forecast_api/config.py`): `event_decomposition_model` (`None` →
per-request `model` → `judge_model`), `event_decomposition_timeout_seconds` (`15`, the `event_decomposition` role's `timeout_ms` in
`pipeline/models.yaml`),
`event_decomposition_cache_enabled` (`True`), `event_decomposition_cache_path` (empty →
`data_dir/event_decomposition_cache`).

**Why it ships off rather than on.** The sentinel result is one case; retro#758's
own proposal calls for measuring adjacency on the retro#691 387-pair labelled
set (`docs/SETTLED_DECISION_AB.md`) before wider rollout — that is the number
retro#697 could not produce, and it is the actual acceptance test for this
mechanism. The `--candidates`/`--labels` artifacts `scripts/ab_settled_decision.py`
needs are not checked into the repo (they were generated ad hoc against prod
data by the session that ran retro#691/#697's measurements and not persisted),
so regenerating them is a prerequisite for that measurement, not something this
PR could do from the checkout alone. Enable the flag against a tmp cache path
and rerun `ab_settled_decision.py` with candidates/labels regenerated before
considering this shipped.

## 2026-09-03 — leave-one-source-out sensitivity (retro#783, source-dependence Rule 4, umbrella #779)

`PoolAggregateResult.max_swing` / `dominant_source`
(`aggregation.leave_one_source_out_sensitivity`): for each distinct
`source_id` carrying positive weight, re-pools with that outlet's rows
zeroed and compares the resulting mean to the full pool's. `max_swing` is
the largest `|Δmean|`; `dominant_source` names the outlet responsible. "This
forecast rests on one outlet" made into a number instead of a sentence —
Rule 4 of the umbrella's source-dependence plan, and the **acceptance test**
for Rules 1-3 (#780/#781/#782, whichever of them ship): the distribution of
`max_swing` across live pools should fall visibly once they land.

**Reporting only, always on, no threshold.** Unlike `harmonic_source_discount`
or `max_source_share`, this needs no separate enable flag — it never reads
back into `mean`/`std`/`ci_low`/`ci_high`, so there is nothing for a flag to
gate and no republish-sweep obligation. Populates whenever the caller
supplies `source_ids` (already threaded for Rules 1/2/#458) and the pool
pools at least two distinct sources with positive weight; `None` on an
abstained/settlement-pin result (no pooled mean exists to be sensitive
about) and on a single-source pool (zeroing the only source falls through
`pool_sources`' zero-total guard and silently reproduces the original mean —
reporting that as zero swing would hide the exact case this exists to flag:
total dependence on one outlet). Measured against the pre-settlement-override
pooled mean even when the same result later pins — the estimation-lane
needle, not the categorical pin that may replace it.

Logged on both the live and recompute paths as
`event=source_sensitivity question=<hash> rows=<n> max_swing=<float>
dominant=<source_id>`, mirroring `event=evidence_window_shadow`.

**Not yet on `ForecastResponse`/`PoolAggregateResponse`** — unlike `n_eff` /
`age_adjusted_mass` (retro#458 Phase 2), which are. The issue's own text asks
for exposure "in the response `diagnostics` block (Phase 2 shape,
daatan#1644)", but that block (daatan#1644 §2.3) is itself an unbuilt stub on
another repo's umbrella as of this writing — this PR is log-only until 2.3
lands, the same shape `hazard_shadow_mean` (retro#356) ships in today.

## 2026-09-03 — echo collapse, event-key-only (retro#780, source-dependence Rule 1, umbrella #779)

`aggregation.event_key_collapse_factors`: the discount the 2026-08-29 event-key entry above
said was reporting-only turns live here, on a **second, independent seam** — it does not enable
`cluster_downweight_exponent` (that Jaccard-keyed discount, retro#355, is still 0.0 and still
gated on #403). Rows sharing an `event_key` are scaled to one row's worth of weight: every
member of a group is multiplied by `max(group weights) / sum(group weights)`. Because uniform
scaling cancels out of a weighted average, this leaves the group's weighted-mean stance
untouched while shrinking its total contribution to the pool from the sum of all echoing rows
down to its single loudest member's — mathematically the same result as collapsing the group to
one row (weighted-mean stance, max weight), without changing row count or breaking the
per-row-indexed machinery (`forecaster.py`'s settlement voting, evidence-window logging,
`leave_one_source_out_sensitivity`) that assumes index correspondence.

**Event-key-only, not the umbrella's original combined spec.** `scripts/archive/measure_dependence_key_780.py`
(Step 0, merged in PR#788) measured both: the combined bar (event-key **and**
`voice.attributed_to`/text-Jaccard corroboration) barely fires — 0.2% row collapse, 2.38pp max
needle move, 0/120 pools ≥5pp — because `voice.attributed_to` fills only 2.7% of dominant claims
today. Event-key-only collapses 2.3% of rows, moves up to 11.51pp, 1/120 pools ≥5pp. Mark's
2026-09-03 `/dilemma` decision (retro#780 issue comment 5524245079) ships the looser, stronger
bar now rather than waiting on `voice.attributed_to` coverage to grow.

**Ships ON**, `settings.event_key_dependence_collapse=True` — the one setting in this document
that defaults on without a resolved-forecast backtest behind it. The umbrella's premise
(`Daatan/docs`/session memory `project_source_dependence_compensation_retro779.md`) is
duplication invariance as a structural property, not a tuned magnitude, so there is no
exponent and no #403-style gate to wait on, unlike `cluster_downweight_exponent` or
`max_source_share`.

**Composition order:** event-key collapse runs first among the correlated-evidence discounts —
before the Jaccard `cluster_ids` row above, and before `harmonic_source_discount_factors`
(retro#781, Rule 2), whose own docstring states it composes on top of Rule 1: once
near-identical rows from one outlet collapse to one, what survives is already genuinely
distinct coverage.

**Changes already-published pool weights.** Per this repo's hard rule on `aggregation.py`
changes, the republish sweep (daatan's `POST /api/admin/forecasts/republish`, dry-run first)
has not been run as of this PR — that is Mark's call, post-merge.

## 2026-09-03 — source lineage strata (retro#782, source-dependence Rule 3, umbrella #779)

`aggregation.source_lineage_stratum_factors`: balances pool mass across outlet **lineage
strata** (country+language in v1) rather than across individual outlets — three outlets from
one stratum should not out-vote a stratum represented by a single outlet, the failure
`harmonic_source_discount_factors` (Rule 2) does not reach because it discounts *within* one
`source_id`, not across sibling outlets sharing a lineage. `data/source_strata.json`
(`{source_id: "COUNTRY:language"}`, 27 entries) is generated from the already-curated
`data/sources/*.json` catalog by `api/scripts/generate_source_strata_782.py` — no new data
source. A `source_id` absent from the map is its own singleton stratum, the same convention
`cap_source_mass` already uses for an unclassified outlet.

**Grand-total-preserving, not the issue's literal spec.** The issue text asks for pool mass
normalized to 1.0; this instead returns a per-row **factor** such that `factor_g = (total_weight
/ stratum_total_weight_g) * (1 / n_strata_present)`, chosen to match `cap_source_mass`'s
documented convention that a redistribution must preserve `sum(weights)` — every downstream
consumer (`evidence_mass`, the decisiveness floor, `n_eff`) reads one honest total either way.
Sub-threshold strata (below `min_stratum_share` of total pool weight) merge into one shared
"other" bucket instead of each keeping a full stratum's vote, so a handful of fringe/unmapped
outlets cannot jointly outweigh a single well-covered stratum.

**`min_stratum_share` is the one tunable number**, per the issue's own text — to be proposed
from `api/scripts/measure_source_strata_782.py` (Step 0, reuses the real
`source_lineage_stratum_factors` against a prod pool dump across `[0.0, 0.05, 0.10, 0.15, 0.20,
0.25]`, not a resolved-forecast backtest), once Mark runs it against a prod dump — the dump SQL
is `--sql`-printable for SSM per that script's own docstring. `0.0` here is a placeholder
(accepts every stratum, including singletons), not a proposed value.

**Both ship OFF**: `settings.source_lineage_stratum_balance = False` mirrors
`harmonic_source_discount` (Rule 2) rather than `event_key_dependence_collapse` (Rule 1) —
unlike Rule 1's structural-property justification, this rule's threshold needs the offline
measurement above before it can be turned on. Flipping it on changes already-published pool
weights, so the republish sweep this repo's `CLAUDE.md` requires is Mark's call, post-merge.

**Incidental fix: `haaretz.co.il` domain alias.** While generating the strata map,
`data/sources/haaretz.json`'s catalog `url` (`https://www.haaretz.co.il`, the Hebrew edition)
was resolving through `forecaster._DOMAIN_MAP` to the raw domain `haaretz.co.il` instead of the
canonical `source_id` `haaretz` that real prod evidence rows carry — a real identity-space bug,
not new in this PR, that would have silently produced an unreachable stratum-map key forever.
Fixed by adding `"haaretz.co.il": "haaretz"` alongside the existing `haaretz.com` entry,
following the same multi-domain-alias precedent `_DOMAIN_MAP` already uses for `ynet`,
`israel_hayom`, `globes` and `walla`. **Known, deliberately unfixed gap**: `n12.co.il` still
does not map to `mako` — they are different pipeline identities with no existing `_DOMAIN_MAP`
precedent for merging them, unlike the haaretz case; left as separate, out-of-scope
`_DOMAIN_MAP` cleanup.

## 2026-09-22 — Jev (TypeSafe System One) shadow extraction, log-only (retro#840)

**Shadow-only. `jev_shadow_enabled` defaults `False` and also needs `typesafe_api_key`;
nothing reads the result.**

**Off in prod since 2026-11-23** (Mark's call 2026-11-19, retro#849): the drop-in is parked on the
box, so pass 2 no longer runs. Pass 1 still runs for the skip-gate (`jev_gate`). See the drop-in
table in `docs/ORACLE_DEPLOY.md`.

Jev returns typed judgments (`noul` probability, `score` level distributions) instead of
generated text. The extractor's `quote` is *extracted* — a selection of article sentences —
so a Jev extractor needs no generation: code segments the article, pass 1 asks one `noul`
per sentence ("does this bear on the question?"), pass 2 elicits stance (7 levels), claim
strength (5 levels) and `settled` on each candidate sentence alone. Offline against Haiku
v15 on 150 real article×question pairs: top Jev sentence hit a Haiku-quoted sentence 63%
(keyword baseline 39%), stance sign agreed on 84% of Haiku's quotes, settled AUC 0.89, at
roughly 1/7 of Haiku's per-article cost.

`jev_shadow.py` runs both passes as a background task right after the live Haiku
extraction and logs one `event=jev_shadow payload=<json>` line per article: Haiku's quotes
mapped to sentence indices (`haiku`), Jev's candidates (`cand`: sentence index, noul, stance
expected value, stance argmax, settled, claim_strength, then — since retro#845 — stance over the non-zero levels and p(no signal), then — since retro#847 — `topic` and `refs` nouls), the top-8 nouls, the question's
negation probability (`neg`) and token/latency cost. It never touches the response; every
error is logged as `err` and swallowed.

Two gaps the log measures rather than hides: Jev ignores negation *inside* a score but
detects a negated question reliably, so `neg` is logged for analysis to flip; and the
expected-value stance never reaches ±1 while argmax over-saturates, so both are logged.

### Config (`api/src/forecast_api/config.py`)

| Variable | Default | Meaning |
|---|---|---|
| `jev_shadow_enabled` | `False` | Master switch. |
| `typesafe_api_key` | `""` | TypeSafe API key, the legacy path's key (no `JEV_PROVIDER`). Env only since Daatan/platform#108: `jev_api_key_ssm_name` and its SSM fallback are gone. Unset → `skip=no_key` on every article. Hazard: a non-empty value outranks the active preset's own key and is sent to whichever provider is live. |
| `jev_provider` | `""` | retro#901: one of `typesafe`, `openrouter`, `clef-flash`, `clef`, `gemini-decision` (retro#1188; calibrated since 2026-12-09, the live provider) — sets URL, model and key env var together. Read from the env once per process: since Daatan/platform#108 there is no SSM parameter (`jev_provider_ssm_name`) and no 60 s re-read (`jev_provider_ttl_seconds`), so a switch is a new `oracul-env` version and a restart. Unset → the explicit settings below. Uncalibrated providers (Clef) never enforce. See `docs/ORACLE_DEPLOY.md` § Switching the Jev provider. |
| `jev_shadow_api_url` | TypeSafe `/v1/systemone` | OpenRouter's `https://openrouter.ai/api/v1/systemone` takes the identical request (with an OpenRouter key). **2026-11-20:** legacy provider path only (no `JEV_PROVIDER`); a named preset carries its own URL and ignores this. |
| `jev_shadow_select_bar` | `0.3` | Pass-1 noul that makes a sentence a pass-2 candidate beyond the top `min_top`. |
| `jev_shadow_min_top` | `3` | The best-ranked sentences always scored, whatever their noul (retro#845: rank is reliable, the absolute noul scale is not). |
| `jev_shadow_max_candidates` | `25` | Cap on pass-2 calls per article. |
| `jev_shadow_timeout_seconds` | `30` | Per-request HTTP timeout. |

Cutover (Jev feeding the pool) is a separate decision on the shadow data, not this slice.

**Later fields on the same line (log only, ride `jev_shadow_enabled`, no extra flag):**

- **retro#851 (PR#872) — `evidence_class`.** Pass 2 also asks a five-way `choice` over the
  evidence classes (`EVIDENCE_CLASSES` in `jev_shadow.py`, sentence alone). Each `cand` row
  gains `evidence_class, evidence_class_p`; each `haiku` row gains Haiku's raw class,
  snapshotted before `enforce_anchor_provenance`. The corrector that acts on a class is
  `jev_class.py` — see the 2026-09-27 section.
- **retro#873 (PR#874/#875) — `event_date`.** For each Haiku-**settled** claim with a located
  quote and a parseable article date, `jev_dates.intervals()` finds the date expressions in
  the quote ±2 sentences and resolves them against the publication date (weekdays and
  year-less dates offered as both the past and the next occurrence); one Jev call picks a
  candidate, `pub` or `none`. `haiku` rows gain Haiku's raw `event_date` (before
  `enforce_relative_date_resolution`), and a top-level `dates` array carries
  `[haiku_row, haiku_event_date, jev_start, jev_end, jev_pick, jev_pick_p, dated_noul,
  n_candidates]`. Unsettled claims are skipped: there Jev dates the utterance, not the event.
- `score_err` (PR#875) counts failed pass-2 calls; a failed call drops its row, not the line.

Row layouts today: `cand` = `[sentence_idx, noul, stance_expected, stance_argmax, settled,
claim_strength, stance_nonzero, p_no_signal, topic, refs, evidence_class, evidence_class_p]`;
`haiku` = `[sentence_idxs, stance, settled, claim_strength, evidence_class, event_date]`.

**retro#847 — veto probe.** Since retro#847 every sentence a Haiku quote maps to is also scored
in pass 2 (outside `jev_shadow_max_candidates`), and each pass-2 request carries two more
`noul`s: `topic` ("is the sentence about the same subject as the event?") and `refs` ("does it
depend on text outside it?"). The candidate use is a veto on Haiku claims Jev confidently rates
as no-signal — but Jev's "no signal" also covers context it cannot reason across. On 15
labelled disagreement cases these two nouls separated "no signal" from "needed context" at AUC
0.85 / 0.81; `p_no_signal >= 0.75 AND topic < 0.8` vetoed 5/9 invented stances and 0/6 correct
context-dependent ones. Those thresholds were fitted on the same 15 cases — the logged fields
exist to validate them on a random sample, nothing reads them.

## 2026-09-23 — Jev skip-gate before the extractor, shadow-only (retro#850, umbrella #849)

**Shadow-only. `jev_gate_enabled` defaults `False`; with it on, nothing changes in the
response until `jev_gate_enforce` is also set — and that is a separate, explicit decision.**

**What it measures.** 41% of the articles that clear the gatekeeper and reach the Haiku
extractor come back with zero claims (173/418 live articles, 2026-09-20..23): the gatekeeper's
graded relevance ranks them no better than chance above its own bar (AUC 0.32 on the live
`article_outcome` window), so the extractor call is spent on them anyway. Jev's pass 1 — one
`noul` per sentence, the same call the retro#840 shadow already makes — predicts an empty
extraction from the article's `max_noul` at AUC 0.93 (0.95 on the 181 pushed/Telegram
articles). Replaying the shadow log with a `max_noul < 0.15` skip: −31% Haiku calls, 31 of 746
claims lost, 26 of them Jev-junk by its own `topic`/`p_no_signal` criteria. Haiku is billed
per article, not per field, so the gate is the cost lever the Jev work has; the field-level
work (retro#851) is a quality lever.

**How it runs.** With `jev_gate_enabled`, `_process_article` starts `jev_pass1` right after
the gatekeeper, *before* the extractor:

- shadow (`jev_gate_enforce=False`): pass 1 runs concurrently with the extractor; once Haiku
  returns, the verdict is logged next to what Haiku found. The article waits at most
  `jev_gate_shadow_wait_seconds` (0.5 s) for a pass 1 still in flight — otherwise the line is
  written from a done-callback when it lands, marked `late=True`, with Haiku's count captured
  at return time. No added latency on the article, no effect on the pool.
- enforce (`jev_gate_enforce=True`): pass 1 is awaited first (bounded by
  `jev_gate_timeout_seconds`); an article whose `max_noul` is below `jev_gate_threshold` is
  not extracted, logged as `event=article_outcome outcome=jev_gated` and surfaced in
  `ArticleDebug.outcome="jev_gated"` and the per-article timings (`jev_ms`).

**Fail-open, always.** No key, Jev unreachable, HTTP error, timeout, an article with no
sentences: every one of these extracts exactly as before and logs `status=<reason>`. The gate
can only ever save a Haiku call, never lose one to Jev being down. When the retro#840 shadow is
also on, it receives the same pass-1 result (`pass1=`) instead of re-asking the selection
questions — both features together cost one selection request per article.

**Log line**, one per article the extractor was reached for and returned on (an
`extract_error` article emits none):

```
event=jev_gate would_skip=<bool> enforce=<bool> max_noul=<0.000|none> threshold=<0.00>
  n_preds=<Haiku claims|skipped> status=<ok|skip/err reason> late=<bool> script=<latin|he|ar|cyr|other>
  language=<caller hint> n_sents=<n> jev_ms=<ms> q8=<8 hex> url=<url> prediction_id=<id>
  jev_model=<served version, empty if pass 1 got no answer>
```

(`q8` was added by retro#849, `jev_model` by retro#863 — last on the line.)

`script` is derived from the text itself because the caller's language hint is often absent,
and the threshold is meant to be read per script: Hebrew selection quality is the open
question (first live Hebrew article: `max_noul` 0.42, zero candidates). The threshold goes
live only after ≥1 week of shadow with a per-script split of `would_skip=True` against
`n_preds>0` (claims the gate would have lost) — and that turn is Mark's, not this PR's.

### Config (`api/src/forecast_api/config.py`)

| Variable | Default | Meaning |
|---|---|---|
| `jev_gate_enabled` | `False` | Run pass 1 before the extractor and log `event=jev_gate`. Needs the active provider's key in the env, like the shadow. Prod enable = sync the committed drop-in `infra/oracle-api.service.d/jev-gate-enabled.conf` to the box (manual, like the other drop-ins). |
| `jev_gate_threshold` | `0.15` | `max_noul` below this = "Haiku would find nothing". Chosen on the 09-20..23 replay; re-read per script from the shadow log before enforcing. |
| `jev_gate_enforce` | `False` | Skip the extractor on a below-threshold verdict. Off = shadow. |
| `jev_segment_v2` | `False` | Re-join sentence splits at abbreviations (`Sept. 23`, `Sen. Tom Leek`, initials) in the Jev segmenter that feeds the gate, pass 1 and `jev_class` (retro#943). Prod enable = sync the committed drop-in `infra/oracle-api.service.d/jev-segment-v2.conf` (manual). A/B 2026-10-16: 0 gate flips at 0.07. |
| `jev_gate_timeout_seconds` | `8.0` | Pass-1 HTTP timeout, and the longest enforce waits before failing open (shadow p50 785 ms / p90 1.7 s for both passes). |
| `jev_gate_shadow_wait_seconds` | `0.5` | Shadow only: how long the article waits after Haiku for a pass 1 still in flight before the verdict is logged late from a callback. |


## 2026-09-24 — Jev pass-1 question-text A/B, log only (retro#849)

The skip-gate's blind spot is per **question**, not per article and not per language. For
compound or negated questions the whole pass-1 score distribution collapses: subject Iran had a
median `max_noul` of 0.10 with claims in 7 of its 8 articles, against Likud's 0.80 with 1 miss in
55. Prompt instruction wording, aggregation, within-article normalisation, per-question quantile
calibration and a multi-feature logistic model were all measured and none moved the frontier.

Rewriting the **question text** to its core event does, and only where it should: on 165 offline
pairs, discrimination on the collapsing questions rises from 0.856 to 0.908 while costing a
little on healthy ones (0.837 to 0.803), and claim loss roughly halves at a matched skip count.
The rewrite drops deadlines, parentheticals and subordinate clauses, and removes negation, since
polarity is irrelevant to a relevance filter.

This runs a second pass 1 on the rewritten question and logs both scores. The gate still decides
on the live question; nothing about its behaviour changes.

| variable | default | meaning |
|---|---|---|
| `JEV_GATE_AB_ENABLED` | `false` | run the second pass 1 and log `event=jev_gate_ab` |
| `JEV_SEGMENT_V2` | `false` | retro#943: re-join sentence splits at abbreviations ("Sept. 23", "Sen. Tom Leek") in `jev_shadow.segment`; changes sentence indices, so enable only after the offline re-ask (see the issue) |
| `JEV_GATE_AB_MODEL` | `bedrock/us.amazon.nova-micro-v1:0` | model that rewrites the question |
| `JEV_GATE_AB_REWRITE_TIMEOUT_SECONDS` | `15.0` | cap on one rewrite call |

Cost is one extra pass-1 call per article while the A/B runs, plus one cheap rewrite the first
time a question is seen; rewrites are cached per question in-process. Every failure path is
quiet: a rewrite that errors, times out, comes back empty or absurdly long simply logs nothing
for that article. The A/B never touches the request path, so it adds no latency.

No drop-in for this is committed: enable it with `JEV_GATE_AB_ENABLED=true` in a hand-synced
drop-in (the deploy script does not sync the `jev-*` drop-ins).

`event=jev_gate` also carries `q8`, an 8-hex fingerprint of the question text, since
`prediction_id` is empty on most lines and the per-article question fan-out was unmeasurable
without it.


## 2026-09-25 — the rollout state of every stage is one log line (retro#866)

Eleven features ship behind the same shape: compute alongside the live path, log it, promote
later. Each has an `<name>_enabled` flag, nine of them an `<name>_enforce` beside it. Answering
"what is actually shadow and what is enforcing right now" meant reading two booleans per feature
out of `config.py`, then checking each against the systemd drop-ins on the box, because prod runs
on env overrides. Nobody did that routinely, so this document — like everything else — quoted the
shipped defaults and called them the rollout.

`forecast_api/stages.py` is now the one registry of those eleven (name, settings attributes,
`event=` tokens, issue). `main.py` logs every mode once per worker at startup:

```
event=stage_modes conditional_attenuation=shadow jev_gate=shadow jev_gate_ab=shadow
  jev_shadow=shadow precursor_match=shadow premise_verifier=shadow retry_relaxed_search=shadow
  settled_grounding=off settlement_semantic_gates=shadow settlement_verifier=enforce
  subject_gate=enforce
```

Read it on the box with:

```
grep 'event=stage_modes' /home/ubuntu/truthmachine/oracle_log.txt | tail -5
```

Deliberately not on `/health`, which is unauthenticated: this is the rollout state of the gates.

### First reading, 2026-09-25 08:52 UTC

| stage | declared default | prod |
|---|---|---|
| `conditional_attenuation` | shadow | shadow |
| `settlement_semantic_gates` | shadow | shadow |
| `settlement_verifier` | enforce | enforce |
| `settled_grounding` | off | off |
| `subject_gate` | shadow | **enforce** |
| `premise_verifier` | off | **shadow** |
| `precursor_match` | off | **shadow** |
| `retry_relaxed_search` | off | **shadow** |
| `jev_shadow` | off | **shadow** |
| `jev_gate` | off | **shadow** |
| `jev_gate_ab` | off | **shadow** |

Seven of eleven differ from the declared defaults. Six differ in the harmless direction — a
shadow lane switched on, logging and changing nothing. The seventh is `subject_gate`, which is
**enforcing**: a fired gate drops the article before it reaches the pool. The rollout paragraph under *The article never names the
question's subject — the subject gate* still described it as shipped-off, which is true of
the default and false of prod; it now says so. That heading also carried "shadow, enforce
off" and no longer does: a heading is the worst place to pin a value that changes by env
override.

The lesson is the general one, not the one flag: **a default in this document is not the live
state, and seven times out of eleven it was not even close.** Statements about what is live
belong to the log line.

### The startup line survives a deploy

Not obvious in advance, so recorded: `infra/deploy_oracle.sh` SIGHUPs the workers rather than
restarting the unit, which left it an open question whether `lifespan()` re-runs and the line
refreshes or goes stale at the last full restart. It refreshes. On the 2026-09-25 deploy the
unit's `ActiveEnterTimestamp` stayed at 06:45 UTC — no restart — and both workers logged the
line at 08:52, immediately after. So the newest line always reflects the running config.

### What the registry does not do

A `Stage` describes a feature's configured state; it does not execute it. Call sites keep their
own enforcement branches, because the eleven share a naming convention and not a behaviour —
`settlement_semantic_gates_fallback_enforce` is a fail-open backstop scoped to one
all-samples-errored branch, `subject_gate_enforce` drops an article, `conditional_attenuation_enforce`
substitutes a shadow-computed number, `settlement_verifier_enforce` vetoes a settlement pin.
Routing those through one accessor would read as a uniformity that does not exist.

Which stages the daily silent-flag check (`scripts/check_shadow_flag_telemetry.py`) watches is
`Stage.expect_telemetry`; the rule, and why three stages are deliberately out of it, is in that
field's docstring and not repeated here.

## 2026-09-27 — Jev `evidence_class` corrector (retro#851, PR#882)

**Default off in `config.py`. The committed drop-in
`infra/oracle-api.service.d/jev-class-enabled.conf` sets both `JEV_CLASS_ENABLED=true` and
`JEV_CLASS_ENFORCE=true`; like every drop-in it is hand-synced, so whether it runs is the
`jev_class=` token on the `event=stage_modes` line, not this paragraph.**

The shadow above already asks Jev for a class, but on the sentence alone, and a sentence cut out
of its article is misread (an unnamed poll figure reads as a plain fact, an official's boast as
reporting). `api/src/forecast_api/jev_class.py` makes one Jev call per Haiku claim with the
claim's quote as `sentence` **and the whole article** in state, using the shadow's class
criteria unchanged. Measured against a blind two-labeler gold on post-retro#876 live claims:
Haiku 157/205, Jev sentence-only 171/205, Jev + article 183/205; on the 2026-09-22 held-out 40:
26 / 30 / 34.

**Where it runs.** In `_process_article`, after the Haiku extraction and the `jev_shadow`
snapshot (which keeps Haiku's raw class) and **before** `enforce_anchor_provenance` and the
class weights read `evidence_class`.

- shadow (`jev_class_enforce=False`): a background task; changes nothing.
- enforce (`jev_class_enforce=True`): the calls are awaited (in parallel, capped at
  `jev_class_timeout_seconds`) and Jev's class replaces Haiku's wherever both have one —
  **except Haiku's `opinion`, which is never overridden** (2026-09-28). Jev reads a quoted
  politician's or official's rhetoric as `reporting`/`reported_fact`: on a blind two-labeler
  adjudication of live overrides Jev was right on 2 of 13 opinion->X changes, Haiku on 10, in
  Hebrew and English alike. A prompt fix failed the held-out set (29/40 vs 33); the guard is
  >= the live prompt on all three sets (82 today 66 vs 61, 212 09-27 187 vs 186, 40 held-out 34 vs 33).

**Fail-open.** A quote not found in the text, a Jev error, a timeout or no key keeps Haiku's
class. A claim Haiku left **unclassified stays unclassified** (it is weight-capped at
`evidence_class_weight_unclassified_cap`, and that case was not in the measured gold).

Each article logs one line:

```
event=jev_class payload={"url":…,"mode":"shadow|enforce","changed":<n>,"kept_opinion":<n>,
  "rows":[[haiku_class, jev_class, jev_p], …],"ms":…,"tok_in":…,"err_n":…}
```

(`skip` = `no_sentences` | `too_long` | `no_key` | `no_quotes`, or `err`, replaces the counts
when the whole article fails.)

| Variable | Default | Meaning |
|---|---|---|
| `jev_class_enabled` | `False` | Run the corrector and log `event=jev_class`. Needs the active provider's key in the env, like the shadow. |
| `jev_class_enforce` | `False` | Await the calls and replace Haiku's class before anchor provenance and the class weights. Off = log only. |
| `jev_class_timeout_seconds` | `1.5` | Cap on the article's Jev calls (median call ~0.5 s); bounds what a rate-limited Jev can add to an article. |

## 2026-12-12 — the registry holds the live Claude ids (retro#1102, step 5)

`pipeline/models.yaml` now holds the ids prod runs for three role families. No prod call
changes model: each of them was already set to the same id by a drop-in.

| Setting | Default before | Default now |
|---|---|---|
| `extractor_model` (`EXTRACTOR_MODEL`) | `bedrock/us.anthropic.claude-haiku-5-5` | `vertex_ai/claude-haiku-5-5@default` |
| `judge_model` (`JUDGE_MODEL`) and the stages that fall back to it | `bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0` | `vertex_ai/claude-haiku-4-5@20251001` |
| `aggregator_model` (`AGGREGATOR_MODEL`) | `bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0` | `vertex_ai/claude-haiku-4-5@20251001` |

What follows from it:

- **A process started without the drop-ins** (a script run by hand, a local run) now calls
  Vertex AI for these roles and needs `CLAUDE_VERTEX_LOCATION`, `VERTEXAI_PROJECT` and
  credentials, or its own `*_MODEL`. The offline scripts that read these settings:
  `api/scripts/replay_settlement_verifier.py`, `api/scripts/label_settlement_candidates.py`,
  `pipeline/eval_extractor_stability.py`, `pipeline/eval_extractor_adjacent_events.py`,
  `pipeline/scripts/ab_extractor_prompt.py`, `pipeline/smoke_test_prompt_cache.py`.
- **Rollback to Bedrock is no longer "delete the drop-in".** Set the model line to the Bedrock
  id instead (`vertex-claude-judge.conf`, `vertex-claude-batch.conf`). For the live extractor,
  deleting `vertex-claude-extractor.conf` still works: `extractor-model.conf` names the Bedrock
  id.
- **The startup lines** (`event=model_config`) for extractor, judge and aggregator still say
  `source=env`, now with no `registry_model=` field.
- **Unchanged:** `gatekeeper_model` (Nova Micro; the batch's drop-in runs Gemini, `/forecast`'s
  gate runs the default), `jev_gate_ab_model`, `CALIBRATE_EDGES_MODEL`. The judge-keyed stores
  still key the Vertex id as the Bedrock id (`forecast_api/cache_model_id.py`).

## 2026-12-09 — Gemini Decision 1 as the live Jev-API provider (retro#1188)

Mark's call on 2026-12-09, after the first live shadow lines. The `gemini-decision` preset is
**calibrated**: with `JEV_PROVIDER=gemini-decision`, the skip-gate and the `evidence_class`
corrector enforce on its answers. The switch itself is a VM step (`docs/ORACLE_DEPLOY.md`, "The
switch to Gemini Decision 1"). No new variable.

- **Threshold.** `JEV_GATE_THRESHOLD=0.15` on Decision 1's scale (committed
  `jev-gate-enforce.conf`). On Jev's offline gate bench, 0.146 skipped Jev's 10% with 0 claims lost.
  Jev's 0.07 would skip about a fifth of that.
- **What the gate skips now.** At Jev's 0.07, live traffic over 2026-12-06..08 skipped only 0.6% of
  articles: 31 of 5,251. In October the figure was 6–11%. Upstream filtering now removes most empty
  articles first: 13% of extracted articles yield no claim, against 38% then.
- **Raising the threshold.** On the same rows, in Jev's units:

  | Threshold | Articles skipped | Claims lost |
  |---|---|---|
  | 0.15 | 3.2% | 0.4% |
  | 0.20 | 5.3% | 1.0% |
  | 0.25 | 8.4% | 2.5% |
  | 0.30 | 11.4% | 4.0% |

  Hebrew and Latin-script articles behave alike. Not raised: the saving is a few percent of Haiku
  extraction, the cost is claims.
- **Refusals.** A content-filter refusal on the live gate logs `status=blocked`, not the exception
  text (`jev_shadow.pass1_status`), and fails open. `check-oracle-jev.sh` counts it as neither ok
  nor error.
- **The log-only alternative** (`JEV_ALT_ENABLED`) sends nothing while `JEV_ALT_PROVIDER` names the
  live provider. `jev-alt-enabled.conf` is parked again.

## 2026-12-08 — a second Jev-API provider, log-only (retro#1188)

**Default off. The committed drop-in `infra/oracle-api.service.d/jev-alt-enabled.conf` turns it
on; whether it runs is the `jev_alt=` token on the `event=stage_modes` line.**

`api/src/forecast_api/jev_alt.py` sends the gate's pass 1 (without the negation question) and the
class corrector's requests to a second provider preset in a background task. It logs the answers
beside the live ones and never changes an outcome. Built to decide a switch to Google's Gemini
Decision 1 on live traffic. On Jev's own offline benches (2026-12-08), Decision 1 measured:
- gate AUC 0.884 vs Jev's 0.891 (Hebrew 0.904 vs 0.872);
- no claim lost at an equal 10% skip share, which needs a threshold of ~0.15, not 0.07;
- `evidence_class` 33/40, the same as Jev;
- 8 of 55 Hebrew articles refused by its content filter.

| Variable | Default | Meaning |
|---|---|---|
| `jev_alt_enabled` | `False` | Master switch. Rides on `jev_gate_enabled` (gate) and `jev_class_enabled` (class): with those off it sends nothing. |
| `jev_alt_provider` | `gemini-decision` | A `jev_shadow.PROVIDERS` name. Its key comes from its own env var (`GEMINI_DECISION_API_KEY`). An unknown name or a missing key logs `status=unknown_provider` / `status=no_key` on every article. |
| `jev_alt_timeout_seconds` | `8.0` | HTTP timeout for the gate request and cap for the article's class requests. Nothing waits on it. |

Log lines:
- `event=jev_gate_alt provider= max_noul= live_max_noul= n_preds= status= script= n_sents= alt_ms= tok_in= q8= url=`. `n_preds=skipped` when the live gate skipped the article. `live_max_noul=none` when the live verdict landed late. `status` is `ok`, `blocked` (content filter), or pass 1's skip/err reason. Joins `event=jev_gate` on `q8` + `url`.
- `event=jev_class_alt payload={url, provider, status, rows: [[haiku, alt, alt_p]], blocked_n, err_n, tok_in, ms}`. Rows are in claim order, as in `event=jev_class`.

`jev_class` is the twelfth entry in `stages.py` (the 2026-09-25 section above lists the eleven
that existed then).


## 2026-10-03 — Jev model pinned, served version logged (retro#863)

Every Jev request used to send `model: "jev-latest"` and nothing read back the `model` the API
answers with. The gate threshold (`jev_gate_threshold`, and the 0.07 proposed in retro#850), the
stance mapping and the `evidence_class` gold results were all measured on whatever version was
serving at the time — and that version was recorded nowhere. If the alias moved, the threshold
would silently stop meaning what it meant. The vendor's own guidance is to pin once thresholds
are tuned. A direct call when the issue was filed (2026-09-24) reported `jev-1.13.0` (the issue's figure; not re-checked
from this PR, which has no key access), so that is the pin.

| Variable | Default | Meaning |
|---|---|---|
| `jev_model` (`JEV_MODEL`) | `jev-1.13.0` | The model every Jev call requests — shadow passes 1 and 2, the skip-gate's pass 1, the gate A/B's second pass 1, and the `evidence_class` corrector. Movable with a `.env`/drop-in line and a restart, no deploy. **Before moving it:** re-run the offline bench (the retro#850 gate replay and the retro#851 class gold) on the new version and re-derive `jev_gate_threshold` from it; a threshold carried across versions unmeasured is exactly what this pin prevents. **2026-11-20:** since the retro#901 provider switch this applies only on the legacy provider path (no `JEV_PROVIDER` in env or SSM). A named preset (`typesafe`, `openrouter`, `clef*`) hard-codes its own model in `jev_shadow.PROVIDERS` and ignores `JEV_MODEL`. Prod goes through OpenRouter (`typesafe/jev-1.13` on either path). |

**Served version on every line.** `_ask` reads the `model` field of each response:

- `event=jev_gate … prediction_id=<id> jev_model=<served>` and `event=jev_gate_ab … simp=<…> jev_model=<served>` —
  appended **last**, so existing parsers of the earlier fields are unaffected; empty when pass 1
  got no answer (skip/err).
- `event=jev_shadow` and `event=jev_class` payloads gain a `jev_model` key (`null` when no call
  answered). If responses within one article disagree, the value is the sorted versions joined by `,`.

Per-line rather than once per process because analysis filters on `event=` and reads lines from
several days and restarts; a once-per-process line is lost to log rotation and is not on the line
being analysed. The per-line field costs ~20 bytes.

**Change alert.** `event=jev_model requested=<pin> served=<served> previous=<prior|none>` is
logged once per process when a served version is first seen and again whenever it changes —
`INFO` when served equals the pin, `WARNING` when it does not (the vendor resolved the pin to
something else). `grep 'event=jev_model'` on the Oracul log is the quick check after a deploy or a
vendor announcement.

OpenRouter's `/api/v1/systemone` (`jev_shadow_api_url`) takes the same request body; whether it
accepts a pinned version string, rather than only `jev-latest`, is unverified — check
`event=jev_model` / `status=` after switching endpoints.


## 2026-10-03 — extractor prompt cache on 1-article calls (retro#894, umbrella #849)

retro#564 Fix #1 stopped sending the Bedrock cache block on single-article requests ("a write
nobody reads"), and every news-indexer push is a single-article request — so pushes (~128/day,
~$4.0/day of Haiku) carried no cache point at all; daatan `oracle_call_logs.cacheReadTokens` was 0
for `source='news-indexer'` every day. But the cached prefix (~22.8k tokens: the schema system
message plus `PROMPT_PREFIX`) is identical across every extractor call system-wide, and pushes
arrive close together, so one push can read what the previous call wrote. Cost only — the text
the model sees is byte-identical either way.

| Variable | Default | Meaning |
|---|---|---|
| `extractor_cache_single_article` (`EXTRACTOR_CACHE_SINGLE_ARTICLE`, `pipeline/src/tm/config.py`) | `true` | Send `PROMPT_PREFIX` as the cache-marked block on 1-article extractor calls too. `false` = the retro#564/#876 behaviour (prefix prepended to the prompt uncached). The instructions are sent either way (retro#876). No effect when `enable_prompt_cache` is off or the model is not cache-capable. Rollback is this env var in the oracle-api drop-in / box `.env` plus a restart. |
| `prompt_cache_ttl` (`PROMPT_CACHE_TTL`, `pipeline/src/tm/config.py`) | `""` | TTL of the prompt-cache block (retro#906). `""` = plain `{"type": "ephemeral"}`, Bedrock's 5-minute cache. `1h` = the 1-hour cache: a write costs 2× base input instead of 1.25×, and calls 5–60 min apart read instead of re-writing (~−$1.2/day measured 2026-10-05). litellm forwards it to Claude 4.5+ only; Nova (gatekeeper) is unaffected. Rollback: unset in the oracle-api drop-in plus a restart. **Tried and rolled back:** enabled 2026-10-06 07:17 via the oracle-api drop-in; Haiku prefix writes did not fall (≈1.48M tokens/day before, 1.4–1.66M/day after) while each write cost 2×. Removed 2026-10-09; the default `""` (5-minute cache) is live. Cause unresolved (retro#906): log cache creation/read on every extractor call and confirm `ttl` is actually sent before trying again. |

**Expected:** simulated push hit rate ~58% against a 21.7% break-even → ~$1.2/day; worst case
(no reads) −$0.73/day. **Kill criterion:** 48 h after deploy, if fewer than ~20% of
`source='news-indexer'` rows in daatan `oracle_call_logs` show `cacheReadTokens > 0`, set the
variable to `false`.


## 2026-10-03 — extraction memo (retro#895, umbrella #849)

28% of extractor calls (09-26→10-02) repeated a (url, question) pair already extracted in the
previous 24 h, 36% within the 7-day window — nearly all from the bayesoracle series cron and the
paper bot (retro#620), whose daily re-asks always miss the 1-hour whole-response `forecast_cache`,
plus the `retry_relaxed_search` shadow (retro#621 rung 1), which re-runs the forecast and
re-extracts the primary pass's articles. Nothing below the response cache memoised an extraction.

`extraction_memo_store.py` (diskcache under `data_dir`, the `subject_card_store` /
`settlement_verdict_store` shape) holds the model's **raw** `ExtractionOutput` keyed on
sha256(`EXTRACTOR_SCHEMA_HASH`, model id, the full text the model is sent — `PROMPT_PREFIX` plus the
rendered suffix with article text, question, event description/criteria, deadline, article date
and the short-form / language / conditional tails). Any change to any of those misses; the
prompt-cache split (retro#894) does not change the key. On a hit the Bedrock call is skipped
(`usage={}`, so `token_usage` drops by that call) and **everything after it still runs**: the Jev
shadow/class paths, `flag_claim_stance_sign_conflicts`, the `enforce_*` chain and every audit —
so a post-processing fix applies to memoised extractions immediately. Failed calls are never
stored. The batch lane (`tm/runner.py`) passes no memo and is unchanged.

| Variable | Default | Meaning |
|---|---|---|
| `extraction_memo_enabled` (`EXTRACTION_MEMO_ENABLED`) | `true` | Kill switch; `false` = every call goes to the model, as before. Env line + restart, no deploy. |
| `extraction_memo_ttl_hours` (`EXTRACTION_MEMO_TTL_HOURS`) | `24` | Entry lifetime. Measured saving ~$1.9/day at 24 h, ~$2.5/day at 168 h (7 d). |
| `pool_drop_pre_creation_claims_enabled` (`POOL_DROP_PRE_CREATION_CLAIMS_ENABLED`) | `true` | retro#1070 item 2, option C (Mark 2026-12-18). On: before dedup, `/pool/aggregate` drops every claim whose `event_date` is before `claim_created_at` (`aggregation.claim_event_predates_creation`: a day of 01 is compared by month, 1 January by year, the creation day still counts) and re-reduces the row from the claims left; a row with none left leaves the pool. One `event=pre_creation_claims_dropped` line per pool that lost a claim. `false` = the old behaviour (such a claim cannot settle but votes with its full stance). Env line + restart, no deploy. See "2026-12-18 — a claim about an event before the question no longer votes". |
| `pool_shadow_a_enabled` (`POOL_SHADOW_A_ENABLED`) | `false` | retro#955 / retro#852. On: `_log_jev_gate` also stores pass-1 `max_noul` per `(url, q8)` with the provider that scored it (diskcache, no TTL), and `/pool/aggregate` logs `event=pool_shadow_a q8= n= n_cov= live= a= a_x= scale= n_other=` — the pre-settlement-gate mean beside the mean with Jev's number replacing Nova's relevance on covered rows (`a`: `x²`, `a_x`: `x`). Since retro#1214 only values on the live provider's scale (`scale=`: `jev` or `gemini-decision`) count as covered; rows last scored on another scale keep Nova's relevance and are counted in `n_other`. A line without `scale=` from 2026-12-09 on can mix both scales: leave it out of any comparison. Needs `question` on the request. Log-only, no LLM call. Values accrue only from the moment it is turned on. |
| `pool_shadow_a_path` (`POOL_SHADOW_A_PATH`) | `data_dir/jev_values` | Directory of that store; deleting it drops the history. |
| `pool_digest_shadow_enabled` (`POOL_DIGEST_SHADOW_ENABLED`) | `false` | retro#1201. On: after a `/pool/aggregate` recompute, each model in `pool_digest_shadow_models` is asked for a probability from the claim texts of the newest 110 pool rows (date, outlet, up to two claims per article; no stance numbers), and the answer is appended to the ledger and logged as `event=pool_digest_shadow`. Background and log-only: the response and the published number do not change. At most one reading per question per UTC day; a forecast with no recompute that day gets none. Prompt and digest are the 2026-12-10 backtest's (`digest_shadow.PROMPT_VERSION`). |
| `pool_digest_shadow_models` (`POOL_DIGEST_SHADOW_MODELS`) | empty | Comma-separated litellm model ids. Empty means the lane does nothing even when enabled, so turning it on is a choice of models and spend. |
| `pool_digest_shadow_daily_cap` (`POOL_DIGEST_SHADOW_DAILY_CAP`) | `300` | Most model calls the lane makes in one UTC day across all forecasts (a republish sweep recomputes every open forecast at once). |
| `pool_digest_shadow_timeout_seconds` (`POOL_DIGEST_SHADOW_TIMEOUT_SECONDS`) | `120` | Per-call timeout. |
| `pool_digest_shadow_path` / `pool_digest_shadow_ledger` | `data_dir/pool_digest_shadow`, `data_dir/pool_digest_shadow.jsonl` | The per-day slot store (a diskcache directory) and the ledger: one JSON line per reading with `ts`, `q8`, `prediction_id`, `question`, `model`, `prompt_version`, `pool_mean_pct` (the pooled mean before the settlement pin and the time step), `n_rows`, `n_shown`, `rules_present`, `probability`, `reason`, `usage`, and `error` when the model gave no number. |
| `extraction_memo_path` (`EXTRACTION_MEMO_PATH`) | empty = `data_dir/extraction_memo` | diskcache **directory**; deleting it is the manual invalidation lever. 256 MB LRU bound. |

**Semantics to know.** Haiku at temperature 0 is not fully deterministic (retro#532), so a memo
hit freezes one roll per exact input for the TTL. For the series cron and the paper bot, which
re-ask the same question over the same articles, that is a consistency gain rather than a loss.
**Log:** `event=extract_memo result=hit|miss key=<16 hex> model=…` (`n_preds=` on a hit);
`event=extract_memo_error op=get|put|parse` on a store failure (fail-open). The hit rate is
`grep -c 'result=hit'` over `grep -c 'event=extract_memo '` on the Oracul log.

## 2026-10-06 — each LLM stage owns its model knob (retro#911, PR#912/#913)

Moving the extractor model now moves **only the extractor**. Before retro#911, six API stages
fell back to `extractor_model`, so a model switch silently moved stages nobody had measured on
the new model.

| Variable | Default | Meaning |
|---|---|---|
| `judge_model` (`JUDGE_MODEL`, API) | Haiku 4.5 (on Vertex AI since retro#1102 step 5) | Fallback for the settlement verifier, subject gate, premise verifier, event decomposition, v2 decompose / precursor match and `/llm`. Each stage's own `*_MODEL` still wins. |
| `aggregator_model` (`AGGREGATOR_MODEL`, `tm`) | Haiku 4.5 (on Vertex AI since retro#1102 step 5) | Batch article aggregator (`aggregator.py`), pinned to the ID it used to inherit. |
| `relevance_model` / `query_distill_model` (API) | unset = `GATEKEEPER_MODEL` (Nova Micro) | `/relevance` (news-indexer's judge) and `/forecast`'s search keywords. Any litellm id works, not only `bedrock/*`: `relevance-model-vertex.conf` points `/relevance` at `vertex_ai/gemini-3.5-flash-lite` (retro#1038, live since 2026-10-30). `query-distill-vertex.conf` points the search keywords at the same model (Daatan/platform#69); the batch lane's own `GATEKEEPER_MODEL` moves with `infra/truthmachine.service.d/gatekeeper-vertex-batch.conf`, and `/forecast`'s live gatekeeper with `infra/oracle-api.service.d/gatekeeper-vertex-forecast.conf` since 2026-12-13. The gatekeeper role's registry default is still Nova Micro, so without these drop-ins every gate falls back to it. On 400 prod pairs Nova Micro passed 148 and Gemini 21, and the extra Nova passes were noise. |
| `relevance_flex_enabled` / `relevance_flex_timeout_seconds` (API) | off / 25 s | `/relevance` only, `short_form` requests only (the cosine lane keeps the standard tier), and only with a `vertex_ai/` `relevance_model`: sends the call to Vertex AI Flex PayGo (half the per-token price, same model and prompt, ~7–10 s instead of ~1 s) with the two `X-Vertex-AI-LLM-*` request headers. Any failure of the Flex attempt, including its own timeout, falls back to one standard call inside `complete_structured`, before the rate-limit backoff. The billed tier is read off the response (`trafficType`): `event=flex_stats` per worker every 10 min or 500 attempts and once at worker shutdown, with per-window counts (sum the lines for a day's totals; the count-only window never closed under gunicorn's `--max-requests 500`, retro#1098), `event=flex_not_honoured` when the headers were ignored. Not a stage, so not on `event=stage_modes`: the startup line `event=relevance_config` carries the flag and timeout. Turned on by `relevance-flex.conf` (retro#1098). |
| `relevance_cache_enabled` / `relevance_cache_ttl_seconds` (API) | off / 3600 s | `/relevance` only, `short_form` requests only, and only with a `vertex_ai/` `relevance_model` (otherwise `cache=ignored`). Each worker creates a Vertex AI explicit context cache (`cachedContents`) holding instructor's MD_JSON system message and `tm.gatekeeper.RELEVANCE_SHORT_FORM_CACHED_TEXT` (prompt **v4-sf2**, ~4,277 tokens, above Vertex's 4,096 minimum), recreated 5 min before its TTL runs out (`tm/vertex_cache.py`). The call then sends only `RELEVANCE_SHORT_FORM_SUFFIX` (+ language hint) with `cached_content=`, straight through litellm, since instructor's system message cannot sit beside a cache. Fallbacks: no cache (create failed, 10-min pause) → the ordinary flag-off request; a failed cached call (rejected handle, unparseable reply, timeout) → the ordinary request on the standard tier; 5 failures in a row → 10-min pause. `/relevance` reports `v4-sf2` or `v3-r1`, whichever prompt answered. Logs: `event=relevance_cache_created`/`_create_failed`/`_call_failed`/`_breaker_open`, `event=relevance_cache_stats` per worker every 10 min or 500 calls and once at shutdown, with per-window counts, and `cache=` on `event=relevance_config`. gunicorn recycles each worker every ~500 requests, so each worker's cache is recreated about every half hour (each create ≈ $0.001; the old one is deleted on shutdown). Turned on by `relevance-cache.conf` (retro#1099). |
| `anchor_match_model` (API) | unset = `judge_model` | v2 playground Polymarket same-question check. |
| `CALIBRATE_EDGES_MODEL` (env, `bayesoracle/calibrate_edges.py`) | Haiku 4.5 | Offline edge calibration. |

`api/tests/test_model_decoupling.py` pins the fallbacks. The full map, including Jev and the
daatan side, is in `docs/EXTRACTOR_MODEL_SURVEY.md` ("Model choices elsewhere").

## 2026-10-13 — extractor model shadow, log-only (retro#921, PR#924)

`extractor_shadow_model` (`EXTRACTOR_SHADOW_MODEL`, default empty = off) runs the same `/forecast`
extraction on a candidate model in a background task (`extractor_shadow.py`,
`extractor_shadow_timeout_seconds` 90). It logs one `event=extractor_shadow` line per article:
prediction count, |stance|, settled, `fact_signal` fill, and the shadow's tokens and latency.
Nothing reaches the response, the pool, the memo or any `enforce_*` step. It was used to measure
Haiku 5.5 on live traffic before the switch below. Its drop-in was deleted after the switch
(PR#983), so it is off in prod. The code stays for the next candidate.

## 2026-12-04 — gatekeeper model shadow, log-only (Daatan/platform#69)

`gatekeeper_shadow_model` (`GATEKEEPER_SHADOW_MODEL`, default empty = off) judges each `/forecast`
article a second time on a candidate model, in a background task (`gatekeeper_shadow.py`,
`gatekeeper_shadow_timeout_seconds` 30). It runs only where the live gate itself made an LLM call:
not on a caller-supplied verdict (`gate_reused`), and not on input `carries_proposition` rejects
without a call. The shadow gets the live call's kwargs verbatim plus `model=`. It also runs when
the live call raised (`live_err=`), because that error drops the article.

One `event=gatekeeper_shadow` line per article: `live_pass`/`shadow_pass` (`none` = no verdict),
`live_rel`/`shadow_rel`, `agree` (a live error counts as a reject), `short_form`, `lang`,
`n_chars`, `h` (text hash), `stored`, shadow tokens, `shadow_ms`, `err`. Join it to
`event=article_fetch` by `url` for the fetch mode. Disagreements are stored with their inputs,
article text included, in a diskcache at `data_dir/gatekeeper_shadow` (gitignored, never
committed by the batch loop), dumped as JSONL with
`python -m forecast_api.gatekeeper_shadow --dump <dir>`. It holds third-party text: delete it
once labelled. Nothing reaches the response, `timings`, `token_usage` or the pool.

Why: Mark kept `/forecast`'s gate on Nova Micro until it is measured on live inputs
(2026-12-04). 55% of them are text no log keeps (caller-supplied text, `t.me` title + snippet,
the title + snippet fallback), so an offline re-fetch could not reproduce them. The drop-in
`infra/oracle-api.service.d/gatekeeper-shadow-vertex.conf` sets Gemini 3.5 Flash-Lite. It is
hand-synced and not installed by deploy; it was installed on the box on 2026-12-04 at 10:21 UTC.
It ran until 2026-12-13 19:12 UTC, when `/forecast`'s live gate moved to the model it shadowed
(`gatekeeper-vertex-forecast.conf`). The drop-in was then removed from the host and is in
`infra/gce_bootstrap.sh`'s `PARKED` list (retro#1234): installed again it would compare the live
model with itself. The code stays, off by default, for the next candidate.

## 2026-10-16 — `quantity` corrected in code, not in the prompt (retro#935, PR#952/#953)

Two `PredictionExtraction` validators in `pipeline/src/tm/models.py` post-process the elicited
`quantity` (shadow field). There was no prompt change: earlier prose edits aimed at comparators
made Nova Lite worse (retro#683 v9b/v9c).

- **Bound verb → `>`.** Rewrites `comparator: "="` to `">"` when the quote has a bound verb
  (topped, breached, crossed, exceeded, surpassed, passed) directly before the extracted number,
  and the verb is not negated ("failed to top"). "hit"/"reached" are left alone. Logs
  `event=quantity_comparator_from_verb`. A/B: Haiku 4.5 60→100%, Nova Lite 41→95% on the
  `quantity_patterns` corpus.
- **No number, no quantity.** Drops `quantity` when the quote has no digit and no spelled-out
  cardinal ("a few billion", "hundreds of"). In those cases both raters had filled it with the
  question's own threshold. Logs `event=quantity_dropped_no_number`.
- **Dated after the article → projection, dropped** (2026-11-13, pattern 3).
  `enforce_quantity_observed_date` in `pipeline/src/tm/extractor.py` runs on both the live
  `/forecast` path and the batch path. It needs the article's date, so it is a step after
  extraction, not a model validator. It drops `quantity` when `as_of` is more than one day after
  the article's date. Example: "UBS sees Brent at $110 at the end of the year" was stored as
  `110 "=" as_of 2026-12-31`. On prod this was 6 of 352 dated quantities in 14 days, and all
  six were projections. The whole field goes, because an undated remainder would read as a
  current level. It fails open on a missing date. Logs `event=quantity_dropped_future_as_of`.

## 2026-12-22 — a quoted betting price sets the stance (retro#1252)

`betting_price` (`{outcome, outcome_is, price}`, extractor prompt v20) is the bookmaker's price a
quote gives, copied as written. The model says what the price pays out on and whether that is the
related event, its opposite or something else. `enforce_betting_price` in
`pipeline/src/tm/extractor.py` does the arithmetic (`tm/betting_odds.py`) on both lanes:

- `related_event`: `stance = 2p - 1`; `its_opposite`: the mirror; `something_else`: no change.
- Reads American (`+270`, and `270+` as Hebrew writes it), fractional (`5/2`) and decimal (`3.70`)
  prices. `p` is the raw implied probability: the bookmaker's margin is not removed.
- Only `stance` moves. `evidence_class`, `claim_strength` and `quantitative_estimate` stay, so a
  bookmaker's figure keeps the weight of ordinary news (whether it should is retro#1246).
- Does nothing on a settled claim, or when the price is unreadable or not in the quote.
- Logs `event=betting_price_stance`, `event=betting_price_ignored`, `event=betting_price_malformed`.
- The field is not on the wire: a stored row shows the corrected stance and the quote.

## 2026-10-19 — extractor on Claude Haiku 5.5 with adaptive thinking (retro#921, PR#965)

`extractor_model` (`tm/config.py`) and the `oracle-api` pin (`extractor-model.conf`) are both
`bedrock/us.anthropic.claude-haiku-5-5`. Haiku 4.5 was the extractor from 2026-09-08.

| Variable | Default | Meaning |
|---|---|---|
| `extractor_thinking` (`EXTRACTOR_THINKING`) | `true` | Haiku 5.x only; Gemini 3.8 Flash, the extractor since retro#1180, gets no thinking param: its level is `extractor_reasoning_effort`. Adaptive thinking on extractor calls. Without it, 5.5 inverted the sign on negated questions: 31% correct on the twin-consistency check, vs 100% with thinking and 76% for 4.5. Costs about 2x completion tokens and +5 s per call, against a ~9x lower list price. No effect on other models. |
| `extractor_reasoning_effort` (`EXTRACTOR_REASONING_EFFORT`) | `low` | Gemini's thinking level for the extractor (retro#1180), sent as litellm `reasoning_effort` to `gemini` ids only; empty sends nothing, i.e. the model default. `low` keeps live `/forecast` inside its 35 s per-article cap (`per_article_timeout_seconds`; an article over it is dropped) and daatan's 19 s interactive wait: on the #909 fixture 3.8 Flash ran p50 15 s / p90 25 s with 4.2% of calls over 35 s at the model default, and p50 5.1 s / p90 7.4 s with 0.1% over 35 s at `low` (Haiku 5.5: 8.5 / 11.8 s, 0%). `low` passed the same gate (0 regressions, 0 profile failures) and the negation-twin check (14/14); it wrote no reasoning tokens on 99% of calls. Not part of the extraction memo key: changing it does not re-extract cached articles. |
| `extractor_max_tokens` (`EXTRACTOR_MAX_TOKENS`) | `32000` | Output cap, thinking included. 32000 since the move to Gemini 3.8 Flash (retro#1180): at the model default thinking level its median is ~2.2k completion tokens, but 18 of 700 gate calls wrote 8k+ (up to 22.8k), which the old 8000 cap would truncate into a failed extraction; at `low` (the default) the most was 1.2k. Was 8000 for Haiku 5.5 with thinking (~2.7k per article). The default is the `extractor` role's `max_tokens` in `pipeline/models.yaml` (retro#1102); the env still wins. |

`tm.llm` omits `temperature` for models that reject it (retro#916/#922). Since retro#1102 step
4b it reads the rule per model id from `pipeline/models.yaml` `models:` (`temperature: ignore`),
and uses its own name lists only for an id with no entry. For other callers on a
Haiku 5.x model it sends `thinking: disabled`, so a small `max_tokens` is not eaten by a
thinking block. Rollback to 4.5 is one line in `extractor-model.conf` (see its header) plus the
config default; thinking is ignored for 4.5. The CloudWatch extractor alarms
(`terraform/monitoring.tf`) are keyed on `extractor_model_id`, which names Haiku 5.5 since retro#1010
(applied 2026-10-21, retro#1008). Since 2026-12-03 the live extractor is set by
`vertex-claude-extractor.conf`, which wins over `extractor-model.conf` (see the 2026-12-03 entry below).

## 2026-12-07 — no extractor cache-write coordinator (retro#1178)

The retro#564 coordinator made every extractor call in a multi-article `/forecast` wait for the
first one to finish, and the wait counted against that article's `per_article_timeout_seconds`.
A waiting article timed out about 8.5% of the time, and daatan stamps those `oracle_omitted`.
Off by default now; the variable is the rollback.

| Variable | Default | Meaning |
|---|---|---|
| `extractor_cache_coordinator` (`EXTRACTOR_CACHE_COORDINATOR`, `api/src/forecast_api/config.py`) | `false` | `true` restores the retro#564 behaviour: in a multi-article request the first extractor call writes the prompt cache while the others wait, inside their own per-article timeouts. `false`: every article's extraction starts at once and usually reads the cache the previous request left. No effect on single-article requests. Rollback is this env var in an oracle-api drop-in plus a restart. |

## 2026-12-03 — Claude on Vertex AI, by config only (Daatan/platform#69)

Part of the move off AWS. Any Claude role can run on Vertex AI instead of Bedrock by changing its
model id to a `vertex_ai/claude-*` id; the drop-ins `vertex-claude-{extractor,judge,sonnet}.conf`
do that per role (`docs/ORACLE_DEPLOY.md`). Nothing changes until one is installed: both new
settings default to empty, and no default model id moved.

| Variable | Default | Meaning |
|---|---|---|
| `claude_vertex_location` (`CLAUDE_VERTEX_LOCATION`, `tm`) | empty | Vertex AI location for `vertex_ai/claude-*` calls only, sent as litellm's per-call `vertex_location`. Empty adds nothing, so litellm falls back to the process-wide `VERTEXAI_LOCATION`, which `relevance-model-vertex.conf` sets to `global` for `/relevance`'s Gemini. A separate knob so a regional Claude endpoint cannot move Gemini 3.5 Flash-Lite, which is served from `global` only. |
| `request_model_article_timeout_seconds` (`REQUEST_MODEL_ARTICLE_TIMEOUT_SECONDS`, API) | unset (= `per_article_timeout_seconds`, 35) | The per-article ceiling for a `/forecast` request that carries a body `model`. The only such caller is daatan's evidence second opinion (Daatan/daatan#2542): its stronger model lost 5 of 10 articles to the 35 s ceiling on the first Gemini 3.1 Pro run. Requests without a body `model` are not affected. Keep it under `forecast_timeout_seconds` (90); the caller's own timeout has to be longer. Set to 75 by `vertex-claude-sonnet.conf`. |
| `request_model_map` (`REQUEST_MODEL_MAP`, API, `core` group) | `{}` | JSON object, exact-match: rewrites a caller's request-body `model` on `/forecast` and `/llm` before anything uses it, so the extractor, premise verifier, event decomposition, subject card, response-cache key, provenance and `/llm`'s reported `model` all see the mapped id. Logs `event=request_model_mapped route=… from=… to=…`. For daatan's evidence second opinion, which sends `bedrock/us.anthropic.claude-sonnet-5-5`: moving it needs no daatan release. |
| `request_model_allowlist_refuse` (`REQUEST_MODEL_ALLOWLIST_REFUSE`, API, `core` group) | `false` | A request-body model (`model` on `/forecast` and `/llm`, `decompose_model` on `/v2/forecast`) must be one the service is configured to run: a `pipeline/models.yaml` role, the value of a `*_model` / `*_models` setting, or either side of `REQUEST_MODEL_MAP`. A spend-capped key (`max_articles`) may not name one at all. Off: only `event=request_model_refused … refusing=False` is logged. On: 400 "Model not allowed". To turn on, first read those lines for a while, then add `REQUEST_MODEL_ALLOWLIST_REFUSE=true` to the API's env and restart. To allow one more id that nothing is configured to run, map it to itself in `REQUEST_MODEL_MAP`. |

What carries over unchanged, checked against litellm 1.110.2 (no bump needed): the Vertex Claude ids
are in litellm's cost map; `temperature` is still omitted for Haiku 5.x / Sonnet 5.x and still `0`
for Haiku 4.5; `thinking: disabled` is still sent to Haiku 5.x callers that do not opt in, and
the extractor's adaptive thinking still works; instructor's `MD_JSON` parse reads replies that
carry a thinking block. Prompt caching needed one change: `llm.py`'s cache allowlist gained
`vertex_ai/claude-` (`docs/PROMPT_CACHING.md`). `api/tests/test_model_request_goldens.py` pins the
three Vertex ids' requests next to their Bedrock twins.

**Caches keyed on the model id re-fill once per switched role:** the extraction memo and the
response cache. The three judge-keyed stores (subject card, event decomposition, settlement
verdict) would too, and the last one matters: without an alias, switching the judge would
re-decide every cached settlement verdict on that forecast's next recompute. So
`api/src/forecast_api/cache_model_id.py` maps the Vertex id of Haiku 4.5 to the Bedrock one in
those three stores' keys, and the judge switch (applied 2026-12-03 23:46 UTC) keeps their cached
entries instead of re-deciding them (`docs/ORACLE_DEPLOY.md`; the judge drop-in's header).

**Alarms:** the CloudWatch extractor alarms (`terraform/monitoring.tf`) read `AWS/Bedrock`
metrics, so they see no traffic once the extractor runs on Vertex AI.
