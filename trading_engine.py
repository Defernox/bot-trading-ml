"""
Moteur de trading automatique — Alpaca API
-------------------------------------------
Évalue les signaux du système de surveillance et exécute des ordres réels.

⚠️  RISQUE : Ce module peut perdre de l'argent réel.
    Commence TOUJOURS en mode paper (ALPACA_MODE=paper dans .env).
    Ne passe en live qu'après validation de la stratégie.
"""

import os
import json
from datetime import datetime
from dotenv import load_dotenv
import http_client
import requests
import yfinance as yf

load_dotenv()

ALPACA_API_KEY    = os.getenv("ALPACA_API_KEY", "")
ALPACA_SECRET_KEY = os.getenv("ALPACA_SECRET_KEY", "")
ALPACA_MODE       = os.getenv("ALPACA_MODE", "paper")   # "paper" ou "live"

from config import WATCHLISTS as _WATCHLISTS
_TICKER_TO_SECTOR: dict[str, str] = {
    ticker: sector
    for sector, tickers in _WATCHLISTS.items()
    for ticker in tickers
}

# Fail-safe : LIVE (argent réel) UNIQUEMENT si ALPACA_MODE == "live" explicite. Toute
# autre valeur (typo, vide, "Paper"…) reste en PAPER — un bot ne passe jamais en réel
# par accident. (Audit : avant, « ≠ paper → live » basculait sur la moindre erreur.)
_ALPACA_LIVE = ALPACA_MODE.strip().lower() == "live"
if ALPACA_MODE.strip().lower() not in ("paper", "live"):
    print(f"[trading_engine] ⚠️ ALPACA_MODE='{ALPACA_MODE}' inconnu → repli sur PAPER")
BASE_URL = "https://api.alpaca.markets" if _ALPACA_LIVE else "https://paper-api.alpaca.markets"

# ── Paramètres de risque ─────────────────────────────────────
RISK_PER_TRADE       = 0.02   # 2% du portefeuille par trade
STOP_LOSS_PCT        = 0.05   # Stop loss à -5%
TAKE_PROFIT_PCT      = 0.10   # Take profit à +10%
MIN_SCORE            = 4      # Score minimum de conviction
MAX_EXPOSURE_PCT     = 0.80   # Max 80% du portefeuille déployé
MAX_POSITION_PCT     = 0.10   # Max 10% sur un seul titre
MAX_SECTOR_POSITIONS = 3      # Max 3 positions par secteur

# Fichier de log des trades
from exploitation import chemins as _chemins  # noqa: E402
TRADE_LOG_FILE = str(_chemins.fichier_etat_racine("trade_log.json"))
AUTO_TRADE_FILE = str(_chemins.fichier_etat_racine("auto_trade.json"))

# Le log ne contient que 100 entrées (~30 Ko). Au-delà de 5 Mo le fichier est
# forcément corrompu/emballé (incident du 16/06 : 11 Go → MemoryError au json.load
# → page Ordres figée). On le traite comme vide pour repartir proprement.
_TRADE_LOG_MAX_BYTES = 5_000_000


def _trade_log_too_big() -> bool:
    try:
        return os.path.getsize(TRADE_LOG_FILE) > _TRADE_LOG_MAX_BYTES
    except OSError:
        return False


# ── Client Alpaca (via requests) ─────────────────────────────

def _alpaca_headers():
    return {
        "APCA-API-KEY-ID":     ALPACA_API_KEY,
        "APCA-API-SECRET-KEY": ALPACA_SECRET_KEY,
        "Content-Type":        "application/json",
    }


def get_market_clock():
    """Retourne l'état du marché Alpaca : is_open, next_open, next_close."""
    r = http_client.get(f"{BASE_URL}/v2/clock", headers=_alpaca_headers(), timeout=10)
    r.raise_for_status()
    return r.json()


def is_market_open() -> bool:
    """True si le marché NYSE/Nasdaq est actuellement ouvert."""
    try:
        clock = get_market_clock()
        return clock.get("is_open", False)
    except Exception:
        return False  # En cas de doute, on ne trade pas


def get_account():
    """Retourne les infos du compte Alpaca."""
    r = http_client.get(f"{BASE_URL}/v2/account", headers=_alpaca_headers(), timeout=10)
    r.raise_for_status()
    return r.json()


