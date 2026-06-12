import os
from datetime import datetime

import requests
from dotenv import load_dotenv

import alert_db   # SQLite — remplace alert_history.json

load_dotenv()

WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")


# ── Persistance locale (SQLite) ──────────────────────────────

def _log_alerts_batch(entries: list[dict]) -> None:
    """Sauvegarde une liste d'alertes en SQLite (un seul batch, thread-safe)."""
    alert_db.insert_alerts(entries)

# Couleurs Discord
COLOR_GREEN      = 0x16a34a
COLOR_RED        = 0xdc2626
COLOR_PURPLE     = 0x7c3aed
COLOR_ORANGE     = 0xf97316
COLOR_BLUE       = 0x2563eb
COLOR_YELLOW     = 0xeab308
COLOR_DARK       = 0x1e293b


def _post(embeds: list[dict]) -> bool:
    if not WEBHOOK_URL:
        print("[DISCORD] DISCORD_WEBHOOK_URL manquant dans .env")
        return False
    try:
        for i in range(0, len(embeds), 10):
            chunk = embeds[i:i + 10]
            resp = requests.post(WEBHOOK_URL, json={"embeds": chunk}, timeout=10)
            if resp.status_code not in (200, 204):
                print(f"[DISCORD ERROR] {resp.status_code} — {resp.text}")
                return False
        return True
    except Exception as e:
        print(f"[DISCORD ERROR] {e}")
        return False


# ── Envoi générique (réutilisable par tous les modules) ──────

_HEX_TO_INT = {
    "green": COLOR_GREEN, "red": COLOR_RED, "purple": COLOR_PURPLE,
    "orange": COLOR_ORANGE, "blue": COLOR_BLUE, "yellow": COLOR_YELLOW,
    "dark": COLOR_DARK,
}


def send_custom_alert(
    alert_type: str,
    title: str,
    message: str = "",
    *,
    ticker: str = "",
    color: str = "#7c3aed",
    fields: list[dict] | None = None,
    data: dict | None = None,
    persist: bool = True,
) -> bool:
    """
    Envoi générique d'une alerte : Discord (embed) + dashboard (SQLite alert_db).
    Utilisé par whale_tracker et tout futur module.

    Args:
        alert_type : catégorie ("WHALE", "CONGRESS", …) — sert au filtrage dashboard
        title      : titre de l'embed
        message    : description
        ticker     : symbole concerné (optionnel)
        color      : "#rrggbb" ou nom ("purple", "green"…)
        fields     : liste d'embeds fields Discord [{name, value, inline}]
        data       : payload brut conservé en base
        persist    : si True, enregistre dans alert_db (dashboard)
    """
    # Couleur : accepte "#rrggbb" ou un nom
    if isinstance(color, str) and color.startswith("#"):
        try:
            color_int = int(color.lstrip("#"), 16)
        except ValueError:
            color_int = COLOR_PURPLE
        color_hex = color
    else:
        color_int = _HEX_TO_INT.get(str(color).lower(), COLOR_PURPLE)
        color_hex = "#%06x" % color_int

    embed = {"title": title, "color": color_int}
    if message:
        embed["description"] = message
    if fields:
        embed["fields"] = fields
    embed["footer"] = {"text": f"Market Agent — {alert_type} | Pas un conseil financier"}

    ok = _post([embed])

    if persist:
        try:
            _log_alerts_batch([{
                "ts":      datetime.now().isoformat(timespec="seconds"),
                "type":    alert_type,
                "ticker":  ticker or "",
                "title":   title,
                "message": message,
                "color":   color_hex,
                "data":    data or {},
            }])
        except Exception as e:
            print(f"[ALERT DB] {e}")

    return ok


# ── Formatters ───────────────────────────────────────────────

def _price_embed(a: dict) -> dict:
    color = COLOR_GREEN if a["direction"] == "HAUSSE" else COLOR_RED
    sign  = "+" if a["pct_change"] > 0 else ""
    return {
        "title": f"[PRIX] {'FORTE HAUSSE' if a['direction'] == 'HAUSSE' else 'FORTE BAISSE'} — {a['ticker']}",
        "color": color,
        "fields": [
            {"name": "Variation",           "value": f"**{sign}{a['pct_change']}%**", "inline": True},
            {"name": "Prix actuel",         "value": f"${a['price_now']}",            "inline": True},
            {"name": "Prix precedent (1h)", "value": f"${a['price_before']}",         "inline": True},
        ],
    }


