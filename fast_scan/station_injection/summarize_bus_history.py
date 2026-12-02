#!/usr/bin/env python
"""Combine the monthly outputs of run_bus_injection_history.py into station_summary_all.csv, stationkv_summary_all.csv,
exceptions_all.csv and SUMMARY.md (all under --out). Reads files only, no database.

  uv run python fast_scan/station_injection/summarize_bus_history.py
"""
import argparse
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import run_bus_injection_history as run  # noqa: E402


def read_all(out, stem, **kw):
    frames = []
    for p in sorted(Path(out).glob(f"{stem}_[0-9][0-9][0-9][0-9][0-9][0-9].csv")):
        df = pd.read_csv(p, dtype={"STATION": str}, **kw)
        df["MONTH"] = p.stem.rsplit("_", 1)[1]
        frames.append(df)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def finish(df):
    df = df.copy()
    df["MEAN_DIFF"] = df.SUM_DIFF / df.ROWS_TOTAL
    df["MEAN_ABS_DIFF"] = df.SUM_ABS_DIFF / df.ROWS_TOTAL
    df["SHARE_WITHIN_1MW"] = df.ROWS_WITHIN_1MW / df.ROWS_TOTAL
    return df


def combine(out, stem, keys):
    m = read_all(out, stem, parse_dates=["FIRST_UNEXPLAINED_TS", "LAST_UNEXPLAINED_TS"])
    if m.empty:
        return m, m
    allm = finish(run.merge_summaries([m.drop(columns="MONTH")], keys))
    m["YEAR"] = m.MONTH.str[:4]
    return allm, m