def get_positions():
    """Retourne les positions ouvertes."""
    r = http_client.get(f"{BASE_URL}/v2/positions", headers=_alpaca_headers(), timeout=10)
    r.raise_for_status()
    return r.json()


def get_orders(status="all", limit=20):
    """Retourne l'historique des ordres."""
    r = http_client.get(
        f"{BASE_URL}/v2/orders",
        headers=_alpaca_headers(),
        params={"status": status, "limit": limit},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()


def _refuser_si_arret(ticker: str, side: str) -> None:
    """Interrupteur d'arrêt (exploitation/interrupteur.py) : aucun ACHAT tant
    qu'il est actif ; les ventes (sorties) restent permises."""
    if str(side).lower() != "buy":
        return
    from exploitation import interrupteur
    arret = interrupteur.raison_arret()
    if arret:
        raise RuntimeError(f"Achat {ticker} refusé — interrupteur d'arrêt actif ({arret})")


def place_order(ticker: str, side: str, notional: float,
                stop_loss: float, take_profit: float,
                price: float | None = None) -> dict:
    """
    Passe un ordre market avec bracket (stop-loss + take-profit).
    side     : "buy" ou "sell"
    notional : montant en dollars à investir
    price    : prix connu (évite un double fetch si déjà récupéré par l'appelant)
    """
    _refuser_si_arret(ticker, side)
    # Utiliser le prix fourni ou le récupérer si absent
    if price is None:
        try:
            price = float(yf.Ticker(ticker).fast_info.last_price)
        except Exception:
            raise ValueError(f"Impossible de récupérer le prix de {ticker}")

    # Alpaca bracket orders : quantité entière obligatoire (parts fractionnaires interdites)
    qty = int(notional / price)
    if qty < 1:
        # Le budget ne couvre pas 1 action — refuser plutôt que de dépasser silencieusement
        raise ValueError(
            f"{ticker} : notional ${notional:.2f} insuffisant pour 1 action à ${price:.2f}. "
            f"Augmenter RISK_PER_TRADE ou exclure les titres trop chers."
        )

    payload = {
        "symbol":        ticker,
        "side":          side,
        "type":          "market",
        "time_in_force": "day",
        "qty":           str(qty),
        "order_class":   "bracket",
        "stop_loss":     {"stop_price":   str(round(stop_loss, 2))},
        "take_profit":   {"limit_price":  str(round(take_profit, 2))},
    }

    r = http_client.post(
        f"{BASE_URL}/v2/orders",
        headers=_alpaca_headers(),
        json=payload,
        timeout=10,
    )

    if not r.ok:
        raise requests.HTTPError(
            f"{r.status_code} — {r.json().get('message', r.text)}", response=r
        )
    return r.json()


def place_simple_order(ticker: str, side: str, notional: float) -> dict:
    """
    Ordre market SIMPLE (sans bracket) en notionnel — fractionnable.
    Utilisé pour le DCA passif (accumulation ETF) : un stop -8% n'aurait pas
    de sens sur une poche d'accumulation long terme.
    """
    _refuser_si_arret(ticker, side)
    payload = {
        "symbol":        ticker,
        "side":          side,
        "type":          "market",
        "time_in_force": "day",
        "notional":      str(round(notional, 2)),
    }
    r = http_client.post(
        f"{BASE_URL}/v2/orders",
        headers=_alpaca_headers(),
        json=payload,
        timeout=10,
    )
    if not r.ok:
        raise requests.HTTPError(
            f"{r.status_code} — {r.json().get('message', r.text)}", response=r
        )
    return r.json()


def close_position(ticker: str) -> dict:
    """Ferme une position existante."""
    r = requests.delete(
        f"{BASE_URL}/v2/positions/{ticker}",
        headers=_alpaca_headers(),
        timeout=10,
    )
    r.raise_for_status()
    return r.json()


# ── Évaluation des signaux ───────────────────────────────────

SIGNAL_SCORES = {
    # Signaux haussiers (BUY)
    "PRIX_HAUSSE":       +2,
    "VOLUME_WHALE":      +1,   # neutre — confirme la direction principale
    "MACD_BULLISH":      +3,
    "RSI_OVERSOLD":      +3,   # forte survente = rebond probable
    "BOLLINGER_LOW":     +2,   # prix sous la bande basse = survente technique
    "GOLDEN_CROSS":      +4,   # signal long terme très fort
    "INSIDER_ACHAT":     +3,
    "INSIDER_CLUSTER":   +5,   # signal le plus fiable historiquement
    "VIX_PANIC":         +3,   # marché en panique = opportunité contrarian

    # Signaux baissiers (SELL)
    "PRIX_BAISSE":       -2,
    "MACD_BEARISH":      -3,
    "RSI_OVERBOUGHT":    -3,
    "BOLLINGER_HIGH":    -2,
    "DEATH_CROSS":       -4,
    "INSIDER_VENTE":     -2,
    "VIX_COMPLAISANCE":  -1,
    "VIX_SPIKE":         -2,   # spike soudain = danger
}


def _alert_to_signal_key(alert: dict) -> str | None:
    """Convertit une alerte en clé de score."""
    t = alert.get("type", "")
    if t == "PRIX":
        return "PRIX_HAUSSE" if alert.get("direction") == "HAUSSE" else "PRIX_BAISSE"
    if t == "INSIDER":
        return "INSIDER_ACHAT" if alert.get("transaction") == "ACHAT" else "INSIDER_VENTE"
    return t if t in SIGNAL_SCORES else None


def evaluate_signals(alerts: list[dict]) -> dict[str, int]:
    """
    Regroupe les alertes par ticker et calcule un score de conviction.
    Retourne {ticker: score} — positif = BUY, négatif = SELL.
    """
    scores: dict[str, int] = {}
    for alert in alerts:
        ticker = alert.get("ticker")
        if not ticker:
            continue
        key = _alert_to_signal_key(alert)
        if key:
            scores[ticker] = scores.get(ticker, 0) + SIGNAL_SCORES[key]
    return scores


# ── Validation IA via Ollama ────────────────────────────────

OLLAMA_URL   = "http://localhost:11434/api/chat"
OLLAMA_MODEL = "llama3.2"


def ask_ollama_trade(ticker: str, score: int, alerts: list[dict], price: float) -> tuple[str, str]:
    """
    Soumet les alertes à Ollama et demande BUY / SELL / WAIT.
    Retourne (decision, justification).
    La décision de l'IA est le dernier verrou avant l'ordre réel.
    """
    # Résumé des alertes pour ce ticker
    alert_lines = []
    for a in alerts:
        if a.get("ticker") != ticker:
            continue
        t = a.get("type", "")
        if t == "PRIX":
            alert_lines.append(f"- Variation prix : {a.get('direction')} {a.get('pct_change')}%")
        elif t == "VOLUME_WHALE":
            alert_lines.append(f"- Volume anormal : {a.get('volume_ratio')}x la moyenne")
        elif t == "INSIDER":
            alert_lines.append(f"- Insider {a.get('transaction')} : {a.get('insider')} (${a.get('value', 0):,})")
        elif t == "INSIDER_CLUSTER":
            alert_lines.append(f"- Cluster insiders : {a.get('insider_count')} dirigeants acheteurs")
        elif t in ("MACD_BULLISH", "MACD_BEARISH", "RSI_OVERSOLD", "RSI_OVERBOUGHT",
                   "GOLDEN_CROSS", "DEATH_CROSS", "BOLLINGER_HIGH", "BOLLINGER_LOW"):
            alert_lines.append(f"- Signal technique : {t} — {a.get('message', '')}")
        elif t.startswith("VIX"):
            alert_lines.append(f"- VIX : {a.get('message', '')}")

    alerts_text = "\n".join(alert_lines) if alert_lines else "Signaux multiples détectés"
    direction   = "ACHAT (BUY)" if score > 0 else "VENTE (SELL)"

    prompt = (
        f"Ticker : {ticker}\n"
        f"Prix actuel : ${price}\n"
        f"Score de conviction : {score:+d} (positif = haussier, négatif = baissier)\n"
        f"Signaux détectés :\n{alerts_text}\n\n"
        f"Le système de scoring suggère un {direction}.\n\n"
        f"En tant qu'analyste financier senior, confirmes-tu ce signal ?\n"
        f"Réponds OBLIGATOIREMENT par l'un de ces mots en première ligne : BUY, SELL ou WAIT\n"
        f"Puis explique ta décision en 2-3 phrases maximum."
    )

    payload = {
        "model":  OLLAMA_MODEL,
        "stream": False,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Tu es un trader algorithmique expert. Tu valides ou invalides des signaux de trading. "
                    "Ta première ligne doit TOUJOURS être exactement BUY, SELL ou WAIT. "
                    "Sois conservateur : en cas de doute, réponds WAIT."
                ),
            },
            {"role": "user", "content": prompt},
        ],
    }

    try:
        r    = http_client.post(OLLAMA_URL, json=payload, timeout=60)
        text = r.json()["message"]["content"].strip()
        first_line = text.split("\n")[0].strip().upper()

        if "BUY"  in first_line: decision = "BUY"
        elif "SELL" in first_line: decision = "SELL"
        else:                      decision = "WAIT"

        justification = "\n".join(text.split("\n")[1:]).strip()
        print(f"[IA] {ticker} → {decision} | {justification[:100]}")
        return decision, justification

    except Exception as e:
        print(f"[IA] Erreur Ollama pour {ticker} : {e} — WAIT par défaut")
        return "WAIT", "Erreur Ollama"


