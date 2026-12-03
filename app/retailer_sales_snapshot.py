"""Monthly sell-out per retailer in Postgres (retailer_sales_monthly), readable from Render.

Fills every month from SNAPSHOT_FROM (default Jan 2026) once, then refreshes the current
and previous month every RETAILER_SALES_SNAPSHOT_HOURS. Data comes from vwork-live-api
/api/v1/reports/retailer-sales. Example:

    SELECT retailer_code, retailer_name, rds, SUM(units) AS units, SUM(value) AS value
    FROM retailer_sales_monthly WHERE month BETWEEN '2026-01' AND '2026-11'
    GROUP BY 1, 2, 3 ORDER BY value DESC;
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
REFRESH_HOURS = float(os.getenv("RETAILER_SALES_SNAPSHOT_HOURS", "12"))
SNAPSHOT_FROM = os.getenv("RETAILER_SALES_SNAPSHOT_FROM", "2026-01")
IST = timezone(timedelta(hours=5, minutes=30))


def init_table():
    with database.get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS retailer_sales_monthly (
                month TEXT NOT NULL,
                retailer_code TEXT NOT NULL,
                retailer_name TEXT,
                kam TEXT,
                ss TEXT,
                tl TEXT,
                rds TEXT,
                units INTEGER,
                value NUMERIC,
                sales_through TEXT,
                updated_at TIMESTAMPTZ DEFAULT now(),
                PRIMARY KEY (month, retailer_code)
            )
        """)


def _months(today):
    y, m = map(int, SNAPSHOT_FROM.split("-"))
    out = []
    while (y, m) <= (today.year, today.month):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _have(month):
    with database.get_conn() as conn:
        row = conn.execute("SELECT count(*) AS n, max(sales_through) AS t FROM retailer_sales_monthly WHERE month = %s",
                           (month,)).fetchone()
    return row["n"], row["t"]


def refresh(base_url, api_key):
    headers = {"X-API-Key": api_key} if api_key else {}
    today = datetime.now(IST).date()
    yesterday = today - timedelta(days=1)
    done, failed = [], []
    with httpx.Client(timeout=300) as client:
        for y, m in _months(today):
            month = f"{y}-{m:02d}"
            start = date(y, m, 1)
            end = min(date(y, m, calendar.monthrange(y, m)[1]), yesterday)
            if end < start:
                continue
            n, through = _have(month)
            if n and through and through >= end.isoformat():
                continue  # already complete for this range
            try:
                r = client.get(f"{base_url}/api/v1/reports/retailer-sales", headers=headers,
                               params={"startDate": start.isoformat(), "endDate": end.isoformat()})
                if r.status_code != 200:
                    failed.append(f"{month}: HTTP {r.status_code}")
                    continue
                rows = r.json().get("retailers") or []
                with database.get_conn() as conn:
                    conn.execute("DELETE FROM retailer_sales_monthly WHERE month = %s", (month,))
                    for it in rows:
                        conn.execute("""
                            INSERT INTO retailer_sales_monthly (month, retailer_code, retailer_name, kam, ss, tl, rds,
                                units, value, sales_through, updated_at)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
                        """, (month, it["retailer_code"], it.get("retailer_name"), it.get("kam"), it.get("ss"),
                              it.get("tl"), it.get("rds"), it.get("units"), it.get("value"), end.isoformat()))
                done.append(f"{month}:{len(rows)}")
            except Exception as exc:
                failed.append(f"{month}: {exc!r}"[:200])
    return done, failed


def start(base_url, api_key):
    if REFRESH_HOURS <= 0 or not base_url or base_url.startswith("http://127.0.0.1"):
        return

    def loop():
        time.sleep(120)
        while True:
            try:
                init_table()
                done, failed = refresh(base_url, api_key)
                log.warning("Retailer sales snapshot: saved %s, failed %s", done, failed[:5])
            except Exception as exc:
                log.warning("Retailer sales snapshot failed: %r", exc)
            time.sleep(REFRESH_HOURS * 3600)

    threading.Thread(target=loop, daemon=True, name="retailer-sales-snapshot").start()
