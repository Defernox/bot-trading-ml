"""
paper_trader.py — Exécution simulée quotidienne (mode `paper`).

À lancer chaque jour APRÈS la clôture US (22h15 Paris, cf. §11) :
  1. exécute à l'ouverture du jour les ordres décidés la veille (entrées +
     sorties différées), avec la règle de gap ;
  2. gère les positions sur la barre du jour (stops, partiels, trailing...) ;
  3. met à jour régime + kill-switch ;
  4. re-ranke la watchlist le vendredi ;
  5. scanne les signaux de la clôture → ordres pour demain.

Chaque décision est écrite dans data/momentum/journal_trades.csv et l'état
complet (positions, stops, kill-switch, ordres en attente) est persisté en
JSON. Alertes Discord via discord_alert.send_custom_alert (réutilise le bot).
"""

from __future__ import annotations

import csv
import json
import logging
from pathlib import Path

import pandas as pd

from momentum import risk as riskmod
from momentum.cfg import get
from momentum.exits import ExitOrder, check_position, regime_exit_actions
from momentum.indicators import enrich
from momentum.portfolio import Portfolio, Position
from momentum.regime import NEUTRE, RISK_OFF, current_regime
from momentum.risk import KillSwitchState
from momentum.screener import rank_watchlist, universe_tickers
from momentum.signals import scan

log = logging.getLogger("momentum.paper")
ROOT = Path(__file__).parent.parent


def _notify(cfg: dict, title: str, message: str) -> None:
    if not get(cfg, "paper.discord_alerts", True):
        return
    try:
        from discord_alert import send_custom_alert
        send_custom_alert(alert_type="ML", ticker="MOMENTUM",
                          title=f"📈 Momentum — {title}", message=message)
    except Exception as e:
        log.debug(f"Alerte Discord indisponible : {e}")


