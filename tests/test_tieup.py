import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("tieup", Path(__file__).resolve().parents[1] / "app" / "tieup.py")
tieup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tieup)

MONTHS = [{"month": "2026-09", "days_counted": 30, "days_in_month": 30},
          {"month": "2026-10", "days_counted": 31, "days_in_month": 31},
          {"month": "2026-11", "days_counted": 29, "days_in_month": 30}]


def _row(rows, code):
    return next(r for r in rows if r["code"] == code)


def test_scheme_file_has_all_retailers_and_targets():
    rs = tieup.scheme()["retailers"]
    assert len(rs) == 177
    assert sum(sum(t["value"] for t in r["targets"].values()) for r in rs) == 1079135198
    assert all(r["base_units"] for r in rs)


def test_payout_2_with_t_series_cap_and_projection():
    sales = {"months": MONTHS, "retailers": [{"retailer_code": "NER00307770", "months": {
        "2026-09": {"units": 35, "value": 930965, "t_value": 0, "activated_units": 35, "not_uploaded_units": 1},
        "2026-10": {"units": 35, "value": 1100000, "t_value": 500000, "activated_units": 35},
        "2026-11": {"units": 28, "value": 800000, "t_value": 0, "activated_units": 26}}}]}
    r = _row(tieup.compute(sales), "NER00307770")
    oct_ = r["months"][1]
    assert oct_["t_counted"] == 160000            # 10% of 16 L
    assert r["months"][2]["projected"] == round(800000 * 30 / 29)
    assert r["status"] == "eligible" and r["rate"] == 0.024 and r["payout"] > 0
    assert "upload pending" in r["reason"]


def test_low_activation_and_low_growth_are_not_eligible():
    big = {"units": 60, "value": 2_000_000, "t_value": 0, "activated_units": 40}
    sales = {"months": MONTHS, "retailers": [{"retailer_code": "NER00307770", "months": {m["month"]: big for m in MONTHS}},
                                             {"retailer_code": "NER00291208", "months": {}}]}
    rows = tieup.compute(sales)
    assert _row(rows, "NER00307770")["status"] == "not" and "Activation" in _row(rows, "NER00307770")["reason"]
    assert _row(rows, "NER00291208")["status"] == "not" and "growth" in _row(rows, "NER00291208")["reason"]
