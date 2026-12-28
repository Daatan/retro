# Oracul variables — reference

One entry per setting and elicited field that exists in the code. Checked against the code on 2026-12-26.

The dated audit, decision and measurement record that used to live here is in
[`ORACLE_VARIABLES_HISTORY.md`](./ORACLE_VARIABLES_HISTORY.md). Section numbers cited in code comments (§2.1, §5, §9, …) refer to that file.

**Defaults are code defaults.** A server can differ: its `.env`, systemd drop-ins (`infra/*.service.d/`) and shell environment
override them. Nothing here states what a server runs; read the `event=model_config` and `event=stage_modes` startup log lines,
or the box's configuration.

How settings load: both `ApiSettings` and the pipeline's `Settings` are pydantic-settings classes (env var = field name in upper case, also read
from `.env`, unknown names ignored). "Read at" paths: `api:` = `api/src/forecast_api/`, `tm:` = `pipeline/src/tm/`; one line per file, `…` = more.
"Def. :N" is the line in the class's own `config.py`. A row with `—` under "Read at" has no reader.

A new setting or elicited field gets a row here in the same PR (`CLAUDE.md`).

## 1. Oracle API settings (`api/src/forecast_api/config.py`)

### Service and auth

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `ORACLE_API_KEY` | required | Primary API key (client name `default`). Required: startup fails without it. | `api:auth.py:71`, … (def. :12) |
| `ORACLE_API_KEYS` | `""` | JSON map of extra named keys with per-key limits (`max_articles`). Malformed JSON: named keys get 401, the primary key works. | `api:auth.py:71`, … (def. :20) |
| `HOST` | `"127.0.0.1"` | Declared only; nothing in the app reads it (the bind address is set where the server is started). | — (def. :139) |
| `PORT` | `8001` | Only printed in the startup log line. | `api:main.py:86` (def. :140) |
| `MAX_ARTICLES` | `10` | Default article count of a `/forecast` run and the ceiling a key starts from. | `api:forecaster.py:2862`, `api:main.py:666`, `api:mcp_server.py:118`, … (def. :138) |
| `FORECAST_TIMEOUT_SECONDS` | `90` | Wall-clock ceiling of one `/forecast` run; on expiry a placeholder is returned. | `api:forecaster.py:2942`, … (def. :148) |
| `PER_ARTICLE_TIMEOUT_SECONDS` | `35` | Ceiling for the gatekeeper + extractor work on one article; a straggler is dropped. | `api:forecaster.py:2828` (def. :159) |
| `REQUEST_MODEL_ARTICLE_TIMEOUT_SECONDS` | `None` | Per-article ceiling for a request that carries a body `model`; unset = the one above. | `api:forecaster.py:2825` (def. :166) |
| `EXTRACTOR_CACHE_COORDINATOR` | `False` | On: articles of one request wait for the first extractor call to write the prompt cache (retro#564). Off since retro#1178. | `api:forecaster.py:1986` (def. :176) |
| `MAX_ARTICLE_CHARS` | `4000` | Article body is cut to this length before the LLM calls. | `api:forecaster.py:3300` (def. :181) |
| `DEGRADED_FETCH_DOMAINS` | `"aa.com.tr,reuters.com,nytimes.com,bloomberg.com,lemonde.fr,msn.com,thehill.com,israelnationalnews.com,middleeasteye.net,phys.org,aljazeera.net"` | Comma-separated hosts whose live re-fetch usually fails; news-indexer's archived text is asked first. | `api:forecaster.py:1762`, … (def. :196) |
| `REQUEST_MODEL_MAP` | `{}` | JSON map rewriting a caller's request-body `model` before anything uses it. Empty = untouched. | `api:forecaster.py:2845`, `api:model_allowlist.py:41` (def. :755) |
| `REQUEST_MODEL_ALLOWLIST_REFUSE` | `False` | On: 400 for a request-body model the service is not configured to run. Off: log only. | `api:model_allowlist.py:67` (def. :759) |

### Caches and data files

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `DATA_DIR` | `/home/ubuntu/truthmachine/data` | Root of the service's on-disk state; every empty `*_path` below resolves under it. | `api:forecaster.py:2198`, `api:main.py:485`, `api:v2_playground.py:76`, … (def. :22) |
| `LEADERBOARD_PATH` | `""` (empty) | Vault leaderboard JSON; empty = `data_dir/leaderboard.json`. | `api:main.py:84` (def. :23) |
| `LEADERBOARD_REFRESH_SECONDS` | `86400` | How often the leaderboard is re-read. | `api:main.py:157` (def. :24) |
| `CACHE_TTL_SECONDS` | `3600` | Forecast-response cache TTL; 0 disables it. | `api:cache.py:236` (def. :1146) |
| `CACHE_DIR` | `"/tmp/oracle-forecast-cache"` | diskcache directory of the response cache, shared by the workers. | `api:cache.py:18`, … (def. :1151) |
| `CACHE_SIZE_LIMIT_MB` | `128` | Size bound of that cache (LRU). | `api:cache.py:238` (def. :1152) |
| `SEARCH_CACHE_TTL_SECONDS` | `14400` | Search-result cache TTL; 0 disables it. | `api:cache.py:246` (def. :1157) |
| `SEARCH_CACHE_MAX_ENTRIES` | `256` | Entry bound of the search cache. | `api:cache.py:247` (def. :1158) |
| `EXTRACTION_MEMO_ENABLED` | `True` | Reuse the extractor's raw output for an identical (prompt, input, model, schema) call within the TTL. | `api:forecaster.py:2205` (def. :943) |
| `EXTRACTION_MEMO_TTL_HOURS` | `24.0` | Lifetime of a memo entry. | `api:forecaster.py:2209` (def. :944) |
| `EXTRACTION_MEMO_PATH` | `""` (empty) | Memo directory; empty = `data_dir/extraction_memo`. | `api:forecaster.py:2208` (def. :945) |
| `POLYMARKET_PAPER_LEDGER_DIR` | `""` (empty) | Ledger of the Polymarket paper bot, served at `GET /pm/paper`; empty = `data_dir/polymarket_paper`. | `api:main.py:724`, `api:pm_paper.py:4` (def. :51) |
| `MANIFOLD_PAPER_LEDGER_DIR` | `""` (empty) | Same for the Manifold paper bot, `GET /manifold/paper`; empty = `data_dir/manifold_paper`. | `api:main.py:745`, `api:manifold_paper.py:4` (def. :54) |

### Resolution feedback and source credibility

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `RESOLUTION_FEEDBACK_PATH` | `""` (empty) | Append-only JSONL of resolved forecasts pushed by daatan (`POST /leaderboard/ingest`); empty = `data_dir/resolution_feedback.jsonl`. | `api:forecaster.py:283`, `api:main.py:160`, … (def. :29) |
| `RESOLUTION_LEADERBOARD_PATH` | `""` (empty) | Per-source board replayed from that file; empty = `data_dir/resolution_leaderboard.json`. | `api:main.py:159`, … (def. :33) |
| `RESOLUTION_AUTHOR_LEADERBOARD_PATH` | `""` (empty) | Per-(author, outlet) board; empty = `data_dir/resolution_author_leaderboard.json`. | `api:main.py:379`, … (def. :37) |
| `RESOLUTION_TAGS_PATH` | `""` (empty) | prediction_id to topic slugs; empty = `data_dir/resolution_tags.json`. | `api:main.py:337`, … (def. :40) |
| `SETTLEMENT_PIN_LEDGER_PATH` | `""` (empty) | JSONL of settlement-pin snapshots beside their resolved outcomes; empty = `data_dir/settlement_pin_ledger.jsonl`. | `api:main.py:335`, … (def. :47) |
| `RESOLUTION_SHADOW_CREDIBILITY_ENABLED` | `False` | On: source credibility comes from the resolution board (shrunk Brier), not the vault leaderboard. A committed drop-in (`infra/oracle-api.service.d/resolution-shadow-credibility.conf`) sets it on. | `api:leaderboard.py:8`, `api:main.py:158`, … (def. :76) |
| `RESOLUTION_SHADOW_MIN_GLOBAL_PREDICTIONS` | `15` | Scoreable resolutions needed before any board score is trusted; below it every source is 1.0. | `api:leaderboard.py:125`, `api:resolution_scorer.py:78`, … (def. :89) |
| `RESOLUTION_SHADOW_BRIER_PRIOR_N` | `10.0` | Shrinkage toward Brier 0.25, in pseudo-resolutions. | `api:leaderboard.py:184`, … (def. :103) |
| `RESOLUTION_SHADOW_BRIER_SLOPE` | `2.0` | Slope from Brier distance to weight. | `api:leaderboard.py:199` (def. :107) |
| `RESOLUTION_SHADOW_WEIGHT_MIN` | `0.25` | Lower clamp of the resulting weight. | `api:leaderboard.py:200` (def. :110) |
| `RESOLUTION_SHADOW_WEIGHT_MAX` | `2.0` | Upper clamp of the resulting weight. | `api:leaderboard.py:201` (def. :111) |

### Aggregation: pooling, evidence, dependence

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `RECENCY_HALF_LIFE_DAYS` | `7.0` | Half-life of the exponential recency weight. | `api:forecaster.py:4016`, `api:outlier_scan.py:100`, … (def. :210) |
| `RECENCY_FLOOR` | `0.02` | Smallest recency weight. | `api:forecaster.py:4016`, `api:outlier_scan.py:101` (def. :212) |
| `LOGIT_CLAMP` | `0.01` | Probability clamp before log-odds. | `api:forecaster.py:1053` (def. :215) |
| `RELEVANCE_WEIGHT_FLOOR` | `0.05` | If the summed relevance mass is below this, the answer is `insufficient_data` (`all_articles_off_topic`). | `api:forecaster.py:1047`, `api:outlier_scan.py:102` (def. :223) |
| `FORECAST_RELEVANCE_BAR` | `0.0` | Minimum per-article relevance on `/forecast`; 0 = no bar. | `api:forecaster.py:2423`, … (def. :247) |
| `EVIDENCE_CLASS_WEIGHT` | `{'cited_probability': 4.0, 'reported_fact': 1.0, 'cited_share': 1.5, 'reporting': 0.6, 'opinion': 0.25}` | Weight by `evidence_class` (JSON map). | `api:forecaster.py:3417`, `api:claims_replay.py:106`, … (def. :432) |
| `EVIDENCE_CLASS_WEIGHT_DEFAULT` | `0.6` | Weight of a class missing from the map. | `api:forecaster.py:3418`, `api:claims_replay.py:107`, … (def. :447) |
| `EVIDENCE_CLASS_WEIGHT_UNCLASSIFIED_CAP` | `0.25` | Ceiling on the certainty fallback for a claim with no class. | `api:forecaster.py:3419`, `api:claims_replay.py:108`, `api:outlier_scan.py:106`, … (def. :458) |
| `DECISIVENESS_FLOOR` | `0.5` | Evidence mass below which the interval is widened. | `api:forecaster.py:1048`, `api:outlier_scan.py:103` (def. :495) |
| `THIN_EVIDENCE_CI_INFLATION` | `0.45` | Largest half-width added for a thin pool; 0 disables. | `api:forecaster.py:1049` (def. :503) |
| `DEFER_ON_THIN_EVIDENCE` | `False` | On: a thin pool returns `insufficient_data` instead of a wide interval. | `api:forecaster.py:1050` (def. :507) |
| `POOL_DISPERSION_FLOOR` | `0.05` | Minimum between-source standard deviation (probability scale) behind the published interval; 0 disables. | `api:forecaster.py:1054`, `api:outlier_scan.py:99` (def. :549) |
| `EVIDENCE_WINDOW_LOOKBACK_DAYS` | `30` | Rows dated before `claim_created_at` minus this (or after the deadline) leave the estimate on non-scheduled questions; negative disables. | `api:forecaster.py:1080`, … (def. :619) |
| `POOL_DROP_PRE_CREATION_CLAIMS_ENABLED` | `True` | `/pool/aggregate` drops claims about events dated before the question was created. | `api:forecaster.py:4157` (def. :954) |
| `SYNDICATION_TITLE_SIMILARITY` | `0.8` | Title-token Jaccard above which two results are one re-hosted story; 0 disables. | `api:forecaster.py:3201`, … (def. :484) |
| `CLUSTER_DOWNWEIGHT_EXPONENT` | `0.0` | Discount for a cluster of near-duplicate texts (k rows weigh k^(1-x)); 0 = no discount. | `api:forecaster.py:920`, `api:outlier_scan.py:104`, … (def. :284) |
| `CLUSTER_JACCARD_THRESHOLD` | `0.4` | Shingle overlap that makes two rows one story. | `api:forecaster.py:905`, … (def. :285) |
| `CLUSTER_SHINGLE_SIZE` | `3` | Shingle length for that overlap. | `api:forecaster.py:906` (def. :286) |
| `MAX_SOURCE_SHARE` | `1.0` | Cap on one source's share of pool weight; 1.0 = off. | `api:forecaster.py:1075`, `api:outlier_scan.py:105` (def. :321) |
| `HARMONIC_SOURCE_DISCOUNT` | `False` | Discount a source's i-th newest row by 1/i. | `api:forecaster.py:1076` (def. :333) |
| `EVENT_KEY_DEPENDENCE_COLLAPSE` | `True` | Rows sharing an `event_key` carry one row's weight. | `api:forecaster.py:1071` (def. :363) |
| `SOURCE_LINEAGE_STRATUM_BALANCE` | `False` | Balance weight across outlet strata (`data/source_strata.json`). | `api:forecaster.py:1079` (def. :395) |
| `MIN_STRATUM_SHARE` | `0.0` | Strata below this share are merged into "other". | `api:forecaster.py:1078` (def. :394) |
| `CONDITIONAL_ATTENUATION_ENABLED` | `True` | Compute and log the attenuated vote of conditional claims. | `api:forecaster.py:3420`, … (def. :478) |
| `CONDITIONAL_ATTENUATION_ENFORCE` | `False` | Put that attenuated value into the live vote. | `api:forecaster.py:3421`, … (def. :479) |
| `CONFUSION_FLAG_CLAIM_STRENGTH_MIN` | `0.8` | Bar used by rule 1 of the log-only confusion flags. | `api:forecaster.py:3631`, … (def. :299) |
| `REUSE_SUPPLIED_RELEVANCE` | `True` | Reuse a caller's gatekeeper verdict instead of judging again. | `api:forecaster.py:2342` (def. :405) |
| `RELEVANCE_REUSE_ALLOWED_CLIENTS` | `"default"` | Comma-separated API-key client names whose supplied verdict may be reused. | `api:forecaster.py:2063` (def. :417) |
| `HAZARD_SHADOW_ENABLED` | `False` | Compute a log-only re-drift of the pooled mean toward a base rate. | `api:forecaster.py:280` (def. :124) |
| `HAZARD_SHADOW_PRIOR_P` | `0.15` | Base rate it drifts to, before shrinkage. | `api:forecaster.py:285` (def. :129) |
| `HAZARD_SHADOW_PRIOR_N` | `10.0` | Shrinkage toward that prior, in pseudo-resolutions. | `api:forecaster.py:286` (def. :132) |
| `HAZARD_SHADOW_HALF_LIFE_FRACTION` | `0.5` | Fraction of the claim window at which half the excess is gone. | `api:forecaster.py:1063` (def. :136) |
| `POOL_SHADOW_A_ENABLED` | `False` | Log what the pool mean would be with Jev's `max_noul` as relevance. | `api:forecaster.py:2094`, … (def. :963) |
| `POOL_SHADOW_A_PATH` | `""` (empty) | Store for those values; empty = `data_dir/jev_values`. | `api:forecaster.py:2095`, … (def. :964) |
| `POOL_DIGEST_SHADOW_ENABLED` | `False` | After a recompute, ask other models for a probability from claim texts; log only. | `api:forecaster.py:4311` (def. :973) |
| `POOL_DIGEST_SHADOW_MODELS` | `""` | Comma-separated model ids for it; empty = nothing runs. | `api:digest_shadow.py:165` (def. :974) |
| `POOL_DIGEST_SHADOW_DAILY_CAP` | `300` | Model calls per day, all questions together. | `api:digest_shadow.py:174` (def. :975) |
| `POOL_DIGEST_SHADOW_TIMEOUT_SECONDS` | `120` | Timeout of one such call. | `api:digest_shadow.py:183` (def. :976) |
| `POOL_DIGEST_SHADOW_PATH` | `""` (empty) | Slot store; empty = `data_dir/pool_digest_shadow`. | `api:digest_shadow.py:171` (def. :977) |
| `POOL_DIGEST_SHADOW_LEDGER` | `""` (empty) | Answer ledger; empty = `data_dir/pool_digest_shadow.jsonl`. | `api:digest_shadow.py:182` (def. :978) |

### Settlement

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `SETTLEMENT_MIN_SOURCES` | `2` | Independent sources needed to pin the estimate; 0 disables the pin. | `api:forecaster.py:1051`, `api:outlier_scan.py:96`, … (def. :559) |
| `SETTLEMENT_STANCE` | `0.94` | Stance of a pinned estimate. | `api:forecaster.py:1052`, `api:outlier_scan.py:94`, … (def. :562) |
| `SETTLEMENT_MIN_CLAIM_STANCE` | `0.9` | A claim counts toward the pin only at or above this \|stance\|. | `api:forecaster.py:782`, `api:claims_replay.py:104`, … (def. :569) |
| `SETTLEMENT_MIN_CLAIM_CERTAINTY` | `0.9` | And at or above this certainty. | `api:forecaster.py:783`, `api:claims_replay.py:105`, … (def. :570) |
| `SETTLEMENT_REVALIDATE` | `True` | Re-check every settlement vote's date against the claim window at aggregation; opposing valid votes suppress the pin. | `api:forecaster.py:1064`, `api:outlier_scan.py:97`, … (def. :581) |
| `SETTLEMENT_POST_DEADLINE_GRACE_DAYS` | `14` | How long after a closed window a dated non-occurrence vote still counts. | `api:forecaster.py:1065`, `api:outlier_scan.py:536`, … (def. :591) |
| `SETTLEMENT_EVENT_AGREEMENT_DAYS` | `3` | Votes must date the event within this many days of each other; negative disables. | `api:forecaster.py:1066`, `api:outlier_scan.py:98` (def. :604) |
| `SETTLEMENT_QUALITY_FLOOR` | `0.2` | Minimum combined weight of the winning votes; 0 disables. | `api:forecaster.py:1067`, `api:outlier_scan.py:95`, … (def. :664) |
| `SETTLEMENT_SEMANTIC_GATES_ENABLED` | `True` | Run the deterministic gates and log them. | `api:forecaster.py:1161` (def. :719) |
| `SETTLEMENT_SEMANTIC_GATES` | `"point_in_time,occurrence_consistency,facet_missing"` | Comma-separated gate names. | `api:forecaster.py:1165`, … (def. :720) |
| `SETTLEMENT_SEMANTIC_GATES_FALLBACK_ENFORCE` | `False` | Let the gates decide when every verifier sample errored. | `api:forecaster.py:1692` (def. :735) |
| `SETTLEMENT_VERIFIER_ENABLED` | `True` | One LLM check, before a pin publishes, that the settling facts are the claim's own outcome. | `api:forecaster.py:1652` (def. :796) |
| `SETTLEMENT_VERIFIER_ENFORCE` | `True` | Let a "no" suppress the pin (the rows stay as ordinary evidence). | `api:forecaster.py:1707`, … (def. :797) |
| `SETTLEMENT_VERIFIER_MODEL` | `None` | Model of that check; unset = `judge_model`. | `api:forecaster.py:1454`, … (def. :803) |
| `SETTLEMENT_VERIFIER_TIMEOUT_SECONDS` | `12` (role `settlement_verifier`) | Its call timeout. | `api:forecaster.py:1265`, … (def. :800) |
| `SETTLEMENT_VERIFIER_MAX_TOKENS` | `None` | Output cap override (thinking models); unset = the role's. | `api:forecaster.py:1267` (def. :809) |
| `SETTLEMENT_VERIFIER_REASONING_EFFORT` | `""` | Thinking level for Gemini ids; empty = send nothing. | `api:forecaster.py:1268`, … (def. :810) |
| `SETTLEMENT_VERDICT_CARRYOVER_MODEL` | `None` | A previous verifier model whose stored verdicts are still honoured. | `api:forecaster.py:1215` (def. :818) |
| `SETTLEMENT_VERIFIER_VOTES` | `3` | Samples per first decision, majority wins. | `api:forecaster.py:1455`, … (def. :839) |
| `SETTLEMENT_VERDICT_CACHE_ENABLED` | `True` | Remember each verdict. | `api:forecaster.py:1208`, … (def. :840) |
| `SETTLEMENT_VERDICT_CACHE_PATH` | `""` (empty) | Verdict store; empty = `data_dir/settlement_verdict_cache`. | `api:forecaster.py:1210`, … (def. :841) |
| `SETTLEMENT_ROW_VERIFIER_ENABLED` | `False` | A second reading of each row that casts a settlement vote; logs and fills the store. | `api:forecaster.py:1393` (def. :852) |
| `SETTLEMENT_ROW_VERIFIER_ENFORCE` | `False` | A "no" clears that row's vote and marks it disputed. | `api:forecaster.py:1453`, … (def. :853) |
| `SETTLEMENT_ROW_VERIFIER_MAX_NEW` | `10` | New rows read per request. | `api:forecaster.py:1456` (def. :857) |
| `SETTLEMENT_ROW_VERIFIER_MAX_TOKENS` | `4000` | Output cap of one reading call. | `api:forecaster.py:1425` (def. :860) |
| `SETTLEMENT_ROW_VERIFIER_CAP_DISPUTED` | `False` | Also clamp a disputed row's stance before pooling. | `api:forecaster.py:1541`, … (def. :869) |
| `SETTLEMENT_ROW_VERIFIER_DISPUTED_CAP` | `0.3` | The clamp. | `api:forecaster.py:1540`, … (def. :870) |
| `SETTLED_GROUNDING_ENABLED` | `False` | Playground: log what locking a node on `settled` would do. | `api:v2_playground.py:630`, … (def. :1129) |
| `SETTLED_GROUNDING_ENFORCE` | `False` | Declared for a follow-up; no behaviour reads it beyond the startup stage-mode line. | `api:stages.py:169` (def. :1130) |

### Judge stages: models, gatekeeper side, subject and premise

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `JUDGE_MODEL` | `vertex_ai/claude-haiku-4-5@20251001` (role `judge`) | Default model of the judge stages (verifier, subject card, premise, decomposition, matching, `/llm`). | `api:forecaster.py:1454`, `api:main.py:672`, `api:v2_playground.py:211`, … (def. :747) |
| `RELEVANCE_MODEL` | `None` | Model of `POST /relevance`; unset = `tm` `gatekeeper_model`. | `api:main.py:114`, … (def. :766) |
| `RELEVANCE_FLEX_ENABLED` | `False` | Send `short_form` `/relevance` calls to Vertex Flex, with one standard-tier fallback. | `api:main.py:124`, … (def. :775) |
| `RELEVANCE_FLEX_TIMEOUT_SECONDS` | `25` | Timeout of the Flex attempt. | `api:main.py:125`, … (def. :779) |
| `RELEVANCE_CACHE_ENABLED` | `False` | Send `short_form` `/relevance` calls with a Vertex explicit context cache; any failure falls back. | `api:main.py:118`, … (def. :788) |
| `RELEVANCE_CACHE_TTL_SECONDS` | `3600` | Lifetime of each cache resource. | `api:main.py:120` (def. :791) |
| `QUERY_DISTILL_MODEL` | `None` | Model that turns a question into search keywords; unset = `tm` `gatekeeper_model`. | `api:forecaster.py:1746` (def. :792) |
| `ANCHOR_MATCH_MODEL` | `None` | Playground Polymarket same-question check; unset = `judge_model`. | `api:v2_playground.py:325` (def. :794) |
| `GATEKEEPER_SHADOW_MODEL` | `""` | Log-only second gatekeeper on every live verdict; empty = off. | `api:forecaster.py:2184`, … (def. :1076) |
| `GATEKEEPER_SHADOW_TIMEOUT_SECONDS` | `30.0` | Its timeout. | `api:forecaster.py:2197` (def. :1077) |
| `EXTRACTOR_SHADOW_MODEL` | `""` | Log-only second extractor on every live article; empty = off. | `api:forecaster.py:2521`, … (def. :1067) |
| `EXTRACTOR_SHADOW_TIMEOUT_SECONDS` | `90.0` | Its timeout. | `api:forecaster.py:2535` (def. :1068) |
| `INJECT_EVENT_DECOMPOSITION` | `False` | Append a WHO/WHAT/SCOPE decomposition of the question to the extractor's input. | `api:forecaster.py:3242` (def. :880) |
| `EVENT_DECOMPOSITION_MODEL` | `None` | Model for it; unset = the request's `model`, then `judge_model`. | `api:forecaster.py:3243` (def. :883) |
| `EVENT_DECOMPOSITION_TIMEOUT_SECONDS` | `15` (role `event_decomposition`) | Its timeout. | `api:forecaster.py:3254` (def. :884) |
| `EVENT_DECOMPOSITION_CACHE_ENABLED` | `True` | Cache decompositions. | `api:forecaster.py:3248`, … (def. :885) |
| `EVENT_DECOMPOSITION_CACHE_PATH` | `""` (empty) | Cache directory; empty = `data_dir/event_decomposition_cache`. | `api:forecaster.py:3247` (def. :886) |
| `SUBJECT_GATE_ENABLED` | `True` | Derive a subject card per question and evaluate the subject gate per article (shadow). | `api:forecaster.py:3263` (def. :900) |
| `SUBJECT_GATE_ENFORCE` | `False` | Let a fire drop the article. | `api:forecaster.py:2679` (def. :901) |
| `SUBJECT_GATE_ENFORCE_ALL` | `False` | With enforce: every fire drops, not only pushed sources on person/party questions. | `api:forecaster.py:2680` (def. :909) |
| `SUBJECT_GATE_TRUST_GLOSS` | `False` | Accept a match found only through the model's English gloss. | `api:forecaster.py:2673`, `api:subject_card.py:33` (def. :910) |
| `SUBJECT_GATE_PUSHED_FAIL_CLOSED` | `True` | For pushed sources (t.me), no verified span is checked by surface forms instead of skipped. | `api:forecaster.py:2675` (def. :919) |
| `SUBJECT_GATE_MODEL` | `None` | Model of the card; unset = `settlement_verifier_model`, request `model`, `judge_model`. | `api:forecaster.py:3265` (def. :920) |
| `SUBJECT_GATE_MAX_TOKENS` | `None` | Output cap override. | `api:forecaster.py:3277` (def. :923) |
| `SUBJECT_GATE_REASONING_EFFORT` | `""` | Thinking level for Gemini ids. | `api:forecaster.py:3278` (def. :924) |
| `SUBJECT_GATE_TIMEOUT_SECONDS` | `20` (role `subject_card`) | Its timeout. | `api:forecaster.py:3276` (def. :925) |
| `SUBJECT_GATE_LANGUAGES` | `"English, Hebrew, Russian, Arabic"` | Scripts the card lists surface forms in. | `api:forecaster.py:3275` (def. :928) |
| `SUBJECT_GATE_CACHE_ENABLED` | `True` | Cache cards. | `api:forecaster.py:3270`, … (def. :929) |
| `SUBJECT_GATE_CACHE_PATH` | `""` (empty) | Cache directory; empty = `data_dir/subject_card_cache`. | `api:forecaster.py:3269` (def. :930) |
| `PREMISE_VERIFIER_ENABLED` | `False` | Log-only check whether the question's premise is already dead. | `api:forecaster.py:3231` (def. :986) |
| `PREMISE_VERIFIER_ENFORCE` | `False` | Declared for a follow-up; no behaviour reads it beyond the startup stage-mode line. | `api:stages.py:153` (def. :987) |
| `PREMISE_VERIFIER_MODEL` | `None` | Model; unset = the request's `model`, then `judge_model`. | `api:forecaster.py:3225` (def. :988) |
| `PREMISE_VERIFIER_MAX_TOKENS` | `None` | Output cap override. | `api:forecaster.py:3228` (def. :990) |
| `PREMISE_VERIFIER_REASONING_EFFORT` | `""` | Thinking level for Gemini ids. | `api:forecaster.py:3229` (def. :991) |
| `PREMISE_VERIFIER_TIMEOUT_SECONDS` | `12` (role `premise_verifier`) | Its timeout. | `api:forecaster.py:3226` (def. :992) |
| `PRECURSOR_MATCH_ENABLED` | `False` | Playground: match a precursor against Daatan's bank or Polymarket; log only. | `api:v2_playground.py:626`, … (def. :1117) |
| `PRECURSOR_MATCH_ENFORCE` | `False` | Declared for a follow-up; no behaviour reads it beyond the startup stage-mode line. | `api:stages.py:161` (def. :1118) |
| `PRECURSOR_MATCH_MODEL` | `None` | Model; unset = `judge_model`. | `api:v2_playground.py:460` (def. :1119) |
| `PRECURSOR_MATCH_TIMEOUT_SECONDS` | `12` | Its timeout. | `api:v2_playground.py:417` (def. :1120) |
| `RETRY_RELAXED_SEARCH_ENABLED` | `False` | On `insufficient_data`, run one wider retry and log whether it recovers. | `api:forecaster.py:2966` (def. :1140) |
| `RETRY_RELAXED_SEARCH_ENFORCE` | `False` | Use the retry's result. | `api:forecaster.py:3027`, … (def. :1141) |
| `RETRY_RELAXED_SEARCH_LIMIT_MULTIPLIER` | `2.0` | Article-limit multiplier of the retry. | `api:forecaster.py:2995` (def. :1142) |

### Jev stages (typed-judgment provider, `/forecast` only)

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `JEV_PROVIDER` | `""` | Preset name from `jev_shadow.PROVIDERS` (typesafe, openrouter, clef-flash, clef, gemini-decision); empty = the legacy URL/model/key trio. Read once per process. | `api:jev_shadow.py:186` (def. :1019) |
| `TYPESAFE_API_KEY` | `""` | Direct-TypeSafe key; if non-empty it outranks the provider's key. | `api:forecaster.py:2149`, … (def. :1011) |
| `JEV_SHADOW_API_URL` | `"https://api.typesafe.ai/v1/systemone"` | URL of the legacy path. | `api:jev_shadow.py:172` (def. :1012) |
| `JEV_MODEL` | `"jev-1.13.0"` | Pinned Jev model of the legacy path. | `api:jev_shadow.py:172` (def. :1025) |
| `JEV_SEGMENT_V2` | `False` | Re-join sentence splits at abbreviations. | `api:jev_shadow.py:258`, … (def. :1010) |
| `JEV_SHADOW_ENABLED` | `False` | Log-only Jev extraction beside the extractor. | `api:forecaster.py:2579` (def. :1007) |
| `JEV_SHADOW_SELECT_BAR` | `0.3` | Sentences at or above this noul are candidates. | `api:forecaster.py:2589` (def. :1026) |
| `JEV_SHADOW_MIN_TOP` | `3` | And at least this many top sentences. | `api:forecaster.py:2590` (def. :1027) |
| `JEV_SHADOW_MAX_CANDIDATES` | `25` | Cap on candidates per article. | `api:forecaster.py:2591` (def. :1028) |
| `JEV_SHADOW_TIMEOUT_SECONDS` | `30.0` | Timeout of the shadow. | `api:forecaster.py:2592` (def. :1029) |
| `JEV_GATE_ENABLED` | `False` | Run Jev pass 1 before the extractor and log `would_skip`. | `api:forecaster.py:2461` (def. :1042) |
| `JEV_GATE_ENFORCE` | `False` | Do not extract an article below the threshold. | `api:forecaster.py:2101`, … (def. :1044) |
| `JEV_GATE_THRESHOLD` | `0.15` | The bar on `max_noul`; on the live provider's scale. | `api:forecaster.py:2102`, … (def. :1043) |
| `JEV_GATE_TIMEOUT_SECONDS` | `8.0` | Timeout of pass 1; on error the article is extracted. | `api:forecaster.py:2150`, … (def. :1045) |
| `JEV_GATE_SHADOW_WAIT_SECONDS` | `0.5` | Shadow mode: longest wait for pass 1 before logging from a callback. | `api:forecaster.py:2545` (def. :1048) |
| `JEV_GATE_AB_ENABLED` | `False` | Log a second pass 1 on a rewritten question. | `api:forecaster.py:2566` (def. :1079) |
| `JEV_GATE_AB_MODEL` | `bedrock/us.amazon.nova-micro-v1:0` (role `jev_gate_ab`) | Model that rewrites the question. | `api:forecaster.py:2142` (def. :1080) |
| `JEV_GATE_AB_REWRITE_TIMEOUT_SECONDS` | `15.0` | Timeout of the rewrite. | `api:forecaster.py:2143` (def. :1081) |
| `JEV_CLASS_ENABLED` | `False` | Re-read each claim's quote and log Jev's `evidence_class`. | `api:forecaster.py:2600` (def. :1092) |
| `JEV_CLASS_ENFORCE` | `False` | Jev's class replaces the extractor's before weighting. | `api:forecaster.py:2609` (def. :1093) |
| `JEV_CLASS_TIMEOUT_SECONDS` | `1.5` | Timeout of those calls; on error the extractor's class stays. | `api:forecaster.py:2607` (def. :1094) |
| `JEV_ALT_ENABLED` | `False` | Send gate and class requests to a second, log-only provider. | `api:forecaster.py:2114` (def. :1105) |
| `JEV_ALT_PROVIDER` | `"gemini-decision"` | That provider's preset name. | `api:forecaster.py:2114`, … (def. :1106) |
| `JEV_ALT_TIMEOUT_SECONDS` | `8.0` | Its timeout. | `api:forecaster.py:2124`, … (def. :1107) |

### MCP server and OAuth (Cognito)

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `COGNITO_USER_POOL_ID` | `None` | Set = `/mcp` is mounted; unset = no MCP server. | `api:main.py:776`, `api:mcp_server.py:293`, … (def. :1169) |
| `COGNITO_REGION` | `None` | Region of the pool; unset = the prefix of the pool id. | `api:main.py:776`, `api:mcp_server.py:298`, … (def. :1170) |
| `COGNITO_ALLOWED_CLIENT_IDS` | `""` | Comma-separated app-client ids allowed on `/mcp`; empty rejects all. | `api:mcp_server.py:300` (def. :1173) |
| `MCP_RESOURCE_URL` | `"https://oracle.daatan.com/mcp"` | Public URL of the resource server (also the allowed Host/Origin). | `api:main.py:781`, `api:mcp_server.py:301`, … (def. :1177) |
| `COGNITO_HOSTED_UI_DOMAIN` | `None` | With the next one, turns on the client-registration façade for human login. | `api:main.py:768`, `api:mcp_dcr.py:31`, … (def. :1186) |
| `COGNITO_CLAUDE_CLIENT_ID` | `None` | The pre-provisioned public client the façade returns. | `api:mcp_dcr.py:122` (def. :1187) |

## 2. Pipeline settings (`pipeline/src/tm/config.py`)

The API process loads these too (it imports `tm`).

### Models and LLM calls

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `GATEKEEPER_MODEL` | `bedrock/us.amazon.nova-micro-v1:0` (role `gatekeeper`) | Gatekeeper model (batch and `/forecast`'s live gate). | `api:forecaster.py:1746`, `api:main.py:114`, `tm:gatekeeper.py:512`, … (def. :23) |
| `EXTRACTOR_MODEL` | `vertex_ai/gemini-3.8-flash` (role `extractor`) | Extractor model, live and batch. | `api:forecaster.py:3055`, `tm:archetype.py:161`, `tm:extractor.py:1536`, … (def. :42) |
| `EXTRACTOR_MAX_TOKENS` | `32000` (role `extractor`) | Output cap of one extractor call. | `tm:extractor.py:1554` (def. :48) |
| `EXTRACTOR_THINKING` | `True` | Adaptive thinking for Claude Haiku 5.x; no effect elsewhere. | `tm:extractor.py:1557` (def. :51) |
| `EXTRACTOR_REASONING_EFFORT` | `"low"` | Thinking level for Gemini extractors; empty = model default. | `tm:extractor.py:1558` (def. :58) |
| `AGGREGATOR_MODEL` | `vertex_ai/claude-haiku-4-5@20251001` (role `aggregator`) | Batch aggregator model. | `tm:aggregator.py:104` (def. :61) |
| `GROUND_TRUTH_MODEL` | `"bedrock/us.amazon.nova-lite-v1:0"` | Declared only; no code reads it. | — (def. :62) |
| `THRESHOLD_EXTRACTOR_MODEL` | `""` | Batch extractor for threshold-shaped events; empty = off. | `tm:archetype.py:170` (def. :83) |
| `ENABLE_PROMPT_CACHE` | `True` | Kill switch for prompt caching. | `tm:llm.py:509`, … (def. :93) |
| `EXTRACTOR_CACHE_SINGLE_ARTICLE` | `True` | Send the cache block on 1-article requests too. | `tm:extractor.py:1467`, … (def. :107) |
| `PROMPT_CACHE_TTL` | `""` | `"1h"` asks for the 1-hour Claude cache; empty = the 5-minute block. | `tm:llm.py:535`, … (def. :118) |
| `MODEL_API_BASE` | `""` | OpenAI-compatible backend URL (for example Ollama); empty = none. | `tm:llm.py:283`, … (def. :260) |
| `MODEL_API_KEY` | `""` | Its key. | `tm:llm.py:285` (def. :261) |
| `OPENROUTER_API_KEY` | `""` | Assigned to `litellm.api_key`; used only by OpenAI-compatible routes. | `tm:llm.py:170` (def. :13) |
| `BRAVE_API_KEY` | `""` | Declared only; search code reads `BRAVE_API_KEY` from the environment itself. | — (def. :14) |
| `AWS_REGION` | `"us-east-1"` | Region passed to Bedrock calls. | `tm:llm.py:286`, … (def. :263) |
| `CLAUDE_VERTEX_LOCATION` | `""` | Vertex location for `vertex_ai/claude-*` only; empty = litellm's own. | `tm:llm.py:279`, … (def. :271) |

### Extraction guards

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `FACT_SIGNAL_PRECURSOR_CAP` | `0.3` | Largest \|fact_signal\| of a precursor (`is_occurrence=false`). | `tm:extractor.py:1987` (def. :128) |
| `DECIDER_STATEMENT_ANNOUNCEMENT_CAP` | `0.3` | Declared only (retro#486); nothing enforces it. | — (def. :142) |
| `DECIDER_STATEMENT_DENIAL_CAP` | `0.3` | Declared only (retro#486); nothing enforces it. | — (def. :143) |
| `INTERESTED_PARTY_STANCE_CAP` | `0.3` | Largest \|stance\| of a `verified=false` claim. | `tm:extractor.py:2050` (def. :167) |
| `INTERESTED_PARTY_CERTAINTY_CAP` | `0.5` | Largest certainty of such a claim. | `tm:extractor.py:2117` (def. :184) |
| `DECIDER_INTENT_STANCE_CAP` | `0.3` | Largest \|stance\| of a decider's own stated intent. | `tm:extractor.py:2177` (def. :201) |
| `CITED_PROBABILITY_SOURCE_ALLOWLIST` | `['Polymarket', 'Kalshi', 'Metaculus', 'PredictIt', 'Betfair', 'Smarkets', 'Opta', 'FiveThirtyEight', '538', 'Silver Bulletin', 'Elo', 'FedWatch', 'Gallup', 'Ipsos', 'YouGov', 'Siena', 'Quinnipiac', 'Marist', 'Rasmussen', 'Morning Consult', 'Pew', 'Datafolha', 'Angus Reid']` | Sources a claim's quote must name to keep class `cited_probability`. | `tm:extractor.py:2207`, … (def. :219) |
| `ANCHOR_PROVENANCE_ENFORCED` | `True` | Apply that demotion (off = log only). | `tm:extractor.py:2273`, … (def. :239) |
| `UNATTRIBUTED_PROBABILITY_CLASS` | `"reporting"` | Class an unattributed figure becomes. | `tm:extractor.py:2274`, … (def. :255) |

### Data paths

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `DATA_DIR` | `/app/data` | Data root of the pipeline package. Same env name as the API's `DATA_DIR`, different default. | `tm:backtest.py:64`, … (def. :273) |
| `VAULT_DIR` | `""` (empty) | Vault directory; empty = `data_dir/vault2`. | `tm:orchestrator.py:96`, … (def. :274) |

## 3. Read directly from the environment

Not settings fields: code reads `os.environ`. An unset secret is silent: the provider is skipped.

### Search providers and their secrets

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `SERPAPI_API_KEY` | unset | SerpAPI leg. | `tm:web_search.py:156` |
| `SERPAPI_PAGE_DATE_ENABLED` | off | Fetch each SerpAPI result's page and, where its markup states another date, use that one for the age and the search window (retro#1310). Adds up to 6 s per SerpAPI search. Measure first: `pipeline/scripts/measure_page_dates.py`. | `tm:web_search.py` `_apply_page_dates` |
| `BRAVE_API_KEY` | unset | Brave leg. | `tm:web_search.py:157` |
| `EXA_API_KEY` | unset | Exa leg. | `tm:web_search.py:162` |
| `TAVILY_API_KEY` | unset | Tavily leg. | `tm:web_search.py:161` |
| `NEWSDATA_API_KEY` | unset | Newsdata.io leg. | `tm:web_search.py:160` |
| `BRIGHTDATA_API_KEY` | unset | BrightData leg. | `tm:web_search.py:158` |
| `NIMBLEWAY_API_KEY` | unset | Nimbleway leg. | `tm:web_search.py:159` |
| `GCP_SA_KEY_JSON` | unset | Service-account JSON for GDELT BigQuery where ADC is not available. | `tm:web_search.py:163` |
| `NEWS_INDEXER_URL` | unset | news-indexer base URL (first leg of the chain). | `tm:web_search.py:166` |
| `NEWS_INDEXER_API_KEY` | unset | Its key. | `tm:web_search.py:167` |
| `SEARCH_TOPUP_BUDGET_S` | `15` | Time budget for topping up index hits from other providers. | `tm:web_search.py:1515` |

### Batch ingest and pipeline

`DATA_DIR`, `ORACLE_URL` and `ORACLE_API_KEY` are also read by `duel_report.py`.

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `BRAVE_API_KEY` | unset | Brave backend of the GNews ingestor. | `tm:gnews_ingest.py:124` |
| `SERPAPI_KEY` | unset | SerpAPI backend of the GNews ingestor; `SERPER_API_KEY` is the fallback name. | `tm:gnews_ingest.py:125` |
| `SERPERDEV_KEY` | unset | serper.dev backend of the GNews ingestor. | `tm:gnews_ingest.py:127` |
| `NEWSDATA_API_KEY` | unset | Newsdata.io backend of the GNews ingestor. | `tm:gnews_ingest.py:128` |
| `ENABLE_CDX` | unset | Non-empty re-enables the Wayback CDX lookup. | `tm:gnews_ingest.py:952` |
| `DATA_DIR` | `/app/data` (`data` in `polymarket.py` and `duel_report.py`) | Data root of the command-line entry points. | `tm:orchestrator.py:644` |
| `VAULT_DIR` | `vault_dir`, else `data_dir/vault2` | Vault directory of the orchestrator. | `tm:orchestrator.py:97` |
| `ORACLE_URL` | `https://oracle.daatan.com` | Oracul the batch loop calls. | `tm:orchestrator.py:108` |
| `ORACLE_API_KEY` | `""` | Its key. | `tm:orchestrator.py:109` |
| `EMPTY_CELL_TTL_DAYS` | `30` | How long an empty (source, event) cell is remembered. | `tm:utils.py:59` |

### Jev provider keys, Vertex, build info

Cloud SDKs and litellm read their own credential variables; they are not listed here.

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `TYPESAFE_API_KEY` | unset | Key of the `typesafe` preset (also the settings field above). | `api:jev_shadow.py:147` |
| `OPENROUTER_JEV_API_KEY` | unset | Key of the `openrouter` preset. | `api:jev_shadow.py:150` |
| `GEMINI_DECISION_API_KEY` | unset | Key of the `gemini-decision` preset. | `api:jev_shadow.py:161` |
| `CLOUDFLARE_AI_API_TOKEN` | unset | Key of the `clef` presets. | `api:jev_shadow.py:153` |
| `CLOUDFLARE_ACCOUNT_ID` | unset | Account id in the `clef` URLs; without it the legacy path is used. | `api:jev_shadow.py:193` |
| `VERTEXAI_PROJECT` | unset | Project of the Vertex context cache (litellm reads it too). | `tm:vertex_cache.py:104` |
| `VERTEXAI_LOCATION` | `global` | Location of the Vertex context cache (litellm reads it too). | `tm:vertex_cache.py:105` |
| `GIT_SHA` | unset | Build provenance in `/version` when no build file is present; with `GIT_BRANCH`, `BUILT_AT`, `BUILD_NUMBER`. | `api:_build.py:85` |

### Sidecar: Metaculus sync (`metaculus/`)

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `METACULUS_API_KEY` | required | Metaculus token. | `metaculus/sync.py:258` |
| `ORACLE_API_KEY` | required | Oracul key. | `metaculus/sync.py:259` |
| `METACULUS_TOURNAMENT` | `bot-testing-area` | Tournament to forecast. | `metaculus/sync.py:260` |
| `ORACLE_BASE_URL` | `https://oracle.daatan.com` | Oracul to call. | `metaculus/sync.py:261` |
| `MAX_QUESTIONS_PER_RUN` | `5` | Questions per run. | `metaculus/sync.py:262` |
| `STALE_AFTER_HOURS` | `4` | Re-forecast age. | `metaculus/sync.py:263` |
| `DRY_RUN` | unset | `1`/`true`/`yes`: submit nothing. | `metaculus/sync.py:264` |

### Sidecar: Polymarket paper bot (`polymarket_paper/`)

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `ORACLE_API_KEY` | required unless `DRY_RUN` | Oracul key. | `polymarket_paper/paper.py:349` |
| `ORACLE_BASE_URL` | `https://oracle.daatan.com` | Oracul to call. | `polymarket_paper/paper.py:350` |
| `PAPER_LEDGER_DIR` | `./data` | Ledger directory. | `polymarket_paper/paper.py:351` |
| `DRY_RUN` | unset | `1`/`true`/`yes`: dry run. | `polymarket_paper/paper.py:348` |
| `MAX_MARKETS_PER_RUN` | `12` | Markets per run. | `polymarket_paper/paper.py:336` |
| `STALE_AFTER_HOURS` | `20` | Re-price age. | `polymarket_paper/paper.py:337` |
| `EDGE_THRESHOLD` | `0.10` | Edge needed to trade. | `polymarket_paper/paper.py:338` |
| `TRADE_PRICE_MIN` | `0.05` | Lowest tradable market price. | `polymarket_paper/paper.py:339` |
| `TRADE_PRICE_MAX` | `0.95` | Highest tradable market price. | `polymarket_paper/paper.py:340` |
| `ORACLE_PRICE_MIN` | `0.02` | Lower clamp on the Oracul price. | `polymarket_paper/paper.py:341` |
| `ORACLE_PRICE_MAX` | `0.98` | Upper clamp. | `polymarket_paper/paper.py:342` |
| `NOTIONAL_USD` | `100` | Paper stake. | `polymarket_paper/paper.py:343` |
| `PAPER_EVENT_SLUGS` | the built-in list | Events to follow. | `polymarket_paper/paper.py:352` |

### Sidecar: Manifold paper bot (`manifold_paper/`)

Its timer is retired (retro#918); the code is kept.

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `ORACLE_API_KEY` | required unless `DRY_RUN` | Oracul key. | `manifold_paper/paper.py:333` |
| `ORACLE_BASE_URL` | `https://oracle.daatan.com` | Oracul to call. | `manifold_paper/paper.py:334` |
| `PAPER_LEDGER_DIR` | `./data` | Ledger directory. | `manifold_paper/paper.py:335` |
| `DRY_RUN` | unset | `1`/`true`/`yes`: dry run. | `manifold_paper/paper.py:332` |
| `MAX_MARKETS_PER_RUN` | `12` | Markets per run. | `manifold_paper/paper.py:309` |
| `STALE_AFTER_HOURS` | `72` | Re-price age. | `manifold_paper/paper.py:310` |
| `EDGE_THRESHOLD` | `0.10` | Edge needed to trade. | `manifold_paper/paper.py:312` |
| `TRADE_PRICE_MIN` | `0.05` | Lowest tradable market price. | `manifold_paper/paper.py:313` |
| `TRADE_PRICE_MAX` | `0.95` | Highest tradable market price. | `manifold_paper/paper.py:314` |
| `ORACLE_PRICE_MIN` | `0.10` | Lower clamp on the Oracul price. | `manifold_paper/paper.py:315` |
| `ORACLE_PRICE_MAX` | `0.90` | Upper clamp. | `manifold_paper/paper.py:316` |
| `NOTIONAL_MANA` | `100` | Paper stake. | `manifold_paper/paper.py:317` |
| `MIN_HORIZON_DAYS` | `5` | Shortest horizon priced. | `manifold_paper/paper.py:311` |
| `MIN_BETTORS` | `15` | Universe filter. | `manifold_paper/paper.py:324` |
| `MIN_VOLUME` | `500` | Universe filter. | `manifold_paper/paper.py:325` |
| `MIN_HOURS_TO_CLOSE` | `120` | Universe filter. | `manifold_paper/paper.py:326` |
| `MAX_DAYS_TO_CLOSE` | `30` | Universe filter. | `manifold_paper/paper.py:327` |

### BayesOracle tools (`bayesoracle/`)

| Env var | Default | What it does | Read at |
|---|---|---|---|
| `ORACLE_API_KEY` | first entry of `ORACLE_API_KEYS` | Key of the series logger. | `bayesoracle/series/log_nodes.py:58` |
| `ORACLE_API_URL` | the script's `DEFAULT_API` | Oracul it calls. | `bayesoracle/series/log_nodes.py:225` |
| `ORACLE_SERIES_OUT` | `nodes.jsonl` | Output file. | `bayesoracle/series/log_nodes.py:224` |
| `CALIBRATE_EDGES_MODEL` | the `calibrate_edges` registry model | Model of `calibrate_edges.py`. | `bayesoracle/calibrate_edges.py:174` |
| `RIDGE` | `2.0` | Shrinkage in `fit_edges.py`. | `bayesoracle/fit_edges.py:42` |

The shell scripts under `infra/` have their own variables (for example `SNAPSHOT_STORE_URL` in `infra/snapshot_store.sh`); they are documented in the scripts' headers, not here.

## 4. Elicited and extracted fields (not environment variables)

What the models are asked for, from `pipeline/src/tm/models.py` (line numbers in the second column). `quote` is extracted (checkable against the article); the judgements are elicited.
The `enforce_*` guards in `tm/extractor.py` can rewrite some of them after the call. Per-rater fill rates and accuracy are in [`PROMPT_VERSIONS.md`](./PROMPT_VERSIONS.md)
and the history file; they are not restated here. "Stored only" = put on the wire, read by no estimate.

### Gatekeeper (`GatekeeperOutput`)

| Field | Line | Values | What it is / who uses it |
|---|---|---|---|
| `reason` | 61 | text | The model's reading, written before the verdict. |
| `is_prediction` | 65 | bool | In/out gate. |
| `relevance_score` | 75 | 0..1 | Graded relevance; enters the pool weight through a band table (`aggregation.py`). |
| `prediction_count_estimate` | 76 | int | Diagnostic. |

### Per claim (`PredictionExtraction`)

| Field | Line | Values | What it is / who uses it |
|---|---|---|---|
| `quote`, `claim` | 702 | text | Verbatim sentence(s) and a neutral summary. |
| `stance` | 704 | -1..1 | Direction and strength toward the event: the claim's vote. |
| `claim_strength` | 705 | 0..1 | The source's commitment (formerly `certainty`); weight within the article. |
| `settled` | 726 | bool | Outcome reported as accomplished fact; feeds the settlement pin after the guards. |
| `quantitative_estimate` | 727 | 0..1 | Cited probability of the event; can set stance and certainty. |
| `evidence_class` | 736 | reported_fact, cited_probability, cited_share, reporting, opinion | Pool weight class. |
| `fact_signal` | 751 | -1..1 | What the reported facts alone imply. Not priced; used by guards and audits. |
| `fact_signal_absent_reason` | 763 | no_fact_found, contrary_below_anchor, opinion | Why `fact_signal` is null. |
| `facet` | 780 | announcement, denial, neither | Used by the decider-intent stance cap and settlement gates. |
| `event_actors`, `event_target` | 790 | text | The fact's dyad. |
| `is_occurrence` | 804 | bool | The fact is the event, or a precursor (capped). |
| `verified` | 811 | bool | Independently reported, or only asserted by an interested party (capped). |
| `event_date`, `event_date_reference` | 818 | ISO date; the article's relative phrase | Settlement and deadline checks; code recomputes a relative date. |
| `reader_confidence` | 892 | {level, trap} | The reader's confidence in its own reading. Used by the log-only confusion flags; rolled up to `SourceSignal`. |
| `report_kind` | 903 | level, change | Stored only. |
| `quantity` | 915 | {value, unit, comparator, value_hi, as_of} | The reported number; checked in code (`enforce` guard and confusion flags). |
| `tone` | 923 | approve, neutral, alarm | Stored only. |
| `voice` | 930 | {kind, attributed_to} | Stored only. |
| `betting_price` | 937 | {outcome, outcome_is, price} | A quoted betting price; `enforce_betting_price` sets the stance by arithmetic. |
| `is_conditional`, `antecedent_text`, `antecedent_text_en`, `antecedent_polarity`, `relation`, `strength`, `stated_probability`, `is_counterfactual`, `speaker` | 848 | see the schema | Conditional capture; used by conditional attenuation. |
| `sentiment`, `specificity`, `hedge_ratio`, `conditionality`, `magnitude`, `time_horizon`, `time_horizon_days`, `prediction_type`, `source_authority` | 837 | optional | Older optional fields. `specificity` multiplies certainty in the within-article mean when present. |

### Per article (`ExtractionOutput`)

| Field | Line | Values | What it is / who uses it |
|---|---|---|---|
| `predictions` | 976 | list | The claims above. |
| `author_lean`, `author_lean_certainty` | 977 | -1..1; 0..1 | The byline's own forecast; author-scoring lane, not pooled. |
| `consensus_view` | 998 | expects_yes, expects_no, divided | What the article says others expect. Stored only. |
| `claim_actor`, `claim_predicate`, `claim_scope` | 1018 | {name, type}; text | WHO / WHAT / SCOPE of the question's event. Stored only. |
| `article_card` | 1039 | {named_actors, bears_on_question} | Actors the article names; read by the subject gate. |

`grounds` is no longer elicited (withdrawn in extractor v14, retro#774); the wire field on `ClaimDetail` and `SourceSignal` remains for stored values.
Wire shapes: `ClaimDetail` and `SourceSignal` in `api/src/forecast_api/models.py`; the per-article reduction is `reduce_article()` in `api/src/forecast_api/forecaster.py`.

## 5. Requests and reads that change nothing yet

**`title`, `consensus_view`, `base_rate`** (Daatan/daatan#1644). `/pool/aggregate` rows may carry `title` and
`consensus_view`; `/forecast` and `/pool/aggregate` requests may carry `base_rate` [0, 1], the caller's share of resolved
questions of this kind that came true (a value outside the range is dropped, never a 422). No estimate, response field or
cache key reads any of the three; `test_claims_detail.py` pins the recompute with and without them. Reading `title` as
cluster text would move published numbers, so it needs its own decision and movement report.

**`GET /leaderboard/matrix`** (Daatan/daatan#1644 item 2.7). A stub: it returns `{"columns": [], "count": 0}` until Phase 3
(retro#678) computes the per-source columns. A null statistic means "not computed". Same API key as the other leaderboard reads.
