"""bus_injection_query.sql generator (cannot drift from the procedures) and the history runner's pure logic. No database."""
import re
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import build_bus_injection_query as bq  # noqa: E402
import run_bus_injection_history as run  # noqa: E402
import verify_ercot_bus_injection as v  # noqa: E402


# ---- the query file against the procedures -----------------------------------------------------------------------------
def test_committed_query_is_what_the_procedures_generate():
    assert bq.QUERY_FILE.read_text() == bq.render(), "bus_injection_query.sql is stale: run build_bus_injection_query.py"


def test_query_is_one_read_only_select_with_two_tokens():
    text = bq.QUERY_FILE.read_text()
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("--"))
    assert code.lstrip().upper().startswith("WITH ")
    assert code.rstrip().endswith(";") and code.count(";") == 1
    for bad in (r"\bINSERT\b", r"\bDELETE\b", r"\bCREATE\b", r"\bDROP\b", r"\bUPDATE\b", r"\bMERGE\b", r"\bCALL\b", r"TEMPORARY"):
        assert not re.search(bad, code, re.I), bad
    assert code.count(bq.START_TOKEN) == 3 and code.count(bq.END_TOKEN) == 3
    assert not re.findall(r"(?<!:):[A-Za-z_]\w*", code)
    for gone in ("ERCOTBUSINJECTIONWINDOW", "AWDEV.ERCOTRT.ERCOTSEBRANCHBUSMAP", "ERCOTBUSINJECTION ", "TMP_FLOW AS (SELECT BRANCHDEVICEID, \"TIMESTAMP\", FROMMW, TOMW FROM AW.DBO.ISOERCOTSEBRANCH\n    WHERE \"TIMESTAMP\" >= DATEADD(MINUTE, -30, :"):
        assert gone not in code


def test_query_bounds_the_se_scan_by_timestamp():
    code = bq.QUERY_FILE.read_text()
    assert code.count("AW.DBO.ISOERCOTSEBRANCH\n") == 1 and "FROM AW.DBO.ISOERCOTSEBRANCH\n    WHERE \"TIMESTAMP\" >=" in code


def test_loader_ctes_appear_verbatim_in_the_query():
    """LEG and LEGFLOW of the loader (modulo the map-table and window stand-ins) are inside the query unchanged."""
    chain = v.cte_chain_through(bq._loader_select(), "LEGFLOW")
    for name in ("LEG", "LEGFLOW"):
        piece = v.use_window_cte(v.cte(chain, name))
        assert piece in bq.QUERY_FILE.read_text()


def test_map_select_is_the_procs_with_only_the_file_filter_changed():
    body = v.proc_dollar_body(v.BUS_SQL.read_text(), "SP_BUILD_ERCOT_BUS_INJECTION_MAP")
    proc_sel = v.insert_select(body, v.MAP_TABLE)
    gen = bq.range_map_select()
    assert gen == proc_sel.replace(bq.MAP_FILE_FILTER, bq.WINDOW_RANGE_FILTER)
    assert ":P_CIMFILEID" not in gen


def test_proc_change_is_detected(monkeypatch):
    """If the loader's snapshot rule changes, the regenerated text differs from the committed file."""
    orig = bq._temp_table_select

    def changed(body, name):
        s = orig(body, name)
        return s.replace("0.5 * :v_devices", "0.6 * :v_devices") if name == "TMP_SNAPSHOT" else s
    monkeypatch.setattr(bq, "_temp_table_select", changed)
    assert bq.render() != bq.QUERY_FILE.read_text()


def test_fill_replaces_both_tokens():
    sql = bq.fill(bq.QUERY_FILE.read_text(), "2026-09-01", "2026-09-07")
    assert "{{" not in sql and "TO_DATE('2026-09-01')" in sql and "TO_DATE('2026-09-07')" in sql


def test_legs_and_dropped_queries_reuse_the_same_inputs():
    legs, dropped = bq.legs_query_body(), bq.dropped_query_body()
    for sql in (legs, dropped):
        assert "MAPSEL (CIMFILEID" in sql and "ERCOTBUSINJECTIONWINDOW" not in sql
    assert "MIRROR AS (" in legs and "TERMINAL AS (" in legs and "KIND" in dropped


