"""Tests du module scalping/ : config, indicateurs, moteur sur données synthétiques."""

import numpy as np
import pandas as pd
import pytest

from scalping.backtester import Backtester
from scalping.cfg import get, load_config, set_
from scalping.indicators import enrich

NY = "America/New_York"


def make_day(day="2024-03-05", n=390):
    """Une séance 1-min plate à 100 $, OR = [99.9, 100.2] sur les 15 1res minutes."""
    idx = pd.date_range(f"{day} 09:30", periods=n, freq="min", tz=NY)
    df = pd.DataFrame({"open": 100.0, "high": 100.0, "low": 100.0,
                       "close": 100.0, "volume": 1000.0}, index=idx)
    df.iloc[0, df.columns.get_loc("high")] = 100.2
    df.iloc[0, df.columns.get_loc("low")] = 99.9
    return df


def base_cfg():
    """Config de test : paramètres épinglés, indépendants des réglages
    courants de config.yaml (qui évoluent avec les itérations de backtest)."""
    cfg = load_config()
    cfg = set_(cfg, "vwap_reversion.enabled", False)
    cfg = set_(cfg, "risk.sides", ["long"])
    cfg = set_(cfg, "orb.stop_frac", 0.5)
    cfg = set_(cfg, "orb.tp_r", 1.5)
    cfg = set_(cfg, "orb.vwap_filter", False)
    cfg = set_(cfg, "orb.min_relvol", 0.0)
    cfg = set_(cfg, "orb.min_gap_pct", 0.0)
    cfg = set_(cfg, "session.entry_cutoff", "12:00")
    return cfg


def set_bar(df, i, o, h, l, c):
    df.iloc[i, [df.columns.get_loc(x) for x in ("open", "high", "low", "close")]] = \
        [o, h, l, c]


# ---------------------------------------------------------------- config
def test_config_charge_et_acces():
    cfg = load_config()
    assert isinstance(get(cfg, "universe.tickers"), list)
    assert get(cfg, "live.enabled") is False
    v = set_(cfg, "orb.tp_r", 9.9)
    assert get(v, "orb.tp_r") == 9.9 and get(cfg, "orb.tp_r") != 9.9


# ---------------------------------------------------------------- indicateurs
def test_enrich_vwap_et_opening_range():
    cfg = base_cfg()
    out = enrich(make_day(), cfg)
    # VWAP 1re barre = prix typique de la 1re barre
    tp0 = (100.2 + 99.9 + 100.0) / 3
    assert out["vwap"].iloc[0] == pytest.approx(tp0)
    assert out["or_high"].iloc[-1] == pytest.approx(100.2)
    assert out["or_low"].iloc[-1] == pytest.approx(99.9)
    # z indisponible avant 30 barres de fenêtre
    assert np.isnan(out["z"].iloc[10])


# ---------------------------------------------------------------- moteur ORB
def test_orb_long_target():
    cfg = base_cfg()
    df = make_day()
    # 10:00 : cassure de 100.2 ; stop = 100.05, risque 0.15, cible ≈ 100.425
    set_bar(df, 30, 100.10, 100.30, 100.10, 100.25)
    set_bar(df, 31, 100.43, 100.60, 100.40, 100.55)   # cible touchée
    res = Backtester(cfg, data={"TST": df}).run()
    assert len(res.trades) == 1
    tr = res.trades.iloc[0]
    assert tr["setup"] == "ORB" and tr["side"] == "long"
    assert tr["reason"] == "TARGET" and tr["pnl"] > 0


def test_orb_stop_meme_barre():
    cfg = base_cfg()
    df = make_day()
    # cassure PUIS retour sous le stop (100.05) dans la même barre → STOP compté
    set_bar(df, 30, 100.10, 100.30, 99.95, 100.00)
    res = Backtester(cfg, data={"TST": df}).run()
    assert len(res.trades) == 1
    tr = res.trades.iloc[0]
    assert tr["reason"] == "STOP" and tr["pnl"] < 0


def test_orb_flat_fin_de_seance():
    cfg = base_cfg()
    df = make_day()
    set_bar(df, 30, 100.10, 100.25, 100.10, 100.22)   # cassure sans suite
    for i in range(31, 390):
        set_bar(df, i, 100.20, 100.30, 100.10, 100.20)  # ni stop ni cible
    res = Backtester(cfg, data={"TST": df}).run()
    assert len(res.trades) == 1
    tr = res.trades.iloc[0]
    assert tr["reason"] == "FLAT"
    assert tr["exit_time"].strftime("%H:%M") == "15:55"


def test_pas_de_position_overnight():
    cfg = base_cfg()
    df = pd.concat([make_day("2024-03-05"), make_day("2024-03-06")])
    set_bar(df, 30, 100.10, 100.25, 100.10, 100.22)
    for i in range(31, 390):
        set_bar(df, i, 100.20, 100.30, 100.10, 100.20)
    res = Backtester(cfg, data={"TST": df}).run()
    # le trade du jour 1 est clôturé le jour 1
    assert (res.trades["entry_time"].dt.date == res.trades["exit_time"].dt.date).all()


# ---------------------------------------------------------------- métriques
def test_metrics_et_acceptance():
    from scalping.report import acceptance, compute_metrics
    cfg = base_cfg()
    df = make_day()
    set_bar(df, 30, 100.10, 100.30, 100.10, 100.25)
    set_bar(df, 31, 100.43, 100.60, 100.40, 100.55)
    res = Backtester(cfg, data={"TST": df}).run()
    m = compute_metrics(res, cfg)
    assert m["n_trades"] == 1 and m["total_pnl"] == pytest.approx(
        res.trades["pnl"].sum())
    checks = acceptance(m, cfg)
    assert checks["min_trades"] is False      # 1 trade < 500
    assert checks["ALL_PASS"] is False
