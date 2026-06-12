"""
Surveillance du VIX et de la concentration du marche via yfinance.
(Les indices et candles historiques sont payants sur Finnhub)
"""

import yfinance as yf
from config import THRESHOLDS


def get_vix_regime() -> dict | None:
    """Recupere le niveau VIX et classe le regime de marche."""
    try:
        data = yf.Ticker("^VIX").history(period="5d", interval="1d")
        if data.empty or len(data) < 2:
            return None

        current    = round(float(data["Close"].iloc[-1]), 2)
        previous   = round(float(data["Close"].iloc[-2]), 2)
        pct_change = round(((current - previous) / previous) * 100, 2)

        if current < THRESHOLDS["vix_low"]:
            regime = "COMPLAISANCE"
        elif current < THRESHOLDS["vix_stress"]:
            regime = "NORMAL"
        elif current < THRESHOLDS["vix_panic"]:
            regime = "STRESS"
        elif current < THRESHOLDS["vix_crash"]:
            regime = "PANIQUE"
        else:
            regime = "CRASH"

        return {
            "vix":        current,
            "vix_prev":   previous,
            "vix_change": pct_change,
            "regime":     regime,
        }
    except Exception as e:
        print(f"[VIX ERROR] {e}")
        return None


def check_vix_alerts(vix_data: dict) -> list[dict]:
    """Genere des alertes selon le niveau et le mouvement du VIX."""
    if not vix_data:
        return []

    alerts = []
    vix    = vix_data["vix"]
    pct    = vix_data["vix_change"]
    regime = vix_data["regime"]

    if pct >= THRESHOLDS["vix_spike_pct"]:
        alerts.append({
            "type": "VIX_SPIKE", "vix": vix, "pct_change": pct, "regime": regime,
            "message": f"Spike VIX +{pct}% en 1 seance — panique en cours",
        })
    elif vix >= THRESHOLDS["vix_panic"]:
        # elif : ne pas doubler l'alerte si c'est deja un spike
        alerts.append({
            "type": "VIX_PANIC", "vix": vix, "pct_change": pct, "regime": regime,
            "message": f"VIX a {vix} — zone de panique, opportunite contrariante potentielle",
        })

    if vix < THRESHOLDS["vix_low"]:
        alerts.append({
            "type": "VIX_COMPLAISANCE", "vix": vix, "pct_change": pct, "regime": regime,
            "message": f"VIX a {vix} — marche trop calme, risque de correction eleve",
        })

    return alerts


def check_market_concentration() -> dict | None:
    """
    Compare SPY (pondere capi) vs RSP (equipondere) sur 3 mois via yfinance.
    Ecart > 10% = marche porte par peu d'actions = signal de fragilite.
    """
    try:
        spy = yf.Ticker("SPY").history(period="3mo", interval="1d")
        rsp = yf.Ticker("RSP").history(period="3mo", interval="1d")

        if spy.empty or rsp.empty or len(spy) < 10 or len(rsp) < 10:
            return None

        spy_perf = round(((spy["Close"].iloc[-1] / spy["Close"].iloc[0]) - 1) * 100, 2)
        rsp_perf = round(((rsp["Close"].iloc[-1] / rsp["Close"].iloc[0]) - 1) * 100, 2)
        spread   = round(spy_perf - rsp_perf, 2)

        if abs(spread) >= THRESHOLDS["concentration_spread"]:
            return {
                "type":     "CONCENTRATION",
                "spy_perf": spy_perf,
                "rsp_perf": rsp_perf,
                "spread":   spread,
                "message": (
                    f"Marche tres concentre : SPY {spy_perf:+.1f}% vs RSP {rsp_perf:+.1f}% "
                    f"(ecart {spread:+.1f}% sur 3 mois) — Magnificent 7 dominent, signal de fragilite"
                ),
            }
        return None
    except Exception as e:
        print(f"[CONCENTRATION ERROR] {e}")
        return None
