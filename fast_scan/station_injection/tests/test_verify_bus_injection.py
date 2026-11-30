"""verify_ercot_bus_injection: SQL extraction from the committed .sql files and the pure comparison logic. No database."""
import sys
from pathlib import Path

import pandas as pd
import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import verify_ercot_bus_injection as v  # noqa: E402


def test_map_select_is_the_proc_insert_select_with_bound_file():
    sel = v.map_select(387)
    assert sel.lstrip().upper().startswith("WITH SRC AS")
    assert ":P_CIMFILEID" not in sel and "387 IS NULL OR s.CIMFILEID = 387" in sel
    assert "NULL IS NULL" in v.map_select(None)


def test_map_columns_match_select_width():
    cols = v.map_columns()
    assert cols[0] == "CIMFILEID" and "ORIENTATIONMETHOD" in cols and cols[-1] == "BUILDTIMESTAMP"
    assert len(cols) == len(set(cols)) == 27


def test_leg_query_splices_flow_map_and_loader_ctes_once():
    sql = v.prototype_leg_sql("2026-09-05 12:57:00", 387)
    assert sql.upper().count("\nWITH ") == 0
    assert sql.startswith("WITH BUSWINDOW AS") and "TMP_FLOW AS" in sql and "MAPSEL (CIMFILEID" in sql
    assert "ERCOTBUSINJECTIONWINDOW" not in sql
    assert "FROM AWDEV.ERCOTRT.ERCOTSEBRANCHBUSMAP" not in sql and "JOIN AWDEV.ERCOTRT.ERCOTSEBRANCHBUSMAP" not in sql
    assert sql.rstrip().endswith("SELECT * FROM LEGFLOW")
    assert '"TIMESTAMP" = \'2026-09-05 12:57:00\'' in sql


def test_table_leg_query_reads_the_real_map_table():
    assert "FROM AWDEV.ERCOTRT.ERCOTSEBRANCHBUSMAP" in v.table_leg_sql("2026-09-05 12:57:00")


def test_redacted_select_prototype_wraps_map_cte():
    sql = v.redacted_select(387, with_map=True)
    assert sql.startswith("WITH MAPSEL (CIMFILEID") and "JOIN MAPSEL" in sql
    assert "INSERT" not in sql.upper().split("SELECT", 1)[0]


def test_station_loader_ctes_extract():
    sql = v.v2_terminal_sql("2026-09-05 12:57:00")
    for name in ("MIRROR AS (", "REKEY_TARGET AS (", "TERMINAL AS ("):
        assert name in sql
    assert sql.rstrip().endswith("< EFFECTIVE_TO")


def test_loader_has_at_most_two_temp_tables():
    body = v.proc_dollar_body(v.BUS_SQL.read_text(), "SP_LOAD_ERCOT_BUS_INJECTION")
    assert body.upper().count("TEMPORARY TABLE") == 2


def test_splice_requires_with():
    with pytest.raises(Exception):
        v.splice_ctes("A AS (SELECT 1)", "SELECT 1")
    assert v.splice_ctes("A AS (SELECT 1)", "WITH B AS (SELECT 2) SELECT * FROM B").startswith("WITH A AS (SELECT 1),\nB AS")


def test_compare_flags_difference_and_one_sided_keys():
    new = pd.DataFrame({"STATION": ["A", "B", "C"], "MW": [10.0, 5.0, 3.0]})
    old = pd.DataFrame({"STATION": ["A", "B", "D"], "MW": [10.5, 2.0, 7.0]})
    out = v.compare(new, old, ["STATION"]).set_index("STATION")
    assert out.loc["A", "WITHIN_TOL"] and not out.loc["B", "WITHIN_TOL"]
    assert out.loc["C", "STATUS"] == "NEW_ONLY" and out.loc["D", "STATUS"] == "OLD_ONLY"
    assert out.loc["B", "DIFF_MW"] == pytest.approx(3.0)
    s = v.summarize(out.reset_index(), "x")
    assert (s["compared"], s["within_1MW"], s["new_only"], s["old_only"]) == (4, 1, 1, 1)


