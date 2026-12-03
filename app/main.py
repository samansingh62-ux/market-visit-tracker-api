"""Market Visit Tracker API with GTM hierarchy and retailer intelligence."""

import asyncio
import logging
import calendar
import csv
import io
import os
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import List, Optional
from zoneinfo import ZoneInfo

import httpx
from openpyxl import load_workbook, Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, File, UploadFile, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse, Response

from . import crud, database, schemes_nov, focus_models, visit_report, punched, review, review_export, tieup
from .alignment import alignment, canonical_name
from . import whatsapp_mcp
from . import engage, engage_routes
from .auth import get_current_user, get_dashboard_user, hash_password, require_admin_key, require_manager, verify_password, create_token
from .schemas import (
    AdminUserOut,
    CompetitionSubmit,
    CoverageRow,
    DailyRetailerRemarkCreate,
    LoginOut,
    PinLoginRequest,
    LoginRequest,
    PasswordResetOut,
    RetailerHealthOut,
    RetailerOut,
    StatsOut,
    UserOut,
    UserStatusOut,
    WhatsappNumberUpdate,
    WhatsappBroadcastConfigUpdate,
    WhatsappNotificationLogCreate,
    VisitCreate,
    VisitOut, PhotoOut,
)
app = FastAPI(title="Market Visit Tracker API", description="GTM retailer visits, coverage and field intelligence.", version="2.1.0")

VWORK_LIVE_API_URL = os.getenv("VWORK_LIVE_API_URL", "http://127.0.0.1:8000").rstrip("/")
VWORK_LIVE_API_KEY = os.getenv("VWORK_LIVE_API_KEY", "").strip()

def _vwork_request(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
    """Retry transient Render cold-start/gateway failures before surfacing an error."""
    delays = (0, 4, 8, 15, 25)
    last_response = None
    last_error = None
    for delay in delays:
        if delay:
            time.sleep(delay)
        try:
            response = client.request(method, url, **kwargs)
            last_response = response
            if response.status_code not in (502, 503, 504):
                return response
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as exc:
            last_error = exc
            continue
    if last_response is not None:
        return last_response
    if last_error is not None:
        raise last_error
    raise RuntimeError("V-Work live API request failed")
WHATSAPP_ACCESS_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
WHATSAPP_WABA_ID = os.getenv("WHATSAPP_WABA_ID", "").strip()
WHATSAPP_GRAPH_VERSION = os.getenv("WHATSAPP_GRAPH_VERSION", "v26.0").strip() or "v26.0"
WHATSAPP_TEMPLATE_NAME = os.getenv("WHATSAPP_TEMPLATE_NAME", "zone_a_incentive_update_v2").strip() or "zone_a_incentive_update_v2"
WHATSAPP_TEMPLATE_LANGUAGE = os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "en").strip() or "en"
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"])

STATIC_DIR = Path(__file__).resolve().parent / "static"
IST = ZoneInfo("Asia/Kolkata")

def _normalize_whatsapp_number(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) == 10:
        digits = "91" + digits
    if len(digits) != 12 or not digits.startswith("91"):
        raise HTTPException(status_code=400, detail="Use a valid Indian WhatsApp number, e.g. +919876543210.")
    return "+" + digits


def _format_inr(value) -> str:
    try:
        return "₹" + format(int(round(float(value or 0))), ",")
    except Exception:
        return "₹0"


def _whatsapp_configured() -> bool:
    return bool(WHATSAPP_ACCESS_TOKEN and WHATSAPP_PHONE_NUMBER_ID)


