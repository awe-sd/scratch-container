#!/usr/bin/env python
"""Generate bus_injection_query.sql: what SP_BUILD_ERCOT_BUS_INJECTION_MAP + SP_LOAD_ERCOT_BUS_INJECTION would insert
into ERCOTBUSINJECTION for a date range, as ONE read-only SELECT with no table of ours behind it.

Nothing here restates the logic: every CTE is read out of sp_load_ercot_bus_injection.sql (map select, window view, loader
temp tables and INSERT SELECT) and the station loader's MIRROR / REKEY_TARGET / TERMINAL CTEs out of
sp_load_ercot_station_injection_v2.sql, then only re-bound (temp tables -> CTEs, :P_START_DATE / :v_end / :v_devices ->
expressions, window view -> CTE, map table -> CTE, map build filtered to the windows overlapping the range). A test
regenerates the text and fails if the committed .sql differs, so the file cannot drift from the procedures.

  uv run python fast_scan/station_injection/build_bus_injection_query.py          # rewrite bus_injection_query.sql
  uv run python fast_scan/station_injection/build_bus_injection_query.py --check  # exit 1 if the file is stale
"""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import proc_extraction as pe  # noqa: E402
import verify_ercot_bus_injection as v  # noqa: E402

QUERY_FILE = HERE / "bus_injection_query.sql"
START_TOKEN = "{{START_DATE}}"
END_TOKEN = "{{END_DATE}}"
BUS_TABLE = "AWDEV.ERCOTRT.ERCOTBUSINJECTION"
BUS_COLUMNS = ["TIMESTAMP", "CIMFILEID", "BUSNUMBER", "BUSNAME", "NMMSSTATIONCODE", "KVLEVEL", "NETINJECTIONMW"]

_START = f"TO_DATE('{START_TOKEN}')"
_END = f"(DATEADD(DAY, 1, TO_DATE('{END_TOKEN}'))::TIMESTAMP_NTZ)"
MAP_FILE_FILTER = "(:P_CIMFILEID IS NULL OR s.CIMFILEID = :P_CIMFILEID)"
WINDOW_RANGE_FILTER = (f"(s.EFFECTIVE_FROM < DATEADD(MINUTE, -30, {_END}) "
                       f"AND s.EFFECTIVE_TO > DATEADD(MINUTE, -30, {_START}::TIMESTAMP_NTZ))")


def bind_range(text):
    """Procedure variables -> expressions of the two date tokens (v_end is the proc's DATEADD(DAY, 1, P_END_DATE))."""
    text = text.replace(":P_START_DATE", _START).replace(":v_end", _END)
    text = text.replace(":v_devices", "(SELECT V_DEVICES FROM DEVCOUNT)")
    left = re.findall(r"(?<!:):[A-Za-z_]\w*", text)
    if left:
        raise pe.ProcExtractionError(f"unbound variables left: {sorted(set(left))}")
    return text


def _loader_body():
    return v.proc_dollar_body(v.BUS_SQL.read_text(), "SP_LOAD_ERCOT_BUS_INJECTION")


def _temp_table_select(body, name):
    for stmt in pe.split_statements(body):
        m = re.match(rf"CREATE\s+OR\s+REPLACE\s+TEMPORARY\s+TABLE\s+{name}\s+AS\s+(.*)$", stmt, re.I | re.S)
        if m:
            return m.group(1).strip()
    raise pe.ProcExtractionError(f"temporary table {name} not found in the loader")


def _devcount_select(body):
    m = re.search(r"SELECT\s+COUNT\(\*\)\s+INTO\s+:v_devices\s+(FROM\s+.*?);", body, re.I | re.S)
    if not m:
        raise pe.ProcExtractionError("v_devices count not found in the loader")
    return f"SELECT COUNT(*) AS V_DEVICES {m.group(1)}"


def range_map_select():
    """The map build's INSERT SELECT with the one-file filter replaced by 'window overlaps the load range'."""
    body = v.proc_dollar_body(v.BUS_SQL.read_text(), "SP_BUILD_ERCOT_BUS_INJECTION_MAP")
    sel = v.insert_select(body, v.MAP_TABLE)
    if sel.count(MAP_FILE_FILTER) != 1:
        raise pe.ProcExtractionError("map build's P_CIMFILEID filter not found exactly once")
    return sel.replace(MAP_FILE_FILTER, WINDOW_RANGE_FILTER)