def test_attach_v2_matches_from_by_device_and_to_by_device_and_station():
    legs = pd.DataFrame({"BRANCHDEVICEID": [1, 1, 2, 3], "SIDE": ["FROM", "TO", "FROM", "FROM"],
                         "STATION": ["S", "T", "S", "S"], "KV": [13.8, 138.0, 138.0, 69.0], "MW": [1.0, -1.0, 2.0, 3.0]})
    v2 = pd.DataFrame({"BRANCHDEVICEID": [1, 1, 2], "STATIONNAME": ["S", "T", "S"], "V2KV": [138.0, 138.0, 138.0],
                       "USE_FROMMW": [True, False, True]})
    out = v.attach_v2(legs, v2)
    assert out.INV2.tolist() == [True, True, True, False]
    assert out.V2KV.tolist()[0] == 138.0


def test_classification_and_station_cause():
    legs = pd.DataFrame({"BRANCHDEVICEID": [10, 11], "STATION": ["P", "L"], "MW": [0.2, 25.0], "INV2": [False, False],
                         "BRANCHDEVICENAME": ["PS1", "VFT"]})
    dev = pd.DataFrame({"BRANCHDEVICEID": [10, 11], "BRANCHDEVICETYPE": ["Transformer", "Transformer"], "ISPAR": [True, False]})
    gone = v.classify_not_in_v2(legs, dev)
    assert gone.set_index("STATION").REASON.to_dict() == {"P": "PAR", "L": "TRANSFORMER_NOT_PAR"}
    legs2 = legs.assign(MATCHMETHOD=["WINDINGKV", "TRANSFORMERNAME"])
    assert v.classify_not_in_v2(legs2, dev).set_index("STATION").REASON["L"] == "TRANSFORMERNAME_NOT_IN_V2"
    cmp_df = pd.DataFrame({"STATION": ["L", "Z"], "BUS_MW": [0.0, 9.0], "OLD_MW": [-25.0, 0.0], "DIFF_MW": [25.0, 9.0],
                           "WITHIN_TOL": [False, False], "STATUS": ["BOTH", "BOTH"]})
    out = v.explain_station(cmp_df, gone).set_index("STATION")
    assert out.loc["L", "CAUSE"].startswith("LEGS_NOT_IN_STATION_LOADER") and out.loc["Z", "CAUSE"] == "UNEXPLAINED"


def test_single_window_definition_used_everywhere():
    text = v.BUS_SQL.read_text()
    assert text.count("MIN(CIMFILEID)") == 0 and "P_LOOKBACK" not in text
    assert "CURRENT_DATE" not in text and "CURRENT_TIMESTAMP()::" not in text
    for proc in ("SP_BUILD_ERCOT_BUS_INJECTION_MAP", "SP_LOAD_ERCOT_BUS_INJECTION", "SP_REFRESH_ERCOT_BUS_INJECTION"):
        assert "ERCOTCIMEFFECTIVEDATE" not in v.proc_dollar_body(text, proc)
    cte_text = v.window_cte()
    assert cte_text.startswith("BUSWINDOW AS (") and "HASLINES DESC" in cte_text and "ROW_NUMBER" in cte_text


def test_refresh_has_no_cursor_call_into_loop_variable_pattern():
    body = v.proc_dollar_body(v.BUS_SQL.read_text(), "SP_REFRESH_ERCOT_BUS_INJECTION")
    assert "(:r." not in body
    assert "P_FIRST_DATE" not in body and "nothing new" in body and "bus table empty" in body
    assert "RESULTSET" in body and "LET c1 CURSOR FOR rs;" in body and "FOR r IN c1 DO" in body and "LET v_id NUMBER := r.CIMFILEID;" in body
    assert "ARRAY" not in body.upper().replace("BOOLOR_AGG", "") and "ARRAY_CONTAINS" not in body


def test_task_created_suspended_and_resume_is_commented():
    text = v.BUS_SQL.read_text()
    lines = [ln for ln in text.splitlines() if "RESUME" in ln]
    assert lines and all(ln.lstrip().startswith("--") for ln in lines)
    assert "GRANT SELECT ON ALL TABLES" not in text