def _volume_embed(a: dict) -> dict:
    return {
        "title": f"[WHALE] VOLUME ANORMAL — {a['ticker']}",
        "color": COLOR_PURPLE,
        "fields": [
            {"name": "Ratio volume",          "value": f"**{a['volume_ratio']}x** la moyenne", "inline": True},
            {"name": "Volume aujourd'hui",    "value": f"{a['current_volume']:,}",              "inline": True},
            {"name": "Volume moyen (20j)",    "value": f"{a['avg_volume']:,}",                  "inline": True},
            {"name": "Prix actuel",           "value": f"${a['current_price']}",                "inline": True},
            {"name": "Valeur totale echangee","value": f"${a['estimated_value']:,.0f}",          "inline": True},
        ],
    }


def _insider_embed(a: dict) -> dict:
    color = COLOR_GREEN if a["transaction"] == "ACHAT" else COLOR_RED
    label = "NOUVEL ACHAT INSIDER" if a["transaction"] == "ACHAT" else "NOUVELLE VENTE INSIDER"
    return {
        "title": f"[INSIDER] {label} — {a['ticker']}",
        "color": color,
        "fields": [
            {"name": "Personne", "value": a["insider"],              "inline": True},
            {"name": "Poste",    "value": a["position"],             "inline": True},
            {"name": "Type",     "value": f"**{a['transaction']}**", "inline": True},
            {"name": "Actions",  "value": f"{a['shares']:,}",        "inline": True},
            {"name": "Valeur",   "value": f"${a['value']:,}",        "inline": True},
            {"name": "Date",     "value": a["date"],                 "inline": True},
        ],
    }


def _cluster_embed(a: dict) -> dict:
    insiders_str = "\n".join(f"• {name}" for name in a["insiders"]) or "N/A"
    return {
        "title": f"[CLUSTER] {a['insider_count']} INSIDERS ACHETEURS — {a['ticker']}",
        "color": COLOR_GREEN,
        "description": (
            f"**{a['insider_count']} dirigeants differents** ont achete en {a['days_window']} jours\n"
            f"Signal historiquement tres fiable."
        ),
        "fields": [
            {"name": "Insiders",          "value": insiders_str,                  "inline": True},
            {"name": "Nb transactions",   "value": str(a["transaction_count"]),   "inline": True},
            {"name": "Valeur totale",     "value": f"${a['total_value']:,}",      "inline": True},
        ],
    }


def _vix_embed(a: dict) -> dict:
    color_map = {
        "VIX_SPIKE":       COLOR_RED,
        "VIX_COMPLAISANCE":COLOR_ORANGE,
        "VIX_PANIC":       COLOR_RED,
    }
    titles = {
        "VIX_SPIKE":       "SPIKE VIX — PANIQUE EN COURS",
        "VIX_COMPLAISANCE":"VIX BAS — RISQUE DE CORRECTION",
        "VIX_PANIC":       "VIX ELEVE — OPPORTUNITE CONTRARIANTE",
    }
    return {
        "title": f"[VIX] {titles.get(a['type'], 'ALERTE VIX')}",
        "color": color_map.get(a["type"], COLOR_ORANGE),
        "fields": [
            {"name": "VIX actuel",    "value": f"**{a['vix']}**",                          "inline": True},
            {"name": "Variation",     "value": f"{a['pct_change']:+.1f}%",                  "inline": True},
            {"name": "Regime marche", "value": f"**{a['regime']}**",                        "inline": True},
            {"name": "Analyse",       "value": a.get("message", ""),                        "inline": False},
        ],
    }