def input_ctes():
    """DEVCOUNT, TMP_FLOW, TMP_SNAPSHOT (the loader's temp tables), BUSWINDOW (the view), MAPSEL (the map table)."""
    body = _loader_body()
    parts = [
        f"DEVCOUNT AS ({_devcount_select(body)})",
        f"TMP_FLOW AS ({_temp_table_select(body, 'TMP_FLOW')})",
        f"TMP_SNAPSHOT AS ({_temp_table_select(body, 'TMP_SNAPSHOT')})",
        v.window_cte(),
        f"MAPSEL ({', '.join(v.map_columns())}) AS ({range_map_select()})",
    ]
    return ",\n".join(parts)


def _loader_select():
    sel = v.insert_select(_loader_body(), BUS_TABLE)
    return sel.replace(v.MAP_TABLE, "MAPSEL")


def _alias_final_select(sel):
    """Name the loader's final select list after the INSERT column list, positionally."""
    chain = v.cte_chain_through(sel, "LEGFLOW")
    tail = sel[len(chain):]
    m = re.match(r"\s*SELECT\s+(.*?)\s+FROM\s+LEGFLOW\b", tail, re.S)
    if not m:
        raise pe.ProcExtractionError("loader final SELECT ... FROM LEGFLOW not found")
    items = pe._split_top_level_commas(m.group(1))
    cols = v.insert_columns(_loader_body(), BUS_TABLE)
    cols = [c.strip('"').upper() for c in cols]
    if cols != BUS_COLUMNS or len(items) != len(cols):
        raise pe.ProcExtractionError(f"loader insert columns {cols} / select items {len(items)} changed")
    aliased = ", ".join(f'{it} AS "{c}"' if c == "TIMESTAMP" else f"{it} AS {c}" for it, c in zip(items, cols))
    return chain + tail[: m.start(1)] + aliased + tail[m.end(1):]


def bus_query_body():
    """The whole query, still containing the two date tokens."""
    return bind_range(v.use_window_cte(v.splice_ctes(input_ctes(), _alias_final_select(_loader_select()))))


def _loader_legs_chain():
    """WIN, LEG, LEGFLOW CTEs of the loader (window and map table stand-ins applied, still has no WITH)."""
    chain = v.cte_chain_through(_loader_select(), "LEGFLOW")
    return v.use_window_cte(chain)


def station_loader_ctes():
    """The station loader's own MIRROR / REKEY_TARGET / TERMINAL CTEs."""
    body = v.proc_dollar_body(v.V2_SQL.read_text(), "SP_LOAD_ERCOT_STATION_INJECTION_V2")
    sel = v.insert_select(body, "AW.DBO.ERCOTSTATIONINJECTION")
    return ",\n".join(v.cte(sel, n) for n in ("MIRROR", "REKEY_TARGET", "TERMINAL"))


