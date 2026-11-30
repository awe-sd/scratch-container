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
    assert len(cols) == len(set(cols)) == 26


def test_leg_query_splices_flow_map_and_loader_ctes_once():
    sql = v.prototype_leg_sql("2026-09-05 12:57:00", 387)
    assert sql.upper().count("\nWITH ") == 0
    assert sql.startswith("WITH TMP_FLOW AS") and "MAPSEL (CIMFILEID" in sql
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
    legs = pd.DataFrame({"BRANCHDEVICEID": [10, 11], "STATION": ["P", "L"], "MW": [0.2, 25.0], "INV2": [False, False]})
    dev = pd.DataFrame({"BRANCHDEVICEID": [10, 11], "BRANCHDEVICETYPE": ["Transformer", "Transformer"], "ISPAR": [True, False]})
    gone = v.classify_not_in_v2(legs, dev)
    assert gone.set_index("STATION").REASON.to_dict() == {"P": "PAR", "L": "TRANSFORMER_NOT_PAR"}
    cmp_df = pd.DataFrame({"STATION": ["L", "Z"], "BUS_MW": [0.0, 9.0], "OLD_MW": [-25.0, 0.0], "DIFF_MW": [25.0, 9.0],
                           "WITHIN_TOL": [False, False], "STATUS": ["BOTH", "BOTH"]})
    out = v.explain_station(cmp_df, gone).set_index("STATION")
    assert out.loc["L", "CAUSE"].startswith("LEGS_NOT_IN_STATION_LOADER") and out.loc["Z", "CAUSE"] == "UNEXPLAINED"