def _whatsapp_headers() -> dict:
    return {
        "Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }


def _whatsapp_template_body_text() -> str:
    return (
        "vivo NESA Zone A - October 2026 Update\n"
        "{{1}}: {{2}}\n"
        "Target: {{3}} units\n"
        "MTD Achievement: {{4}} units ({{5}}%)\n"
        "Gap: {{6}} units\n"
        "Required / Day: {{7}}\n"
        "{{13}}\n\n"
        "Provisional Incentive Summary\n"
        "Festive Booster: {{8}}\n"
        "Focus Model: {{9}}\n"
        "V80 Normal: {{10}}\n"
        "Back Support (known): {{11}}\n"
        "Total Known / Provisional: {{12}}\n\n"
        "Final payout remains subject to scheme eligibility and compliance conditions."
    )




FOCUS_MODEL_RATES = {
    "Y11": [(2,4,150),(5,8,350),(9,15,500),(16,None,600)],
    "Y21": [(1,3,300),(4,9,600),(10,16,1000),(17,24,1200),(25,None,1600)],
    "Y31t": [(1,1,400),(2,7,700),(8,15,1000),(16,None,1500)],
    "Y51 Pro": [(1,2,500),(3,9,800),(10,15,1000),(16,None,1500)],
    "S2": [(1,2,700),(3,9,1000),(10,15,1500),(16,None,1800)],
    "V70 & V70 FE": [(1,1,500),(2,4,800),(5,9,1300),(10,15,1600),(16,None,2300)],
    "X300 FE": [(1,1,1500),(2,4,2500),(5,None,4000)],
    "X300 Ultra": [(1,1,2000),(2,None,7000)],
}
BACK_SUPPORT_RATES = {
    "Imperial": [0.022,0.024,0.026,0.028],
    "Grand Royal": [0.020,0.022,0.024,0.026],
    "Royal": [0.018,0.020,0.022,0.024],
    "Titanium": [0.017,0.018,0.020,0.022],
    "Platinum": [0.016,0.017,0.019,0.020],
    "Gold": [0.015,0.016,0.018,0.019],
    "Non-Club": [0.0,0.0,0.0,0.0],
}
FESTIVE_SCHEME_START = date(2026, 10, 5)
FESTIVE_SCHEME_END = date(2026, 10, 20)

def _rate_for_units(units, slabs):
    for lo, hi, rate in slabs:
        if units >= lo and (hi is None or units <= hi):
            label = f"{lo}+" if hi is None else (f"{lo} Unit" if lo == hi == 1 else f"{lo}-{hi} Units")
            return rate, label
    return 0, None


def _focus_model_payout(sales_row):
    series = (sales_row or {}).get("series") or {}
    detail, total, total_units = [], 0, 0
    for name, slabs in FOCUS_MODEL_RATES.items():
        units = int(series.get(name) or 0)
        if units <= 0:
            continue
        rate, slab = _rate_for_units(units, slabs)
        payout = units * rate
        total += payout
        total_units += units
        detail.append({"series": name, "units": units, "slab": slab, "rate_per_unit": rate, "payout": payout})
    return {"eligible_units": total_units, "payout": total, "detail": detail}


def _v80_npl_payout(sales_row):
    units = int((sales_row or {}).get("v80_units") or 0)
    if units <= 0:
        return {"units": 0, "slab": None, "normal_sales_payout": 0, "max_total_payout": 0}
    if units == 1:
        slab, normal, total = "1 Unit", 800, 1300
    elif units <= 4:
        slab, normal, total = "2-4 Units", 1000, 1600
    elif units <= 8:
        slab, normal, total = "5-8 Units", 1200, 1900
    elif units <= 12:
        slab, normal, total = "9-12 Units", 1500, 2300
    else:
        slab, normal, total = "13 Units & Above", 2000, 3000
    return {
        "units": units,
        "slab": slab,
        "normal_rate_per_unit": normal,
        "total_rate_per_unit": total,
        "normal_sales_payout": units * normal,
        "max_total_payout": units * total,
    }


def _back_support_estimate(club_value, target_value, sales_row):
    club = str(club_value or "Non-Club").strip()
    rates = BACK_SUPPORT_RATES.get(club, [0.0,0.0,0.0,0.0])
    buckets = (sales_row or {}).get("margin_buckets") or {}
    keys = ["20K-25K","25K-30K","30K-50K","50K+"]
    base_margin = sum(float(buckets.get(k) or 0) * rate for k, rate in zip(keys, rates))
    non_t = float((sales_row or {}).get("non_t_value") or 0)
    t_val = float((sales_row or {}).get("t_series_value") or 0)
    counted_t = min(t_val, non_t / 9) if non_t > 0 else 0
    counted_value = non_t + counted_t
    target_value = float(target_value or 0)
    ach_pct = round(counted_value * 100 / target_value, 1) if target_value > 0 else 0
    if target_value <= 0:
        eligibility, payable = "Target value unavailable", None
    elif ach_pct >= 100:
        eligibility, payable = "100%+ target achieved", round(base_margin)
    elif ach_pct >= 90:
        eligibility, payable = "90-99.9%: proration rule requires confirmation", None
    else:
        eligibility, payable = "Below 90% target achievement", 0
    return {
        "club": club,
        "estimated_sales_value": round(float((sales_row or {}).get("sales_value_estimate") or 0)),
        "counted_achievement_value": round(counted_value),
        "achievement_pct_value": ach_pct,
        "base_margin": round(base_margin),
        "provisional_payable": payable,
        "eligibility": eligibility,
        "unknown_value_units": int((sales_row or {}).get("unknown_value_units") or 0),
        "buckets": {k: round(float(buckets.get(k) or 0)) for k in keys},
    }


def _festive_scheme_payout(club_value, scheme_sales):
    """Provisional Oct-2026 festive booster payout from eligible sales buckets."""
    club_text = str(club_value or "").strip()
    if not club_text:
        return {
            "scheme_type": "Unclassified",
            "slab": None,
            "eligible_units": 0,
            "payout": None,
            "unknown_price_units": int((scheme_sales or {}).get("unknown_price_units") or 0),
            "segments": (scheme_sales or {}).get("segments") or {},
        }

    is_non_club = club_text.lower() == "non-club"
    units = int((scheme_sales or {}).get("eligible_units") or 0)
    segments = (scheme_sales or {}).get("segments") or {}
    unknown_price_units = int((scheme_sales or {}).get("unknown_price_units") or 0)

    if is_non_club:
        scheme_type = "NPO / Non-Club"
        if 2 <= units <= 4:
            slab, rates = "2-4 Units", [200, 300, 400, 500]
        elif 5 <= units <= 9:
            slab, rates = "5-9 Units", [300, 400, 500, 600]
        elif 10 <= units <= 14:
            slab, rates = "10-14 Units", [500, 600, 700, 800]
        elif units >= 15:
            slab, rates = "15 Units & Above", [600, 700, 800, 900]
        else:
            slab, rates = None, [0, 0, 0, 0]
    else:
        scheme_type = "Club / PO"
        if 5 <= units <= 9:
            slab, rates = "5-9 Units", [100, 200, 300, 400]
        elif 10 <= units <= 15:
            slab, rates = "10-15 Units", [200, 300, 400, 500]
        elif 16 <= units <= 20:
            slab, rates = "16-20 Units", [300, 400, 500, 600]
        elif 21 <= units <= 29:
            slab, rates = "21-29 Units", [400, 500, 600, 700]
        elif units >= 30:
            slab, rates = "30 Units & Above", [500, 600, 700, 800]
        else:
            slab, rates = None, [0, 0, 0, 0]

    keys = ["15K-25K", "25K-35K", "35K-50K", "50K+"]
    payout = sum(int(segments.get(k) or 0) * rate for k, rate in zip(keys, rates))

    return {
        "scheme_type": scheme_type,
        "slab": slab,
        "eligible_units": units,
        "payout": payout,
        "unknown_price_units": unknown_price_units,
        "segments": {k: int(segments.get(k) or 0) for k in keys},
    }


app.include_router(engage_routes.router)


@app.on_event("startup")
def on_startup():
    database.init_db()
    whatsapp_mcp.init_tables()
    engage.init_tables()
    try:  # bring team chat groups in line with the alignment and accounts right away
        from . import engage_routes
        engage_routes.sync_groups(force=True)
    except Exception as exc:
        logging.getLogger("uvicorn.error").warning("Chat group sync at startup failed: %s", exc)


@app.on_event("startup")
def start_md_kpi_snapshot():
    """Keep the MD KPI dashboard in the md_kpi_snapshot table (readable from Render)."""
    from . import md_kpi_snapshot
    md_kpi_snapshot.start(VWORK_LIVE_API_URL, VWORK_LIVE_API_KEY)
    from . import retailer_sales_snapshot
    retailer_sales_snapshot.start(VWORK_LIVE_API_URL, VWORK_LIVE_API_KEY)
    from . import sales_detail_snapshot
    sales_detail_snapshot.start(VWORK_LIVE_API_URL, VWORK_LIVE_API_KEY)


@app.on_event("startup")
async def start_notification_scheduler():
    app.state.notification_task = asyncio.create_task(_notification_scheduler())


@app.on_event("startup")
async def start_whatsapp_broadcast_scheduler():
    app.state.whatsapp_broadcast_task = asyncio.create_task(_whatsapp_broadcast_scheduler())


@app.on_event("shutdown")
async def stop_whatsapp_broadcast_scheduler():
    task = getattr(app.state, "whatsapp_broadcast_task", None)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@app.get("/admin/alignment", dependencies=[Depends(require_admin_key)])
def alignment_status():
    with database.get_conn() as conn:
        row = conn.execute("SELECT COUNT(*) AS stores, COUNT(DISTINCT retailer_code) AS retailers FROM store_alignment").fetchone()
    return {"version": "2026-10-08", **dict(row), "shared_retailer_assignments": True, "sales_basis": "store"}

@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def frontend():
    return FileResponse(STATIC_DIR / "index.html")


# Phone app (used by the Android APK and installable from Chrome).
_APP_NO_CACHE = {"Cache-Control": "no-cache"}


@app.get("/app", include_in_schema=False)
@app.get("/app/", include_in_schema=False)
def mobile_app():
    return FileResponse(STATIC_DIR / "app.html", headers=_APP_NO_CACHE)


@app.get("/app/manifest.webmanifest", include_in_schema=False)
def mobile_manifest():
    return FileResponse(STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json", headers=_APP_NO_CACHE)


@app.get("/app/icon.svg", include_in_schema=False)
def mobile_icon():
    return FileResponse(STATIC_DIR / "icon.svg", media_type="image/svg+xml")


@app.get("/api-guide", include_in_schema=False)
def api_guide():
    return FileResponse(STATIC_DIR / "api-guide.html", media_type="text/html", headers=_APP_NO_CACHE)


@app.get("/web-features.js", include_in_schema=False)
def web_features_js():
    return FileResponse(STATIC_DIR / "web-features.js", media_type="application/javascript", headers=_APP_NO_CACHE)


@app.get("/app/pptxgen.js", include_in_schema=False)
def mobile_pptxgen():
    return FileResponse(STATIC_DIR / "pptxgen.js", media_type="application/javascript")


@app.get("/app/html-to-image.js", include_in_schema=False)
def mobile_html_to_image():
    return FileResponse(STATIC_DIR / "html-to-image.js", media_type="application/javascript")


@app.get("/app/sw.js", include_in_schema=False)
def mobile_service_worker():
    return FileResponse(STATIC_DIR / "sw.js", media_type="text/javascript", headers={**_APP_NO_CACHE, "Service-Worker-Allowed": "/app"})


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    import math
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# Competition tracking (entered by the field team, per retailer)
# ---------------------------------------------------------------------------
COMPETITOR_BRANDS = ["Samsung", "Oppo", "Realme", "Xiaomi"]


def _ist_month() -> str:
    return datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m")


def _scoped_retailer_codes(user: dict) -> Optional[list]:
    """Retailer codes the user may see; None means everything (manager)."""
    scope = _scope(user)
    if not scope:
        return None
    rows = crud.list_retailers(tl=scope.get("tl"), ss=scope.get("ss"), rds=scope.get("rds"), kam=scope.get("kam"))
    return [str(r.get("code") or "").strip().upper() for r in rows if r.get("code")]


def _competition_row_out(r: dict) -> dict:
    return {k: r.get(k) for k in (
        "id", "month", "retailer_code", "retailer_name", "brand", "mtd_units", "promoters", "demo_units",
        "branding", "offer", "offer_amount", "launch_model", "launch_price", "notes",
        "submitted_by", "submitted_role", "created_at",
    )}


@app.get("/competition/brands")
def competition_brands(user: dict = Depends(get_dashboard_user)):
    return {"brands": COMPETITOR_BRANDS, "month": _ist_month()}


@app.post("/competition")
def submit_competition(payload: CompetitionSubmit, user: dict = Depends(get_current_user)):
    code = payload.retailer_code.strip().upper()
    retailer = crud.lookup_retailer_by_code(code)
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found.")
    scope = _scope(user)
    if scope and not _record_matches_scope(retailer, scope):
        raise HTTPException(status_code=403, detail="Retailer is outside your hierarchy.")

    entries = []
    for e in payload.entries:
        brand = next((b for b in COMPETITOR_BRANDS if b.lower() == e.brand.strip().lower()), None)
        if not brand:
            raise HTTPException(status_code=400, detail=f"Unknown brand: {e.brand}")
        item = e.model_dump()
        item["brand"] = brand
        for k in ("offer", "launch_model"):
            item[k] = (item.get(k) or "").strip() or None
        if all(item.get(k) is None for k in crud.COMPETITION_FIELDS):
            continue  # nothing entered for this brand
        entries.append(item)
    if not entries:
        raise HTTPException(status_code=400, detail="Enter at least one brand's sales or activity.")

    saved = crud.add_competition_entries(
        month=_ist_month(),
        retailer_code=code,
        retailer_name=str(retailer.get("name") or ""),
        entries=entries,
        notes=(payload.notes or "").strip(),
        submitted_by=str(user.get("name") or "Manager"),
        submitted_role=str(user.get("role") or "MANAGER"),
    )
    try:
        _notify_competitor_moves(code, str(retailer.get("name") or code), saved, user)
    except Exception:
        pass  # alerts are best-effort; the data is saved
    return {"saved": len(saved), "entries": [_competition_row_out(r) for r in saved]}


def _retailer_audience(code: str) -> list[int]:
    """User ids of everyone whose TL/SS/RDS/KAM area includes this retailer."""
    users = engage.active_users()
    idx = {(u["role"], canonical_name(u["name"])): u["id"] for u in users}
    ids = set()
    for a in alignment.assignments(code):
        for role in ("TL", "SS", "RDS", "KAM"):
            uid = idx.get((role, canonical_name(a.get(role.lower()))))
            if uid:
                ids.add(uid)
    return sorted(ids)


def _notify_competitor_moves(code: str, name: str, saved: list, user: dict) -> None:
    moves = [r for r in saved if r.get("offer") or r.get("launch_model")]
    if not moves:
        return
    sender = engage.user_by_username(str(user.get("sub") or ""))
    audience = [u for u in _retailer_audience(code) if not sender or u != sender["id"]]
    for r in moves:
        if r.get("offer"):
            title = f"{r['brand']} offer at {name}"
            body = r["offer"] + (f" (₹{int(r['offer_amount']):,})" if r.get("offer_amount") else "")
        else:
            title = f"{r['brand']} launched {r['launch_model']}"
            body = f"Seen at {name}" + (f" · ₹{int(r['launch_price']):,}" if r.get("launch_price") else "")
        body += f" · logged by {user.get('name')}"
        for uid in audience:
            engage.add_notification(uid, "competition", title, body, f"#/r/{code}",
                                    dedupe_key=f"comp:{r['id']}")


@app.get("/competition/retailers/{retailer_code}")
def retailer_competition(retailer_code: str, user: dict = Depends(get_dashboard_user)):
    code = retailer_code.strip().upper()
    retailer = crud.lookup_retailer_by_code(code)
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found.")
    scope = _scope(user)
    if scope and not _record_matches_scope(retailer, scope):
        raise HTTPException(status_code=403, detail="You cannot access this retailer.")
    month = _ist_month()
    return {
        "month": month,
        "brands": COMPETITOR_BRANDS,
        "retailer": {"code": code, "name": retailer.get("name")},
        "latest": [_competition_row_out(r) for r in crud.latest_competition(month, [code])],
        "history": [_competition_row_out(r) for r in crud.competition_history([code], limit=20)],
    }


@app.get("/competition/summary")
def competition_summary(user: dict = Depends(get_dashboard_user)):
    """Competitor units and activity across the user's retailers for this month."""
    month = _ist_month()
    codes = _scoped_retailer_codes(user)
    latest = crud.latest_competition(month, codes)

    brands = {b: {"brand": b, "units": 0, "retailers": 0, "promoters": 0, "demo_units": 0,
                  "branding_retailers": 0, "offers": 0} for b in COMPETITOR_BRANDS}
    retailers = {}
    for r in latest:
        b = brands.get(r["brand"])
        if b is None:
            continue
        if r.get("mtd_units") is not None:
            b["units"] += int(r["mtd_units"])
        b["retailers"] += 1
        b["promoters"] += int(r.get("promoters") or 0)
        b["demo_units"] += int(r.get("demo_units") or 0)
        b["branding_retailers"] += 1 if r.get("branding") else 0
        b["offers"] += 1 if r.get("offer") else 0
        item = retailers.setdefault(r["retailer_code"], {
            "code": r["retailer_code"], "name": r["retailer_name"], "brands": {},
            "competitor_units": 0, "promoters": 0, "updated_at": r["created_at"], "updated_by": r["submitted_by"],
        })
        item["brands"][r["brand"]] = r.get("mtd_units")
        item["competitor_units"] += int(r.get("mtd_units") or 0)
        item["promoters"] += int(r.get("promoters") or 0)
        if r["created_at"] > item["updated_at"]:
            item["updated_at"], item["updated_by"] = r["created_at"], r["submitted_by"]

    activity = [
        _competition_row_out(r) for r in crud.competition_history(codes, limit=200)
        if r.get("offer") or r.get("launch_model")
    ][:30]

    return {
        "month": month,
        "brands": [brands[b] for b in COMPETITOR_BRANDS],
        "retailers": sorted(retailers.values(), key=lambda x: x["updated_at"], reverse=True),
        "retailers_reporting": len(retailers),
        "retailers_in_scope": len(codes) if codes is not None else None,
        "activity": activity,
    }


@app.get("/retailers/nearby")
def nearby_retailers(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    radius_m: float = Query(default=500, ge=10, le=5000),
    limit: int = Query(default=5, ge=1, le=20),
    for_visit: bool = Query(default=False),
    user: dict = Depends(get_dashboard_user),
):
    """Assigned retailers near the user, located from earlier geotagged visits."""
    scope = _visit_scope(user) if for_visit else _scope(user)
    allowed = {
        r["name"]: r
        for r in crud.list_retailers(
            tl=scope.get("tl"), ss=scope.get("ss"), rds=scope.get("rds"), kam=scope.get("kam")
        )
    }
    out = []
    for p in crud.retailer_gps_points():
        retailer = allowed.get(p["retailer"])
        if not retailer:
            continue
        d = _distance_m(lat, lng, float(p["latitude"]), float(p["longitude"]))
        if d <= radius_m:
            out.append({
                "code": retailer.get("code"),
                "name": retailer.get("name"),
                "town_name": retailer.get("town_name"),
                "district_name": retailer.get("district_name"),
                "distance_m": round(d),
                "samples": int(p["samples"]),
            })
    out.sort(key=lambda x: x["distance_m"])
    return out[:limit]


def _client(request: Request) -> str:
    return engage.client_label(request.headers.get("user-agent", ""), request.headers.get("referer", ""))


@app.middleware("http")
async def _track_last_active(request: Request, call_next):
    """Keep each signed-in user's 'last active' time (written at most every 5 minutes)."""
    response = await call_next(request)
    auth_header = request.headers.get("authorization", "")
    if response.status_code < 400 and auth_header.lower().startswith("bearer "):
        try:
            from .auth import decode_token
            sub = decode_token(auth_header[7:].strip()).get("sub")
            if sub:
                from starlette.concurrency import run_in_threadpool
                await run_in_threadpool(engage.touch_seen, sub, _client(request))
        except Exception:
            pass
    return response


@app.post("/auth/login", response_model=LoginOut)
def login(payload: LoginRequest, request: Request):
    user = crud.get_user_by_username(payload.username)
    if not user or not user.get("password_hash") or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    engage.record_login(user, "password", _client(request))
    token = create_token(user)
    safe_user = {k: user.get(k) for k in ("id", "name", "role", "tl", "ss", "rds", "kam", "active")}
    return {"access_token": token, "token_type": "bearer", "user": safe_user}


@app.get("/auth/pin-users", include_in_schema=False)
def pin_users():
    rows = crud.list_users_admin()
    return {
        "TL": sorted([r["name"] for r in rows if r["role"] == "TL"]),
        "SS": sorted([r["name"] for r in rows if r["role"] == "SS"]),
        "KAM": sorted([r["name"] for r in rows if r["role"] == "KAM"]),
        "RDS": sorted([r["name"] for r in rows if r["role"] == "RDS"]),
    }


@app.post("/auth/pin-login", response_model=LoginOut)
def pin_login(payload: PinLoginRequest, request: Request):
    user = crud.get_user_by_pin(payload.pin)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid PIN.")
    engage.record_login(user, "PIN", _client(request))
    token = create_token(user)
    safe_user = {k: user.get(k) for k in ("id", "name", "role", "tl", "ss", "rds", "kam", "active")}
    return {"access_token": token, "token_type": "bearer", "user": safe_user}


@app.get("/auth/views")
def auth_views(user: dict = Depends(get_current_user)):
    """View switch for zone heads: the whole of Zone A, or their own KAM area."""
    from .auth import HEAD_VIEWS
    labels = HEAD_VIEWS.get(str(user.get("name") or ""))
    visit_all = _can_visit_all(user)
    if not labels:
        return {"views": [], "visit_all": visit_all}
    return {"views": [
        {"key": "zone", "label": labels[0], "note": "All of Zone A"},
        {"key": "own", "label": labels[1], "note": "Your area"},
    ], "visit_all": visit_all}


@app.get("/auth/me", response_model=UserOut)
def me(user: dict = Depends(get_current_user)):
    if user.get("role") == "MANAGER":
        return {"id": 0, "name": "Manager", "role": "MANAGER", "active": True}
    db_user = crud.get_user_by_username(user.get("sub", user.get("name", "")))
    if not db_user:
        raise HTTPException(status_code=401, detail="User account not found.")
    return db_user


def _scope(user: dict) -> dict:
    if isinstance(user.get("_scope"), dict):   # internal: a review limited to the viewer's area
        return dict(user["_scope"])
    role = user.get("role")
    name = canonical_name(user.get("name"))

    if role == "TL":
        return {"tl": name}
    if role == "SS":
        return {"ss": name}
    if role == "RDS":
        return {"rds": name}
    if role == "KAM":
        return {"kam": name}

    return {}


def _can_visit_all(user: dict) -> bool:
    from .auth import ZONE_VISIT_USERS
    return canonical_name(user.get("name")) in ZONE_VISIT_USERS or str(user.get("name") or "") in ZONE_VISIT_USERS


def _visit_scope(user: dict) -> dict:
    """Scope for logging visits: whole zone for ZONE_VISIT_USERS, otherwise the user's own area."""
    return {} if _can_visit_all(user) else _scope(user)


def _can_touch_visit(visit: dict, user: dict) -> bool:
    if visit.get("submitted_by") and visit.get("submitted_by") == user.get("name"):
        return True
    scope = _visit_scope(user)
    return not scope or _record_matches_scope(visit, scope)


def _record_matches_scope(record: dict, scope: dict) -> bool:
    if not scope:
        return True
    code = record.get("code") or record.get("retailer_code")
    if not code and record.get("retailer"):
        retailer = crud.lookup_retailer_by_name(record["retailer"])
        code = retailer.get("code") if retailer else None
    if code:
        return bool(alignment.assignments(code, scope))
    for key, value in scope.items():
        if key == "kam":
            if record.get("kam") == value:
                continue
            retailer_name = record.get("retailer") or record.get("name")
            if not retailer_name:
                return False
            retailer = crud.lookup_retailer_by_name(str(retailer_name))
            if not retailer or retailer.get("kam") != value:
                return False
        elif record.get(key) != value:
            return False
    return True



def _require_kam(user: dict) -> dict:
    if str(user.get("role") or "").upper() != "KAM":
        raise HTTPException(status_code=403, detail="KAM access required.")
    return user


@app.post("/visits", response_model=VisitOut)
def create_visit(payload: VisitCreate, user: dict = Depends(get_current_user)):
    scope = _visit_scope(user)
    retailer = crud.lookup_retailer_by_name(payload.retailer)
    if not retailer:
        raise HTTPException(status_code=400, detail="Retailer is not in the master list.")
    if scope and not _record_matches_scope(retailer, scope):
        raise HTTPException(status_code=403, detail="You can only log visits for retailers assigned to you.")
    payload.submitted_by = user.get("name", "Manager")
    payload.submitted_role = user.get("role", "MANAGER")
    visit = crud.create_visit(payload)
    _clear_perf_cache()  # last-visit dates on the dashboard change
    return visit


@app.get("/visits", response_model=List[VisitOut])
def get_visits(retailer: Optional[str] = None, tl: Optional[str] = None, ss: Optional[str] = None,
               rds: Optional[str] = None, submitted_by: Optional[str] = None,
               submitted_role: Optional[str] = None, date_from: Optional[str] = Query(default=None),
               date_to: Optional[str] = Query(default=None), search: Optional[str] = Query(default=None),
               limit: int = Query(default=500, ge=1, le=2000), offset: int = Query(default=0, ge=0),
               user: dict = Depends(get_dashboard_user)):
    scope = _scope(user)
    kam = scope.get("kam") if scope else None
    if scope:
        tl, ss, rds = scope.get("tl"), scope.get("ss"), scope.get("rds")
        submitted_by = None
    return crud.list_visits(retailer=retailer, tl=tl, ss=ss, rds=rds, kam=kam, submitted_by=submitted_by,
                            submitted_role=submitted_role, date_from=date_from, date_to=date_to,
                            search=search, limit=limit, offset=offset)


@app.get("/retailers", response_model=List[RetailerOut])
def get_retailers(tl: Optional[str] = None, ss: Optional[str] = None, rds: Optional[str] = None,
                  search: Optional[str] = None, for_visit: bool = False,
                  user: dict = Depends(get_dashboard_user)):
    scope = _visit_scope(user) if for_visit else _scope(user)
    kam = scope.get("kam") if scope else None
    if scope:
        tl, ss, rds = scope.get("tl"), scope.get("ss"), scope.get("rds")
    return crud.list_retailers(tl=tl, ss=ss, rds=rds, kam=kam, search=search)


@app.get("/retailers/{retailer_code}/360")
def retailer_360(
    retailer_code: str,
    start_date: Optional[str] = Query(default=None, alias="startDate"),
    end_date: Optional[str] = Query(default=None, alias="endDate"),
    inventory_date: Optional[str] = Query(default=None, alias="inventoryDate"),
    user: dict = Depends(get_dashboard_user),
):
    retailer = crud.lookup_retailer_by_code(retailer_code)
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer is not in the Market Visit master.")

    scope = _scope(user)
    if scope and not _record_matches_scope(retailer, scope):
        raise HTTPException(status_code=403, detail="You cannot access this retailer.")

    today = date.today()
    start_date = start_date or today.replace(day=1).isoformat()
    end_date = end_date or today.isoformat()
    inventory_date = inventory_date or end_date

    params = {
        "startDate": start_date,
        "endDate": end_date,
        "inventoryDate": inventory_date,
        "pageSize": 500,
        "maxPages": 100,
        **scope,
    }
    headers = {}
    if VWORK_LIVE_API_KEY:
        headers["X-API-Key"] = VWORK_LIVE_API_KEY

    try:
        with httpx.Client(timeout=httpx.Timeout(240.0, connect=10.0)) as client:
            response = _vwork_request(
                client,
                "GET",
                f"{VWORK_LIVE_API_URL}/api/v1/retailers/{retailer['code']}/360",
                params=params,
                headers=headers,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Retailer 360 service unavailable: {exc}") from exc

    if response.status_code == 404:
        raise HTTPException(status_code=404, detail="No live V-Work data found for this retailer.")
    if not response.is_success:
        detail = "Live retailer intelligence request failed."
        try:
            detail = response.json().get("detail") or detail
        except Exception:
            pass
        raise HTTPException(status_code=502, detail=detail)

    live = response.json()
    visits = crud.retailer_visit_history(retailer["name"], limit=5)

    sales = live.get("sales") or {}
    inventory = live.get("inventory") or {}
    performance = live.get("performance") or {}
    sales_units = int(sales.get("units") or 0)
    stock_matched = inventory.get("stock_matched") is not False
    stock_units = int(inventory.get("units") or 0) if stock_matched else None
    dos = performance.get("dos") if stock_matched else None

    target_month = start_date[:7]
    target_row = crud.get_retailer_target(retailer["code"], target_month)
    target_volume = int(target_row.get("target_volume") or 0) if target_row else None
    target_value = int(target_row.get("target_value") or 0) if target_row else None
    achievement_pct = None
    gap_volume = None
    required_run_rate = None
    days_remaining = None
    if target_volume is not None:
        achievement_pct = round((sales_units / target_volume) * 100, 1) if target_volume > 0 else 0
        gap_volume = max(target_volume - sales_units, 0)
        period_end = date.fromisoformat(end_date)
        month_days = calendar.monthrange(period_end.year, period_end.month)[1]
        days_remaining = max(month_days - period_end.day + 1, 1)
        required_run_rate = round(gap_volume / days_remaining, 1)

    actions = []
    if sales_units == 0:
        actions.append("Discuss sell-out activation and identify why MTD sales are zero.")
    if not stock_matched:
        actions.append("Stock record was not matched by Retailer Code. Verify the retailer-code mapping before treating this as zero stock.")
    elif isinstance(dos, (int, float)):
        if dos < 7:
            actions.append("Stock cover is below 7 days. Prioritise replenishment on fast-moving models.")
        elif dos > 30:
            actions.append("Stock cover is above 30 days. Focus on ageing stock and sell-through actions.")
    model_intelligence = performance.get("model_intelligence") or []
    critical_models = [
        x for x in model_intelligence
        if x.get("status") in ("Out of Stock", "Low Stock", "High Stock", "No MTD Sell-out")
    ]

    for item in critical_models[:4]:
        model = item.get("model") or "Unknown model"
        status = item.get("status")
        sales_qty = int(item.get("sales") or 0)
        stock_qty = int(item.get("stock") or 0)
        model_dos = item.get("dos")
        if status == "Out of Stock":
            actions.append(f"{model}: {sales_qty} MTD sales but zero stock. Replenish immediately.")
        elif status == "Low Stock":
            actions.append(f"{model}: only {model_dos} DOS with {sales_qty} MTD sales. Prioritise replenishment.")
        elif status == "High Stock":
            actions.append(f"{model}: high stock cover at {model_dos} DOS. Discuss sell-through activity.")
        elif status == "No MTD Sell-out":
            actions.append(f"{model}: {stock_qty} units in stock with no MTD sell-out. Identify conversion blocker.")

    if not visits:
        actions.append("No prior market visit is recorded. Capture retailer feedback, commitments and follow-up actions.")
    else:
        last_visit = visits[0]
        if last_visit.get("suggestions"):
            actions.append("Review previous follow-up: " + str(last_visit["suggestions"])[:180])

    return {
        **live,
        "target": {
            "month": target_month,
            "volume": target_volume,
            "value": target_value,
            "achievement_pct": achievement_pct,
            "gap_volume": gap_volume,
            "required_run_rate": required_run_rate,
            "days_remaining": days_remaining,
            "loaded": target_row is not None,
        },
        "market_visit": {
            "master": retailer,
            "recent_visits": visits,
            "what_to_discuss": actions[:5],
        },
    }


@app.get("/visit-report")
def visit_report_view(date_from: Optional[str] = Query(default=None), date_to: Optional[str] = Query(default=None),
                      user: dict = Depends(get_dashboard_user)):
    """Outlets each TL / SS / KAM visited, with their remarks, and TL-wise outlets per day.
    Admin and full Zone A users see the zone; a KAM sees their own area."""
    role = str(user.get("role") or "").upper()
    if role in ("CEO", "ADMIN", "MANAGER", "VIEWER"):
        kam_scope = ""
    elif role == "KAM":
        kam_scope = canonical_name(user.get("name"))
    else:
        raise HTTPException(status_code=403, detail="The visit report is for Admin, Zone A heads and KAMs.")
    today = (datetime.utcnow() + timedelta(hours=5, minutes=30)).date()
    try:
        d_to = date.fromisoformat(date_to) if date_to else today
        d_from = date.fromisoformat(date_from) if date_from else d_to.replace(day=1)
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD.")
    if d_from > d_to or (d_to - d_from).days > 62:
        raise HTTPException(status_code=400, detail="Pick a range of up to two months.")
    visits, users = crud.visit_report_rows(d_from.isoformat(), d_to.isoformat())
    return visit_report.build(visits, users, d_from, d_to, kam_scope)


@app.get("/review")
def person_review(role: str = Query(..., pattern="^(TL|SS|KAM|RDS)$"), name: str = Query(..., min_length=2, max_length=80),
                  user: dict = Depends(get_dashboard_user)):
    """One-page review of a TL, SS or KAM: KPIs, each counter, flags and an action plan."""
    name = canonical_name(name)
    if name in review.PLACEHOLDERS:
        raise HTTPException(status_code=400, detail="No review for a vacant position.")
    key = role.lower()
    rows = [r for r in alignment.rows if canonical_name(r.get(key)) == name]
    if not rows:
        raise HTTPException(status_code=404, detail=f"{name} is not a {role} in the current mapping.")
    viewer = _scope(user)
    if viewer and not any(alignment.matches(r, viewer) for r in rows):
        raise HTTPException(status_code=403, detail="This person is outside your area.")
    if str(user.get("role") or "").upper() == "TL" and not (role == "TL" and name == canonical_name(user.get("name"))):
        raise HTTPException(status_code=403, detail="TLs can see their own review only.")
    target_user = {"name": name, "role": role}
    limited = False
    if role == "RDS" and viewer and canonical_name(viewer.get("rds")) != name:
        # An RDS spans several areas: a KAM / SS sees only the part of it in their own area.
        target_user["_scope"] = {**viewer, "rds": name}
        limited = True
    perf = performance_dashboard(target_user)
    team = []
    if role in ("SS", "KAM", "RDS"):
        left = max(int(perf["period"].get("days_remaining") or 1), 1)
        for g in (perf.get("hierarchy") or {}).get("tl") or []:
            if g["name"] in review.PLACEHOLDERS or g.get("placeholder") or not g.get("target") and not g.get("sales"):
                continue
            team.append({"name": g["name"], "sales": g["sales"], "target": g["target"], "pct": g.get("achievement_pct"),
                         "ftd": g.get("ftd_sales"), "need": -(-max(g["target"] - g["sales"], 0) // left) if g["target"] else 0})
        team.sort(key=lambda x: (x["pct"] or 0))
    out = review.build(perf, role, name, team)
    out["limited_to"] = ", ".join(f"{k.upper()} {v}" for k, v in viewer.items() if k != "rds") if limited else ""
    return out


def _download(data: bytes, filename: str, media_type: str) -> Response:
    from urllib.parse import quote
    ascii_name = filename.encode("ascii", "ignore").decode() or "download"
    return Response(content=data, media_type=media_type, headers={
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "no-store"})


@app.get("/review/image")
def person_review_image(role: str = Query(..., pattern="^(TL|SS|KAM|RDS)$"), name: str = Query(..., min_length=2, max_length=80),
                        user: dict = Depends(get_dashboard_user)):
    """The review card as a PNG (same access rules as /review)."""
    d = person_review(role=role, name=name, user=user)
    return _download(review_export.build_png(d), review_export.file_name(d, "png"), "image/png")


@app.get("/review/ppt")
def person_review_ppt(role: str = Query(..., pattern="^(TL|SS|KAM|RDS)$"), name: str = Query(..., min_length=2, max_length=80),
                      user: dict = Depends(get_dashboard_user)):
    """The review as a PowerPoint deck (same access rules as /review)."""
    d = person_review(role=role, name=name, user=user)
    return _download(review_export.build_pptx(d), review_export.file_name(d, "pptx"),
                     "application/vnd.openxmlformats-officedocument.presentationml.presentation")


_punched_cache = {}


def _punched_data(month: str):
    hit = _punched_cache.get(month)
    if hit and time.time() - hit[0] < 120:
        return hit[1]
    data = punched.load(month)
    _punched_cache[month] = (time.time(), data)
    return data


@app.get("/punched-sales")
def punched_sales(month: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
                  user: dict = Depends(get_dashboard_user)):
    """Sales punched by each VBA / RVBA / FVBA against target, and sales TLs and SSs punched themselves.
    From the tertiary dashboard's IMEI sheet (V-Work's live feed does not say who punched a sale)."""
    role = str(user.get("role") or "").upper()
    if role not in ("CEO", "ADMIN", "MANAGER", "VIEWER", "KAM", "SS", "TL"):
        raise HTTPException(status_code=403, detail="Not available for this login.")
    if not month:
        month = (datetime.utcnow() + timedelta(hours=5, minutes=30)).strftime("%Y-%m")
    data = _punched_data(month)
    if not data:
        return {"month": month, "as_of": None, "totals": [], "total_units": 0, "vbas": [], "own": [],
                "can_upload": role in ("CEO", "ADMIN", "MANAGER")}
    out = punched.view(data, _scope(user))
    out["can_upload"] = role in ("CEO", "ADMIN", "MANAGER")
    return out


@app.post("/admin/tertiary-dashboard")
async def upload_tertiary_dashboard(file: UploadFile = File(...), user: dict = Depends(get_current_user)):
    """Refresh punched sales from the latest Tertiary Sales Dashboard (.xlsx with the Raw, VBA and FVBA sheets)."""
    if str(user.get("role") or "").upper() not in ("CEO", "ADMIN", "MANAGER"):
        raise HTTPException(status_code=403, detail="Only Admin can upload the dashboard.")
    if not (file.filename or "").lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(status_code=400, detail="Upload the dashboard .xlsx file.")
    import tempfile
    raw = await file.read()
    with tempfile.NamedTemporaryFile(suffix=".xlsx") as tmp:
        tmp.write(raw); tmp.flush()
        try:
            data = await asyncio.to_thread(punched.parse_workbook, tmp.name)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not read the dashboard: {exc}") from exc
    if not data.get("sales"):
        raise HTTPException(status_code=400, detail="No sales rows found in the Raw sheet.")
    punched.save(data, str(user.get("name") or ""))
    _punched_cache.pop(data["month"], None)
    return {"month": data["month"], "as_of": data["as_of"], "rows": len(data["sales"]),
            "units": sum(r[5] for r in data["sales"]), "vbas": len(data["vbas"])}


@app.get("/my-visits/vwork-pending")
def my_vwork_pending(user: dict = Depends(get_current_user)):
    """The user's own visits of the last 7 days not yet ticked as entered in V-Work."""
    since = ((datetime.utcnow() + timedelta(hours=5, minutes=30)).date() - timedelta(days=6)).isoformat()
    return [{**r, "visit_date": str(r["visit_date"])[:10]} for r in crud.vwork_pending(user.get("name") or "", since)]


@app.post("/visits/{visit_id}/vwork-logged", response_model=VisitOut)
def mark_vwork_logged(visit_id: int, logged: bool = Query(default=True), user: dict = Depends(get_current_user)):
    """The person who logged the visit ticks it once they have entered it in V-Work too."""
    visit = crud.get_visit(visit_id)
    if not visit:
        raise HTTPException(status_code=404, detail="Visit not found.")
    if visit.get("submitted_by") != user.get("name"):
        raise HTTPException(status_code=403, detail="Only the person who logged this visit can tick it.")
    return crud.set_vwork_logged(visit_id, logged)


@app.get("/visits/{visit_id}", response_model=VisitOut)
def get_visit(visit_id: int, user: dict = Depends(get_dashboard_user)):
    visit = crud.get_visit(visit_id)
    if not visit:
        raise HTTPException(status_code=404, detail="Visit not found.")
    scope = _scope(user)
    if scope and not _record_matches_scope(visit, scope):
        raise HTTPException(status_code=403, detail="You cannot access this visit.")
    return visit


@app.get("/visits/{visit_id}/photos", response_model=List[PhotoOut])
def visit_photos(visit_id: int, user: dict = Depends(get_dashboard_user)):
    visit = crud.get_visit(visit_id)
    if not visit:
        raise HTTPException(status_code=404, detail="Visit not found.")
    if not _can_touch_visit(visit, user):
        raise HTTPException(status_code=403, detail="You cannot access this visit.")
    rows = crud.list_visit_photos(visit_id)
    return [{**r, "url": f"/visits/{visit_id}/photos/{r['id']}"} for r in rows]

@app.get("/visits/{visit_id}/photos/{photo_id}")
def visit_photo(visit_id: int, photo_id: int, user: dict = Depends(get_dashboard_user)):
    visit = crud.get_visit(visit_id)
    photo = crud.get_visit_photo(photo_id)
    if not visit or not photo or photo["visit_id"] != visit_id:
        raise HTTPException(status_code=404, detail="Photo not found.")
    if not _can_touch_visit(visit, user):
        raise HTTPException(status_code=403, detail="You cannot access this photo.")
    return Response(content=photo["data"], media_type=photo["mime_type"])

@app.post("/visits/{visit_id}/photos", response_model=List[PhotoOut])
async def upload_visit_photos(visit_id: int, files: List[UploadFile] = File(...), user: dict = Depends(get_current_user)):
    visit = crud.get_visit(visit_id)
    if not visit:
        raise HTTPException(status_code=404, detail="Visit not found.")
    if not _can_touch_visit(visit, user):
        raise HTTPException(status_code=403, detail="You cannot upload photos to this visit.")
    existing = crud.list_visit_photos(visit_id)
    if len(existing) + len(files) > 5:
        raise HTTPException(status_code=400, detail="Maximum 5 stock photos per visit.")
    allowed = {"image/jpeg", "image/png", "image/webp"}
    out = []
    for upload in files:
        if upload.content_type not in allowed:
            raise HTTPException(status_code=400, detail="Only JPG, PNG or WEBP images are allowed.")
        data = await upload.read()
        if len(data) > 4 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Each photo must be 4 MB or smaller.")
        row = crud.add_visit_photo(visit_id, upload.filename or "stock-photo", upload.content_type, data)
        out.append({**row, "url": f"/visits/{visit_id}/photos/{row['id']}"})
    return out

@app.delete("/visits/{visit_id}", status_code=204, dependencies=[Depends(require_admin_key)])
def delete_visit(visit_id: int):
    if not crud.delete_visit(visit_id):
        raise HTTPException(status_code=404, detail="Visit not found.")
    return None


@app.get("/exports/all-data.xlsx")
def export_all_data_xlsx(user: dict = Depends(get_dashboard_user)):
    scope = _scope(user)
    perf = performance_dashboard(user)
    visits = crud.list_visits(
        tl=scope.get("tl"), ss=scope.get("ss"), rds=scope.get("rds"), kam=scope.get("kam"), limit=10000
    )

    wb = Workbook()
    wb.remove(wb.active)
    header_fill = PatternFill("solid", fgColor="DCEBFF")
    header_font = Font(bold=True, color="17365D")

    def finish(ws):
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center")
        for col in ws.columns:
            letter = col[0].column_letter
            width = max(12, min(36, max(len(str(x.value or "")) for x in col) + 2))
            ws.column_dimensions[letter].width = width

    ws = wb.create_sheet("Summary")
    ws.append(["Metric", "Value"])
    summary = perf.get("summary", {})
    rows = [
        ("User", user.get("name", "Manager")),
        ("Role", user.get("role", "MANAGER")),
        ("Month", perf.get("period", {}).get("month")),
        ("Retailers", summary.get("retailers", 0)),
        ("Target", summary.get("target", 0)),
        ("MTD Sales", summary.get("sales", 0)),
        ("Achievement %", summary.get("achievement_pct", 0)),
        ("Gap", summary.get("gap", 0)),
        ("Required / Day", summary.get("required_per_day", 0)),
        ("Stock", summary.get("stock", 0)),
        ("Productive Retailers", summary.get("productive_retailers", 0)),
        ("Zero Sales Retailers", summary.get("zero_sales_retailers", 0)),
        ("Visits", len(visits)),
        ("Booster (1-10 Nov) Eligible Units", summary.get("scheme_eligible_units", 0)),
        ("Booster (1-10 Nov) Provisional Payout", summary.get("scheme_payout", 0)),
        ("Focus Model (1-15 Nov) Provisional Payout", summary.get("focus_scheme_payout", 0)),
        ("Clearance Model (1-15 Nov) Provisional Payout", summary.get("clearance_scheme_payout", 0)),
        ("Additional Model (1-15 Nov) Provisional Payout", summary.get("additional_scheme_payout", 0)),
        ("Back Support Base Margin", summary.get("back_support_base_margin", 0)),
        ("Back Support Known Payable", summary.get("back_support_payable_known", 0)),
        ("Scope", "Full Zone A" if user.get("role") in ("MANAGER", "CEO", "ADMIN", "VIEWER") else f"{user.get('role')} hierarchy only"),
    ]
    for row in rows:
        ws.append(row)
    finish(ws)

    ws = wb.create_sheet("Retailer Performance")
    ws.append(["Retailer Code","Retailer","Town","District","TL","SS","RDS","Zone","Club","Target","MTD Sales","Achievement %","Gap","Required / Day","Stock","Avg / Day","DOS","Booster Type","Booster Slab","Booster Eligible Units","Booster Payout","Focus Units","Focus Payout","Clearance Payout","Additional Model Payout","Back Support Base Margin","Back Support Payable","Back Support Achievement %","Back Support Eligibility","Last Visit","Days Since Visit","Visit Count","Status"])
    for x in perf.get("retailers", []):
        ws.append([x.get("code"),x.get("name"),x.get("town_name"),x.get("district_name"),x.get("tl"),x.get("ss"),x.get("rds"),x.get("zone"),x.get("club"),x.get("target"),x.get("sales"),x.get("achievement_pct"),x.get("gap"),x.get("required_per_day"),x.get("stock"),x.get("avg_daily_sales"),x.get("dos"),x.get("scheme_type"),x.get("scheme_slab"),x.get("scheme_eligible_units"),x.get("scheme_payout"),x.get("focus_scheme_units"),x.get("focus_scheme_payout"),x.get("clearance_scheme_payout"),x.get("additional_scheme_payout"),x.get("back_support_base_margin"),x.get("back_support_payable"),x.get("back_support_achievement_pct"),x.get("back_support_eligibility"),x.get("last_visit"),x.get("days_since_visit"),x.get("visit_count"),x.get("status")])
    finish(ws)

    ws = wb.create_sheet("Visit History")
    ws.append(["Visit ID","Visit Date","Retailer","Market","TL","SS","RDS","Submitted By","Role","Latitude","Longitude","GPS Accuracy","Photos","Feedback","Suggestions","Created At"])
    for x in visits:
        ws.append([x.get("id"),x.get("visit_date"),x.get("retailer"),x.get("market"),x.get("tl"),x.get("ss"),x.get("rds"),x.get("submitted_by"),x.get("submitted_role"),x.get("latitude"),x.get("longitude"),x.get("gps_accuracy"),x.get("photo_count"),x.get("feedback"),x.get("suggestions"),x.get("created_at")])
    finish(ws)

    for key, title in (("tl","TL Summary"),("ss","SS Summary"),("rds","RDS Summary")):
        ws = wb.create_sheet(title)
        ws.append(["Name","Retailers","Target","MTD Sales","Achievement %","Gap","Stock","Booster Payout","Focus Payout","Clearance + Additional Payout","Back Support Known","Total Known Payout"])
        for x in perf.get("hierarchy", {}).get(key, []):
            ws.append([x.get("name"),x.get("retailers"),x.get("target"),x.get("sales"),x.get("achievement_pct"),x.get("gap"),x.get("stock"),x.get("festive_payout"),x.get("focus_payout"),x.get("model_payout"),x.get("back_support_known"),x.get("total_known_payout")])
        finish(ws)

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    role = str(user.get("role") or "MANAGER").lower()
    name = "".join(ch for ch in str(user.get("name") or "Manager") if ch.isalnum() or ch in "-_") or "Manager"
    filename = f"market-visit-tracker-{role}-{name}-{date.today().isoformat()}.xlsx"
    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/visits/export.csv")
def export_visits_csv(tl: Optional[str] = None, ss: Optional[str] = None, rds: Optional[str] = None,
                      date_from: Optional[str] = None, date_to: Optional[str] = None,
                      user: dict = Depends(get_dashboard_user)):
    scope = _scope(user)
    kam = scope.get("kam") if scope else None
    if scope: tl, ss, rds = scope.get("tl"), scope.get("ss"), scope.get("rds")
    rows = crud.list_visits(tl=tl, ss=ss, rds=rds, kam=kam, date_from=date_from, date_to=date_to, limit=2000)
    buffer = io.StringIO(); writer = csv.writer(buffer)
    writer.writerow(["id", "visit_date", "retailer", "tl", "ss", "rds", "market", "feedback", "suggestions", "submitted_by", "submitted_role", "created_at"])
    for r in rows:
        writer.writerow([r["id"], r["visit_date"], r["retailer"], r["tl"], r["ss"], r["rds"], r["market"], r["feedback"], r["suggestions"], r["submitted_by"], r["submitted_role"], r["created_at"]])
    buffer.seek(0)
    return StreamingResponse(buffer, media_type="text/csv", headers={"Content-Disposition": "attachment; filename=market-visits.csv"})


@app.get("/users", response_model=List[UserOut])
def get_users(role: Optional[str] = Query(default=None, pattern="^(TL|SS|RDS|KAM)$"), user: dict = Depends(get_current_user)):
    require_manager(user)
    return crud.list_users(role=role)


@app.post("/admin/targets/upload", dependencies=[Depends(require_admin_key)])
async def admin_upload_targets(
    month: str = Query(..., pattern=r"^\d{4}-\d{2}$"),
    file: UploadFile = File(...),
):
    """Import monthly retailer targets from the standard Zone A target workbook."""
    filename = (file.filename or "").lower()
    if not filename.endswith((".xlsx", ".xlsm")):
        raise HTTPException(status_code=400, detail="Upload an .xlsx target workbook.")

    try:
        raw = await file.read()
        workbook = load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        sheet = workbook[workbook.sheetnames[0]]
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Unable to read target workbook: {exc}") from exc

    required = {"Retailer Code", "Retailer Name", "Vol Target", "Val Target"}
    header_row = None
    headers = None
    for row_no, values in enumerate(sheet.iter_rows(min_row=1, max_row=10, values_only=True), start=1):
        candidate = [str(v).strip() if v is not None else "" for v in values]
        if required.issubset(set(candidate)):
            header_row = row_no
            headers = candidate
            break

    if header_row is None or headers is None:
        raise HTTPException(
            status_code=400,
            detail="Target workbook must contain Retailer Code, Retailer Name, Vol Target and Val Target columns.",
        )

    idx = {name: headers.index(name) for name in required}
    aggregated = {}
    for values in sheet.iter_rows(min_row=header_row + 1, values_only=True):
        code = values[idx["Retailer Code"]] if idx["Retailer Code"] < len(values) else None
        if code is None or str(code).strip() == "":
            continue
        code = str(code).strip().upper()
        name = values[idx["Retailer Name"]] if idx["Retailer Name"] < len(values) else ""
        volume = values[idx["Vol Target"]] if idx["Vol Target"] < len(values) else 0
        value = values[idx["Val Target"]] if idx["Val Target"] < len(values) else 0
        try:
            volume = int(round(float(volume or 0)))
        except (TypeError, ValueError):
            volume = 0
        try:
            value = int(round(float(value or 0)))
        except (TypeError, ValueError):
            value = 0

        item = aggregated.setdefault(code, {
            "retailer_code": code,
            "retailer_name": str(name or "").strip(),
            "target_volume": 0,
            "target_value": 0,
        })
        item["target_volume"] += volume
        item["target_value"] += value
        if not item["retailer_name"] and name:
            item["retailer_name"] = str(name).strip()

    if not aggregated:
        raise HTTPException(status_code=400, detail="No retailer target rows were found.")

    result = crud.upsert_retailer_targets(month, list(aggregated.values()))
    return {
        **result,
        "filename": file.filename,
        "message": "Monthly retailer targets imported successfully.",
    }


@app.get("/admin/logins", dependencies=[Depends(require_admin_key)])
def admin_logins(days: int = Query(default=7, ge=1, le=90)):
    """Recent sign-ins: who, when, PIN or password, and from the Android app, phone browser or website."""
    return engage.recent_logins(days)


@app.get("/admin/users",
    response_model=List[AdminUserOut],
    dependencies=[Depends(require_admin_key)],
)
def admin_users():
    return crud.list_users_admin()


@app.patch("/admin/users/{user_id}/whatsapp", dependencies=[Depends(require_admin_key)])
def admin_update_whatsapp(user_id: int, payload: WhatsappNumberUpdate):
    number = _normalize_whatsapp_number(payload.whatsapp_number)
    result = crud.update_user_whatsapp_number(user_id, number)
    if not result:
        raise HTTPException(status_code=404, detail="User not found.")
    return result


@app.get("/admin/whatsapp/preview", dependencies=[Depends(require_admin_key)])
def admin_whatsapp_preview(user_id: int = Query(..., ge=1)):
    target_user = crud.get_user_admin(user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found.")
    if target_user.get("role") not in ("TL", "SS", "RDS"):
        raise HTTPException(status_code=400, detail="WhatsApp preview is limited to TL, SS and RDS.")

    scoped_user = {
        "name": target_user.get("name"),
        "role": target_user.get("role"),
        "tl": target_user.get("tl"),
        "ss": target_user.get("ss"),
        "rds": target_user.get("rds"),
        "active": target_user.get("active", True),
    }
    perf = performance_dashboard(scoped_user)
    summary = perf.get("summary") or {}
    target = int(summary.get("target") or 0)
    sales = int(summary.get("sales") or 0)
    ach = float(summary.get("achievement_pct") or 0)
    gap = int(summary.get("gap") or 0)
    req = summary.get("required_per_day") or 0
    festive = int(summary.get("scheme_payout") or 0)
    focus = int(summary.get("focus_scheme_payout") or 0)
    v80 = int(summary.get("v80_normal_sales_payout") or 0)
    models = int(summary.get("clearance_scheme_payout") or 0) + int(summary.get("additional_scheme_payout") or 0)
    back = int(summary.get("back_support_payable_known") or 0)
    total_known = festive + focus + v80 + models + back

    zero_sales_rows = [
        row for row in (perf.get("retailers") or [])
        if int(row.get("sales") or 0) == 0
    ]
    zero_sales_count = len(zero_sales_rows)
    zero_sales_names = [str(row.get("name") or "").strip() for row in zero_sales_rows if row.get("name")]
    if target_user.get("role") in ("TL", "SS"):
        zero_sales_line = f"Zero Sales Retailers: {zero_sales_count}"
        zero_sales_detail = ", ".join(zero_sales_names) if zero_sales_names else "None"
    else:
        zero_sales_line = "Zero Sales Retailers: Not applicable"
        zero_sales_detail = ""

    lines = [
        f"vivo NESA Zone A - {date.today().strftime('%B %Y')} Update",
        f"{target_user.get('role')}: {target_user.get('name')}",
        "",
        f"Target: {target:,} units",
        f"MTD Achievement: {sales:,} units ({ach:.1f}%)",
        f"Gap: {gap:,} units",
        f"Required / Day: {round(float(req),1)}",
        zero_sales_line,
        *([f"Zero Sales Retailer List: {zero_sales_detail}"] if zero_sales_detail else []),
        "",
        "Provisional Incentive Summary",
        f"Booster (1-10 Nov): {_format_inr(festive)}",
        f"Focus Model: {_format_inr(focus)}",
        f"Clearance + Additional Model: {_format_inr(models)}",
        f"Back Support (known): {_format_inr(back)}",
        f"Total Known / Provisional: {_format_inr(total_known)}",
        "",
        "Final payout remains subject to scheme eligibility and compliance conditions.",
    ]
    template_parameters = [
        str(target_user.get("role") or ""),
        str(target_user.get("name") or ""),
        f"{target:,}",
        f"{sales:,}",
        f"{ach:.1f}",
        f"{gap:,}",
        str(round(float(req), 1)),
        _format_inr(festive),
        _format_inr(focus),
        _format_inr(v80),
        _format_inr(back),
        _format_inr(total_known),
        zero_sales_line if not zero_sales_detail else f"{zero_sales_line} | {zero_sales_detail}",
    ]
    return {
        "user_id": target_user.get("id"),
        "name": target_user.get("name"),
        "role": target_user.get("role"),
        "whatsapp_number": target_user.get("whatsapp_number"),
        "message": "\n".join(lines),
        "template_parameters": template_parameters,
        "template_name": WHATSAPP_TEMPLATE_NAME,
        "template_language": WHATSAPP_TEMPLATE_LANGUAGE,
        "connected": _whatsapp_configured(),
        "send_status": "WhatsApp Cloud API configured." if _whatsapp_configured() else "WhatsApp Business integration not connected yet.",
        "performance": {
            "target": target,
            "sales": sales,
            "achievement_pct": ach,
            "gap": gap,
            "required_per_day": round(float(req), 1),
            "zero_sales_retailers": zero_sales_count,
        },
    }


@app.get("/admin/whatsapp/status", dependencies=[Depends(require_admin_key)])
def admin_whatsapp_status():
    configured = _whatsapp_configured()
    template_status = "UNKNOWN"
    template_error = None
    if configured and WHATSAPP_WABA_ID:
        try:
            url = f"https://graph.facebook.com/{WHATSAPP_GRAPH_VERSION}/{WHATSAPP_WABA_ID}/message_templates"
            with httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
                response = client.get(
                    url,
                    params={"name": WHATSAPP_TEMPLATE_NAME, "limit": 10},
                    headers=_whatsapp_headers(),
                )
            response.raise_for_status()
            rows = (response.json() or {}).get("data") or []
            match = next((x for x in rows if x.get("name") == WHATSAPP_TEMPLATE_NAME), None)
            template_status = str((match or {}).get("status") or "NOT_FOUND")
        except Exception as exc:
            template_status = "CHECK_FAILED"
            template_error = str(exc)[:240]
    elif not WHATSAPP_WABA_ID:
        template_status = "WABA_ID_MISSING"

    return {
        "configured": configured,
        "phone_number_id_configured": bool(WHATSAPP_PHONE_NUMBER_ID),
        "access_token_configured": bool(WHATSAPP_ACCESS_TOKEN),
        "waba_id_configured": bool(WHATSAPP_WABA_ID),
        "template_name": WHATSAPP_TEMPLATE_NAME,
        "template_language": WHATSAPP_TEMPLATE_LANGUAGE,
        "template_status": template_status,
        "template_error": template_error,
        "can_send": bool(configured and template_status in ("APPROVED", "ACTIVE")),
    }


@app.post("/admin/whatsapp/template/submit", dependencies=[Depends(require_admin_key)])
def admin_whatsapp_template_submit():
    if not WHATSAPP_ACCESS_TOKEN or not WHATSAPP_WABA_ID:
        raise HTTPException(
            status_code=503,
            detail="WHATSAPP_ACCESS_TOKEN and WHATSAPP_WABA_ID must be configured in Render.",
        )
    payload = {
        "name": WHATSAPP_TEMPLATE_NAME,
        "language": WHATSAPP_TEMPLATE_LANGUAGE,
        "category": "UTILITY",
        "components": [{
            "type": "BODY",
            "text": _whatsapp_template_body_text(),
            "example": {
                "body_text": [[
                    "TL", "Example Name", "1,000", "450", "45.0", "550", "22.0",
                    "₹12,000", "₹8,000", "₹3,000", "₹4,500", "₹27,500",
                    "Zero Sales Retailers: 3 | Retailer A, Retailer B, Retailer C"
                ]]
            },
        }],
    }
    url = f"https://graph.facebook.com/{WHATSAPP_GRAPH_VERSION}/{WHATSAPP_WABA_ID}/message_templates"
    try:
        with httpx.Client(timeout=httpx.Timeout(45.0, connect=10.0)) as client:
            response = client.post(url, json=payload, headers=_whatsapp_headers())
        data = response.json() if response.content else {}
        if response.status_code >= 400:
            detail = ((data or {}).get("error") or {}).get("message") or f"Meta API error {response.status_code}"
            raise HTTPException(status_code=502, detail=detail)
        return {
            "submitted": True,
            "template_name": WHATSAPP_TEMPLATE_NAME,
            "meta_response": data,
            "message": "Template submitted to Meta for review.",
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Template submission failed: {exc}") from exc


def _send_whatsapp_preview(preview: dict):
    if not _whatsapp_configured():
        raise HTTPException(
            status_code=503,
            detail="WhatsApp Cloud API credentials are not configured in Render.",
        )

    user_id = int(preview.get("user_id") or 0)
    number = _normalize_whatsapp_number(preview.get("whatsapp_number"))
    if number:
        whatsapp_mcp.require_recipient(number)
    if not number:
        raise HTTPException(status_code=400, detail="Recipient WhatsApp number is missing.")

    payload = {
        "messaging_product": "whatsapp",
        "to": number.lstrip("+"),
        "type": "template",
        "template": {
            "name": WHATSAPP_TEMPLATE_NAME,
            "language": {"code": WHATSAPP_TEMPLATE_LANGUAGE},
            "components": [{
                "type": "body",
                "parameters": [
                    {"type": "text", "text": str(value)}
                    for value in (preview.get("template_parameters") or [])
                ],
            }],
        },
    }
    url = f"https://graph.facebook.com/{WHATSAPP_GRAPH_VERSION}/{WHATSAPP_PHONE_NUMBER_ID}/messages"

    try:
        with httpx.Client(timeout=httpx.Timeout(45.0, connect=10.0)) as client:
            response = client.post(url, json=payload, headers=_whatsapp_headers())
        data = response.json() if response.content else {}
        if response.status_code >= 400:
            detail = ((data or {}).get("error") or {}).get("message") or f"Meta API error {response.status_code}"
            crud.create_whatsapp_notification_log(
                user_id,
                preview.get("message") or "",
                "FAILED",
                error_detail=detail,
            )
            raise HTTPException(status_code=502, detail=detail)

        messages = (data or {}).get("messages") or []
        message_id = messages[0].get("id") if messages else None
        log = crud.create_whatsapp_notification_log(
            user_id,
            preview.get("message") or "",
            "SUBMITTED",
            provider_message_id=message_id,
        )
        return {
            "sent": True,
            "status": "SUBMITTED",
            "provider_message_id": message_id,
            "recipient": preview.get("name"),
            "whatsapp_number": number,
            "log": log,
        }
    except HTTPException:
        raise
    except Exception as exc:
        detail = str(exc)[:400]
        crud.create_whatsapp_notification_log(
            user_id,
            preview.get("message") or "",
            "FAILED",
            error_detail=detail,
        )
        raise HTTPException(status_code=502, detail=f"WhatsApp send failed: {detail}") from exc


@app.post("/admin/whatsapp/send", dependencies=[Depends(require_admin_key)])
def admin_whatsapp_send(user_id: int = Query(..., ge=1)):
    preview = admin_whatsapp_preview(user_id)
    return _send_whatsapp_preview(preview)

def _next_broadcast_at(config: dict) -> str:
    now = datetime.now(IST)
    scheduled = now.replace(
        hour=int(config.get("send_hour") or 19),
        minute=int(config.get("send_minute") or 0),
        second=0,
        microsecond=0,
    )
    if scheduled <= now:
        scheduled += timedelta(days=1)
    return scheduled.isoformat()


def _execute_zone_tl_broadcast(run_id: int):
    recipients = crud.list_active_users_by_role("TL")
    total = len(recipients)
    submitted = 0
    skipped_no_number = 0
    skipped_no_data = 0
    failed = 0
    errors = []

    try:
        whatsapp_mcp.require_broadcast()
        status = admin_whatsapp_status()
        if not status.get("can_send"):
            detail = (
                f"WhatsApp broadcast blocked. Connection/template status: "
                f"{status.get('template_status') or 'UNKNOWN'}."
            )
            crud.finish_whatsapp_broadcast_run(
                run_id, "BLOCKED", total, 0, 0, 0, 0, detail
            )
            return

        for recipient in recipients:
            if not recipient.get("whatsapp_number"):
                skipped_no_number += 1
                continue
            try:
                preview = admin_whatsapp_preview(int(recipient["id"]))
                perf = preview.get("performance") or {}
                if int(perf.get("target") or 0) <= 0:
                    skipped_no_data += 1
                    continue
                _send_whatsapp_preview(preview)
                submitted += 1
            except Exception as exc:
                failed += 1
                if len(errors) < 10:
                    detail = getattr(exc, "detail", None) or str(exc)
                    errors.append(f"{recipient.get('name')}: {str(detail)[:160]}")

        final_status = "COMPLETED" if failed == 0 else "COMPLETED_WITH_ERRORS"
        detail = " | ".join(errors) if errors else None
        crud.finish_whatsapp_broadcast_run(
            run_id,
            final_status,
            total,
            submitted,
            skipped_no_number,
            skipped_no_data,
            failed,
            detail,
        )
    except Exception as exc:
        crud.finish_whatsapp_broadcast_run(
            run_id,
            "FAILED",
            total,
            submitted,
            skipped_no_number,
            skipped_no_data,
            failed + 1,
            str(exc)[:800],
        )


def _claim_zone_broadcast(trigger: str = "MANUAL") -> Optional[dict]:
    now = datetime.now(IST)
    if trigger == "SCHEDULED":
        run_key = f"scheduled:{now.date().isoformat()}:ZONE_A:TL"
    else:
        run_key = f"manual:{now.date().isoformat()}:ZONE_A:TL:{uuid.uuid4().hex}"
    return crud.claim_whatsapp_broadcast_run(
        run_key=run_key,
        run_date=now.date().isoformat(),
        scope_key="ZONE_A",
        audience="TL",
        trigger=trigger,
    )


def _hhmm(env: str, default: str) -> int:
    try:
        h, m = (os.getenv(env, default) or default).split(":")
        return int(h) * 60 + int(m)
    except Exception:
        h, m = default.split(":")
        return int(h) * 60 + int(m)


def _as_token_user(u: dict) -> dict:
    return {"sub": None, "name": u["name"], "role": u["role"], "tl": u.get("tl"), "ss": u.get("ss"), "rds": u.get("rds")}


def _job_target_update(day: str) -> None:
    """Evening: each person's MTD vs target, gap and need per day (the CEO gets the zone total)."""
    for u in engage.active_users(("TL", "SS", "RDS", "KAM", "CEO", "ADMIN", "VIEWER")):
        try:
            perf = performance_dashboard(_as_token_user(u))
            s = perf.get("summary") or {}
            if not s.get("target"):
                continue
            title = f"{s.get('sales', 0):,} / {s.get('target', 0):,} units · {s.get('achievement_pct', 0)}%"
            body = (f"Today {s.get('ftd_sales', 0)} sold. Gap {s.get('gap', 0):,}, need "
                    f"{int(-(-float(s.get('required_per_day') or 0) // 1))}/day for {perf.get('period', {}).get('days_remaining', '')} days.")
            engage.add_notification(u["id"], "target", title, body, "#/insights/Sales", dedupe_key=f"target:{day}")
        except Exception as exc:
            logging.getLogger("uvicorn.error").warning("target notification failed for %s: %s", u.get("name"), exc)


def _job_eod_reminder(day: str) -> None:
    """Remind TL/SS/RDS who still have low-sale retailers without an EOD remark."""
    for u in engage.active_users(("TL", "SS", "RDS")):
        try:
            data = eod_remark_retailers(_as_token_user(u))
            pending = [r for r in data.get("retailers") or [] if not r.get("remark")]
            if not pending:
                continue
            names = ", ".join(str(r.get("name") or "") for r in pending[:3])
            engage.add_notification(u["id"], "eod", f"{len(pending)} end-of-day remark{'s' if len(pending) != 1 else ''} to add",
                                    f"{names}{' and more' if len(pending) > 3 else ''}.", "#/eod", dedupe_key=f"eod:{day}")
        except Exception as exc:
            logging.getLogger("uvicorn.error").warning("EOD reminder failed for %s: %s", u.get("name"), exc)


def _job_stock_sales(day: str) -> None:
    """Morning: retailers high on stock / out of stock, and retailers that stopped selling."""
    stopped: set = set()
    try:
        headers = {"Content-Type": "application/json"}
        if VWORK_LIVE_API_KEY:
            headers["X-API-Key"] = VWORK_LIVE_API_KEY
        with httpx.Client(timeout=httpx.Timeout(600.0, connect=10.0)) as client:
            r = _vwork_request(client, "POST", f"{VWORK_LIVE_API_URL}/api/v1/insights", json={"store_codes": []}, headers=headers)
        r.raise_for_status()
        stopped = {str(c).upper() for c in (r.json().get("stopped_selling") or [])}
    except Exception as exc:
        logging.getLogger("uvicorn.error").warning("zone insights for alerts failed: %s", exc)
    for u in engage.active_users():
        try:
            perf = performance_dashboard(_as_token_user(u))
            rows = perf.get("retailers") or []
            high = [x for x in rows if x.get("status") == "High Stock" or (x.get("dos") or 0) > 45]
            oos = [x for x in rows if x.get("status") == "Out of Stock"]
            if high or oos:
                parts = []
                if high:
                    parts.append(f"{len(high)} high on stock")
                if oos:
                    parts.append(f"{len(oos)} out of stock on selling models")
                names = ", ".join(str(x.get("name")) for x in (oos + high)[:3])
                engage.add_notification(u["id"], "stock", "Stock alert: " + " · ".join(parts), names + ".",
                                        "#/insights/Stock", dedupe_key=f"stock:{day}")
            mine = [x for x in rows if str(x.get("code") or "").upper() in stopped]
            if mine:
                names = ", ".join(str(x.get("name")) for x in mine[:3])
                engage.add_notification(u["id"], "sales", f"{len(mine)} retailer{'s' if len(mine) != 1 else ''} stopped selling this week",
                                        f"{names}{' and more' if len(mine) > 3 else ''}. They sold the week before.",
                                        "#/retailers", dedupe_key=f"stopped:{day}")
        except Exception as exc:
            logging.getLogger("uvicorn.error").warning("stock/sales alert failed for %s: %s", u.get("name"), exc)


def _short_counter(name) -> str:
    return str(name or "").replace(" (Store)", "").replace(" (Retailer)", "").strip()


def _job_not_uploaded(day: str) -> None:
    """Midday: handsets V-Work counts as sold in the last 3 days at the user's counters that
    nobody uploaded yet, so TLs get the VBAs to upload them while the sale is fresh."""
    for u in engage.active_users(("TL", "SS", "RDS", "KAM", "CEO", "ADMIN", "VIEWER")):
        try:
            d = sales_not_uploaded(days=3, user=_as_token_user(u))
            n = int((d.get("summary") or {}).get("units") or 0)
            if not n:
                continue
            by_counter: dict = {}
            for dd in d.get("dates") or []:
                for r in dd.get("rows") or []:
                    name = _short_counter(r.get("store_name") or r.get("retailer_name"))
                    by_counter[name] = by_counter.get(name, 0) + int(r.get("units") or 0)
            top = sorted(by_counter.items(), key=lambda kv: -kv[1])[:3]
            names = ", ".join(f"{k} ({v})" for k, v in top)
            more = " and more" if len(by_counter) > 3 else ""
            engage.add_notification(
                u["id"], "notup", f"{n} sold handset{'s' if n != 1 else ''} not uploaded in V-Work",
                f"{names}{more}. Upload them so they count in system sales.", "#/notup", dedupe_key=f"notup:{day}")
        except Exception as exc:
            logging.getLogger("uvicorn.error").warning("not-uploaded alert failed for %s: %s", u.get("name"), exc)


NOTIFICATION_JOBS = (
    ("stock_sales", "NOTIFY_STOCK_TIME", "10:00", _job_stock_sales),
    ("notup", "NOTIFY_NOT_UPLOADED_TIME", "12:30", _job_not_uploaded),
    ("eod", "NOTIFY_EOD_TIME", "19:00", _job_eod_reminder),
    ("target", "NOTIFY_TARGET_TIME", "19:30", _job_target_update),
)


async def _notification_scheduler():
    """Runs each daily job once, at or after its time (IST)."""
    while True:
        try:
            now = datetime.now(IST)
            today = now.date().isoformat()
            minutes = now.hour * 60 + now.minute
            for kind, env, default, fn in NOTIFICATION_JOBS:
                start = _hhmm(env, default)
                # only within 3 hours of the slot, so a restart late at night doesn't send stale alerts
                if start <= minutes < start + 180 and engage.claim_run(kind, today):
                    await asyncio.to_thread(fn, today)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.getLogger("uvicorn.error").warning("notification scheduler error: %s", exc)
        await asyncio.sleep(60)


async def _whatsapp_broadcast_scheduler():
    while True:
        try:
            config = crud.get_whatsapp_broadcast_config()
            if config.get("enabled") and whatsapp_mcp.broadcasts_enabled():
                now = datetime.now(IST)
                scheduled_minutes = int(config.get("send_hour") or 19) * 60 + int(config.get("send_minute") or 0)
                now_minutes = now.hour * 60 + now.minute
                if now_minutes >= scheduled_minutes:
                    run = _claim_zone_broadcast("SCHEDULED")
                    if run:
                        await asyncio.to_thread(_execute_zone_tl_broadcast, int(run["id"]))
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(60)


@app.get("/admin/whatsapp/broadcast/config", dependencies=[Depends(require_admin_key)])
def admin_whatsapp_broadcast_config():
    config = crud.get_whatsapp_broadcast_config()
    runs = crud.list_whatsapp_broadcast_runs(limit=10)
    return {
        **config,
        "timezone": "Asia/Kolkata",
        "next_run": _next_broadcast_at(config) if config.get("enabled") else None,
        "last_run": runs[0] if runs else None,
        "recent_runs": runs,
    }


@app.patch("/admin/whatsapp/broadcast/config", dependencies=[Depends(require_admin_key)])
def admin_update_whatsapp_broadcast_config(payload: WhatsappBroadcastConfigUpdate):
    config = crud.update_whatsapp_broadcast_config(
        enabled=payload.enabled,
        send_hour=payload.send_hour,
        send_minute=payload.send_minute,
        audience=payload.audience,
    )
    return {
        **config,
        "timezone": "Asia/Kolkata",
        "next_run": _next_broadcast_at(config) if config.get("enabled") else None,
    }


@app.post("/admin/whatsapp/broadcast/send-now", dependencies=[Depends(require_admin_key)])
def admin_whatsapp_broadcast_send_now(background_tasks: BackgroundTasks):
    whatsapp_mcp.require_broadcast()
    run = _claim_zone_broadcast("MANUAL")
    if not run:
        raise HTTPException(status_code=409, detail="Unable to start broadcast run.")
    background_tasks.add_task(_execute_zone_tl_broadcast, int(run["id"]))
    return {
        "started": True,
        "run_id": run["id"],
        "status": run["status"],
        "message": "Zone A TL WhatsApp broadcast started.",
    }


@app.get("/admin/whatsapp/broadcast/runs/{run_id}", dependencies=[Depends(require_admin_key)])
def admin_whatsapp_broadcast_run(run_id: int):
    row = crud.get_whatsapp_broadcast_run(run_id)
    if not row:
        raise HTTPException(status_code=404, detail="Broadcast run not found.")
    return row


@app.get("/kam/management/users")
def kam_management_users(user: dict = Depends(get_current_user)):
    _require_kam(user)
    return crud.list_kam_area_users(str(user.get("name") or ""))


@app.patch("/kam/management/users/{user_id}/whatsapp")
def kam_management_update_whatsapp(
    user_id: int,
    payload: WhatsappNumberUpdate,
    user: dict = Depends(get_current_user),
):
    _require_kam(user)
    kam_name = str(user.get("name") or "")
    if not crud.kam_can_manage_user(kam_name, user_id):
        raise HTTPException(status_code=403, detail="This user is outside your KAM hierarchy.")
    number = _normalize_whatsapp_number(payload.whatsapp_number)
    result = crud.update_user_whatsapp_number(user_id, number)
    if not result:
        raise HTTPException(status_code=404, detail="User not found.")
    return result


@app.post("/kam/management/users/{user_id}/reset-password")
def kam_management_reset_password(
    user_id: int,
    user: dict = Depends(get_current_user),
):
    _require_kam(user)
    kam_name = str(user.get("name") or "")
    if not crud.kam_can_manage_user(kam_name, user_id):
        raise HTTPException(status_code=403, detail="This user is outside your KAM hierarchy.")
    result = crud.reset_user_password(user_id)
    if not result:
        raise HTTPException(status_code=404, detail="User not found.")
    return result


@app.post("/kam/management/users/{user_id}/activate")
def kam_management_activate_user(
    user_id: int,
    user: dict = Depends(get_current_user),
):
    _require_kam(user)
    kam_name = str(user.get("name") or "")
    if not crud.kam_can_manage_user(kam_name, user_id):
        raise HTTPException(status_code=403, detail="This user is outside your KAM hierarchy.")
    result = crud.set_user_status(user_id, True)
    if not result:
        raise HTTPException(status_code=404, detail="User not found.")
    return result


@app.post("/kam/management/users/{user_id}/deactivate")
def kam_management_deactivate_user(
    user_id: int,
    user: dict = Depends(get_current_user),
):
    _require_kam(user)
    kam_name = str(user.get("name") or "")
    if not crud.kam_can_manage_user(kam_name, user_id):
        raise HTTPException(status_code=403, detail="This user is outside your KAM hierarchy.")
    result = crud.set_user_status(user_id, False)
    if not result:
        raise HTTPException(status_code=404, detail="User not found.")
    return result


@app.get("/kam/whatsapp/recipients")
def kam_whatsapp_recipients(
    role: Optional[str] = Query(default=None, pattern="^(TL|SS)$"),
    user: dict = Depends(get_current_user),
):
    _require_kam(user)
    return crud.list_kam_whatsapp_recipients(str(user.get("name") or ""), role=role)


@app.get("/kam/whatsapp/preview")
def kam_whatsapp_preview(
    user_id: int = Query(..., ge=1),
    user: dict = Depends(get_current_user),
):
    _require_kam(user)
    kam_name = str(user.get("name") or "")
    if not crud.kam_can_message_user(kam_name, user_id):
        raise HTTPException(status_code=403, detail="This TL/SS is outside your KAM hierarchy.")
    return admin_whatsapp_preview(user_id)


@app.get("/kam/whatsapp/status")
def kam_whatsapp_status(user: dict = Depends(get_current_user)):
    _require_kam(user)
    return admin_whatsapp_status()


@app.post("/kam/whatsapp/send")
def kam_whatsapp_send(
    user_id: int = Query(..., ge=1),
    user: dict = Depends(get_current_user),
):
    _require_kam(user)
    kam_name = str(user.get("name") or "")
    if not crud.kam_can_message_user(kam_name, user_id):
        raise HTTPException(status_code=403, detail="This TL/SS is outside your KAM hierarchy.")
    return admin_whatsapp_send(user_id)


@app.post("/kam/whatsapp/send-all")
def kam_whatsapp_send_all(
    role: str = Query(default="ALL", pattern="^(ALL|TL|SS)$"),
    user: dict = Depends(get_current_user),
):
    _require_kam(user)
    whatsapp_mcp.require_broadcast()
    kam_name = str(user.get("name") or "")
    role_filter = None if role == "ALL" else role
    recipients = crud.list_kam_whatsapp_recipients(kam_name, role=role_filter)

    results = []
    sent = 0
    skipped = 0
    failed = 0
    for recipient in recipients:
        if not recipient.get("whatsapp_number"):
            skipped += 1
            results.append({
                "user_id": recipient.get("id"),
                "name": recipient.get("name"),
                "role": recipient.get("role"),
                "status": "SKIPPED_NO_NUMBER",
            })
            continue
        try:
            result = admin_whatsapp_send(int(recipient["id"]))
            sent += 1
            results.append({
                "user_id": recipient.get("id"),
                "name": recipient.get("name"),
                "role": recipient.get("role"),
                "status": result.get("status") or "SUBMITTED",
                "provider_message_id": result.get("provider_message_id"),
            })
        except HTTPException as exc:
            failed += 1
            results.append({
                "user_id": recipient.get("id"),
                "name": recipient.get("name"),
                "role": recipient.get("role"),
                "status": "FAILED",
                "detail": str(exc.detail),
            })

    return {
        "kam": kam_name,
        "role_filter": role,
        "total_recipients": len(recipients),
        "submitted": sent,
        "skipped_no_number": skipped,
        "failed": failed,
        "results": results,
    }


@app.post("/admin/whatsapp/log", dependencies=[Depends(require_admin_key)])
def admin_whatsapp_log(payload: WhatsappNotificationLogCreate):
    status = str(payload.status or "PREVIEWED").upper()
    if status not in ("PREVIEWED", "READY", "NOT_CONNECTED", "SUBMITTED", "FAILED"):
        raise HTTPException(status_code=400, detail="Unsupported notification status.")
    row = crud.create_whatsapp_notification_log(payload.user_id, payload.preview_text, status)
    if not row:
        raise HTTPException(status_code=404, detail="User not found.")
    return row


@app.get("/admin/whatsapp/logs", dependencies=[Depends(require_admin_key)])
def admin_whatsapp_logs(limit: int = Query(default=25, ge=1, le=100)):
    return crud.list_whatsapp_notification_logs(limit=limit)


@app.post("/admin/users/rds/create-missing-pins", dependencies=[Depends(require_admin_key)])
def admin_create_missing_rds_pins():
    rows = crud.create_missing_rds_pins()
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["RDS", "Username", "PIN"])
    for row in rows:
        # Prevent spreadsheet formulas in account labels.
        name = str(row["name"])
        username = str(row["username"])
        writer.writerow([("'" + name) if name.startswith(("=", "+", "-", "@")) else name,
                         ("'" + username) if username.startswith(("=", "+", "-", "@")) else username,
                         row["pin"]])
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="new-rds-pins.csv"',
                 "Cache-Control": "no-store",
                 "X-PINs-Created": str(len(rows))},
    )


@app.post("/admin/users/tl/create-aligned-pins", dependencies=[Depends(require_admin_key)])
def admin_create_aligned_tl_pins():
    rows = crud.create_missing_rds_pins("TL", ("Ajoy Gogoi", "Manash Borah", "Biru Subba", "Kamal Rai", "Longjam Rojit Singh"))
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["TL", "Username", "PIN"])
    for row in rows:
        # Prevent spreadsheet formulas in account labels.
        name = str(row["name"])
        username = str(row["username"])
        writer.writerow([("'" + name) if name.startswith(("=", "+", "-", "@")) else name,
                         ("'" + username) if username.startswith(("=", "+", "-", "@")) else username,
                         row["pin"]])
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="new-aligned-tl-pins.csv"',
                 "Cache-Control": "no-store",
                 "X-PINs-Created": str(len(rows))},
    )


@app.post(
    "/admin/users/{user_id}/reset-password",
    response_model=PasswordResetOut,
    dependencies=[Depends(require_admin_key)],
)
def admin_reset_password(user_id: int):
    result = crud.reset_user_password(user_id)

    if not result:
        raise HTTPException(
            status_code=404,
            detail="User not found.",
        )

    return result


@app.post(
    "/admin/users/{user_id}/activate",
    response_model=UserStatusOut,
    dependencies=[Depends(require_admin_key)],
)
def admin_activate_user(user_id: int):
    result = crud.set_user_status(
        user_id,
        True,
    )

    if not result:
        raise HTTPException(
            status_code=404,
            detail="User not found.",
        )

    return result


@app.post(
    "/admin/users/{user_id}/deactivate",
    response_model=UserStatusOut,
    dependencies=[Depends(require_admin_key)],
)
def admin_deactivate_user(user_id: int):
    result = crud.set_user_status(
        user_id,
        False,
    )

    if not result:
        raise HTTPException(
            status_code=404,
            detail="User not found.",
        )

    return result

@app.get("/stats", response_model=StatsOut)
def get_stats(user: dict = Depends(get_dashboard_user)):
    scope = _scope(user)
    return crud.get_stats(**scope)


@app.get("/coverage", response_model=List[CoverageRow])
def get_coverage(
    group_by: str = Query("tl", pattern="^(tl|ss|rds)$"),
    user: dict = Depends(get_dashboard_user)
):
    role = user.get("role")

    if role in ("TL", "SS", "RDS"):
        group_by = role.lower()

    scope = _scope(user)
    rows = crud.get_coverage(group_by, kam=scope.get("kam"))

    if role in ("TL", "SS", "RDS"):
        name = canonical_name(user.get("name"))
        rows = [r for r in rows if r["name"] == name]

    return rows


@app.get("/performance-trends")
def performance_trends(user: dict = Depends(get_dashboard_user)):
    """Scoped daily sales and model stock/DOS for the logged-in hierarchy."""
    today = date.today()
    scope = _scope(user)
    month = today.strftime("%Y-%m")
    scope_rows = crud.get_performance_scope_rows(
        month,
        tl=scope.get("tl"),
        ss=scope.get("ss"),
        rds=scope.get("rds"),
        kam=scope.get("kam"),
    )
    codes = [str(r.get("code") or "").strip().upper() for r in scope_rows if r.get("code")]

    headers = {"Content-Type": "application/json"}
    if VWORK_LIVE_API_KEY:
        headers["X-API-Key"] = VWORK_LIVE_API_KEY
    payload = {
        "store_codes": alignment.store_codes(codes, scope),
        "start_date": today.replace(day=1).isoformat(),
        "end_date": today.isoformat(),
        "inventory_date": today.isoformat(),
    }

    try:
        with httpx.Client(timeout=httpx.Timeout(300.0, connect=10.0)) as client:
            response = _vwork_request(
                client,
                "POST",
                f"{VWORK_LIVE_API_URL}/api/v1/dashboard/sales-trends",
                params=scope,
                json=payload,
                headers=headers,
            )
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Performance trend data unavailable: {exc}") from exc

    return {
        **data,
        "user": {
            "name": user.get("name", "Manager"),
            "role": user.get("role", "MANAGER"),
        },
        "retailer_count": len(codes),
        "model_targets_loaded": False,
        "model_target_note": "Model-level target source is not connected yet; actual sales, stock and DOS are live.",
    }


_range_cache: dict = {}
_range_lock = __import__("threading").Lock()


@app.get("/sales/by-date")
def sales_by_date(
    start: str = Query(alias="from"),
    end: str = Query(alias="to"),
    kam: Optional[str] = Query(default=None, max_length=80),
    ss: Optional[str] = Query(default=None, max_length=80),
    tl: Optional[str] = Query(default=None, max_length=80),
    rds: Optional[str] = Query(default=None, max_length=80),
    user: dict = Depends(get_dashboard_user),
):
    """Sell-out for a past date range in the user's area (or the zone view).
    kam / ss / tl / rds narrow it to one person; they can never widen the user's own area."""
    try:
        d1, d2 = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD.")
    narrow = {k: canonical_name(v) for k, v in (("kam", kam), ("ss", ss), ("tl", tl), ("rds", rds)) if v and v.strip()}
    scope = {**narrow, **_scope(user)}   # the user's own scope always wins
    key = (tuple(sorted(scope.items())), d1.isoformat(), d2.isoformat())
    now = time.monotonic()
    with _range_lock:
        hit = _range_cache.get(key)
        if hit and now - hit[0] < 300:
            return hit[1]
        for k in [k for k, v in _range_cache.items() if now - v[0] >= 300]:
            _range_cache.pop(k, None)
    headers = {"X-API-Key": VWORK_LIVE_API_KEY} if VWORK_LIVE_API_KEY else {}
    try:
        with httpx.Client(timeout=httpx.Timeout(300.0, connect=10.0)) as client:
            response = _vwork_request(client, "GET", f"{VWORK_LIVE_API_URL}/api/v1/sales/by-date",
                                      params={**scope, "startDate": d1.isoformat(), "endDate": d2.isoformat()},
                                      headers=headers)
        if response.status_code == 400:
            raise HTTPException(status_code=400, detail=(response.json() or {}).get("detail") or "Invalid dates.")
        response.raise_for_status()
        data = response.json()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Sales for these dates are unavailable: {exc}") from exc
    result = {**data, "user": {"name": user.get("name"), "role": user.get("role")}, "filter": narrow}
    with _range_lock:
        _range_cache[key] = (time.monotonic(), result)
    return result


# ---- Stock finder: non-moving stock in the user's territory, for sale-return calls ----
FINDER_ROLES = {"TL", "SS", "KAM", "CEO", "ADMIN", "VIEWER", "MANAGER"}
_finder_cache: dict = {}
_finder_lock = __import__("threading").Lock()


@app.get("/stock/finder")
def stock_finder(
    model: Optional[str] = Query(default=None),
    days: int = Query(default=30),
    user: dict = Depends(get_dashboard_user),
):
    """Stock at each counter in the user's area against its recent sales of the same variant."""
    if str(user.get("role") or "").upper() not in FINDER_ROLES:
        raise HTTPException(status_code=403, detail="The stock finder is for TL, SS, KAM and zone roles.")
    scope = _scope(user)
    key = (tuple(sorted(scope.items())), (model or "").strip().lower(), days)
    now = time.monotonic()
    with _finder_lock:
        hit = _finder_cache.get(key)
        if hit and now - hit[0] < 300:
            return hit[1]
        for k in [k for k, v in _finder_cache.items() if now - v[0] >= 300]:
            _finder_cache.pop(k, None)
    params = {**scope, "days": days}
    if model:
        params["model"] = model.strip()
    headers = {"X-API-Key": VWORK_LIVE_API_KEY} if VWORK_LIVE_API_KEY else {}
    try:
        with httpx.Client(timeout=httpx.Timeout(300.0, connect=10.0)) as client:
            response = _vwork_request(client, "GET", f"{VWORK_LIVE_API_URL}/api/v1/stock/finder", params=params, headers=headers)
        if response.status_code == 400:
            raise HTTPException(status_code=400, detail=(response.json() or {}).get("detail") or "Invalid request.")
        response.raise_for_status()
        data = response.json()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Stock is unavailable right now: {exc}") from exc
    result = {**data, "user": {"name": user.get("name"), "role": user.get("role")}}
    with _finder_lock:
        _finder_cache[key] = (time.monotonic(), result)
    return result


_notup_cache: dict = {}
_notup_lock = __import__("threading").Lock()
NOTUP_ROLES = {"TL", "SS", "RDS", "KAM", "CEO", "ADMIN", "VIEWER", "MANAGER"}


@app.get("/sales/not-uploaded")
def sales_not_uploaded(
    days: int = Query(default=7, ge=1, le=31),
    user: dict = Depends(get_dashboard_user),
):
    """Handsets V-Work counts as sold (Backstage sales) at the user's counters that nobody has
    uploaded as a sale yet, day by day, so the team can upload them."""
    if str(user.get("role") or "").upper() not in NOTUP_ROLES:
        raise HTTPException(status_code=403, detail="This list is for TL, SS, RDS, KAM and zone roles.")
    scope = _scope(user)
    key = (tuple(sorted(scope.items())), days)
    now = time.monotonic()
    with _notup_lock:
        hit = _notup_cache.get(key)
        if hit and now - hit[0] < 300:
            return hit[1]
        for k in [k for k, v in _notup_cache.items() if now - v[0] >= 300]:
            _notup_cache.pop(k, None)
    headers = {"X-API-Key": VWORK_LIVE_API_KEY} if VWORK_LIVE_API_KEY else {}
    try:
        with httpx.Client(timeout=httpx.Timeout(180.0, connect=10.0)) as client:
            response = _vwork_request(client, "GET", f"{VWORK_LIVE_API_URL}/api/v1/sales/not-uploaded",
                                      params={**scope, "days": days}, headers=headers)
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"V-Work backstage sales are unavailable right now: {exc}") from exc
    result = {**data, "user": {"name": user.get("name"), "role": user.get("role")}}
    with _notup_lock:
        _notup_cache[key] = (time.monotonic(), result)
    return result



_tieup_cache: dict = {}
_tieup_lock = __import__("threading").Lock()


def _tieup_sales() -> dict:
    """Zone-wide tie-up sales from vwork-live-api, shared by every user for 10 minutes."""
    now = time.monotonic()
    with _tieup_lock:
        hit = _tieup_cache.get("zone")
        if hit and now - hit[0] < 600:
            return hit[1]
    headers = {"X-API-Key": VWORK_LIVE_API_KEY} if VWORK_LIVE_API_KEY else {}
    with httpx.Client(timeout=httpx.Timeout(240.0, connect=10.0)) as client:
        response = _vwork_request(client, "GET", f"{VWORK_LIVE_API_URL}/api/v1/schemes/tieup-sales", headers=headers)
    response.raise_for_status()
    data = response.json()
    with _tieup_lock:
        _tieup_cache["zone"] = (time.monotonic(), data)
    return data


@app.get("/schemes/tieup")
def tieup_scheme(user: dict = Depends(get_dashboard_user)):
    """3 Months Tie-up Scheme (Sep-Nov 2026): target vs achievement and approximate payout per retailer,
    for the retailers in the user's area. November is projected to 30 Nov until the month closes."""
    if str(user.get("role") or "").upper() not in NOTUP_ROLES:
        raise HTTPException(status_code=403, detail="The tie-up scheme view is for TL, SS, RDS, KAM and zone roles.")
    try:
        sales = _tieup_sales()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"V-Work sales for the tie-up scheme are unavailable right now: {exc}") from exc
    rows = tieup.compute(sales)
    codes = _scoped_retailer_codes(user)
    if codes is not None:
        allowed = set(codes)
        rows = [r for r in rows if r["code"] in allowed]
    people = {str(r.get("code") or "").upper(): r for r in crud.list_retailers()} if rows else {}
    for r in rows:
        p = people.get(r["code"]) or {}
        r.update({"tl": p.get("tl"), "ss": p.get("ss"), "kam": p.get("kam")})
    order = {"eligible": 0, "within": 1, "check": 2, "not": 3}
    rows.sort(key=lambda r: (order.get(r["status"], 9), -r["payout"], -r["pct"]))
    nov = next((m for m in sales.get("months") or [] if m.get("month") == "2026-11"), {})
    return {
        "scheme": tieup.scheme()["name"], "start": tieup.scheme()["start"], "end": tieup.scheme()["end"],
        "months": sales.get("months"), "sales_as_of": sales.get("as_of"),
        "projected": (nov.get("days_counted") or 0) < (nov.get("days_in_month") or 30),
        "policy": {"growth": tieup.GROWTH, "payout_1": tieup.PAYOUT_1, "payout_2": tieup.PAYOUT_2,
                   "t_series_cap": tieup.T_SERIES_CAP, "activation": tieup.ACTIVATION_NEEDED},
        "summary": tieup.summary(rows), "retailers": rows,
        "user": {"name": user.get("name"), "role": user.get("role")},
    }



