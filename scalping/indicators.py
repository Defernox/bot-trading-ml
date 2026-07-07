"""
indicators.py — Pré-calculs intraday vectorisés (par ticker).

Tout est recalculé PAR JOUR (groupby date) : aucune valeur ne traverse la
nuit — la VWAP, l'ATR et le z-score repartent de zéro à chaque séance,
comme les vrais indicateurs intraday.

Colonnes ajoutées par `enrich()` :
- day        : date de séance (clé de groupage)
- mod        : minute de la journée (9h30 = 570)
- vwap       : VWAP de séance cumulée (prix typique × volume)
- atr        : ATR intraday (rolling `atr_period` barres, borné au jour)
- z          : (close − vwap) / écart-type rolling de la déviation
- or_high/or_low : range d'ouverture du jour (NaN si couverture insuffisante)
- or_nbars   : nb de barres réellement présentes dans la fenêtre d'ouverture
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from scalping.cfg import get


def _hm_to_mod(hm: str) -> int:
    h, m = map(int, hm.split(":"))
    return h * 60 + m


def enrich(df: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """Ajoute vwap/atr/z/opening-range à un OHLCV 1-min de séance (heure NY)."""
    out = df.copy()
    out["day"] = out.index.tz_localize(None).normalize()
    out["mod"] = out.index.hour * 60 + out.index.minute
    g = out.groupby("day", sort=False)

    # --- VWAP de séance (prix typique × volume, cumulé depuis l'ouverture)
    tp = (out["high"] + out["low"] + out["close"]) / 3.0
    pv = (tp * out["volume"]).groupby(out["day"]).cumsum()
    vv = out["volume"].groupby(out["day"]).cumsum()
    out["vwap"] = (pv / vv.replace(0.0, np.nan)).ffill()

    # --- ATR intraday (true range borné au jour : pas de gap overnight)
    prev_close = g["close"].shift(1)
    tr = pd.concat([
        out["high"] - out["low"],
        (out["high"] - prev_close).abs(),
        (out["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    period = int(get(cfg, "vwap_reversion.atr_period", 20))
    out["atr"] = (tr.groupby(out["day"])
                    .transform(lambda s: s.rolling(period, min_periods=5).mean()))

    # --- z-score de la déviation à la VWAP
    dev = out["close"] - out["vwap"]
    zwin = int(get(cfg, "vwap_reversion.z_window", 60))
    sigma = (dev.groupby(out["day"])
                .transform(lambda s: s.rolling(zwin, min_periods=30).std()))
    out["z"] = dev / sigma.replace(0.0, np.nan)

    # --- Opening range (or_minutes premières minutes de la séance)
    open_mod = _hm_to_mod(get(cfg, "session.open", "09:30"))
    or_min = int(get(cfg, "orb.or_minutes", 15))
    in_or = out["mod"] < open_mod + or_min
    or_high = out["high"].where(in_or).groupby(out["day"]).transform("max")
    or_low = out["low"].where(in_or).groupby(out["day"]).transform("min")
    nbars = in_or.groupby(out["day"]).transform("sum")
    min_bars = int(np.ceil(or_min * float(get(cfg, "orb.min_or_bars_frac", 0.6))))
    valid = nbars >= min_bars
    out["or_high"] = or_high.where(valid)
    out["or_low"] = or_low.where(valid)
    out["or_nbars"] = nbars

    # --- Filtres « stock in play » (valeurs constantes sur la journée)
    # gap_pct : |open du jour / close de la veille − 1| en %
    daily = out.groupby("day").agg(first_open=("open", "first"),
                                   last_close=("close", "last"))
    gap = (daily["first_open"] / daily["last_close"].shift(1) - 1).abs() * 100
    out["gap_pct"] = out["day"].map(gap)
    # or_relvol : volume de la fenêtre d'ouverture vs médiane 20 jours
    # (volumes IEX partiels, mais le RATIO à sa propre médiane reste significatif)
    or_vol = out["volume"].where(in_or).groupby(out["day"]).sum()
    relvol = or_vol / or_vol.shift(1).rolling(20, min_periods=10).median()
    out["or_relvol"] = out["day"].map(relvol)
    return out
