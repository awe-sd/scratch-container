#!/usr/bin/env python
"""Resumable month-by-month run of bus_injection_query.sql (read-only SELECTs only) against the old station table.

Per calendar month, under --out (default output/bus_history/):
  bus_YYYYMM.csv.gz              the bus-level rows of the query (streamed in batches, never a whole month in memory)
  station_summary_YYYYMM.csv     per station  : rows, within 1 MW, only-in-one-source, max |diff|, mean diff, unexplained residual ...
  stationkv_summary_YYYYMM.csv   per station-kV (kV after the old loader's sub-69 kV re-key)
  exceptions_YYYYMM.csv          every station-hour and station-kV-hour with |diff| > 1 MW, with the cause when it is an intended one
  dropped_YYYYMM.csv             per snapshot, flow dropped for lack of a bus (|MW| > 0) with the device
  causes_YYYYMM.csv              legs the station loader does not book, per reason and device
  timestamps_one_source_YYYYMM.csv  stamps present in only one of the two tables
  run_log.csv                    one row per month: the loader's return-string equivalent and checks

The comparison runs server side: the legs query is executed once, then every aggregate is a SELECT over RESULT_SCAN of it in the
same session (no temp table, no DDL, no CALL). Only aggregates are downloaded.

  uv run python fast_scan/station_injection/run_bus_injection_history.py --start 2026-09-01 --end 2026-09-30 --months 1
"""
import argparse
import calendar
import csv
import gzip
import resource
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import build_bus_injection_query as bq  # noqa: E402

DEFAULT_OUT = HERE / "output" / "bus_history"
FIRST_DATE = date(2022, 1, 1)      # first day of ERCOTSTATIONINJECTION (first stamp 2021-12-31 23:58 belongs to 2022-01-01)
LAST_DATE = date(2026, 9, 19)      # last day with an ERCOTSTATIONINJECTION stamp: 2026-09-18 23:57 belongs to the day of stamp + 30 min = 2026-09-19
STATEMENT_TIMEOUT_S = 3000
LOG_LOCK = threading.Lock()
BUS_COLUMNS = ["TIMESTAMP", "CIMFILEID", "BUSNUMBER", "BUSNAME", "NMMSSTATIONCODE", "KVLEVEL", "NETINJECTIONMW"]
ADDITIVE = ["ROWS_TOTAL", "ROWS_BOTH", "ROWS_WITHIN_1MW", "ROWS_ONLY_BUS", "ROWS_ONLY_OLD", "SUM_DIFF", "SUM_ABS_DIFF", "ROWS_INTENDED",
            "ROWS_UNEXPLAINED", "SUM_ABS_RESID_UNEXPLAINED"]


# ---------------------------------------------------------------------------
# Pure logic (tested without a database)
# ---------------------------------------------------------------------------
def month_ranges(start, end):
    """[(YYYYMM, first_day, last_day)] covering start..end inclusive, clipped to it."""
    out, y, m = [], start.year, start.month
    while date(y, m, 1) <= end:
        d0 = max(start, date(y, m, 1))
        d1 = min(end, date(y, m, calendar.monthrange(y, m)[1]))
        out.append((f"{y}{m:02d}", d0, d1))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def split_days(d0, d1, chunk_days):
    """Sub-ranges of at most chunk_days days (0 = whole range)."""
    if not chunk_days or chunk_days <= 0:
        return [(d0, d1)]
    out, cur = [], d0
    while cur <= d1:
        e = min(d1, date.fromordinal(cur.toordinal() + chunk_days - 1))
        out.append((cur, e))
        cur = date.fromordinal(e.toordinal() + 1)
    return out


def expected_files(tag, bus=True):
    names = [f"station_summary_{tag}.csv", f"stationkv_summary_{tag}.csv", f"exceptions_{tag}.csv", f"dropped_{tag}.csv",
             f"causes_{tag}.csv", f"timestamps_one_source_{tag}.csv"]
    return ([f"bus_{tag}.csv.gz"] if bus else []) + names


def read_log(out):
    p = Path(out) / "run_log.csv"
    return pd.read_csv(p, dtype={"month": str}) if p.exists() else pd.DataFrame()


def month_done(out, tag, bus=True):
    """A month is complete when the log has an OK row for it and every output file exists (bus file non-empty)."""
    log = read_log(out)
    if log.empty or tag not in set(log["month"]):
        return False
    row = log[log["month"] == tag].iloc[-1]
    if row["status"] != "OK":
        return False
    return all((Path(out) / f).exists() for f in expected_files(tag, bus))


