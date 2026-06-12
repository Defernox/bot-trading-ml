"""
signals.py — Setups d'entrée A (pullback en tendance) et B (breakout).

Scan quotidien de la watchlist APRÈS la clôture J ; exécution à l'ouverture
J+1 (jamais au prix qui a généré le signal). Un seul setup par titre ; en cas
d'excès de signaux vs slots, l'appelant priorise par score momentum (§6).
Le gap d'ouverture > 4 % vs la clôture du signal annule l'ordre (vérifié par
le moteur au moment de l'exécution).
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from momentum.cfg import get


@dataclass
class Signal:
    ticker: str
    date: pd.Timestamp          # jour de la clôture qui a généré le signal
    setup: str                  # "A" ou "B"
    signal_close: float         # clôture J (référence pour la règle de gap)
    atr14: float                # ATR au signal (pour stop initial)
    mom_score: float            # pour l'arbitrage entre signaux


def setup_a(df: pd.DataFrame, date: pd.Timestamp, cfg: dict) -> bool:
    """
    Setup A — Pullback en tendance :
      - structure EMA20 > EMA50 > EMA200 ;
      - le prix a touché/approché (< 1 ATR) la zone EMA20–EMA50 dans les 5 derniers jours ;
      - RSI(14) passé sous 45 puis re-cassé 50 à la hausse ;
      - déclencheur : clôture > plus haut de la veille ET hist. MACD croissant sur 2 jours.
    """
    hist = df.loc[:date]
    look = int(get(cfg, "signals.a_pullback_lookback", 5))
    if len(hist) < 220 or hist.index[-1] != date:
        return False
    row = hist.iloc[-1]
    if any(pd.isna(row.get(k)) for k in ("ema20", "ema50", "ema200", "rsi14",
                                         "atr14", "macd_hist")):
        return False
    # Structure de tendance
    if not (row["ema20"] > row["ema50"] > row["ema200"]):
        return False
    # Pullback vers la zone EMA20–EMA50 (< 1 ATR de la zone) dans les `look` derniers jours
    recent = hist.tail(look)
    atr_tol = float(get(cfg, "signals.a_pullback_atr", 1.0))
    zone_hi = recent[["ema20", "ema50"]].max(axis=1) + atr_tol * recent["atr14"]
    zone_lo = recent[["ema20", "ema50"]].min(axis=1) - atr_tol * recent["atr14"]
    touched = ((recent["Low"] <= zone_hi) & (recent["High"] >= zone_lo)).any()
    if not touched:
        return False
    # RSI : sous 45 récemment, puis re-cassement de 50 à la hausse aujourd'hui
    rsi_low = float(get(cfg, "signals.a_rsi_low", 45.0))
    rsi_x = float(get(cfg, "signals.a_rsi_recross", 50.0))
    rsi_recent = hist["rsi14"].tail(look + 5)
    if not (rsi_recent.iloc[:-1] < rsi_low).any():
        return False
    if not (row["rsi14"] > rsi_x and hist["rsi14"].iloc[-2] <= rsi_x):
        return False
    # Déclencheur
    if row["Close"] <= hist["High"].iloc[-2]:
        return False
    n = int(get(cfg, "signals.a_macd_hist_days", 2))
    h = hist["macd_hist"].tail(n + 1)
    return bool((h.diff().dropna() > 0).all())


def setup_b(df: pd.DataFrame, date: pd.Timestamp, cfg: dict) -> bool:
    """
    Setup B — Breakout :
      - clôture > plus haut des 55 derniers jours (haut calculé sur J-1, anti look-ahead) ;
      - volume du jour > 1.5 × volume moyen 20 j ;
      - ATR% < 6 % (exclut les titres trop nerveux).
    """
    hist = df.loc[:date]
    if len(hist) < 80 or hist.index[-1] != date:
        return False
    row = hist.iloc[-1]
    if any(pd.isna(row.get(k)) for k in ("high55", "rel_vol", "atr_pct")):
        return False
    if row["Close"] <= row["high55"]:
        return False
    if row["rel_vol"] <= float(get(cfg, "signals.b_volume_mult", 1.5)):
        return False
    return row["atr_pct"] < float(get(cfg, "signals.b_max_atr_pct", 0.06))


def scan(data: dict[str, pd.DataFrame], watchlist: list[str],
         date: pd.Timestamp, cfg: dict,
         open_positions: set[str] | None = None) -> list[Signal]:
    """
    Scanne la watchlist à la clôture du jour `date`.
    Un seul setup par titre (A prioritaire) ; titres déjà en portefeuille exclus
    (pas de moyenne à la baisse ni de pyramidage).
    Résultat trié par score momentum décroissant (arbitrage des slots).
    """
    held = open_positions or set()
    out: list[Signal] = []
    for ticker in watchlist:
        if ticker in held or ticker not in data:
            continue
        df = data[ticker]
        if date not in df.index:
            continue
        setup = "A" if setup_a(df, date, cfg) else ("B" if setup_b(df, date, cfg) else None)
        if setup is None:
            continue
        row = df.loc[date]
        if pd.isna(row["atr14"]) or row["atr14"] <= 0:
            continue
        out.append(Signal(
            ticker=ticker, date=date, setup=setup,
            signal_close=float(row["Close"]), atr14=float(row["atr14"]),
            mom_score=float(row["mom_score"]) if pd.notna(row["mom_score"]) else 0.0,
        ))
    return sorted(out, key=lambda s: s.mom_score, reverse=True)
