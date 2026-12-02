"""MD KPI dashboard snapshot in Postgres, so it can be read straight from Render.

Every few hours the tracker asks vwork-live-api (/api/v1/dos/kpi) for each RDS's MD KPI and
stores one row per RDS and month in the md_kpi_snapshot table. Anyone with access to the
Render database (for example through Claude's Render connector, which runs read-only SQL)
can then pull the whole dashboard with:

    SELECT * FROM md_kpi_snapshot WHERE month = '2026-11' ORDER BY score DESC;

The full API response for each RDS is kept in the `detail` column (JSON).
"""
import json
import logging
import os
import threading
import time

import httpx

from . import database
from .alignment import alignment, canonical_name

log = logging.getLogger("uvicorn.error")
REFRESH_HOURS = float(os.getenv("MD_KPI_SNAPSHOT_HOURS", "6"))
LFR = {"nexg - ne", "xaple technology pvt ltd - ne"}


def init_table():
    with database.get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS md_kpi_snapshot (
                rds TEXT NOT NULL,
                month TEXT NOT NULL,
                final BOOLEAN,
                as_of TEXT,
                score NUMERIC,
                max_possible NUMERIC,
                eligible BOOLEAN,
                payout NUMERIC,
                primary_points NUMERIC,
                secondary_points NUMERIC,
                turnover_points NUMERIC,
                npl_points NUMERIC,
                wod_points NUMERIC,
                billing_points NUMERIC,
                turnover_days NUMERIC,
                pre_activation NUMERIC,
                pending TEXT,
                detail JSONB,
                updated_at TIMESTAMPTZ DEFAULT now(),
                PRIMARY KEY (rds, month)
            )
        """)


def rds_list():
    names = {canonical_name(r.get("rds")) for r in alignment.rows if r.get("rds")}
    return sorted(n for n in names if n and n.strip().casefold() not in LFR)


def _pts(kpis, key):
    x = (kpis or {}).get(key) or {}
    return None if x.get("status") == "pending" else x.get("points")


def refresh(base_url, api_key):
    """Fetch every RDS's MD KPI and upsert it. Returns (saved, failed)."""
    headers = {"X-API-Key": api_key} if api_key else {}
    saved, failed = 0, []
    with httpx.Client(timeout=180) as client:
        for rds in rds_list():
            try:
                r = client.get(f"{base_url}/api/v1/dos/kpi", params={"rds": rds}, headers=headers)
                if r.status_code != 200:
                    failed.append(f"{rds}: HTTP {r.status_code}")
                    continue
                d = r.json()
                res, k = d.get("result") or {}, d.get("kpis") or {}
                with database.get_conn() as conn:
                    conn.execute("""
                        INSERT INTO md_kpi_snapshot (rds, month, final, as_of, score, max_possible, eligible, payout,
                            primary_points, secondary_points, turnover_points, npl_points, wod_points, billing_points,
                            turnover_days, pre_activation, pending, detail, updated_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
                        ON CONFLICT (rds, month) DO UPDATE SET final=EXCLUDED.final, as_of=EXCLUDED.as_of,
                            score=EXCLUDED.score, max_possible=EXCLUDED.max_possible, eligible=EXCLUDED.eligible,
                            payout=EXCLUDED.payout, primary_points=EXCLUDED.primary_points,
                            secondary_points=EXCLUDED.secondary_points, turnover_points=EXCLUDED.turnover_points,
                            npl_points=EXCLUDED.npl_points, wod_points=EXCLUDED.wod_points,
                            billing_points=EXCLUDED.billing_points, turnover_days=EXCLUDED.turnover_days,
                            pre_activation=EXCLUDED.pre_activation, pending=EXCLUDED.pending,
                            detail=EXCLUDED.detail, updated_at=now()
                    """, (d.get("rds") or rds, d.get("month"), bool(d.get("frozen")), d.get("as_of"),
                          res.get("score"), res.get("max_possible"), res.get("eligible"), res.get("payout"),
                          _pts(k, "primary"), _pts(k, "secondary"), _pts(k, "turnover"), _pts(k, "npl"),
                          _pts(k, "wod"), _pts(k, "billing"), (k.get("turnover") or {}).get("total_days"),
                          res.get("par"), ", ".join(res.get("pending") or []) or None, json.dumps(d)))
                saved += 1
            except Exception as exc:
                failed.append(f"{rds}: {exc!r}"[:200])
    return saved, failed


def start(base_url, api_key):
    """Refresh shortly after start-up and then every REFRESH_HOURS, in a background thread."""
    if REFRESH_HOURS <= 0 or not base_url or base_url.startswith("http://127.0.0.1"):
        return

    def loop():
        time.sleep(90)
        while True:
            try:
                init_table()
                saved, failed = refresh(base_url, api_key)
                log.warning("MD KPI snapshot: %d RDS saved, %d failed %s", saved, len(failed), failed[:5])
            except Exception as exc:
                log.warning("MD KPI snapshot failed: %r", exc)
            time.sleep(REFRESH_HOURS * 3600)

    threading.Thread(target=loop, daemon=True, name="md-kpi-snapshot").start()
