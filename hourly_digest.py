"""
hourly_digest.py — Digest Discord horaire (refonte notifications 17/06)
========================================================================
Au lieu d'un message Discord par signal/cycle (spam), on regroupe TOUT le
non-urgent dans UN seul message par heure, pendant les heures de marché US.

Contenu (pédagogique, « 👉 En clair ») :
  - En-tête : P&L du jour + régime de marché + heure
  - Signaux ML détectés (liste compacte)
  - Mouvements de marché notables (prix/volume/technique)
  - Whales / dérive d'allocation / régime si survenu

Les alertes sont lues depuis alert_db (SQLite) — toutes y sont déjà persistées,
qu'elles aient été poussées en temps réel (ordres/stops) ou non (signaux…).
Les types temps réel (ORDRE/STOP/SYSTEME) sont EXCLUS du digest (déjà notifiés).

Appelé par la boucle de main.py via maybe_send() (auto-planifié, comme daily_summary).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("hourly_digest")

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:
    _ET = timezone.utc

STAMP = Path(__file__).parent / "data" / "last_digest.txt"

# Types déjà poussés en temps réel → on ne les répète pas dans le digest
_REALTIME = {"ORDRE", "STOP", "SYSTEME", "RESUME", "DIGEST"}


def _cfg() -> dict:
    try:
        from config import NOTIFY
        return NOTIFY.get("digest", {}) or {}
    except Exception:
        return {}


def _market_open_now() -> bool:
    """Séance US (9h30–16h00 ET, lun–ven). Approx. jours fériés ignorés."""
    now = datetime.now(_ET)
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return 9 * 60 + 30 <= minutes <= 16 * 60


def _last_sent() -> datetime:
    try:
        return datetime.fromisoformat(STAMP.read_text(encoding="utf-8").strip())
    except Exception:
        return datetime.now(timezone.utc) - timedelta(hours=2)


def _portfolio_line() -> str:
    """Ligne P&L + cash depuis le dernier snapshot (robuste si absent)."""
    try:
        import json
        snaps = json.loads((Path(__file__).parent / "data" /
                            "portfolio_snapshots.json").read_text(encoding="utf-8"))
        last = snaps[-1] if snaps else {}
        val  = last.get("portfolio_value", 0)
        ret  = last.get("daily_return", 0) or 0
        em   = "📈" if ret >= 0 else "📉"
        return f"{em} Portefeuille : **${val:,.0f}** ({ret:+.2%} aujourd'hui)"
    except Exception:
        return ""


def _regime_line() -> str:
    try:
        from ml.market_regime import get_regime
        r = get_regime()
        labels = {"normal": "🟢 NORMAL", "stress": "🟡 STRESS", "crise": "🔴 CRISE"}
        return f"Régime marché : **{labels.get(r['regime'], r['regime'])}** (VIX {r.get('vix','?')})"
    except Exception:
        return ""


def build_digest() -> dict | None:
    """Compose l'embed du digest depuis alert_db. None si rien à dire."""
    import alert_db
    since = _last_sent().isoformat(timespec="seconds")
    rows = alert_db.query_alerts(since_date=since, limit=500)
    # Exclure les types déjà notifiés en temps réel
    rows = [r for r in rows if (r.get("type") or "").upper() not in _REALTIME]

    by_type: dict[str, list[dict]] = {}
    for r in rows:
        by_type.setdefault((r.get("type") or "?").upper(), []).append(r)

    fields: list[dict] = []

    # Signaux ML
    sig = by_type.get("SIGNAL", [])
    if sig:
        tickers = []
        for s in sig[:12]:
            t = s.get("ticker", "?")
            msg = s.get("message", "")
            tickers.append(f"**{t}** {msg}" if msg else f"**{t}**")
        fields.append({"name": f"🎯 {len(sig)} signal(aux) ML détecté(s)",
                       "value": "\n".join(tickers)[:1024], "inline": False})

    # Mouvements de marché (prix / volume / technique)
    moves = []
    for cat, label in (("PRIX", "prix"), ("VOLUME", "volume"), ("TECHNIQUE", "technique")):
        items = by_type.get(cat, [])
        if items:
            ex = ", ".join(dict.fromkeys(i.get("ticker", "?") for i in items if i.get("ticker")))
            moves.append(f"**{len(items)}** {label} ({ex[:120]})")
    if moves:
        fields.append({"name": "📊 Mouvements notables", "value": "\n".join(moves)[:1024],
                       "inline": False})

    # Insiders / whales / régime / dérive
    extras = []
    if by_type.get("INSIDER"):
        extras.append(f"🏛️ {len(by_type['INSIDER'])} transaction(s) insider")
    if by_type.get("WHALE"):
        extras.append(f"🐋 {len(by_type['WHALE'])} mouvement(s) de fonds (13F)")
    if by_type.get("MARCHE"):
        extras.append(f"🔀 {len(by_type['MARCHE'])} changement(s) de régime/marché")
    if by_type.get("DERIVE"):
        extras.append("⚖️ Allocation à rééquilibrer (poche passive sous sa cible)")
    if by_type.get("ML"):
        extras.append(f"🧺 {len(by_type['ML'])} action(s) passive(s) (DCA)")
    if extras:
        fields.append({"name": "📌 Autres", "value": "\n".join(extras)[:1024], "inline": False})

    n_total = len(rows)
    # En-tête : toujours informatif (P&L + régime), même heure calme
    header_lines = [l for l in (_portfolio_line(), _regime_line()) if l]
    if not header_lines and n_total == 0:
        return None   # vraiment rien → pas de message

    if n_total == 0:
        header_lines.append("Heure calme — aucun signal ni mouvement notable.")
        fields = []   # header seul

    en_clair = ("👉 En clair : récapitulatif de l'heure écoulée. Les ordres réellement "
                "passés et les stops touchés vous sont notifiés à part, en direct.")

    # Heure LOCALE (celle de l'utilisateur), pas l'heure de New York : afficher
    # l'heure ET dans le titre rendait "l'horaire jamais bon" côté Discord.
    now_local = datetime.now().strftime("%H:%M")
    return {
        "alert_type": "DIGEST",
        "title": f"🕐 Point marché de {now_local} — {n_total} évènement(s)",
        "message": "\n".join(header_lines) + f"\n\n{en_clair}",
        "fields": fields,
        "color": "blue",
    }


