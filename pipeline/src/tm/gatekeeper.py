import logging
import re
from urllib.parse import urlparse

from .models import GatekeeperOutput
from .config import settings
from .llm import (
    CachedContentRejected,
    complete_structured,
    complete_structured_cached,
    md_json_system_message,
)
from .vertex_cache import VertexContextCache
from .model_roles import role_params, role_timeout_s


# Hosts whose posts are terse BY DESIGN — messaging channels and flash tickers — and so must be
# judged on content rather than length (see _SHORT_FORM_OVERRIDE below).
#
# Deliberately mirrors news-indexer's `worker/fetcher.py:_is_short_form`, which feeds the same
# hint on its /relevance rescue path. That cross-repo copy stays a copy: threading a flag through
# two independently-deployed services costs more than the one line is worth (retro#297/#542).
#
# What is NOT deliberate is duplicating it WITHIN retro. The batch runner and the live /forecast
# path each carried their own inline `== "t.me"`, and when news-indexer added INN on 2026-08-24
# (ni#380) both copies silently missed it — so INN posts were judged against the ~200-word
# long-form floor, the exact rejection/confabulation class short_form exists to prevent. `api`
# already depends on `truthmachine-pipeline` and imports this module, so there was never a reason
# for two copies on this side of the repo boundary. One definition, both callers.
_SHORT_FORM_HOSTS = frozenset({"t.me", "israelnationalnews.com"})

# A STRICT SUBSET of the above, and a different fact about the world. "Terse by design" is about
# how to JUDGE a post; this is about whether an article page exists to fetch at all. t.me serves a
# web preview that extracts to near-nothing, so an origin fetch is guaranteed to lose to the
# title+snippet fallback — a wasted request and throttle slot. INN is a real site with a real,
# fetchable body; it is merely SHORT. Conflating the two silently downgrades every INN article to
# its snippet (see ni#380, which widened the shared predicate without revisiting its no-fetch
# caller — the bug this split exists to prevent recurring here).
_NO_ARTICLE_PAGE_HOSTS = frozenset({"t.me"})


def _host(url: str | None) -> str:
    return urlparse(url or "").netloc.lower().removeprefix("www.")


def is_short_form(url: str | None) -> bool:
    """Is this URL terse BY DESIGN — a messaging post or flash ticker rather than an article?

    Governs how the post is JUDGED: the short-form prompt override and the lowered length floor.
    Says nothing about whether the body can be fetched — see `has_no_article_page`.
    """
    return _host(url) in _SHORT_FORM_HOSTS


def has_no_article_page(url: str | None) -> bool:
    """Is an origin fetch of this URL pointless because there is no article page behind it?"""
    return _host(url) in _NO_ARTICLE_PAGE_HOSTS

logger = logging.getLogger(__name__)

