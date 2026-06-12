"""
indicators.py — Indicateurs techniques (implémentation maison, vectorisée).

SMA, EMA, RSI (Wilder), ATR (Wilder), ADX (Wilder), MACD, plus haut N jours,
volume relatif. Tous prennent des Series/DataFrames pandas indexés par date et
retournent des Series alignées (NaN tant que la fenêtre n'est pas pleine).
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def sma(close: pd.Series, window: int) -> pd.Series:
    return close.rolling(window, min_periods=window).mean()


def ema(close: pd.Series, span: int) -> pd.Series:
    return close.ewm(span=span, adjust=False, min_periods=span).mean()


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """RSI de Wilder (lissage exponentiel alpha=1/period)."""
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - 100.0 / (1.0 + rs)
    return out.fillna(100.0).where(avg_loss.notna(), np.nan)


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    return tr


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """ATR de Wilder."""
    tr = true_range(high, low, close)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def adx(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """ADX de Wilder (force de tendance, 0-100)."""
    up = high.diff()
    down = -low.diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=high.index)
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=high.index)
    tr = true_range(high, low, close)
    alpha = 1.0 / period
    atr_s = tr.ewm(alpha=alpha, adjust=False, min_periods=period).mean()
    plus_di = 100.0 * plus_dm.ewm(alpha=alpha, adjust=False, min_periods=period).mean() / atr_s
    minus_di = 100.0 * minus_dm.ewm(alpha=alpha, adjust=False, min_periods=period).mean() / atr_s
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return dx.ewm(alpha=alpha, adjust=False, min_periods=period).mean()


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    """Colonnes : macd, signal, hist."""
    line = ema(close, fast) - ema(close, slow)
    sig = line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return pd.DataFrame({"macd": line, "signal": sig, "hist": line - sig})


def rolling_high(series: pd.Series, window: int) -> pd.Series:
    return series.rolling(window, min_periods=window).max()


def relative_volume(volume: pd.Series, window: int = 20) -> pd.Series:
    """Volume du jour / moyenne `window` jours (moyenne EXCLUANT le jour)."""
    avg = volume.shift(1).rolling(window, min_periods=window).mean()
    return volume / avg


def perf(close: pd.Series, days: int) -> pd.Series:
    """Performance sur `days` jours de bourse."""
    return close / close.shift(days) - 1.0


def ann_volatility(close: pd.Series, window: int = 63) -> pd.Series:
    """Volatilité annualisée des rendements quotidiens sur `window` jours."""
    return close.pct_change().rolling(window, min_periods=window).std() * np.sqrt(252.0)


def enrich(df: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """
    Ajoute à un OHLCV toutes les colonnes utilisées par la stratégie.
    df : colonnes Open/High/Low/Close/Volume, index DatetimeIndex croissant.
    """
    from momentum.cfg import get

    out = df.copy()
    c, h, l, v = out["Close"], out["High"], out["Low"], out["Volume"]

    out["sma200"] = sma(c, get(cfg, "screener.sma_trend", 200))
    out["ema20"] = ema(c, get(cfg, "signals.a_ema_fast", 20))
    out["ema50"] = ema(c, get(cfg, "signals.a_ema_mid", 50))
    out["ema200"] = ema(c, get(cfg, "signals.a_ema_slow", 200))
    out["rsi14"] = rsi(c, 14)
    out["atr14"] = atr(h, l, c, get(cfg, "exits.atr_period", 14))
    out["atr22"] = atr(h, l, c, get(cfg, "exits.trail_atr_period", 22))
    out["adx14"] = adx(h, l, c, get(cfg, "screener.adx_period", 14))
    m = macd(c)
    out["macd_hist"] = m["hist"]
    out["high55"] = rolling_high(c, get(cfg, "signals.b_breakout_days", 55)).shift(1)
    out["high52w"] = rolling_high(c, 252)
    out["rel_vol"] = relative_volume(v, 20)
    out["dollar_vol20"] = (c * v).rolling(20, min_periods=20).mean()
    out["atr_pct"] = out["atr14"] / c

    w = get(cfg, "screener.momentum_weights", {"126": 0.5, "63": 0.3, "21": 0.2})
    vol = ann_volatility(c, get(cfg, "screener.vol_window", 63))
    score = sum(float(wt) * perf(c, int(days)) for days, wt in w.items())
    out["mom_score"] = score / vol.replace(0.0, np.nan)
    return out
