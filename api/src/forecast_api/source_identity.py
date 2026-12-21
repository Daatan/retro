"""One resolution-board source per outlet (retro#1263).

A row's stored source name is the search result's own source, else the URL-derived id, so one
outlet reaches the ledger under several names: another edition's domain (`ynetnews.com`), a
subdomain (`finance.yahoo.com`), or a display name from a search provider (`BBC`). Scored apart,
each name has a thinner record than the outlet, and the outlet's weight depends on which name
an article happened to arrive under. Mark's decision of 2026-12-21: merge them before the
credibility switch.

`canonical_source()` is applied where the board is replayed (`resolution_scorer`) and where it
is looked up with the flag on (`leaderboard.credibility_key`), so both sides agree. The ledger
keeps the raw names, so a change here takes effect at the next rescore, with no re-ingest.

`forecaster._DOMAIN_MAP` is the legacy vault's own outlet map and is left alone; a test keeps
every domain it groups together merged here too. Display names come from the 2026-12-21 ledger.
"""
from __future__ import annotations

from functools import lru_cache

# canonical name -> the other names of the same outlet. The canonical name is the outlet's own
# domain: the one with the longest record on the 2026-12-21 board, or its main domain when none
# is on it yet. Every domain listed (canonical or not) also takes its subdomains:
# `uk.news.yahoo.com` -> `yahoo.com`, `en.globes.co.il` -> `globes.co.il`. Two names of one
# person (a Telegram channel and their own site) are not merged here: that is Mark's call.
OUTLETS: dict[str, tuple[str, ...]] = {
    "ynet.co.il": ("ynetnews.com", "Ynetnews"),
    "aljazeera.com": ("aljazeera.net", "Al Jazeera"),
    "bbc.com": ("bbc.co.uk", "BBC"),
    "cnn.com": ("CNN",),
    "yahoo.com": (),
    "walla.co.il": (),
    "globes.co.il": (),
    "haaretz.com": ("haaretz.co.il",),
    "israelhayom.com": ("israelhayom.co.il",),
    "theguardian.com": ("The Guardian",),
    "dailysabah.com": ("Daily Sabah",),
    "al-monitor.com": ("Al-Monitor",),
    "themedialine.org": ("The Media Line",),
    "washingtonpost.com": ("The Washington Post",),
    "timesofisrael.com": ("The Times of Israel",),
    "reuters.com": ("Reuters",),
}

_EXACT: dict[str, str] = {
    name: canonical for canonical, aliases in OUTLETS.items() for name in (canonical, *aliases)
}
_SUFFIXES: tuple[tuple[str, str], ...] = tuple(
    ("." + name, canonical) for name, canonical in _EXACT.items() if "." in name and " " not in name
)


@lru_cache(maxsize=8192)
def canonical_source(name: str) -> str:
    """The board name of the outlet `name` belongs to; any other name comes back unchanged."""
    if name in _EXACT:
        return _EXACT[name]
    for suffix, canonical in _SUFFIXES:
        if name.endswith(suffix):
            return canonical
    return name
