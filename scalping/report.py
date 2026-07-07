"""
report.py — Métriques du backtest scalping + critères d'acceptation.

Sharpe/DD calculés sur les rendements JOURNALIERS de l'equity (le bot est
flat chaque soir, donc la granularité jour est la bonne).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from scalping.cfg import get

TRADING_DAYS = 252


def compute_metrics(result, cfg: dict) -> dict:
    t, d = result.trades, result.daily
    if t is None or not len(t) or not len(d):
        return {"n_trades": 0, "total_pnl": 0.0, "profit_factor": 0.0,
                "sharpe": 0.0, "max_dd_pct": 0.0, "cagr_pct": 0.0,
                "win_rate": 0.0, "avg_r": 0.0, "trades_per_day": 0.0,
                "by_setup": pd.DataFrame(), "n_days": 0, "halted_days": 0}

    equity = d["equity"]
    rets = equity.pct_change().fillna(equity.iloc[0] / result.start_equity - 1)
    sharpe = 0.0
    if rets.std() > 0:
        sharpe = float(rets.mean() / rets.std() * np.sqrt(TRADING_DAYS))
    peak = equity.cummax()
    max_dd = float(((equity - peak) / peak).min())
    years = max(len(d) / TRADING_DAYS, 1e-9)
    cagr = float((equity.iloc[-1] / result.start_equity) ** (1 / years) - 1)

    wins, losses = t.loc[t["pnl"] > 0, "pnl"], t.loc[t["pnl"] < 0, "pnl"]
    pf = float(wins.sum() / abs(losses.sum())) if len(losses) and losses.sum() else np.inf

    by_setup = (t.groupby(["setup", "side"])
                  .agg(n=("pnl", "size"), pnl=("pnl", "sum"),
                       win_rate=("pnl", lambda s: (s > 0).mean()),
                       avg_r=("r", "mean"))
                  .round({"pnl": 0, "win_rate": 2, "avg_r": 2}))

    return {
        "n_trades": int(len(t)),
        "total_pnl": float(t["pnl"].sum()),
        "profit_factor": pf,
        "sharpe": sharpe,
        "max_dd_pct": abs(max_dd) * 100,
        "cagr_pct": cagr * 100,
        "win_rate": float((t["pnl"] > 0).mean()),
        "avg_r": float(t["r"].mean()),
        "trades_per_day": len(t) / len(d),
        "by_setup": by_setup,
        "n_days": int(len(d)),
        "halted_days": int(d["halted"].sum()) if "halted" in d else 0,
    }


def acceptance(metrics: dict, cfg: dict, pf_cost_x2: float | None = None) -> dict:
    checks = {
        "sharpe": metrics["sharpe"] >= float(get(cfg, "acceptance.min_sharpe", 1.0)),
        "max_dd": metrics["max_dd_pct"] <= float(get(cfg, "acceptance.max_dd_pct", 15)),
        "profit_factor": metrics["profit_factor"] >= float(get(cfg, "acceptance.min_profit_factor", 1.3)),
        "min_trades": metrics["n_trades"] >= int(get(cfg, "acceptance.min_trades", 500)),
    }
    if pf_cost_x2 is not None:
        checks["cost_x2"] = pf_cost_x2 >= float(get(cfg, "acceptance.cost_x2_min_pf", 1.1))
    checks["ALL_PASS"] = all(checks.values())
    return checks


def render_console(m: dict, cfg: dict) -> str:
    lines = [
        "",
        "══════════ BACKTEST SCALPING INTRADAY ══════════",
        f"  Jours de bourse      : {m['n_days']}  (halts journaliers : {m['halted_days']})",
        f"  Trades               : {m['n_trades']}  ({m['trades_per_day']:.1f}/jour)",
        f"  PnL total (net)      : {m['total_pnl']:+,.0f} $  "
        f"(equity départ {float(get(cfg, 'risk.start_equity', 100000)):,.0f} $)",
        f"  CAGR                 : {m['cagr_pct']:+.1f} %",
        f"  Sharpe (jours)       : {m['sharpe']:.2f}",
        f"  Max drawdown         : {m['max_dd_pct']:.1f} %",
        f"  Profit factor        : {m['profit_factor']:.2f}",
        f"  Taux de réussite     : {m['win_rate']:.1%}   R moyen : {m['avg_r']:+.2f}",
        "",
        "  Par setup :",
    ]
    if len(m["by_setup"]):
        for line in m["by_setup"].to_string().splitlines():
            lines.append("    " + line)
    return "\n".join(lines)