def _technical_embed(a: dict) -> dict:
    bullish_types = {"RSI_OVERSOLD", "MACD_BULLISH", "BOLLINGER_LOW", "GOLDEN_CROSS"}
    color = COLOR_GREEN if a["type"] in bullish_types else COLOR_RED
    labels = {
        "RSI_OVERSOLD":    "RSI SURVENTE",
        "RSI_OVERBOUGHT":  "RSI SURACHAT",
        "MACD_BULLISH":    "MACD HAUSSIER",
        "MACD_BEARISH":    "MACD BAISSIER",
        "BOLLINGER_HIGH":  "BOLLINGER HAUTE",
        "BOLLINGER_LOW":   "BOLLINGER BASSE",
        "GOLDEN_CROSS":    "GOLDEN CROSS",
        "DEATH_CROSS":     "DEATH CROSS",
    }
    fields = [
        {"name": "Prix actuel", "value": f"${a['price']}", "inline": True},
        {"name": "Signal",      "value": a.get("message", ""), "inline": False},
    ]
    if "rsi" in a:
        fields.insert(1, {"name": "RSI", "value": str(a["rsi"]), "inline": True})
    if "ma50" in a:
        fields.insert(1, {"name": "MA50 / MA200", "value": f"{a['ma50']} / {a['ma200']}", "inline": True})
    if "band" in a:
        fields.insert(1, {"name": "Bande Bollinger", "value": f"${a['band']}", "inline": True})

    return {
        "title": f"[TECHNIQUE] {labels.get(a['type'], a['type'])} — {a['ticker']}",
        "color": color,
        "fields": fields,
    }


def _concentration_embed(a: dict) -> dict:
    return {
        "title": "[MARCHE] CONCENTRATION ELEVEE — Magnificent 7 dominent",
        "color": COLOR_YELLOW,
        "description": a.get("message", ""),
        "fields": [
            {"name": "SPY (pondere)",    "value": f"{a['spy_perf']:+.2f}%", "inline": True},
            {"name": "RSP (equipondere)","value": f"{a['rsp_perf']:+.2f}%", "inline": True},
            {"name": "Ecart",            "value": f"{a['spread']:+.2f}%",   "inline": True},
        ],
    }


# ── Digests (1 embed groupé par catégorie — anti-spam, 11/06/2026) ──

def _price_digest(alerts: list[dict]) -> dict:
    ups = sorted((a for a in alerts if a["direction"] == "HAUSSE"),
                 key=lambda a: -a["pct_change"])
    downs = sorted((a for a in alerts if a["direction"] == "BAISSE"),
                   key=lambda a: a["pct_change"])
    fields = []
    if ups:
        fields.append({"name": f"📈 Hausses ({len(ups)})", "inline": True,
                       "value": "\n".join(f"**{a['ticker']}** {a['pct_change']:+.1f}% → ${a['price_now']}"
                                          for a in ups[:15])})
    if downs:
        fields.append({"name": f"📉 Baisses ({len(downs)})", "inline": True,
                       "value": "\n".join(f"**{a['ticker']}** {a['pct_change']:+.1f}% → ${a['price_now']}"
                                          for a in downs[:15])})
    strongest = max(alerts, key=lambda a: abs(a["pct_change"]))
    return {
        "title": f"[PRIX] {len(alerts)} mouvement(s) notable(s) vs marché",
        "color": COLOR_GREEN if strongest["pct_change"] > 0 else COLOR_RED,
        "fields": fields,
    }


def _volume_digest(alerts: list[dict]) -> dict:
    lines = [f"**{a['ticker']}** {a['volume_ratio']}x la moyenne "
             f"(~${a.get('estimated_value', 0):,.0f})"
             for a in sorted(alerts, key=lambda a: -a.get("volume_ratio", 0))[:12]]
    return {
        "title": f"[VOLUME] {len(alerts)} volume(s) anormal(aux)",
        "color": COLOR_PURPLE,
        "description": "\n".join(lines),
    }


