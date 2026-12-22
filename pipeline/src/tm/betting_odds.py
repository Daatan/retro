"""Betting prices to probabilities, in code (retro#1252).

The extractor used to read ``+270`` as "the favourite" and store a stance of +0.3 (65%), while
the price means 27%. The model now only copies the price; this module does the arithmetic.

The result is the price's raw implied probability. It includes the bookmaker's margin, so the
true chance is a little lower; removing the margin needs every price in the market.
"""
from __future__ import annotations

import re
from typing import Optional

_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_DASHES = re.compile("[\u2010-\u2015\u2212\ufe63\uff0d]")

# "+270", "-210", and "210-" as Hebrew text writes it.
_AMERICAN = re.compile(r"([+-])(\d{3,6})|(\d{3,6})([+-])")
_FRACTIONAL = re.compile(r"(\d{1,4})\s*(?:/|-to-|\s+to\s+|-)\s*(\d{1,3})", re.IGNORECASE)
_DECIMAL = re.compile(r"\d{1,4}\.\d{1,3}")


def _clean(text: str) -> str:
    text = _DASHES.sub("-", _INVISIBLE.sub("", text)).replace("\uff0b", "+")
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)  # +15,000
    return re.sub(r"(?<=\d),(?=\d)", ".", text)  # 3,70


def _american(match: re.Match[str]) -> tuple[str, int]:
    return match.group(1) or match.group(4), int(match.group(2) or match.group(3))


def implied_probability(price: Optional[str]) -> Optional[float]:
    """The probability a betting price implies, or None when it is not a readable price.

    American (``+270``), fractional (``5/2``, ``5-2``, ``5 to 2``) and decimal (``3.70``). A bare
    integer is refused: ``270`` could be either sign.
    """
    if not price:
        return None
    text = _clean(price).strip()
    if m := _AMERICAN.fullmatch(text):
        sign, n = _american(m)
        if n < 100:
            return None
        return 100 / (n + 100) if sign == "+" else n / (n + 100)
    if m := _FRACTIONAL.fullmatch(text):
        against, stake = int(m.group(1)), int(m.group(2))
        return stake / (against + stake) if against and stake else None
    if _DECIMAL.fullmatch(text):
        decimal = float(text)
        return 1 / decimal if decimal > 1 else None
    return None


def quote_states_price(quote: Optional[str], price: str) -> bool:
    """Whether the quoted passage contains this price, with the same sign.

    The model copies the price, so a price the passage does not contain was invented or converted.
    """
    if not quote:
        return False
    text, wanted = _clean(quote), _clean(price).strip()
    if m := _AMERICAN.fullmatch(wanted):
        # A sign next to another digit is a range or a score ("100-210"), not a price.
        found = re.finditer(r"(?<![\d.])(?:([+-])(\d{3,6})(?![\d.]\d|\d)|(\d{3,6})([+-])(?!\d))", text)
        return _american(m) in {_american(f) for f in found}
    if m := _FRACTIONAL.fullmatch(wanted):
        pair = rf"(?<![\d.]){m.group(1)}\s*(?:/|-to-|\s+to\s+|-)\s*{m.group(2)}(?!\d)"
        return re.search(pair, text, re.IGNORECASE) is not None
    return re.search(rf"(?<![\d.]){re.escape(wanted)}(?!\d)", text) is not None
