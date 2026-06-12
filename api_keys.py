"""
api_keys.py — Registre central des clés API et services externes
=================================================================
Source unique de vérité pour toutes les intégrations.

Objectif : l'utilisateur n'a qu'à coller ses clés dans .env, et tout
le système (monitors, dashboard, whale tracker) les détecte et s'active
automatiquement. Aucune clé manquante ne fait planter le bot.

Sécurité :
  - `status()` ne renvoie JAMAIS la valeur d'une clé, seulement un booléen
    "configured" + des métadonnées publiques (nom, lien d'inscription…).
  - Les valeurs ne sont lues que par `get()` (usage interne aux modules).

Usage :
    from api_keys import get, is_configured, status

    if is_configured("FMP_API_KEY"):
        key = get("FMP_API_KEY")
        ...
"""

from __future__ import annotations

import os
from dotenv import load_dotenv

load_dotenv()

# ── Catalogue des intégrations ───────────────────────────────────────────────
# category : "core" (indispensable), "trading", "data" (enrichissement),
#            "whales" (suivi institutionnel), "notif" (notifications)
# required : True = le bot perd une fonction majeure sans cette clé
#            False = enrichissement optionnel, dégradation transparente

REGISTRY: list[dict] = [
    # ── Core ──────────────────────────────────────────────────────────────
    {
        "id":       "FINNHUB_API_KEY",
        "name":     "Finnhub",
        "purpose":  "Prix temps réel + transactions insiders (SEC Form 4)",
        "url":      "https://finnhub.io/register",
        "tier":     "Gratuit — 60 req/min",
        "category": "core",
        "required": True,
    },
    {
        "id":       "DISCORD_WEBHOOK_URL",
        "name":     "Discord Webhook",
        "purpose":  "Envoi des alertes sur ton salon Discord",
        "url":      "https://support.discord.com/hc/fr/articles/228383668",
        "tier":     "Gratuit",
        "category": "notif",
        "required": True,
    },

    # ── Trading ───────────────────────────────────────────────────────────
    {
        "id":       "ALPACA_API_KEY",
        "name":     "Alpaca (clé)",
        "purpose":  "Trading actions/ETF US + flux prix WebSocket",
        "url":      "https://app.alpaca.markets/signup",
        "tier":     "Gratuit — paper trading illimité",
        "category": "trading",
        "required": True,
    },
    {
        "id":       "ALPACA_SECRET_KEY",
        "name":     "Alpaca (secret)",
        "purpose":  "Clé secrète Alpaca (paire avec ALPACA_API_KEY)",
        "url":      "https://app.alpaca.markets/signup",
        "tier":     "Gratuit",
        "category": "trading",
        "required": True,
    },

    # ── Data / enrichissement (optionnel) ─────────────────────────────────
    {
        "id":       "FRED_API_KEY",
        "name":     "FRED (Réserve Fédérale)",
        "purpose":  "Données macro : taux, spread 10Y-2Y, VIX, CPI → features ML",
        "url":      "https://fred.stlouisfed.org/docs/api/api_key.html",
        "tier":     "Gratuit",
        "category": "data",
        "required": False,
    },
    {
        "id":       "ALPHAVANTAGE_API_KEY",
        "name":     "Alpha Vantage",
        "purpose":  "Fondamentaux, résultats trimestriels, données sectorielles",
        "url":      "https://www.alphavantage.co/support/#api-key",
        "tier":     "Gratuit — 25 req/jour",
        "category": "data",
        "required": False,
    },
    {
        "id":       "NEWSAPI_KEY",
        "name":     "NewsAPI",
        "purpose":  "Flux d'actualités multi-sources (au-delà de Yahoo)",
        "url":      "https://newsapi.org/register",
        "tier":     "Gratuit — 100 req/jour",
        "category": "data",
        "required": False,
    },
    {
        "id":       "POLYGON_API_KEY",
        "name":     "Polygon.io",
        "purpose":  "Données de marché haute qualité (agrégats, trades, quotes)",
        "url":      "https://polygon.io/dashboard/signup",
        "tier":     "Gratuit — 5 req/min",
        "category": "data",
        "required": False,
    },

    # ── Whales / suivi institutionnel (optionnel) ─────────────────────────
    {
        "id":       "FMP_API_KEY",
        "name":     "Financial Modeling Prep",
        "purpose":  "Dépôts 13F des grands fonds (holdings institutionnels)",
        "url":      "https://site.financialmodelingprep.com/developer/docs",
        "tier":     "Gratuit — 250 req/jour",
        "category": "whales",
        "required": False,
    },
    {
        "id":       "QUIVER_API_KEY",
        "name":     "Quiver Quantitative",
        "purpose":  "Trades du Congrès US, lobbying, whales alternatifs",
        "url":      "https://www.quiverquant.com/api/",
        "tier":     "Freemium",
        "category": "whales",
        "required": False,
    },
    {
        "id":       "SEC_EDGAR_USER_AGENT",
        "name":     "SEC EDGAR (User-Agent)",
        "purpose":  "Dépôts 13F officiels SEC (gratuit, sans clé). "
                    "Renseigne juste 'Nom email' comme User-Agent requis.",
        "url":      "https://www.sec.gov/os/accessing-edgar-data",
        "tier":     "Gratuit — 10 req/s",
        "category": "whales",
        "required": False,
    },

    # ── Interactive Brokers (optionnel) ──────────────────────────────────
    {
        "id":       "IBKR_HOST",
        "name":     "IB Gateway (host)",
        "purpose":  "Adresse IB Gateway/TWS pour actions EU et Forex",
        "url":      "https://www.interactivebrokers.com/en/trading/ibgateway.php",
        "tier":     "Compte IB requis — paper/live",
        "category": "trading",
        "required": False,
    },

    # ── IA (optionnel) ────────────────────────────────────────────────────
    {
        "id":       "ANTHROPIC_API_KEY",
        "name":     "Anthropic Claude",
        "purpose":  "Analyse IA avancée (alternative à Ollama local)",
        "url":      "https://console.anthropic.com/settings/keys",
        "tier":     "Payant à l'usage",
        "category": "data",
        "required": False,
    },
]

