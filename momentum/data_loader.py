"""
data_loader.py — Téléchargement OHLCV daily ajusté (yfinance) + cache parquet.

- Données ajustées splits/dividendes (auto_adjust=True).
- Cache local par ticker : data/momentum_cache/{TICKER}.parquet, rafraîchi si
  la dernière barre date de plus d'un jour de bourse.
- Contrôle qualité : colonnes requises, NaN, index croissant, doublons.
- Tickers délistés/introuvables → ignorés proprement (log, jamais d'exception
  qui remonte au moteur).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

log = logging.getLogger("momentum.data")

from exploitation import chemins as _chemins  # noqa: E402
CACHE_DIR = _chemins.DONNEES / "momentum_cache"
REQUIRED = ["Open", "High", "Low", "Close", "Volume"]
_MAX_RETRY = 3


def _cache_path(ticker: str) -> Path:
    safe = ticker.replace("^", "_IDX_").replace("/", "_").replace("=", "_")
    return CACHE_DIR / f"{safe}.parquet"


def _quality_check(df: pd.DataFrame, ticker: str) -> pd.DataFrame | None:
    """Nettoie et valide un OHLCV. None si inutilisable."""
    if df is None or df.empty:
        return None
    # yfinance peut renvoyer des colonnes MultiIndex même pour 1 ticker
    if isinstance(df.columns, pd.MultiIndex):
        df = df.copy()
        df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        log.warning(f"{ticker}: colonnes manquantes {missing}")
        return None
    df = df[REQUIRED].copy()
    df.index = pd.to_datetime(df.index).tz_localize(None)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df.dropna(subset=["Close"])
    df[REQUIRED] = df[REQUIRED].ffill()
    if (df["Close"] <= 0).any():
        df = df[df["Close"] > 0]
    return df if len(df) else None


def _download(ticker: str, start: str) -> pd.DataFrame | None:
    import yfinance as yf

    for attempt in range(1, _MAX_RETRY + 1):
        try:
            df = yf.download(
                ticker, start=start, auto_adjust=True,
                progress=False, threads=False,
            )
            return _quality_check(df, ticker)
        except Exception as e:
            log.warning(f"{ticker}: tentative {attempt}/{_MAX_RETRY} échouée : {e}")
            time.sleep(1.5 * attempt)
    return None


def _holds_partial_bar(cached: pd.DataFrame, path: Path, ticker: str) -> bool:
    """Le cache contient-il une barre de séance capturée AVANT la clôture ?
    (avant le 28/10/2026 : un téléchargement fait en pleine séance restait servi
    toute la journée comme s'il s'agissait de la clôture.)"""
    try:
        from datetime import timezone

        from ml import market_calendar as mcal
        last = cached.index[-1].date()
        written = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        return written < mcal.session_close(mcal.venue_for(ticker), last)
    except Exception:
        return False


def load_ohlcv(ticker: str, start: str = "2010-01-01",
               refresh: bool = True, completed_only: bool = False) -> pd.DataFrame | None:
    """
    OHLCV daily ajusté pour `ticker` depuis `start`.
    Sert le cache parquet ; re-télécharge si périmé (> 1 jour, ou barre du jour
    capturée avant la clôture) et refresh=True.
    completed_only=True : retire la barre de la séance en cours.
    """
    df = _load_ohlcv(ticker, start, refresh)
    if df is not None and completed_only:
        from ml import market_calendar as mcal
        df = mcal.drop_incomplete(df, ticker)
    return df


def _load_ohlcv(ticker: str, start: str, refresh: bool) -> pd.DataFrame | None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = _cache_path(ticker)

    cached: pd.DataFrame | None = None
    if path.exists():
        try:
            cached = pd.read_parquet(path)
            cached.index = pd.to_datetime(cached.index)
        except Exception as e:
            log.warning(f"{ticker}: cache illisible ({e}), re-téléchargement")
            cached = None

    fresh_enough = (
        cached is not None
        and len(cached)
        and (datetime.now() - cached.index[-1].to_pydatetime()) < timedelta(days=1)
        and not _holds_partial_bar(cached, path, ticker)
    )
    if cached is not None and (fresh_enough or not refresh):
        if pd.Timestamp(start) >= cached.index[0]:
            return cached.loc[pd.Timestamp(start):]
        # le cache ne couvre pas assez loin → re-téléchargement complet

    df = _download(ticker, start)
    if df is None:
        if cached is not None:
            log.info(f"{ticker}: téléchargement KO, on sert le cache")
            return cached.loc[pd.Timestamp(start):]
        return None
    try:
        df.to_parquet(path)
    except Exception as e:
        log.warning(f"{ticker}: écriture cache impossible : {e}")
    return df


def load_universe(tickers: list[str], start: str = "2010-01-01",
                  refresh: bool = True) -> dict[str, pd.DataFrame]:
    """Charge tout l'univers ; les tickers en échec sont simplement absents."""
    out: dict[str, pd.DataFrame] = {}
    for t in tickers:
        df = load_ohlcv(t, start=start, refresh=refresh)
        if df is not None and len(df):
            out[t] = df
        else:
            log.info(f"{t}: aucune donnée, exclu de l'univers")
    log.info(f"Univers chargé : {len(out)}/{len(tickers)} tickers")
    return out