X500_TARGETS = __import__("json").loads((Path(__file__).with_name("x500_targets.json")).read_text())
X500_MODELS = ["X500 Pro Max", "X500 Pro", "X500"]
_x500_cache: dict = {}
_x500_lock = __import__("threading").Lock()


def _x500_live() -> dict:
    """Zone-wide X500 pre-bookings and demo units from vwork-live-api, shared for 3 minutes."""
    with _x500_lock:
        hit = _x500_cache.get("zone")
        if hit and time.monotonic() - hit[0] < 180:
            return hit[1]
    headers = {"X-API-Key": VWORK_LIVE_API_KEY} if VWORK_LIVE_API_KEY else {}
    with httpx.Client(timeout=httpx.Timeout(180.0, connect=10.0)) as client:
        response = _vwork_request(client, "GET", f"{VWORK_LIVE_API_URL}/api/v1/x500/prebooking", headers=headers)
    response.raise_for_status()
    data = response.json()
    with _x500_lock:
        _x500_cache["zone"] = (time.monotonic(), data)
    return data


@app.get("/x500/prebooking")
def x500_prebooking(user: dict = Depends(get_dashboard_user)):
    """X500 series pre-booking vs TL target, X500 demo activation, and which demo stores have pre-booked,
    for the user's area. Pre-bookings and demos come live from V-Work."""
    if str(user.get("role") or "").upper() not in NOTUP_ROLES:
        raise HTTPException(status_code=403, detail="The X500 pre-booking view is for TL, SS, RDS, KAM and zone roles.")
    try:
        live = _x500_live()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"V-Work pre-booking data is unavailable right now: {exc}") from exc
    codes = _scoped_retailer_codes(user)
    allowed = None if codes is None else set(codes)
    pre = [p for p in live.get("prebookings") or [] if allowed is None or str(p.get("retailer_code") or "").upper() in allowed]
    demos = [d for d in live.get("demos") or [] if allowed is None or str(d.get("retailer_code") or "").upper() in allowed]

    def zero():
        return {m: 0 for m in X500_MODELS}
    retailers = {}
    def ret(code, src):
        return retailers.setdefault(code, {"code": code, "name": src.get("retailer_name"), "tl": src.get("tl"), "kam": src.get("kam"),
                                           "rds": src.get("rds"), "booked": zero(), "cancelled": 0, "converted": 0, "stores": [],
                                           "last_booking": None, "demos": [], "sold": zero(), "sold_value": 0})
    tl_booked = {}
    for p in pre:
        r = ret(str(p.get("retailer_code") or "").upper(), p)
        r["stores"].append(p.get("store_name"))
        r["last_booking"] = max(r["last_booking"] or "", p.get("last_booking") or "") or None
        tb = tl_booked.setdefault(p.get("tl") or "-", zero())
        for m, c in (p.get("models") or {}).items():
            if m in r["booked"]:
                r["booked"][m] += c.get("booked", 0)
                tb[m] += c.get("booked", 0)
            r["cancelled"] += c.get("cancelled", 0)
            r["converted"] += c.get("converted", 0)
    for d in demos:
        r = ret(str(d.get("retailer_code") or "").upper(), d)
        r["demos"].append({k: d.get(k) for k in ("model", "colour", "delivered", "activated", "not_activated", "store_name")})
    sold_rows = [x for x in live.get("sales") or [] if allowed is None or str(x.get("retailer_code") or "").upper() in allowed]
    tl_of = {str(x.get("code") or "").upper(): x.get("tl") for x in crud.list_retailers()} if sold_rows else {}
    tl_sold = {}
    for x in sold_rows:
        code = str(x.get("retailer_code") or "").upper()
        r = ret(code, x)
        r["sold_value"] += x.get("value") or 0
        ts = tl_sold.setdefault(x.get("tl") or tl_of.get(code) or "-", zero())
        for m, u in (x.get("models") or {}).items():
            if m in r["sold"]:
                r["sold"][m] += u
                ts[m] += u
    for r in retailers.values():
        r["sold_total"] = sum(r["sold"].values())
        r["booked_total"] = sum(r["booked"].values())
        r["has_demo"] = bool(r["demos"])
        r["demo_units"] = sum(x["delivered"] for x in r["demos"])
        r["demo_pending"] = sum(x["not_activated"] for x in r["demos"])
        r["stores"] = sorted({s for s in r["stores"] if s})
    if codes is None:
        visible = None
    else:
        visible = {str(x.get("tl") or "") for x in crud.list_retailers() if str(x.get("code") or "").upper() in allowed}
        visible |= {str(r.get("tl") or "") for r in retailers.values()}
    tls = []
    for t in X500_TARGETS["tls"]:
        if visible is not None and t["tl"] not in visible:
            continue
        booked = tl_booked.get(t["tl"], zero())
        target = sum(t["prebooking"].values())
        sold = tl_sold.get(t["tl"], zero())
        st = sum(t["super_month"].values())
        tls.append({"tl": t["tl"], "kam": t["kam"], "target": t["prebooking"], "target_total": round(target, 1),
                    "booked": booked, "booked_total": sum(booked.values()),
                    "pct": round(sum(booked.values()) / target, 4) if target else None,
                    "sale_target": t["super_month"], "sale_target_total": round(st, 1), "sold": sold, "sold_total": sum(sold.values()),
                    "sale_pct": round(sum(sold.values()) / st, 4) if st else None})
    rows = sorted(retailers.values(), key=lambda r: (not r["has_demo"], r["booked_total"] > 0 if r["has_demo"] else False, -r["booked_total"], r["name"] or ""))
    booked_all = {m: sum(r["booked"][m] for r in retailers.values()) for m in X500_MODELS}
    target_all = {m: round(sum(t["target"][m] for t in tls), 1) for m in X500_MODELS}
    demo_rows = [r for r in rows if r["has_demo"]]
    sold_all = {m: sum(r["sold"][m] for r in retailers.values()) for m in X500_MODELS}
    sale_target_all = {m: round(sum(t["sale_target"][m] for t in tls), 1) for m in X500_MODELS}
    return {
        "since": live.get("since"), "as_of": live.get("as_of"), "daily": live.get("daily"),
        "sale_since": live.get("sale_since"), "sales_daily": live.get("sales_daily") or {},
        "sales": {"sold": sold_all, "sold_total": sum(sold_all.values()), "value": sum(r["sold_value"] for r in retailers.values()),
                  "target": sale_target_all, "target_total": round(sum(sale_target_all.values()), 1),
                  "retailers": sum(r["sold_total"] > 0 for r in retailers.values()),
                  "demo_no_sale": sum(r["sold_total"] == 0 for r in demo_rows)},
        "summary": {"booked": booked_all, "booked_total": sum(booked_all.values()), "target": target_all,
                    "target_total": round(sum(target_all.values()), 1),
                    "cancelled": sum(r["cancelled"] for r in retailers.values()),
                    "converted": sum(r["converted"] for r in retailers.values()),
                    "booking_retailers": sum(r["booked_total"] > 0 for r in retailers.values()),
                    "demo_retailers": len(demo_rows), "demo_no_booking": sum(r["booked_total"] == 0 for r in demo_rows),
                    "demo_units": sum(r["demo_units"] for r in demo_rows), "demo_pending": sum(r["demo_pending"] for r in demo_rows)},
        "tls": sorted(tls, key=lambda t: (t["kam"] or "", -(t["pct"] or 0))),
        "retailers": rows,
        "unmatched_stores": live.get("unmatched_stores") if codes is None else [],
        "user": {"name": user.get("name"), "role": user.get("role")},
    }


