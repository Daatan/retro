# Project Overview: Daatan

**Daatan** is a suite of tools designed to bring objective, mathematical measurement to public predictions — turning the unaccountable world of expert opinion into a scored, ranked, and queryable dataset.

---

### The Problem: Israeli Media Has Never Been Held to Account

For decades, Israeli journalists, analysts, and commentators have shaped public understanding of some of the most consequential events in the region — elections, wars, diplomatic breakthroughs, economic shocks. Yet there is no mechanism to track whether they were right.

A columnist who confidently predicted the judicial reform would collapse, a security correspondent who dismissed the Hamas threat as managed, a financial analyst who called the Moody's downgrade "alarmist" — none of them are ever scored. Their reach and reputation are determined by their platform, not their track record.

This is not only a problem of explicit predictions. Much of the signal is hidden: in the framing of a headline, the certainty of a source quoted, the sentiment underneath a neutral-sounding analysis. **Daatan extracts and scores all of it** — not just clear forecasts, but implied direction, vague sentiment, and the story being told between the lines.

---

### The Daatan Suite

Daatan addresses this problem through three interconnected products:

**Daatan News** — A news portal covering Israeli and regional media. Readers don't just consume news: they engage with it by joining forecasts, staking positions, or flagging claims as wrong. This gamification layer passively generates reputation data — every interaction is a signal about source credibility, by topic, by domain, over time.

**Daatan Forecast** — An active prediction market where users, analysts, and bots make explicit forward-looking claims and stake reputation on them. Forecasts are resolved against real-world outcomes, building verifiable track records.

**Retro Analysis (בדיעבד)** — The retroactive audit engine. Rather than waiting for sources to opt in, Retro processes the public trail of what media *already* published — and scores it. It bypasses the cold-start problem entirely: reputation scores are generated from history, not from future participation.

---

### The Engine: The Factum Atlas

Retro Analysis is built around **The Factum Atlas**, a definitive map of historical reality against which all media claims are measured. It cross-references major events against media outlets, journalists, and think tanks.

For every article in scope, a multi-stage LLM pipeline elicits a forensic prediction vector:

- **Stance** — directional outlook on the event (-1.0 bearish → +1.0 bullish)
- **Certainty** — how linguistically confident the author is
- **Sentiment** — the emotional charge beneath the words
- **Specificity** — how falsifiable and concrete the claim is
- **Contrarianism** — how far the prediction deviates from the consensus of peers at the same moment in time
- ...and more proprietary dimensions

Each prediction is matched to a seed event, scored against historical ground truth, and used to update the source's **Brier Score** (calibration accuracy) and **ELO rating** (relative rank). *Status: this backtest scorer (`tm.scorer`) last ran on 2026-03-28 and covered 5 Israeli outlets. Public per-source Brier scores now come from resolved Daatan forecasts (daatan.com/leaderboard/sources).*

The resulting dataset — thousands of scored predictions, ranked sources, and verified outcomes — becomes the training corpus for **The TruthMachine**.

### Outcome-Supervised Narrative Calibration (OSNC)

Because we mathematically understand how past language correlates with actual outcomes, The TruthMachine can read a cluster of articles published today and ask: *given who is saying what, and how accurate they have historically been, what is the probability this event occurs?*

This methodology, **Outcome-Supervised Narrative Calibration (OSNC)**, allows the TruthMachine to identify the specific "linguistic signatures" of accuracy.

Output examples:
- `"Chances Netanyahu survives no-confidence vote: 0.83"`
- `"Probability of IDF ground operation in Lebanon within 30 days: 0.61"`
- `"Likelihood of Moody's second downgrade by Q2: 0.44"`

This shifts Daatan from a media-auditing tool into a forward-looking intelligence product. Primary clients:

- **Quantitative funds & traders** — API access to high-signal alternative data on Israeli and regional events
- **Prediction market participants** — data-driven edge for Polymarket and similar platforms
- **Corporate & government risk desks** — calibrated probability estimates for geopolitical and economic planning