# Split into a fixed, cacheable PROMPT_PREFIX (identical on every call, no .format()
# placeholders) and a PROMPT_SUFFIX carrying the article + per-call variable fields —
# same rationale as extractor.py's split. Byte-identical prompt content overall.
PROMPT_PREFIX = """\
You are a relevance screener for a forecasting system. Below is a CLAIM (a specific
predicted outcome) and an article. Judge the article by one question only:

  **Does this article change how likely the CLAIM's specific outcome is?**

Judge *evidence-relevance*, not keyword overlap. Two traps to avoid:
- An article can be strongly relevant WITHOUT mentioning the outcome. A report on a
  leader's failing health is strong evidence for "will they die this year?" even if it
  never says "death." Indirect evidence still counts — do not require the outcome to be
  named.
- An article can be about the claim's main actor/topic yet be IRRELEVANT. A story about
  Elon Musk's views on bitcoin tells you nothing about whether he will tweet about some
  specific company. Being *about the actor* is NOT enough — it must bear on THIS outcome.

**1. Coarse gate — set `is_prediction`.**
DECISION RULE: if a thoughtful forecaster's estimate of THIS outcome could move even
slightly after reading the article, set is_prediction=true. This INCLUDES indirect
drivers that never name the outcome — a rival's collapse, the actor's party / coalition /
primary dynamics, shifts in the actor's standing or support, the process leading to the
outcome (talks, injuries, setbacks, polls). When in doubt, PASS — the graded
relevance_score below handles weak or loose signal.

Set `is_prediction` to false ONLY when:
- The article is wholly about a DIFFERENT matter, event, or domain — e.g. a claim about an
  election and an article about a sports result, a stock-market move, or an unrelated
  topic — or it merely shares a name/keyword with the claim.
- It is empty, a paywall/404 stub, or has no substantive content (under ~200 meaningful words).
Do NOT reject for being "only factual reporting", for lacking explicit "X will happen"
language, for being short, or for being INDIRECT evidence.

**2. Graded relevance — set `relevance_score` in [0.0, 1.0].**
How much would a forecaster update their estimate of THIS outcome after reading it?
- **0.7–1.0** — genuine evidence: reports the outcome, its drivers, or developments that
  advance or hinder it — INCLUDING the process leading to it (accession talks for "will
  the EU admit members?"; territorial gains/losses or military setbacks for "will they
  lose territory?"; a leader's failing health for "will they die?"). If a reasonable
  reader would treat it as evidence either way, it belongs here — be generous, not stingy
  (sole exception: the process-only cap below).
- **0.3–0.6** — partial/background bearing: about the situation and somewhat informative,
  but only loosely tied to the specific outcome — including articles that confirm the
  underlying process or situation is on track (schedules, dates, procedures) without
  distinguishing between its possible outcomes.
- **0.0–0.2** — no bearing: about the actor/topic but a DIFFERENT matter (Musk's bitcoin
  views for "will Musk tweet about Daatan?"), or merely shares a name/keyword. This
  includes two unrelated events that merely share a place or region — a claim about one
  country's election and an article about a different, causally unconnected event in that
  same country (a natural disaster, an unrelated crime story, sports) is NOT evidence just
  because the dateline matches. Ask whether the article's content, not its location tag,
  bears on the outcome.
Most articles a search returns for a well-formed claim are genuinely relevant — the
0.0–0.2 band is for the actor-but-different-matter (or same-place-different-story) case,
not for solid evidence that merely isn't laser-focused on the outcome.

**Process-only cap.** When the claim names ONE specific outcome of a multi-outcome
process (one winner among contenders, one option among alternatives) and the article
only confirms the process itself — its schedule, timetable, procedure, or rules, which
hold equally under every possible outcome — it is on-topic background, not evidence of
WHICH outcome will occur. Such articles still PASS the gate (is_prediction=true), but
their relevance_score is capped: score them 0.3–0.5, never 0.7 or higher. Reserve
0.7–1.0 for reporting that favors or disfavors a specific outcome.
"""


# retro#1054: the /relevance path (news-indexer's judge, Gemini since retro#1038) only. On threshold
# claims ("Brent will reach $130") the base prompt reads a report of TODAY'S value of the barred
# quantity as a "different matter" and scores it ~0: offline on 126 Gemini-era prod pairs, 0/9 clear
# misses passed. As an EXCEPTION inside the rejection rule — where the decision is made, not in the
# preamble — 7/9 pass, with no new noise on t.me, low-cosine or non-threshold controls. On Nova
# Micro (the /forecast gatekeeper) the same text gained nothing and passed a few more noise rows,
# so /forecast keeps PROMPT_PREFIX byte-for-byte; this is opt-in via `numeric_bar_exception`.
_REJECTION_ANCHOR = "  topic — or it merely shares a name/keyword with the claim.\n"
_NUMERIC_BAR_EXCEPTION = """\
  EXCEPTION — numeric bars: when the claim asks whether a quantity (a price, index, rating,
  rank, count or percentage) will reach, exceed or fall below a value, an article that reports
  the current or recent value or direction of THAT SAME quantity is NOT a different matter, even
  if it never mentions the bar — it shows how far the quantity now stands from it. Pass it and
  score it 0.5–1.0. This covers only the same quantity for the same subject (the same asset,
  index, list or person); a different asset, person or measure does not qualify.
"""
assert PROMPT_PREFIX.count(_REJECTION_ANCHOR) == 1, "retro#1054 anchor moved"
RELEVANCE_PROMPT_PREFIX = PROMPT_PREFIX.replace(_REJECTION_ANCHOR, _REJECTION_ANCHOR + _NUMERIC_BAR_EXCEPTION)