def write_log_row(out, row):
    log = read_log(out)
    if not log.empty:
        log = log[log["month"] != row["month"]]
    log = pd.concat([log, pd.DataFrame([row])], ignore_index=True).sort_values("month")
    log.to_csv(Path(out) / "run_log.csv", index=False)


def merge_summaries(frames, keys):
    """Combine sub-chunk summaries (additive columns summed, extremes kept, device lists unioned)."""
    df = pd.concat([f for f in frames if len(f)], ignore_index=True) if any(len(f) for f in frames) else frames[0]
    if not len(df):
        return df
    agg = {c: "sum" for c in ADDITIVE}
    agg.update({"MAX_ABS_DIFF": "max", "MAX_ABS_RESID_UNEXPLAINED": "max", "FIRST_UNEXPLAINED_TS": "min", "LAST_UNEXPLAINED_TS": "max",
                "UNEXPLAINED_DEVICES": lambda s: "|".join(sorted({x for v in s.dropna() for x in str(v).split("|") if x}))})
    return df.groupby(keys, as_index=False).agg(agg).sort_values(keys).reset_index(drop=True)


def summarize_dropped(dropped, start, end):
    """The loader's return-string numbers from the loader's own dropped rows (TS, BRANCHDEVICEID, KIND, DMW)."""
    if len(dropped):
        nm, ne = dropped[dropped.KIND == "NOMAP"], dropped[dropped.KIND == "NULLEND"]
        per_ts = dropped.groupby("TS").DMW.sum()
        worst_mw, worst_ts = float(per_ts.max()), str(per_ts.idxmax())
        res = {"nomap_rows": len(nm), "nomap_mw": float(nm.DMW.sum()), "nullend_rows": len(ne), "nullend_mw": float(ne.DMW.sum())}
    else:
        worst_mw, worst_ts = 0.0, "none"
        res = {"nomap_rows": 0, "nomap_mw": 0.0, "nullend_rows": 0, "nullend_mw": 0.0}
    res.update({"worst_mw": worst_mw, "worst_ts": worst_ts})
    res["return_string"] = loader_return_string(res, 0, None, start, end)
    return res


def loader_return_string(d, deleted, inserted, start, end):
    head = (f"WARN: dropped flow, worst snapshot {d['worst_ts']} {round(d['worst_mw'], 2)} MW. " if d["worst_mw"] > 1 else "OK: ")
    ins = "<rows>" if inserted is None else inserted
    return (f"{head}{deleted} rows deleted, {ins} rows inserted; dropped: no map row {d['nomap_rows']} rows {round(d['nomap_mw'], 2)} |MW|, "
            f"null bus end {d['nullend_rows']} rows {round(d['nullend_mw'], 2)} |MW|; {start}..{end}")


def peak_rss_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


# ---------------------------------------------------------------------------
# Database (read-only SELECTs)
# ---------------------------------------------------------------------------
def connect():
    from pfa import config
    config.configure()
    from awconnect import snowflake
    return snowflake.getSnowflakeConnection("AW", warehouse=config.WAREHOUSE, statement_timeout_seconds=STATEMENT_TIMEOUT_S, use_pool=False)


def fetch(cur, sql):
    cur.execute(sql)
    df = cur.fetch_pandas_all()
    df.columns = [c.upper() for c in df.columns]
    return df


def stream_bus(cur, sql, path, append):
    """Stream the bus query to a gzip CSV in result batches. Returns (rows, sum MW)."""
    cur.execute(sql)
    rows, total, first = 0, 0.0, not append
    with gzip.open(path, "at" if append else "wt", newline="") as fh:
        for df in cur.fetch_pandas_batches():
            df.columns = [c.upper() for c in df.columns]
            df = df[BUS_COLUMNS]
            df.to_csv(fh, header=first, index=False, float_format="%.6f")
            first = False
            rows += len(df)
            total += float(df["NETINJECTIONMW"].sum())
    if rows == 0 and not append:
        with gzip.open(path, "wt", newline="") as fh:
            fh.write(",".join(BUS_COLUMNS) + "\n")
    return rows, total


