"""
tools/tune_momentum_risk.py — Scan de configs « risque-ajusté » du momentum (objectif B).

But : maximiser Sharpe / **Calmar (CAGR ÷ MaxDD)** et MAÎTRISER le drawdown, pas le
rendement brut. On charge + enrichit les données UNE seule fois, puis on rejoue
plusieurs variantes (cap d'exposition, risque/trade, dé-risquage VIX, diversification)
sur les MÊMES données → comparaison équitable et rapide. Le meilleur Calmar obtient
un tearsheet.

Usage : .\\venv\\Scripts\\python.exe tools\\tune_momentum_risk.py
Éditer VARIANTS pour tester ses propres réglages.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
logging.basicConfig(level=logging.WARNING)
logging.getLogger("momentum").setLevel(logging.ERROR)   # silence les warnings de risque

from momentum.backtester import Backtester          # noqa: E402
from momentum.cfg import load_config, set_           # noqa: E402
from momentum.report import compute_metrics          # noqa: E402

# Test de ROBUSTESSE : balayage fin du plafond d'expo autour de 0.80 (vix 23).
# Un bon réglage est STABLE sur la plage ; si seul 0.80 plonge → sur-ajustement.
VARIANTS = [
    ("vix23_expo_0.76",  {"regime.vix_riskoff": 23.0, "regime.exposure_cap.BULL": 0.76}),
    ("vix23_expo_0.78",  {"regime.vix_riskoff": 23.0, "regime.exposure_cap.BULL": 0.78}),
    ("vix23_expo_0.80",  {"regime.vix_riskoff": 23.0, "regime.exposure_cap.BULL": 0.80}),
    ("vix23_expo_0.82",  {"regime.vix_riskoff": 23.0, "regime.exposure_cap.BULL": 0.82}),
    ("vix23_expo_0.84",  {"regime.vix_riskoff": 23.0, "regime.exposure_cap.BULL": 0.84}),
]


def main() -> int:
    cfg0 = load_config(None)
    print("Chargement + enrichissement des données (une seule fois)…", flush=True)
    shared = Backtester(cfg0).data

    rows = []
    for name, overrides in VARIANTS:
        cfg = cfg0
        for k, v in overrides.items():
            cfg = set_(cfg, k, v)
        res = Backtester(cfg, data=shared).run()
        m = compute_metrics(res, cfg)
        calmar = (m["cagr"] / m["max_dd"]) if m["max_dd"] else 0.0
        rows.append({"variante": name, "CAGR": m["cagr"], "Sharpe": m["sharpe"],
                     "Sortino": m["sortino"], "MaxDD": m["max_dd"], "Calmar": calmar,
                     "PF": m["profit_factor"], "expo_moy": m["avg_exposure"],
                     "trades_an": m["trades_per_year"], "_res": res})
        print(f"  {name:20s} Sharpe {m['sharpe']:.2f} · DD {m['max_dd']:.1%} · "
              f"CAGR {m['cagr']:.2%} · Calmar {calmar:.2f}", flush=True)

    df = pd.DataFrame([{k: v for k, v in r.items() if not k.startswith("_")} for r in rows])
    df = df.sort_values("Calmar", ascending=False).reset_index(drop=True)
    out = ROOT / "data" / "reports" / "momentum_risk_scan.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out, index=False)

    show = df.copy()
    for c in ["CAGR", "MaxDD", "expo_moy"]:
        show[c] = (show[c] * 100).round(1).astype(str) + "%"
    for c in ["Sharpe", "Sortino", "Calmar", "PF", "trades_an"]:
        show[c] = show[c].round(2)
    print("\n" + "=" * 78)
    print("  SCAN RISQUE-AJUSTÉ MOMENTUM — trié par Calmar (CAGR ÷ MaxDD)")
    print("=" * 78)
    print(show.to_string(index=False))
    print(f"\n  CSV : {out}")

    best = max(rows, key=lambda r: (r["Calmar"], r["Sharpe"]))
    import tearsheet
    path = tearsheet.generate(best["_res"].equity, name="momentum_best",
                              benchmark=best["_res"].benchmark,
                              title=f"Momentum risk-managed — {best['variante']}")
    print(f"  Meilleur Calmar : {best['variante']} → tearsheet {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
