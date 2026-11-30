"""SCED offers: AW.DBO.ISOERCOTSCEDGEN (resource dimension) and ISOERCOTSCEDGENRESOURCE (one row per resource and
SCED snapshot), the one module that queries them.

ISOERCOTSCEDGENRESOURCE.TIMESTAMP is the SCED run time, hour-BEGINNING like the 5-minute system lambda (HE = hour + 1;
15-minute snapshots through 2025, 5-minute from 2025-12), published with a ~60-day lag, with rows only for committed
resources. The energy offer curve is CURVEMW1..15 / CURVEPRICE1..15 (unused points NULL); there is no LMP column.
RESOURCENAME equals GENUNITSCEDNAME.NAME (with the trailing unit index).

The tool's one offer price per unit is the offer-curve price at the unit's BASEPOINT (linear between curve points),
averaged over the intervals with BASEPOINT > 0 in the month and peak class.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .. import periods, sf

_DB = "AW"
_GEN = "AW.DBO.ISOERCOTSCEDGEN"
_RES = "AW.DBO.ISOERCOTSCEDGENRESOURCE"
N_POINTS = 15
YEARS_BACK = 2
RECENT_DAYS = 60
_CURVE = ",".join(f"CURVEMW{i}, CURVEPRICE{i}" for i in range(1, N_POINTS + 1))


def resource_ids(names: list[str]) -> pd.DataFrame:
    """RESOURCENAME, GENID for the listed SCED resource names."""
    names = sorted({str(n) for n in names if isinstance(n, str) and n})
    if not names:
        return pd.DataFrame(columns=["RESOURCENAME", "GENID"])
    df = sf.query(_DB, f"SELECT RESOURCENAME, GENID FROM {_GEN} WHERE RESOURCENAME IN ({','.join(sf.quote(n) for n in names)})")
    sf.validate_columns(df, ["RESOURCENAME", "GENID"], "ISOERCOTSCEDGEN")
    return df.drop_duplicates("RESOURCENAME")


def interval_rows(genids: list[int], ranges: list[tuple[pd.Timestamp, pd.Timestamp]]) -> pd.DataFrame:
    """TIMESTAMP, GENID, BASEPOINT and the offer curve for committed intervals (BASEPOINT > 0) of the listed
    resources in the half-open date ranges [a, b); scoped by GENID and TIMESTAMP."""
    if not genids or not ranges:
        return pd.DataFrame()
    ids = ",".join(str(int(g)) for g in sorted(set(genids)))
    rng = " OR ".join(f"(TIMESTAMP >= {sf.quote(a.date())} AND TIMESTAMP < {sf.quote(b.date())})" for a, b in ranges)
    df = sf.query(_DB, f"""
        SELECT TIMESTAMP, GENID, BASEPOINT, {_CURVE}
        FROM {_RES}
        WHERE GENID IN ({ids}) AND BASEPOINT > 0 AND ({rng})""")
    sf.validate_columns(df, ["TIMESTAMP", "GENID", "BASEPOINT", "CURVEMW1", "CURVEPRICE1"], "ISOERCOTSCEDGENRESOURCE")
    df["TIMESTAMP"] = pd.to_datetime(df["TIMESTAMP"])
    return df


def latest_stamps(genids: list[int], not_after: pd.Timestamp, not_before: pd.Timestamp) -> pd.DataFrame:
    """GENID, LAST (newest committed TIMESTAMP in [not_before, not_after)) for the listed resources."""
    if not genids:
        return pd.DataFrame(columns=["GENID", "LAST"])
    ids = ",".join(str(int(g)) for g in sorted(set(genids)))
    df = sf.query(_DB, f"""
        SELECT GENID, MAX(TIMESTAMP) AS LAST FROM {_RES}
        WHERE GENID IN ({ids}) AND BASEPOINT > 0
          AND TIMESTAMP >= {sf.quote(not_before.date())} AND TIMESTAMP < {sf.quote(not_after.date())}
        GROUP BY GENID""")
    df["LAST"] = pd.to_datetime(df["LAST"])
    return df


def price_at_basepoint(mw: np.ndarray, price: np.ndarray, basepoint: float) -> float:
    """Offer price at `basepoint` on one curve (NaN points dropped): linear between points, the first price at or
    below the first point's MW, the last price above the last point; at a vertical step the lower price."""
    ok = ~(np.isnan(mw) | np.isnan(price))
    mw, price = mw[ok], price[ok]
    if len(mw) == 0:
        return float("nan")
    if basepoint <= mw[0]:
        return float(price[0])
    for i in range(1, len(mw)):
        if basepoint <= mw[i]:
            if mw[i] == mw[i - 1]:
                return float(price[i - 1])
            return float(price[i - 1] + (price[i] - price[i - 1]) * (basepoint - mw[i - 1]) / (mw[i] - mw[i - 1]))
    return float(price[-1])