PROMPT_SUFFIX = """\
Article:
<article>
{article_text}
</article>

Source: {source_name}
Date: {article_date}
Claim: {event_name}

Set `reason` with a one-sentence justification covering both the gate and the score. Set
`prediction_count_estimate` to how many distinct predictive signals (explicit or implicit)
a careful reader could extract; use 0 for purely factual articles that still bear on the
outcome (but pass them).
"""


# Appended ONLY for short_form callers. The base PROMPT above rejects anything "under ~200
# meaningful words" — a rule aimed at paywall stubs and 404 pages, which quietly misfires on an
# entire class of source we ingest ON PURPOSE.
#
# Telegram posts arrive as text over MTProto, and news-indexer's `build_pushed_article` explicitly
# bypasses its own length minimum because (its words) "short breaking-news messages are exactly the
# kind of content this path exists for". Measured on the live index: 460 of 552 indexed Telegram
# posts run under 70 words — including 154 of Ben Caspit's 169. So the pipeline deliberately
# collects terse posts from serious journalists, and the gatekeeper then discards every one of them
# for being terse.
#
# This does not weaken the stub protection for real articles: it is opt-in, off by default, and the
# emptiness and different-matter rejections both stay in force.
_SHORT_FORM_OVERRIDE = """

**Short-form source.** This item is a social-media / messaging post (e.g. a journalist's Telegram
channel), NOT a news article. The length rule above does not apply to it: do NOT set
is_prediction=false merely because it runs under ~200 words. Terse posts from serious journalists
are a deliberate part of this corpus and routinely carry real evidence — "elections are now final
for Oct 27" is one line and decisive. Judge it on what it SAYS about the claim, exactly as you
would judge a long article, and score its relevance on the same bands.

Still reject it if it is genuinely empty (an image or video with no caption), or if it is about a
different matter. Brevity alone is not a reason.

**No content, no judgment.** If the post carries no assertable proposition of its own — it is only
a link, a bare @handle, a hashtag, an emoji, or a headline-free teaser pointing elsewhere — set
is_prediction=false and relevance_score=0.0. A URL is not content: do NOT infer what the linked
page says from its domain, its slug, or its numeric id, and do NOT treat the act of a journalist
sharing a link as evidence about the claim. Judge only what the post itself asserts. If that is
nothing, say so — "the post links out without stating anything" is the correct reason, and an
invented summary of the unseen page is the failure this rule exists to prevent.
"""


# Appended when the caller knows the article's language (retro#417). The gatekeeper and
# extractor prompts are written in English, but most of this corpus is not — Hebrew, Russian
# and Arabic posts were judged with no signal that the text is non-English. Append-only, so
# callers that don't send a language keep a byte-for-byte identical prompt.
_LANGUAGE_HINT = """

**Language.** The article text is in {language}. Judge it in that language, exactly as you \
would an English article — being non-English is never, by itself, a reason to reject or \
down-score it.
"""