def test_transformer_to_end_null_counts_as_dropped_unless_starleg():
    sub = v.dropped_subquery()
    assert "COALESCE(m.STARLEG, FALSE)" in sub and "'Line' OR NOT" in sub


def test_dropped_subquery_extracts_balanced_select():
    sub = v.dropped_subquery()
    assert sub.startswith("(") and sub.endswith(")") and "TSSUM" in sub and "ERCOTSEBRANCHBUSMAP" in sub
    assert "FROM MAPSEL" in v.dropped_sql("2026-09-05 12:57:00", 387, False) or "JOIN MAPSEL" in v.dropped_sql("2026-09-05 12:57:00", 387, False) \
        or "LEFT JOIN MAPSEL" in v.dropped_sql("2026-09-05 12:57:00", 387, False)


def test_summarize_dropped():
    d = pd.DataFrame({"BRANCHDEVICEID": [1, 2, 3], "KIND": ["NOMAP", "NULLEND", "NULLEND"], "DMW": [3.0, 0.5, 0.25]})
    s = v.summarize_dropped(d)
    assert (s["nomap_rows"], s["nullend_rows"]) == (1, 2) and s["total_mw"] == pytest.approx(3.75)
    assert v.summarize_dropped(d.iloc[0:0])["total_mw"] == 0.0


def _seg():
    return pd.DataFrame({"F": [1, 2, 2], "T": [2, 3, 4], "FS": ["A", "A", "A"], "TS": ["A", "A", "B"], "FK": [138.0] * 3, "TK": [138.0, 138.0, 69.0]})


def test_bus_dim_lines_then_windings_and_attach():
    win = pd.DataFrame({"B": [4, 9], "STATION": ["B", "C"], "NOMINALKV": [69.0, 13.8]})
    dim = v.build_bus_dim(_seg(), win)
    assert dim.loc[1, "BUSSTATION"] == "A" and dim.loc[9, "BUSSTATION"] == "C" and dim.loc[4, "BUSKV"] == 69.0
    legs = pd.DataFrame({"BUSNUMBER": [1, 9, 77], "STATION": ["A", "X", "Z"], "KV": [138.0, 13.8, 5.0], "MW": [1.0, 2.0, 3.0]})
    out = v.attach_bus_dim(legs, dim)
    assert out.IN_DIM.tolist() == [True, True, False]
    assert out.BUSSTATION.tolist() == ["A", "C", "Z"]
    assert (out.BUSSTATION != out.STATION)[out.IN_DIM].tolist() == [False, True]


def test_orientation_check_prefers_built_over_swapped():
    n = 30
    rows = []
    for i in range(n):
        a, b, c = 10 * i + 1, 10 * i + 2, 10 * i + 3
        rows += [(f"L{i}", "FROM", a, 40.0), (f"L{i}", "TO", b, -40.0), (f"S{i}", "FROM", b, 40.0), (f"S{i}", "TO", c, -40.0)]
    legs = pd.DataFrame(rows, columns=["BRANCHDEVICEID", "SIDE", "BUSNUMBER", "MW"]).assign(BRANCHDEVICETYPE="Line")
    seg = pd.DataFrame({"F": [10 * i + 1 for i in range(n)] + [10 * i + 2 for i in range(n)], "T": [10 * i + 2 for i in range(n)] + [10 * i + 3 for i in range(n)]})
    g = v.bus_degree_table(legs, seg)
    pure = v.pure_switching(g, set(), set())
    same = {f"S{i}" for i in range(n)}
    res = v.orientation_check(legs, same, pure)
    assert res["n"] == n and res["pass"] and res["built_p90"] <= 0.2 * res["swapped_p90"]
    bad = legs.copy()
    sw = bad.BRANCHDEVICEID.isin(same)
    bad.loc[sw, "BUSNUMBER"] = bad[sw].BUSNUMBER.map(lambda b: b + 1 if b % 10 == 2 else b - 1)
    g2 = v.bus_degree_table(bad, seg)
    res2 = v.orientation_check(bad, same, v.pure_switching(g2, set(), set()))
    assert not res2["pass"]


