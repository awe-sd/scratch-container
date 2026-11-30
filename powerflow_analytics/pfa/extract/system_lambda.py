"""ERCOT system lambda: AW.DBO.ERCOTSYSTEMLAMBDA, the one module that queries it.

Grain: (AWDATEID, HE, PRICETYPEID); AWDATEID joins AW.DBO.AWDATE.DATE. HE is hour-ending (checked 2026-11-30:
PRICETYPEID 2 HE n equals the mean of the 5-minute table's stamps in clock hour n-1). PRICETYPEID 2 = real-time,
the hourly mean of AW.DBO.ERCOTSYSTEMLAMBDA5MIN (2025-01-01 on); PRICETYPEID 1 = day-ahead (inferred: a full day is
present on the current date; 2021-04-21 on).
"""
from __future__ import annotations

import pandas as pd

from .. import periods, sf

_DB = "AW"
_LAMBDA = "AW.DBO.ERCOTSYSTEMLAMBDA"
_DATES = "AW.DBO.AWDATE"
REAL_TIME = 2
DAY_AHEAD = 1
YEARS_BACK = 2
MIN_MONTH_SHARE = 0.5  # a year with fewer than this share of the month's hours has no data for the month


def hourly(starts_ends: list[tuple[pd.Timestamp, pd.Timestamp]], price_type: int = REAL_TIME) -> pd.DataFrame:
    """DATE, HE, SYSTEMLAMBDA for the given inclusive date ranges, one query."""
    ranges = " OR ".join(f"(d.DATE >= {sf.quote(a.date())} AND d.DATE <= {sf.quote(b.date())})" for a, b in starts_ends)
    df = sf.query(_DB, f"""
        SELECT d.DATE AS DATE, h.HE AS HE, h.SYSTEMLAMBDA AS SYSTEMLAMBDA
        FROM {_LAMBDA} h JOIN {_DATES} d ON d.AWDATEID = h.AWDATEID
        WHERE h.PRICETYPEID = {int(price_type)} AND ({ranges})""")
    sf.validate_columns(df, ["DATE", "HE", "SYSTEMLAMBDA"], "ERCOTSYSTEMLAMBDA")
    df["DATE"] = pd.to_datetime(df["DATE"])
    df["SYSTEMLAMBDA"] = df["SYSTEMLAMBDA"].astype(float)
    return df


def month_averages(month: str, price_type: int = REAL_TIME) -> dict[str, dict]:
    """{"OnPeak": {...}, "OffPeak": {...}}: average system lambda of the calendar month in the YEARS_BACK years before
    `month`'s year, with keys avg, hours, years (the years that have data). OnPeak = weekday non-holiday HE7-22 (pfa.periods);
    OffPeak = every other hour. avg is None when no year has data."""
    year, mon = periods.parse_month(month)
    ranges, first_of = [], {}
    for y in range(year - YEARS_BACK, year):
        a, b = periods.month_range(f"{y}-{mon:02d}")
        ranges.append((a, b))
        first_of[y] = (b - a).days + 1
    df = hourly(ranges, price_type)
    df["YEAR"] = df["DATE"].dt.year
    have = df.groupby("YEAR").size()
    years = sorted(int(y) for y, n in have.items() if n >= MIN_MONTH_SHARE * 24 * first_of[int(y)])
    df = df[df["YEAR"].isin(years)]
    df["PEAK"] = [periods.hour_class(d, he) == "OnPeak" for d, he in zip(df["DATE"], df["HE"])]
    out = {}
    for name, flag in (("OnPeak", True), ("OffPeak", False)):
        sub = df[df["PEAK"] == flag]
        out[name] = {"avg": float(sub["SYSTEMLAMBDA"].mean()) if len(sub) else None, "hours": int(len(sub)), "years": years}
    return out