def test_compare_sql_reads_result_scan_and_old_table_only():
    for sql in (bq.summary_sql("QID", "2026-09-01", "2026-09-02", "STATION"), bq.exceptions_sql("QID", "2026-09-01", "2026-09-02")):
        assert "RESULT_SCAN('QID')" in sql and "AW.DBO.ERCOTSTATIONINJECTION" in sql
        assert not re.search(r"\b(INSERT|DELETE|CREATE|DROP|CALL)\b", sql)


# ---- runner logic ------------------------------------------------------------------------------------------------------
def test_month_ranges_clip_and_cross_years():
    r = run.month_ranges(date(2022, 1, 1), date(2026, 9, 19))
    assert len(r) == 57 and r[0] == ("202201", date(2022, 1, 1), date(2022, 1, 31)) and r[-1] == ("202609", date(2026, 9, 1), date(2026, 9, 19))
    assert run.month_ranges(date(2024, 2, 10), date(2024, 3, 5)) == [("202402", date(2024, 2, 10), date(2024, 2, 29)), ("202403", date(2024, 3, 1), date(2024, 3, 5))]
    assert [t for t, _, _ in run.month_ranges(date(2022, 11, 15), date(2023, 1, 2))] == ["202211", "202212", "202301"]


def test_split_days_partitions_the_month():
    parts = run.split_days(date(2026, 8, 1), date(2026, 8, 31), 7)
    assert parts[0] == (date(2026, 8, 1), date(2026, 8, 7)) and parts[-1] == (date(2026, 8, 29), date(2026, 8, 31))
    assert sum((b - a).days + 1 for a, b in parts) == 31
    assert run.split_days(date(2026, 8, 1), date(2026, 8, 31), 0) == [(date(2026, 8, 1), date(2026, 8, 31))]


def test_month_done_needs_ok_row_and_files(tmp_path):
    assert not run.month_done(tmp_path, "202201")
    run.write_log_row(tmp_path, {"month": "202201", "status": "OK"})
    assert not run.month_done(tmp_path, "202201")                    # files missing
    for f in run.expected_files("202201"):
        (tmp_path / f).write_text("x")
    assert run.month_done(tmp_path, "202201") and not run.month_done(tmp_path, "202202")
    run.write_log_row(tmp_path, {"month": "202201", "status": "FAILED: boom"})
    assert not run.month_done(tmp_path, "202201")
    run.write_log_row(tmp_path, {"month": "202201", "status": "OK"})
    (tmp_path / "bus_202201.csv.gz").unlink()
    assert not run.month_done(tmp_path, "202201") and run.month_done(tmp_path, "202201", bus=False)


def _summ(rows):
    cols = ["STATION", "ROWS_TOTAL", "ROWS_BOTH", "ROWS_WITHIN_1MW", "ROWS_ONLY_BUS", "ROWS_ONLY_OLD", "MAX_ABS_DIFF", "SUM_DIFF", "SUM_ABS_DIFF",
            "ROWS_INTENDED", "ROWS_UNEXPLAINED", "SUM_ABS_RESID_UNEXPLAINED", "MAX_ABS_RESID_UNEXPLAINED", "FIRST_UNEXPLAINED_TS", "LAST_UNEXPLAINED_TS",
            "UNEXPLAINED_DEVICES"]
    return pd.DataFrame(rows, columns=cols)


def test_merge_summaries_sums_and_keeps_extremes():
    a = _summ([["X", 10, 10, 9, 0, 0, 3.0, 2.0, 4.0, 0, 1, 3.0, 3.0, pd.Timestamp("2022-01-02"), pd.Timestamp("2022-01-02"), "D1"]])
    b = _summ([["X", 5, 5, 4, 0, 1, 7.0, -1.0, 8.0, 1, 1, 7.0, 7.0, pd.Timestamp("2022-01-09"), pd.Timestamp("2022-01-09"), "D2|D1"],
               ["Y", 2, 2, 2, 0, 0, 0.1, 0.0, 0.1, 0, 0, 0.0, 0.0, pd.NaT, pd.NaT, ""]])
    m = run.merge_summaries([a, b], ["STATION"]).set_index("STATION")
    x = m.loc["X"]
    assert (x.ROWS_TOTAL, x.ROWS_WITHIN_1MW, x.ROWS_ONLY_OLD, x.ROWS_UNEXPLAINED) == (15, 13, 1, 2)
    assert x.MAX_ABS_DIFF == 7.0 and x.SUM_DIFF == 1.0 and x.SUM_ABS_RESID_UNEXPLAINED == 10.0
    assert x.FIRST_UNEXPLAINED_TS == pd.Timestamp("2022-01-02") and x.LAST_UNEXPLAINED_TS == pd.Timestamp("2022-01-09")
    assert x.UNEXPLAINED_DEVICES == "D1|D2" and m.loc["Y"].ROWS_TOTAL == 2