def legs_query_body():
    """One row per leg (before the bus sum) with the old loader's own kV for it: for the comparison against ERCOTSTATIONINJECTION."""
    chain = _loader_legs_chain()
    head = v.splice_ctes(input_ctes(), chain)
    sel = f"""{head},
{station_loader_ctes()},
TERM AS (
    SELECT BRANCHDEVICEID, USE_FROMMW, STATIONNAME, EFFECTIVE_FROM, EFFECTIVE_TO, MIN(KVLEVEL) AS V2KV
    FROM TERMINAL GROUP BY BRANCHDEVICEID, USE_FROMMW, STATIONNAME, EFFECTIVE_FROM, EFFECTIVE_TO
),
DEVINFO AS (
    SELECT d.BRANCHDEVICEID, d.BRANCHDEVICENAME, d.BRANCHDEVICETYPE,
           EXISTS (SELECT 1 FROM AW.DBO.PARERCOTSTATION p WHERE p.STATION = d.FROMSTATIONNAME AND p.TRANSFORMERENDNAME = d.TRANSFORMERENDNAME) AS ISPAR
    FROM AW.DBO.ISOERCOTSEBRANCHDEVICE d
)
SELECT f.TS, f.CIMFILEID, f.BRANCHDEVICEID, di.BRANCHDEVICENAME AS DEVICE, di.BRANCHDEVICETYPE AS DEVTYPE, COALESCE(di.ISPAR, FALSE) AS ISPAR,
       f.SIDE, f.BUSNUMBER, f.BUSNAME, f.STATION, f.KV, f.MATCHMETHOD, f.MW, t.V2KV
FROM LEGFLOW f
LEFT JOIN DEVINFO di ON di.BRANCHDEVICEID = f.BRANCHDEVICEID
LEFT JOIN TERM t ON t.BRANCHDEVICEID = f.BRANCHDEVICEID AND t.USE_FROMMW = (f.SIDE = 'FROM') AND (f.SIDE = 'FROM' OR t.STATIONNAME = f.STATION)
 AND f.TS >= t.EFFECTIVE_FROM AND f.TS < t.EFFECTIVE_TO"""
    return bind_range(v.use_window_cte(sel))


def dropped_query_body():
    """The loader's own dropped-flow rows (devices with no map row or a null bus end) per snapshot, with the device name (all rows, DMW may be 0)."""
    sub = v.dropped_subquery().replace(v.MAP_TABLE, "MAPSEL")
    sel = f"""WITH {input_ctes()}
SELECT d.TS, d.BRANCHDEVICEID, di.BRANCHDEVICENAME AS DEVICE, di.BRANCHDEVICETYPE AS DEVTYPE, d.KIND, d.DMW
FROM {sub} d
LEFT JOIN AW.DBO.ISOERCOTSEBRANCHDEVICE di ON di.BRANCHDEVICEID = d.BRANCHDEVICEID"""
    return bind_range(v.use_window_cte(sel))


# ---------------------------------------------------------------------------
# Comparison against AW.DBO.ERCOTSTATIONINJECTION, computed from a materialised legs result (RESULT_SCAN of legs_query_body)
# ---------------------------------------------------------------------------
TOLERANCE_MW = 1.0


def old_range_filter(start, end):
    return (f"\"TIMESTAMP\" >= DATEADD(MINUTE, -30, TO_DATE('{start}')::TIMESTAMP_NTZ) "
            f"AND \"TIMESTAMP\" < DATEADD(MINUTE, -30, DATEADD(DAY, 1, TO_DATE('{end}'))::TIMESTAMP_NTZ)")