# retro#1099 — the short_form /relevance prompt behind Vertex AI explicit context caching.
#
# ~93% of every short_form /relevance call is fixed text (schema + RELEVANCE_PROMPT_PREFIX + the
# short-form override), but Gemini Flash-Lite serves none of it from its implicit cache, and an
# EXPLICIT cache needs a prefix of at least 4,096 tokens; the fixed text is ~1,850. The difference
# is spent on calibration examples, aimed at the measured weakness of this lane: re-runs of the
# same model re-deliver only 65-72% of its own short_form deliveries, because most short_form
# scores sit exactly on the 0.7/0.8 line and the 0.8 delivery bar turns that into a coin flip.
#
# The order differs from the uncached prompt on purpose: everything fixed (rules, short-form
# override, examples, answer instructions) comes first and is cached; the post, its source, date,
# claim and language hint follow. Every example is invented for this prompt; none is a pair from
# the evaluation set. Single braces only: the cached text is never `.format()`-ed.
#
# v4-sf2: examples 1, 2, 9, 10, 11, 15 and 20 were Israeli politics in v4-sf1, which leaned toward
# Israeli coalition-talk posts offline. They now use other topics, with the same language, verdict,
# score and reasoning per slot. That reduced the lean without removing it
# (docs/PROMPT_VERSIONS.md). Keep the topic mix broad when editing an example.
_SHORT_FORM_CALIBRATION = """

**Worked examples for short posts.** The examples below show how the gate and the bands above
apply to terse posts. They are illustrations, not a lookup table: most posts will resemble none of
them, so judge each post on the rules above and against THIS claim. Evidence against the outcome
counts exactly as much as evidence for it, and the same post can deserve a high score for one
claim and a low one for another.

Example 1
Claim: The European Union will adopt a 20th package of sanctions against Russia before June 2026.
Post: "שגרירי 27 המדינות באיחוד האירופי אישרו הלילה את טיוטת חבילת הסנקציות ה-20 נגד רוסיה. האישור הסופי בשרי החוץ צפוי בשבוע הבא."
-> is_prediction=true, relevance_score=0.9. The ambassadors approving the draft is a step the outcome cannot happen without, and it just happened.

Example 2
Claim: The European Union will adopt a 20th package of sanctions against Russia before June 2026.
Post: "נציבת החוץ של האיחוד האירופי נפגשה היום בבריסל עם נשיא ארגנטינה ודנה עמו בהסכם הסחר."
-> is_prediction=false, relevance_score=0.0. Same actor, a different matter: a trade meeting says nothing about the sanctions package or its timing.

Example 3
Claim: The Bank of Israel will cut its benchmark interest rate at least once before July 2026.
Post: "Israel's annual inflation rate eased to 2.1% in November, inside the 1-3% target range for a third straight month."
-> is_prediction=true, relevance_score=0.8. Inflation inside the target is the condition the central bank has tied a cut to; a new number on the outcome's direct driver.

Example 4
Claim: The Bank of Israel will cut its benchmark interest rate at least once before July 2026.
Post: "Bank of Israel Governor to address the annual economic conference in Eilat next Tuesday."
-> is_prediction=true, relevance_score=0.3. About the actor, but a scheduled appearance carries no signal about the rate path.

Example 5
Claim: Brent crude oil will trade above $100 a barrel at any point in 2026.
Post: "Нефть Brent подешевела на 3% и торгуется около $71 за баррель после данных о росте запасов в США."
-> is_prediction=true, relevance_score=0.6. Numeric bar: the current value of the same quantity passes, but one day's move near $71 leaves the distance to $100 about where it was.

Example 6
Claim: Brent crude oil will trade above $100 a barrel at any point in 2026.
Post: "Saudi Arabia and Russia agree to extend OPEC+ output cuts of 2 million barrels a day through the end of 2026."
-> is_prediction=true, relevance_score=0.85. A new supply decision by the largest producers is a concrete driver that pushes this price up.

Example 7
Claim: Volodymyr Zelensky and Vladimir Putin will meet in person before July 2026.
Post: "Turkey's foreign minister: Istanbul is ready to host a Putin-Zelensky meeting, both sides have received a formal invitation, and the Kremlin says it is studying it."
-> is_prediction=true, relevance_score=0.85. A formal invitation that one side is considering is a new concrete step toward the meeting itself.

Example 8
Claim: Volodymyr Zelensky and Vladimir Putin will meet in person before July 2026.
Post: "Ночью беспилотники атаковали нефтебазу в Брянской области, сообщил губернатор."
-> is_prediction=true, relevance_score=0.4. Part of the war that frames any summit, but a single strike barely changes whether the two leaders meet.

Example 9
Claim: Arsenal will win the 2025-26 Premier League title.
Post: "הפרמייר ליג פרסמה את לוח המשחקים המעודכן: המחזור האחרון של העונה ייערך ב-24 במאי."
-> is_prediction=true, relevance_score=0.4. Process-only: the fixture list holds whichever club wins, so it is capped at 0.3-0.5.

Example 10
Claim: Arsenal will win the 2025-26 Premier League title.
Post: "הטבלה אחרי 30 מחזורים: ארסנל 70 נקודות, מנצ'סטר סיטי 66, ליברפול 61, צ'לסי 55."
-> is_prediction=true, relevance_score=0.8. The new table measures the outcome directly and ranks the clubs it is decided between.

Example 11
Claim: Elon Musk will step down as CEO of Tesla before the end of 2026.
Post: "מאסק: אם חבילת התגמול לא תאושר באסיפת בעלי המניות, אפרוש מתפקיד המנכ"ל באותו היום."
-> is_prediction=true, relevance_score=0.9. The CEO states, on record, the exact condition under which the outcome happens.

Example 12
Claim: Friedrich Merz will remain Chancellor of Germany through the end of 2026.
Post: "A Bundestag committee will debate a proposal to limit chancellors to two terms, starting from the next legislature."
-> is_prediction=true, relevance_score=0.3. About the same office, but a rule that applies only from a later term has no bearing on whether he stays in office in 2026.

Example 13
Claim: A ceasefire agreement between Israel and Hamas will be signed before March 2026.
Post: "גורם מדיני: המגעים נתקעו על רשימת האסירים, והמשלחת הישראלית לא תצא לקהיר השבוע."
-> is_prediction=true, relevance_score=0.8. A concrete new setback in the talks that produce the outcome; it disfavours signing, and evidence against counts too.

Example 14
Claim: Saudi Arabia and Israel will sign a normalization agreement before the end of 2026.
Post: "وزير الخارجية السعودي: لا تطبيع مع إسرائيل قبل قيام دولة فلسطينية مستقلة."
-> is_prediction=true, relevance_score=0.8. An on-record statement of a precondition by one of the two parties; it is evidence against the outcome, which counts too.

Example 15
Claim: Max Verstappen will win the 2026 Formula 1 World Championship.
Post: "פרשנות: ורסטפן חייב לחשוב מחדש על הגישה שלו אם הוא רוצה להישאר רלוונטי."
-> is_prediction=true, relevance_score=0.5. Commentary on the actor's standing with no new fact behind it: no result, no transfer, no decision.

Example 16
Claim: The US Federal Reserve will cut interest rates at its January 2026 meeting.
Post: "Fed Governor Waller: 'I see a case for another cut early next year if the labor market keeps cooling.'"
-> is_prediction=true, relevance_score=0.85. A voting policymaker's on-record signal about the very decision in the claim.

Example 17
Claim: Pedro Sánchez will remain Prime Minister of Spain through the end of 2026.
Post: "Junts anuncia que votará a favor de la moción de censura del PP la próxima semana."
-> is_prediction=true, relevance_score=0.9. A party whose votes keep him in office announces it will back the motion to remove him: a direct, new driver of the outcome.

Example 18
Claim: Emmanuel Macron's party will win the most seats in the next French legislative election.
Post: "Incendie dans un entrepôt près de Lyon : aucune victime, selon les pompiers."
-> is_prediction=false, relevance_score=0.0. A local accident that shares only the country with the claim.

Example 19
Claim: Donald Trump will visit Israel before the end of 2026.
Post: "Trump says he will impose new tariffs on Canadian lumber starting next month."
-> is_prediction=false, relevance_score=0.1. Same actor, a different matter: trade policy says nothing about a trip to Israel.

Example 20
Claim: Nvidia's market capitalization will exceed $6 trillion before the end of 2026.
Post: "אנבידיה חצתה הערב לראשונה את רף שווי השוק של 6 טריליון דולר."
-> is_prediction=true, relevance_score=1.0. The post reports the outcome itself.

Example 21
Claim: Euro area annual inflation will fall below 2% in a monthly reading before June 2026.
Post: "The ECB will unveil the final designs of the new euro banknotes in 2026."
-> is_prediction=false, relevance_score=0.1. Same institution, a different matter: banknote design says nothing about inflation.

Example 22
Claim: Kamala Harris will announce a run for the 2028 Democratic presidential nomination before the end of 2026.
Post: "Harris told donors on a private call she will 'make a decision about 2028 after the midterms'."
-> is_prediction=true, relevance_score=0.8. The actor's own statement about the decision in the claim and its timing.

Example 23
Claim: The UN Security Council will adopt a resolution on the war in Sudan before the end of 2026.
Post: "اشتباكات عنيفة في الفاشر وسقوط عشرات القتلى، بحسب مصادر طبية."
-> is_prediction=true, relevance_score=0.4. The fighting is background for any resolution, but the post says nothing about the Council's diplomacy.

Example 24
Claim: Apple will announce a foldable iPhone before the end of 2026.
Post: "Bloomberg: Apple has told suppliers to start mass production of a foldable iPhone in the third quarter of 2026."
-> is_prediction=true, relevance_score=0.85. A concrete production order is a direct step toward the announcement in the claim.
"""

