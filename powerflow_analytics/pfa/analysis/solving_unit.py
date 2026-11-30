"""The solving unit of a constraint: the unit whose offer sets its shadow price (issue #8).

Per binding run, from OUTGEN2: a unit is study-marginal when its bus LMP equals its own bid (|BUSMARGCOSTMW - EDMARGCOSTMW|
<= MARGINAL_TOL) with output strictly inside (MWMIN, MWMAX) (GENSTATUS is empty in current studies, so MWMAX > 0 is the
in-service test). The solving unit is the qualifying (shadow_price.qualifying, load zones excluded) study-marginal unit with the
largest |shift factor|; where a run has none, the cheapest curtailment relief that still has room (route "curtailment fallback").
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from ..constraint_id import ConstraintId, constraint_key
from ..extract import shifts
from . import shadow_price as sp
from .constraints import BINDING_PCT

MARGINAL_TOL = 0.01   # $/MWh; the difference is bimodal around it (see the CLAUDE.md note and the PR report)
MW_TOL = 1e-3         # MW margin for "strictly between the limits"
TIE_TOL = 1e-6        # |SF| difference below which two candidates tie
STUDY_MARGINAL = "study marginal"
FALLBACK = "curtailment fallback"
NAMED = "named by user"


def binding_runs(ctgviol: pd.DataFrame, constraint: str) -> list[int]:
    """RUNIDs where `constraint` binds (LIMVIOLPCT >= BINDING_PCT)."""
    keys = constraint_key(ctgviol)
    return sorted(int(r) for r in ctgviol.loc[(keys == constraint) & (ctgviol["LIMVIOLPCT"] >= BINDING_PCT), "RUNID"].unique())


def unit_names(gen: pd.DataFrame, bus_names: pd.DataFrame, genunit: pd.DataFrame, scedname: pd.DataFrame) -> pd.DataFrame:
    """One row per study unit: BUSNUM, ID, UNIT (market resource name printed by the tool), SCED_KEY (None when the
    unit has no SCED resource name). UNIT is the SCED resource name (GENUNITSCEDNAME), else the CPNODE name, else the
    study LABEL, else 'BUS<n>/<id>'."""
    cols = ["BUSNUM", "ID"] + (["LABEL"] if "LABEL" in gen.columns else [])
    units = gen[cols].drop_duplicates(["BUSNUM", "ID"]).copy()
    units["ID"] = units["ID"].astype(str).str.strip()
    m = sp.sced_names(units.assign(SIDE="x"), bus_names, genunit, scedname)
    m["ID"] = m["ID"].astype(str).str.strip()
    m = m.drop_duplicates(["BUSNUM", "ID"])
    key = m["NAME"].where(m["NAME"].notna(), m["CPNODENAME"])
    label = m["LABEL"].astype("string").str.strip() if "LABEL" in m.columns else pd.Series(pd.NA, index=m.index, dtype="string")
    fallback = "BUS" + m["BUSNUM"].astype(str) + "/" + m["ID"]
    m["SCED_KEY"] = key
    m["UNIT"] = key.where(key.notna(), label.where(label.notna() & (label != ""), fallback))
    return m[["BUSNUM", "ID", "UNIT", "SCED_KEY"]].reset_index(drop=True)


def qualifying_s(study_id: int, cid: ConstraintId, direction: int) -> pd.DataFrame:
    """BUSNUM, S for buses with a qualifying shift factor; S = SF x direction (S > 0: injection there adds flow in the binding direction)."""
    df = shifts.bus_sf_all_buses(study_id, cid)
    if df.empty:
        return pd.DataFrame(columns=["BUSNUM", "S"])
    df = df.assign(S=df["SF"].astype(float) * int(direction))
    return df.loc[sp.qualifying(df["S"]), ["BUSNUM", "S"]].reset_index(drop=True)


def marginal_mask(g: pd.DataFrame, tol: float = MARGINAL_TOL, mw_tol: float = MW_TOL) -> pd.Series:
    """Study-marginal and in service: LMP equals own bid, MW strictly inside (MWMIN, MWMAX), MWMAX > 0."""
    return (((g["BUSMARGCOSTMW"] - g["EDMARGCOSTMW"]).abs() <= tol)
            & (g["MW"] > g["MWMIN"] + mw_tol) & (g["MW"] < g["MWMAX"] - mw_tol) & (g["MWMAX"] > 0))


def _pick(cands: pd.DataFrame) -> pd.DataFrame:
    """Per run: the candidate with the largest |S| (stable), plus how many candidates the run had and whether the top two tie."""
    c = cands.assign(_a=cands["S"].abs()).sort_values(["RUNID", "_a"], ascending=[True, False], kind="mergesort")
    n = c.groupby("RUNID")["_a"].transform("size")
    second = c.groupby("RUNID")["_a"].transform(lambda a: a.iloc[1] if len(a) > 1 else float("nan"))
    c["N_CAND"] = n
    c["TIE"] = (c["_a"] - second).abs() <= TIE_TOL
    return c.drop_duplicates("RUNID").drop(columns="_a")


def identify_runs(gen: pd.DataFrame, runs: list[int], s: pd.DataFrame, system_price: pd.Series | None = None,
                  tol: float = MARGINAL_TOL, mw_tol: float = MW_TOL) -> pd.DataFrame:
    """Per binding run the solving unit: RUNID, BUSNUM, ID, S, EDMARGCOSTMW, MW, FUELTYPE, ROUTE, N_MARGINAL, TIE.

    `system_price` (RUNID -> study system price, OUTAREA.ECONDISPLAMBDA) ranks the fallback; runs without a unit are absent.
    Fallback: units with S > 0 (curtailing relieves) and MW above MWMIN rank by the step-4 price (ED - price)/(-S) on the
    study's own bid; the cheapest wins, a fully curtailed unit is skipped."""
    g = gen[gen["RUNID"].isin(runs)].merge(s, on="BUSNUM", how="inner")
    keep = ["RUNID", "BUSNUM", "ID", "S", "EDMARGCOSTMW", "MW", "FUELTYPE"]
    marg = _pick(g[marginal_mask(g, tol, mw_tol)]) if len(g) else g.iloc[0:0]
    marg = marg.assign(ROUTE=STUDY_MARGINAL)[keep + ["ROUTE", "N_CAND", "TIE"]].rename(columns={"N_CAND": "N_MARGINAL"})
    rest = g[~g["RUNID"].isin(marg["RUNID"]) & (g["S"] > 0) & (g["MW"] > g["MWMIN"] + mw_tol) & (g["MWMAX"] > 0)]
    fb = pd.DataFrame(columns=marg.columns)
    if len(rest) and system_price is not None:
        rest = rest.assign(_cost=(rest["EDMARGCOSTMW"] - rest["RUNID"].map(system_price)) / -rest["S"]).dropna(subset=["_cost"])
        rest = rest.sort_values(["RUNID", "_cost", "BUSNUM", "ID"], kind="mergesort").drop_duplicates("RUNID")
        fb = rest.assign(ROUTE=FALLBACK, N_MARGINAL=0, TIE=False)[keep + ["ROUTE", "N_MARGINAL", "TIE"]]
    return pd.concat([marg, fb], ignore_index=True).sort_values("RUNID").reset_index(drop=True)


