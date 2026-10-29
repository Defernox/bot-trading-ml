"""
regime.py — Filtre de régime de marché (^GSPC + ^VIX), avec hystérésis.

Régime BRUT du jour (toutes conditions à la clôture) :
  BULL     : Close > SMA200 ET SMA50 > SMA200 ET VIX < 22
  NEUTRE   : Close > SMA200 ET (SMA50 < SMA200 OU 22 <= VIX < 28)
  RISK_OFF : Close < SMA200 OU VIX >= 28

Hystérésis anti-whipsaw : un changement de régime n'est CONFIRMÉ qu'après
N clôtures consécutives (config regime.hysteresis_days) remplissant les
conditions du nouveau régime. Chaque changement confirmé est logué avec les
valeurs des conditions.
"""

from __future__ import annotations

import logging

import pandas as pd

from momentum.cfg import get
from momentum.indicators import sma

log = logging.getLogger("momentum.regime")

BULL, NEUTRE, RISK_OFF = "BULL", "NEUTRE", "RISK_OFF"


def raw_regime(close: float, sma50: float, sma200: float, vix: float, cfg: dict) -> str:
    """Régime brut d'un jour. NaN sur une entrée → RISK_OFF (prudence)."""
    if any(pd.isna(x) for x in (close, sma50, sma200, vix)):
        return RISK_OFF
    vix_bull = float(get(cfg, "regime.vix_bull_max", 22.0))
    vix_off = float(get(cfg, "regime.vix_riskoff", 28.0))
    if close < sma200 or vix >= vix_off:
        return RISK_OFF
    if sma50 > sma200 and vix < vix_bull:
        return BULL
    return NEUTRE


def compute_regime_series(index_close: pd.Series, vix_close: pd.Series,
                          cfg: dict) -> pd.DataFrame:
    """
    Série historique du régime (pour le backtest et l'état courant).
    Retourne un DataFrame indexé par date : raw, regime (confirmé), exposure_cap.
    Aucun look-ahead : tout est calculé sur les clôtures <= J.
    """
    fast = int(get(cfg, "regime.sma_fast", 50))
    slow = int(get(cfg, "regime.sma_slow", 200))
    hyst = int(get(cfg, "regime.hysteresis_days", 3))
    caps = get(cfg, "regime.exposure_cap",
               {BULL: 1.0, NEUTRE: 0.6, RISK_OFF: 0.25})

    df = pd.DataFrame({"close": index_close})
    df["vix"] = vix_close.reindex(df.index).ffill()
    df["sma50"] = sma(df["close"], fast)
    df["sma200"] = sma(df["close"], slow)
    df["raw"] = [
        raw_regime(r.close, r.sma50, r.sma200, r.vix, cfg)
        for r in df.itertuples()
    ]

    confirmed: list[str] = []
    current = RISK_OFF      # prudent tant que la SMA200 n'existe pas
    streak_regime, streak = current, 0
    for date, row in df.iterrows():
        raw = row["raw"]
        if raw == current:
            streak_regime, streak = current, 0
        else:
            if raw == streak_regime:
                streak += 1
            else:
                streak_regime, streak = raw, 1
            if streak >= hyst:
                # DEBUG : c'est l'HISTORIQUE (recalculé à chaque appel) — en INFO il
                # remplissait 31 % du journal du bot ML (44 938 lignes).
                log.debug(
                    f"Régime {current} → {raw} confirmé le {date.date()} "
                    f"(close={row['close']:.0f} sma50={row['sma50']:.0f} "
                    f"sma200={row['sma200']:.0f} vix={row['vix']:.1f})"
                )
                current, streak = raw, 0
        confirmed.append(current)

    df["regime"] = confirmed
    df["exposure_cap"] = df["regime"].map(lambda r: float(caps.get(r, 0.25)))
    return df[["close", "vix", "sma50", "sma200", "raw", "regime", "exposure_cap"]]


def current_regime(cfg: dict, start: str = "2018-01-01",
                   completed_only: bool = False) -> dict:
    """Régime confirmé du jour (mode paper). Données indisponibles → RISK_OFF.
    completed_only=True : barres de séance TERMINÉES uniquement (bot ML, qui
    décide en séance sur la clôture de la veille, comme son backtest)."""
    from momentum.data_loader import load_ohlcv

    idx = load_ohlcv(get(cfg, "regime.index_symbol", "^GSPC"), start=start,
                     completed_only=completed_only)
    vix = load_ohlcv(get(cfg, "regime.vix_symbol", "^VIX"), start=start,
                     completed_only=completed_only)
    if idx is None or vix is None:
        log.warning("Données régime indisponibles → RISK_OFF par prudence")
        return {"regime": RISK_OFF, "exposure_cap": 0.25, "vix": None}
    series = compute_regime_series(idx["Close"], vix["Close"], cfg)
    last = series.iloc[-1]
    return {
        "date": series.index[-1].date().isoformat(),
        "regime": last["regime"],
        "raw": last["raw"],
        "exposure_cap": float(last["exposure_cap"]),
        "vix": round(float(last["vix"]), 2),
        "close": round(float(last["close"]), 2),
        "sma50": round(float(last["sma50"]), 2),
        "sma200": round(float(last["sma200"]), 2),
    }
