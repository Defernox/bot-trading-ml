"""
check_api_keys_live.py — Vérifie que chaque clé API optionnelle FONCTIONNE
===========================================================================
Fait 1 requête réelle minimale par service et affiche OK/ERREUR.
N'affiche JAMAIS la valeur des clés.

Usage : venv\\Scripts\\python.exe check_api_keys_live.py
"""

from __future__ import annotations

import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import requests

from api_keys import get, is_configured

TIMEOUT = 15


def _check(name: str, fn) -> bool:
    try:
        detail = fn()
        print(f"  [OK]     {name:22} {detail}")
        return True
    except Exception as e:
        print(f"  [ERREUR] {name:22} {e}")
        return False


def check_alphavantage() -> str:
    r = requests.get(
        "https://www.alphavantage.co/query",
        params={"function": "GLOBAL_QUOTE", "symbol": "AAPL",
                "apikey": get("ALPHAVANTAGE_API_KEY")},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    j = r.json()
    if "Error Message" in j or "Information" in j and "Global Quote" not in j:
        raise RuntimeError(j.get("Information", j.get("Error Message", "réponse inattendue"))[:120])
    px = j.get("Global Quote", {}).get("05. price")
    if not px:
        raise RuntimeError(f"pas de prix dans la réponse : {str(j)[:120]}")
    return f"AAPL = ${float(px):.2f}"


def check_polygon() -> str:
    r = requests.get(
        "https://api.polygon.io/v2/aggs/ticker/AAPL/prev",
        params={"apiKey": get("POLYGON_API_KEY")},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    j = r.json()
    if j.get("status") not in ("OK", "DELAYED") or not j.get("results"):
        raise RuntimeError(str(j)[:120])
    c = j["results"][0]["c"]
    return f"AAPL clôture veille = ${c:.2f} ({j['status']})"


def check_newsapi() -> str:
    r = requests.get(
        "https://newsapi.org/v2/top-headlines",
        params={"category": "business", "language": "en", "pageSize": 3},
        headers={"X-Api-Key": get("NEWSAPI_KEY")},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    j = r.json()
    if j.get("status") != "ok":
        raise RuntimeError(str(j)[:120])
    return f"{j.get('totalResults', 0)} articles business dispo"


def check_fred() -> str:
    r = requests.get(
        "https://api.stlouisfed.org/fred/series/observations",
        params={"series_id": "DGS10", "api_key": get("FRED_API_KEY"),
                "file_type": "json", "limit": 1, "sort_order": "desc"},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    obs = r.json().get("observations", [])
    if not obs:
        raise RuntimeError("aucune observation")
    return f"Taux 10Y = {obs[0]['value']}% ({obs[0]['date']})"


def check_fmp() -> str:
    # ⚠️ Comptes FMP récents : SEULS les endpoints /stable/ sont accessibles
    # (les /api/v3/ historiques renvoient 403 Forbidden).
    r = requests.get(
        "https://financialmodelingprep.com/stable/profile",
        params={"symbol": "AAPL", "apikey": get("FMP_API_KEY")},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    j = r.json()
    if isinstance(j, dict) and "Error Message" in j:
        raise RuntimeError(j["Error Message"][:120])
    if not isinstance(j, list) or not j:
        raise RuntimeError(f"réponse inattendue : {str(j)[:120]}")
    return f"AAPL profil OK (cap. {j[0].get('marketCap', 0)/1e12:.2f} T$)"


CHECKS = [
    ("ALPHAVANTAGE_API_KEY", "Alpha Vantage", check_alphavantage),
    ("POLYGON_API_KEY",      "Polygon.io",    check_polygon),
    ("NEWSAPI_KEY",          "NewsAPI",       check_newsapi),
    ("FRED_API_KEY",         "FRED",          check_fred),
    ("FMP_API_KEY",          "FMP",           check_fmp),
]


def main() -> int:
    print("=" * 60)
    print("  Vérification LIVE des clés API optionnelles")
    print("=" * 60)
    failures = 0
    for key_id, name, fn in CHECKS:
        if not is_configured(key_id):
            print(f"  [ABSENT] {name:22} ({key_id} non renseignée)")
            continue
        if not _check(name, fn):
            failures += 1
    print("-" * 60)
    print("  Toutes les clés répondent ✅" if failures == 0
          else f"  {failures} clé(s) en erreur — voir ci-dessus")
    return failures


if __name__ == "__main__":
    sys.exit(main())
