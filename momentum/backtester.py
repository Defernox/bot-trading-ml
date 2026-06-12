"""
backtester.py — Moteur événementiel quotidien J/J+1.

Anti-look-ahead STRICT :
  - les signaux du jour J n'utilisent que des données <= clôture J ;
  - toute exécution a lieu à l'OUVERTURE J+1 (market-on-open), jamais au prix
    qui a généré le signal ;
  - le plus haut 55 j du breakout est calculé sur J-1 (indicators.high55) ;
  - le re-ranking hebdo utilise la clôture du vendredi.

Coûts : fee_pct par ordre + slippage_pct (achats exécutés plus haut, ventes
plus bas). Cash rémunéré au taux monétaire de la config.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from momentum import risk as riskmod
from momentum.cfg import get
from momentum.exits import ExitOrder, check_position, regime_exit_actions
from momentum.indicators import enrich
from momentum.portfolio import Portfolio, Position
from momentum.regime import RISK_OFF, BULL, NEUTRE, compute_regime_series
from momentum.risk import KillSwitchState
from momentum.screener import rank_watchlist, universe_tickers
from momentum.signals import Signal, scan

log = logging.getLogger("momentum.backtest")


@dataclass
class BacktestResult:
    equity: pd.Series                    # courbe d'equity (clôture)
    exposure: pd.Series                  # exposition quotidienne
    regimes: pd.DataFrame                # série de régime
    trades: list = field(default_factory=list)     # ClosedTrade
    benchmark: pd.Series | None = None   # equity buy & hold benchmark (même capital)


def _buy_price(open_: float, slip: float) -> float:
    return open_ * (1.0 + slip)


def _sell_price(price: float, slip: float) -> float:
    return price * (1.0 - slip)


class Backtester:
    def __init__(self, cfg: dict, data: dict[str, pd.DataFrame] | None = None,
                 start: str | None = None, end: str | None = None):
        self.cfg = cfg
        self.start = pd.Timestamp(start or get(cfg, "mode_defaults.start", "2012-01-01"))
        self.end = pd.Timestamp(end) if end else pd.Timestamp.now().normalize()
        self.fee = float(get(cfg, "costs.fee_pct", 0.001))
        self.slip = float(get(cfg, "costs.slippage_pct", 0.0005))
        self.data = data if data is not None else self._load_data()

    # ---------- données ----------
    def _load_data(self) -> dict[str, pd.DataFrame]:
        from momentum.data_loader import load_universe
        tickers = universe_tickers(self.cfg)
        warmup = (self.start - pd.Timedelta(days=550)).date().isoformat()
        raw = load_universe(tickers, start=warmup)
        return {t: enrich(df, self.cfg) for t, df in raw.items()}

    def _regime_series(self) -> pd.DataFrame:
        from momentum.data_loader import load_ohlcv
        warmup = (self.start - pd.Timedelta(days=550)).date().isoformat()
        idx = load_ohlcv(get(self.cfg, "regime.index_symbol", "^GSPC"), start=warmup)
        vix = load_ohlcv(get(self.cfg, "regime.vix_symbol", "^VIX"), start=warmup)
        if idx is None or vix is None:
            raise RuntimeError("Données ^GSPC/^VIX indisponibles pour le régime")
        return compute_regime_series(idx["Close"], vix["Close"], self.cfg)

    # ---------- moteur ----------
    def run(self) -> BacktestResult:
        cfg = self.cfg
        regimes = self._regime_series()
        bench_sym = get(cfg, "backtest.benchmark", "SPY")
        calendar_src = self.data[bench_sym] if bench_sym in self.data \
            else next(iter(self.data.values()))
        dates = calendar_src.loc[self.start:self.end].index

        pf = Portfolio(cash=float(get(cfg, "backtest.initial_capital", 100_000.0)))
        pf.equity_peak = pf.cash
        ks = KillSwitchState(last_day_equity=pf.cash)
        daily_rate = (1.0 + float(get(cfg, "risk.cash_rate_annual", 0.02))) ** (1 / 252) - 1.0

        watchlist: list[str] = []
        pending_entries: list[Signal] = []
        pending_exits: list[ExitOrder] = []
        prev_regime: str | None = None
        eq_curve, expo_curve = {}, {}

        for date in dates:
            bars = {t: df.loc[date] for t, df in self.data.items() if date in df.index}
            opens = {t: float(b["Open"]) for t, b in bars.items()}
            closes = {t: float(b["Close"]) for t, b in bars.items()}
            regime = regimes["regime"].asof(date) if date >= regimes.index[0] else RISK_OFF
            if pd.isna(regime):
                regime = RISK_OFF
            exposure_cap = float(get(cfg, "regime.exposure_cap", {}).get(regime, 0.25))
            if ks.half_until and date.date().isoformat() <= ks.half_until:
                exposure_cap *= 0.5   # kill-switch -12 % : exposition cible /2

            # --- 1. Sorties en attente (exécution à l'ouverture) ---
            for xo in pending_exits:
                if xo.ticker in pf.positions and xo.ticker in opens:
                    px = _sell_price(opens[xo.ticker], self.slip)
                    sh = pf.positions[xo.ticker].shares * xo.fraction
                    pf.close_shares(xo.ticker, sh, px, sh * px * self.fee, xo.reason, date)
            pending_exits = []

            # --- 2. Entrées en attente (market-on-open, règle de gap) ---
            allowed, _ = riskmod.entries_allowed(date, regime, ks, cfg)
            for sig in pending_entries:
                if not allowed or sig.ticker in pf.positions or sig.ticker not in opens:
                    continue
                open_ = opens[sig.ticker]
                if open_ / sig.signal_close - 1.0 > float(get(cfg, "signals.max_open_gap", 0.04)):
                    log.debug(f"{date.date()} {sig.ticker}: gap > 4 %, ordre annulé")
                    continue
                n_max = riskmod.max_positions(regime, pf.drawdown(closes), cfg)
                if len(pf.positions) >= n_max:
                    continue
                entry = _buy_price(open_, self.slip)
                stop = entry - float(get(cfg, "exits.stop_atr_mult", 2.2)) * sig.atr14
                if stop <= 0:
                    continue
                size_mult = float(get(cfg, "regime.neutral_size_mult", 0.75)) \
                    if regime == NEUTRE else 1.0
                shares = riskmod.position_size(pf.equity(closes), entry, stop, cfg, size_mult)
                if shares < 1:
                    continue
                sector = riskmod.SECTOR_MAP.get(sig.ticker, "unknown")
                value = shares * entry
                cost = value * (1.0 + self.fee)
                if not riskmod.check_caps(pf, sig.ticker, cost, sector, closes,
                                          exposure_cap, cfg):
                    continue
                if not riskmod.correlation_ok(sig.ticker, pf, self.data, date, cfg):
                    continue
                pf.open_position(Position(
                    ticker=sig.ticker, setup=sig.setup,
                    entry_date=date.date().isoformat(), entry_price=entry,
                    shares=shares, stop=stop, initial_risk=entry - stop,
                    highest_close=entry, sector=sector,
                ), cost)
            pending_entries = []

            # --- 3. Gestion intraday des positions (stops, partiels, trailing...) ---
            for ticker in list(pf.positions):
                if ticker not in bars:
                    continue
                pos = pf.positions[ticker]
                for xo in check_position(pos, bars[ticker], cfg,
                                         risk_off=(regime == RISK_OFF)):
                    if xo.price is not None:    # stop / take-profit intraday
                        px = _sell_price(xo.price, self.slip)
                        sh = pos.shares * xo.fraction
                        pf.close_shares(ticker, sh, px, sh * px * self.fee,
                                        xo.reason, date)
                        if ticker not in pf.positions:
                            break
                    else:                        # ema50 / time_stop → ouverture J+1
                        pending_exits.append(xo)

            # --- 4. Sortie de régime (passage confirmé en RISK_OFF) ---
            if prev_regime is not None and regime == RISK_OFF and prev_regime != RISK_OFF:
                pending_exits.extend(regime_exit_actions(pf.positions, closes, cfg))
            prev_regime = regime

            # --- 5. Kill-switch (prioritaire sur tout) ---
            for action in riskmod.update_kill_switch(ks, pf, date, regime, closes, cfg):
                if action == "liquidate_all":
                    pending_exits = [ExitOrder(t, 1.0, None, "kill_switch")
                                     for t in pf.positions]

            # --- 6. Re-ranking hebdo (vendredi clôture) ---
            if date.dayofweek == 4:
                watchlist = rank_watchlist(self.data, date, cfg)

            # --- 7. Scan des signaux à la clôture J → exécution J+1 ---
            allowed, _ = riskmod.entries_allowed(date, regime, ks, cfg)
            if allowed and watchlist:
                pending_entries = scan(self.data, watchlist, date, cfg,
                                       open_positions=set(pf.positions))
                if get(cfg, "ml_filter.enabled", False) and pending_entries:
                    from momentum.ml.filter import filter_signals
                    pending_entries = filter_signals(
                        pending_entries, self.data, date, str(regime), cfg)

            # --- 8. Rémunération du cash + courbes ---
            pf.cash *= 1.0 + daily_rate
            eq_curve[date] = pf.equity(closes)
            expo_curve[date] = pf.exposure(closes)

        equity = pd.Series(eq_curve).sort_index()
        bench = None
        if bench_sym in self.data:
            bc = self.data[bench_sym]["Close"].reindex(equity.index).ffill()
            bench = bc / bc.iloc[0] * equity.iloc[0]
        return BacktestResult(equity=equity, exposure=pd.Series(expo_curve).sort_index(),
                              regimes=regimes.loc[equity.index[0]:],
                              trades=pf.closed, benchmark=bench)


# ---------- Validation : walk-forward et robustesse ----------

def walk_forward(cfg: dict, data: dict[str, pd.DataFrame],
                 grid: dict[str, list] | None = None) -> pd.DataFrame:
    """
    Fenêtres glissantes : optimisation `wf_train_years` / test `wf_test_years`.
    Optimise (Sharpe) sur la grille des 3 paramètres suggérés, rapporte la
    performance OUT-OF-SAMPLE concaténée (seule métrique qui compte).

    Optimisation : parmi les paramètres de la grille, seul screener.vol_window
    affecte les colonnes enrichies → on pré-calcule UN jeu de données enrichi
    par valeur de vol_window au lieu d'un par combinaison.
    Résultats : data/momentum/walk_forward.csv + métriques OOS concaténées.
    """
    import itertools

    from momentum.cfg import set_
    from momentum.report import REPORT_DIR, compute_metrics

    grid = grid or {
        "exits.trail_atr_mult": [2.8, 3.5, 4.2],
        "regime.vix_riskoff": [26.0, 28.0, 30.0],
        "screener.vol_window": [50, 63, 76],
    }
    train_y = int(get(cfg, "backtest.wf_train_years", 3))
    test_y = int(get(cfg, "backtest.wf_test_years", 1))
    start = pd.Timestamp(get(cfg, "mode_defaults.start", "2012-01-01"))
    end = pd.Timestamp.now().normalize()
    keys = list(grid)

    # Pré-enrichissement : 1 jeu par valeur de vol_window (les autres paramètres
    # de la grille n'affectent pas les colonnes calculées)
    enriched: dict[int, dict[str, pd.DataFrame]] = {}
    for vw in grid.get("screener.vol_window", [get(cfg, "screener.vol_window", 63)]):
        log.info(f"WF: enrichissement vol_window={vw}…")
        enriched[int(vw)] = {t: enrich(df, set_(cfg, "screener.vol_window", int(vw)))
                             for t, df in data.items()}

    def data_for(combo_cfg: dict) -> dict[str, pd.DataFrame]:
        return enriched[int(get(combo_cfg, "screener.vol_window", 63))]

    rows = []
    oos_returns: list[pd.Series] = []
    t0 = start
    while t0 + pd.DateOffset(years=train_y + test_y) <= end:
        train_end = t0 + pd.DateOffset(years=train_y)
        test_end = train_end + pd.DateOffset(years=test_y)
        best_sharpe, best_params = -np.inf, {}
        for combo in itertools.product(*(grid[k] for k in keys)):
            c = cfg
            for k, v in zip(keys, combo):
                c = set_(c, k, v)
            res = Backtester(c, data=data_for(c), start=str(t0.date()),
                             end=str(train_end.date())).run()
            m = compute_metrics(res, c)
            if m["sharpe"] > best_sharpe:
                best_sharpe, best_params = m["sharpe"], dict(zip(keys, combo))
        c = cfg
        for k, v in best_params.items():
            c = set_(c, k, v)
        oos = Backtester(c, data=data_for(c), start=str(train_end.date()),
                         end=str(test_end.date())).run()
        m = compute_metrics(oos, c)
        oos_returns.append(oos.equity.pct_change().dropna())
        rows.append({"train_start": t0.date(), "test_start": train_end.date(),
                     "test_end": test_end.date(), **best_params,
                     "train_sharpe": round(best_sharpe, 2),
                     "oos_cagr": round(m["cagr"], 4),
                     "oos_sharpe": round(m["sharpe"], 2),
                     "oos_max_dd": round(m["max_dd"], 4)})
        log.info(f"WF {train_end.date()}→{test_end.date()} : "
                 f"Sharpe OOS {m['sharpe']:.2f}, params {best_params}")
        t0 += pd.DateOffset(years=test_y)

    df = pd.DataFrame(rows)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(REPORT_DIR / "walk_forward.csv", index=False)

    # Performance OOS CONCATÉNÉE (chaînage des rendements quotidiens hors-échantillon)
    if oos_returns:
        all_ret = pd.concat(oos_returns)
        eq = (1.0 + all_ret).cumprod()
        years = len(eq) / 252.0
        cagr = eq.iloc[-1] ** (1 / years) - 1.0
        sharpe = float(all_ret.mean() / all_ret.std() * np.sqrt(252)) if all_ret.std() else 0.0
        peak = eq.cummax()
        max_dd = float((1.0 - eq / peak).max())
        summary = (f"OOS CONCATÉNÉ ({df['test_start'].iloc[0]} → {df['test_end'].iloc[-1]}) : "
                   f"CAGR {cagr:.2%} · Sharpe {sharpe:.2f} · max DD {max_dd:.2%}")
        log.info(summary)
        print("\n" + summary)
    return df


def robustness(cfg: dict, data: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Chaque paramètre optimisé varie de ±20 % → la stratégie doit rester profitable.
    Les indicateurs sont RE-CALCULÉS pour chaque variante (certains paramètres,
    ex. vol_window, vivent dans les colonnes enrichies)."""
    from momentum.cfg import set_
    from momentum.report import compute_metrics

    rows = []
    for dotted in get(cfg, "backtest.robustness_params", []):
        base = float(get(cfg, dotted))
        for mult in (0.8, 1.0, 1.2):
            value = base * mult
            if dotted.endswith("vol_window"):
                value = int(round(value))
            var_cfg = set_(cfg, dotted, value)
            var_data = {t: enrich(df, var_cfg) for t, df in data.items()}
            res = Backtester(var_cfg, data=var_data).run()
            m = compute_metrics(res, var_cfg)
            rows.append({"param": dotted, "value": value,
                         "cagr": m["cagr"], "sharpe": m["sharpe"],
                         "max_dd": m["max_dd"], "profit_factor": m["profit_factor"]})
    return pd.DataFrame(rows)