The TruthMachine inference layer is exposed as the **Oracle API** (`oracle.daatan.com`) — a FastAPI microservice that accepts a binary question and returns a probability aggregated from a pool of news evidence. The aggregation has a per-source credibility multiplier, but today it is close to neutral. On 2026-11-14, 86% of source weights in live forecast snapshots were exactly 1.0, and the rest were at most 1.054 (why: see `api/src/forecast_api/leaderboard.py` and `docs/ORACLE_VARIABLES.md`). Calibration against an external crowd was measured on Manifold up to a pre-registered checkpoint at 150 scored markets (retro#918); see [`manifold_paper/README.md`](manifold_paper/README.md). See [`docs/ORACLE_API.md`](docs/ORACLE_API.md) and the [live test console](https://daatan.github.io/retro/oracle-test.html).

---

### The Vision

Daatan's goal is to create a definitive reliability layer for the information ecosystem — starting with Israel. By objectively measuring who was right, who was wrong, and who saw it coming when no one else did, we surface hidden analytical talent, penalize confident noise, and provide the most honest probabilities available for the region's most consequential events.

---

## Appendix A: LLM & NLP Pipeline

**Hybrid architecture:** High-volume filtering uses a fast model: Gemini 3.5 Flash-Lite on Vertex AI for the batch gatekeeper, `/relevance` and, since 2026-12-13, the live `/forecast` gate (Nova Micro on AWS Bedrock before). Nuanced forensic elicitation uses Gemini 3.8 Flash at thinking level `low` on Vertex AI for both the batch pipeline and the live Oracul API since 2026-12-13 (retro#1180); Claude Haiku 5.5 with adaptive thinking before that (from 2026-10-19, retro#921; on Vertex AI from 2026-12-03, Daatan/platform#69), and Haiku 4.5 before that. The two lanes were converged on 2026-09-08 (retro#778). Batch previously ran the cheaper Nova Lite, until measured call volume showed the cost gap between the two lanes was negligible. Heavy models are called only when necessary.

**Multilingual elicitation:** The pipeline natively processes Hebrew and English, capturing signals in Israeli media before they surface in international coverage.

**Scope:** Every article that passes the prediction filter is processed — not just op-eds with explicit forecasts, but news analysis, commentary, sourced claims, and any text that implies a directional view on a future outcome.

---

## Appendix B: The Mathematics of Truth

**Brier Score** — measures calibration: how close the elicited probability was to the actual binary outcome. Lower is better.

**ELO Rating** — zero-sum relative ranking: sources that correctly predict events their peers got wrong absorb significant rating gains, instantly surfacing hidden analytical alpha regardless of platform size or brand recognition.

---

## Appendix C: Infrastructure

**Compute:** Google Cloud VM `oracul` (e2-small, project `daatan`, `europe-west3-a`) since 2026-12-05 (Daatan/platform#72), reached over IAP with OS Login. Before that an AWS EC2 t4g.small (Graviton, ARM) in `eu-central-1` (Frankfurt), reached via AWS SSM only. That box was destroyed on 2026-12-13 (Daatan/platform#76).

**Storage (MVP):** Filesystem JSON — one file per event/source pair (~900 atlas entries). Migrates to PostgreSQL + pgvector as data volume and API demand grows.

**Orchestration:** `truthmachine.service` (batch pipeline loop) + `oracle-api.service` (FastAPI forecast API at `oracle.daatan.com`).

**LLM:** moving off AWS Bedrock (Daatan/platform#69: every Claude role on Vertex AI since 2026-12-03) and to Google models (Daatan/platform#112, since 2026-12-13).
- The gatekeeper: Gemini 3.5 Flash-Lite on Vertex AI for the batch pipeline (since 2026-12-04), `/relevance`, and the live `/forecast` gate (since 2026-12-13; Nova Micro on Bedrock before, and still the registry default).
- Gemini 3.8 Flash at thinking level `low` is the extractor for the batch pipeline and the live Oracul API since 2026-12-13 (retro#1180). Before that it was Claude Haiku 5.5 with adaptive thinking (shared since retro#921, 2026-10-19), and Haiku 4.5, shared since 2026-09-08.
- The batch aggregator and the API's judge stages have their own settings (retro#911) and stay on Haiku 4.5, except the settlement and premise verifiers, which run Gemini 3.8 Flash since 2026-12-14 (retro#1225).
- See `docs/PROMPT_CACHING.md` and `docs/EXTRACTOR_MODEL_SURVEY.md`. The live Oracul API additionally calls Jev (TypeSafe System One, not Bedrock) for shadow/gate/`evidence_class` stages — see `CLAUDE.md`.

**Live pages:**
- Factum Atlas: https://daatan.github.io/retro/
- Oracul Test Console: https://daatan.github.io/retro/oracle-test.html
- Oracul MCP Test Console: https://daatan.github.io/retro/oracle-mcp-test.html
- Oracle 2.0 Playground (v2 query path, paste your own key): https://daatan.github.io/retro/oracle-v2-test.html
- Retro case studies (see `studies/README.md`): https://daatan.github.io/retro/studies/
- BayesOracle — Israeli Politics DAG (what-if slider): https://daatan.github.io/retro/bayesoracle/graph.html
- BayesOracle — PM × Bayes Divergence: https://daatan.github.io/retro/bayesoracle/pm_analysis/index.html