def add_basepoint_price(rows: pd.DataFrame) -> pd.DataFrame:
    """rows plus OFFER (offer price at BASEPOINT) and PEAK (True = weekday non-holiday HE7-22; stamp is hour-beginning)."""
    if rows.empty:
        return pd.DataFrame(columns=["TIMESTAMP", "GENID", "BASEPOINT", "OFFER", "PEAK"])
    out = rows.copy()
    mw = out[[f"CURVEMW{i}" for i in range(1, N_POINTS + 1)]].to_numpy(float)
    pr = out[[f"CURVEPRICE{i}" for i in range(1, N_POINTS + 1)]].to_numpy(float)
    bp = out["BASEPOINT"].to_numpy(float)
    out["OFFER"] = [price_at_basepoint(mw[i], pr[i], bp[i]) for i in range(len(out))]
    out["PEAK"] = (periods.fastscan_hour_class(out["TIMESTAMP"]) == "OnPeak").to_numpy()
    return out[["TIMESTAMP", "GENID", "BASEPOINT", "OFFER", "PEAK"]].dropna(subset=["OFFER"])


def simple_average_price(rows: pd.DataFrame) -> pd.Series:
    """Per GENID: the simple mean of all non-null offer-curve prices across curve points and the given intervals
    (the alternative definition, kept for comparison; not used by the tool)."""
    pr = rows[[f"CURVEPRICE{i}" for i in range(1, N_POINTS + 1)]]
    per_row = pd.DataFrame({"GENID": rows["GENID"], "S": pr.sum(axis=1, skipna=True), "N": pr.notna().sum(axis=1)})
    g = per_row.groupby("GENID")[["S", "N"]].sum()
    return g["S"] / g["N"]


def average_offers(names: list[str], month: str) -> pd.DataFrame:
    """One offer price per resource and peak class: RESOURCE, PEAK ("OnPeak"/"OffPeak"), OFFER ($/MWh), N (intervals), SOURCE.

    SOURCE "SCED <Mon> <years> on-peak" averages the calendar month of the YEARS_BACK years before `month`'s year; a
    resource without intervals there in that class falls back to the 60 days up to its newest committed interval in
    the two years before the month ("SCED last 60d <from>..<to> on-peak"); a resource with neither is absent."""
    ids = resource_ids(names)
    cols = ["RESOURCE", "PEAK", "OFFER", "N", "SOURCE"]
    if ids.empty:
        return pd.DataFrame(columns=cols)
    year, mon = periods.parse_month(month)
    ranges = [(a, b + pd.Timedelta(days=1)) for a, b in (periods.month_range(f"{y}-{mon:02d}") for y in range(year - YEARS_BACK, year))]
    by_id = ids.set_index("GENID")["RESOURCENAME"]
    raw = interval_rows(list(by_id.index), ranges)
    rows = add_basepoint_price(raw) if len(raw) else pd.DataFrame(columns=["TIMESTAMP", "GENID", "BASEPOINT", "OFFER", "PEAK"])
    out = []

    def add(gid, flag, g, source):
        out.append({"RESOURCE": by_id[int(gid)], "PEAK": "OnPeak" if flag else "OffPeak", "OFFER": float(g["OFFER"].mean()),
                    "N": len(g), "SOURCE": source})

    for (gid, flag), g in rows.groupby(["GENID", "PEAK"]):
        yrs = ", ".join(str(y) for y in sorted(g["TIMESTAMP"].dt.year.unique()))
        add(gid, flag, g, f"SCED {periods.month_label(month)} {yrs} {'on' if flag else 'off'}-peak")
    have = {(o["RESOURCE"], o["PEAK"]) for o in out}
    missing = [g for g in by_id.index if any((by_id[g], p) not in have for p in ("OnPeak", "OffPeak"))]
    if missing:
        last = latest_stamps(missing, pd.Timestamp(year=year, month=mon, day=1), ranges[0][0])
        for _, r in last.iterrows():
            end = r["LAST"].normalize() + pd.Timedelta(days=1)
            start = end - pd.Timedelta(days=RECENT_DAYS)
            recent = add_basepoint_price(interval_rows([int(r["GENID"])], [(start, end)]))
            for flag in (True, False):
                name, key = by_id[int(r["GENID"])], "OnPeak" if flag else "OffPeak"
                g = recent[recent["PEAK"] == flag]
                if (name, key) not in have and len(g):
                    add(r["GENID"], flag, g, f"SCED last {RECENT_DAYS}d {start.date()}..{(end - pd.Timedelta(days=1)).date()} {'on' if flag else 'off'}-peak")
    return pd.DataFrame(out, columns=cols)