def named_runs(gen: pd.DataFrame, runs: list[int], s: pd.DataFrame, busnum: int, uid: str) -> pd.DataFrame:
    """Every binding run solved by the user's unit (route "named by user"); runs where the unit is absent from OUTGEN2 are dropped."""
    g = gen[gen["RUNID"].isin(runs) & (gen["BUSNUM"] == busnum) & (gen["ID"].astype(str).str.strip() == str(uid).strip())]
    g = g.merge(s, on="BUSNUM", how="inner")
    return g.assign(ROUTE=NAMED, N_MARGINAL=0, TIE=False)[["RUNID", "BUSNUM", "ID", "S", "EDMARGCOSTMW", "MW", "FUELTYPE", "ROUTE", "N_MARGINAL", "TIE"]].reset_index(drop=True)


def candidates(per_run: pd.DataFrame, n_binding: int, names: pd.DataFrame) -> pd.DataFrame:
    """Solving candidates: UNIT, BUSNUM, ID, N_RUNS, SHARE (of all binding runs), ROUTE (the unit's most common route), S, ED
    (mean EDMARGCOSTMW), ordered by runs solved (ties: larger |S|, then name)."""
    if per_run.empty:
        return pd.DataFrame(columns=["UNIT", "BUSNUM", "ID", "N_RUNS", "SHARE", "ROUTE", "S", "ED"])
    pr = per_run.assign(ID=per_run["ID"].astype(str).str.strip()).merge(names, on=["BUSNUM", "ID"], how="left")
    g = pr.groupby(["BUSNUM", "ID"], sort=False)
    out = g.agg(UNIT=("UNIT", "first"), N_RUNS=("RUNID", "nunique"), ROUTE=("ROUTE", lambda r: r.mode().iloc[0]),
                S=("S", "first"), ED=("EDMARGCOSTMW", "mean")).reset_index()
    out["SHARE"] = out["N_RUNS"] / n_binding if n_binding else float("nan")
    return out.assign(_a=out["S"].abs()).sort_values(["N_RUNS", "_a", "UNIT"], ascending=[False, False, True]).drop(columns="_a").reset_index(drop=True)


