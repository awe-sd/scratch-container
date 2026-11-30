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
WINDOW_VIEW = "AWDEV.ERCOTRT.ERCOTBUSINJECTIONWINDOW"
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


def window_cte():
    """BUSWINDOW AS (<the view's SELECT>): the one window definition, read out of the .sql file."""
    text = pe.strip_line_comments(BUS_SQL.read_text())
    m = re.search(rf"CREATE\s+OR\s+REPLACE\s+VIEW\s+{re.escape(WINDOW_VIEW)}\s+AS\s*(SELECT.*?);", text, re.S | re.I)
    if not m:
        raise pe.ProcExtractionError("window view not found")
    return f"BUSWINDOW AS ({m.group(1).strip()})"


def use_window_cte(sql):
    """Replace the window view by the BUSWINDOW CTE (the view does not exist before the owner creates it)."""
    return sql.replace(WINDOW_VIEW, "BUSWINDOW")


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
    return use_window_cte(splice_ctes(f"{window_cte()},\n{prefix}", chain) + "\nSELECT * FROM LEGFLOW")


def prototype_bus_sql(ts, cimfileid):
    """The loader's complete INSERT SELECT (bus rows), run against the prototype map for one timestamp."""
    body = proc_dollar_body(BUS_SQL.read_text(), "SP_LOAD_ERCOT_BUS_INJECTION")
    sel = insert_select(body, "AWDEV.ERCOTRT.ERCOTBUSINJECTION").replace(MAP_TABLE, "MAPSEL")
    flow, _ = loader_leg_query(ts, use_map_table=False)
    return use_window_cte(splice_ctes(f"{window_cte()},\n{flow},\n{map_cte(cimfileid)}", sel))


def table_leg_sql(ts):
    flow, chain = loader_leg_query(ts, use_map_table=True)
    return splice_ctes(flow, chain) + "\nSELECT * FROM LEGFLOW"


def dropped_subquery():
    """The loader's own dropped-flow subquery (rows: TS, BRANCHDEVICEID, KIND, DMW, TSSUM)."""
    body = proc_dollar_body(BUS_SQL.read_text(), "SP_LOAD_ERCOT_BUS_INJECTION")
    i = body.index("INTO :v_nomap_n")
    j = body.index("FROM (", i) + len("FROM ")
    return body[j: pe._balanced_paren_end(body, j) + 1]


def dropped_sql(ts, cimfileid, use_map_table):
    flow, _ = loader_leg_query(ts, use_map_table)
    sub = dropped_subquery()
    if use_map_table:
        return f"WITH {flow}\nSELECT * FROM {sub}"
    sub = sub.replace(MAP_TABLE, "MAPSEL")
    return use_window_cte(f"WITH {window_cte()},\n{flow},\n{map_cte(cimfileid)}\nSELECT * FROM {sub}")


def v2_terminal_sql(ts):
    """The station loader's own TERMINAL (device, station, kV, FROM/TO column) rows in force at ts."""
    body = proc_dollar_body(V2_SQL.read_text(), "SP_LOAD_ERCOT_STATION_INJECTION_V2")
    sel = insert_select(body, "AW.DBO.ERCOTSTATIONINJECTION")
    ctes = ",\n".join(cte(sel, n) for n in ("MIRROR", "REKEY_TARGET", "TERMINAL"))
    return (f"WITH {ctes}\nSELECT BRANCHDEVICEID, STATIONNAME, KVLEVEL AS V2KV, USE_FROMMW FROM TERMINAL "
            f"WHERE '{ts}'::TIMESTAMP_NTZ >= EFFECTIVE_FROM AND '{ts}'::TIMESTAMP_NTZ < EFFECTIVE_TO")