def test_kcl_groups_only_pure_and_reports_percentiles():
    n = 25
    idx = list(range(1, n + 1))
    dim = pd.DataFrame({"BUSSTATION": [f"S{i}" for i in idx], "BUSKV": [138.0] * n}, index=idx)
    g = pd.DataFrame({"NET": [0.1] * n, "NLINE": [2.0] * n, "NXF": [0.0] * n, "CIMDEG": [2.0] * n}, index=idx)
    res, _ = v.kcl_check(dim, g, set(), set(), set())
    assert res["groups"] == n and "pass" not in res and res["p99"] == pytest.approx(0.1) and res["share_lt1"] == 1.0
    g2 = g.copy()
    g2.loc[1:10, "NET"] = 50.0
    assert v.kcl_check(dim, g2, set(), set(), set())[0]["share_lt1"] == pytest.approx(0.6)
    res2, _ = v.kcl_check(dim, g, {1, 2}, set(), {"S3"})
    assert res2["groups"] == n - 3


def test_generator_sign_check_independent_of_end_naming_and_skips_non_generator_leads():
    dev = pd.DataFrame({"BRANCHDEVICEID": list(range(25)), "BRANCHDEVICETYPE": "Line", "FROMSTATIONNAME": "S", "TOSTATIONNAME": "S"})
    rows = []
    for i in range(20):  # unit bus 100+i is the TO end for even devices, the FROM end for odd ones; it always pushes out
        unit_side, other = ("TO", "FROM") if i % 2 == 0 else ("FROM", "TO")
        rows += [(i, unit_side, 100 + i, 30.0), (i, other, 500 + i, -30.0)]
    for i in range(20, 25):  # unit bus with a negative flow but no resource-node partner: not a generator lead, not sampled
        rows += [(i, "FROM", 100 + i, -80.0), (i, "TO", 600 + i, 80.0)]
    legs = pd.DataFrame(rows, columns=["BRANCHDEVICEID", "SIDE", "BUSNUMBER", "MW"])
    units, rn = set(range(100, 125)), set(range(500, 520))
    res, bad = v.generator_sign_check(legs, dev, units, rn)
    assert res["n"] == 20 and res["share"] == 1.0 and res["pass"] and bad.empty
    flipped = legs.assign(MW=-legs.MW)
    assert not v.generator_sign_check(flipped, dev, units, rn)[0]["pass"]


def test_generator_sign_check_not_evaluated_with_few_leads():
    dev = pd.DataFrame({"BRANCHDEVICEID": [1], "BRANCHDEVICETYPE": "Line", "FROMSTATIONNAME": "S", "TOSTATIONNAME": "S"})
    legs = pd.DataFrame({"BRANCHDEVICEID": [1, 1], "SIDE": ["FROM", "TO"], "BUSNUMBER": [100, 500], "MW": [30.0, -30.0]})
    res, _ = v.generator_sign_check(legs, dev, {100}, {500})
    assert res["n"] == 1 and res["pass"] is None


def test_kv_placement_gate_ignores_rekey_and_catches_wrong_voltage_bus():
    legs = pd.DataFrame({"BRANCHDEVICENAME": ["MEXIA_AT1_H", "OK_LINE", "GSU", "NOT_BOOKED"], "BUSKV": [138.0, 138.0, 13.8, 138.0],
                         "V2KV": [69.0, 138.0, 138.0, 69.0], "INV2": [True, True, True, False]})
    bad = v.kv_placement_failures(legs)
    assert bad.BRANCHDEVICENAME.tolist() == ["MEXIA_AT1_H"]


def test_name_fallback_picks_winding_by_device_kv_and_star_needs_star_row():
    text = v.BUS_SQL.read_text()
    assert "ABS(o.NOMINALKV - d.KVLEVEL) <= 0.05" in text and "'TRANSFORMERNAME'" in text
    assert "COUNT(DISTINCT st.WINDINGTEID) AS NSTAR" in text and "p.NMIR = 0 AND p.NSTAR >= 1" in text
    assert "NULLIF(LISTAGG(CIMFILEID" in text
    body = v.proc_dollar_body(text, "SP_REFRESH_ERCOT_BUS_INJECTION")
    assert "SELECT DISTINCT CIMFILEID FROM AWDEV.ERCOTRT.ERCOTBUSINJECTION" not in body
