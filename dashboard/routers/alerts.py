"""Routes alertes (SQLite alerts.db) et whales 13F.

I/O hors boucle : SQLite et lecture des holdings 13F via `_cached_swr` ; le scan
SEC (~30 s) via `asyncio.to_thread` — sinon il gelait tout le dashboard. (Audit 16/06.)
"""

import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse

import alert_db
from services import _cached_swr, invalidate

router = APIRouter(tags=["alerts"])


@router.get("/api/alerts")
async def get_alerts(type: str = "", limit: int = 200):
    return await _cached_swr(f"alerts_{type}_{limit}", 10.0,
                             lambda: {"alerts": alert_db.query_alerts(alert_type=type, limit=limit)})


@router.get("/api/alerts/stats")
async def get_alert_stats():
    return await _cached_swr("alert_stats", 20.0, alert_db.get_stats)


def _fetch_whales() -> dict:
    import whale_tracker
    whales = whale_tracker.get_all_whales()
    return {"whales": whales, "count": len(whales),
            "with_data": sum(1 for w in whales if w.get("n_positions"))}


@router.get("/api/whales")
async def get_whales():
    """État des portefeuilles institutionnels suivis (dépôts 13F SEC)."""
    try:
        return await _cached_swr("whales", 300.0, _fetch_whales)
    except Exception as e:
        return JSONResponse({"error": str(e), "whales": []}, status_code=500)


@router.post("/api/whales/scan")
async def trigger_whale_scan():
    """Lance un scan 13F à la demande (~30 s SEC EDGAR) — hors boucle d'événements."""
    try:
        import whale_tracker
        res = await asyncio.to_thread(whale_tracker.run_scan, quiet=False)
        invalidate("whales")
        return {"ok": True, **res}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