def process_range(cur, d0, d1, bus_path, append, write_bus):
    """All queries for one date range. Returns a dict of frames and counters."""
    t0 = time.time()
    r = {}
    if write_bus:
        r["bus_rows"], r["bus_sum_csv"] = stream_bus(cur, bq.fill(bq.query_text(), d0, d1), bus_path, append)
    r["seconds_bus"] = time.time() - t0
    cur.execute(bq.fill(bq.legs_query_body(), d0, d1))
    qid = cur.sfqid
    r["counts"] = fetch(cur, bq.counts_sql(qid, d0, d1)).iloc[0]
    r["causes"] = fetch(cur, bq.causes_sql(qid, d0, d1))
    r["ts_one"] = fetch(cur, bq.timestamps_sql(qid, d0, d1))
    r["station"] = fetch(cur, bq.summary_sql(qid, d0, d1, "STATION"))
    r["stationkv"] = fetch(cur, bq.summary_sql(qid, d0, d1, "STATIONKV"))
    r["exceptions"] = fetch(cur, bq.exceptions_sql(qid, d0, d1))
    r["dropped"] = fetch(cur, bq.dropped_query_body_filled(d0, d1))
    r.update(placement_range(cur, qid, d0, d1))
    return r


PLACEMENT_COUNT_COLS = ["LEGS", "KV_FAIL_LEGS", "KV_FAIL_ABS_MW", "STATION_MISMATCH_LEGS", "STATION_MISMATCH_ABS_MW", "NOT_IN_DIM_LEGS", "NOT_IN_DIM_ABS_MW"]


def placement_range(cur, qid, d0, d1):
    """The three placement gates over every leg-hour of the range, from the already materialised legs result."""
    return {"placement_counts": fetch(cur, bq.placement_counts_sql(qid, d0, d1)).iloc[0], "placement_list": fetch(cur, bq.placement_list_sql(qid, d0, d1))}


def combine_placement(parts):
    """(counts dict, listing frame capped at 200 rows per check) over sub-chunks."""
    counts = {c: float(sum(float(p["placement_counts"][c]) for p in parts)) for c in PLACEMENT_COUNT_COLS}
    lst = pd.concat([p["placement_list"] for p in parts], ignore_index=True)
    if len(lst):
        keys = ["CHECK_NAME", "CIMFILEID", "DEVICE", "SIDE", "BUSNUMBER", "LEG_STATION", "LEG_KV", "V2KV", "BUSSTATION", "BUSKV"]
        lst = (lst.groupby(keys, as_index=False, dropna=False).agg(HOURS=("HOURS", "sum"), ABS_MW=("ABS_MW", "sum"), FIRST_TS=("FIRST_TS", "min"), LAST_TS=("LAST_TS", "max"))
               .sort_values(["CHECK_NAME", "HOURS"], ascending=[True, False]).groupby("CHECK_NAME").head(200).reset_index(drop=True))
    return counts, lst


def placement_log_fields(counts):
    return {"placement_legs": int(counts["LEGS"]), "placement_kv_fail_legs": int(counts["KV_FAIL_LEGS"]), "placement_kv_fail_abs_mw": round(counts["KV_FAIL_ABS_MW"], 3),
            "placement_station_mismatch_legs": int(counts["STATION_MISMATCH_LEGS"]), "placement_station_mismatch_abs_mw": round(counts["STATION_MISMATCH_ABS_MW"], 3),
            "placement_not_in_dim_legs": int(counts["NOT_IN_DIM_LEGS"]), "placement_not_in_dim_abs_mw": round(counts["NOT_IN_DIM_ABS_MW"], 3)}


def run_placement_only(cur, out, tag, d0, d1, chunk_days):
    """Placement gates for a month already in the log, without re-downloading anything else."""
    parts = []
    for a, b in split_days(d0, d1, chunk_days):
        cur.execute(bq.fill(bq.legs_query_body(), a, b))
        parts.append(placement_range(cur, cur.sfqid, a, b))
    counts, lst = combine_placement(parts)
    lst.to_csv(Path(out) / f"placement_{tag}.csv", index=False)
    with LOG_LOCK:
        log = read_log(out)
        row = log[log["month"] == tag].iloc[-1].to_dict()
        row.update(placement_log_fields(counts))
        write_log_row(out, row)
    return counts