@dataclass
class Solving:
    """Identification for one constraint: per-run units, binding-run count, solving candidates, and every nameable qualifying unit (UNIT, BUSNUM, ID, S)."""
    constraint: str
    runs: pd.DataFrame
    n_binding: int
    candidates: pd.DataFrame
    valid: pd.DataFrame = field(default_factory=pd.DataFrame)

    @property
    def reason(self) -> str | None:
        if self.n_binding == 0:
            return "no binding runs"
        return None if len(self.runs) else "no solving unit identified: no qualifying study-marginal unit and no curtailment relief with room"


def valid_units(gen: pd.DataFrame, s: pd.DataFrame, names: pd.DataFrame) -> pd.DataFrame:
    """UNIT, BUSNUM, ID, S for every study unit at a qualifying bus (the names --solving-unit / --offer accept for the constraint)."""
    u = gen[["BUSNUM", "ID"]].drop_duplicates()
    u = u.assign(ID=u["ID"].astype(str).str.strip()).merge(s, on="BUSNUM").merge(names, on=["BUSNUM", "ID"], how="left")
    return u.assign(_a=u["S"].abs()).sort_values(["UNIT", "_a"], ascending=[True, False]).drop(columns="_a").drop_duplicates("UNIT").reset_index(drop=True)


def solve(study_id: int, constraint: str, direction: int, gen: pd.DataFrame, ctgviol: pd.DataFrame, names: pd.DataFrame,
          system_price: pd.Series | None = None, named: str | None = None, tol: float = MARGINAL_TOL) -> Solving:
    """Identify the solving unit of every binding run of `constraint` (one shift-factor query). `named` is a unit name
    as printed by the tool; an unknown name raises ValueError listing the valid names for this constraint."""
    cid = ConstraintId.parse(constraint)
    runs = binding_runs(ctgviol, constraint)
    s = qualifying_s(study_id, cid, direction)
    valid = valid_units(gen, s, names)
    if named is not None:
        hit = valid[valid["UNIT"] == named]
        if hit.empty:
            raise ValueError(f"unknown unit {named!r} for {constraint}; valid names: {', '.join(valid['UNIT'].dropna())}")
        per_run = named_runs(gen, runs, s, int(hit["BUSNUM"].iloc[0]), hit["ID"].iloc[0])
    else:
        per_run = identify_runs(gen, runs, s, system_price, tol)
    return Solving(constraint, per_run, len(runs), candidates(per_run, len(runs), names), valid)