_focus_cache: dict = {}
_focus_lock = __import__("threading").Lock()


def _focus_live(scope: dict, variants: list) -> dict:
    key = (tuple(sorted(scope.items())), tuple(variants))
    now = time.monotonic()
    with _focus_lock:
        hit = _focus_cache.get(key)
        if hit and now - hit[0] < 300:
            return hit[1]
        for k in [k for k, v in _focus_cache.items() if now - v[0] >= 300]:
            _focus_cache.pop(k, None)
    headers = {"X-API-Key": VWORK_LIVE_API_KEY} if VWORK_LIVE_API_KEY else {}
    try:
        with httpx.Client(timeout=httpx.Timeout(300.0, connect=10.0)) as client:
            response = _vwork_request(client, "GET", f"{VWORK_LIVE_API_URL}/api/v1/focus-variants",
                                      params={**scope, "variants": ",".join(variants)}, headers=headers)
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Focus model sales are unavailable right now: {exc}") from exc
    with _focus_lock:
        _focus_cache[key] = (time.monotonic(), data)
    return data


@app.get("/focus-models")
def focus_models_view(variant: Optional[str] = Query(default=None), user: dict = Depends(get_dashboard_user)):
    """Focus-model target vs achievement for the user's area; with `variant`, the counters not
    moving it and the VBAs with nothing sold this month or today."""
    today = (datetime.utcnow() + timedelta(hours=5, minutes=30)).date()   # India time
    targets = focus_models.load_targets(today.strftime("%Y-%m"))
    if not targets:
        return {"available": False, "message": "Focus model targets for this month are not loaded yet."}
    scope = _scope(user)
    live = _focus_live(scope, targets["models"])
    out = {"available": True, "source": targets.get("source"),
           **focus_models.summary(targets, live, user.get("role"), user.get("name"), scope, today)}
    if variant:
        if variant not in targets["models"]:
            raise HTTPException(status_code=404, detail="Not a focus model this month.")
        out["detail"] = focus_models.detail(targets, live, variant, scope)
    return out


