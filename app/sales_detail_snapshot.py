"""Zone A sell-out database: month x retailer x handset variant, from Jan 2025.

Table sales_monthly_detail holds units, value, average unit price and price band per retailer
and variant each month, with model, series (X, V, Y, T...) and KAM/SS/TL/RDS (from the current
alignment). View sales_detail adds each retailer's club from the retailers table. Readable from
Render with read-only SQL, for example:

    SELECT month, series, price_band, SUM(units), SUM(value) FROM sales_detail
    WHERE month LIKE '2026-%' GROUP BY 1, 2, 3 ORDER BY 1, 2, 3;

Fills every month from SALES_DETAIL_FROM (default 2025-01) once, then refreshes the current
and previous month every SALES_DETAIL_HOURS. Data from vwork-live-api /api/v1/reports/sales-detail.
"""
import calendar
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone

import httpx

from . import database

log = logging.getLogger("uvicorn.error")
REFRESH_HOURS = float(os.getenv("SALES_DETAIL_HOURS", "12"))
FROM_MONTH = os.getenv("SALES_DETAIL_FROM", "2025-01")
IST = timezone(timedelta(hours=5, minutes=30))
COLS = ("month", "retailer_code", "variant", "retailer_name", "kam", "ss", "tl", "rds", "model", "series",
        "units", "value", "unit_price", "price_band", "sales_through")


def init_table():
    with database.get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sales_monthly_detail (
                month TEXT NOT NULL,
                retailer_code TEXT NOT NULL,
                variant TEXT NOT NULL,
                retailer_name TEXT,
                kam TEXT,
                ss TEXT,
                tl TEXT,
                rds TEXT,
                model TEXT,
                series TEXT,
                units INTEGER,
                value NUMERIC,
                unit_price NUMERIC,
                price_band TEXT,
                sales_through TEXT,
                updated_at TIMESTAMPTZ DEFAULT now(),
                PRIMARY KEY (month, retailer_code, variant)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS sales_monthly_detail_month ON sales_monthly_detail (month)")
        conn.execute("""
            CREATE OR REPLACE VIEW sales_detail AS
            SELECT d.month, LEFT(d.month, 4) AS year, d.retailer_code, d.retailer_name,
                   COALESCE(r.club, 'Unknown') AS club, d.kam, d.ss, d.tl, d.rds,
                   d.series, d.model, d.variant, d.price_band, d.unit_price, d.units, d.value, d.sales_through
            FROM sales_monthly_detail d
            LEFT JOIN retailers r ON r.code = d.retailer_code
        """)


def _months(today):
    y, m = map(int, FROM_MONTH.split("-"))
    while (y, m) <= (today.year, today.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def _through(month):
    with database.get_conn() as conn:
        row = conn.execute("SELECT max(sales_through) AS t FROM sales_monthly_detail WHERE month = %s",
                           (month,)).fetchone()
    return row["t"]


def refresh(base_url, api_key):
    headers = {"X-API-Key": api_key} if api_key else {}
    today = datetime.now(IST).date()
    yesterday = today - timedelta(days=1)
    done, empty, failed = [], [], []
    with httpx.Client(timeout=300) as client:
        for y, m in _months(today):
            month = f"{y}-{m:02d}"
            start = date(y, m, 1)
            end = min(date(y, m, calendar.monthrange(y, m)[1]), yesterday)
            if end < start:
                continue
            through = _through(month)
            if through and through >= end.isoformat():
                continue
            try:
                r = client.get(f"{base_url}/api/v1/reports/sales-detail", headers=headers,
                               params={"startDate": start.isoformat(), "endDate": end.isoformat()})
                if r.status_code != 200:
                    failed.append(f"{month}: HTTP {r.status_code}")
                    continue
                rows = r.json().get("rows") or []
                if not rows:
                    empty.append(month)
                    continue
                data = [(month, it["retailer_code"], it["variant"], it.get("retailer_name"), it.get("kam"),
                         it.get("ss"), it.get("tl"), it.get("rds"), it.get("model"), it.get("series"),
                         it.get("units"), it.get("value"), it.get("unit_price"), it.get("price_band"),
                         end.isoformat()) for it in rows]
                with database.get_conn() as conn:
                    conn.execute("DELETE FROM sales_monthly_detail WHERE month = %s", (month,))
                    with conn.cursor() as cur:
                        cur.executemany(
                            f"INSERT INTO sales_monthly_detail ({', '.join(COLS)}) VALUES ({', '.join(['%s'] * len(COLS))})",
                            data)
                done.append(f"{month}:{len(rows)}")
            except Exception as exc:
                failed.append(f"{month}: {exc!r}"[:200])
    return done, empty, failed


def start(base_url, api_key):
    if REFRESH_HOURS <= 0 or not base_url or base_url.startswith("http://127.0.0.1"):
        return

    def loop():
        time.sleep(150)
        while True:
            try:
                init_table()
                done, empty, failed = refresh(base_url, api_key)
                log.warning("Sales detail snapshot: saved %s, no data %s, failed %s", done, empty, failed[:5])
            except Exception as exc:
                log.warning("Sales detail snapshot failed: %r", exc)
            time.sleep(REFRESH_HOURS * 3600)

    threading.Thread(target=loop, daemon=True, name="sales-detail-snapshot").start()
