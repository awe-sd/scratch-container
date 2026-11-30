#!/usr/bin/env python
"""Acceptance test for the bus-grain SE net injection against AW.DBO.ERCOTSTATIONINJECTION.

The SQL is never copied here: the map SELECT, the redacted-line SELECT and the loader's leg/flow CTEs are read
out of sp_load_ercot_bus_injection.sql, and the station loader's MIRROR / REKEY_TARGET / TERMINAL CTEs out of
sp_load_ercot_station_injection_v2.sql, so prototype, procedures and this check cannot drift.

  --source prototype   compute the bus injection read-only from the map logic (no table needed)
  --source table       read AWDEV.ERCOTRT.ERCOTBUSINJECTION and the loaded map tables

Compares, for one snapshot, per station and per (station, kV) against the station table:
  station   all bus-table legs, and the legs the station loader also books (difference = legs the loader leaves out, PAR)
  kV raw    bus kV as built (no sub-69 kV re-key)
  kV rekey  the same legs re-keyed with the station loader's own TERMINAL CTE

Usage (repo root):
  uv run python fast_scan/station_injection/verify_ercot_bus_injection.py --timestamp "2026-09-05 12:57:00" --source prototype
"""
import argparse
import re
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import proc_extraction as pe  # noqa: E402

BUS_SQL = HERE / "sp_load_ercot_bus_injection.sql"
V2_SQL = HERE / "sp_load_ercot_station_injection_v2.sql"
OUT_DIR = HERE / "output"
MAP_TABLE = "AWDEV.ERCOTRT.ERCOTSEBRANCHBUSMAP"
TOLERANCE_MW = 1.0


# ---------------------------------------------------------------------------
# SQL extraction (pure text, no database)
# ---------------------------------------------------------------------------
def proc_dollar_body(sql_text, proc_name):
    m = re.search(rf"CREATE\s+OR\s+REPLACE\s+PROCEDURE\s+[\w.]*{proc_name}\s*\(", sql_text, re.I)
    if not m:
        raise pe.ProcExtractionError(f"procedure {proc_name} not found")
    start = sql_text.index("$$", m.end()) + 2
    end = sql_text.index("$$", start)
    return pe.strip_line_comments(sql_text[start:end])


def insert_select(body, target):
    """The SELECT of `INSERT INTO <target> (cols) <select>;` in a procedure body."""
    m = re.search(rf"INSERT\s+INTO\s+{re.escape(target)}\s*\(", body, re.I)
    if not m:
        raise pe.ProcExtractionError(f"INSERT INTO {target} not found")
    cols_end = pe._balanced_paren_end(body, m.end() - 1)
    stmt = pe.split_statements(body[cols_end + 1:])[0]
    return stmt.strip()


def insert_columns(body, target):
    m = re.search(rf"INSERT\s+INTO\s+{re.escape(target)}\s*\(", body, re.I)
    if not m:
        raise pe.ProcExtractionError(f"INSERT INTO {target} not found")
    inner = body[m.end(): pe._balanced_paren_end(body, m.end() - 1)]
    return [c.strip() for c in inner.split(",")]


def cte(text, name):
    m = re.search(rf"(?<![\w]){name}\s+AS\s*\(", text)
    if not m:
        raise pe.ProcExtractionError(f"CTE {name} not found")
    return text[m.start(): pe._balanced_paren_end(text, m.end() - 1) + 1]


def cte_chain_through(select_text, name):
    """'WITH A AS (...), B AS (...), ... <name> AS (...)' prefix of a WITH query, ending at CTE <name>."""
    m = re.search(rf"(?<![\w]){name}\s+AS\s*\(", select_text)
    if not m:
        raise pe.ProcExtractionError(f"CTE {name} not found")
    return select_text[: pe._balanced_paren_end(select_text, m.end() - 1) + 1]


def splice_ctes(prefix_ctes, select_text):
    """WITH <prefix_ctes>, <ctes of select_text> <final select>; select_text must start with WITH."""
    stripped = select_text.lstrip()
    if not re.match(r"WITH\b", stripped, re.I):
        raise pe.ProcExtractionError("select does not start with WITH")
    return f"WITH {prefix_ctes},\n{stripped[4:].lstrip()}"