_PERF_CACHE_TTL_SECONDS = int(os.getenv("PERF_CACHE_TTL_SECONDS", "120"))
_perf_cache: dict = {}
_perf_cache_lock = __import__("threading").Lock()


def _clear_perf_cache() -> None:
    with _perf_cache_lock:
        _perf_cache.clear()


_INSIGHTS_TTL_SECONDS = int(os.getenv("INSIGHTS_CACHE_TTL_SECONDS", "180"))
_insights_cache: dict = {}
_insights_lock = __import__("threading").Lock()


@app.get("/insights")
def insights(user: dict = Depends(get_dashboard_user)):
    """Sales, model, stock and highlight insights for the user's own area."""
    today = date.today()
    scope = _scope(user)
    key = (str(user.get("role") or ""), str(user.get("name") or ""), today.isoformat())
    now = time.monotonic()
    with _insights_lock:
        hit = _insights_cache.get(key)
        if hit and now - hit[0] < _INSIGHTS_TTL_SECONDS:
            return hit[1]
        for k in [k for k, v in _insights_cache.items() if now - v[0] >= _INSIGHTS_TTL_SECONDS]:
            _insights_cache.pop(k, None)

    month = today.strftime("%Y-%m")
    scope_rows = crud.get_performance_scope_rows(
        month, tl=scope.get("tl"), ss=scope.get("ss"), rds=scope.get("rds"), kam=scope.get("kam"),
    )
    codes = [str(r.get("code") or "").strip().upper() for r in scope_rows if r.get("code")]
    headers = {"Content-Type": "application/json"}
    if VWORK_LIVE_API_KEY:
        headers["X-API-Key"] = VWORK_LIVE_API_KEY
    payload = {"store_codes": alignment.store_codes(codes, scope) if scope else []}
    try:
        with httpx.Client(timeout=httpx.Timeout(300.0, connect=10.0)) as client:
            response = _vwork_request(client, "POST", f"{VWORK_LIVE_API_URL}/api/v1/insights",
                                      params=scope, json=payload, headers=headers)
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Insights unavailable: {exc}") from exc

    result = {**data, "user": {"name": user.get("name", "Manager"), "role": user.get("role", "MANAGER")},
              "retailers_in_scope": len(codes)}
    with _insights_lock:
        _insights_cache[key] = (time.monotonic(), result)
    return result