def compare_ctes(query_id, start, end):
    """CTEs L, LK (legs at bus-table station / re-keyed kV), BT, OT (timestamps per source), JS (station grain) and JK (station-kV grain).

    A leg is 'in v2' when the station loader books it (V2KV not null); the legs it does not book (PAR, name-placed or same-kV
    transformers, other) sum to NIV2_MW, and RESID_MW = DIFF_MW - NIV2_MW. Station = the bus table's NMMSSTATIONCODE (MIN over the bus's legs).
    """
    return f"""L AS (
    SELECT TS, CIMFILEID, BUSNUMBER, DEVICE, DEVTYPE, ISPAR, MATCHMETHOD, MW, V2KV,
           MIN(STATION) OVER (PARTITION BY TS, CIMFILEID, BUSNUMBER) AS BSTATION, MIN(KV) OVER (PARTITION BY TS, CIMFILEID, BUSNUMBER) AS BKV
    FROM TABLE(RESULT_SCAN('{query_id}'))
),
LK AS (
    SELECT TS, BSTATION AS STATION, CAST(COALESCE(V2KV, BKV) AS NUMBER(6,2)) AS KVR, V2KV IS NOT NULL AS INV2, DEVICE, MW,
           CASE WHEN V2KV IS NOT NULL THEN NULL WHEN ISPAR THEN 'PAR'
                WHEN DEVTYPE = 'Transformer' AND MATCHMETHOD = 'TRANSFORMERNAME' THEN 'TRANSFORMERNAME_NOT_IN_V2'
                WHEN DEVTYPE = 'Transformer' THEN 'TRANSFORMER_NOT_PAR' ELSE 'OTHER' END AS REASON
    FROM L
),
BT AS (SELECT DISTINCT TS FROM LK),
OT AS (SELECT DISTINCT "TIMESTAMP"::TIMESTAMP_NTZ(0) AS TS FROM AW.DBO.ERCOTSTATIONINJECTION WHERE {old_range_filter(start, end)}),
BS AS (
    SELECT TS, STATION, SUM(MW) AS BUS_MW, SUM(IFF(INV2, 0, MW)) AS NIV2_MW,
           LISTAGG(DISTINCT REASON, '+') WITHIN GROUP (ORDER BY REASON) AS REASONS, LISTAGG(DISTINCT IFF(INV2, NULL, DEVICE), ',') AS DEVICES
    FROM LK GROUP BY TS, STATION
),
OS AS (
    SELECT "TIMESTAMP"::TIMESTAMP_NTZ(0) AS TS, NMMSSTATIONCODE AS STATION, SUM(NETINJECTIONMW) AS OLD_MW
    FROM AW.DBO.ERCOTSTATIONINJECTION WHERE {old_range_filter(start, end)} GROUP BY 1, 2
),
JS AS (
    SELECT COALESCE(b.TS, o.TS) AS TS, COALESCE(b.STATION, o.STATION) AS STATION, CAST(NULL AS NUMBER(6,2)) AS KV,
           b.BUS_MW, o.OLD_MW, b.STATION IS NOT NULL AS IN_BUS, o.STATION IS NOT NULL AS IN_OLD,
           ZEROIFNULL(b.BUS_MW) - ZEROIFNULL(o.OLD_MW) AS DIFF_MW, ZEROIFNULL(b.NIV2_MW) AS NIV2_MW, b.REASONS, b.DEVICES
    FROM BS b FULL OUTER JOIN OS o ON o.TS = b.TS AND o.STATION = b.STATION
),
BK AS (
    SELECT TS, STATION, KVR, SUM(MW) AS BUS_MW, SUM(IFF(INV2, 0, MW)) AS NIV2_MW,
           LISTAGG(DISTINCT REASON, '+') WITHIN GROUP (ORDER BY REASON) AS REASONS, LISTAGG(DISTINCT IFF(INV2, NULL, DEVICE), ',') AS DEVICES
    FROM LK GROUP BY TS, STATION, KVR
),
OK_ AS (
    SELECT "TIMESTAMP"::TIMESTAMP_NTZ(0) AS TS, NMMSSTATIONCODE AS STATION, CAST(KVLEVEL AS NUMBER(6,2)) AS KVR, SUM(NETINJECTIONMW) AS OLD_MW
    FROM AW.DBO.ERCOTSTATIONINJECTION WHERE {old_range_filter(start, end)} GROUP BY 1, 2, 3
),
JK AS (
    SELECT COALESCE(b.TS, o.TS) AS TS, COALESCE(b.STATION, o.STATION) AS STATION, COALESCE(b.KVR, o.KVR) AS KV,
           b.BUS_MW, o.OLD_MW, b.STATION IS NOT NULL AS IN_BUS, o.STATION IS NOT NULL AS IN_OLD,
           ZEROIFNULL(b.BUS_MW) - ZEROIFNULL(o.OLD_MW) AS DIFF_MW, ZEROIFNULL(b.NIV2_MW) AS NIV2_MW, b.REASONS, b.DEVICES
    FROM BK b FULL OUTER JOIN OK_ o ON o.TS = b.TS AND o.STATION = b.STATION AND o.KVR = b.KVR
)"""


def _joined(grain):
    j = "JS" if grain == "STATION" else "JK"
    return (f"(SELECT j.*, DIFF_MW - NIV2_MW AS RESID_MW FROM {j} j "
            f"JOIN BT ON BT.TS = j.TS JOIN OT ON OT.TS = j.TS)")