def combine(parts):
    c = {"station": merge_summaries([p["station"] for p in parts], ["STATION"]),
         "stationkv": merge_summaries([p["stationkv"] for p in parts], ["STATION", "KV"]),
         "exceptions": pd.concat([p["exceptions"] for p in parts], ignore_index=True),
         "dropped": pd.concat([p["dropped"] for p in parts], ignore_index=True),
         "ts_one": pd.concat([p["ts_one"] for p in parts], ignore_index=True)}
    causes = pd.concat([p["causes"] for p in parts], ignore_index=True)
    c["causes"] = (causes.groupby(["REASON", "DEVICE"], as_index=False).agg(LEGS=("LEGS", "sum"), HOURS=("HOURS", "sum"), SUM_MW=("SUM_MW", "sum"),
                                                                            SUM_ABS_MW=("SUM_ABS_MW", "sum"))
                   .sort_values(["REASON", "SUM_ABS_MW"], ascending=[True, False]) if len(causes) else causes)
    cnt = [p["counts"] for p in parts]
    c["counts"] = {"ts_bus": int(sum(x.TS_BUS for x in cnt)), "ts_old": int(sum(x.TS_OLD for x in cnt)), "ts_both": int(sum(x.TS_BOTH for x in cnt)),
                   "bus_rows_from_legs": int(sum(x.BUS_ROWS_FROM_LEGS for x in cnt)),
                   "bus_sum_legs": float(sum((x.BUS_SUM_MW or 0.0) for x in cnt)),
                   "cimfiles": ",".join(sorted({f for x in cnt for f in str(x.CIMFILES or "").split(",") if f}, key=lambda s: int(s)))}
    return c