def pct(a, b):
    return f"{100.0 * a / b:.4f}%" if b else "n/a"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(run.DEFAULT_OUT))
    a = ap.parse_args()
    out = Path(a.out)
    log = run.read_log(out)
    ok = log[log.status == "OK"].copy()
    st_all, st_m = combine(out, "station_summary", ["STATION"])
    kv_all, kv_m = combine(out, "stationkv_summary", ["STATION", "KV"])
    st_all.to_csv(out / "station_summary_all.csv", index=False)
    kv_all.to_csv(out / "stationkv_summary_all.csv", index=False)
    exc = read_all(out, "exceptions", parse_dates=["TS"])
    exc.to_csv(out / "exceptions_all.csv", index=False)

    L = ["# Bus-level injection vs ERCOTSTATIONINJECTION, full history", ""]
    L.append(f"Months OK: {len(ok)}; failed or missing: {len(log) - len(ok)}. Range {ok.start.min()} .. {ok.end.max()}.")
    L.append("Compared rows are (station, hour) or (station, kV, hour) at stamps present in BOTH tables; a row present in only one table counts as a "
             "difference against 0 MW (within 1 MW if it is smaller than that).")
    L += ["", "## Totals by year", "", "| year | station-hours | within 1 MW | share | unexplained | station-kV-hours | within 1 MW | share | unexplained |", "|---|---|---|---|---|---|---|---|---|"]
    for y, g in sorted(st_m.groupby("YEAR")):
        k = kv_m[kv_m.YEAR == y]
        L.append(f"| {y} | {g.ROWS_TOTAL.sum():,} | {g.ROWS_WITHIN_1MW.sum():,} | {pct(g.ROWS_WITHIN_1MW.sum(), g.ROWS_TOTAL.sum())} | {g.ROWS_UNEXPLAINED.sum():,} | "
                 f"{k.ROWS_TOTAL.sum():,} | {k.ROWS_WITHIN_1MW.sum():,} | {pct(k.ROWS_WITHIN_1MW.sum(), k.ROWS_TOTAL.sum())} | {k.ROWS_UNEXPLAINED.sum():,} |")
    L.append(f"| all | {st_m.ROWS_TOTAL.sum():,} | {st_m.ROWS_WITHIN_1MW.sum():,} | {pct(st_m.ROWS_WITHIN_1MW.sum(), st_m.ROWS_TOTAL.sum())} | {st_m.ROWS_UNEXPLAINED.sum():,} | "
             f"{kv_m.ROWS_TOTAL.sum():,} | {kv_m.ROWS_WITHIN_1MW.sum():,} | {pct(kv_m.ROWS_WITHIN_1MW.sum(), kv_m.ROWS_TOTAL.sum())} | {kv_m.ROWS_UNEXPLAINED.sum():,} |")
    L.append(f"\nRows present in only one table: station only-bus {int(st_m.ROWS_ONLY_BUS.sum()):,}, only-old {int(st_m.ROWS_ONLY_OLD.sum()):,}; "
             f"station-kV only-bus {int(kv_m.ROWS_ONLY_BUS.sum()):,}, only-old {int(kv_m.ROWS_ONLY_OLD.sum()):,}.")

    if len(exc):
        L += ["", "## Differences above 1 MW by class and cause", "", "| grain | class | reasons | rows | sum abs diff MW | sum abs residual MW |", "|---|---|---|---|---|---|"]
        exc["REASONS"] = exc.REASONS.fillna("")
        for (g, c, r), x in exc.groupby(["GRAIN", "CAUSE_CLASS", "REASONS"]):
            L.append(f"| {g} | {c} | {r or '-'} | {len(x):,} | {x.DIFF_MW.abs().sum():,.0f} | {x.RESID_MW.abs().sum():,.0f} |")

    un = st_all[st_all.ROWS_UNEXPLAINED > 0].sort_values("SUM_ABS_RESID_UNEXPLAINED", ascending=False)
    L += ["", "## Stations with unexplained residual above 1 MW (station grain), ranked by total |residual|", ""]
    if un.empty:
        L.append("None.")
    else:
        L += ["| station | unexplained hours | total abs residual MW | max abs residual MW | first | last | devices not booked by old loader in those hours |", "|---|---|---|---|---|---|---|"]
        for r in un.head(60).itertuples():
            L.append(f"| {r.STATION} | {r.ROWS_UNEXPLAINED} | {r.SUM_ABS_RESID_UNEXPLAINED:,.0f} | {r.MAX_ABS_RESID_UNEXPLAINED:,.1f} | {r.FIRST_UNEXPLAINED_TS} | {r.LAST_UNEXPLAINED_TS} | {str(r.UNEXPLAINED_DEVICES)[:80]} |")
        L.append(f"\n{len(un)} stations in total (station_summary_all.csv).")
    unk = kv_all[kv_all.ROWS_UNEXPLAINED > 0].sort_values("SUM_ABS_RESID_UNEXPLAINED", ascending=False)
    L += ["", "## Station-kV cells with unexplained residual, top 40", ""]
    if unk.empty:
        L.append("None.")
    else:
        L += ["| station | kV | unexplained hours | total abs residual MW | first | last |", "|---|---|---|---|---|---|"]
        for r in unk.head(40).itertuples():
            L.append(f"| {r.STATION} | {r.KV} | {r.ROWS_UNEXPLAINED} | {r.SUM_ABS_RESID_UNEXPLAINED:,.0f} | {r.FIRST_UNEXPLAINED_TS} | {r.LAST_UNEXPLAINED_TS} |")
        L.append(f"\n{len(unk)} station-kV cells in total.")

    L += ["", "## Months with a stamp-set difference or no bus data", ""]
    odd = ok[(ok.bus_rows_from_legs == 0) | (ok.ts_bus_only > 0) | (ok.ts_old_only > 0)]
    if odd.empty:
        L.append("None.")
    else:
        L += ["| month | stamps bus | stamps old | both | bus only | old only | bus rows |", "|---|---|---|---|---|---|---|"]
        for r in odd.itertuples():
            L.append(f"| {r.month} | {r.ts_bus} | {r.ts_old} | {r.ts_both} | {r.ts_bus_only} | {r.ts_old_only} | {r.bus_rows_from_legs:,} |")

    L += ["", "## Dropped flow (no bus for a device end)", ""]
    dr = ok[(ok.dropped_nomap_rows > 0) | (ok.dropped_nullend_rows > 0)]
    L.append(f"Months with any dropped flow: {len(dr)} of {len(ok)}; months whose loader result would start WARN (worst snapshot > 1 MW): {int((ok.worst_snapshot_mw > 1).sum())}.")
    d = read_all(out, "dropped")
    if len(d):
        g = d.groupby(["DEVICE", "KIND"]).agg(snapshots=("TS", "nunique"), sum_abs_mw=("DMW", "sum"), first=("TS", "min"), last=("TS", "max"), month_n=("MONTH", "nunique")).reset_index()
        g = g.sort_values("sum_abs_mw", ascending=False).head(25)
        L += ["", "| device | kind | snapshots | months | sum abs MW | first | last |", "|---|---|---|---|---|---|---|"]
        for r in g.itertuples():
            L.append(f"| {r.DEVICE} | {r.KIND} | {r.snapshots} | {r.month_n} | {r.sum_abs_mw:,.0f} | {r.first} | {r.last} |")

    L += ["", "## Run", "", f"Wall seconds summed over months: {ok.seconds.sum():,.0f}; bus CSV total {ok.csv_bytes.sum() / 1e9:.2f} GB; bus rows {int(ok.bus_rows_from_legs.sum()):,}; max peak RSS {ok.peak_rss_mb.max():.0f} MB.",
          "Bus rows streamed to CSV equal the bus rows implied by the legs query in every month: "
          + str(bool(((ok.bus_rows_csv.astype(str) == ok.bus_rows_from_legs.astype(str)) | (ok.bus_csv == 0)).all())) + "."]
    (out / "SUMMARY.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
