"""
backtester.py — Moteur événementiel intraday (barres 1 minute).

Boucle minute par minute, jour par jour, sur tout l'univers en même temps
(nécessaire pour le plafond de positions simultanées et le stop journalier).

Modèle d'exécution volontairement PESSIMISTE :
- entrée ORB = ordre stop : rempli à max(open, niveau) + coûts (gap traversé
  → rempli à l'open, donc pire) ;
- entrée VWAP = ordre marché à l'open de la barre SUIVANT le signal ;
- stop de protection : rempli à min(open, stop) − coûts pour un long ;
- si le stop ET l'objectif sont touchés dans la même barre → on compte le STOP ;
- coûts (demi-spread + slippage) appliqués à chaque côté ;
- tout est liquidé à `session.force_flat` : aucune position overnight.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from scalping.cfg import get, set_
from scalping.indicators import _hm_to_mod, enrich

log = logging.getLogger("scalping.backtester")


@dataclass
class Position:
    ticker: str
    setup: str          # "ORB" | "VWAP"
    side: int           # +1 long, -1 short
    qty: int
    entry_time: pd.Timestamp
    entry: float        # prix d'entrée coûts inclus
    stop: float
    target: float       # NaN pour VWAP (objectif dynamique = VWAP courante)
    risk_per_share: float


@dataclass
class Result:
    trades: pd.DataFrame
    daily: pd.DataFrame          # index date : pnl, equity, n_trades
    start_equity: float
    cfg: dict = field(repr=False, default=None)


class Backtester:
    def __init__(self, cfg: dict, start: str | None = None, end: str | None = None,
                 data: dict[str, pd.DataFrame] | None = None, refresh: bool = True):
        self.cfg = cfg
        if data is None:
            from scalping.data_loader import load_universe
            data = load_universe(cfg, refresh=refresh, start=start, end=end)
        self.data = data  # brut (réutilisable entre variantes de config)

    # ---------------------------------------------------------------- run
    def run(self, cfg: dict | None = None) -> Result:
        cfg = cfg or self.cfg
        cost = float(get(cfg, "costs.cost_bps_per_side", 3)) / 10_000.0
        equity = float(get(cfg, "risk.start_equity", 100_000))
        start_equity = equity
        risk_pct = float(get(cfg, "risk.risk_per_trade_pct", 0.5)) / 100.0
        max_pos_pct = float(get(cfg, "risk.max_position_pct", 25)) / 100.0
        max_conc = int(get(cfg, "risk.max_concurrent", 3))
        daily_stop = float(get(cfg, "risk.daily_stop_pct", 2.0)) / 100.0
        sides = [(+1 if s == "long" else -1) for s in get(cfg, "risk.sides", ["long"])]
        cutoff = _hm_to_mod(get(cfg, "session.entry_cutoff", "12:00"))
        flat_mod = _hm_to_mod(get(cfg, "session.force_flat", "15:55"))

        orb_on = bool(get(cfg, "orb.enabled", True))
        orb_min_pct = float(get(cfg, "orb.min_or_pct", 0.10)) / 100.0
        orb_max_pct = float(get(cfg, "orb.max_or_pct", 1.50)) / 100.0
        orb_stop_frac = float(get(cfg, "orb.stop_frac", 0.5))
        orb_tp_r = float(get(cfg, "orb.tp_r", 1.5))
        orb_vwap_filter = bool(get(cfg, "orb.vwap_filter", False))
        orb_min_relvol = float(get(cfg, "orb.min_relvol", 0.0))
        orb_min_gap = float(get(cfg, "orb.min_gap_pct", 0.0))
        vwr_on = bool(get(cfg, "vwap_reversion.enabled", True))
        vwr_start = _hm_to_mod(get(cfg, "vwap_reversion.start_after", "10:00"))
        vwr_z = float(get(cfg, "vwap_reversion.z_entry", 2.0))
        vwr_stop_atr = float(get(cfg, "vwap_reversion.stop_atr", 1.5))
        vwr_max_day = int(get(cfg, "vwap_reversion.max_trades_per_day", 2))

        enriched = {t: enrich(df, cfg) for t, df in self.data.items()}
        all_days = sorted({d for df in enriched.values() for d in df["day"].unique()})
        by_day = {t: dict(tuple(df.groupby("day", sort=False))) for t, df in enriched.items()}

        trades: list[dict] = []
        daily_rows: list[dict] = []

        for day in all_days:
            day_data: dict[str, dict[str, np.ndarray]] = {}
            for t, groups in by_day.items():
                g = groups.get(day)
                if g is None or len(g) < 30:
                    continue
                day_data[t] = {c: g[c].to_numpy() for c in
                               ("open", "high", "low", "close", "mod",
                                "vwap", "atr", "z", "or_high", "or_low",
                                "gap_pct", "or_relvol")}
                day_data[t]["ts"] = g.index
                day_data[t]["ptr"] = 0
            if not day_data:
                continue

            minutes = np.unique(np.concatenate([d["mod"] for d in day_data.values()]))
            positions: dict[str, Position] = {}
            done_orb: set[str] = set()
            vwr_count: dict[str, int] = {}
            pending_vwr: dict[str, tuple[int, str]] = {}   # ticker -> (side, setup) à exécuter à l'open suivante
            day_pnl = 0.0
            halted = False
            day_equity_start = equity
            n_trades_start = len(trades)

            def close_position(p: Position, price: float, ts, reason: str):
                nonlocal day_pnl, equity
                exit_px = price * (1 - cost * p.side)   # coûts au débouclage
                pnl = (exit_px - p.entry) * p.side * p.qty
                day_pnl += pnl
                equity += pnl
                trades.append({
                    "ticker": p.ticker, "setup": p.setup,
                    "side": "long" if p.side > 0 else "short",
                    "entry_time": p.entry_time, "exit_time": ts,
                    "entry": p.entry, "exit": exit_px, "qty": p.qty,
                    "pnl": pnl,
                    "r": pnl / (p.risk_per_share * p.qty) if p.risk_per_share else np.nan,
                    "reason": reason,
                })

            def try_open(t: str, setup: str, side: int, entry_px: float,
                         stop: float, target: float, ts) -> bool:
                nonlocal equity
                entry = entry_px * (1 + cost * side)    # coûts à l'entrée
                risk_ps = abs(entry - stop)
                if risk_ps <= 0 or not np.isfinite(risk_ps):
                    return False
                qty = int(min(equity * risk_pct / risk_ps,
                              equity * max_pos_pct / entry))
                if qty < 1:
                    return False
                # noqa B023 : `positions` est recréé À CHAQUE itération du jour,
                # comme cette closure — la liaison est donc stable (faux positif).
                positions[t] = Position(t, setup, side, qty, ts, entry,  # noqa: B023
                                        stop, target, risk_ps)
                return True

            for mod in minutes:
                for t, d in day_data.items():
                    i = d["ptr"]
                    if i >= len(d["mod"]) or d["mod"][i] != mod:
                        continue
                    d["ptr"] = i + 1
                    o, h, l, c = d["open"][i], d["high"][i], d["low"][i], d["close"][i]
                    ts = d["ts"][i]

                    # ---- 1) gestion des positions ouvertes
                    p = positions.get(t)
                    if p is not None:
                        target = p.target if np.isfinite(p.target) else d["vwap"][i]
                        if mod >= flat_mod or halted:
                            close_position(p, c, ts, "FLAT" if not halted else "HALT")
                            positions.pop(t)
                        elif p.side > 0 and (o <= p.stop or l <= p.stop):
                            close_position(p, min(o, p.stop), ts, "STOP")
                            positions.pop(t)
                        elif p.side < 0 and (o >= p.stop or h >= p.stop):
                            close_position(p, max(o, p.stop), ts, "STOP")
                            positions.pop(t)
                        elif p.side > 0 and h >= target:
                            close_position(p, max(o, target) if p.setup == "ORB" else target,
                                           ts, "TARGET")
                            positions.pop(t)
                        elif p.side < 0 and l <= target:
                            close_position(p, min(o, target) if p.setup == "ORB" else target,
                                           ts, "TARGET")
                            positions.pop(t)

                    # ---- 2) stop journalier (pertes réalisées du jour)
                    if not halted and day_pnl <= -daily_stop * day_equity_start:
                        halted = True

                    # ---- 3) entrées
                    if halted or mod >= cutoff or t in positions:
                        continue
                    if len(positions) >= max_conc:
                        pending_vwr.pop(t, None)
                        continue

                    # 3a. entrée VWAP différée (signal barre précédente → open courante)
                    if t in pending_vwr:
                        side, _ = pending_vwr.pop(t)
                        atr = d["atr"][i]
                        if np.isfinite(atr) and atr > 0:
                            stop = o - side * vwr_stop_atr * atr
                            if try_open(t, "VWAP", side, o, stop, np.nan, ts):
                                vwr_count[t] = vwr_count.get(t, 0) + 1
                                # stop touché dans la barre d'entrée → compté (pessimiste)
                                p2 = positions[t]
                                if (side > 0 and l <= p2.stop) or (side < 0 and h >= p2.stop):
                                    close_position(p2, p2.stop, ts, "STOP")
                                    positions.pop(t)
                                continue

                    # 3b. ORB : cassure du range d'ouverture (ordre stop)
                    orh, orl = d["or_high"][i], d["or_low"][i]
                    if (orb_on and t not in done_orb
                            and np.isfinite(orh) and np.isfinite(orl)
                            and mod >= _hm_to_mod(get(cfg, "session.open", "09:30"))
                                        + int(get(cfg, "orb.or_minutes", 15))):
                        rng = orh - orl
                        ok_range = orb_min_pct <= rng / c <= orb_max_pct if c > 0 else False
                        if ok_range and orb_min_relvol > 0:
                            rv = d["or_relvol"][i]
                            ok_range = np.isfinite(rv) and rv >= orb_min_relvol
                        if ok_range and orb_min_gap > 0:
                            gp = d["gap_pct"][i]
                            ok_range = np.isfinite(gp) and gp >= orb_min_gap
                        if ok_range:
                            fill = None
                            if +1 in sides and h >= orh:
                                side, level = +1, orh
                                fill = max(o, orh)
                            elif -1 in sides and l <= orl:
                                side, level = -1, orl
                                fill = min(o, orl)
                            if fill is not None and orb_vwap_filter:
                                # cassure à contre-tendance intraday (VWAP) →
                                # breakout consommé pour la journée, pas de trade
                                vw = d["vwap"][i]
                                if np.isfinite(vw) and (c - vw) * side < 0:
                                    done_orb.add(t)
                                    fill = None
                            if fill is not None:
                                stop = level - side * orb_stop_frac * rng
                                risk = abs(fill - stop)
                                target = fill + side * orb_tp_r * risk
                                if try_open(t, "ORB", side, fill, stop, target, ts):
                                    done_orb.add(t)
                                    # stop touché dans la barre d'entrée → compté (pessimiste)
                                    p2 = positions[t]
                                    if (side > 0 and l <= p2.stop) or (side < 0 and h >= p2.stop):
                                        close_position(p2, p2.stop, ts, "STOP")
                                        positions.pop(t)
                                    continue

                    # 3c. VWAP reversion : signal sur le close → exécution à l'open suivante
                    z = d["z"][i]
                    if (vwr_on and mod >= vwr_start and np.isfinite(z)
                            and vwr_count.get(t, 0) < vwr_max_day):
                        if z <= -vwr_z and +1 in sides:
                            pending_vwr[t] = (+1, "VWAP")
                        elif z >= vwr_z and -1 in sides:
                            pending_vwr[t] = (-1, "VWAP")

            # ---- fin de séance : sécurité (trous IEX après force_flat)
            for t, p in list(positions.items()):
                d = day_data[t]
                close_position(p, d["close"][-1], d["ts"][-1], "EOD")
                positions.pop(t)

            daily_rows.append({"day": day, "pnl": day_pnl, "equity": equity,
                               "n_trades": len(trades) - n_trades_start,
                               "halted": halted})

        trades_df = pd.DataFrame(trades)
        daily_df = pd.DataFrame(daily_rows).set_index("day") if daily_rows else pd.DataFrame()
        return Result(trades=trades_df, daily=daily_df,
                      start_equity=start_equity, cfg=cfg)


# ------------------------------------------------------------------ variantes
def robustness(cfg: dict, bt: "Backtester") -> pd.DataFrame:
    """±20 % sur les paramètres clés + coûts ×2. Réutilise les données chargées."""
    from scalping.report import compute_metrics
    base_cost = float(get(cfg, "costs.cost_bps_per_side", 3))
    variants = [("base", cfg)]
    for key, factor in [("orb.stop_frac", 0.8), ("orb.stop_frac", 1.2),
                        ("orb.tp_r", 0.8), ("orb.tp_r", 1.2),
                        ("vwap_reversion.z_entry", 0.8), ("vwap_reversion.z_entry", 1.2)]:
        v = set_(cfg, key, round(float(get(cfg, key)) * factor, 3))
        variants.append((f"{key}×{factor}", v))
    variants.append(("coûts×2", set_(cfg, "costs.cost_bps_per_side", base_cost * 2)))

    rows = []
    for name, v in variants:
        m = compute_metrics(bt.run(v), v)
        rows.append({"variante": name, "trades": m["n_trades"],
                     "pnl_total": round(m["total_pnl"], 0),
                     "profit_factor": round(m["profit_factor"], 2),
                     "sharpe": round(m["sharpe"], 2),
                     "max_dd_pct": round(m["max_dd_pct"], 1)})
    return pd.DataFrame(rows)
