"""
screener.py — Univers éligible + ranking momentum (hebdomadaire, vendredi clôture).

1. Filtres de liquidité/qualité (§4) : prix, volume en dollars, historique,
   anti-gap, blackout earnings (si calendrier disponible, sinon ignoré).
2. Filtres techniques : Close > SMA200, Close > EMA50, ADX > 20,
   distance au plus haut 52 semaines < 25 %.
3. Score momentum ajusté du risque (calculé dans indicators.enrich) :
   score = (0.5×perf126 + 0.3×perf63 + 0.2×perf21) / vol_63j_annualisée
4. Top N → watchlist de la semaine (ETF cœur notés sur la même échelle).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd

from momentum.cfg import get

log = logging.getLogger("momentum.screener")


def universe_tickers(cfg: dict) -> list[str]:
    """ETF cœur + actions (universe.csv si présent, sinon config.STOCKS du bot)."""
    tickers = list(get(cfg, "universe.etf_core", []))
    csv_name = get(cfg, "universe.stocks_file", "universe.csv")
    csv_path = Path(__file__).parent / csv_name
    if csv_path.exists():
        for line in csv_path.read_text(encoding="utf-8").splitlines():
            t = line.strip().upper()
            if t and not t.startswith("#") and t not in tickers:
                tickers.append(t)
    else:
        try:
            import config as bot_config
            for t in bot_config.STOCKS:
                if t not in tickers:
                    tickers.append(t)
            log.info("universe.csv absent → fallback config.STOCKS du bot")
        except Exception:
            log.warning("Ni universe.csv ni config.STOCKS — univers = ETF cœur seul")
    return tickers


def _eligible_at(df: pd.DataFrame, date: pd.Timestamp, cfg: dict,
                 earnings: dict | None = None, ticker: str = "") -> bool:
    """Filtres de liquidité/qualité du §4 à la date donnée (données <= date)."""
    hist = df.loc[:date]
    if len(hist) < int(get(cfg, "universe.min_history_days", 300)):
        return False
    row = hist.iloc[-1]
    if row["Close"] <= float(get(cfg, "universe.min_price", 10.0)):
        return False
    if pd.isna(row.get("dollar_vol20")) or \
            row["dollar_vol20"] < float(get(cfg, "universe.min_dollar_volume", 50e6)):
        return False
    # Anti-trous d'air : gap > 15 % dans les 90 derniers jours
    lookback = int(get(cfg, "universe.gap_lookback_days", 90))
    max_gap = float(get(cfg, "universe.max_gap_pct", 0.15))
    recent = hist.tail(lookback)
    gaps = (recent["Open"] / recent["Close"].shift(1) - 1.0).abs()
    if (gaps > max_gap).any():
        return False
    # Blackout earnings : appliqué seulement si un calendrier est fourni
    if earnings and ticker in earnings:
        days = int(get(cfg, "universe.earnings_blackout_days", 3))
        for d in earnings[ticker]:
            delta = (pd.Timestamp(d) - date).days
            if 0 <= delta <= days:
                return False
    return True


def _technical_ok(row: pd.Series, cfg: dict) -> bool:
    """Filtres techniques du §6 sur la dernière barre enrichie."""
    needed = ("sma200", "ema50", "adx14", "high52w", "mom_score")
    if any(pd.isna(row.get(k)) for k in needed):
        return False
    if row["Close"] <= row["sma200"] or row["Close"] <= row["ema50"]:
        return False
    if row["adx14"] <= float(get(cfg, "screener.adx_min", 20.0)):
        return False
    dist = 1.0 - row["Close"] / row["high52w"]
    return dist < float(get(cfg, "screener.max_dist_52w_high", 0.25))


def rank_watchlist(data: dict[str, pd.DataFrame], date: pd.Timestamp, cfg: dict,
                   earnings: dict | None = None) -> list[str]:
    """
    Watchlist de la semaine à la date `date` (vendredi clôture).
    `data` : {ticker: DataFrame enrichi par indicators.enrich}.
    Aucun look-ahead : seules les barres <= date sont utilisées.
    """
    scores: dict[str, float] = {}
    for ticker, df in data.items():
        hist = df.loc[:date]
        if hist.empty or hist.index[-1] != date and (date - hist.index[-1]).days > 5:
            continue   # ticker sans cotation récente (délisté, suspendu)
        if not _eligible_at(df, hist.index[-1], cfg, earnings, ticker):
            continue
        row = hist.iloc[-1]
        if not _technical_ok(row, cfg):
            continue
        scores[ticker] = float(row["mom_score"])
    top_n = int(get(cfg, "screener.top_n", 20))
    ranked = sorted(scores, key=scores.get, reverse=True)[:top_n]
    log.debug(f"{date.date()}: watchlist {len(ranked)}/{len(scores)} éligibles")
    return ranked
