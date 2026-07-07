"""
tools/backtest_passive_regime.py — Option 1 / exploration diversification (objectif B).

Compare des portefeuilles PASSIFS diversifiés (rééquilibrés mensuellement) au SPY
acheté-tenu, sur 2007-2026 (inclut 2008, 2020, 2022). Actifs : SPY, QQQ (actions),
IEF, TLT (obligations), GLD (or), DBC (matières premières). On teste aussi un overlay
de régime VIX sur le meilleur panier (réduire l'exposition en crise).

Idée : 2022 a frappé actions ET obligations longues — mais l'or et les commodities ont
tenu. Un panier plus large devrait abaisser le drawdown sans tuer le risque-ajusté.

Anti-look-ahead : overlay décidé sur le VIX de la VEILLE. Coûts : turnover × COST_PCT
au rééquilibrage. Léger → quelques secondes.

Sortie : tableau (CAGR/Sharpe/MaxDD/Calmar) trié par Sharpe + tearsheet du meilleur.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
logging.basicConfig(level=logging.ERROR)

from dotenv import load_dotenv  # noqa: E402

load_dotenv()
from ml.data_pipeline import DataPipeline  # noqa: E402

CAPITAL = 100_000.0
COST_PCT = 0.0005
CASH_DAILY = (1 + 0.02) ** (1 / 252) - 1
HISTORY_START = "2007-01-01"
VIX_NORMAL, VIX_CRISIS = 21.0, 28.0
ASSETS = ["SPY", "QQQ", "IEF", "TLT", "GLD", "DBC"]

PORTFOLIOS = {
    "SPY_100":        {"SPY": 1.00},
    "60_40_SPY_TLT":  {"SPY": 0.60, "TLT": 0.40},
    "Balanced":       {"SPY": 0.40, "IEF": 0.30, "GLD": 0.15, "DBC": 0.15},
    "AllWeather_ish": {"SPY": 0.30, "IEF": 0.40, "GLD": 0.15, "DBC": 0.15},
    "EqualRisk_ish":  {"SPY": 0.25, "IEF": 0.25, "GLD": 0.25, "DBC": 0.25},
    "Growth_div":     {"SPY": 0.30, "QQQ": 0.15, "IEF": 0.25, "GLD": 0.15, "DBC": 0.15},
}


def _exposure(vix_lag: pd.Series, sched) -> pd.Series:
    if sched is None:
        return pd.Series(1.0, index=vix_lag.index)
    normal, stress, crisis = sched
    e = pd.Series(stress, index=vix_lag.index)
    e[vix_lag < VIX_NORMAL] = normal
    e[vix_lag >= VIX_CRISIS] = crisis
    return e.fillna(normal)


def _port_equity(rets: pd.DataFrame, weights: dict,
                 exposure: pd.Series | None = None) -> pd.Series:
    """Equity d'un portefeuille rééquilibré mensuellement (poids dérivent entre deux),
    avec exposition optionnelle (overlay régime ; reste en cash)."""
    cols = list(weights)
    wt = np.array([weights[c] for c in cols], dtype=float)
    r = rets[cols].fillna(0.0).values
    dates = rets.index
    naive = dates.tz_localize(None) if dates.tz is not None else dates
    months = naive.to_period("M")
    rebal = np.r_[True, months[1:].to_numpy() != months[:-1].to_numpy()]
    expo = exposure.reindex(dates).fillna(1.0).values if exposure is not None \
        else np.ones(len(dates))

    w = wt.copy()
    out = np.zeros(len(dates))
    for t in range(len(dates)):
        if rebal[t]:
            out[t] -= np.abs(wt - w).sum() * COST_PCT      # coût de rééquilibrage
            w = wt.copy()
        e = expo[t]
        out[t] += e * float(np.dot(w, r[t])) + (1 - e) * CASH_DAILY
        w = w * (1 + r[t])
        s = w.sum()
        if s:
            w = w / s
    return (1 + pd.Series(out, index=dates)).cumprod() * CAPITAL


def _metrics(eq: pd.Series) -> tuple[float, float, float, float]:
    rets = eq.pct_change().dropna()
    years = max(len(eq) / 252.0, 1e-9)
    cagr = (eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1
    sharpe = float(rets.mean() / rets.std() * np.sqrt(252)) if rets.std() else 0.0
    dd = float((1 - eq / eq.cummax()).max())
    return cagr, sharpe, dd, (cagr / dd if dd else 0.0)


def main() -> int:
    dp = DataPipeline()
    print(f"Chargement {ASSETS} + ^VIX…", flush=True)
    closes = {}
    for t in ASSETS + ["^VIX"]:
        df = dp.fetch_ohlcv(t, period="max")
        if df is not None and not df.empty:
            closes[t] = df["close"]

    have = [a for a in ASSETS if a in closes]
    idx = closes[have[0]].index
    for a in have:
        idx = idx.intersection(closes[a].index)
    hs = pd.Timestamp(HISTORY_START)
    if idx.tz is not None:
        hs = hs.tz_localize(idx.tz)
    idx = idx[idx >= hs]

    rets = pd.DataFrame({a: closes[a].reindex(idx).ffill().pct_change() for a in have})
    vix = closes["^VIX"].reindex(idx).ffill()
    vix_lag = vix.shift(1).bfill()

    results: dict[str, pd.Series] = {}
    for name, w in PORTFOLIOS.items():
        if all(a in have for a in w):
            results[name] = _port_equity(rets, w)

    # Overlay régime VIX (la "réactivité marché") sur les paniers candidats
    for pname in ("AllWeather_ish", "Balanced"):
        if pname in PORTFOLIOS and all(a in have for a in PORTFOLIOS[pname]):
            results[f"{pname}+regime"] = _port_equity(
                rets, PORTFOLIOS[pname], _exposure(vix_lag, (1.00, 0.60, 0.25)))

    rows = [(n, *_metrics(e)) for n, e in results.items()]
    df = pd.DataFrame(rows, columns=["portefeuille", "CAGR", "Sharpe", "MaxDD", "Calmar"])
    df = df.sort_values("Sharpe", ascending=False).reset_index(drop=True)

    print("\n" + "=" * 72)
    print(f"  DIVERSIFICATION — {idx[0].date()} → {idx[-1].date()}  (trié par Sharpe)")
    print("=" * 72)
    show = df.copy()
    for c in ["CAGR", "MaxDD"]:
        show[c] = (show[c] * 100).round(1).astype(str) + "%"
    show["Sharpe"] = show["Sharpe"].round(2)
    show["Calmar"] = show["Calmar"].round(2)
    print(show.to_string(index=False))

    best = df.iloc[0]["portefeuille"]
    import tearsheet
    path = tearsheet.generate(results[best], name="diversification",
                              benchmark=results["SPY_100"],
                              title=f"Cœur passif diversifié — {best}")
    print(f"\n  Meilleur Sharpe : {best} → tearsheet {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