@app.get("/competition/trend")
def competition_trend(months: int = Query(default=3, ge=1, le=12), user: dict = Depends(get_dashboard_user)):
    """Competitor units per brand and per retailer for recent months (latest entry per month)."""
    codes = _scoped_retailer_codes(user)
    first = datetime.now(ZoneInfo("Asia/Kolkata")).date().replace(day=1)
    out = []
    for k in range(months):
        y, m = first.year, first.month - k
        while m <= 0:
            m += 12
            y -= 1
        ym = f"{y:04d}-{m:02d}"
        rows = crud.latest_competition(ym, codes)
        brands = {b: 0 for b in COMPETITOR_BRANDS}
        retailers: dict = {}
        for r in rows:
            if r.get("mtd_units") is None or r["brand"] not in brands:
                continue
            brands[r["brand"]] += int(r["mtd_units"])
            retailers.setdefault(r["retailer_code"], {})[r["brand"]] = int(r["mtd_units"])
        out.append({"month": ym, "brands": brands, "retailers": retailers, "retailers_reporting": len(retailers)})
    return {"brands": COMPETITOR_BRANDS, "months": list(reversed(out))}


@app.get("/performance-dashboard")
def performance_dashboard(user: dict = Depends(get_dashboard_user)):
    """Cached per user for a short time; the home screen, EOD remarks and
    reports all reuse it instead of each rebuilding it from V-Work."""
    key = (str(user.get("role") or ""), str(user.get("name") or ""), date.today().isoformat(), str(sorted((user.get("_scope") or {}).items())))
    now = time.monotonic()
    with _perf_cache_lock:
        hit = _perf_cache.get(key)
        if hit and now - hit[0] < _PERF_CACHE_TTL_SECONDS:
            return hit[1]
        # Drop stale entries so the cache can't grow without bound.
        for k in [k for k, v in _perf_cache.items() if now - v[0] >= _PERF_CACHE_TTL_SECONDS]:
            _perf_cache.pop(k, None)
    result = _build_performance_dashboard(user)
    with _perf_cache_lock:
        _perf_cache[key] = (time.monotonic(), result)
    return result


