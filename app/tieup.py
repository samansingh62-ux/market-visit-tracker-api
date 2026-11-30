"""3 Months Tie-up Scheme 2026 (1 Sep - 30 Nov), Zone A: target vs achievement and an
approximate payout check per retailer, worked out from V-Work sales.

Policy (Festive Month Tie-up Scheme circular):
  Payout 1 - 3-month value target met:                     0.8% / 1.2% / 2.0%
  Payout 2 - value target met in each of Sep, Oct and Nov: 1.5% / 2.0% / 2.4%
  at volume growth of 5% / 10% / 15% over the Apr-Jul 2026 monthly average.
  The higher payout applies. Y05 is left out. T-Series counts up to 10% of the
  month's achievement. Needs 100% V-Work upload and 90% activation.
Not checked here: MOP violation and infiltration.

Targets, clubs and the Apr-Jul base come from tieup_2026.json (the scheme file,
with the 28 Nov target revisions). Sales come from vwork-live-api
/api/v1/schemes/tieup-sales.
"""
import json
from pathlib import Path

GROWTH = [0.05, 0.10, 0.15]
PAYOUT_1 = [0.008, 0.012, 0.020]
PAYOUT_2 = [0.015, 0.020, 0.024]
T_SERIES_CAP = 0.10
ACTIVATION_NEEDED = 0.90
WITHIN_REACH = 0.90

_DATA = json.loads((Path(__file__).with_name("tieup_2026.json")).read_text())
MONTHS = ["2026-09", "2026-10", "2026-11"]


def scheme() -> dict:
    return _DATA


def _slab(growth):
    if growth is None:
        return None
    for i in (2, 1, 0):
        if growth >= GROWTH[i]:
            return i + 1
    return 0


def compute(sales: dict) -> list:
    """sales = the vwork-live-api tieup-sales response. Returns one row per scheme retailer."""
    meta = {m["month"]: m for m in sales.get("months") or []}
    by_code = {str(r.get("retailer_code") or "").upper(): r for r in sales.get("retailers") or []}
    out = []
    for rt in _DATA["retailers"]:
        got = (by_code.get(rt["code"]) or {}).get("months") or {}
        months, ach_to_date, units_proj, units_all, activated, notup = [], 0.0, 0.0, 0, 0, 0
        all_months_met = True
        for mk in MONTHS:
            mm = meta.get(mk) or {}
            s = got.get(mk) or {}
            days, dim = mm.get("days_counted") or 0, mm.get("days_in_month") or 30
            closed = days >= dim
            factor = (dim / days) if days and not closed else (1.0 if days else 0.0)
            value, t_value, units = float(s.get("value") or 0), float(s.get("t_value") or 0), int(s.get("units") or 0)
            t_counted = min(t_value, T_SERIES_CAP * (value + t_value))
            ach = value + t_counted
            proj = ach * factor
            tgt = (rt["targets"].get(mk) or {}).get("value") or 0
            pct = proj / tgt if tgt else 0
            all_months_met = all_months_met and pct >= 1
            ach_to_date += ach
            units_proj += units * factor
            units_all += units
            activated += int(s.get("activated_units") or 0)
            notup += int(s.get("not_uploaded_units") or 0)
            months.append({"month": mk, "target": tgt, "units": units, "achieved": round(ach), "t_value": round(t_value),
                           "t_counted": round(t_counted), "projected": round(proj), "pct": round(pct, 4),
                           "closed": closed, "sales_through": mm.get("sales_through")})
        target3 = sum(m["target"] for m in months)
        ach3 = sum(m["projected"] for m in months)
        pct3 = ach3 / target3 if target3 else 0
        base = rt.get("base_units")
        avg_units = units_proj / 3
        growth = (avg_units / base - 1) if base else None
        slab = _slab(growth)
        p1 = PAYOUT_1[slab - 1] if slab and pct3 >= 1 else 0
        p2 = PAYOUT_2[slab - 1] if slab and all_months_met else 0
        rate = max(p1, p2)
        activation = activated / units_all if units_all else None
        act_ok = activation is not None and activation >= ACTIVATION_NEEDED
        payout = round(rate * ach3) if rate and act_ok else 0
        nov = months[-1]
        if base is None:
            status, reason = "check", "No Apr-Jul base in the scheme file"
        elif slab == 0:
            status, reason = "not", f"Volume growth {growth:.0%} (needs 5%)"
        elif rate == 0:
            if pct3 >= WITHIN_REACH:
                status, reason = "within", f"{pct3:.0%} of 3-month target"
            else:
                status, reason = "not", f"{pct3:.0%} of 3-month target"
        elif not act_ok:
            status, reason = "not", f"Activation {activation or 0:.0%} (needs 90%)"
        else:
            status = "eligible"
            reason = ("Payout 2" if p2 >= p1 and p2 else "Payout 1") + f" @ {rate * 100:.1f}%"
            if notup:
                reason += " · upload pending"
        out.append({
            "code": rt["code"], "name": rt["name"], "channel": rt.get("channel"), "rds": rt.get("rds"),
            "branch": rt.get("branch"), "club": rt.get("club"), "updated": rt.get("updated"),
            "months": months, "target": target3, "achieved_to_date": round(ach_to_date), "achieved": ach3,
            "pct": round(pct3, 4), "needed_3m": max(0, round(target3 - ach_to_date)),
            "needed_nov": max(0, round(nov["target"] - nov["achieved"])) if not nov["closed"] else 0,
            "base_units": base, "avg_units": round(avg_units, 1), "growth": round(growth, 4) if growth is not None else None,
            "slab": slab, "payout_1": p1, "payout_2": p2, "rate": rate if act_ok else 0, "payout": payout,
            "activation": round(activation, 4) if activation is not None else None, "not_uploaded": notup,
            "units": units_all, "status": status, "reason": reason,
        })
    return out


def summary(rows: list) -> dict:
    def tally(rs):
        return {
            "retailers": len(rs),
            "target": sum(r["target"] for r in rs),
            "achieved": sum(r["achieved"] for r in rs),
            "eligible": sum(r["status"] == "eligible" for r in rs),
            "within": sum(r["status"] == "within" for r in rs),
            "not_eligible": sum(r["status"] == "not" for r in rs),
            "payout": sum(r["payout"] for r in rs),
            "upload_pending": sum(r["status"] == "eligible" and r["not_uploaded"] > 0 for r in rs),
        }
    by_rds = {}
    for r in rows:
        by_rds.setdefault(r["rds"] or "-", []).append(r)
    return {**tally(rows), "by_rds": sorted(({"rds": k, **tally(v)} for k, v in by_rds.items()), key=lambda x: -x["target"])}