def send(force: bool = False, dry: bool = False) -> bool:
    embed = build_digest()
    if embed is None and not force:
        return False
    if embed is None:
        embed = {"alert_type": "DIGEST", "title": "🕐 Point marché",
                 "message": "Test digest (rien à signaler).", "fields": [], "color": "blue"}
    if dry:
        import json
        print(json.dumps(embed, indent=2, ensure_ascii=False))
        return True
    from discord_alert import send_custom_alert
    ok = send_custom_alert(
        alert_type="DIGEST", title=embed["title"], message=embed["message"],
        fields=embed.get("fields"), color=embed.get("color", "blue"),
        persist=False,   # le digest lui-même n'est pas re-stocké comme alerte
    )
    if ok:
        STAMP.parent.mkdir(exist_ok=True)
        STAMP.write_text(datetime.now(timezone.utc).isoformat(timespec="seconds"),
                         encoding="utf-8")
    return ok


def maybe_send() -> bool:
    """À appeler dans la boucle de main.py — envoie au plus 1×/heure en séance."""
    cfg = _cfg()
    if not cfg.get("enabled", True):
        return False
    if cfg.get("market_hours_only", True) and not _market_open_now():
        return False
    every = int(cfg.get("every_minutes", 60))
    elapsed = (datetime.now(timezone.utc) - _last_sent()).total_seconds()
    if elapsed < every * 60:
        return False
    try:
        return send()
    except Exception as e:
        log.warning(f"[hourly_digest] envoi échoué : {e}")
        return False


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    send(force=True, dry="--dry" in sys.argv)