class PaperTrader:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.fee = float(get(cfg, "costs.fee_pct", 0.001))
        self.slip = float(get(cfg, "costs.slippage_pct", 0.0005))
        self.state_path = ROOT / get(cfg, "paper.state_file", "data/momentum/paper_state.json")
        self.journal_path = ROOT / get(cfg, "paper.journal_file", "data/momentum/journal_trades.csv")
        self.state_path.parent.mkdir(parents=True, exist_ok=True)

    # ---------- persistance ----------
    def _load_state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        capital = float(get(self.cfg, "paper.capital", 100_000.0))
        return {"cash": capital, "equity_peak": capital, "positions": {},
                "kill_switch": KillSwitchState(last_day_equity=capital).to_dict(),
                "watchlist": [], "pending_entries": [], "pending_exits": [],
                "last_run": None}

    def _save_state(self, state: dict) -> None:
        self.state_path.write_text(
            json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")

    def _journal(self, **row) -> None:
        fields = ["date", "action", "ticker", "setup", "shares", "price",
                  "stop", "reason", "equity", "regime"]
        new = not self.journal_path.exists()
        with self.journal_path.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            if new:
                w.writeheader()
            w.writerow({k: row.get(k, "") for k in fields})

    # ---------- run quotidien ----------
    def run_once(self) -> dict:
        cfg = self.cfg
        state = self._load_state()
        pf = Portfolio(cash=float(state["cash"]),
                       positions={t: Position.from_dict(d)
                                  for t, d in state["positions"].items()})
        pf.equity_peak = float(state.get("equity_peak", pf.cash))
        ks = KillSwitchState.from_dict(state.get("kill_switch", {}))

        # Données fraîches (univers + tickers détenus, warmup indicateurs)
        tickers = universe_tickers(cfg)
        tickers += [t for t in pf.positions if t not in tickers]
        from momentum.data_loader import load_universe
        start = (pd.Timestamp.now() - pd.Timedelta(days=550)).date().isoformat()
        data = {t: enrich(df, cfg) for t, df in load_universe(tickers, start=start).items()}
        if not data:
            log.error("Aucune donnée — run annulé")
            return {"error": "no_data"}

        date = max(df.index[-1] for df in data.values())
        if state.get("last_run") == date.date().isoformat():
            log.info(f"Déjà exécuté pour la séance du {date.date()} — rien à faire")
            return {"skipped": True, "date": date.date().isoformat()}

        reg = current_regime(cfg)
        regime = reg["regime"]
        exposure_cap = float(reg["exposure_cap"])
        if ks.half_until and date.date().isoformat() <= ks.half_until:
            exposure_cap *= 0.5
        bars = {t: df.loc[date] for t, df in data.items() if date in df.index}
        opens = {t: float(b["Open"]) for t, b in bars.items()}
        closes = {t: float(b["Close"]) for t, b in bars.items()}
        iso = date.date().isoformat()

        # 1. Sorties différées (à l'ouverture du jour)
        for xo_d in state.get("pending_exits", []):
            t = xo_d["ticker"]
            if t in pf.positions and t in opens:
                px = opens[t] * (1.0 - self.slip)
                sh = pf.positions[t].shares * xo_d["fraction"]
                tr = pf.close_shares(t, sh, px, sh * px * self.fee, xo_d["reason"], date)
                self._journal(date=iso, action="SELL", ticker=t, shares=sh,
                              price=round(px, 2), reason=xo_d["reason"],
                              equity=round(pf.equity(closes)), regime=regime)
                _notify(cfg, f"Sortie {t} ({xo_d['reason']})",
                        f"{sh:.0f} @ {px:.2f} — R = {tr.r_multiple:+.2f}")

        # 2. Entrées décidées hier (market-on-open + règle de gap)
        allowed, why = riskmod.entries_allowed(date, regime, ks, cfg)
        for sig_d in state.get("pending_entries", []):
            t = sig_d["ticker"]
            if not allowed or t in pf.positions or t not in opens:
                continue
            open_ = opens[t]
            if open_ / sig_d["signal_close"] - 1.0 > float(get(cfg, "signals.max_open_gap", 0.04)):
                self._journal(date=iso, action="CANCEL", ticker=t,
                              reason="gap>4%", regime=regime)
                continue
            if len(pf.positions) >= riskmod.max_positions(regime, pf.drawdown(closes), cfg):
                continue
            entry = open_ * (1.0 + self.slip)
            stop = entry - float(get(cfg, "exits.stop_atr_mult", 2.2)) * sig_d["atr14"]
            if stop <= 0:
                continue
            size_mult = float(get(cfg, "regime.neutral_size_mult", 0.75)) \
                if regime == NEUTRE else 1.0
            shares = riskmod.position_size(pf.equity(closes), entry, stop, cfg, size_mult)
            if shares < 1:
                continue
            sector = riskmod.SECTOR_MAP.get(t, "unknown")
            cost = shares * entry * (1.0 + self.fee)
            if not riskmod.check_caps(pf, t, cost, sector, closes, exposure_cap, cfg):
                continue
            if not riskmod.correlation_ok(t, pf, data, date, cfg):
                continue
            pf.open_position(Position(
                ticker=t, setup=sig_d["setup"], entry_date=iso, entry_price=entry,
                shares=shares, stop=stop, initial_risk=entry - stop,
                highest_close=entry, sector=sector), cost)
            self._journal(date=iso, action="BUY", ticker=t, setup=sig_d["setup"],
                          shares=shares, price=round(entry, 2), stop=round(stop, 2),
                          equity=round(pf.equity(closes)), regime=regime)
            _notify(cfg, f"Entrée {t} (setup {sig_d['setup']})",
                    f"{shares:.0f} @ {entry:.2f}, stop {stop:.2f}")

        # 3. Gestion des positions sur la barre du jour
        pending_exits: list[ExitOrder] = []
        for t in list(pf.positions):
            if t not in bars:
                continue
            pos = pf.positions[t]
            for xo in check_position(pos, bars[t], cfg, risk_off=(regime == RISK_OFF)):
                if xo.price is not None:
                    px = xo.price * (1.0 - self.slip)
                    sh = pos.shares * xo.fraction
                    tr = pf.close_shares(t, sh, px, sh * px * self.fee, xo.reason, date)
                    self._journal(date=iso, action="SELL", ticker=t, shares=sh,
                                  price=round(px, 2), reason=xo.reason,
                                  equity=round(pf.equity(closes)), regime=regime)
                    _notify(cfg, f"Sortie {t} ({xo.reason})",
                            f"{sh:.0f} @ {px:.2f} — R = {tr.r_multiple:+.2f}")
                    if t not in pf.positions:
                        break
                else:
                    pending_exits.append(xo)

        # 4. Passage en RISK_OFF → sorties défensives
        if regime == RISK_OFF and state.get("last_regime") not in (None, RISK_OFF):
            pending_exits.extend(regime_exit_actions(pf.positions, closes, cfg))
            _notify(cfg, "Régime RISK_OFF", "Sorties défensives programmées")

        # 5. Kill-switch
        for action in riskmod.update_kill_switch(ks, pf, date, regime, closes, cfg):
            if action == "liquidate_all":
                pending_exits = [ExitOrder(t, 1.0, None, "kill_switch")
                                 for t in pf.positions]
                _notify(cfg, "KILL-SWITCH", "Drawdown > 18 % — liquidation totale")
            elif action == "half_exposure":
                _notify(cfg, "Kill-switch -12 %", "Exposition /2, entrées gelées 10 j")

        # 6. Re-ranking hebdo (vendredi)
        watchlist = state.get("watchlist", [])
        if date.dayofweek == 4 or not watchlist:
            watchlist = rank_watchlist(data, date, cfg)

        # 7. Scan des signaux pour demain
        pending_entries = []
        allowed, why = riskmod.entries_allowed(date, regime, ks, cfg)
        if allowed:
            day_signals = scan(data, watchlist, date, cfg,
                               open_positions=set(pf.positions))
            if get(cfg, "ml_filter.enabled", False) and day_signals:
                from momentum.ml.filter import filter_signals
                day_signals = filter_signals(day_signals, data, date, regime, cfg)
            for s in day_signals:
                pending_entries.append({"ticker": s.ticker, "setup": s.setup,
                                        "signal_close": s.signal_close,
                                        "atr14": s.atr14, "mom_score": s.mom_score})
                self._journal(date=iso, action="SIGNAL", ticker=s.ticker,
                              setup=s.setup, price=round(s.signal_close, 2),
                              regime=regime)
        elif not allowed:
            log.info(f"Entrées bloquées : {why}")

        # Persistance
        equity = pf.equity(closes)
        state.update(
            cash=pf.cash, equity_peak=pf.equity_peak,
            positions={t: p.to_dict() for t, p in pf.positions.items()},
            kill_switch=ks.to_dict(), watchlist=watchlist,
            pending_entries=pending_entries,
            pending_exits=[{"ticker": x.ticker, "fraction": x.fraction,
                            "reason": x.reason} for x in pending_exits],
            last_run=iso, last_regime=regime, last_equity=equity,
        )
        self._save_state(state)

        summary = {
            "date": iso, "regime": regime, "vix": reg.get("vix"),
            "equity": round(equity, 2), "cash": round(pf.cash, 2),
            "exposure": round(pf.exposure(closes), 3),
            "positions": {t: {"shares": p.shares, "stop": round(p.stop, 2),
                              "r": round(p.r_multiple(closes.get(t, p.entry_price)), 2),
                              "days": p.days_held}
                          for t, p in pf.positions.items()},
            "signals_tomorrow": [s["ticker"] for s in pending_entries],
            "exits_tomorrow": [x["ticker"] for x in state["pending_exits"]],
            "kill_switch": ks.to_dict(),
        }
        log.info(f"Paper run {iso}: equity {equity:,.0f} $, régime {regime}, "
                 f"{len(pf.positions)} positions, {len(pending_entries)} signaux")
        return summary
