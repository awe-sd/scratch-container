"""One-sided constraint price (issue #8): the solving unit's offer against the system lambda.

    shadow price = (offer - system lambda) / (-s),  s = shift factor x constraint direction,  floored at 0, capped at PRICE_CAP.

Inputs per row: the solving unit(s) (solving_unit), one SCED offer per unit and the calendar-month system lambda, each with a
source label, each per peak class; `--offer`, `--solving-unit` and `--system-lambda` override them.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from .. import periods
from ..constraint_id import constraint_key
from ..extract import sced_offers, system_lambda
from . import shadow_price as sp
from .solving_unit import STUDY_MARGINAL, Solving

PEAKS = ("OnPeak", "OffPeak")
PASSED = "passed in"


def one_sided_price(offer: float, system_lambda_: float, s: float, cap: float = sp.PRICE_CAP) -> float:
    """Shadow price $/MWh of flow: (offer - lambda)/(-s); s > 0 = output adds binding-direction flow (curtail it: (lambda - offer)/s), s < 0 = raise it (offer - lambda)/|s|; floored at 0, capped."""
    if s == 0:
        raise ValueError("shift factor is 0")
    return sp.clamp_price((offer - system_lambda_) / (-s), cap)


def lambda_inputs(month: str, passed: float | None = None) -> dict[str, dict]:
    """{peak: {value, source}} for the system lambda: the passed value for both classes, else the two-year calendar-month
    averages (value None and source saying so when the table has no year with data)."""
    if passed is not None:
        return {p: {"value": float(passed), "source": PASSED} for p in PEAKS}
    avg = system_lambda.month_averages(month)
    lbl = periods.month_label(month)
    out = {}
    for p, a in avg.items():
        yrs = ", ".join(str(y) for y in a["years"])
        out[p] = {"value": a["avg"], "source": (f"ERCOT RT system lambda {lbl} {yrs} {'on' if p == 'OnPeak' else 'off'}-peak ({a['hours']} h)"
                                                if a["avg"] is not None else f"no system lambda data for {lbl} in the two years before")}
    return out


def offer_inputs(units: pd.DataFrame, month: str, passed: dict[str, float] | None = None) -> dict[str, dict[str, tuple[float, str]]]:
    """{peak: {UNIT: (offer, source)}} for `units` (UNIT, SCED_KEY): SCED averages, replaced by passed prices; a unit with
    neither is absent. Passed prices apply to both peak classes."""
    passed = passed or {}
    keys = units.dropna(subset=["SCED_KEY"]).drop_duplicates("UNIT")
    keys = keys[~keys["UNIT"].isin(passed)]
    avg = sced_offers.average_offers(list(keys["SCED_KEY"]), month) if len(keys) else pd.DataFrame(columns=["RESOURCE", "PEAK", "OFFER", "SOURCE"])
    unit_of = dict(zip(keys["SCED_KEY"], keys["UNIT"]))
    out = {p: {} for p in PEAKS}
    for _, r in avg.iterrows():
        out[r["PEAK"]][unit_of[r["RESOURCE"]]] = (float(r["OFFER"]), r["SOURCE"])
    for u, price in passed.items():
        for p in PEAKS:
            out[p][u] = (float(price), PASSED)
    return out


@dataclass
class OneSided:
    """One constraint's one-sided price. `runs`: one row per identified binding run with its unit, S, offers and prices;
    `summary`: modal unit and price statistics; `reason`: why it is not priced (None when priced)."""
    constraint: str
    solving: Solving
    runs: pd.DataFrame = field(default_factory=pd.DataFrame)
    summary: dict = field(default_factory=dict)
    reason: str | None = None


def _stats(x: pd.Series) -> dict:
    return {"mean": float(x.mean()), "p50": float(x.median()), "min": float(x.min()), "max": float(x.max())}


def price_constraint(solving: Solving, offers: dict[str, dict[str, tuple[float, str]]], lam: dict[str, dict]) -> OneSided:
    """Price every identified run with its own unit's offer and shift factor; mean / P50 / min / max over the priced runs, per peak class."""
    res = OneSided(solving.constraint, solving)
    if solving.reason:
        res.reason = solving.reason
        return res
    if any(lam[p]["value"] is None for p in PEAKS):
        res.reason = lam["OnPeak"]["source"] if lam["OnPeak"]["value"] is None else lam["OffPeak"]["source"]
        return res
    names = solving.candidates.set_index(["BUSNUM", "ID"])["UNIT"]
    runs = solving.runs.assign(ID=solving.runs["ID"].astype(str).str.strip())
    runs["UNIT"] = [names[(b, i)] for b, i in zip(runs["BUSNUM"], runs["ID"])]
    for p, tag in (("OnPeak", "ON"), ("OffPeak", "OFF")):
        got = [offers[p].get(u) for u in runs["UNIT"]]
        runs[f"OFFER_{tag}"] = [g[0] if g else None for g in got]
        runs[f"PRICE_{tag}"] = [one_sided_price(g[0], lam[p]["value"], s) if g else None for g, s in zip(got, runs["S"])]
    res.runs = runs
    priced = runs.dropna(subset=["PRICE_ON", "PRICE_OFF"])
    if priced.empty:
        miss = sorted(set(runs["UNIT"]))
        res.reason = f"solving unit has no SCED offer and none was passed ({', '.join(miss[:3])}{', ...' if len(miss) > 3 else ''})"
        return res
    cand = solving.candidates.iloc[0]
    u = cand["UNIT"]
    res.summary = {
        "unit": u, "route": cand["ROUTE"], "share": float(cand["SHARE"]), "n_runs": int(cand["N_RUNS"]), "S": float(cand["S"]),
        "n_binding": solving.n_binding, "n_identified": len(runs), "n_priced": len(priced),
        "routes": runs["ROUTE"].value_counts().to_dict(), "n_ties": int(runs["TIE"].sum()),
        "n_multi": int((runs["N_MARGINAL"] > 1).sum()),
        "on": _stats(priced["PRICE_ON"]), "off": _stats(priced["PRICE_OFF"]),
        "offer_on": offers["OnPeak"].get(u), "offer_off": offers["OffPeak"].get(u),
        "lam_on": lam["OnPeak"], "lam_off": lam["OffPeak"],
        "all_routes": ", ".join(f"{k} {v}" for k, v in runs["ROUTE"].value_counts().items()),
    }
    return res


