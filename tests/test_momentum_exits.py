"""Tests règles de sortie — chaque type de sortie doit se déclencher correctement."""

import pandas as pd
import pytest

from momentum.cfg import load_config
from momentum.exits import check_position, regime_exit_actions
from momentum.portfolio import Position


@pytest.fixture
def cfg():
    """Paramètres de sortie PINNÉS — les tests vérifient les mécanismes,
    pas les valeurs tunées de config.yaml."""
    from momentum.cfg import set_
    c = load_config()
    for k, v in {"exits.stop_atr_mult": 2.2, "exits.trail_atr_mult": 3.0,
                 "exits.trail_atr_mult_riskoff": 2.0, "exits.breakeven_r": 1.0,
                 "exits.partial_r": 2.0, "exits.time_stop_days": 45,
                 "exits.time_stop_min_r": 0.5, "exits.ema_exit_closes": 2}.items():
        c = set_(c, k, v)
    return c


def _pos(entry=100.0, stop=89.0):
    # risque initial 11 = 2.2 × ATR(5)
    return Position(ticker="AAA", setup="A", entry_date="2024-01-02",
                    entry_price=entry, shares=300, stop=stop,
                    initial_risk=entry - stop, highest_close=entry, sector="tech")


def _bar(o, h, l, c, atr22=5.0, ema50=None):
    return pd.Series({"Open": o, "High": h, "Low": l, "Close": c,
                      "atr22": atr22, "ema50": ema50 if ema50 is not None else c - 10})


def test_stop_initial_hit(cfg):
    pos = _pos()
    orders = check_position(pos, _bar(95, 96, 88, 90), cfg)
    assert len(orders) == 1
    assert orders[0].reason == "stop_initial"
    assert orders[0].fraction == 1.0
    assert orders[0].price == pytest.approx(89.0)   # ouverture > stop → au stop


def test_stop_gap_below_fills_at_open(cfg):
    pos = _pos()
    orders = check_position(pos, _bar(85, 86, 84, 85), cfg)
    assert orders[0].price == pytest.approx(85.0)   # gap sous le stop → ouverture


def test_breakeven_at_1r(cfg):
    pos = _pos()   # R = 11 → +1R = 111
    check_position(pos, _bar(105, 112, 104, 110), cfg)
    assert pos.breakeven_done
    assert pos.stop >= 100.0   # remonté au moins à l'entrée


def test_partial_take_profit_at_2r(cfg):
    pos = _pos()   # +2R = 122
    orders = check_position(pos, _bar(115, 123, 114, 120), cfg)
    tps = [o for o in orders if o.reason == "take_profit"]
    assert len(tps) == 1
    assert tps[0].fraction == pytest.approx(1 / 3, rel=0.01)
    assert tps[0].price == pytest.approx(122.0)
    assert pos.partial_done
    # ne se redéclenche pas le lendemain
    orders2 = check_position(pos, _bar(120, 124, 119, 121), cfg)
    assert not [o for o in orders2 if o.reason == "take_profit"]


def test_trailing_never_goes_down(cfg):
    pos = _pos()
    check_position(pos, _bar(110, 130, 109, 130, atr22=5.0), cfg)
    stop_high = pos.stop   # 130 - 15 = 115
    assert stop_high == pytest.approx(115.0)
    # le prix retombe : le stop NE DESCEND PAS
    check_position(pos, _bar(120, 121, 116, 118, atr22=8.0), cfg)
    assert pos.stop >= stop_high


def test_ema50_exit_after_2_closes(cfg):
    pos = _pos()
    bar_under = _bar(100, 101, 96, 97, ema50=99.0)
    assert not check_position(pos, bar_under, cfg)          # 1re clôture sous EMA50
    orders = check_position(pos, bar_under, cfg)            # 2e clôture
    assert orders and orders[0].reason == "ema50"
    assert orders[0].price is None                          # exécution à l'ouverture J+1


def test_ema50_counter_resets(cfg):
    pos = _pos()
    check_position(pos, _bar(100, 101, 96, 97, ema50=99.0), cfg)   # sous
    check_position(pos, _bar(100, 103, 99, 102, ema50=99.0), cfg)  # au-dessus → reset
    orders = check_position(pos, _bar(100, 101, 96, 97, ema50=99.0), cfg)
    assert not orders   # compteur reparti de zéro


def test_time_stop(cfg):
    pos = _pos()
    pos.days_held = 44
    pos.reached_half_r = False
    orders = check_position(pos, _bar(100, 101, 99, 100, ema50=95.0), cfg)
    assert orders and orders[0].reason == "time_stop"


def test_time_stop_not_if_half_r_reached(cfg):
    pos = _pos()
    pos.days_held = 44
    pos.reached_half_r = True
    orders = check_position(pos, _bar(100, 101, 99, 100, ema50=95.0), cfg)
    assert not orders


def test_regime_exit_sells_losers_keeps_winners(cfg):
    loser = _pos()                       # R courant ~0
    winner = _pos()
    winner.ticker = "BBB"
    prices = {"AAA": 101.0, "BBB": 120.0}   # BBB à +1.8R (> +1R)
    orders = regime_exit_actions({"AAA": loser, "BBB": winner}, prices, cfg)
    tickers = {o.ticker for o in orders}
    assert "AAA" in tickers and "BBB" not in tickers
    assert all(o.reason == "regime" for o in orders)