def test_dropped_summary_matches_the_loaders_return_string():
    d = pd.DataFrame({"TS": ["t1", "t1", "t2"], "BRANCHDEVICEID": [1, 2, 3], "KIND": ["NOMAP", "NULLEND", "NULLEND"], "DMW": [0.5, 2.0, 0.25]})
    r = run.summarize_dropped(d, "2026-09-01", "2026-09-30")
    assert (r["nomap_rows"], r["nullend_rows"], r["worst_ts"], r["worst_mw"]) == (1, 2, "t1", 2.5)
    s = run.loader_return_string(r, 0, 123, "2026-09-01", "2026-09-30")
    assert s == ("WARN: dropped flow, worst snapshot t1 2.5 MW. 0 rows deleted, 123 rows inserted; dropped: no map row 1 rows 0.5 |MW|, "
                 "null bus end 2 rows 2.25 |MW|; 2026-09-01..2026-09-30")
    empty = run.summarize_dropped(d.iloc[0:0], "a", "b")
    assert run.loader_return_string(empty, 0, 5, "a", "b").startswith("OK: 0 rows deleted, 5 rows inserted")


# ---- placement gates ---------------------------------------------------------------------------------------------------
import summarize_bus_history as sm  # noqa: E402


def test_placement_sql_is_read_only_and_uses_the_window_dimension():
    for sql in (bq.placement_counts_sql("QID", "2026-09-01", "2026-09-02"), bq.placement_list_sql("QID", "2026-09-01", "2026-09-02")):
        assert "RESULT_SCAN('QID')" in sql and "{{" not in sql and "ERCOTBUSINJECTIONWINDOW" not in sql
        assert "ERCOTLINESEGMENT" in sql and "ERCOTTRANSFORMERWINDING" in sql and "NOMINALKV <> 1" in sql
        assert not re.search(r"\b(INSERT|DELETE|CREATE|DROP|CALL)\b", sql)
    c = bq.placement_counts_sql("Q", "2026-09-01", "2026-09-02")
    assert "V2KV >= 69" in c and "> 0.05" in c and "d.STATION <> l.STATION" in c and "NOT_IN_DIM" in c


def test_combine_placement_sums_counts_and_merges_listing():
    cnt = lambda n: pd.Series({c: float(n) for c in run.PLACEMENT_COUNT_COLS})  # noqa: E731
    row = lambda h, t: {"CHECK_NAME": "KV_FAIL", "CIMFILEID": 1, "DEVICE": "D", "SIDE": "FROM", "BUSNUMBER": 5, "LEG_STATION": "S", "LEG_KV": 138.0,
                        "V2KV": 69.0, "BUSSTATION": "S", "BUSKV": 138.0, "HOURS": h, "ABS_MW": 2.0 * h, "FIRST_TS": pd.Timestamp(t), "LAST_TS": pd.Timestamp(t)}
    parts = [{"placement_counts": cnt(1), "placement_list": pd.DataFrame([row(3, "2024-01-02")])},
             {"placement_counts": cnt(2), "placement_list": pd.DataFrame([row(4, "2024-01-09")])}]
    counts, lst = run.combine_placement(parts)
    assert counts["LEGS"] == 3.0 and counts["KV_FAIL_LEGS"] == 3.0
    assert len(lst) == 1 and lst.HOURS.iloc[0] == 7 and lst.FIRST_TS.iloc[0] == pd.Timestamp("2024-01-02") and lst.LAST_TS.iloc[0] == pd.Timestamp("2024-01-09")
    f = run.placement_log_fields(counts)
    assert f["placement_kv_fail_legs"] == 3 and f["placement_legs"] == 3