def _technical_digest(alerts: list[dict]) -> dict:
    labels = {
        "RSI_OVERSOLD": "RSI survente", "RSI_OVERBOUGHT": "RSI surachat",
        "MACD_BULLISH": "MACD haussier", "MACD_BEARISH": "MACD baissier",
        "BOLLINGER_HIGH": "Bollinger haute", "BOLLINGER_LOW": "Bollinger basse",
        "GOLDEN_CROSS": "Golden Cross ✨", "DEATH_CROSS": "Death Cross ☠️",
    }
    by_type: dict[str, list[str]] = {}
    for a in alerts:
        by_type.setdefault(a["type"], []).append(a["ticker"])
    lines = [f"**{labels.get(t, t)}** : {', '.join(ticks)}"
             for t, ticks in by_type.items()]
    bullish = {"RSI_OVERSOLD", "MACD_BULLISH", "BOLLINGER_LOW", "GOLDEN_CROSS"}
    n_bull = sum(1 for a in alerts if a["type"] in bullish)
    return {
        "title": f"[TECHNIQUE] {len(alerts)} signal(aux) majeur(s)",
        "color": COLOR_GREEN if n_bull >= len(alerts) / 2 else COLOR_RED,
        "description": "\n".join(lines),
    }


def _insider_digest(alerts: list[dict]) -> dict:
    lines = [f"**{a['ticker']}** {a['transaction']} — {a.get('insider', '?')} "
             f"({a.get('position', '?')}) ${a.get('value', 0):,}"
             for a in sorted(alerts, key=lambda a: -a.get("value", 0))[:10]]
    n_buy = sum(1 for a in alerts if a.get("transaction") == "ACHAT")
    return {
        "title": f"[INSIDER] {len(alerts)} transaction(s) ({n_buy} achat(s))",
        "color": COLOR_GREEN if n_buy >= len(alerts) / 2 else COLOR_RED,
        "description": "\n".join(lines),
    }


def _regime_header(vix_data: dict, timestamp: str, total: int) -> dict:
    regime_colors = {
        "COMPLAISANCE": COLOR_ORANGE,
        "NORMAL":       COLOR_GREEN,
        "STRESS":       COLOR_ORANGE,
        "PANIQUE":      COLOR_RED,
        "CRASH":        COLOR_RED,
    }
    regime = vix_data["regime"] if vix_data else "INCONNU"
    vix    = vix_data["vix"]    if vix_data else "N/A"
    color  = regime_colors.get(regime, COLOR_DARK)
    return {
        "title": f"Alertes Marche Boursier — {timestamp}",
        "description": (
            f"**{total} alerte(s) detectee(s)**\n"
            f"Regime marche : **{regime}** | VIX : **{vix}**"
        ),
        "color": color,
        "footer": {"text": "Agent IA — Yahoo Finance | Pas un conseil financier"},
    }


# ── Envoi principal ──────────────────────────────────────────