# Index rapide par id
_BY_ID = {entry["id"]: entry for entry in REGISTRY}


# ── API publique ─────────────────────────────────────────────────────────────

def get(key_id: str, default: str = "") -> str:
    """Retourne la valeur de la clé depuis l'environnement (usage interne)."""
    return os.getenv(key_id, default)


def is_configured(key_id: str) -> bool:
    """True si la clé est renseignée dans .env (non vide)."""
    return bool(os.getenv(key_id, "").strip())


def status() -> list[dict]:
    """
    Statut public de toutes les intégrations — SANS jamais exposer les valeurs.
    Chaque entrée : {id, name, purpose, url, tier, category, required, configured}.
    """
    out = []
    for entry in REGISTRY:
        out.append({**entry, "configured": is_configured(entry["id"])})
    return out


def summary() -> dict:
    """Compteurs agrégés pour le dashboard."""
    st = status()
    return {
        "total":            len(st),
        "configured":       sum(1 for s in st if s["configured"]),
        "required_missing": [s["id"] for s in st if s["required"] and not s["configured"]],
        "by_category":      sorted({s["category"] for s in st}),
    }


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print("=" * 70)
    print("  Registre des cles API - statut")
    print("=" * 70)
    for s in status():
        mark = "[x]" if s["configured"] else "[ ]"
        req  = "REQUIS" if s["required"] else "option"
        print(f"  {mark} ({req}) {s['name']:28} {s['id']}")
    sm = summary()
    print("-" * 70)
    print(f"  {sm['configured']}/{sm['total']} configurees")
    if sm["required_missing"]:
        print(f"  /!\\ Cles requises manquantes : {', '.join(sm['required_missing'])}")
    else:
        print("  OK - Toutes les cles requises sont presentes")