def summary_sql(query_id, start, end, grain):
    """Per station (or station-kV): additive columns, so months and sub-chunks merge by summing. Rows only at timestamps present in both sources."""
    keys = "STATION" if grain == "STATION" else "STATION, KV"
    t = TOLERANCE_MW
    return f"""WITH {compare_ctes(query_id, start, end)}
SELECT {keys}, COUNT(*) AS ROWS_TOTAL, COUNT_IF(IN_BUS AND IN_OLD) AS ROWS_BOTH, COUNT_IF(ABS(DIFF_MW) <= {t}) AS ROWS_WITHIN_1MW,
       COUNT_IF(IN_BUS AND NOT IN_OLD) AS ROWS_ONLY_BUS, COUNT_IF(IN_OLD AND NOT IN_BUS) AS ROWS_ONLY_OLD,
       MAX(ABS(DIFF_MW)) AS MAX_ABS_DIFF, SUM(DIFF_MW) AS SUM_DIFF, SUM(ABS(DIFF_MW)) AS SUM_ABS_DIFF,
       COUNT_IF(ABS(DIFF_MW) > {t} AND ABS(RESID_MW) <= {t}) AS ROWS_INTENDED, COUNT_IF(ABS(DIFF_MW) > {t} AND ABS(RESID_MW) > {t}) AS ROWS_UNEXPLAINED,
       SUM(IFF(ABS(DIFF_MW) > {t} AND ABS(RESID_MW) > {t}, ABS(RESID_MW), 0)) AS SUM_ABS_RESID_UNEXPLAINED,
       MAX(IFF(ABS(DIFF_MW) > {t} AND ABS(RESID_MW) > {t}, ABS(RESID_MW), 0)) AS MAX_ABS_RESID_UNEXPLAINED,
       MIN(IFF(ABS(DIFF_MW) > {t} AND ABS(RESID_MW) > {t}, TS, NULL)) AS FIRST_UNEXPLAINED_TS, MAX(IFF(ABS(DIFF_MW) > {t} AND ABS(RESID_MW) > {t}, TS, NULL)) AS LAST_UNEXPLAINED_TS,
       LISTAGG(DISTINCT IFF(ABS(DIFF_MW) > {t} AND ABS(RESID_MW) > {t}, DEVICES, NULL), '|') AS UNEXPLAINED_DEVICES
FROM {_joined(grain)}
GROUP BY {keys}
ORDER BY {keys}"""


def exceptions_sql(query_id, start, end):
    """Every station-hour and station-kV-hour above tolerance at timestamps present in both sources."""
    t = TOLERANCE_MW

    def part(grain):
        kv = "CAST(NULL AS NUMBER(6,2))" if grain == "STATION" else "KV"
        return (f"SELECT '{grain}' AS GRAIN, TS, STATION, {kv} AS KV, BUS_MW, OLD_MW, DIFF_MW, NIV2_MW, RESID_MW,\n"
                f"       IFF(ABS(RESID_MW) <= {t}, 'INTENDED', 'UNEXPLAINED') AS CAUSE_CLASS, REASONS, LEFT(DEVICES, 300) AS DEVICES\n"
                f"FROM {_joined(grain)} WHERE ABS(DIFF_MW) > {t}")
    return f"WITH {compare_ctes(query_id, start, end)}\n{part('STATION')}\nUNION ALL\n{part('STATIONKV')}\nORDER BY 1, 2, 3, 4"


def timestamps_sql(query_id, start, end):
    """Timestamps in one source only, with how many station rows each side has."""
    return f"""WITH {compare_ctes(query_id, start, end)}
SELECT COALESCE(b.TS, o.TS) AS TS, b.TS IS NOT NULL AS IN_BUS, o.TS IS NOT NULL AS IN_OLD
FROM BT b FULL OUTER JOIN OT o ON o.TS = b.TS WHERE b.TS IS NULL OR o.TS IS NULL ORDER BY 1"""


def counts_sql(query_id, start, end):
    """Month totals: timestamps per source and in both, bus rows implied by the legs (check against the streamed CSV), system MW."""
    return f"""WITH {compare_ctes(query_id, start, end)},
BUSROWS AS (SELECT TS, CIMFILEID, BUSNUMBER, SUM(MW) AS MW FROM L GROUP BY TS, CIMFILEID, BUSNUMBER)
SELECT (SELECT COUNT(*) FROM BT) AS TS_BUS, (SELECT COUNT(*) FROM OT) AS TS_OLD, (SELECT COUNT(*) FROM BT JOIN OT USING (TS)) AS TS_BOTH,
       (SELECT COUNT(*) FROM BUSROWS) AS BUS_ROWS_FROM_LEGS, (SELECT SUM(MW) FROM BUSROWS) AS BUS_SUM_MW,
       (SELECT LISTAGG(DISTINCT CIMFILEID, ',') FROM BUSROWS) AS CIMFILES"""