def send_alerts(
    price_alerts:   list,
    volume_alerts:  list,
    insider_alerts: list,
    timestamp:      str,
    vix_data:       dict  = None,
    vix_alerts:     list  = None,
    technical_alerts: list = None,
    cluster_alerts:   list = None,
    concentration:    dict = None,
) -> bool:
    vix_alerts       = vix_alerts or []
    technical_alerts = technical_alerts or []
    cluster_alerts   = cluster_alerts or []

    # ── Tri Discord vs dashboard (config.NOTIFY) ─────────────
    # Les signaux techniques mineurs (MACD/Bollinger quotidiens) restent en
    # base pour le dashboard mais ne partent PAS sur Discord.
    try:
        from config import NOTIFY
    except Exception:
        NOTIFY = {"digest": False, "technical_discord": None}
    tech_whitelist = NOTIFY.get("technical_discord")
    tech_discord = ([a for a in technical_alerts if a.get("type") in set(tech_whitelist)]
                    if tech_whitelist is not None else list(technical_alerts))
    n_muted = len(technical_alerts) - len(tech_discord)

    total = sum(len(x) for x in [
        price_alerts, volume_alerts, insider_alerts,
        vix_alerts, tech_discord, cluster_alerts,
    ]) + (1 if concentration else 0)

    header = _regime_header(vix_data, timestamp, total)
    if n_muted:
        header["description"] += f"\n*+ {n_muted} signal(aux) mineur(s) sur le dashboard*"

    if NOTIFY.get("digest", False):
        # 1 embed groupé par catégorie — les événements rares restent unitaires
        embeds = [header]
        embeds += [_vix_embed(a) for a in vix_alerts]
        if price_alerts:
            embeds.append(_price_digest(price_alerts))
        if volume_alerts:
            embeds.append(_volume_digest(volume_alerts))
        embeds += [_cluster_embed(a) for a in cluster_alerts]
        if insider_alerts:
            embeds.append(_insider_digest(insider_alerts))
        if tech_discord:
            embeds.append(_technical_digest(tech_discord))
        if concentration:
            embeds.append(_concentration_embed(concentration))
    else:
        embeds = [header]
        embeds += [_vix_embed(a)          for a in vix_alerts]
        embeds += [_price_embed(a)        for a in price_alerts]
        embeds += [_volume_embed(a)       for a in volume_alerts]
        embeds += [_cluster_embed(a)      for a in cluster_alerts]
        embeds += [_insider_embed(a)      for a in insider_alerts]
        embeds += [_technical_embed(a)    for a in tech_discord]
        if concentration:
            embeds.append(_concentration_embed(concentration))

    # ── Sauvegarde locale (un seul I/O pour toutes les alertes) ─
    now_str = datetime.now().isoformat(timespec="seconds")
    _bullish = {"RSI_OVERSOLD", "MACD_BULLISH", "BOLLINGER_LOW", "GOLDEN_CROSS"}
    batch: list[dict] = []

    for a in vix_alerts:
        batch.append({"ts": now_str, "type": "VIX", "ticker": "",
                      "title": a.get("title", "[VIX]"),
                      "message": f"VIX {a.get('vix')} | régime {a.get('regime')}",
                      "color": "#f97316", "data": a})

    for a in price_alerts:
        clr  = "#3fb950" if a.get("direction") == "HAUSSE" else "#f85149"
        sign = "+" if a.get("pct_change", 0) > 0 else ""
        batch.append({"ts": now_str, "type": "PRIX", "ticker": a["ticker"],
                      "title": f"{'HAUSSE' if a.get('direction')=='HAUSSE' else 'BAISSE'} {a['ticker']}",
                      "message": f"{sign}{a.get('pct_change')}% → ${a.get('price_now')}",
                      "color": clr, "data": a})

    for a in volume_alerts:
        batch.append({"ts": now_str, "type": "VOLUME", "ticker": a["ticker"],
                      "title": f"Volume anormal {a['ticker']}",
                      "message": f"{a.get('volume_ratio')}x la moyenne | ${a.get('estimated_value', 0):,.0f}",
                      "color": "#7c3aed", "data": a})

    for a in cluster_alerts:
        batch.append({"ts": now_str, "type": "CLUSTER", "ticker": a["ticker"],
                      "title": f"Cluster {a['insider_count']} insiders {a['ticker']}",
                      "message": f"Total ${a.get('total_value', 0):,}",
                      "color": "#3fb950", "data": a})

    for a in insider_alerts:
        clr = "#3fb950" if a.get("transaction") == "ACHAT" else "#f85149"
        batch.append({"ts": now_str, "type": "INSIDER", "ticker": a["ticker"],
                      "title": f"Insider {a.get('transaction')} {a['ticker']}",
                      "message": f"{a.get('insider')} ({a.get('position')}) — ${a.get('value', 0):,}",
                      "color": clr, "data": a})

    for a in technical_alerts:
        clr = "#3fb950" if a.get("type") in _bullish else "#f85149"
        batch.append({"ts": now_str, "type": "TECHNIQUE", "ticker": a["ticker"],
                      "title": f"{a.get('type','?')} {a['ticker']}",
                      "message": a.get("message", ""),
                      "color": clr, "data": a})

    if concentration:
        batch.append({"ts": now_str, "type": "MARCHE", "ticker": "SPY/RSP",
                      "title": "Concentration élevée Magnificent 7",
                      "message": concentration.get("message", ""),
                      "color": "#eab308", "data": concentration})

    if batch:
        _log_alerts_batch(batch)

    # Rien d'important pour Discord (que des signaux mineurs) → pas d'envoi,
    # mais succès quand même : les alertes sont en base et marquées envoyées.
    if total == 0:
        return True
    return _post(embeds)
