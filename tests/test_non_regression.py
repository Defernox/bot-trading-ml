"""
Non-régression des FEATURES et du SIZING par défaut (rejeu du mémoire)
======================================================================
rejeu_memoire/ (non suivi par git) rejoue la stratégie avec le code du bot :
FeatureEngineer.compute_technical / merge_macro / build_feature_matrix et
RiskManager().size_position. Tout changement de features ou de sizing doit
passer par une option de config, avec par défaut le comportement d'origine.

L'empreinte de référence (tests/donnees/non_regression.json) a été calculée
le 06/11/2026 AVANT les changements « noyau + satellite ML ». Ce test prouve
que, avec la config du dépôt :
  - les indicateurs (format FRED du rejeu ET format point-in-time du bot) ;
  - la matrice d'entraînement et la ligne live (latest_features) ;
  - la fraction de Kelly et la taille des ordres de RiskManager() ;
sont strictement identiques à ce qu'ils étaient.

Regénérer (seulement si un changement VOULU du comportement par défaut a été
validé) : venv\\Scripts\\python.exe tests\\test_non_regression.py --ecrire
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REFERENCE = Path(__file__).parent / "donnees" / "non_regression.json"


def _ohlcv(n: int = 620, graine: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(graine)
    idx = pd.bdate_range("2023-01-02", periods=n, tz="UTC")
    close = 100 * np.exp(np.cumsum(rng.normal(0.0004, 0.018, n)))
    ouv = close * (1 + rng.normal(0, 0.004, n))
    haut = np.maximum(close, ouv) * (1 + np.abs(rng.normal(0, 0.006, n)))
    bas = np.minimum(close, ouv) * (1 - np.abs(rng.normal(0, 0.006, n)))
    vol = rng.integers(1_000_000, 5_000_000, n).astype(float)
    return pd.DataFrame({"open": ouv, "high": haut, "low": bas, "close": close,
                         "volume": vol}, index=idx)


def _macro_fred(index: pd.DatetimeIndex, graine: int = 7) -> pd.DataFrame:
    """Format FRED brut de fetch_macro (celui du rejeu)."""
    rng = np.random.default_rng(graine)
    n = len(index)
    return pd.DataFrame({
        "T10Y2Y": 0.5 + np.cumsum(rng.normal(0, 0.02, n)),
        "VIXCLS": 18 + np.abs(np.cumsum(rng.normal(0, 0.4, n))) % 15,
        "FEDFUNDS": 4.0 + np.cumsum(rng.normal(0, 0.005, n)),
        "DTWEXBGS": 120 + np.cumsum(rng.normal(0, 0.2, n)),
    }, index=index)


def _macro_pit(index: pd.DatetimeIndex, graine: int = 11) -> pd.DataFrame:
    """Format point-in-time de fetch_macro_features (celui du bot)."""
    rng = np.random.default_rng(graine)
    n = len(index)
    dispo = index + pd.Timedelta(hours=21)
    vix = pd.Series(18 + np.abs(np.cumsum(rng.normal(0, 0.4, n))) % 15, index=dispo)
    dxy = pd.Series(100 + np.cumsum(rng.normal(0, 0.2, n)), index=dispo)
    df = pd.DataFrame({"vix": vix, "vix_momentum_5d": vix.pct_change(5), "dxy": dxy,
                       "dxy_momentum_5d": dxy.pct_change(5),
                       "spread_10y2y": 0.4 + np.cumsum(rng.normal(0, 0.02, n)),
                       "fedfunds": 4.0 + np.cumsum(rng.normal(0, 0.005, n))})
    df.attrs["point_in_time"] = True
    return df


def _resume(df: pd.DataFrame) -> dict:
    num = df.select_dtypes("number")
    return {"forme": list(df.shape), "colonnes": list(df.columns),
            "sommes": {c: float(np.round(np.nansum(num[c].to_numpy(dtype=float)), 6))
                       for c in num.columns}}


def empreinte() -> dict:
    from ml.feature_engineering import FeatureEngineer
    from ml.risk_manager import RiskManager

    fe = FeatureEngineer()
    df = _ohlcv()
    out: dict = {}

    tech = fe.compute_technical(df)
    out["techniques"] = _resume(tech[[c for c in fe.FEATURE_COLS if c in tech.columns]])

    fred = _macro_fred(df.index)
    X, y = fe.build_feature_matrix(df, fred, forward_days=5, threshold=0.01)
    out["matrice_fred"] = _resume(X)
    out["cible_fred"] = [int(y.sum()), int(len(y))]

    pit = _macro_pit(df.index)
    X2, y2 = fe.build_feature_matrix(df, pit, forward_days=5, threshold=0.01, ticker="NVDA")
    out["matrice_pit"] = _resume(X2)
    out["cible_pit"] = [int(y2.sum()), int(len(y2))]
    live = fe.latest_features(df, pit, fill_values=X2.median(numeric_only=True), ticker="NVDA")
    out["ligne_live"] = {c: float(np.round(v, 8)) for c, v in live.iloc[0].items()}

    X3, _ = fe.build_feature_matrix(df, None, forward_days=5, threshold=0.01)
    out["matrice_sans_macro"] = _resume(X3)

    rm = RiskManager()
    tailles = []
    for prob in (0.40, 0.50, 0.55, 0.60, 0.65, 0.70, 0.80, 0.95):
        for prix in (9.5, 77.2, 186.73, 427.01, 1250.0):
            for capital in (10_000.0, 49_217.47, 100_000.0):
                o = rm.size_position("TEST", "buy", prix, capital, win_prob=prob)
                tailles.append([prob, prix, capital, o.qty, round(o.notional, 4),
                                o.kelly_f, round(o.stop_loss, 6), round(o.take_profit, 6)])
    out["tailles"] = tailles
    out["kelly"] = [[p, rm.kelly_f(p)] for p in (0.3, 0.45, 0.5, 0.6, 0.65, 0.75, 0.9)]
    return out


def test_features_et_sizing_par_defaut_inchanges():
    ref = json.loads(REFERENCE.read_text(encoding="utf-8"))
    cur = json.loads(json.dumps(empreinte()))      # mêmes types que le JSON
    for cle in ref:
        assert cur[cle] == ref[cle], f"comportement par défaut modifié : {cle}"
    assert set(cur) == set(ref)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    if "--ecrire" in sys.argv:
        REFERENCE.parent.mkdir(parents=True, exist_ok=True)
        REFERENCE.write_text(json.dumps(empreinte(), indent=1, ensure_ascii=False),
                             encoding="utf-8")
        print(f"Empreinte écrite : {REFERENCE}")