def run_month(cur, out, tag, d0, d1, write_bus, chunk_days):
    t0 = time.time()
    bus_path = Path(out) / f"bus_{tag}.csv.gz"
    part_path = Path(str(bus_path) + ".part")
    if write_bus and part_path.exists():
        part_path.unlink()
    parts = []
    for i, (a, b) in enumerate(split_days(d0, d1, chunk_days)):
        parts.append(process_range(cur, a, b, part_path, i > 0, write_bus))
    if write_bus:
        part_path.replace(bus_path)
    c = combine(parts)
    pcounts, plist = combine_placement(parts)
    plist.to_csv(Path(out) / f"placement_{tag}.csv", index=False)
    c["dropped"] = c["dropped"].rename(columns=str.upper)
    d = summarize_dropped(c["dropped"][["TS", "BRANCHDEVICEID", "KIND", "DMW"]] if len(c["dropped"]) else c["dropped"], d0, d1)
    bus_rows = sum(p.get("bus_rows", 0) for p in parts) if write_bus else c["counts"]["bus_rows_from_legs"]
    d["return_string"] = loader_return_string(d, 0, bus_rows, d0, d1)
    drop_out = c["dropped"][c["dropped"].DMW > 0].sort_values(["TS", "DMW"], ascending=[True, False]) if len(c["dropped"]) else c["dropped"]
    c["station"].to_csv(Path(out) / f"station_summary_{tag}.csv", index=False)
    c["stationkv"].to_csv(Path(out) / f"stationkv_summary_{tag}.csv", index=False)
    c["exceptions"].to_csv(Path(out) / f"exceptions_{tag}.csv", index=False)
    drop_out.to_csv(Path(out) / f"dropped_{tag}.csv", index=False)
    c["causes"].to_csv(Path(out) / f"causes_{tag}.csv", index=False)
    c["ts_one"].to_csv(Path(out) / f"timestamps_one_source_{tag}.csv", index=False)
    st = c["station"]
    cnt = c["counts"]
    row = {"month": tag, "start": str(d0), "end": str(d1), "status": "OK", "seconds": round(time.time() - t0, 1),
           "seconds_bus_stream": round(sum(p["seconds_bus"] for p in parts), 1), "peak_rss_mb": round(peak_rss_mb(), 0),
           "bus_csv": int(write_bus), "bus_rows_csv": bus_rows if write_bus else "", "bus_rows_from_legs": cnt["bus_rows_from_legs"],
           "bus_sum_mw_csv": round(sum(p.get("bus_sum_csv", 0.0) for p in parts), 3) if write_bus else "", "bus_sum_mw_legs": round(cnt["bus_sum_legs"], 3),
           "csv_bytes": bus_path.stat().st_size if write_bus else 0, "ts_bus": cnt["ts_bus"], "ts_old": cnt["ts_old"], "ts_both": cnt["ts_both"],
           "ts_bus_only": int(c["ts_one"].IN_BUS.sum()) if len(c["ts_one"]) else 0, "ts_old_only": int(c["ts_one"].IN_OLD.sum()) if len(c["ts_one"]) else 0,
           "cimfiles": cnt["cimfiles"], "station_rows": int(st.ROWS_TOTAL.sum()) if len(st) else 0, "station_within_1mw": int(st.ROWS_WITHIN_1MW.sum()) if len(st) else 0,
           "station_unexplained": int(st.ROWS_UNEXPLAINED.sum()) if len(st) else 0,
           "stationkv_rows": int(c["stationkv"].ROWS_TOTAL.sum()) if len(c["stationkv"]) else 0,
           "stationkv_within_1mw": int(c["stationkv"].ROWS_WITHIN_1MW.sum()) if len(c["stationkv"]) else 0,
           "stationkv_unexplained": int(c["stationkv"].ROWS_UNEXPLAINED.sum()) if len(c["stationkv"]) else 0,
           "dropped_nomap_rows": d["nomap_rows"], "dropped_nomap_mw": round(d["nomap_mw"], 3), "dropped_nullend_rows": d["nullend_rows"],
           "dropped_nullend_mw": round(d["nullend_mw"], 3), "worst_snapshot": d["worst_ts"], "worst_snapshot_mw": round(d["worst_mw"], 3),
           "return_string": d["return_string"], **placement_log_fields(pcounts)}
    with LOG_LOCK:
        write_log_row(out, row)
    return row


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default=str(FIRST_DATE), help="first day (default: first day of the station table)")
    ap.add_argument("--end", default=str(LAST_DATE), help="last day (default: last day of the station table)")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--months", type=int, default=0, help="stop after this many months processed in this invocation (0 = all)")
    ap.add_argument("--bus-since", default=None, help="YYYY-MM: write the bus-level CSV only from this month on (comparison still runs for every month)")
    ap.add_argument("--chunk-days", type=int, default=0, help="split each month into sub-ranges of this many days (0 = whole month)")
    ap.add_argument("--workers", type=int, default=1, help="months processed in parallel, one Snowflake session each")
    ap.add_argument("--placement-only", action="store_true", help="only run the placement gates for months already in the log (no bus download, no comparison)")
    ap.add_argument("--force", action="store_true", help="redo months already complete")
    a = ap.parse_args()
    start, end = date.fromisoformat(a.start), date.fromisoformat(a.end)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    todo = []
    for tag, d0, d1 in month_ranges(start, end):
        write_bus = a.bus_since is None or tag >= a.bus_since.replace("-", "")
        if a.placement_only:
            lg = read_log(out)
            have = (not lg.empty and tag in set(lg["month"]) and "placement_legs" in lg.columns
                    and pd.notna(lg[lg["month"] == tag].iloc[-1].get("placement_legs")))
            if have and not a.force:
                print(f"[{tag}] placement done, skipped")
                continue
            todo.append((tag, d0, d1, write_bus))
            continue
        if not a.force and month_done(out, tag, write_bus):
            print(f"[{tag}] complete, skipped")
            continue
        todo.append((tag, d0, d1, write_bus))
    if a.months:
        todo = todo[: a.months]

    def work(item):
        tag, d0, d1, write_bus = item
        conn = connect()   # one connection (session) per month: RESULT_SCAN needs the session that ran the legs query
        cur = conn.cursor()
        try:
            if a.placement_only:
                c = run_placement_only(cur, out, tag, d0, d1, a.chunk_days)
                print(f"[{tag}] placement legs {int(c['LEGS'])} kv_fail {int(c['KV_FAIL_LEGS'])} station_mismatch {int(c['STATION_MISMATCH_LEGS'])} not_in_dim {int(c['NOT_IN_DIM_LEGS'])}", flush=True)
                return
            row = run_month(cur, out, tag, d0, d1, write_bus, a.chunk_days)
            print(f"[{tag}] {row['seconds']}s bus rows {row['bus_rows_csv']} csv {row['csv_bytes'] / 1e6:.0f} MB rss {row['peak_rss_mb']:.0f} MB; "
                  f"station {row['station_within_1mw']}/{row['station_rows']} within 1 MW, unexplained {row['station_unexplained']}; {row['return_string']}", flush=True)
        except Exception as e:  # keep the failure in the log; the next call retries the month
            with LOG_LOCK:
                write_log_row(out, {"month": tag, "start": str(d0), "end": str(d1), "status": f"FAILED: {type(e).__name__}: {str(e)[:300]}"})
            print(f"[{tag}] FAILED {type(e).__name__}: {str(e)[:300]}", flush=True)
        finally:
            cur.close()
            conn.close()

    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        list(ex.map(work, todo))
    print(f"processed {len(todo)} month(s)")


if __name__ == "__main__":
    main()