def causes_sql(query_id, start, end):
    """Legs the station loader does not book, per reason and device: hours, signed and absolute MW."""
    return f"""WITH {compare_ctes(query_id, start, end)}
SELECT REASON, DEVICE, COUNT(*) AS LEGS, COUNT(DISTINCT TS) AS HOURS, SUM(MW) AS SUM_MW, SUM(ABS(MW)) AS SUM_ABS_MW
FROM LK WHERE NOT INV2 GROUP BY REASON, DEVICE ORDER BY REASON, SUM_ABS_MW DESC"""


def placement_ctes(query_id, start, end):
    """PL (legs of a materialised legs result), FILES (line / winding file per CIM window, from the map build's own WIN CTE),
    DIM (bus dimension per window: line-segment ends first, then non-star windings; as verify_ercot_bus_injection.build_bus_dim) and PLX (legs + flags)."""
    chain = v.cte_chain_through(range_map_select(), "WIN")
    chain = chain[len("WITH"):].lstrip() if chain.upper().startswith("WITH") else chain
    files = fill(bind_range(v.use_window_cte(f"""{v.window_cte()},
{chain},
FILES AS (SELECT DISTINCT CIMFILEID, LINEFILEID, WINDINGFILEID FROM WIN)""")), start, end)
    return files + f""",
PL AS (SELECT TS, CIMFILEID, BRANCHDEVICEID, DEVICE, SIDE, BUSNUMBER, STATION, KV, V2KV, MW FROM TABLE(RESULT_SCAN('{query_id}'))),
DIM AS (
    SELECT CIMFILEID, BUS, STATION, KV FROM (
        SELECT f.CIMFILEID, TRY_TO_NUMBER(s.FROMNUM) AS BUS, s.FROMSTATION AS STATION, s.FROMKV AS KV, 1 AS PRI
        FROM FILES f JOIN AWDEV.ERCOTRT.ERCOTLINESEGMENT s ON s.CIMFILEID = f.LINEFILEID
        UNION ALL
        SELECT f.CIMFILEID, TRY_TO_NUMBER(s.TONUM), s.TOSTATION, s.TOKV, 1
        FROM FILES f JOIN AWDEV.ERCOTRT.ERCOTLINESEGMENT s ON s.CIMFILEID = f.LINEFILEID
        UNION ALL
        SELECT f.CIMFILEID, TRY_TO_NUMBER(t.FROMNUM), t.STATION, t.NOMINALKV, 3
        FROM FILES f JOIN AWDEV.ERCOTRT.ERCOTTRANSFORMERWINDING t ON t.CIMFILEID = f.WINDINGFILEID AND t.NOMINALKV <> 1
    ) WHERE BUS IS NOT NULL
    QUALIFY ROW_NUMBER() OVER (PARTITION BY CIMFILEID, BUS ORDER BY PRI, STATION, KV) = 1
),
PLX AS (
    SELECT l.*, d.STATION AS BUSSTATION, d.KV AS BUSKV, d.BUS IS NULL AS NOT_IN_DIM,
           d.BUS IS NOT NULL AND d.STATION <> l.STATION AS STATION_MISMATCH,
           l.V2KV >= 69 AND COALESCE(d.KV, l.KV) >= 69 AND ABS(COALESCE(d.KV, l.KV) - l.V2KV) > 0.05 AS KV_FAIL
    FROM PL l LEFT JOIN DIM d ON d.CIMFILEID = l.CIMFILEID AND d.BUS = l.BUSNUMBER
)"""