# ── Exécution automatique ────────────────────────────────────

def is_auto_trade_enabled() -> bool:
    if not os.path.exists(AUTO_TRADE_FILE):
        return False
    try:
        with open(AUTO_TRADE_FILE, encoding="utf-8") as f:
            return json.load(f).get("enabled", False)
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return False


def set_auto_trade(enabled: bool):
    from safe_json import dump_atomic
    dump_atomic(AUTO_TRADE_FILE,
                {"enabled": enabled, "updated": datetime.now().isoformat()})


def log_trade(ticker: str, side: str, notional: float, score: int, order: dict, ia_reason: str = ""):
    logs = []
    if os.path.exists(TRADE_LOG_FILE) and not _trade_log_too_big():
        try:
            with open(TRADE_LOG_FILE, encoding="utf-8") as f:
                logs = json.load(f)
            if not isinstance(logs, list):
                logs = []
        except (json.JSONDecodeError, UnicodeDecodeError, OSError, MemoryError):
            logs = []   # repart proprement si le fichier est corrompu/trop gros
    logs.insert(0, {
        "date":      datetime.now().isoformat(),
        "ticker":    ticker,
        "side":      side,
        "notional":  notional,
        "score":     score,
        "order_id":  order.get("id", ""),
        "mode":      ALPACA_MODE,
        "ia_reason": ia_reason,
    })
    from safe_json import dump_atomic
    dump_atomic(TRADE_LOG_FILE, logs[:100], indent=2)  # garder les 100 derniers