_SHORT_FORM_ANSWER_INSTRUCTION = """

**Your answer.** The post to judge follows below, then its source, its date and the CLAIM. Set
`reason` with a one-sentence justification covering both the gate and the score. Set
`prediction_count_estimate` to how many distinct predictive signals (explicit or implicit) a
careful reader could extract; use 0 for purely factual posts that still bear on the outcome (but
pass them).
"""

# The cached part of a short_form /relevance call (retro#1099). Identical on every call.
RELEVANCE_SHORT_FORM_CACHED_TEXT = (
    RELEVANCE_PROMPT_PREFIX + _SHORT_FORM_OVERRIDE + _SHORT_FORM_CALIBRATION
    + _SHORT_FORM_ANSWER_INSTRUCTION
)

# The per-call part that follows the cached one. The language hint is appended after it.
RELEVANCE_SHORT_FORM_SUFFIX = """\
Article:
<article>
{article_text}
</article>

Source: {source_name}
Date: {article_date}
Claim: {event_name}
"""


def relevance_short_form_suffix(
    article_text: str, source_name: str, article_date: str, event_name: str,
    language: str | None = None,
) -> str:
    """The per-call text of a cached short_form /relevance call (retro#1099)."""
    text = RELEVANCE_SHORT_FORM_SUFFIX.format(
        article_text=article_text, source_name=source_name, article_date=article_date,
        event_name=event_name,
    )
    if language:
        text += _LANGUAGE_HINT.format(language=language)
    return text


