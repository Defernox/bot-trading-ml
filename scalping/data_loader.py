"""
data_loader.py — Barres 1 minute Alpaca (flux IEX, plan gratuit) + cache parquet.

- Cache local par ticker : data/scalping_cache/{TICKER}.parquet (index UTC).
- Mise à jour incrémentale : on ne re-télécharge que depuis la dernière barre.
- `load_universe()` retourne des DataFrames en heure de New York, filtrés sur
  la séance régulière (09:30 → 16:00), colonnes open/high/low/close/volume.
- Particularité IEX : volumes partiels (~2-3 % du consolidé) et minutes sans
  transaction absentes — le moteur doit tolérer les trous.
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

log = logging.getLogger("scalping.data")

ROOT = Path(__file__).parent.parent
REQUIRED = ["open", "high", "low", "close", "volume"]
NY = "America/New_York"


def _cache_dir(cfg: dict) -> Path:
    from scalping.cfg import get
    return ROOT / get(cfg, "data.cache_dir", "data/scalping_cache")


def _client():
    sys.path.insert(0, str(ROOT))
    import api_keys
    from alpaca.data.historical import StockHistoricalDataClient
    return StockHistoricalDataClient(
        api_keys.get("ALPACA_API_KEY"), api_keys.get("ALPACA_SECRET_KEY"))


def _fetch(client, ticker: str, start: datetime, end: datetime,
           feed: str) -> pd.DataFrame | None:
    """Télécharge les barres 1-min [start, end] (UTC). None si vide/erreur."""
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    try:
        req = StockBarsRequest(symbol_or_symbols=ticker, timeframe=TimeFrame.Minute,
                               start=start, end=end, feed=feed)
        df = client.get_stock_bars(req).df
    except Exception as e:
        log.warning(f"{ticker}: téléchargement KO : {e}")
        return None
    if df is None or df.empty:
        return None
    df = df.reset_index(level="symbol", drop=True)[REQUIRED]
    df.index = pd.to_datetime(df.index, utc=True)
    return df[~df.index.duplicated(keep="last")].sort_index()


def update_cache(ticker: str, cfg: dict, client=None) -> pd.DataFrame | None:
    """Sert le cache parquet, complété par les barres manquantes depuis Alpaca."""
    from scalping.cfg import get
    cache = _cache_dir(cfg)
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / f"{ticker}.parquet"

    cached: pd.DataFrame | None = None
    if path.exists():
        try:
            cached = pd.read_parquet(path)
            cached.index = pd.to_datetime(cached.index, utc=True)
        except Exception as e:
            log.warning(f"{ticker}: cache illisible ({e}), re-téléchargement complet")
            cached = None

    start = pd.Timestamp(get(cfg, "data.start", "2021-06-01"), tz="UTC").to_pydatetime()
    if cached is not None and len(cached):
        start = (cached.index[-1] + pd.Timedelta(minutes=1)).to_pydatetime()
    # Plan gratuit : les ~15 dernières minutes sont interdites → marge de 20 min.
    end = datetime.now(timezone.utc) - timedelta(minutes=20)
    if start >= end:
        return cached

    if client is None:
        client = _client()
    fresh = _fetch(client, ticker, start, end, get(cfg, "data.feed", "iex"))
    if fresh is None:
        return cached
    df = pd.concat([cached, fresh]) if cached is not None else fresh
    df = df[~df.index.duplicated(keep="last")].sort_index()
    try:
        df.to_parquet(path)
    except Exception as e:
        log.warning(f"{ticker}: écriture cache impossible : {e}")
    return df


def _to_session(df: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """UTC → New York, séance régulière uniquement, nettoyage minimal."""
    from scalping.cfg import get
    out = df.tz_convert(NY)
    minutes = out.index.hour * 60 + out.index.minute
    h_open, m_open = map(int, get(cfg, "session.open", "09:30").split(":"))
    h_close, m_close = map(int, get(cfg, "session.close", "16:00").split(":"))
    out = out[(minutes >= h_open * 60 + m_open) & (minutes < h_close * 60 + m_close)]
    out = out[(out["close"] > 0) & (out["high"] >= out["low"])]
    return out


def load_universe(cfg: dict, refresh: bool = True,
                  start: str | None = None, end: str | None = None
                  ) -> dict[str, pd.DataFrame]:
    """Charge tout l'univers (heure NY, séance régulière). Échecs → ticker absent."""
    from scalping.cfg import get
    client = _client() if refresh else None
    out: dict[str, pd.DataFrame] = {}
    for t in get(cfg, "universe.tickers", []):
        if refresh:
            df = update_cache(t, cfg, client)
        else:
            path = _cache_dir(cfg) / f"{t}.parquet"
            df = pd.read_parquet(path) if path.exists() else None
            if df is not None:
                df.index = pd.to_datetime(df.index, utc=True)
        if df is None or df.empty:
            log.info(f"{t}: aucune donnée, exclu de l'univers")
            continue
        df = _to_session(df, cfg)
        if start:
            df = df[df.index >= pd.Timestamp(start, tz=NY)]
        if end:
            df = df[df.index <= pd.Timestamp(end, tz=NY) + pd.Timedelta(days=1)]
        if len(df):
            out[t] = df
    log.info(f"Univers chargé : {len(out)}/{len(get(cfg, 'universe.tickers', []))} tickers")
    return out