def bind_cimfile(select_text, cimfileid):
    return select_text.replace(":P_CIMFILEID", "NULL" if cimfileid is None else str(int(cimfileid)))


def map_columns():
    body = proc_dollar_body(BUS_SQL.read_text(), "SP_BUILD_ERCOT_BUS_INJECTION_MAP")
    return insert_columns(body, MAP_TABLE)


def map_cte(cimfileid):
    """MAPSEL (cols) AS (map select): stands in for the map table in the loader and redacted-line SELECTs."""
    return f"MAPSEL ({', '.join(map_columns())}) AS ({map_select(cimfileid)})"


def map_select(cimfileid=None):
    body = proc_dollar_body(BUS_SQL.read_text(), "SP_BUILD_ERCOT_BUS_INJECTION_MAP")
    return bind_cimfile(insert_select(body, MAP_TABLE), cimfileid)


def redacted_select(cimfileid=None, with_map=False):
    body = proc_dollar_body(BUS_SQL.read_text(), "SP_BUILD_ERCOT_BUS_INJECTION_MAP")
    sel = bind_cimfile(insert_select(body, "AWDEV.ERCOTRT.ERCOTREDACTEDLINE"), cimfileid)
    if with_map:
        return f"WITH {map_cte(cimfileid)}\n{sel.replace(MAP_TABLE, 'MAPSEL')}"
    return sel


def loader_leg_query(ts, use_map_table):
    """Loader CTE chain up to LEGFLOW for one flow timestamp, followed by SELECT * FROM LEGFLOW."""
    body = proc_dollar_body(BUS_SQL.read_text(), "SP_LOAD_ERCOT_BUS_INJECTION")
    sel = insert_select(body, "AWDEV.ERCOTRT.ERCOTBUSINJECTION")
    chain = cte_chain_through(sel, "LEGFLOW")
    flow = (f"TMP_FLOW AS (SELECT BRANCHDEVICEID, \"TIMESTAMP\", FROMMW, TOMW FROM AW.DBO.ISOERCOTSEBRANCH "
            f"WHERE \"TIMESTAMP\" = '{ts}'),\nTMP_SNAPSHOT AS (SELECT \"TIMESTAMP\" FROM TMP_FLOW GROUP BY 1)")
    return flow, chain


def prototype_leg_sql(ts, cimfileid):
    flow, chain = loader_leg_query(ts, use_map_table=False)
    chain = chain.replace(MAP_TABLE, "MAPSEL")
    prefix = f"{flow},\n{map_cte(cimfileid)}"
    return splice_ctes(prefix, chain) + "\nSELECT * FROM LEGFLOW"


def prototype_bus_sql(ts, cimfileid):
    """The loader's complete INSERT SELECT (bus rows), run against the prototype map for one timestamp."""
    body = proc_dollar_body(BUS_SQL.read_text(), "SP_LOAD_ERCOT_BUS_INJECTION")
    sel = insert_select(body, "AWDEV.ERCOTRT.ERCOTBUSINJECTION").replace(MAP_TABLE, "MAPSEL")
    flow, _ = loader_leg_query(ts, use_map_table=False)
    return splice_ctes(f"{flow},\n{map_cte(cimfileid)}", sel)


def table_leg_sql(ts):
    flow, chain = loader_leg_query(ts, use_map_table=True)
    return splice_ctes(flow, chain) + "\nSELECT * FROM LEGFLOW"


def v2_terminal_sql(ts):
    """The station loader's own TERMINAL (device, station, kV, FROM/TO column) rows in force at ts."""
    body = proc_dollar_body(V2_SQL.read_text(), "SP_LOAD_ERCOT_STATION_INJECTION_V2")
    sel = insert_select(body, "AW.DBO.ERCOTSTATIONINJECTION")
    ctes = ",\n".join(cte(sel, n) for n in ("MIRROR", "REKEY_TARGET", "TERMINAL"))
    return (f"WITH {ctes}\nSELECT BRANCHDEVICEID, STATIONNAME, KVLEVEL AS V2KV, USE_FROMMW FROM TERMINAL "
            f"WHERE '{ts}'::TIMESTAMP_NTZ >= EFFECTIVE_FROM AND '{ts}'::TIMESTAMP_NTZ < EFFECTIVE_TO")


