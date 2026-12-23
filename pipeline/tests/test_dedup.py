"""`tm.dedup`: when the batch pipeline reuses one article's extraction for another (retro#1220).

A false match files another article's predictions under this article's source.
"""
import json

import pytest

from tm.dedup import HAMMING_THRESHOLD, SimhashIndex, hamming, simhash

ENGLISH = (
    "The finance ministry said on Tuesday that the budget will be brought to a vote before the end "
    "of March, after weeks of talks between the coalition parties over defence spending and new "
    "taxes on banks, while the opposition promised to vote against every clause of the bill."
)
HEBREW = (
    "משרד האוצר הודיע ביום שלישי כי התקציב יובא להצבעה לפני סוף מרץ, אחרי שבועות של שיחות בין "
    "מפלגות הקואליציה על תקציב הביטחון ועל מסים חדשים על הבנקים, והאופוזיציה הבטיחה להצביע נגד"
)
HEBREW_OTHER = (
    "נבחרת ישראל בכדורסל ניצחה אמש את יוון במשחק הכנה לקראת אליפות אירופה, והמאמן אמר כי הקבוצה "
    "עדיין צריכה לשפר את ההגנה ואת הקליעה מחוץ לקשת לפני המשחק הראשון בטורניר בשבוע הבא"
)
RUSSIAN = (
    "Министерство финансов сообщило во вторник, что бюджет вынесут на голосование до конца марта "
    "после нескольких недель переговоров между партиями коалиции о расходах на оборону"
)
RUSSIAN_OTHER = (
    "Сборная Израиля по баскетболу вчера обыграла Грецию в товарищеском матче, а тренер сказал, что "
    "команде ещё нужно улучшить защиту перед первой игрой турнира на следующей неделе"
)


def _index(tmp_path, *articles):
    idx = SimhashIndex(tmp_path)
    for art_hash, text in articles:
        idx.add(art_hash, text)
    return idx


@pytest.mark.parametrize("text", [ENGLISH, HEBREW, RUSSIAN], ids=["en", "he", "ru"])
def test_the_same_text_is_found_whatever_its_case_and_punctuation(tmp_path, text):
    idx = _index(tmp_path, ("canonical", text))
    assert idx.find_near_duplicate(text.upper().replace(",", " -")) == "canonical"


@pytest.mark.parametrize(
    "stored, new",
    [(HEBREW, HEBREW_OTHER), (RUSSIAN, RUSSIAN_OTHER), (HEBREW, RUSSIAN), (ENGLISH, HEBREW)],
    ids=["he-he", "ru-ru", "he-ru", "en-he"],
)
def test_a_different_article_is_not_a_duplicate(tmp_path, stored, new):
    assert _index(tmp_path, ("canonical", stored)).find_near_duplicate(new) is None


@pytest.mark.parametrize("empty", ["", "two words", "!!! ... ---"])
def test_text_without_shingles_never_matches_or_is_stored(tmp_path, empty):
    idx = _index(tmp_path, ("empty", empty))
    assert idx.find_near_duplicate("") is None
    idx.save()
    assert not (tmp_path / "simhash_index.json").exists()


def test_the_zero_fingerprint_already_on_disk_is_ignored(tmp_path):
    """The live index holds one, left by the old tokenizer."""
    (tmp_path / "simhash_index.json").write_text(json.dumps({"0" * 16: "old"}))
    idx = SimhashIndex(tmp_path)
    assert idx.find_near_duplicate(HEBREW) is None
    assert idx.find_near_duplicate("") is None


def test_ascii_fingerprints_match_the_ones_already_stored():
    """A tokenizer change that moved these would silently orphan the live index."""
    assert simhash("Netanyahu's coalition faces a budget vote by March 31.") == 0xC08581C0360A80C9


def test_the_threshold_is_inclusive(tmp_path):
    h = simhash(ENGLISH)
    for flipped, expected in ((HAMMING_THRESHOLD, "canonical"), (HAMMING_THRESHOLD + 1, None)):
        stored = h ^ ((1 << flipped) - 1)
        assert hamming(h, stored) == flipped
        (tmp_path / "simhash_index.json").write_text(json.dumps({format(stored, "016x"): "canonical"}))
        assert SimhashIndex(tmp_path).find_near_duplicate(ENGLISH) == expected


def test_saved_index_is_read_back(tmp_path):
    _index(tmp_path, ("a", ENGLISH), ("b", HEBREW)).save()
    again = SimhashIndex(tmp_path)
    assert again.find_near_duplicate(ENGLISH) == "a"
    assert again.find_near_duplicate(HEBREW) == "b"


def test_a_corrupt_index_starts_empty(tmp_path):
    (tmp_path / "simhash_index.json").write_text("{not json")
    assert SimhashIndex(tmp_path).find_near_duplicate(ENGLISH) is None