# Everything that is a POINTER rather than a proposition. Stripped before asking "is there any
# content here at all?" — deliberately only the forms actually observed in the corpus (scheme-ful
# URLs, t.me paths, @handles, #hashtags). Bare domains ("ynet.co.il") are NOT stripped: the pattern
# that catches them also eats ordinary abbreviations, and over-stripping fails in the dangerous
# direction here — a wrongly-rejected post is a curated journalist's scoop lost silently, which is
# the exact failure news-indexer's rescue path exists to undo.
_POINTER_RE = re.compile(r"https?://\S+|www\.\S+|t\.me/\S+|[@#]\w+", re.IGNORECASE)
# A run of two or more Unicode letters. `[^\W\d_]` is "word character that is neither digit nor
# underscore", i.e. a letter in ANY script — Hebrew, Cyrillic, Arabic and CJK all count, which
# matters because most of this corpus is not English. Emoji and digits are not letters, so "🔴"
# and "97%" carry no proposition by this test, correctly.
_LETTER_RUN_RE = re.compile(r"[^\W\d_]{2,}")


def carries_proposition(article_text: str) -> bool:
    """Does this text assert anything of its own, or is it purely a pointer elsewhere?

    The gatekeeper is a language model, and a model handed a bare URL does not answer "there is
    nothing here" — it CONFABULATES. Measured in prod (2026-07-31): a t.me post whose entire text
    was `https://www.c14.co.il/article/1641278` (37 chars) was judged against 127 open forecasts and
    endorsed for 76 of them at relevance 0.7–1.0, with invented justifications — "provides a direct
    statement about Elon Musk tweeting about Daatan by December 31, 2028" for an article that is one
    URL. Five such articles have cost 644 judgments and 247 downstream Oracul runs.

    So the prompt rule above teaches it, and this enforces it: prompt rules are advisory, and this
    verdict gets PERSISTED by news-indexer and can be reused downstream in place of a fresh judgment
    (`reuse_supplied_relevance`), so a confabulated 1.0 does not stay contained. Deterministic and
    free — it also skips the LLM call entirely, which is the cheapest possible way to be right.

    The bar is deliberately the floor and not a length heuristic: ANY two consecutive letters that
    survive pointer-stripping count as content. "מבזק" (4 chars, "newsflash") passes. Deciding
    whether a short-but-real post is substantive enough is the judge's job, not this function's —
    the only question here is whether there is anything at all for it to judge.
    """
    return bool(_LETTER_RUN_RE.search(_POINTER_RE.sub(" ", article_text)))