def auto_execute(alerts: list[dict]) -> list[dict]:
    """
    Évalue les alertes et exécute des trades si le score dépasse le seuil.
    Appelé automatiquement par main.py si auto_trade est activé.
    Retourne la liste des trades exécutés.
    """
    if not is_auto_trade_enabled():
        return []
    if not ALPACA_API_KEY or not ALPACA_SECRET_KEY:
        print("[TRADING] Clés Alpaca manquantes dans .env")
        return []

    # Vérification horaire de marché — pas d'ordre hors séance
    if not is_market_open():
        try:
            clock = get_market_clock()
            next_open = clock.get("next_open", "?")[:16].replace("T", " ")
            print(f"[TRADING] Marché FERMÉ — prochaine ouverture : {next_open} ET. Ordres ignorés.")
        except Exception:
            print("[TRADING] Marché FERMÉ — ordres ignorés.")
        return []

    executed = []
    try:
        account      = get_account()
        cash         = float(account.get("cash", 0))
        portfolio_val= float(account.get("portfolio_value", cash))
        positions    = {p["symbol"]: p for p in get_positions()}

        # ── Calcul exposition et concentration sectorielle ───
        deployed = sum(
            abs(float(p.get("market_value", 0))) for p in positions.values()
        )
        exposure_pct = deployed / portfolio_val if portfolio_val > 0 else 0

        # Mapping ticker → secteur (pré-calculé au chargement du module)
        sector_counts = {}
        for sym in positions:
            sec = _TICKER_TO_SECTOR.get(sym, "autre")
            sector_counts[sec] = sector_counts.get(sec, 0) + 1

        print(f"[TRADING] Exposition : {exposure_pct:.0%} | Positions : {len(positions)} | Cash : ${cash:,.0f}")

        scores = evaluate_signals(alerts)

        for ticker, score in sorted(scores.items(), key=lambda x: abs(x[1]), reverse=True):
            if abs(score) < MIN_SCORE:
                continue

            try:
                price = float(yf.Ticker(ticker).fast_info.last_price)
            except Exception:
                continue

            if score >= MIN_SCORE and ticker not in positions:
                # ── Garde-fous risque avant consultation IA ──
                if exposure_pct >= MAX_EXPOSURE_PCT:
                    print(f"[TRADING] {ticker} — exposition max {MAX_EXPOSURE_PCT:.0%} atteinte, skip")
                    continue

                sector = _TICKER_TO_SECTOR.get(ticker, "autre")
                if sector_counts.get(sector, 0) >= MAX_SECTOR_POSITIONS:
                    print(f"[TRADING] {ticker} — secteur '{sector}' saturé ({MAX_SECTOR_POSITIONS} positions), skip")
                    continue

                # Notional basé sur le cash courant (décrémenté à chaque trade)
                notional = round(min(
                    cash * RISK_PER_TRADE,              # % du portefeuille
                    portfolio_val * MAX_POSITION_PCT,   # plafond par titre
                ), 2)
                min_cost = price  # coût d'au moins 1 action
                if notional < min_cost:
                    print(f"[TRADING] {ticker} — budget ${notional:.0f} < prix ${price:.2f}, skip "
                          f"(augmenter RISK_PER_TRADE ou MAX_POSITION_PCT)")
                    continue

                # Validation IA
                decision, justification = ask_ollama_trade(ticker, score, alerts, price)
                if decision != "BUY":
                    print(f"[TRADING] {ticker} — IA dit {decision}, ordre annulé")
                    continue

                # stop/take-profit et qty calculés depuis le MÊME prix (C4)
                stop_loss   = round(price * (1 - STOP_LOSS_PCT), 2)
                take_profit = round(price * (1 + TAKE_PROFIT_PCT), 2)
                try:
                    # price transmis à place_order → pas de second fetch (C4)
                    order = place_order(ticker, "buy", notional, stop_loss, take_profit, price=price)
                    log_trade(ticker, "buy", notional, score, order, justification)
                    executed.append({"ticker": ticker, "side": "buy", "score": score,
                                     "notional": notional, "ia": justification})
                    # Mise à jour compteurs en mémoire (C2 : cash décrémenté)
                    cash         -= notional
                    exposure_pct += notional / portfolio_val
                    sector_counts[sector] = sector_counts.get(sector, 0) + 1
                    positions[ticker] = {}
                    print(f"[TRADING] ✅ BUY {ticker} — ${notional:.0f} | score={score} | secteur={sector} | cash restant: ${cash:,.0f}")
                except Exception as e:
                    print(f"[TRADING] Erreur BUY {ticker} : {e}")

            elif score <= -MIN_SCORE and ticker in positions:
                # Validation IA avant de vendre
                decision, justification = ask_ollama_trade(ticker, score, alerts, price)
                if decision != "SELL":
                    print(f"[TRADING] {ticker} — IA dit {decision}, clôture annulée")
                    continue

                try:
                    order = close_position(ticker)
                    log_trade(ticker, "sell", 0, score, order, justification)
                    executed.append({"ticker": ticker, "side": "sell", "score": score, "ia": justification})
                    print(f"[TRADING] SELL {ticker} — score={score} | IA confirmé")
                except Exception as e:
                    print(f"[TRADING] Erreur SELL {ticker} : {e}")

    except Exception as e:
        print(f"[TRADING] Erreur générale : {e}")

    return executed


def get_trade_log() -> list:
    if not os.path.exists(TRADE_LOG_FILE):
        return []
    if _trade_log_too_big():
        # Fichier emballé (>5 Mo) → ne PAS tenter de le charger (MemoryError /
        # gel). On le réinitialise pour que le prochain log_trade reparte sain.
        try:
            from safe_json import dump_atomic
            dump_atomic(TRADE_LOG_FILE, [])
        except Exception:
            pass
        return []
    try:
        with open(TRADE_LOG_FILE, encoding="utf-8") as f:   # cp1252 par défaut sous Windows
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, UnicodeDecodeError, OSError, MemoryError):
        return []   # fichier corrompu/illisible → liste vide plutôt que crash
