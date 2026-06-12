"""
Base de données SQLite pour les alertes — remplace alert_history.json.

Avantages vs JSON :
  - Lectures/écritures non-bloquantes (WAL mode)
  - Index sur ts, type, ticker, hash → requêtes rapides
  - Déduplication native (UNIQUE sur hash)
  - Pas de lecture complète du fichier pour les stats

Rétro-compatibilité :
  - migrate_from_json() charge l'ancien alert_history.json au premier démarrage
  - L'API publique (insert_alerts, query_alerts, get_stats) est identique à
    l'ancienne interface JSON de discord_alert.py
"""

import hashlib
import json
import logging
import sqlite3
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from typing import Optional

log = logging.getLogger(__name__)

_DB_PATH  = Path(__file__).parent / "data" / "alerts.db"
_JSON_OLD = Path(__file__).parent / "data" / "alert_history.json"
_DB_PATH.parent.mkdir(exist_ok=True)

# ── Thread-safe connection pool simplifié ─────────────────────
_conn_lock = Lock()

_DDL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous  = NORMAL;
PRAGMA foreign_keys = OFF;

CREATE TABLE IF NOT EXISTS alerts (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT    NOT NULL,          -- ISO-8601 : "2025-06-09T14:32:00"
    type      TEXT    NOT NULL DEFAULT '?',
    ticker    TEXT    NOT NULL DEFAULT '',
    title     TEXT    NOT NULL DEFAULT '',
    message   TEXT    NOT NULL DEFAULT '',
    color     TEXT    NOT NULL DEFAULT '#8b949e',
    data_json TEXT    NOT NULL DEFAULT '{}',
    hash      TEXT    UNIQUE           -- SHA-256[:32] pour déduplication
);