# What the gate returns instead of asking the model. relevance 0.0 (not the model's 1.0 default) so
# that a caller squaring it for aggregation weight lands on zero either way.
_NO_CONTENT_VERDICT = GatekeeperOutput(
    is_prediction=False,
    reason=(
        "Content-free input: the text carries no assertable proposition of its own (only "
        "links/handles/emoji), so there is nothing to judge against the claim."
    ),
    prediction_count_estimate=0,
    relevance_score=0.0,
)
_NO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


async def check_is_prediction(
    article_text: str,
    source_name: str,
    article_date: str,
    event_name: str,
    short_form: bool = False,
    language: str | None = None,
    model: str | None = None,
    numeric_bar_exception: bool = False,
    flex: bool = False,
    flex_timeout: int | None = None,
    *,
    role: str,
) -> tuple["GatekeeperOutput", dict]:
    """Returns (GatekeeperOutput, usage) where usage has prompt_tokens/completion_tokens/total_tokens.

    `short_form` opts into judging a social-media post on its content rather than its length. It
    defaults to False and only ever APPENDS to the prompt, so the text every existing caller sends
    is byte-for-byte unchanged. Since retro#417 the /forecast path sets it for t.me-host articles,
    matching the /relevance rescue path.

    `language` (retro#417) is an optional caller-supplied hint ("Hebrew", "ru", …) appended to the
    prompt so the model is told the text is non-English instead of having to notice. Also
    append-only; None keeps the prompt unchanged.

    `numeric_bar_exception` (retro#1054) swaps in RELEVANCE_PROMPT_PREFIX, which adds the
    numeric-bar exception to the rejection rule. Only /relevance sets it; False (the default and
    /forecast) sends PROMPT_PREFIX unchanged.

    `flex`/`flex_timeout` (retro#1098) are passed through to `complete_structured`: Vertex Flex
    PayGo with a fallback to the standard tier. Only /relevance sets them, from its own settings;
    the prompt is unaffected.

    `role` (retro#1102 step 3b) is the caller's stage role in pipeline/models.yaml:
    `gatekeeper_batch`, `gatekeeper_forecast` or `relevance`. The call sends that role's params
    and timeout. It has no default, so a caller cannot silently send another lane's.

    Input that carries no proposition is rejected here without an LLM call — see
    `carries_proposition`. That guard sits in front of BOTH callers on purpose: /relevance is the
    path that produced the measured incident, but /forecast judges articles from search providers
    with the same model and has the same failure mode.
    """
    if not carries_proposition(article_text):
        logger.info(
            "gatekeeper: content-free input rejected without an LLM call "
            "(source=%.40s len=%d) — %.80s",
            source_name, len(article_text), article_text.replace("\n", " "),
        )
        return _NO_CONTENT_VERDICT.model_copy(), _NO_USAGE.copy()

    prompt = PROMPT_SUFFIX.format(
        article_text=article_text,
        source_name=source_name,
        article_date=article_date,
        event_name=event_name,
    )
    if short_form:
        prompt += _SHORT_FORM_OVERRIDE
    if language:
        prompt += _LANGUAGE_HINT.format(language=language)
    return await complete_structured(
        model or settings.gatekeeper_model, GatekeeperOutput, prompt,
        timeout=role_timeout_s(role), **role_params(role),  # pipeline/models.yaml
        cached_prefix=RELEVANCE_PROMPT_PREFIX if numeric_bar_exception else PROMPT_PREFIX,
        flex=flex, flex_timeout=flex_timeout,
    )