# ---------------------------------------------------------------------------
# Pure comparison logic
# ---------------------------------------------------------------------------
def attach_v2(legs, v2):
    """Add V2KV (station-loader kV for the leg) and INV2 (the station loader books this leg at all).

    A FROM leg matches the device's USE_FROMMW row; a TO leg matches the device's TO rows at the leg's station.
    """
    legs = legs.copy()
    v2 = v2.copy()
    v2["SIDE"] = v2["USE_FROMMW"].map({True: "FROM", False: "TO"})
    from_rows = v2[v2.SIDE == "FROM"].groupby("BRANCHDEVICEID", as_index=False).agg(V2KV_F=("V2KV", "first"))
    to_rows = v2[v2.SIDE == "TO"].groupby(["BRANCHDEVICEID", "STATIONNAME"], as_index=False).agg(V2KV_T=("V2KV", "first"))
    legs = legs.merge(from_rows, on="BRANCHDEVICEID", how="left")
    legs = legs.merge(to_rows, left_on=["BRANCHDEVICEID", "STATION"], right_on=["BRANCHDEVICEID", "STATIONNAME"], how="left")
    legs["V2KV"] = legs.V2KV_F.where(legs.SIDE == "FROM", legs.V2KV_T)
    legs["INV2"] = legs.V2KV.notna()
    return legs.drop(columns=["V2KV_F", "V2KV_T", "STATIONNAME"])


def compare(new, old, keys, new_col="BUS_MW", old_col="OLD_MW", tol=TOLERANCE_MW):
    """Outer compare of two frames aggregated to `keys`; returns the frame with DIFF_MW and a status column."""
    a = new.groupby(keys, as_index=False)["MW"].sum().rename(columns={"MW": new_col})
    b = old.groupby(keys, as_index=False)["MW"].sum().rename(columns={"MW": old_col})
    m = a.merge(b, on=keys, how="outer", indicator=True)
    m[new_col] = m[new_col].fillna(0.0)
    m[old_col] = m[old_col].fillna(0.0)
    m["DIFF_MW"] = m[new_col] - m[old_col]
    m["STATUS"] = m["_merge"].map({"both": "BOTH", "left_only": "NEW_ONLY", "right_only": "OLD_ONLY"})
    m = m.drop(columns="_merge")
    m["WITHIN_TOL"] = m.DIFF_MW.abs() <= tol
    return m.sort_values("DIFF_MW", key=lambda s: -s.abs()).reset_index(drop=True)


def summarize(cmp_df, label):
    n = len(cmp_df)
    ok = int(cmp_df.WITHIN_TOL.sum())
    mx = float(cmp_df.DIFF_MW.abs().max()) if n else 0.0
    return {"level": label, "compared": n, "within_1MW": ok, "above_1MW": n - ok, "max_abs_diff_MW": round(mx, 4),
            "new_only": int((cmp_df.STATUS == "NEW_ONLY").sum()), "old_only": int((cmp_df.STATUS == "OLD_ONLY").sum())}


def classify_not_in_v2(legs, devinfo):
    """Legs the station loader does not book, with a reason per device: PAR, other transformer, other."""
    gone = legs[~legs.INV2].merge(devinfo, on="BRANCHDEVICEID", how="left")
    gone["REASON"] = "OTHER"
    gone.loc[gone.BRANCHDEVICETYPE == "Transformer", "REASON"] = "TRANSFORMER_NOT_PAR"
    gone.loc[gone.ISPAR.fillna(False).astype(bool), "REASON"] = "PAR"
    return gone


