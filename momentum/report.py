"""
report.py — Métriques, Monte Carlo, rapport console/HTML.

Métriques : CAGR, volatilité, Sharpe, Sortino, max DD + durée, profit factor,
win rate, payoff ratio, expectancy en R, exposition moyenne, trades/an,
répartition des raisons de sortie ; comparaison vs buy & hold benchmark.
Monte Carlo : 1000 ré-échantillonnages de l'ordre des trades → percentile 95
du drawdown maximal.
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd

from momentum.cfg import get

log = logging.getLogger("momentum.report")

REPORT_DIR = Path(__file__).parent.parent / "data" / "momentum"


def _max_drawdown(equity: pd.Series) -> tuple[float, int]:
    """(max DD en fraction, durée en jours de bourse)."""
    peak = equity.cummax()
    dd = 1.0 - equity / peak
    max_dd = float(dd.max())
    # durée : plus longue période sous le plus haut
    under = dd > 0
    longest = cur = 0
    for u in under:
        cur = cur + 1 if u else 0
        longest = max(longest, cur)
    return max_dd, longest


def compute_metrics(result, cfg: dict) -> dict:
    """Toutes les métriques du §12 à partir d'un BacktestResult."""
    eq = result.equity.dropna()
    rets = eq.pct_change().dropna()
    years = max(len(eq) / 252.0, 1e-9)
    cagr = (eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1.0 if len(eq) > 1 else 0.0
    vol = float(rets.std() * np.sqrt(252)) if len(rets) else 0.0
    rf_daily = (1 + float(get(cfg, "risk.cash_rate_annual", 0.02))) ** (1 / 252) - 1
    excess = rets - rf_daily
    sharpe = float(excess.mean() / rets.std() * np.sqrt(252)) if rets.std() else 0.0
    downside = rets[rets < 0].std()
    sortino = float(excess.mean() / downside * np.sqrt(252)) if downside else 0.0
    max_dd, dd_dur = _max_drawdown(eq)

    trades = result.trades
    pnls = [t.pnl for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    pf_ratio = (sum(wins) / abs(sum(losses))) if losses and sum(losses) else float("inf") if wins else 0.0
    win_rate = len(wins) / len(pnls) if pnls else 0.0
    payoff = (np.mean(wins) / abs(np.mean(losses))) if wins and losses else 0.0
    expectancy_r = float(np.mean([t.r_multiple for t in trades])) if trades else 0.0
    reasons = pd.Series([t.reason for t in trades]).value_counts().to_dict() if trades else {}

    bench_cagr = None
    if result.benchmark is not None and len(result.benchmark.dropna()) > 1:
        b = result.benchmark.dropna()
        bench_cagr = (b.iloc[-1] / b.iloc[0]) ** (1 / years) - 1.0

    return {
        "start": str(eq.index[0].date()), "end": str(eq.index[-1].date()),
        "final_equity": float(eq.iloc[-1]),
        "cagr": float(cagr), "volatility": vol, "sharpe": sharpe, "sortino": sortino,
        "max_dd": max_dd, "max_dd_duration_days": dd_dur,
        "profit_factor": float(pf_ratio), "win_rate": float(win_rate),
        "payoff_ratio": float(payoff), "expectancy_r": expectancy_r,
        "avg_exposure": float(result.exposure.mean()) if len(result.exposure) else 0.0,
        "n_trades": len(trades), "trades_per_year": len(trades) / years,
        "exit_reasons": reasons,
        "benchmark_cagr": float(bench_cagr) if bench_cagr is not None else None,
    }


def monte_carlo(result, cfg: dict) -> dict:
    """Ré-échantillonne l'ordre des trades (en % de l'equity au moment du trade
    approximé par rendement = pnl/capital_initial) → distribution du max DD."""
    runs = int(get(cfg, "backtest.monte_carlo_runs", 1000))
    seed = int(get(cfg, "backtest.seed", 42))
    capital = float(get(cfg, "backtest.initial_capital", 100_000.0))
    trade_rets = np.array([t.pnl / capital for t in result.trades])
    if len(trade_rets) < 5:
        return {"runs": 0, "dd_p50": None, "dd_p95": None}
    rng = np.random.default_rng(seed)
    dds = []
    for _ in range(runs):
        sample = rng.permutation(trade_rets)
        eq = np.cumprod(1.0 + sample)
        peak = np.maximum.accumulate(eq)
        dds.append(float((1.0 - eq / peak).max()))
    return {"runs": runs,
            "dd_p50": float(np.percentile(dds, 50)),
            "dd_p95": float(np.percentile(dds, 95)),
            "dd_max": float(max(dds))}


def acceptance(metrics: dict, mc: dict) -> dict:
    """Critères d'acceptation du §12 (sinon : itérer, ne pas déployer)."""
    checks = {
        "sharpe >= 1.0": metrics["sharpe"] >= 1.0,
        "max_dd <= 18%": metrics["max_dd"] <= 0.18,
        "profit_factor >= 1.4": metrics["profit_factor"] >= 1.4,
    }
    checks["ALL_PASS"] = all(checks.values())
    return checks


def render_console(metrics: dict, mc: dict | None = None) -> str:
    lines = [
        "=" * 58,
        f"  BACKTEST {metrics['start']} → {metrics['end']}",
        "=" * 58,
        f"  Equity finale     : {metrics['final_equity']:>12,.0f} $",
        f"  CAGR              : {metrics['cagr']:>11.2%}"
        + (f"   (SPY B&H : {metrics['benchmark_cagr']:.2%})" if metrics.get("benchmark_cagr") is not None else ""),
        f"  Volatilité ann.   : {metrics['volatility']:>11.2%}",
        f"  Sharpe / Sortino  : {metrics['sharpe']:>6.2f} / {metrics['sortino']:.2f}",
        f"  Max drawdown      : {metrics['max_dd']:>11.2%}  ({metrics['max_dd_duration_days']} j)",
        f"  Profit factor     : {metrics['profit_factor']:>11.2f}",
        f"  Win rate / payoff : {metrics['win_rate']:>10.1%} / {metrics['payoff_ratio']:.2f}",
        f"  Expectancy (R)    : {metrics['expectancy_r']:>11.2f}",
        f"  Exposition moy.   : {metrics['avg_exposure']:>11.1%}",
        f"  Trades ({metrics['n_trades']}) /an   : {metrics['trades_per_year']:>11.1f}",
        f"  Sorties           : {metrics['exit_reasons']}",
    ]
    if mc and mc.get("runs"):
        lines.append(f"  Monte Carlo DD    : p50 {mc['dd_p50']:.1%} · p95 {mc['dd_p95']:.1%}"
                     f" · max {mc['dd_max']:.1%}  ({mc['runs']} runs)")
    lines.append("=" * 58)
    return "\n".join(lines)


def render_html(result, metrics: dict, mc: dict, checks: dict,
                path: Path | None = None) -> Path:
    """Rapport HTML autonome : métriques + equity curve + drawdown (SVG via matplotlib
    si dispo, sinon tableau seul)."""
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = path or REPORT_DIR / "backtest_report.html"

    chart_html = ""
    try:
        import base64
        import io
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(10, 7), sharex=True,
                                       gridspec_kw={"height_ratios": [3, 1]})
        ax1.plot(result.equity.index, result.equity.values, label="Stratégie", lw=1.2)
        if result.benchmark is not None:
            ax1.plot(result.benchmark.index, result.benchmark.values,
                     label="SPY B&H", lw=1.0, alpha=0.7)
        ax1.set_yscale("log")
        ax1.legend(); ax1.set_title("Equity (échelle log)")
        dd = 1.0 - result.equity / result.equity.cummax()
        ax2.fill_between(dd.index, -dd.values, 0, color="crimson", alpha=0.5)
        ax2.set_title("Drawdown")
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=100, bbox_inches="tight")
        plt.close(fig)
        b64 = base64.b64encode(buf.getvalue()).decode()
        chart_html = f'<img src="data:image/png;base64,{b64}" style="max-width:100%">'
    except Exception as e:
        chart_html = f"<p><i>Graphique indisponible : {e}</i></p>"

    rows = "".join(
        f"<tr><td>{k}</td><td>{v}</td></tr>"
        for k, v in {**metrics, **{f"mc_{k}": v for k, v in mc.items()},
                     **{f"check: {k}": v for k, v in checks.items()}}.items()
    )
    html = f"""<!doctype html><html><head><meta charset="utf-8">
<title>Backtest Momentum + Régime</title>
<style>body{{font-family:system-ui;margin:2em;background:#111;color:#ddd}}
table{{border-collapse:collapse}}td{{border:1px solid #444;padding:4px 10px}}
h1{{color:#7fd}}</style></head><body>
<h1>Momentum + Filtre de Régime — Rapport de backtest</h1>
<p><b>⚠️ Avertissement :</b> outil éducatif/expérimental, pas un conseil en
investissement. Univers = composition actuelle des indices → <b>biais du
survivant</b> : les performances historiques sont surestimées.</p>
{chart_html}
<table>{rows}</table></body></html>"""
    path.write_text(html, encoding="utf-8")
    log.info(f"Rapport HTML : {path}")
    return path