CREATE INDEX IF NOT EXISTS idx_ts     ON alerts(ts DESC);
CREATE INDEX IF NOT EXISTS idx_type   ON alerts(type);
CREATE INDEX IF NOT EXISTS idx_ticker ON alerts(ticker);
CREATE INDEX IF NOT EXISTS idx_hash   ON alerts(hash);
"""


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(str(_DB_PATH), check_same_thread=False, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def _init() -> None:
    with _conn() as c:
        c.executescript(_DDL)


_init()


# ── Hashing ───────────────────────────────────────────────────

def make_alert_hash(entry: dict) -> str:
    """Hash déterministe pour détecter les doublons."""
    key = "|".join([
        str(entry.get("type",    "")),
        str(entry.get("ticker",  "")),
        str(entry.get("message", ""))[:80],
        str(entry.get("ts",      ""))[:10],   # granularité = journée
    ])
    return hashlib.sha256(key.encode()).hexdigest()[:32]


# ── Écriture ─────────────────────────────────────────────────

def insert_alerts(entries: list[dict]) -> int:
    """
    Insère une liste d'alertes en un seul batch.
    Ignore silencieusement les doublons (UNIQUE sur hash).
    Retourne le nombre de lignes effectivement insérées.
    """
    if not entries:
        return 0
    rows = []
    for e in entries:
        h = make_alert_hash(e)
        rows.append((
            e.get("ts",      datetime.now().isoformat(timespec="seconds")),
            e.get("type",    "?"),
            e.get("ticker",  ""),
            e.get("title",   ""),
            e.get("message", ""),
            e.get("color",   "#8b949e"),
            json.dumps(e.get("data", {}), ensure_ascii=False),
            h,
        ))
    try:
        with _conn_lock, _conn() as c:
            c.executemany(
                """INSERT OR IGNORE INTO alerts
                   (ts, type, ticker, title, message, color, data_json, hash)
                   VALUES (?,?,?,?,?,?,?,?)""",
                rows,
            )
            inserted = c.total_changes
        return inserted
    except Exception as exc:
        log.error("[alert_db] insert_alerts: %s", exc)
        return 0


# ── Lecture ──────────────────────────────────────────────────

def query_alerts(
    alert_type: str = "",
    limit: int = 200,
    since_date: str = "",
    ticker: str = "",
) -> list[dict]:
    """
    Retourne les alertes triées par ts DESC.
    Filtres cumulables : alert_type, since_date (YYYY-MM-DD), ticker.
    """
    sql    = "SELECT ts,type,ticker,title,message,color,data_json FROM alerts WHERE type != '_dedup'"
    params: list = []

    if alert_type and alert_type.lower() not in ("", "all"):
        sql += " AND type = ?"
        params.append(alert_type.upper())
    if since_date:
        sql += " AND ts >= ?"
        params.append(since_date)
    if ticker:
        sql += " AND ticker = ?"
        params.append(ticker.upper())

    sql += " ORDER BY ts DESC LIMIT ?"
    params.append(limit)

    try:
        with _conn() as c:
            rows = c.execute(sql, params).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            try:
                d["data"] = json.loads(d.pop("data_json", "{}"))
            except Exception:
                d["data"] = {}
            result.append(d)
        return result
    except Exception as exc:
        log.error("[alert_db] query_alerts: %s", exc)
        return []


def get_stats() -> dict:
    """
    Stats agrégées (très rapides grâce aux index) :
      by_type, total_today, critical_today, timeline 7j, vix_regime.
    """
    today      = date.today().isoformat()
    week_start = (date.today().toordinal() - 6)
    week_str   = date.fromordinal(week_start).isoformat()

    try:
        with _conn() as c:
            # Distribution par type
            by_type = {
                r["type"]: r["n"]
                for r in c.execute(
                    "SELECT type, COUNT(*) as n FROM alerts WHERE type != '_dedup' GROUP BY type"
                ).fetchall()
            }

            # Alertes today
            total_today = c.execute(
                "SELECT COUNT(*) FROM alerts WHERE ts >= ? AND type != '_dedup'",
                (today,),
            ).fetchone()[0]

            # Alertes critiques today
            critical_today = c.execute(
                "SELECT COUNT(*) FROM alerts WHERE ts >= ? AND type IN ('VIX','CLUSTER','INSIDER')",
                (today,),
            ).fetchone()[0]

            # Timeline 7 derniers jours
            timeline_rows = c.execute(
                """SELECT substr(ts,1,10) as d, COUNT(*) as n
                   FROM alerts WHERE ts >= ? AND type != '_dedup'
                   GROUP BY d ORDER BY d""",
                (week_str,),
            ).fetchall()
            timeline = [{"date": r["d"], "count": r["n"]} for r in timeline_rows]

            # Dernier régime VIX
            vix_row = c.execute(
                "SELECT data_json FROM alerts WHERE type='VIX' ORDER BY ts DESC LIMIT 1"
            ).fetchone()
            vix_regime = None
            if vix_row:
                try:
                    vix_data   = json.loads(vix_row["data_json"])
                    vix_regime = vix_data.get("regime")
                except Exception:
                    pass

        return {
            "by_type":        by_type,
            "total_today":    total_today,
            "critical_today": critical_today,
            "timeline":       timeline,
            "vix_regime":     vix_regime,
        }
    except Exception as exc:
        log.error("[alert_db] get_stats: %s", exc)
        return {
            "by_type": {}, "total_today": 0,
            "critical_today": 0, "timeline": [], "vix_regime": None,
        }


# ── Migration depuis JSON ─────────────────────────────────────

def migrate_from_json() -> int:
    """
    Charge alert_history.json dans SQLite au premier démarrage.
    Idempotente — peut être appelée plusieurs fois sans risque.
    Retourne le nombre d'entrées migrées.
    """
    if not _JSON_OLD.exists():
        return 0
    try:
        data = json.loads(_JSON_OLD.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not data:
            return 0
        n = insert_alerts(data)
        log.info("[alert_db] Migration JSON → SQLite : %d alertes importées", n)
        return n
    except Exception as exc:
        log.warning("[alert_db] migrate_from_json: %s", exc)
        return 0


# Lancer la migration au chargement du module
migrate_from_json()
