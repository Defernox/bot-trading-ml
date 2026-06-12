"""
Indicateurs techniques via yfinance (1 an de donnees journalieres).
(Les candles historiques sont une fonctionnalite payante sur Finnhub)
Calculs : RSI, MACD, Bollinger Bands, Golden Cross / Death Cross.
"""

import time
import yfinance as yf
import pandas as pd
from config import THRESHOLDS

# ── Cache TTL ────────────────────────────────────────────────
# Les technicals sont vérifiés toutes les 60 min ; un cache 30 min
# évite les doubles téléchargements si le bot redémarre dans la fenêtre.
_CACHE: dict[str, tuple] = {}   # ticker → (result_list, timestamp)
_CACHE_TTL = 1800   # 30 minutes


# ── Calculs indicateurs ──────────────────────────────────────

def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain  = delta.where(delta > 0, 0.0).rolling(period).mean()
    loss  = (-delta.where(delta < 0, 0.0)).rolling(period).mean()
    rs    = gain / loss
    return 100 - (100 / (1 + rs))


def _macd(close: pd.Series, fast=12, slow=26, signal=9):
    ema_fast    = close.ewm(span=fast,   adjust=False).mean()
    ema_slow    = close.ewm(span=slow,   adjust=False).mean()
    macd_line   = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    return macd_line, signal_line


def _bollinger(close: pd.Series, period=20, num_std=2):
    ma  = close.rolling(period).mean()
    std = close.rolling(period).std()
    return ma + num_std * std, ma - num_std * std


# ── Monitor principal ────────────────────────────────────────

def check_technicals(ticker: str) -> list[dict]:
    now = time.monotonic()
    if ticker in _CACHE:
        cached_result, ts = _CACHE[ticker]
        if now - ts < _CACHE_TTL:
            return cached_result

    result = _fetch_technicals(ticker)
    _CACHE[ticker] = (result, now)
    return result


def _fetch_technicals(ticker: str) -> list[dict]:
    try:
        data = yf.Ticker(ticker).history(period="1y", interval="1d")
        if len(data) < 50:
            return []

        close  = data["Close"]
        price  = round(float(close.iloc[-1]), 2)
        alerts = []

        # ── RSI ──────────────────────────────────────────────
        rsi_series = _rsi(close)
        rsi_now    = round(float(rsi_series.iloc[-1]), 1)
        rsi_prev   = round(float(rsi_series.iloc[-2]), 1)

        if rsi_prev >= THRESHOLDS["rsi_oversold"] and rsi_now < THRESHOLDS["rsi_oversold"]:
            alerts.append({
                "type": "RSI_OVERSOLD", "ticker": ticker,
                "rsi": rsi_now, "price": price,
                "message": f"RSI entre en survente ({rsi_now}) — rebond potentiel",
            })
        elif rsi_prev <= THRESHOLDS["rsi_overbought"] and rsi_now > THRESHOLDS["rsi_overbought"]:
            alerts.append({
                "type": "RSI_OVERBOUGHT", "ticker": ticker,
                "rsi": rsi_now, "price": price,
                "message": f"RSI entre en surachat ({rsi_now}) — correction potentielle",
            })

        # ── MACD ─────────────────────────────────────────────
        macd_line, signal_line = _macd(close)
        m_now, m_prev = float(macd_line.iloc[-1]),   float(macd_line.iloc[-2])
        s_now, s_prev = float(signal_line.iloc[-1]), float(signal_line.iloc[-2])

        if m_prev < s_prev and m_now > s_now:
            alerts.append({
                "type": "MACD_BULLISH", "ticker": ticker, "price": price,
                "message": "Croisement MACD haussier — signal d'achat",
            })
        elif m_prev > s_prev and m_now < s_now:
            alerts.append({
                "type": "MACD_BEARISH", "ticker": ticker, "price": price,
                "message": "Croisement MACD baissier — signal de vente",
            })

        # ── Bollinger Bands ───────────────────────────────────
        upper, lower = _bollinger(close)
        u_now  = float(upper.iloc[-1])
        u_prev = float(upper.iloc[-2])
        l_now  = float(lower.iloc[-1])
        l_prev = float(lower.iloc[-2])
        prev   = float(close.iloc[-2])

        if prev <= u_prev and price > u_now:
            alerts.append({
                "type": "BOLLINGER_HIGH", "ticker": ticker, "price": price,
                "band": round(u_now, 2),
                "message": f"Sortie Bollinger haute ({u_now:.2f}) — surachat technique",
            })
        elif prev >= l_prev and price < l_now:
            alerts.append({
                "type": "BOLLINGER_LOW", "ticker": ticker, "price": price,
                "band": round(l_now, 2),
                "message": f"Sortie Bollinger basse ({l_now:.2f}) — survente technique",
            })

        # ── Golden Cross / Death Cross (MA50 / MA200) ─────────
        if len(data) >= 200:
            ma50  = close.rolling(50).mean()
            ma200 = close.rolling(200).mean()
            ma50_now,  ma50_prev  = float(ma50.iloc[-1]),  float(ma50.iloc[-2])
            ma200_now, ma200_prev = float(ma200.iloc[-1]), float(ma200.iloc[-2])

            if ma50_prev < ma200_prev and ma50_now > ma200_now:
                alerts.append({
                    "type": "GOLDEN_CROSS", "ticker": ticker, "price": price,
                    "ma50": round(ma50_now, 2), "ma200": round(ma200_now, 2),
                    "message": "Golden Cross MA50/MA200 — signal haussier fort long terme",
                })
            elif ma50_prev > ma200_prev and ma50_now < ma200_now:
                alerts.append({
                    "type": "DEATH_CROSS", "ticker": ticker, "price": price,
                    "ma50": round(ma50_now, 2), "ma200": round(ma200_now, 2),
                    "message": "Death Cross MA50/MA200 — signal baissier fort long terme",
                })

        return alerts
    except Exception as e:
        print(f"[TECHNICAL ERROR] {ticker}: {e}")
        return []
