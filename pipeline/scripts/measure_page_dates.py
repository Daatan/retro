"""How often does a stored article date differ from the page's own? (retro#1310)

Read-only: reads a CSV, fetches each page once, prints a report. It writes no file
and talks to no database or service other than the pages themselves.

Input: CSV with a header naming ``url``, ``published_date`` (the stored date,
``YYYY-MM-DD`` with or without a time) and ``provider``::

    url,published_date,provider
    https://news.example/a/senate-vote,2026-12-27,serpapi

Run from ``pipeline/``::

    uv run python scripts/measure_page_dates.py rows.csv --provider serpapi

The page date is ``tm.article_fetch.fetch_page_date``: what the page's markup states,
never a guess from its text. A gap is stored minus page, in days: positive means
the stored date makes the article look newer than the page says it is.
"""

import argparse
import csv
import sys
import time
from collections import Counter
from datetime import date
from urllib.parse import urlsplit

from tm.article_fetch import PageDate, fetch_page_date

THRESHOLDS = (1, 3, 7)


def parse_day(raw: str) -> date | None:
    try:
        return date.fromisoformat((raw or "").strip()[:10])
    except ValueError:
        return None


def read_rows(path: str, provider: str | None) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = {"url", "published_date", "provider"} - set(reader.fieldnames or [])
        if missing:
            raise SystemExit(f"input lacks column(s): {', '.join(sorted(missing))}")
        rows = list(reader)
    if provider:
        rows = [r for r in rows if (r["provider"] or "").strip().lower() == provider.lower()]
    return rows


def measure(rows: list[dict], *, limit: int, timeout: float, delay: float,
            sleep=time.sleep, progress=None) -> dict:
    """Check up to ``limit`` distinct pages, one at a time, ``delay`` seconds apart."""
    counts: Counter[str] = Counter()
    gaps: list[tuple[int, str, str, str, str]] = []  # (gap, stored, page, provider, url)
    pages: dict[str, PageDate] = {}
    for row in rows:
        url = (row["url"] or "").strip()
        stored = parse_day(row["published_date"])
        if urlsplit(url).scheme not in ("http", "https"):
            counts["bad_url"] += 1
            continue
        if stored is None:
            counts["bad_stored_date"] += 1
            continue
        if url not in pages:
            if len(pages) >= limit:
                counts["over_limit"] += 1
                continue
            if pages:
                sleep(delay)
            pages[url] = fetch_page_date(url, timeout=timeout)
            if progress:
                progress(f"{len(pages)} {pages[url].status} {url}")
        page = pages[url]
        day = parse_day(page.date or "")
        if day is None:
            counts["no_date" if page.status == "dated" else page.status] += 1
            continue
        counts["checked"] += 1
        gaps.append(((stored - day).days, stored.isoformat(), day.isoformat(),
                     (row["provider"] or "").strip(), url))
    return {"rows": len(rows), "counts": counts, "gaps": gaps}


def report(result: dict, *, top: int) -> str:
    counts, gaps = result["counts"], result["gaps"]
    checked = counts["checked"]
    lines = [
        f"rows read: {result['rows']}",
        f"checked (page states a date): {checked}",
        "not checked:",
    ]
    for key, label in (("refused", "page refused"), ("no_date", "page states no date"),
                       ("failed", "fetch failed"), ("bad_url", "bad URL"),
                       ("bad_stored_date", "unreadable stored date"),
                       ("over_limit", "over --limit")):
        lines.append(f"  {label}: {counts[key]}")
    lines.append("differ, among checked (stored later / stored earlier):")
    for n in THRESHOLDS:
        later = sum(g[0] > n for g in gaps)
        earlier = sum(g[0] < -n for g in gaps)
        share = f"{(later + earlier) / checked:.1%}" if checked else "n/a"
        lines.append(f"  more than {n} day(s): {later + earlier} ({share}) = {later} / {earlier}")
    largest = sorted((g for g in gaps if g[0]), key=lambda g: -abs(g[0]))[:top]
    lines.append(f"largest gaps (days, stored, page, provider, url), top {top}:")
    lines += [f"  {g[0]:+d}  {g[1]}  {g[2]}  {g[3]}  {g[4]}" for g in largest] or ["  none"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("input", help="CSV: url,published_date,provider")
    ap.add_argument("--provider", help="only rows with this provider")
    ap.add_argument("--limit", type=int, default=200, help="most pages to fetch (default 200)")
    ap.add_argument("--timeout", type=float, default=10.0, help="seconds per network operation (default 10)")
    ap.add_argument("--delay", type=float, default=2.0, help="pause between fetches, seconds (default 2)")
    ap.add_argument("--top", type=int, default=15, help="largest gaps to list (default 15)")
    args = ap.parse_args(argv)
    result = measure(
        read_rows(args.input, args.provider), limit=args.limit, timeout=args.timeout,
        delay=args.delay, progress=lambda line: print(line, file=sys.stderr),
    )
    print(report(result, top=args.top))


if __name__ == "__main__":
    main()