def explain_station(cmp_df, gone):
    """Cause per station above tolerance: the legs the station loader leaves out explain it, or not."""
    out = cmp_df[~cmp_df.WITHIN_TOL].copy()
    gap = gone.groupby("STATION")["MW"].sum() if len(gone) else pd.Series(dtype=float)
    why = gone.groupby("STATION")["REASON"].agg(lambda r: "+".join(sorted(set(r)))) if len(gone) else pd.Series(dtype=object)
    out["NOT_IN_V2_MW"] = out.STATION.map(gap).fillna(0.0)
    out["NOT_IN_V2_REASON"] = out.STATION.map(why).fillna("")
    out["RESIDUAL_MW"] = out.DIFF_MW - out.NOT_IN_V2_MW
    explained = out.RESIDUAL_MW.abs().le(TOLERANCE_MW)
    out["CAUSE"] = "UNEXPLAINED"
    out.loc[explained, "CAUSE"] = "LEGS_NOT_IN_STATION_LOADER: " + out.NOT_IN_V2_REASON
    return out


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def q(sql):
    from pfa import sf
    df = sf.query("AW", sql)
    df.columns = [c.upper() for c in df.columns]
    return df


def window_cimfile(ts):
    df = q(f"SELECT MIN(CIMFILEID) AS C FROM AWDEV.ERCOTRT.ERCOTCIMEFFECTIVEDATE "
           f"WHERE EFFECTIVE_FROM = (SELECT MAX(EFFECTIVE_FROM) FROM AWDEV.ERCOTRT.ERCOTCIMEFFECTIVEDATE WHERE EFFECTIVE_FROM <= '{ts}')")
    return int(df.C.iloc[0])


