"""
tools/validate_momentum_config.py — Validation temporelle de la config candidate.

On exécute BASELINE et CANDIDATE (vix_riskoff=23 + exposure_cap.BULL=0.80) sur les
MÊMES données, puis on découpe l'equity ANNÉE PAR ANNÉE et on compare rendement +
drawdown intra-annuel. Question clé (anti-sur-ajustement) : la réduction de
drawdown est-elle CONSTANTE dans le temps, ou portée par une seule année chanceuse ?
On vérifie aussi les DEUX MOITIÉS (2012→2019 vs 2019→2026) : un vrai effet tient
dans les deux.

Usage : .\\venv\\Scripts\\python.exe tools\\validate_momentum_config.py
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
logging.basicConfig(level=logging.WARNING)
logging.getLogger("momentum").setLevel(logging.ERROR)

from momentum.backtester import Backtester          # noqa: E402
from momentum.cfg import load_config, set_           # noqa: E402

CANDIDATE = {"regime.vix_riskoff": 23.0, "regime.exposure_cap.BULL": 0.80}


def _metrics(eq: pd.Series) -> tuple[float, float, float]:
    eq = pd.Series(eq).dropna()
    rets = eq.pct_change().dropna()
    years = max(len(eq) / 252.0, 1e-9)
    cagr = (eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1 if len(eq) > 1 else 0.0
    sharpe = float(rets.mean() / rets.std() * np.sqrt(252)) if rets.std() else 0.0
    dd = float((1 - eq / eq.cummax()).max())
    return cagr, sharpe, dd


def main() -> int:
    cfg0 = load_config(None)
    print("Chargement des données (une seule fois)…", flush=True)
    shared = Backtester(cfg0).data

    eq_base = Backtester(cfg0, data=shared).run().equity.dropna()
    cfg_c = cfg0
    for k, v in CANDIDATE.items():
        cfg_c = set_(cfg_c, k, v)
    eq_cand = Backtester(cfg_c, data=shared).run().equity.dropna()
    print("Backtests terminés.\n", flush=True)

    print("=" * 66)
    print("  VALIDATION TEMPORELLE — baseline vs candidate (vix23 + expo0.80)")
    print("  Rendement et drawdown intra-annuel, année par année")
    print("=" * 66)
    print(f"  {'Annee':5} | {'Ret base':>8} {'DD base':>8} | {'Ret cand':>8} {'DD cand':>8} | DD")
    years = sorted(set(eq_base.index.year) | set(eq_cand.index.year))
    valid = cand_wins = 0
    for y in years:
        b = eq_base[eq_base.index.year == y]
        c = eq_cand[eq_cand.index.year == y]
        if len(b) < 2 or len(c) < 2:
            continue
        valid += 1
        rb, ddb = b.iloc[-1] / b.iloc[0] - 1, (1 - b / b.cummax()).max()
        rc, ddc = c.iloc[-1] / c.iloc[0] - 1, (1 - c / c.cummax()).max()
        better = ddc < ddb
        cand_wins += better
        print(f"  {y:5} | {rb:>7.1%} {ddb:>7.1%} | {rc:>7.1%} {ddc:>7.1%} | "
              f"{'cand +' if better else 'base'}")

    print("\n" + "=" * 66)
    print("  LES DEUX MOITIÉS (un vrai effet tient dans les deux)")
    print("=" * 66)
    mid = pd.Timestamp("2019-06-01", tz=eq_base.index.tz)
    halves = [
        ("2012 → 2019", eq_base[eq_base.index < mid], eq_cand[eq_cand.index < mid]),
        ("2019 → 2026", eq_base[eq_base.index >= mid], eq_cand[eq_cand.index >= mid]),
    ]
    for label, half_base, half_cand in halves:
        cb, sb, db = _metrics(half_base)
        cc, sc, dc = _metrics(half_cand)
        print(f"  {label}")
        print(f"     baseline  : CAGR {cb:>6.1%} | Sharpe {sb:>5.2f} | DD {db:>6.1%}")
        print(f"     candidate : CAGR {cc:>6.1%} | Sharpe {sc:>5.2f} | DD {dc:>6.1%}")

    print(f"\n  Années où la candidate a un drawdown PLUS PETIT : {cand_wins}/{valid}")
    print("  → effet robuste si la candidate gagne dans la grande majorité des années")
    print("    ET tient dans les deux moitiés.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
