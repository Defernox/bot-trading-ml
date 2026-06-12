"""
exits.py — Gestion des positions et règles de sortie (vérifiées chaque jour).

Ordre d'application sur la barre du jour (OHLC) :
  1. stop courant touché (initial / break-even / trailing) → sortie totale
  2. prise de profit partielle 1/3 à +2R (une seule fois)
  3. break-even : stop remonté à l'entrée quand le gain atteint +1R
  4. trailing chandelier : plus_haut_depuis_entrée − 3×ATR(22) — ne descend jamais
  5. sortie de tendance : 2 clôtures consécutives sous EMA50 → sortie à l'ouverture J+1
  6. time stop : 45 j de bourse sans avoir atteint +0.5R → sortie
  7. sortie de régime (passage confirmé RISK_OFF) : gérée par le moteur via
     regime_exit_actions().

Chaque sortie porte sa raison : stop_initial, trailing, ema50, time_stop,
regime, take_profit, kill_switch.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from momentum.cfg import get
from momentum.portfolio import Position


@dataclass
class ExitOrder:
    ticker: str
    fraction: float          # 1.0 = sortie totale
    price: float | None      # None = à l'ouverture J+1 ; sinon prix intraday du jour
    reason: str


def _stop_fill_price(open_: float, stop: float) -> float:
    """Gap sous le stop → exécution à l'ouverture, sinon au niveau du stop."""
    return min(open_, stop)


def check_position(pos: Position, bar: pd.Series, cfg: dict,
                   risk_off: bool = False) -> list[ExitOrder]:
    """
    Applique les règles 1-6 sur la barre OHLC du jour et MET À JOUR la position
    (stop, plus haut, compteurs). Retourne les ordres de sortie à exécuter.
    """
    orders: list[ExitOrder] = []
    o, h, l, c = float(bar["Open"]), float(bar["High"]), float(bar["Low"]), float(bar["Close"])
    pos.days_held += 1
    r_high = pos.r_multiple(h)
    if r_high >= float(get(cfg, "exits.time_stop_min_r", 0.5)):
        pos.reached_half_r = True

    # 1. Stop touché (sur le low du jour)
    if l <= pos.stop:
        reason = "trailing" if (pos.breakeven_done or pos.partial_done) else "stop_initial"
        orders.append(ExitOrder(pos.ticker, 1.0, _stop_fill_price(o, pos.stop), reason))
        return orders

    # 2. Prise de profit partielle 1/3 à +2R
    partial_r = float(get(cfg, "exits.partial_r", 2.0))
    if not pos.partial_done and r_high >= partial_r:
        target = pos.entry_price + partial_r * pos.initial_risk
        fill = max(o, target) if o > target else target   # gap au-dessus → ouverture
        orders.append(ExitOrder(pos.ticker, float(get(cfg, "exits.partial_fraction", 1 / 3)),
                                fill, "take_profit"))
        pos.partial_done = True

    # 3. Break-even à +1R
    be_r = float(get(cfg, "exits.breakeven_r", 1.0))
    if not pos.breakeven_done and r_high >= be_r:
        pos.stop = max(pos.stop, pos.entry_price)
        pos.breakeven_done = True

    # 4. Trailing chandelier (jamais vers le bas) — resserré en RISK_OFF
    pos.highest_close = max(pos.highest_close, c)
    mult = float(get(cfg, "exits.trail_atr_mult", 3.0))
    if risk_off and pos.r_multiple(c) >= be_r:
        mult = float(get(cfg, "exits.trail_atr_mult_riskoff", 2.0))
    atr22 = float(bar.get("atr22") or 0.0)
    if atr22 > 0:
        pos.stop = max(pos.stop, pos.highest_close - mult * atr22)

    # 5. Sortie de tendance : 2 clôtures consécutives sous EMA50
    ema50 = bar.get("ema50")
    if pd.notna(ema50) and c < float(ema50):
        pos.closes_below_ema50 += 1
    else:
        pos.closes_below_ema50 = 0
    if pos.closes_below_ema50 >= int(get(cfg, "exits.ema_exit_closes", 2)):
        orders.append(ExitOrder(pos.ticker, 1.0, None, "ema50"))   # ouverture J+1
        return orders

    # 6. Time stop
    if pos.days_held >= int(get(cfg, "exits.time_stop_days", 45)) and not pos.reached_half_r:
        orders.append(ExitOrder(pos.ticker, 1.0, None, "time_stop"))
    return orders


def regime_exit_actions(positions: dict[str, Position], prices: dict[str, float],
                        cfg: dict) -> list[ExitOrder]:
    """
    Au passage CONFIRMÉ en RISK_OFF :
      - vendre immédiatement toutes les positions dont le gain < +1R ;
      - les autres : trailing resserré (appliqué ensuite par check_position(risk_off=True)).
    """
    be_r = float(get(cfg, "exits.breakeven_r", 1.0))
    out: list[ExitOrder] = []
    for t, pos in positions.items():
        price = prices.get(t, pos.entry_price)
        if pos.r_multiple(price) < be_r:
            out.append(ExitOrder(t, 1.0, None, "regime"))
    return out