def run(ts, source, out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = ts.replace(" ", "_").replace(":", "")
    cim = window_cimfile(ts)
    print(f"[{ts}] CIM window file {cim}, source {source}")
    legs = q(prototype_leg_sql(ts, cim) if source == "prototype" else table_leg_sql(ts))
    if source == "prototype":
        bus = q(prototype_bus_sql(ts, cim))
        bus.columns = ["TS", "CIMFILEID", "BUSNUMBER", "BUSNAME", "STATION", "KV", "MW"]
        by_bus = legs.groupby("BUSNUMBER")["MW"].sum()
        drift = (bus.set_index("BUSNUMBER")["MW"] - by_bus).abs().max()
        print(f"  loader SELECT: {len(bus)} bus rows, {bus.CIMFILEID.nunique()} CIMFILEID, max |bus sum - leg sum| {drift:.6f} MW")
        bus.to_csv(out_dir / f"bus_{tag}.csv", index=False)
    if source == "table":
        bus = q(f"SELECT BUSNUMBER, NMMSSTATIONCODE AS STATION, KVLEVEL, NETINJECTIONMW AS MW FROM AWDEV.ERCOTRT.ERCOTBUSINJECTION "
                f"WHERE \"TIMESTAMP\" = '{ts}'")
        drift = abs(bus.MW.sum() - legs.MW.sum())
        print(f"  table vs rebuilt legs: bus rows {len(bus)}, sum diff {drift:.6f} MW")
    old = q(f"SELECT NMMSSTATIONCODE AS STATION, KVLEVEL, NETINJECTIONMW AS MW FROM AW.DBO.ERCOTSTATIONINJECTION "
            f"WHERE \"TIMESTAMP\" = '{ts}'")
    if old.empty:
        raise SystemExit(f"no ERCOTSTATIONINJECTION rows at {ts}")
    v2 = q(v2_terminal_sql(ts))
    legs = attach_v2(legs, v2)
    legs.to_csv(out_dir / f"legs_{tag}.csv", index=False)

    station = compare(legs, old, ["STATION"])
    in_v2 = legs[legs.INV2]
    station_v2 = compare(in_v2, old, ["STATION"], new_col="BUS_V2LEGS_MW")
    ids = ",".join(str(int(i)) for i in legs[~legs.INV2].BRANCHDEVICEID.unique()) or "NULL"
    devinfo = q(f"SELECT d.BRANCHDEVICEID, d.BRANCHDEVICENAME, d.BRANCHDEVICETYPE, d.FROMSTATIONNAME, d.TOSTATIONNAME, d.KVLEVEL AS DEVICEKV, "
                f"EXISTS (SELECT 1 FROM AW.DBO.PARERCOTSTATION p WHERE p.STATION = d.FROMSTATIONNAME AND p.TRANSFORMERENDNAME = d.TRANSFORMERENDNAME) AS ISPAR "
                f"FROM AW.DBO.ISOERCOTSEBRANCHDEVICE d WHERE d.BRANCHDEVICEID IN ({ids})")
    gone = classify_not_in_v2(legs, devinfo)
    gone.to_csv(out_dir / f"legs_not_in_station_loader_{tag}.csv", index=False)
    station_cause = explain_station(station, gone)
    station.to_csv(out_dir / f"station_{tag}.csv", index=False)
    station_cause.to_csv(out_dir / f"station_exceptions_{tag}.csv", index=False)
    station_v2.to_csv(out_dir / f"station_v2legs_{tag}.csv", index=False)

    raw_new = legs.assign(KVLEVEL=legs.KV.round(2))
    kv_raw = compare(raw_new, old.assign(KVLEVEL=old.KVLEVEL.round(2)), ["STATION", "KVLEVEL"])
    kv_raw.to_csv(out_dir / f"stationkv_raw_{tag}.csv", index=False)
    rek = in_v2.assign(KVLEVEL=in_v2.V2KV.round(2))
    kv_rekey = compare(rek, old.assign(KVLEVEL=old.KVLEVEL.round(2)), ["STATION", "KVLEVEL"], new_col="BUS_V2LEGS_REKEYED_MW")
    kv_rekey.to_csv(out_dir / f"stationkv_rekeyed_{tag}.csv", index=False)
    rek_all = legs.assign(KVLEVEL=legs.V2KV.fillna(legs.KV).round(2))
    kv_rekey_all = compare(rek_all, old.assign(KVLEVEL=old.KVLEVEL.round(2)), ["STATION", "KVLEVEL"], new_col="BUS_ALLLEGS_REKEYED_MW")
    kv_rekey_all.to_csv(out_dir / f"stationkv_rekeyed_allegs_{tag}.csv", index=False)

    rows = [summarize(station, "station, all bus legs"), summarize(station_v2, "station, legs the station loader books"),
            summarize(kv_raw, "station-kV raw"), summarize(kv_rekey_all, "station-kV re-keyed, all legs"),
            summarize(kv_rekey, "station-kV re-keyed, legs the station loader books")]
    summary = pd.DataFrame(rows)
    summary["timestamp"] = ts
    summary["bus_rows"] = legs.groupby(["BUSNUMBER"]).ngroups
    summary["system_sum_bus_MW"] = round(legs.MW.sum(), 3)
    summary["system_sum_old_MW"] = round(old.MW.sum(), 3)
    summary["old_rows"] = len(old)
    summary.to_csv(out_dir / f"summary_{tag}.csv", index=False)
    print(summary.drop(columns=["timestamp"]).to_string(index=False))
    print(f"  stations in bus only: {sorted(set(legs.STATION) - set(old.STATION))}")
    print(f"  stations in old only: {sorted(set(old.STATION) - set(legs.STATION))}")
    if len(gone):
        print("  legs the station loader does not book, by reason:")
        print(gone.groupby("REASON").agg(legs=("MW", "size"), devices=("BRANCHDEVICEID", "nunique"), MW=("MW", "sum")).round(3).to_string())
    if len(station_cause):
        print("  station exceptions above 1 MW:")
        print(station_cause[["STATION", "BUS_MW", "OLD_MW", "DIFF_MW", "NOT_IN_V2_MW", "RESIDUAL_MW", "CAUSE"]].to_string(index=False))
    return summary


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--timestamp", required=True, action="append", help="flow timestamp, e.g. '2026-09-05 12:57:00' (repeatable)")
    ap.add_argument("--source", choices=["prototype", "table"], default="prototype")
    ap.add_argument("--out", default=str(OUT_DIR))
    a = ap.parse_args()
    for ts in a.timestamp:
        run(ts, a.source, Path(a.out))


if __name__ == "__main__":
    main()
