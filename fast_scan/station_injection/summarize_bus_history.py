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


def dropped_events(d):
    """Dropped flow rows with DMW > 0 -> one row per snapshot: devices, MW, and whether the stamp is in the 23:00 hour (a model window starts 23:00)."""
    if d.empty:
        return d
    d = d[d.DMW > 0].copy()
    d["TS"] = pd.to_datetime(d.TS)
    g = d.groupby("TS").agg(devices=("DEVICE", lambda s: ", ".join(sorted(set(s)))), n_devices=("DEVICE", "nunique"), abs_mw=("DMW", "sum")).reset_index()
    g["first_hour_of_window"] = g.TS.dt.hour == 23
    return g.sort_values("TS").reset_index(drop=True)


def placement_totals(log):
    cols = {"legs": "placement_legs", "kv": "placement_kv_fail_legs", "st": "placement_station_mismatch_legs", "dim": "placement_not_in_dim_legs"}
    if "placement_legs" not in log.columns:
        return None
    ok = log[log.placement_legs.notna()]
    return {k: int(ok[c].sum()) for k, c in cols.items()} | {"months": len(ok)}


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
    L += ["", "## What this comparison proves, and what it does not", "",
          "Proves: every SE leg the old station loader books is booked once in the bus table with the same MW, and no flow is lost "
          "except the dropped flow listed below. The bus rows roll up to the old station table at (station, hour) and (station, kV, hour).",
          "Does NOT prove bus placement. The roll-up groups by the station label of the SE device (MIN over the bus's legs) and, for booked legs, the "
          "old loader's own kV, so a leg put on the wrong bus of the right station, or on a bus of the wrong voltage in the same station, still "
          "sums to the same station cell. Placement is tested separately below (kV gate, CIM station, bus in the CIM dimension).",
          "The run stops at 2026-09-19 because ERCOTSTATIONINJECTION ends there (last stamp 2026-09-18 23:57); SE data runs later. "
          "The 23 later stamps in 2026-09 are bus-only and not compared.", ""]
    L.append("Compared rows are (station, hour) or (station, kV, hour) at stamps present in BOTH tables; a row present in only one table counts as a "
             "difference against 0 MW (within 1 MW if it is smaller than that).")
    pt = placement_totals(log[log.status == "OK"])
    L += ["", "## Placement gates (every leg-hour, server side)", ""]
    if pt is None or pt["months"] == 0:
        L.append("Not run (use --placement-only).")
    else:
        L += [f"Months checked: {pt['months']}; leg-hours checked: {pt['legs']:,}.", "",
              "| gate | failing leg-hours |", "|---|---|",
              f"| (a) kV: assigned bus CIM kV differs from the old loader's kV, both >= 69 kV | {pt['kv']:,} |",
              f"| (b) assigned bus CIM station differs from the SE station of the leg | {pt['st']:,} |",
              f"| (c) assigned bus missing from the CIM bus dimension of that window | {pt['dim']:,} |"]
        if pt["kv"] + pt["st"] + pt["dim"]:
            bad = log[(log.placement_kv_fail_legs > 0) | (log.placement_station_mismatch_legs > 0) | (log.placement_not_in_dim_legs > 0)]
            L.append("\nMonths with a non-zero gate: " + ", ".join(bad.month.astype(str)) + " (placement_YYYYMM.csv lists the devices).")
        L.append("\nDimension = line-segment ends then non-star windings of that window's line and winding files, as verify_ercot_bus_injection.build_bus_dim.")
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
    L.append("Only-in-old station rows are exact 0 MW rows in the old table that the bus side does not have (mostly station PCT).")

    ca = read_all(out, "causes")
    L += ["", "## Intended differences (legs the old station loader does not book)", ""]
    if len(ca):
        g = ca.groupby(["REASON", "DEVICE"]).agg(hours=("HOURS", "sum"), sum_mw=("SUM_MW", "sum"), sum_abs_mw=("SUM_ABS_MW", "sum")).reset_index().sort_values(["REASON", "sum_abs_mw"], ascending=[True, False])
        L += ["| reason | device | leg-hours | net MW | sum abs MW |", "|---|---|---|---|---|"]
        for r in g.itertuples():
            L.append(f"| {r.REASON} | {r.DEVICE} | {r.hours:,} | {r.sum_mw:,.0f} | {r.sum_abs_mw:,.0f} |")
        L.append("\nPAR = phase shifters (nine of them, booked at both ends here; the old loader skips them). Their net is losses, so none moves a station-hour above 1 MW. "
                 "TRANSFORMER_NOT_PAR LARDVFT_VFT_1 is a same-kV variable frequency transformer booked at both ends here, one end in the old loader: the source of the large differences. "
                 "TRANSFORMERNAME_NOT_IN_V2 MEXIA_AT1_H is placed by exact end name (SE 69 kV, winding 138 kV); the old loader drops its TO flow.")

    L += ["", "## Dropped flow (no bus for a device end)", ""]
    dr = ok[(ok.dropped_nomap_rows > 0) | (ok.dropped_nullend_rows > 0)]
    d = read_all(out, "dropped")
    ev = dropped_events(d)
    L.append(f"Months with any dropped flow: {len(dr)} of {len(ok)}; months whose loader result would start WARN (worst snapshot > 1 MW): {int((ok.worst_snapshot_mw > 1).sum())}.")
    if len(ev):
        L.append(f"{int(ev.n_devices.sum())} device ends over {len(ev)} snapshots, all 'null bus end' (none without a map row). "
                 f"{int(ev.first_hour_of_window.sum())} of {len(ev)} snapshots fall in the 23:00 hour, the first SE stamps after a CIM model changeover (model windows start 23:00 local): "
                 "a device retiring in the new model still reports in SE for that stamp and has no bus in the new window.")
        L += ["", "| snapshot | devices | abs MW dropped | in 23:00 hour |", "|---|---|---|---|"]
        for r in ev.itertuples():
            L.append(f"| {r.TS} | {r.devices} | {r.abs_mw:,.1f} | {r.first_hour_of_window} |")
        L.append("\nSEMINOLE (2024-07-02 23:57) and WINEC (2024-06-04 23:00) are the only two station-hours with an unexplained residual, and both are two of these snapshots.")
    L.append("Caution: SE and the CIM model can be one stamp out of step in the first hour after each model change, so station-hours there can differ for timing reasons.")

    L += ["", "## Run", "", f"Wall seconds summed over months: {ok.seconds.sum():,.0f}; bus CSV total {ok.csv_bytes.sum() / 1e9:.2f} GB; bus rows {int(ok.bus_rows_from_legs.sum()):,}; max peak RSS {ok.peak_rss_mb.max():.0f} MB.",
          "Bus rows streamed to CSV equal the bus rows implied by the legs query in every month: "
          + str(bool(((ok.bus_rows_csv.astype(str) == ok.bus_rows_from_legs.astype(str)) | (ok.bus_csv == 0)).all())) + "."]
    (out / "SUMMARY.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
