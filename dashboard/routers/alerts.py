"""Routes alertes (SQLite alerts.db) et whales 13F."""

from fastapi import APIRouter
from fastapi.responses import JSONResponse

import alert_db
from services import _get_cached, _set_cached, invalidate

router = APIRouter(tags=["alerts"])


@router.get("/api/alerts")
async def get_alerts(type: str = "", limit: int = 200):
    cache_key = f"alerts_{type}_{limit}"
    hit, cached = _get_cached(cache_key, ttl=10.0)
    if hit:
        return cached
    alerts = alert_db.query_alerts(alert_type=type, limit=limit)
    result = {"alerts": alerts}
    _set_cached(cache_key, result)
    return result


@router.get("/api/alerts/stats")
async def get_alert_stats():
    hit, cached = _get_cached("alert_stats", ttl=20.0)
    if hit:
        return cached
    stats = alert_db.get_stats()
    _set_cached("alert_stats", stats)
    return stats


@router.get("/api/whales")
async def get_whales():
    """État des portefeuilles institutionnels suivis (dépôts 13F SEC)."""
    hit, cached = _get_cached("whales", ttl=300.0)   # 5 min — données trimestrielles
    if hit:
        return cached
    try:
        import whale_tracker
        whales = whale_tracker.get_all_whales()
        result = {"whales": whales, "count": len(whales),
                  "with_data": sum(1 for w in whales if w.get("n_positions"))}
        _set_cached("whales", result)
        return result
    except Exception as e:
        return JSONResponse({"error": str(e), "whales": []}, status_code=500)


@router.post("/api/whales/scan")
async def trigger_whale_scan():
    """Lance un scan 13F à la demande (peut prendre ~30 s)."""
    try:
        import whale_tracker
        res = whale_tracker.run_scan(quiet=False)
        invalidate("whales")
        return {"ok": True, **res}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