def placement_counts_sql(query_id, start, end):
    """Month counts of the three placement gates over every leg-hour."""
    return f"""WITH {placement_ctes(query_id, start, end)}
SELECT COUNT(*) AS LEGS, COUNT_IF(KV_FAIL) AS KV_FAIL_LEGS, COALESCE(SUM(IFF(KV_FAIL, ABS(MW), 0)), 0) AS KV_FAIL_ABS_MW,
       COUNT_IF(STATION_MISMATCH) AS STATION_MISMATCH_LEGS, COALESCE(SUM(IFF(STATION_MISMATCH, ABS(MW), 0)), 0) AS STATION_MISMATCH_ABS_MW,
       COUNT_IF(NOT_IN_DIM) AS NOT_IN_DIM_LEGS, COALESCE(SUM(IFF(NOT_IN_DIM, ABS(MW), 0)), 0) AS NOT_IN_DIM_ABS_MW
FROM PLX"""


def placement_list_sql(query_id, start, end, cap=100):
    """Failing legs grouped by (check, window, device, side, bus), the cap most frequent per check."""
    parts = []
    for check, flag in (("KV_FAIL", "KV_FAIL"), ("STATION_MISMATCH", "STATION_MISMATCH"), ("NOT_IN_DIM", "NOT_IN_DIM")):
        parts.append(f"""SELECT '{check}' AS CHECK_NAME, CIMFILEID, DEVICE, SIDE, BUSNUMBER, STATION AS LEG_STATION, KV AS LEG_KV, V2KV, BUSSTATION, BUSKV,
       COUNT(*) AS HOURS, SUM(ABS(MW)) AS ABS_MW, MIN(TS) AS FIRST_TS, MAX(TS) AS LAST_TS
FROM PLX WHERE {flag} GROUP BY ALL QUALIFY ROW_NUMBER() OVER (ORDER BY COUNT(*) DESC) <= {cap}""")
    return f"WITH {placement_ctes(query_id, start, end)}\n" + "\nUNION ALL\n".join(f"SELECT * FROM ({p})" for p in parts)


HEADER = """-- bus_injection_query.sql  (GENERATED by build_bus_injection_query.py from sp_load_ercot_bus_injection.sql; do not edit by hand)
--
-- One read-only SELECT: the rows SP_BUILD_ERCOT_BUS_INJECTION_MAP + SP_LOAD_ERCOT_BUS_INJECTION(start, end) would insert into
-- AWDEV.ERCOTRT.ERCOTBUSINJECTION for the days start..end (a stamp belongs to the day of stamp + 30 min), computed from the CIM model
-- windows (CTE BUSWINDOW), the device -> bus map of the windows overlapping the range (CTE MAPSEL), the hourly snapshot selection
-- (TMP_SNAPSHOT) and the legs (LEGFLOW). Only needs SELECT; reads no table the procedures create.
--
-- To run: replace the two tokens below (find/replace in the worksheet), then run the whole statement. Dates are YYYY-MM-DD.
--     {{START_DATE}}  first day, e.g. 2026-09-01
--     {{END_DATE}}    last day (inclusive), e.g. 2026-09-07
-- Cost grows with the range (ISOERCOTSEBRANCH is bounded by TIMESTAMP); a month is the sensible size.
-- Output: TIMESTAMP, CIMFILEID, BUSNUMBER, BUSNAME, NMMSSTATIONCODE, KVLEVEL, NETINJECTIONMW (positive = bus into the branch).
"""


def render():
    return HEADER + "\n" + bus_query_body().rstrip() + ";\n"


def query_text():
    return QUERY_FILE.read_text()


def dropped_query_body_filled(start, end):
    return fill(dropped_query_body(), start, end)


def fill(sql, start, end):
    return sql.replace(START_TOKEN, str(start)).replace(END_TOKEN, str(end))


def main():
    text = render()
    if "--check" in sys.argv:
        ok = QUERY_FILE.exists() and QUERY_FILE.read_text() == text
        print("bus_injection_query.sql is current" if ok else "bus_injection_query.sql is STALE: rerun build_bus_injection_query.py")
        raise SystemExit(0 if ok else 1)
    QUERY_FILE.write_text(text)
    print(f"wrote {QUERY_FILE} ({len(text)} chars)")


if __name__ == "__main__":
    main()