# ---------------------------------------------------------------------------
# Pure comparison and placement-check logic (no database)
# ---------------------------------------------------------------------------
def attach_v2(legs, v2):
    """Add V2KV (station-loader kV for the leg) and INV2 (the station loader books this leg at all).

    A FROM leg matches the device's USE_FROMMW row; a TO leg matches the device's TO rows at the leg's SE station.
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


def kv_placement_failures(legs):
    """Legs the station loader books (INV2) whose assigned bus's CIM kV and the station loader's kV are both >= 69 and differ.

    Uses BUSKV (CIM) against V2KV before any re-key substitution, so a leg on the wrong-voltage bus of its transformer cannot hide.
    """
    x = legs[legs.INV2 & (legs.BUSKV >= 69) & (legs.V2KV >= 69) & ((legs.BUSKV - legs.V2KV).abs() > 0.05)]
    return x


def build_bus_dim(seg, win):
    """Independent bus dimension from the CIM tables: line ends first, then non-star windings.

    seg columns F, T, FS, TS, FK, TK (bus numbers, stations, kV of each end); win columns B, STATION, NOMINALKV.
    Returns a frame indexed by bus number with BUSSTATION, BUSKV.
    """
    ends = pd.concat([seg[["F", "FS", "FK"]].set_axis(["B", "S", "K"], axis=1),
                      seg[["T", "TS", "TK"]].set_axis(["B", "S", "K"], axis=1),
                      win[["B", "STATION", "NOMINALKV"]].set_axis(["B", "S", "K"], axis=1)], ignore_index=True)
    ends = ends.dropna(subset=["B"]).drop_duplicates("B", keep="first")
    return ends.set_index("B").rename(columns={"S": "BUSSTATION", "K": "BUSKV"})


def attach_bus_dim(legs, dim):
    """BUSSTATION/BUSKV of the assigned bus from the CIM dimension; falls back to the SE label when the bus is not in it."""
    legs = legs.merge(dim, left_on="BUSNUMBER", right_index=True, how="left")
    legs["IN_DIM"] = legs.BUSSTATION.notna()
    legs["BUSSTATION"] = legs.BUSSTATION.fillna(legs.STATION)
    legs["BUSKV"] = legs.BUSKV.fillna(legs.KV)
    return legs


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
    keep = [c for c in devinfo.columns if c == "BRANCHDEVICEID" or c not in legs.columns]
    gone = legs[~legs.INV2].merge(devinfo[keep], on="BRANCHDEVICEID", how="left")
    gone["REASON"] = "OTHER"
    gone.loc[gone.BRANCHDEVICETYPE == "Transformer", "REASON"] = "TRANSFORMER_NOT_PAR"
    if "MATCHMETHOD" in gone:
        gone.loc[(gone.BRANCHDEVICETYPE == "Transformer") & (gone.MATCHMETHOD == "TRANSFORMERNAME"), "REASON"] = "TRANSFORMERNAME_NOT_IN_V2"
    gone.loc[gone.ISPAR.fillna(False).astype(bool), "REASON"] = "PAR"
    return gone


def explain(cmp_df, gone, keys):
    """Cause per key above tolerance: the legs the station loader leaves out explain it, or not."""
    out = cmp_df[~cmp_df.WITHIN_TOL].copy()
    if len(gone):
        gap = gone.groupby(keys)["MW"].sum().rename("NOT_IN_V2_MW")
        why = gone.groupby(keys)["REASON"].agg(lambda r: "+".join(sorted(set(r)))).rename("NOT_IN_V2_REASON")
        devs = gone.groupby(keys)["BRANCHDEVICENAME"].agg(lambda r: ",".join(sorted(set(map(str, r)))[:4])).rename("DEVICES")
        out = out.merge(pd.concat([gap, why, devs], axis=1).reset_index(), on=keys, how="left")
    else:
        out["NOT_IN_V2_MW"], out["NOT_IN_V2_REASON"], out["DEVICES"] = 0.0, "", ""
    out["NOT_IN_V2_MW"] = out.NOT_IN_V2_MW.fillna(0.0)
    out["NOT_IN_V2_REASON"] = out.NOT_IN_V2_REASON.fillna("")
    out["DEVICES"] = out.DEVICES.fillna("")
    out["RESIDUAL_MW"] = out.DIFF_MW - out.NOT_IN_V2_MW
    ok = out.RESIDUAL_MW.abs().le(TOLERANCE_MW)
    out["CAUSE"] = "UNEXPLAINED"
    out.loc[ok, "CAUSE"] = "LEGS_NOT_IN_STATION_LOADER: " + out.NOT_IN_V2_REASON
    return out


def explain_station(cmp_df, gone):
    return explain(cmp_df, gone, ["STATION"])


def bus_degree_table(legs, seg):
    """Per bus: net MW, SE line legs, transformer legs, CIM line-end degree."""
    ends = pd.concat([seg["F"], seg["T"]]).dropna()
    cimdeg = ends.value_counts().rename("CIMDEG")
    g = legs.groupby("BUSNUMBER").agg(NET=("MW", "sum"), NLINE=("BRANCHDEVICETYPE", lambda s: int((s == "Line").sum())),
                                      NXF=("BRANCHDEVICETYPE", lambda s: int((s == "Transformer").sum())))
    g = g.join(cimdeg, how="outer")
    g[["NET", "NLINE", "NXF", "CIMDEG"]] = g[["NET", "NLINE", "NXF", "CIMDEG"]].fillna(0)
    return g


def pure_switching(g, rn_buses, wind_buses):
    """Buses with no resource node, no winding, no transformer leg, and every CIM line end carried by an SE device."""
    idx = g.index
    return g[(~idx.isin(rn_buses)) & (~idx.isin(wind_buses)) & (g.NXF == 0) & (g.NLINE == g.CIMDEG) & (g.NLINE >= 2)]


def swapped_same_station_net(legs, same_station_ids):
    """Per-bus net with the two ends of every same-station line device exchanged."""
    sw = legs[["BRANCHDEVICEID", "SIDE", "BUSNUMBER", "MW"]].copy()
    ss = sw[sw.BRANCHDEVICEID.isin(same_station_ids)]
    piv = ss.pivot_table(index="BRANCHDEVICEID", columns="SIDE", values="BUSNUMBER", aggfunc="first")
    if not {"FROM", "TO"} <= set(piv.columns):
        return sw.groupby("BUSNUMBER").MW.sum()
    is_from = sw.SIDE == "FROM"
    m = sw.BRANCHDEVICEID.isin(piv.index)
    sw.loc[m & is_from, "BUSNUMBER"] = sw.loc[m & is_from, "BRANCHDEVICEID"].map(piv["TO"])
    sw.loc[m & ~is_from, "BUSNUMBER"] = sw.loc[m & ~is_from, "BRANCHDEVICEID"].map(piv["FROM"])
    return sw.groupby("BUSNUMBER").MW.sum()


def orientation_check(legs, same_station_ids, pure):
    """Net at pure switching buses touched by same-station lines: as built versus those lines' ends swapped.

    Pass: as-built p90 at most 0.2 x the swapped p90 and as-built p50 not above the swapped p50 (n >= 20).
    """
    touched = set(legs[legs.BRANCHDEVICEID.isin(same_station_ids)].BUSNUMBER)
    pt = pure[pure.index.isin(touched)]
    sw = swapped_same_station_net(legs, same_station_ids).reindex(pt.index).abs()
    built = pt.NET.abs()
    res = {"n": len(pt), "built_p50": built.quantile(.5) if len(pt) else float("nan"), "built_p90": built.quantile(.9) if len(pt) else float("nan"),
           "swapped_p50": sw.quantile(.5) if len(pt) else float("nan"), "swapped_p90": sw.quantile(.9) if len(pt) else float("nan")}
    res["pass"] = bool(len(pt) >= 20 and res["built_p90"] <= 0.2 * res["swapped_p90"] and res["built_p50"] <= res["swapped_p50"])
    return res


def kcl_check(dim, g, rn_buses, wind_buses, loadgen_stations, limit_mw=1.0):
    """Net per (station, kV) group of buses when the whole group is pure switching (couplers are not in the SE feed).

    A group qualifies when none of its buses has a resource node, winding or transformer leg, every CIM line end on it is carried
    by an SE device, and its station has no load or generator definition (loads are not in the CIM node table).
    A reported statistic, not a gate: placement within a station-kV group does not change the group net, so this cannot detect a
    misplaced leg. Loads missing from the definitions leave a tail (large industrial taps).
    """
    d = dim.copy()
    d["KVR"] = d.BUSKV.round(1)
    d = d.join(g[["NET", "NLINE", "NXF", "CIMDEG"]]).fillna({"NET": 0, "NLINE": 0, "NXF": 0, "CIMDEG": 0})
    d["IMPURE"] = (d.index.isin(rn_buses) | d.index.isin(wind_buses) | (d.NXF > 0) | (d.NLINE != d.CIMDEG)
                   | d.BUSSTATION.isin(loadgen_stations))
    grp = d.groupby(["BUSSTATION", "KVR"]).agg(NBUS=("NET", "size"), NET=("NET", "sum"), NLINE=("NLINE", "sum"), IMPURE=("IMPURE", "max"))
    ok = grp[(~grp.IMPURE.astype(bool)) & (grp.NLINE >= 2)]
    a = ok.NET.abs()
    res = {"groups": len(ok), "multi_bus_groups": int((ok.NBUS > 1).sum()), "p50": a.quantile(.5) if len(ok) else float("nan"),
           "p90": a.quantile(.9) if len(ok) else float("nan"), "p99": a.quantile(.99) if len(ok) else float("nan"),
           "max": a.max() if len(ok) else float("nan"), "share_lt1": float((a < limit_mw).mean()) if len(ok) else float("nan")}
    return res, ok.assign(A=a).sort_values("A", ascending=False).head(5)


def generator_sign_check(legs, dev, unit_buses, rn_buses, min_mw=20.0, min_share=0.9):
    """Generator leads: same-station lines with a unit bus at exactly one end and a resource-node bus at the other.

    unit_buses: buses with a transformer winding and no two-station line (the generator terminal side). The check reads MW at the
    unit end (flow from the bus into the lead), independent of which end the feed calls FROM. Leads with |MW| >= min_mw, at least 10.
    Pass: share positive >= min_share. Same-station lines that are not generator leads (collector ties, station service) are not sampled.
    """
    ss = set(dev[(dev.BRANCHDEVICETYPE == "Line") & (dev.FROMSTATIONNAME == dev.TOSTATIONNAME)].BRANCHDEVICEID)
    x = legs[legs.BRANCHDEVICEID.isin(ss)].copy()
    x["UNIT"] = x.BUSNUMBER.isin(unit_buses)
    x["RN"] = x.BUSNUMBER.isin(rn_buses)
    ok_ids = []
    for did, grp in x.groupby("BRANCHDEVICEID"):
        if len(grp) == 2 and grp.UNIT.sum() == 1 and grp[~grp.UNIT].RN.iloc[0]:
            ok_ids.append(did)
    f = x[x.BRANCHDEVICEID.isin(ok_ids) & x.UNIT]
    f = f[f.MW.abs() >= min_mw]
    pos = int((f.MW > 0).sum())
    res = {"n": len(f), "positive": pos, "share": pos / len(f) if len(f) else float("nan")}
    res["pass"] = (res["share"] >= min_share) if len(f) >= 10 else None  # None: too few generator leads to judge
    return res, f[f.MW <= 0]


def summarize_dropped(dropped):
    """dropped rows (BRANCHDEVICEID, KIND, DMW) -> (rows no map, |MW| no map, rows null end, |MW| null end, total |MW|)."""
    if dropped.empty:
        return {"nomap_rows": 0, "nomap_mw": 0.0, "nullend_rows": 0, "nullend_mw": 0.0, "total_mw": 0.0}
    nm, ne = dropped[dropped.KIND == "NOMAP"], dropped[dropped.KIND == "NULLEND"]
    return {"nomap_rows": len(nm), "nomap_mw": float(nm.DMW.sum()), "nullend_rows": len(ne), "nullend_mw": float(ne.DMW.sum()),
            "total_mw": float(dropped.DMW.sum())}


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def q(sql):
    from pfa import sf
    df = sf.query("AW", sql)
    df.columns = [c.upper() for c in df.columns]
    return df


def window_cimfile(ts):
    df = q(f"WITH {window_cte()} SELECT CIMFILEID AS C FROM BUSWINDOW WHERE '{ts}' >= EFFECTIVE_FROM AND '{ts}' < EFFECTIVE_TO")
    return int(df.C.iloc[0])


def cim_inputs(files):
    lf, wf, nf = files
    seg = q(f"SELECT TRY_TO_NUMBER(FROMNUM) AS F, TRY_TO_NUMBER(TONUM) AS T, FROMSTATION AS FS, TOSTATION AS TS, FROMKV AS FK, TOKV AS TK "
            f"FROM AWDEV.ERCOTRT.ERCOTLINESEGMENT WHERE CIMFILEID = {lf}")
    win = q(f"SELECT TRY_TO_NUMBER(FROMNUM) AS B, STATION, NOMINALKV FROM AWDEV.ERCOTRT.ERCOTTRANSFORMERWINDING "
            f"WHERE CIMFILEID = {wf} AND NOMINALKV <> 1")
    rn = set(q(f"SELECT DISTINCT PSSEBUSNUMBER AS B FROM AW.DBO.CIMCONNODE WHERE CIMFILEID = {nf} AND NAME_RESOURCENODE IS NOT NULL").B) if nf else None
    return seg, win, rn


def source_files(cim):
    df = q(use_window_cte(f"WITH {window_cte()},\n{map_cte(cim)}\nSELECT DISTINCT LINEFILEID, WINDINGFILEID, NODEFILEID FROM MAPSEL"))
    r = df.iloc[0]
    return int(r.LINEFILEID), int(r.WINDINGFILEID), (None if pd.isna(r.NODEFILEID) else int(r.NODEFILEID))


def run(ts, source, out_dir, check_loader_select=False):
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = ts.replace(" ", "_").replace(":", "")
    cim = window_cimfile(ts)
    print(f"[{ts}] CIM window file {cim}, source {source}")
    legs = q(prototype_leg_sql(ts, cim) if source == "prototype" else table_leg_sql(ts))
    if source == "prototype" and check_loader_select:
        bus = q(prototype_bus_sql(ts, cim))
        bus.columns = ["TS", "CIMFILEID", "BUSNUMBER", "BUSNAME", "STATION", "KV", "MW"]
        drift = (bus.set_index("BUSNUMBER")["MW"] - legs.groupby("BUSNUMBER")["MW"].sum()).abs().max()
        print(f"  loader SELECT: {len(bus)} bus rows, {bus.CIMFILEID.nunique()} CIMFILEID, max |bus sum - leg sum| {drift:.6f} MW")
    if source == "table":
        bus = q(f"SELECT BUSNUMBER, NMMSSTATIONCODE AS STATION, KVLEVEL, NETINJECTIONMW AS MW FROM AWDEV.ERCOTRT.ERCOTBUSINJECTION "
                f"WHERE \"TIMESTAMP\" = '{ts}'")
        drift = (bus.set_index("BUSNUMBER")["MW"] - legs.groupby("BUSNUMBER")["MW"].sum()).abs().max()
        print(f"  table vs rebuilt legs: {len(bus)} bus rows, max |bus sum - leg sum| {drift:.6f} MW")
    old = q(f"SELECT NMMSSTATIONCODE AS STATION, KVLEVEL, NETINJECTIONMW AS MW FROM AW.DBO.ERCOTSTATIONINJECTION "
            f"WHERE \"TIMESTAMP\" = '{ts}'")
    if old.empty:
        raise SystemExit(f"no ERCOTSTATIONINJECTION rows at {ts}")
    old = old.assign(KVLEVEL=old.KVLEVEL.round(2))
    dev = q("SELECT d.BRANCHDEVICEID, d.BRANCHDEVICENAME, d.BRANCHDEVICETYPE, d.FROMSTATIONNAME, d.TOSTATIONNAME, d.KVLEVEL AS DEVICEKV, "
            "EXISTS (SELECT 1 FROM AW.DBO.PARERCOTSTATION p WHERE p.STATION = d.FROMSTATIONNAME AND p.TRANSFORMERENDNAME = d.TRANSFORMERENDNAME) AS ISPAR "
            "FROM AW.DBO.ISOERCOTSEBRANCHDEVICE d")
    files = source_files(cim) if source == "prototype" else None
    if files is None:
        mf = q(f"SELECT DISTINCT LINEFILEID, WINDINGFILEID, NODEFILEID FROM {MAP_TABLE} WHERE CIMFILEID = {cim}").iloc[0]
        files = (int(mf.LINEFILEID), int(mf.WINDINGFILEID), None if pd.isna(mf.NODEFILEID) else int(mf.NODEFILEID))
    seg, win, rn = cim_inputs(files)
    dim = build_bus_dim(seg, win)
    legs = attach_bus_dim(legs, dim)
    legs = legs.merge(dev[["BRANCHDEVICENAME", "BRANCHDEVICETYPE", "FROMSTATIONNAME", "TOSTATIONNAME", "BRANCHDEVICEID"]], on="BRANCHDEVICEID", how="left")
    legs = attach_v2(legs, q(v2_terminal_sql(ts)))
    legs.to_csv(out_dir / f"legs_{tag}.csv", index=False)

    drop = q(dropped_sql(ts, cim, source == "table")).rename(columns=str.upper)
    dsum = summarize_dropped(drop)
    drop_dev = drop.merge(dev[["BRANCHDEVICEID", "BRANCHDEVICENAME", "BRANCHDEVICETYPE"]], on="BRANCHDEVICEID", how="left").sort_values("DMW", ascending=False)
    drop_dev.to_csv(out_dir / f"dropped_{tag}.csv", index=False)

    mism = legs[(legs.IN_DIM) & (legs.BUSSTATION != legs.STATION)]
    new = legs.assign(STATION=legs.BUSSTATION)
    new["KVLEVEL"] = legs.BUSKV.round(2)
    gone = classify_not_in_v2(new, dev[["BRANCHDEVICEID", "ISPAR"]])
    in_v2 = new[new.INV2]

    station = compare(new, old, ["STATION"])
    station_v2 = compare(in_v2, old, ["STATION"], new_col="BUS_V2LEGS_MW")
    kv_raw = compare(new, old, ["STATION", "KVLEVEL"])
    rek_all = new.assign(KVLEVEL=new.V2KV.fillna(new.KVLEVEL).round(2))
    kv_rekey_all = compare(rek_all, old, ["STATION", "KVLEVEL"], new_col="BUS_REKEYED_MW")
    kv_rekey_v2 = compare(rek_all[rek_all.INV2], old, ["STATION", "KVLEVEL"], new_col="BUS_V2LEGS_REKEYED_MW")
    gone_rek = gone.assign(KVLEVEL=gone.V2KV.fillna(gone.KVLEVEL).round(2))
    st_exc = explain(station, gone, ["STATION"])
    kv_exc = explain(kv_rekey_all, gone_rek, ["STATION", "KVLEVEL"])
    for name, df in [("station", station), ("station_v2legs", station_v2), ("stationkv_raw", kv_raw), ("stationkv_rekeyed", kv_rekey_all),
                     ("stationkv_rekeyed_v2legs", kv_rekey_v2), ("station_exceptions", st_exc), ("stationkv_exceptions", kv_exc)]:
        df.to_csv(out_dir / f"{name}_{tag}.csv", index=False)
    gone.to_csv(out_dir / f"legs_not_in_station_loader_{tag}.csv", index=False)

    rows = [summarize(station, "station (bus-derived), all legs"), summarize(station_v2, "station (bus-derived), legs the station loader books"),
            summarize(kv_raw, "station-kV raw (bus-derived)"), summarize(kv_rekey_all, "station-kV re-keyed by the station loader's rule, all legs"),
            summarize(kv_rekey_v2, "station-kV re-keyed, legs the station loader books")]
    summary = pd.DataFrame(rows)
    summary["timestamp"] = ts
    summary["bus_rows"] = legs.BUSNUMBER.nunique()
    summary["system_sum_bus_MW"] = round(legs.MW.sum(), 3)
    summary["system_sum_old_MW"] = round(old.MW.sum(), 3)
    summary["old_rows"] = len(old)
    print("  station / station-kV groups are the CIM station and kV of the ASSIGNED BUS; only the sub-69 kV re-key and the PAR / non-booked-leg")
    print("  explanation use the station loader's TERMINAL rule applied to devices.")
    print(summary.drop(columns=["timestamp"]).to_string(index=False))
    print(f"  legs {len(legs)}; bus not in CIM dimension: {int((~legs.IN_DIM).sum())}; bus station differs from SE station: {len(mism)} legs, |MW| {mism.MW.abs().sum():.3f}")
    if len(mism):
        print(mism[["BRANCHDEVICENAME", "SIDE", "STATION", "BUSSTATION", "BUSNUMBER", "MW"]].head(10).to_string(index=False))
    print(f"  methods: {legs.groupby(['MATCHMETHOD', 'ORIENTATIONMETHOD']).size().to_dict()}")
    print(f"  stations in bus only: {sorted(set(new.STATION) - set(old.STATION))}; in old only: {sorted(set(old.STATION) - set(new.STATION))}")
    if len(gone):
        print("  legs the station loader does not book, by reason:")
        print(gone.groupby("REASON").agg(legs=("MW", "size"), devices=("BRANCHDEVICEID", "nunique"), MW=("MW", "sum")).round(3).to_string())
    for lab, exc, cols in [("station", st_exc, ["STATION"]), ("station-kV (re-keyed, all legs)", kv_exc, ["STATION", "KVLEVEL"])]:
        if len(exc):
            print(f"  {lab} exceptions above 1 MW:")
            print(exc[cols + ["BUS_MW" if "BUS_MW" in exc else "BUS_REKEYED_MW", "OLD_MW", "DIFF_MW", "NOT_IN_V2_MW", "RESIDUAL_MW", "DEVICES", "CAUSE"]].to_string(index=False))
    print(f"  dropped flow: no map row {dsum['nomap_rows']} rows {dsum['nomap_mw']:.3f} |MW|; null bus end {dsum['nullend_rows']} rows "
          f"{dsum['nullend_mw']:.3f} |MW|; total {dsum['total_mw']:.3f} |MW| ({'WARN' if dsum['total_mw'] > 1 else 'ok'})")
    if dsum["total_mw"] > 1:
        print(drop_dev.head(10)[["BRANCHDEVICENAME", "BRANCHDEVICETYPE", "KIND", "DMW"]].to_string(index=False))

    kvf = kv_placement_failures(legs)
    kvf.to_csv(out_dir / f"kv_placement_failures_{tag}.csv", index=False)
    print(f"  gate (kV) leg kV placement: legs the station loader books where the bus CIM kV and the station loader kV are both >= 69 and differ: "
          f"{len(kvf)} of {int(legs.INV2.sum())} -> {'PASS' if kvf.empty else 'FAIL'}")
    if len(kvf):
        print(kvf[["BRANCHDEVICENAME", "SIDE", "STATION", "BUSNUMBER", "BUSNAME", "BUSKV", "V2KV", "MW", "MATCHMETHOD"]].head(15).to_string(index=False))
    # placement checks that can fail
    wind_buses = set(win.B.dropna())
    g = bus_degree_table(legs, seg)
    results = {}
    if rn is None:
        print("  placement checks (i) (ii) (iii): NOT EVALUATED, no node file for this window")
    else:
        pure = pure_switching(g, rn, wind_buses)
        dsame = dev[(dev.BRANCHDEVICETYPE == "Line") & (dev.FROMSTATIONNAME == dev.TOSTATIONNAME)].BRANCHDEVICEID
        o = orientation_check(legs, set(dsame), pure)
        results["orientation"] = o
        print(f"  check (i) same-station orientation, pure switching buses touched by same-station lines n={o['n']}: |net| as built p50 {o['built_p50']:.2f} "
              f"p90 {o['built_p90']:.2f}; ends swapped p50 {o['swapped_p50']:.2f} p90 {o['swapped_p90']:.2f} (pass: as-built p90 <= 0.2 x swapped) -> {'PASS' if o['pass'] else 'FAIL'}")
        lg = set(q("SELECT DISTINCT s.STATIONNAME FROM AWDEV.ERCOTRT.ERCOTRTPSSELDDEF l JOIN AWDEV.ERCOTRT.ERCOTRTPSSESTATION s ON s.ERCOTRTPSSESTATIONID = l.STATIONID "
                   "UNION SELECT DISTINCT s.STATIONNAME FROM AWDEV.ERCOTRT.ERCOTRTPSSEGNDEF g JOIN AWDEV.ERCOTRT.ERCOTRTPSSESTATION s ON s.ERCOTRTPSSESTATIONID = g.STATIONID").STATIONNAME)
        if not rn:
            print("  check (ii) KCL: NOT EVALUATED, the node file has no resource-node rows (generator buses cannot be told from switching buses)")
        else:
            k, worst = kcl_check(dim, g, rn, wind_buses, lg)
            results["kcl"] = k
            print(f"  check (ii) KCL per station-kV group of pure switching buses: groups {k['groups']} (multi-bus {k['multi_bus_groups']}), |net| share < 1 MW {k['share_lt1']:.3f} "
                  f"(reported, not a gate: it cannot detect misplacement), p50 {k['p50']:.2f} p90 {k['p90']:.2f} p99 {k['p99']:.2f} max {k['max']:.2f} (tail = loads not in the definitions)")
        two = seg[seg.FS != seg.TS]
        gen_buses = wind_buses - (set(two.F.dropna()) | set(two.T.dropna()))
        gs, gbad = generator_sign_check(legs, dev, gen_buses, rn)
        results["generator_sign"] = gs
        verdict = "NOT EVALUATED (fewer than 10 generator leads)" if gs["pass"] is None else ("PASS" if gs["pass"] else "FAIL")
        print(f"  check (iii) generator-lead sign: same-station leads from a unit bus (winding, no two-station line) to a resource-node bus, |MW| >= 20: n={gs['n']}, "
              f"MW at the unit end > 0 share {gs['share']:.3f} (pass >= 0.9, n >= 10) -> {verdict}")
        if len(gbad):
            print("    negative: " + ", ".join(f"{r.BRANCHDEVICENAME} {r.MW:.0f}" for r in gbad.head(8).itertuples()))
    summary.to_csv(out_dir / f"summary_{tag}.csv", index=False)
    return summary, results, dsum


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--timestamp", required=True, action="append", help="flow timestamp, e.g. '2026-09-05 12:57:00' (repeatable)")
    ap.add_argument("--source", choices=["prototype", "table"], default="prototype")
    ap.add_argument("--out", default=str(OUT_DIR))
    ap.add_argument("--check-loader-select", action="store_true", help="also run the loader's complete INSERT SELECT (prototype only)")
    a = ap.parse_args()
    for ts in a.timestamp:
        run(ts, a.source, Path(a.out), a.check_loader_select)


if __name__ == "__main__":
    main()