# ── retro#1099: /relevance short_form through the explicit context cache ──────────────────────


def relevance_short_form_cache(model: str, **kwargs) -> VertexContextCache:
    """The cache that holds the fixed part of the cached short_form prompt for ``model``.

    Its content is exactly what :func:`check_relevance_short_form` relies on: instructor's MD_JSON
    system message for GatekeeperOutput as the system instruction, and
    RELEVANCE_SHORT_FORM_CACHED_TEXT as the first user turn. ``kwargs`` go to VertexContextCache.
    """
    import hashlib

    system_text = md_json_system_message(GatekeeperOutput)
    digest = hashlib.sha256((system_text + RELEVANCE_SHORT_FORM_CACHED_TEXT).encode()).hexdigest()[:12]
    return VertexContextCache(
        model=model, system_text=system_text, user_text=RELEVANCE_SHORT_FORM_CACHED_TEXT,
        display_name=f"relevance-sf-{digest}", **kwargs,
    )


async def check_relevance_short_form(
    article_text: str,
    source_name: str,
    article_date: str,
    event_name: str,
    *,
    cache: VertexContextCache,
    language: str | None = None,
    flex: bool = False,
    flex_timeout: int | None = None,
) -> tuple["GatekeeperOutput", dict, bool]:
    """/relevance's short_form judgment, preferring the cached prompt (retro#1099).

    Returns ``(output, usage, cached)``. ``cached`` is True when the verdict came from the cached
    prompt (RELEVANCE_SHORT_FORM_CACHED_TEXT, its own version) and False when it came from the
    ordinary path, :func:`check_is_prediction` with the v3-r1 prompt, so the caller can report
    which prompt actually ran.

    The ordinary path is taken when the cache has no usable handle (creation failed, or the
    breaker paused it) with the caller's ``flex`` unchanged: exactly the flag-off request. It is
    also taken after a cached call fails for ANY reason, but then on the standard tier only: a
    Flex attempt has already used its timeout once, and a second one would push the request past
    news-indexer's client timeout.
    """
    async def ordinary(flex_: bool) -> tuple["GatekeeperOutput", dict, bool]:
        out, usage = await check_is_prediction(
            article_text=article_text, source_name=source_name, article_date=article_date,
            event_name=event_name, short_form=True, language=language, model=cache.model,
            numeric_bar_exception=True, flex=flex_, flex_timeout=flex_timeout, role="relevance",
        )
        return out, usage, False

    # Read before the `try` below: a registry error in there would count as a cache failure.
    params, timeout = role_params("relevance"), role_timeout_s("relevance")

    if not carries_proposition(article_text):
        return await ordinary(flex)
    name = await cache.handle()
    if name is None:
        return await ordinary(flex)
    try:
        out, usage = await complete_structured_cached(
            cache.model, GatekeeperOutput,
            relevance_short_form_suffix(article_text, source_name, article_date, event_name, language),
            cached_content=name, timeout=timeout, **params,  # pipeline/models.yaml
            flex=flex, flex_timeout=flex_timeout,
        )
    except Exception as exc:  # noqa: BLE001 - logged; answered by the ordinary path below
        rejected = isinstance(exc, CachedContentRejected)
        cache.record_failure(rejected=rejected)
        logger.warning(
            "event=relevance_cache_call_failed rejected=%s err_type=%s err=%.200s",
            rejected, type(exc).__name__, exc,
        )
        return await ordinary(False)
    cache.record_success()
    return out, usage, True

