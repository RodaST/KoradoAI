"""Time periods in questions → air-date ranges.

"Što si govorio ove jeseni?" used to search all 122 episodes, so only 2 of 20
passages came from the autumn even though five autumn episodes covered the
topic. parse_period() turns the common Croatian phrasings into a date range
the search filters on. Rules only, no model call.

Returns (date_from, date_to, label) or None. "Zadnja emisija" is returned as
the sentinel ("latest", ...) because it needs the database; rag resolves it.
"""
from __future__ import annotations

import re
from calendar import monthrange
from datetime import date, timedelta
from typing import Optional, Tuple

Period = Tuple[date, date, str]

_FOLD = str.maketrans("čćžšđ", "cczsd")

# Month stems in the folded (no diacritics) form, with the nominative for labels.
_MONTHS = [
    ("sijec", "siječanj"), ("velj", "veljača"), ("ozuj", "ožujak"), ("trav", "travanj"),
    ("svib", "svibanj"), ("lip", "lipanj"), ("srp", "srpanj"), ("kolov", "kolovoz"),
    ("ruj", "rujan"), ("listop", "listopad"), ("studen", "studeni"), ("prosin", "prosinac"),
]
_MONTH_RE = re.compile(r"\b(" + "|".join(s for s, _ in _MONTHS) + r")[a-z]*\b(?:\s+(20\d\d))?")

_SEASONS = {  # stem -> (first month, last month)
    "proljec": (3, 5), "ljet": (6, 8), "jesen": (9, 11), "zim": (12, 2),
}
_SEASON_RE = re.compile(r"\b(ove|ovog|ovoga|ovaj|prosle|proslog|prosli|ovo|proslo)?\s*(proljec|ljet|jesen|zim)[a-z]*\b(?:\s+(20\d\d))?")

_LATEST_RE = re.compile(r"\b(zadnj|posljednj|najnovij)[a-z]*\s+(emisij|epizod|explor)")
_RECENT_RE = re.compile(r"\b(nedavno|u zadnje vrijeme|zadnje vrijeme|u posljednje vrijeme|ovih dana|ovih tjedana)\b")
_YEAR_RE = re.compile(r"(?<![\d.\-/])(?:u|tijekom|iz|od|za)?\s*(20[2-3]\d)\.?(?:\s*godin[a-z]*)?(?![\d.\-/]*\d)")
_FULL_DATE_RE = re.compile(r"\b\d{1,2}\s*[-./]\s*\d{1,2}\s*[-./]\s*\d{2,4}")


def _season(stem: str, year: int) -> Tuple[date, date]:
    a, b = _SEASONS[stem]
    if a > b:  # winter crosses the new year: Dec of `year - 1` .. Feb of `year`
        return date(year - 1, 12, 1), date(year, 2, monthrange(year, 2)[1])
    return date(year, a, 1), date(year, b, monthrange(year, b)[1])


def parse_period(question: str, today: Optional[date] = None):
    """Return (from, to, label), ("latest", None, label) or None."""
    today = today or date.today()
    q = (question or "").lower().translate(_FOLD)

    if _LATEST_RE.search(q):
        return ("latest", None, "zadnja emisija")

    # A full date ("17.11.2026.") names one episode; the episode-hint path handles it.
    if _FULL_DATE_RE.search(q):
        return None

    m = _SEASON_RE.search(q)
    if m:
        which, stem, year = m.group(1) or "", m.group(2), m.group(3)
        if year:
            y = int(year)
        else:
            # "ove jeseni" = the most recent autumn that has started.
            a, _ = _SEASONS[stem]
            y = today.year if (today.month >= a or (stem == "zim" and today.month <= 2)) else today.year - 1
            if stem == "zim" and today.month == 12:
                y = today.year + 1
            if which.startswith("prosl"):
                y -= 1
        d0, d1 = _season(stem, y)
        return (d0, min(d1, today), f"{stem} {y}")

    m = _MONTH_RE.search(q)
    if m:
        idx = next(i for i, (s, _) in enumerate(_MONTHS) if m.group(1) == s) + 1
        y = int(m.group(2)) if m.group(2) else (today.year if idx <= today.month else today.year - 1)
        return (date(y, idx, 1), date(y, idx, monthrange(y, idx)[1]), f"{_MONTHS[idx - 1][1]} {y}")

    if re.search(r"\b(ovaj|ovog|ovoga|ovom)\s+mjesec", q):
        return (today.replace(day=1), today, "ovaj mjesec")
    if re.search(r"\b(prosli|proslog|proslom)\s+mjesec", q):
        last = today.replace(day=1) - timedelta(days=1)
        return (last.replace(day=1), last, "prošli mjesec")
    if re.search(r"\b(ove|ovoj|ovu)\s+godin", q):
        return (date(today.year, 1, 1), today, f"{today.year}")
    if re.search(r"\b(prosle|proslu|prosloj)\s+godin", q):
        y = today.year - 1
        return (date(y, 1, 1), date(y, 12, 31), f"{y}")
    if _RECENT_RE.search(q):
        return (today - timedelta(days=90), today, "zadnja tri mjeseca")

    m = re.search(r"\bod\s+(20[2-3]\d)\.?(?:\s*godin[a-z]*)?\s*(?:do\s+(danas|sad|sada|(20[2-3]\d)))?", q)
    if m and (m.group(2) or re.search(r"do\s+(danas|sad)", q)):
        y0 = int(m.group(1))
        y1 = int(m.group(3)) if m.group(3) else today.year
        end = today if not m.group(3) else date(y1, 12, 31)
        if 2020 <= y0 <= y1 <= today.year:
            return (date(y0, 1, 1), min(end, today), f"{y0}–{'danas' if not m.group(3) else y1}")

    m = _YEAR_RE.search(q)
    if m:
        y = int(m.group(1))
        if 2020 <= y <= today.year:
            return (date(y, 1, 1), date(y, 12, 31), f"{y}")
    return None
