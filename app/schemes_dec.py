"""December 2026 retailer schemes (Zone A), worked out from V-Work sales.

Circulars (author Sailen Das, reviewer Samandeep Singh, approver Partha P. Hazowary):
- Focus Model Scheme, 1-15 Dec: Y11 5G, Y21 5G, Y31t 5G, S2, S2 FE, V80, X500, Y32
- Clearance Model Scheme, 1-15 Dec: Y51 Pro, V70 FE
- Additional Model Scheme, 1-15 Dec: Y05, X300 FE, X Fold6
- Special Top-Up Scheme, 1-10 Dec: V80(8+512G) Rs 1,000 and S2(8+256G) Rs 500 per unit

Slabs count all variants of a series together and pay the slab rate on every unit
(same reading as November). Every figure is provisional: the circulars also need 100%
V-Work upload, 90% activation, pre-activation under 5% (else 20% off) and no MOP breach
or infiltration, none of which can be checked from sales data.

Sales come from vwork-live-api /api/v1/schemes/december-sales, one row per retailer:
    models: {"Y11": n, ..., "X500": n, "Y32": n}     (1-15 Dec, demo units left out)
    topup:  {"V80(8+512G)": n, "S2(8+256G)": n}       (1-10 Dec)
    stock / topup_stock: Good Phone stock on hand, same keys
"""
from datetime import date

from .schemes_nov import _model_lines, _slab_label  # noqa: F401  (shared slab maths)

MONTH = "2026-12"
TOPUP_START, TOPUP_END = date(2026, 12, 1), date(2026, 12, 10)
MODEL_START, MODEL_END = date(2026, 12, 1), date(2026, 12, 15)
MONTH_START, MONTH_END = date(2026, 12, 1), date(2026, 12, 31)

FOCUS = {
    "Y11": ("Y11 5G", [(2, 4, 150), (5, 8, 350), (9, 15, 500), (16, None, 600)]),
    "Y21": ("Y21 5G", [(1, 3, 300), (4, 9, 600), (10, 16, 1000), (17, 24, 1200), (25, None, 1600)]),
    "Y31t": ("Y31t 5G", [(1, 1, 400), (2, 7, 700), (8, 15, 1000), (16, None, 1500)]),
    "S2": ("S2", [(1, 2, 700), (3, 9, 1000), (10, 15, 1500), (16, None, 1800)]),
    "S2 FE": ("S2 FE", [(1, 2, 1000), (3, 5, 1300), (6, 9, 1700), (10, 14, 2200), (15, None, 2700)]),
    "V80": ("V80", [(1, 1, 800), (2, 4, 1000), (5, 8, 1300), (9, 12, 1600), (13, None, 2000)]),
    "X500": ("X500 Series", [(1, 1, 2000), (2, 4, 3000), (5, None, 4000)]),
    "Y32": ("Y32", [(1, None, 500)]),
}
CLEARANCE = {
    "Y51 Pro": ("Y51 Pro", [(1, 2, 700), (3, 9, 1000), (10, 15, 1300), (16, None, 1800)]),
    "V70 FE": ("V70 FE", [(1, 1, 1000), (2, 4, 1500), (5, 9, 2000), (10, None, 2500)]),
}
ADDITIONAL = {
    "Y05": ("Y05", [(2, 4, 200), (5, 8, 400), (9, None, 600)]),
    "X300 FE": ("X300 FE", [(1, 1, 1500), (2, 4, 2500), (5, None, 4000)]),
    "X Fold6": ("X Fold6", [(1, None, 3000)]),
}
TOPUP = {"V80(8+512G)": 1000, "S2(8+256G)": 500}


def periods(today):
    def p(start, end):
        return {"start": start.isoformat(), "end": end.isoformat(), "closed": today > end,
                "days_left": max((end - today).days + 1, 0) if today >= start else None}
    return {"topup": p(TOPUP_START, TOPUP_END), "models": p(MODEL_START, MODEL_END), "month": p(MONTH_START, MONTH_END)}


def topup(data, stock=None):
    lines, total, extra = [], 0, 0
    for variant, rate in TOPUP.items():
        units = int((data or {}).get(variant) or 0)
        line = {"series": variant, "units": units, "rate": rate, "payout": units * rate,
                "slab": "per unit" if units else None, "next": None}
        if stock is not None:
            st = int(stock.get(variant) or 0)
            line["stock"] = st
            line["if_all_sold"] = {"units": units + st, "slab": "per unit", "rate": rate,
                                   "payout": (units + st) * rate, "extra": st * rate}
            extra += st * rate
        total += line["payout"]
        lines.append(line)
    out = {"payout": total, "units": sum(x["units"] for x in lines), "lines": lines}
    if stock is not None:
        out["stock_extra"] = extra
    return out


def for_retailer(club, target_value, data, today):
    """Same shape as schemes_nov.for_retailer; booster / back support / shop boy don't run in December."""
    data = data or {}
    models = data.get("models") or {}
    stock = data.get("stock") if isinstance(data.get("stock"), dict) else None
    tstock = data.get("topup_stock") if isinstance(data.get("topup_stock"), dict) else None
    P = periods(today)
    model_open = not P["models"]["closed"]
    f = _model_lines(models, FOCUS, stock)
    c = _model_lines(models, CLEARANCE, stock)
    a = _model_lines(models, ADDITIONAL, stock)
    t = topup(data.get("topup"), tstock if not P["topup"]["closed"] else None)
    total = f["payout"] + c["payout"] + a["payout"] + t["payout"]
    out = {"month": MONTH, "periods": P, "focus": f, "clearance": c, "additional": a, "topup": t,
           "booster": None, "back_support": None, "shopboy": None, "total": total}
    if stock is not None and model_open:
        out["stock_extra"] = f["stock_extra"] + c["stock_extra"] + a["stock_extra"] + t.get("stock_extra", 0)
        out["stock_units"] = sum(int(v or 0) for k, v in stock.items() if k in {**FOCUS, **CLEARANCE, **ADDITIONAL})
    return out
