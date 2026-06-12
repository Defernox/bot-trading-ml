"""
dataset.py — Récolte des signaux historiques, features et labels triple barrière.

Pour chaque signal A/B généré sur l'historique (sans contraintes de
portefeuille : on veut TOUS les signaux), on enregistre :
  - les features au moment du signal (clôture J uniquement — aucune fuite) ;
  - le label triple barrière : entrée à l'ouverture J+1, R = stop_atr_mult×ATR14,
    label 1 si +2R touché avant −1R dans les 45 j de bourse, 0 sinon ;
  - le R réalisé approximatif (pour mesurer l'expectancy avec/sans filtre).

Le dataset est mis en cache : data/momentum/ml_dataset.parquet.
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd

from momentum.cfg import get
from momentum.indicators import enrich
from momentum.regime import compute_regime_series
from momentum.risk import SECTOR_MAP
from momentum.screener import rank_watchlist, universe_tickers
from momentum.signals import scan

log = logging.getLogger("momentum.ml.dataset")

DATASET_PATH = Path(__file__).parent.parent.parent / "data" / "momentum" / "ml_dataset.parquet"

REGIME_CODE = {"BULL": 2, "NEUTRE": 1, "RISK_OFF": 0}
SECTOR_ETF = {"tech": "XLK", "semis": "XLK", "financials": "XLF", "etf": "SPY",
              "defense": "XLI", "industrials": "XLI", "materials": "XLE",
              "utilities": "XLV", "unknown": "SPY"}

FEATURES = [
    "rsi14", "adx14", "dist_ema20_atr", "dist_ema50_atr", "dist_ema200_atr",
    "mom_21", "mom_63", "mom_126", "atr_pct", "rel_vol", "mom_score",
    "regime_code", "rel_sector_63", "days_since_breakout", "setup_a",
]


def _perf(close: pd.Series, days: int) -> float:
    if len(close) <= days:
        return np.nan
    return float(close.iloc[-1] / close.iloc[-1 - days] - 1.0)


def compute_features(ticker: str, setup: str, df: pd.DataFrame,
                     date: pd.Timestamp, regime: str,
                     data: dict[str, pd.DataFrame]) -> dict | None:
    """Features au signal (clôture J). None si données insuffisantes."""
    hist = df.loc[:date]
    if len(hist) < 150 or hist.index[-1] != date:
        return None
    row = hist.iloc[-1]
    atr = float(row["atr14"])
    if not atr or pd.isna(atr):
        return None
    close = float(row["Close"])

    # Performance relative au secteur sur 63 j
    etf = SECTOR_ETF.get(SECTOR_MAP.get(ticker, "unknown"), "SPY")
    rel_sector = np.nan
    if etf in data:
        etf_close = data[etf]["Close"].loc[:date]
        own = _perf(hist["Close"], 63)
        bench = _perf(etf_close, 63)
        if not (np.isnan(own) or np.isnan(bench)):
            rel_sector = own - bench

    # Jours depuis le dernier breakout 55 j (signal du jour inclus → 0 pour setup B)
    tail = hist.tail(250)
    breakouts = tail["Close"] > tail["high55"]
    days_since = 250
    if breakouts.any():
        days_since = int(len(tail) - 1 - np.flatnonzero(breakouts.values)[-1])

    return {
        "rsi14": float(row["rsi14"]),
        "adx14": float(row["adx14"]),
        "dist_ema20_atr": (close - float(row["ema20"])) / atr,
        "dist_ema50_atr": (close - float(row["ema50"])) / atr,
        "dist_ema200_atr": (close - float(row["ema200"])) / atr,
        "mom_21": _perf(hist["Close"], 21),
        "mom_63": _perf(hist["Close"], 63),
        "mom_126": _perf(hist["Close"], 126),
        "atr_pct": float(row["atr_pct"]),
        "rel_vol": float(row["rel_vol"]),
        "mom_score": float(row["mom_score"]) if pd.notna(row["mom_score"]) else 0.0,
        "regime_code": REGIME_CODE.get(regime, 0),
        "rel_sector_63": rel_sector,
        "days_since_breakout": days_since,
        "setup_a": 1 if setup == "A" else 0,
    }


def triple_barrier(df: pd.DataFrame, date: pd.Timestamp, cfg: dict
                   ) -> tuple[int, float] | None:
    """
    Label triple barrière depuis l'ouverture J+1.
      label 1 : +2R touché avant −1R dans les `time_stop_days` jours
      label 0 : −1R d'abord (ou les deux le même jour : prudence), ou time stop
    Retourne (label, r_réalisé) ; None si pas assez de futur (fin d'historique).
    """
    horizon = int(get(cfg, "exits.time_stop_days", 45))
    r_mult = float(get(cfg, "exits.stop_atr_mult", 3.0))
    target_r = float(get(cfg, "exits.partial_r", 2.0))

    idx = df.index.get_loc(date)
    future = df.iloc[idx + 1: idx + 1 + horizon]
    if len(future) < 5:
        return None
    entry = float(future["Open"].iloc[0])
    r_unit = r_mult * float(df.loc[date, "atr14"])
    if r_unit <= 0 or entry <= 0:
        return None
    up = entry + target_r * r_unit
    down = entry - r_unit

    for _, bar in future.iterrows():
        hit_up = bar["High"] >= up
        hit_down = bar["Low"] <= down
        if hit_down:                       # les deux le même jour → perte (prudent)
            return 0, -1.0
        if hit_up:
            return 1, target_r
    realized = (float(future["Close"].iloc[-1]) - entry) / r_unit
    return 0, realized


def build_dataset(cfg: dict, start: str = "2012-01-01",
                  refresh: bool = False) -> pd.DataFrame:
    """
    Construit (ou recharge) le dataset de signaux. Cache parquet.
    Colonnes : date, ticker, setup, label, realized_r + FEATURES.
    """
    if DATASET_PATH.exists() and not refresh:
        log.info(f"Dataset en cache : {DATASET_PATH}")
        return pd.read_parquet(DATASET_PATH)

    from momentum.data_loader import load_ohlcv, load_universe

    tickers = universe_tickers(cfg)
    warmup = (pd.Timestamp(start) - pd.Timedelta(days=550)).date().isoformat()
    data = {t: enrich(df, cfg) for t, df in load_universe(tickers, start=warmup).items()}
    idx = load_ohlcv(get(cfg, "regime.index_symbol", "^GSPC"), start=warmup)
    vix = load_ohlcv(get(cfg, "regime.vix_symbol", "^VIX"), start=warmup)
    regimes = compute_regime_series(idx["Close"], vix["Close"], cfg)

    calendar = data.get("SPY", next(iter(data.values()))).loc[pd.Timestamp(start):].index
    watchlist: list[str] = []
    rows: list[dict] = []
    for i, date in enumerate(calendar):
        if date.dayofweek == 4 or not watchlist:
            watchlist = rank_watchlist(data, date, cfg)
        if not watchlist:
            continue
        regime = regimes["regime"].asof(date)
        if pd.isna(regime):
            regime = "RISK_OFF"
        for sig in scan(data, watchlist, date, cfg, open_positions=set()):
            feats = compute_features(sig.ticker, sig.setup, data[sig.ticker],
                                     date, str(regime), data)
            if feats is None:
                continue
            lab = triple_barrier(data[sig.ticker], date, cfg)
            if lab is None:
                continue
            rows.append({"date": date, "ticker": sig.ticker, "setup": sig.setup,
                         "label": lab[0], "realized_r": lab[1], **feats})
        if i % 250 == 0:
            log.info(f"Dataset… {date.date()} ({len(rows)} signaux)")

    out = pd.DataFrame(rows)
    DATASET_PATH.parent.mkdir(parents=True, exist_ok=True)
    out.to_parquet(DATASET_PATH)
    log.info(f"Dataset : {len(out)} signaux → {DATASET_PATH}")
    return out