def test_placement_totals_and_dropped_events():
    log = pd.DataFrame({"status": ["OK", "OK"], "placement_legs": [10, 20], "placement_kv_fail_legs": [0, 1], "placement_station_mismatch_legs": [0, 0],
                        "placement_not_in_dim_legs": [0, 2]})
    assert sm.placement_totals(log) == {"legs": 30, "kv": 1, "st": 0, "dim": 2, "months": 2}
    assert sm.placement_totals(log.drop(columns="placement_legs")) is None
    d = pd.DataFrame({"TS": ["2024-06-04 23:00:00", "2024-06-04 23:00:00", "2024-07-02 12:57:00"], "DEVICE": ["A", "B", "C"], "DMW": [1.0, 2.0, 0.0]})
    ev = sm.dropped_events(d)
    assert len(ev) == 1 and ev.n_devices.iloc[0] == 2 and ev.abs_mw.iloc[0] == 3.0 and bool(ev.first_hour_of_window.iloc[0])


def test_placement_sql_left_joins_the_dimension():
    for sql in (bq.placement_counts_sql("Q", "2026-09-01", "2026-09-02"), bq.placement_list_sql("Q", "2026-09-01", "2026-09-02")):
        assert "LEFT JOIN DIM d ON d.CIMFILEID = l.CIMFILEID AND d.BUS = l.BUSNUMBER" in sql


def test_dropped_flow_residual_rows_are_relabelled_and_window_dates_checked():
    d = pd.DataFrame({"TS": ["2024-06-04 23:00:00", "2024-07-02 12:00:00", "2024-03-01 23:00:00"], "DEVICE": ["CRM3_WINECU1", "X_Y", "A_B"], "DMW": [9.0, 1.0, 2.0]})
    ev = sm.dropped_events(d).set_index("TS")
    assert bool(ev.loc[pd.Timestamp("2024-06-04 23:00:00"), "first_hour_of_window"])
    assert not bool(ev.loc[pd.Timestamp("2024-03-01 23:00:00"), "first_hour_of_window"])
    exc = pd.DataFrame({"GRAIN": ["STATION", "STATION", "STATION"], "TS": pd.to_datetime(["2024-06-04 23:00:00", "2024-06-04 23:00:00", "2024-07-05 00:00:00"]),
                        "STATION": ["WINEC", "OTHER", "WINEC"], "RESID_MW": [5.0, 5.0, 5.0], "CAUSE_CLASS": ["UNEXPLAINED"] * 3})
    out = sm.relabel_dropped(exc, ev.reset_index())
    assert list(out.CAUSE_CLASS) == [sm.DROPPED_LABEL, "UNEXPLAINED", "UNEXPLAINED"]


def test_dropped_relabel_needs_token_prefix_and_bounded_residual():
    d = pd.DataFrame({"TS": ["2024-06-04 23:00:00"] * 2, "DEVICE": ["CRM3_WINECU1", "SAGC_WINECU1"], "DMW": [4.0, 3.0]})
    ev = sm.dropped_events(d)
    ts = pd.Timestamp("2024-06-04 23:00:00")
    exc = pd.DataFrame({"GRAIN": ["STATION"] * 4, "TS": [ts] * 4, "STATION": ["WINEC", "INEC", "WINEC", "CRM3"],
                        "RESID_MW": [-7.5, 5.0, 8.5, -3.9], "CAUSE_CLASS": ["UNEXPLAINED"] * 4})
    out = sm.relabel_dropped(exc, ev)
    assert list(out.CAUSE_CLASS) == [sm.DROPPED_LABEL, "UNEXPLAINED", "UNEXPLAINED", sm.DROPPED_LABEL]


def test_known_kv_exception_note_only_when_present():
    row = {"CHECK_NAME": "KV_FAIL", "DEVICE": "DOW_RISN", "FIRST_TS": "2024-04-09 23:52:00"}
    assert len(sm.placement_exception_notes(pd.DataFrame([row]))) == 1
    assert sm.placement_exception_notes(pd.DataFrame([row | {"DEVICE": "OTHER"}])) == []
    assert sm.placement_exception_notes(pd.DataFrame()) == []


def test_summary_wording_blocks_present():
    src = (HERE.parent / "summarize_bus_history.py").read_text()
    for s in ("except the intended differences", "only gate with an independent reference", "nearly hold by construction",
              "No gate tests which bus is chosen", "fast scan V4", "Rows carrying MW"):
        assert s in src
    assert "booked once" not in src and "device | leg-hours" not in src