def _build_performance_dashboard(user: dict):
    """Hierarchy-aware retailer performance for TL, SS, RDS, KAM and management."""
    today = date.today()
    month = today.strftime("%Y-%m")
    scope = _scope(user)
    rows = crud.get_performance_scope_rows(
        month,
        tl=scope.get("tl"),
        ss=scope.get("ss"),
        rds=scope.get("rds"),
        kam=scope.get("kam"),
    )

    params = {
        **scope,
        "startDate": today.replace(day=1).isoformat(),
        "endDate": today.isoformat(),
        "inventoryDate": today.isoformat(),
        "pageSize": 500,
        "maxPages": 100,
        **scope,
    }
    headers = {}
    if VWORK_LIVE_API_KEY:
        headers["X-API-Key"] = VWORK_LIVE_API_KEY

    try:
        with httpx.Client(timeout=httpx.Timeout(240.0, connect=10.0)) as client:
            response = _vwork_request(
                client,
                "GET",
                f"{VWORK_LIVE_API_URL}/api/v1/retailers/priority-data",
                params=params,
                headers=headers,
            )
            try:
                scheme_response = _vwork_request(
                    client,
                    "GET",
                    f"{VWORK_LIVE_API_URL}/api/v1/schemes/november-sales",
                    params=scope,
                    headers=headers,
                )
            except Exception as exc:
                scheme_response = exc
        response.raise_for_status()
        live_payload = response.json() or {}
        live_rows = live_payload.get("retailers") or []
        store_sales = live_payload.get("store_sales") or []
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Live performance data unavailable: {exc}") from exc
    # Schemes are a convenience: if their sales can't be fetched the dashboard still loads.
    try:
        if isinstance(scheme_response, Exception):
            raise scheme_response
        scheme_response.raise_for_status()
        scheme_rows = (scheme_response.json() or {}).get("retailers") or []
        schemes_ok = True
    except Exception as exc:
        logging.getLogger("uvicorn.error").warning("November scheme sales unavailable: %s", exc)
        scheme_rows, schemes_ok = [], False

    live_by_code = {
        str(x.get("retailer_code") or "").strip().upper(): x
        for x in live_rows if x.get("retailer_code")
    }
    # Chain stores (Reliance/JMD, Croma...) are listed per store: use V-Work's store-level totals.
    sales_days = max((today - today.replace(day=1)).days + 1, 1)
    for st_row in store_sales:
        sc = str(st_row.get("store_code") or "").strip().upper()
        if not sc or not alignment.is_chain_store(sc):
            continue
        mtd = int(st_row.get("sales") or 0)
        stock_units = int(st_row.get("stock") or 0)
        avg = round(mtd / sales_days, 2)
        live_by_code[sc] = {
            "mtd_sales": mtd,
            "mtd_sales_value": float(st_row.get("sales_value") or 0),
            "mtd_asp": float(st_row.get("asp") or 0),
            "ftd_sales": int(st_row.get("ftd_sales") or 0),
            "ftd_sales_value": float(st_row.get("ftd_sales_value") or 0),
            "ftd_asp": float(st_row.get("ftd_asp") or 0),
            # V-Work reports Good Phone stock per store for chains; no rows means none held.
            "stock_matched": True,
            "good_phone_stock": stock_units,
            "stock_match_basis": "store_code",
            "avg_daily_sales": avg,
            "dos": round(stock_units / avg, 1) if avg > 0 else None,
        }
    for row in rows:
        code = str(row.get("code") or "").strip().upper()
        if alignment.is_chain_store(code) and code not in live_by_code:
            live_by_code[code] = {"stock_matched": True, "good_phone_stock": 0, "stock_match_basis": "store_code"}

    scheme_by_code = {
        str(x.get("retailer_code") or "").strip().upper(): x
        for x in scheme_rows if x.get("retailer_code")
    }

    month_days = calendar.monthrange(today.year, today.month)[1]
    days_remaining = max(month_days - today.day + 1, 1)
    # Schemes are worked out per retailer (dealer code). A chain retailer's stores are listed one by
    # one, so each store shows its retailer's figure, counted once in totals (on its first store).
    chain_of, chain_target, chain_first = {}, {}, {}
    for row in rows:
        unit = str(row.get("code") or "").strip().upper()
        st = alignment.stores.get(unit)
        if st and alignment.is_chain_store(unit):
            rc = str(st["retailer_code"]).strip().upper()
            chain_of[unit] = rc
            chain_target[rc] = chain_target.get(rc, 0) + int(row.get("target_value") or 0)
            chain_first.setdefault(rc, unit)
            chain_first[rc] = min(chain_first[rc], unit)

    retailer_rows = []
    for row in rows:
        code = str(row.get("code") or "").strip().upper()
        live = live_by_code.get(code)
        sales = int((live or {}).get("mtd_sales") or 0)
        sales_value = float((live or {}).get("mtd_sales_value") or 0)
        sales_asp = float((live or {}).get("mtd_asp") or (sales_value / sales if sales > 0 else 0))
        ftd_sales = int((live or {}).get("ftd_sales") or 0)
        ftd_sales_value = float((live or {}).get("ftd_sales_value") or 0)
        ftd_asp = float((live or {}).get("ftd_asp") or (ftd_sales_value / ftd_sales if ftd_sales > 0 else 0))
        stock_matched = bool(live and live.get("stock_matched"))
        stock = int(live.get("good_phone_stock") or 0) if stock_matched else None
        avg_daily = float((live or {}).get("avg_daily_sales") or 0)
        dos = live.get("dos") if stock_matched else None
        target = int(row.get("target_volume") or 0)
        parent = chain_of.get(code)
        if schemes_ok and parent:
            nov = schemes_nov.for_retailer(row.get("club"), chain_target.get(parent), scheme_by_code.get(parent, {}), today)
            nov["shared"] = {"retailer_code": parent, "retailer_name": (alignment.retailers.get(parent) or [{}])[0].get("retailer_name"),
                             "stores": len(alignment.retailers.get(parent) or []), "counted_here": chain_first.get(parent) == code}
        else:
            nov = schemes_nov.for_retailer(row.get("club"), row.get("target_value"), scheme_by_code.get(code, {}), today) if schemes_ok else None
        # Totals take a chain retailer's payout once (on its first store); every store still shows it.
        counted = nov if not (nov and nov.get("shared") and not nov["shared"]["counted_here"]) else {}
        nb, nf, nbs = (counted or {}).get("booster") or {}, (counted or {}).get("focus") or {}, (counted or {}).get("back_support") or {}
        gap = max(target - sales, 0)
        ach = round((sales / target) * 100, 1) if target > 0 else 0
        req = round(gap / days_remaining, 1) if target > 0 else 0
        last_visit = row.get("last_visit")
        days_since = None
        if last_visit:
            try:
                days_since = (today - date.fromisoformat(str(last_visit)[:10])).days
            except Exception:
                pass

        if not stock_matched:
            status = "Stock Unmatched"
        elif target > 0 and ach < 50:
            status = "Behind"
        elif isinstance(dos, (int, float)) and dos > 45:
            status = "High Stock"
        elif sales > 0 and stock == 0:
            status = "Out of Stock"
        elif sales == 0:
            status = "No Sales"
        else:
            status = "On Track"

        retailer_rows.append({
            "code": code,
            "name": row.get("name"),
            "assignments": row.get("assignments", []),
            "tl": row.get("tl"),
            "ss": row.get("ss"),
            "rds": row.get("rds"),
            "kam": row.get("kam"),
            "zone": row.get("zone"),
            "club": row.get("club"),
            "town_name": row.get("town_name"),
            "district_name": row.get("district_name"),
            "target": target,
            "sales": sales,
            "sales_value": round(sales_value, 2),
            "asp": round(sales_asp, 2),
            "ftd_sales": ftd_sales,
            "ftd_sales_value": round(ftd_sales_value, 2),
            "ftd_asp": round(ftd_asp, 2),
            "achievement_pct": ach,
            "gap": gap,
            "required_per_day": req,
            "stock": stock,
            "stock_matched": stock_matched,
            "stock_match_basis": (live or {}).get("stock_match_basis") or "retailer_code",
            "avg_daily_sales": avg_daily,
            "dos": dos,
            "last_visit": last_visit,
            "days_since_visit": days_since,
            "visit_count": int(row.get("visit_count") or 0),
            "status": status,
            # November 2026: "scheme_*" is the Booster (PO / NPO) scheme.
            "scheme_type": {"PO": "Club / PO", "NPO": "NPO / Non-Club"}.get(((nov or {}).get("booster") or {}).get("type"), "Unclassified"),
            "scheme_slab": nb.get("slab"),
            "scheme_eligible_units": nb.get("units"),
            "scheme_payout": nb.get("payout"),
            "scheme_unknown_price_units": nb.get("unknown_price_units"),
            "scheme_segments": nb.get("segments"),
            "focus_scheme_units": nf.get("units"),
            "focus_scheme_payout": nf.get("payout"),
            "focus_scheme_detail": nf.get("lines"),
            "clearance_scheme_payout": ((counted or {}).get("clearance") or {}).get("payout"),
            "additional_scheme_payout": ((counted or {}).get("additional") or {}).get("payout"),
            "v80_units": None,
            "v80_slab": None,
            "v80_normal_sales_payout": 0,
            "v80_max_total_payout": 0,
            "back_support_base_margin": nbs.get("base_margin"),
            "back_support_payable": nbs.get("payable"),
            "back_support_achievement_pct": nbs.get("achievement_pct"),
            "back_support_eligibility": nbs.get("rule"),
            "back_support_unknown_value_units": nbs.get("unknown_value_units"),
            "schemes": nov,
            "chain_parent": parent,
        })

    total_target = sum(x["target"] for x in retailer_rows)
    # Each chain retailer as one combined counter (its stores together plus the stock V-Work keeps
    # at retailer level). Listed separately from "retailers" so totals never count it twice.
    chain_parents = []
    for parent, first in sorted(chain_first.items()):
        stores = [x for x in retailer_rows if x.get("chain_parent") == parent]
        live = live_by_code.get(parent) or {}
        p_sales = sum(int(x["sales"] or 0) for x in stores)
        p_target = sum(int(x["target"] or 0) for x in stores)
        # V-Work's retailer-level stock already includes every store of the retailer.
        p_stock = int(live["good_phone_stock"] or 0) if "good_phone_stock" in live else sum(int(x["stock"] or 0) for x in stores)
        avg = p_sales / max((today - today.replace(day=1)).days + 1, 1)
        visits = [x["days_since_visit"] for x in stores if x.get("days_since_visit") is not None]
        f = stores[0] if stores else {}
        chain_parents.append({
            "code": parent, "is_chain_parent": True,
            "name": (alignment.retailers.get(parent) or [{}])[0].get("retailer_name") or parent,
            "store_codes": [x["code"] for x in stores], "store_names": [x["name"] for x in stores],
            "stores_total": len(alignment.retailers.get(parent) or []),
            "tl": " | ".join(sorted({x["tl"] for x in stores if x.get("tl")})),
            "ss": " | ".join(sorted({x["ss"] for x in stores if x.get("ss")})),
            "rds": f.get("rds"), "kam": f.get("kam"), "club": f.get("club"), "town_name": f.get("town_name"),
            "target": p_target, "sales": p_sales, "sales_value": round(sum(float(x["sales_value"] or 0) for x in stores), 2),
            "ftd_sales": sum(int(x["ftd_sales"] or 0) for x in stores),
            "achievement_pct": round(p_sales * 100 / p_target, 1) if p_target else 0,
            "required_per_day": round(max(p_target - p_sales, 0) / days_remaining, 1) if p_target else 0,
            "stock": p_stock, "stock_matched": True, "dos": round(p_stock / avg, 1) if avg > 0 else None,
            "days_since_visit": min(visits) if visits else None,
            "visit_count": sum(int(x.get("visit_count") or 0) for x in stores),
            "status": ("Behind" if p_target and p_sales * 2 < p_target else "High Stock" if avg > 0 and p_stock / avg > 45
                       else "No Sales" if not p_sales else "On Track"),
            "schemes": f.get("schemes"),
        })

    total_sales = sum(x["sales"] for x in retailer_rows)
    total_sales_value = sum(float(x.get("sales_value") or 0) for x in retailer_rows)
    total_asp = round(total_sales_value / total_sales, 2) if total_sales > 0 else 0
    total_ftd_sales = sum(int(x.get("ftd_sales") or 0) for x in retailer_rows)
    total_ftd_sales_value = sum(float(x.get("ftd_sales_value") or 0) for x in retailer_rows)
    total_ftd_asp = round(total_ftd_sales_value / total_ftd_sales, 2) if total_ftd_sales > 0 else 0

    explicit_summary_target = None
    role = str(user.get("role") or "MANAGER").upper()
    if role in ("MANAGER", "CEO", "ADMIN", "VIEWER"):
        explicit_summary_target = crud.get_explicit_hierarchy_target(month, "ZONE", "Zone A")
    elif role in ("TL", "SS", "RDS"):
        explicit_summary_target = crud.get_explicit_hierarchy_target(
            month, role, str(user.get("name") or "")
        )
    if explicit_summary_target:
        total_target = int(explicit_summary_target.get("target_volume") or 0)
    total_stock = sum((x["stock"] or 0) for x in retailer_rows)
    total_gap = max(total_target - total_sales, 0)
    total_ach = round((total_sales / total_target) * 100, 1) if total_target > 0 else 0
    active_sales = [x for x in retailer_rows if x["sales"] > 0]
    total_scheme_payout = sum(int(x.get("scheme_payout") or 0) for x in retailer_rows)
    total_scheme_units = sum(int(x.get("scheme_eligible_units") or 0) for x in retailer_rows)
    total_focus_payout = sum(int(x.get("focus_scheme_payout") or 0) for x in retailer_rows)
    total_clearance = sum(int(x.get("clearance_scheme_payout") or 0) for x in retailer_rows)
    total_additional = sum(int(x.get("additional_scheme_payout") or 0) for x in retailer_rows)
    total_v80_normal = sum(int(x.get("v80_normal_sales_payout") or 0) for x in retailer_rows)
    total_v80_max = sum(int(x.get("v80_max_total_payout") or 0) for x in retailer_rows)
    total_back_base = sum(int(x.get("back_support_base_margin") or 0) for x in retailer_rows)
    total_back_payable = sum(int(x.get("back_support_payable") or 0) for x in retailer_rows if x.get("back_support_payable") is not None)

    # A TL card's KAM / SS come from that TL's own counters. Placeholder "TLs" such as
    # "SS Direct (NPO)" are shared by several SSs, so each SS gets its own card.
    def _tl_key(tl, ss):
        tl = canonical_name(tl) if tl else tl
        if tl and tl in review.PLACEHOLDERS and tl != "Unassigned" and ss:
            return f"{tl} – {canonical_name(ss)}"
        return tl
    tl_parents = {}
    for r in alignment.rows:
        if r.get("tl"):
            k = _tl_key(r["tl"], r.get("ss"))
            kam_set, ss_set = tl_parents.setdefault(k, (set(), set()))
            if r.get("kam"): kam_set.add(canonical_name(r["kam"]))
            if r.get("ss"): ss_set.add(canonical_name(r["ss"]))
    hierarchy = {}
    for field in ("tl", "ss", "rds", "kam"):
        explicit_targets = crud.list_explicit_hierarchy_targets(month, field.upper()) if field != "kam" else {}
        groups = {}
        for store in store_sales:
            name = (_tl_key(store.get("tl"), store.get("ss")) if field == "tl" else store.get(field)) or "Unassigned"
            g = groups.setdefault(name, {
                "name": name, "retailers": 0, "target": 0, "sales": 0, "sales_value": 0.0,
                "ftd_sales": 0, "ftd_sales_value": 0.0, "stock": 0,
                "festive_payout": 0, "focus_payout": 0, "v80_normal_payout": 0, "model_payout": 0,
                "back_support_known": 0, "_codes": set(), "shared_payout_pending": False,
            })
            g["sales"] += int(store.get("sales") or 0)
            g["sales_value"] += float(store.get("sales_value") or 0)
            g["ftd_sales"] += int(store.get("ftd_sales") or 0)
            g["ftd_sales_value"] += float(store.get("ftd_sales_value") or 0)
            g["stock"] += int(store.get("stock") or 0)
            g["_codes"].add(store["retailer_code"])
            if int(store.get("ftd_sales") or 0) > 0:
                g.setdefault("_ftd_codes", set()).add(store["retailer_code"])
        # Include assigned retailers even where there are no current sales.
        for item in retailer_rows:
            if field == "tl":
                names = {_tl_key(a.get("tl"), a.get("ss")) for a in item.get("assignments", [])}
                item["tl_keys"] = sorted(n for n in names if n)
            else:
                names = {canonical_name(a.get(field)) for a in item.get("assignments", [])}
            for name in names:
                g = groups.setdefault(name, {
                    "name": name, "retailers": 0, "target": 0, "sales": 0, "sales_value": 0.0,
                "ftd_sales": 0, "ftd_sales_value": 0.0, "stock": 0,
                    "festive_payout": 0, "focus_payout": 0, "v80_normal_payout": 0, "model_payout": 0,
                    "back_support_known": 0, "_codes": set(), "shared_payout_pending": False,
                })
                g["_codes"].add(item["code"])
                g["target"] += item["target"]
                if len(names) > 1:
                    g["shared_payout_pending"] = True
                else:
                    g["festive_payout"] += int(item.get("scheme_payout") or 0)
                    g["focus_payout"] += int(item.get("focus_scheme_payout") or 0)
                    g["v80_normal_payout"] += int(item.get("v80_normal_sales_payout") or 0)
                    g["model_payout"] += int(item.get("clearance_scheme_payout") or 0) + int(item.get("additional_scheme_payout") or 0)
                    g["back_support_known"] += int(item.get("back_support_payable") or 0)
        out = []
        for g in groups.values():
            g["retailers"] = len(g.pop("_codes"))
            g["ftd_counters"] = len(g.pop("_ftd_codes", ()))
            if field == "tl":
                kam_set, ss_set = tl_parents.get(g["name"], (set(), set()))
                g["kam"], g["ss"] = " / ".join(sorted(kam_set)), " / ".join(sorted(ss_set))
                base = g["name"].split(" – ")[0]
                g["placeholder"] = base in review.PLACEHOLDERS
                g["tl"] = base
            explicit = explicit_targets.get(g["name"])
            if explicit:
                g["target"] = int(explicit.get("target_volume") or 0)
                g["target_value"] = int(explicit.get("target_value") or 0)
            g["achievement_pct"] = round((g["sales"] / g["target"]) * 100, 1) if g["target"] > 0 else 0
            g["asp"] = round(g["sales_value"] / g["sales"], 2) if g["sales"] > 0 else 0
            g["ftd_asp"] = round(g["ftd_sales_value"] / g["ftd_sales"], 2) if g["ftd_sales"] > 0 else 0
            g["gap"] = max(g["target"] - g["sales"], 0)
            g["total_known_payout"] = None if g["shared_payout_pending"] else g["festive_payout"] + g["focus_payout"] + g["model_payout"] + g["back_support_known"]
            out.append(g)
        hierarchy[field] = sorted(out, key=lambda x: x["sales"], reverse=True)

    retailer_rows.sort(key=lambda x: (x["achievement_pct"], -x["sales"]))

    return {
        "period": {
            "month": month,
            "start": today.replace(day=1).isoformat(),
            "end": today.isoformat(),
            "days_remaining": days_remaining,
        },
        "user": {
            "name": user.get("name", "Manager"),
            "role": user.get("role", "MANAGER"),
            "scope": scope,
        },
        "summary": {
            "retailers": len(retailer_rows),
            "target": total_target,
            "sales": total_sales,
            "sales_value": round(total_sales_value, 2),
            "asp": total_asp,
            "ftd_sales": total_ftd_sales,
            "ftd_sales_value": round(total_ftd_sales_value, 2),
            "ftd_asp": total_ftd_asp,
            "achievement_pct": total_ach,
            "gap": total_gap,
            "required_per_day": round(total_gap / days_remaining, 1) if total_target > 0 else 0,
            "stock": total_stock,
            "stock_unmatched_retailers": sum(1 for x in retailer_rows if not x.get("stock_matched")),
            "stock_match_basis": "retailer_code",
            "productive_retailers": len(active_sales),
            "zero_sales_retailers": len(retailer_rows) - len(active_sales),
            "scheme_payout": total_scheme_payout,
            "scheme_eligible_units": total_scheme_units,
            "focus_scheme_payout": total_focus_payout,
            "v80_normal_sales_payout": total_v80_normal,
            "clearance_scheme_payout": total_clearance,
            "additional_scheme_payout": total_additional,
            "v80_max_total_payout": total_v80_max,
            "back_support_base_margin": total_back_base,
            "back_support_payable_known": total_back_payable,
        },
        "scheme": {
            "name": "Retailer schemes - November 2026",
            "start": schemes_nov.MONTH_START.isoformat(),
            "end": schemes_nov.MONTH_END.isoformat(),
            "periods": schemes_nov.periods(today),
            "available": schemes_ok,
            "provisional": True,
            "eligibility_note": "Provisional sales-based payout. Final payout remains subject to upload, activation, pre-activation, MOP and infiltration conditions.",
        },
        "hierarchy": hierarchy,
        "store_sales": store_sales,
        "alignment": live_payload.get("alignment", {}),
        "retailers": retailer_rows,
        "chain_parents": chain_parents,
    }


