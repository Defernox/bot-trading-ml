"""
tearsheet.py — Rapport de performance standardisé pour TOUTE stratégie du bot.

Entrée : une courbe d'equity (pd.Series indexée par date).
Sortie : un tearsheet HTML quantstats (Sharpe glissant, heatmap des rendements
mensuels, courbe underwater/drawdown, distribution, alpha/bêta vs benchmark).

Réutilisable tel quel : momentum aujourd'hui, backtester ML demain (Phase B) —
il suffit de lui passer la courbe d'equity et, en option, celle du benchmark.

Rendu HEADLESS (backend matplotlib « Agg ») : fonctionne en script/serveur sans
écran. N'effectue AUCUN appel réseau (le benchmark est passé en argument).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd

log = logging.getLogger("tearsheet")

OUT_DIR = Path(__file__).parent / "data" / "reports"


def _to_returns(equity) -> pd.Series:
    """Courbe d'equity → rendements quotidiens, index datetime tz-naïf."""
    eq = pd.Series(equity).dropna().sort_index()
    idx = pd.to_datetime(eq.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    eq.index = idx
    return eq.pct_change().dropna()


def generate(equity, *, name: str = "strategy", benchmark=None,
             title: str | None = None) -> Path:
    """Génère un tearsheet HTML quantstats et retourne le chemin du fichier.

    equity     : courbe d'equity de la stratégie (pd.Series datée).
    name       : suffixe du fichier (data/reports/tearsheet_<name>.html).
    benchmark  : courbe d'equity du benchmark (ex. buy & hold SPY), optionnelle.
    """
    import matplotlib
    matplotlib.use("Agg")                  # rendu sans écran (script/serveur)
    import quantstats as qs

    rets = _to_returns(equity)
    if len(rets) < 2:
        raise ValueError("Courbe d'equity vide ou trop courte pour un tearsheet")
    bench = _to_returns(benchmark) if benchmark is not None else None

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"tearsheet_{name}.html"
    qs.reports.html(rets, benchmark=bench, output=str(out),
                    title=title or f"Backtest — {name}",
                    download_filename=str(out))
    log.info(f"Tearsheet écrit : {out}")
    return out