def validate_on_study(solving: Solving, study_price: pd.Series, system_price: pd.Series) -> dict:
    """Step-5 check on the study alone: per binding run (ED of the solving unit - the run's system price)/(-s) against the
    study's own shadow price (`study_price`: RUNID -> OPFCNLAMBDA). Returns runs, share_marginal, median abs / relative
    difference over runs that have a study price, and the worst run (largest absolute difference)."""
    n = solving.n_binding
    base = {"runs": n, "share_marginal": float("nan"), "n_compared": 0, "median_abs": float("nan"), "median_rel": float("nan"),
            "worst_run": None, "worst_implied": float("nan"), "worst_study": float("nan")}
    r = solving.runs
    if r.empty:
        return {**base, "share_marginal": 0.0}
    r = r.assign(SYS=r["RUNID"].map(system_price), STUDY=r["RUNID"].map(study_price))
    r["IMPLIED"] = [one_sided_price(e, y, s) if pd.notna(y) else float("nan") for e, y, s in zip(r["EDMARGCOSTMW"], r["SYS"], r["S"])]
    share = float((solving.runs["ROUTE"] == STUDY_MARGINAL).sum() / n) if n else float("nan")
    c = r.dropna(subset=["IMPLIED", "STUDY"])
    if c.empty:
        return {**base, "share_marginal": share}
    d = (c["IMPLIED"] - c["STUDY"]).abs()
    rel = d / c["STUDY"].where(c["STUDY"] > 0)
    w = c.loc[d.idxmax()]
    return {**base, "share_marginal": share, "n_compared": len(c), "median_abs": float(d.median()),
            "median_rel": float(rel.median()), "worst_run": int(w["RUNID"]), "worst_implied": float(w["IMPLIED"]),
            "worst_study": float(w["STUDY"])}


def study_run_prices(outcon: pd.DataFrame, constraint: str) -> pd.Series:
    """RUNID -> the study's shadow price (mean OPFCNLAMBDA) of `constraint` from OUTCONSTRAINT2."""
    oc = outcon.rename(columns={"LPOPFCTGID": "CTGLABEL"})
    oc = oc[constraint_key(oc) == constraint]
    return oc.groupby("RUNID")["OPFCNLAMBDA"].mean()


def validation_table(solvings: list[Solving], outcon: pd.DataFrame, system_price: pd.Series) -> pd.DataFrame:
    """One row per constraint: validate_on_study of each Solving against OUTCONSTRAINT2."""
    rows = [{"constraint": sv.constraint, **validate_on_study(sv, study_run_prices(outcon, sv.constraint), system_price)} for sv in solvings]
    return pd.DataFrame(rows)