@app.get("/my-target-performance")
def my_target_performance(user: dict = Depends(get_dashboard_user)):
    """TL/SS monthly target vs achievement using assigned retailer targets and live V-Work MTD sales."""
    role = user.get("role")
    if role not in ("TL", "SS", "RDS"):
        return {
            "available": False,
            "role": role,
            "name": user.get("name"),
            "message": "Target performance is available for TL, SS and RDS users.",
        }

    today = date.today()
    month = today.strftime("%Y-%m")
    scope = _scope(user)
    target = crud.get_hierarchy_target_summary(
        month,
        tl=scope.get("tl"),
        ss=scope.get("ss"),
    )
    retailer_codes = set(target.get("retailer_codes") or [])
    explicit_target = crud.get_explicit_hierarchy_target(month, role, str(user.get("name") or ""))

    params = {
        "startDate": today.replace(day=1).isoformat(),
        "endDate": today.isoformat(),
        "inventoryDate": today.isoformat(),
        "pageSize": 500,
        "maxPages": 100,
        **scope,
    }
    headers = {}
    if VWORK_LIVE_API_KEY:
        headers["X-API-Key"] = VWORK_LIVE_API_KEY

    try:
        with httpx.Client(timeout=httpx.Timeout(240.0, connect=10.0)) as client:
            response = _vwork_request(
                client,
                "GET",
                f"{VWORK_LIVE_API_URL}/api/v1/retailers/priority-data",
                params=params,
                headers=headers,
            )
        response.raise_for_status()
        live_rows = (response.json() or {}).get("retailers") or []
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Live target achievement unavailable: {exc}") from exc

    achievement_units = sum(
        int(row.get("mtd_sales") or 0)
        for row in live_rows
        if str(row.get("retailer_code") or "").strip().upper() in retailer_codes
    )
    target_volume = int(
        (explicit_target or {}).get("target_volume")
        if explicit_target is not None
        else target.get("target_volume") or 0
    )
    achievement_pct = round((achievement_units / target_volume) * 100, 1) if target_volume > 0 else 0
    gap = max(target_volume - achievement_units, 0)
    month_days = calendar.monthrange(today.year, today.month)[1]
    days_remaining = max(month_days - today.day + 1, 1)
    required_per_day = round(gap / days_remaining, 1) if target_volume > 0 else 0

    return {
        "available": True,
        "month": month,
        "role": role,
        "name": user.get("name"),
        "target": target_volume,
        "achievement": achievement_units,
        "achievement_pct": achievement_pct,
        "gap": gap,
        "required_per_day": required_per_day,
        "days_remaining": days_remaining,
        "retailers": len(retailer_codes),
    }



@app.get("/exports/eod-remarks.xlsx")
def export_eod_remarks_xlsx(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    user: dict = Depends(get_dashboard_user),
):
    require_manager(user)
    start = date_from or datetime.now(IST).date()
    end = date_to or start
    if end < start:
        raise HTTPException(status_code=400, detail="End date must be on or after start date.")
    from .eod_export import build_eod_workbook
    rows = crud.list_management_eod_remarks(start.isoformat(), end.isoformat())
    if end > datetime.now(IST).date():
        raise HTTPException(status_code=400, detail="EOD reports cannot include future dates.")
    coverage = _eod_submission_coverage(rows, start, end)
    out = build_eod_workbook(rows, start, end, coverage)
    filename = f"eod-remarks-tl-ss-{start.isoformat()}-to-{end.isoformat()}.xlsx"
    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

def _eod_sales_records(start: date, end: date) -> list:
    headers = {"X-API-Key": VWORK_LIVE_API_KEY} if VWORK_LIVE_API_KEY else {}
    with httpx.Client(timeout=httpx.Timeout(240.0, connect=10.0)) as client:
        response = client.get(
            f"{VWORK_LIVE_API_URL}/api/v1/vwork/sales",
            params={"startDate": start.isoformat(), "endDate": end.isoformat(),
                    "pageSize": 500, "allPages": True, "maxPages": 100},
            headers=headers,
        )
    response.raise_for_status()
    payload = response.json() or {}
    data = payload.get("data") or {}
    if payload.get("code") != 200 or not data.get("allPagesFetched"):
        raise ValueError("Sales report is incomplete")
    return [alignment.enrich(row) for row in data.get("records") or []]


def _eod_sales_totals(records: list, scope: dict) -> dict:
    totals = {}
    for row in records:
        code = str(row.get("retailer_code") or "").strip().upper()
        if code not in alignment.retailers:
            continue
        if row.get("alignment_status") != "STORE_MATCHED":
            assignments = alignment.assignments(code)
            if scope and alignment.assignments(code, scope) and not all(
                alignment.matches(a, scope) for a in assignments
            ):
                raise ValueError("Sales are missing store attribution")
            if scope and not alignment.assignments(code, scope):
                continue
        elif scope and not alignment.matches(row, scope):
            continue
        totals[code] = totals.get(code, 0) + int(row.get("sales_cnt") or 0)
    return totals


def _eod_ftd_sales(user: dict) -> dict:
    """Today's store-scoped sales; a failed/incomplete fetch is never zero sales."""
    today = datetime.now(IST).date()
    try:
        return _eod_sales_totals(_eod_sales_records(today, today), _scope(user))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Today's FTD sales are unavailable or incomplete. Please retry.") from exc


def _eod_submission_coverage(rows: list, start: date, end: date) -> list:
    """Recalculate daily eligibility using current alignment and monthly targets."""
    users = crud.list_active_users_by_role("TL") + crud.list_active_users_by_role("SS")
    submitted = {}
    for row in rows:
        key = (str(row["remark_date"])[:10], row["submitted_role"], row["submitted_by"])
        submitted.setdefault(key, set()).add(row["retailer_code"])
    coverage = []
    target_cache = {}
    day = start
    while day <= end:
        reports = None
        try:
            ftd = _eod_sales_records(day, day)
            mtd = ftd if day.day == 1 else _eod_sales_records(day.replace(day=1), day)
            reports = (ftd, mtd)
        except Exception:
            pass
        remaining = max(calendar.monthrange(day.year, day.month)[1] - day.day + 1, 1)
        for account in users:
            scope = _scope(account)
            key = (day.strftime("%Y-%m"), account["role"], account["name"])
            if key not in target_cache:
                target_cache[key] = crud.get_performance_scope_rows(day.strftime("%Y-%m"), **scope)
            targets = target_cache[key]
            eligible = None
            if reports is not None:
                try:
                    ftd_totals = _eod_sales_totals(reports[0], scope)
                    mtd_totals = _eod_sales_totals(reports[1], scope)
                    eligible = set()
                    for retailer in targets:
                        code = str(retailer["code"]).strip().upper()
                        target = int(retailer.get("target_volume") or 0)
                        required = round(max(target - mtd_totals.get(code, 0), 0) / remaining, 1) if target > 0 else 0
                        if _eod_is_low_sale(ftd_totals.get(code, 0), required):
                            eligible.add(code)
                except Exception:
                    eligible = None
            saved = submitted.get((day.isoformat(), account["role"], account["name"]), set())
            coverage.append({
                "date": day.isoformat(), "role": account["role"], "name": account["name"],
                "eligible_count": len(eligible) if eligible is not None else None,
                "submitted_count": len(saved),
                "pending_count": len(eligible - saved) if eligible is not None else None,
            })
        day += timedelta(days=1)
    return coverage


def _eod_is_low_sale(ftd_sales: int, required_per_day: float) -> bool:
    return ftd_sales == 0 or (required_per_day > 0 and ftd_sales < required_per_day * 0.60)


@app.get("/eod-remarks/retailers")
def eod_remark_retailers(user: dict = Depends(get_current_user)):
    role = str(user.get("role") or "").upper()
    if role not in ("TL", "SS", "RDS"):
        raise HTTPException(status_code=403, detail="EOD remarks are available to TL, SS and RDS users.")

    perf = performance_dashboard(user)
    ftd_sales = _eod_ftd_sales(user)
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    existing = {
        str(row.get("retailer_code") or "").strip().upper(): row
        for row in crud.list_daily_retailer_remarks(
            today,
            submitted_by=str(user.get("name") or ""),
            submitted_role=role,
        )
    }

    rows = []
    for row in (perf.get("retailers") or []):
        code = str(row.get("code") or "").strip().upper()
        sales = int(ftd_sales.get(code, 0))
        required = float(row.get("required_per_day") or 0)
        ach = round(sales / required * 100, 1) if required > 0 else 0
        if _eod_is_low_sale(sales, required):
            saved = existing.get(code) or {}
            rows.append({
                "code": code,
                "name": row.get("name"),
                "sales": sales,
                "ftd_sales": sales,
                "required_per_day": required,
                "achievement_pct": ach,
                "remark": saved.get("remark") or "",
                "updated_at": saved.get("updated_at"),
            })

    rows.sort(key=lambda x: (x["sales"], x["achievement_pct"], str(x["name"] or "")))
    return {
        "date": today,
        "role": role,
        "name": user.get("name"),
        "count": len(rows),
        "retailers": rows,
    }


@app.post("/eod-remarks")
def save_eod_remark(payload: DailyRetailerRemarkCreate, user: dict = Depends(get_current_user)):
    role = str(user.get("role") or "").upper()
    if role not in ("TL", "SS", "RDS"):
        raise HTTPException(status_code=403, detail="EOD remarks are available to TL, SS and RDS users.")

    code = str(payload.retailer_code or "").strip().upper()
    retailer = crud.lookup_retailer_by_code(code)
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found.")

    scope = _scope(user)
    if scope and not _record_matches_scope(retailer, scope):
        raise HTTPException(status_code=403, detail="Retailer is outside your hierarchy.")

    perf = performance_dashboard(user)
    perf_row = next(
        (
            row for row in (perf.get("retailers") or [])
            if str(row.get("code") or "").strip().upper() == code
        ),
        None,
    )
    if not perf_row:
        raise HTTPException(status_code=404, detail="Retailer performance is unavailable.")

    sales = int(_eod_ftd_sales(user).get(code, 0))
    required = float(perf_row.get("required_per_day") or 0)
    if not _eod_is_low_sale(sales, required):
        raise HTTPException(status_code=400, detail="Remarks require zero FTD sales or FTD sales below 60% of Required/Day.")

    return crud.upsert_daily_retailer_remark(
        remark_date=datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat(),
        retailer_code=code,
        retailer_name=str(retailer.get("name") or perf_row.get("name") or ""),
        submitted_by=str(user.get("name") or ""),
        submitted_role=role,
        remark=str(payload.remark).strip(),
    )


@app.get("/visit-priorities")
def visit_priorities(
    limit: int = Query(default=10, ge=1, le=25),
    user: dict = Depends(get_dashboard_user),
):
    """Rank retailers for today's field visit using recency + live sales velocity + Good Phone DOS."""
    scope = _scope(user)
    health_rows = crud.get_retailer_health(
        tl=scope.get("tl"),
        ss=scope.get("ss"),
        rds=scope.get("rds"),
        kam=scope.get("kam"),
        limit=2000,
    )

    today = date.today()
    params = {
        "startDate": today.replace(day=1).isoformat(),
        "endDate": today.isoformat(),
        "inventoryDate": today.isoformat(),
        "pageSize": 500,
        "maxPages": 100,
        **scope,
    }
    headers = {}
    if VWORK_LIVE_API_KEY:
        headers["X-API-Key"] = VWORK_LIVE_API_KEY

    try:
        with httpx.Client(timeout=httpx.Timeout(240.0, connect=10.0)) as client:
            response = _vwork_request(
                client,
                "GET",
                f"{VWORK_LIVE_API_URL}/api/v1/retailers/priority-data",
                params=params,
                headers=headers,
            )
        response.raise_for_status()
        live_rows = (response.json() or {}).get("retailers") or []
    except Exception:
        live_rows = []

    live_by_code = {
        str(r.get("retailer_code") or "").strip().upper(): r
        for r in live_rows
        if r.get("retailer_code")
    }

    ranked = []
    for row in health_rows:
        code = str(row.get("code") or "").strip().upper()
        live = live_by_code.get(code, {})
        days = row.get("days_since_visit")
        avg_daily = float(live.get("avg_daily_sales") or 0)
        dos = live.get("dos")
        stock = int(live.get("good_phone_stock") or 0)
        sales = int(live.get("mtd_sales") or 0)

        if days is None:
            recency_score = 50
        elif days >= 30:
            recency_score = 50
        elif days >= 15:
            recency_score = 40
        elif days >= 8:
            recency_score = 25
        else:
            recency_score = min(20, max(0, int(days) * 2))

        if sales > 0 and stock == 0:
            dos_score = 30
            stock_signal = "Out of stock"
        elif isinstance(dos, (int, float)) and dos < 7:
            dos_score = 30
            stock_signal = "Low stock"
        elif isinstance(dos, (int, float)) and dos > 45:
            dos_score = 25
            stock_signal = "High stock"
        elif isinstance(dos, (int, float)) and dos > 30:
            dos_score = 15
            stock_signal = "Elevated stock"
        else:
            dos_score = 0
            stock_signal = "Stock balanced"

        if avg_daily >= 5:
            velocity_score = 20
        elif avg_daily >= 2:
            velocity_score = 15
        elif avg_daily >= 1:
            velocity_score = 10
        elif avg_daily > 0:
            velocity_score = 5
        else:
            velocity_score = 0

        reasons = []
        if days is None:
            reasons.append("Never visited")
        elif days >= 15:
            reasons.append(f"{days} days since last visit")
        elif days >= 8:
            reasons.append(f"Follow-up due after {days} days")
        if stock_signal != "Stock balanced":
            reasons.append(stock_signal)
        if avg_daily >= 2:
            reasons.append(f"Strong velocity {avg_daily:.1f}/day")
        elif sales == 0:
            reasons.append("No MTD sales")

        ranked.append({
            "retailer_code": code,
            "retailer": row.get("name"),
            "zone": row.get("zone"),
            "club": row.get("club"),
            "rds": row.get("rds"),
            "last_visit": row.get("last_visit"),
            "days_since_visit": days,
            "mtd_sales": sales,
            "avg_daily_sales": avg_daily,
            "good_phone_stock": stock,
            "dos": dos,
            "priority_score": recency_score + dos_score + velocity_score,
            "reason": " · ".join(reasons[:3]) or "Routine coverage",
        })

    ranked.sort(key=lambda x: (x["priority_score"], x["avg_daily_sales"]), reverse=True)
    return ranked[:limit]


@app.get("/retailer-health", response_model=List[RetailerHealthOut])
def retailer_health(tl: Optional[str] = None, ss: Optional[str] = None, rds: Optional[str] = None,
                    zone: Optional[str] = None, priority: Optional[str] = None,
                    limit: int = Query(default=500, ge=1, le=2000), user: dict = Depends(get_dashboard_user)):
    scope = _scope(user)
    kam = scope.get("kam") if scope else None
    if scope: tl, ss, rds = scope.get("tl"), scope.get("ss"), scope.get("rds")
    return crud.get_retailer_health(tl=tl, ss=ss, rds=rds, kam=kam, zone=zone, priority=priority, limit=limit)



# Preserve existing database/scheduler startup while owning the mounted MCP lifespan.
from contextlib import asynccontextmanager
_original_lifespan = app.router.lifespan_context

@asynccontextmanager
async def _lifespan_with_mcp(application):
    async with _original_lifespan(application):
        async with whatsapp_mcp.mcp.session_manager.run():
            yield

app.router.lifespan_context = _lifespan_with_mcp
app.mount("/mcp", whatsapp_mcp.mcp_app)
















