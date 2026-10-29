"""
ml/backtest.py — Backtester de la STRATÉGIE ML (anti-look-ahead strict).
========================================================================
Valide END-TO-END ce que le bot ML fait réellement en live (ml_bot.py) :

    modèle XGBoost → signal (proba ≥ seuil) → sizing Kelly → entrée à
    l'OUVERTURE J+1 avec coûts → sortie sur stop / take-profit → P&L.

C'est le chaînon manquant : seul le CLASSIFIEUR était validé (AUC walk-forward),
jamais la STRATÉGIE complète. Ce module produit un `BacktestResult` (réutilise
momentum) → mêmes métriques (`momentum.report.compute_metrics`) et même tearsheet
(`tearsheet.generate`) que la stratégie momentum.

ANTI-LOOK-AHEAD (les protections qui rendent un backtest honnête) :
  1. Cible = rendement FUTUR (forward_days) ; `compute_target` met à NaN les
     dernières lignes (futur non réalisé) → exclues de l'entraînement.
  2. WALK-FORWARD : à chaque fenêtre le modèle n'est entraîné que sur le PASSÉ
     (`WalkForwardValidator`, gap = forward_days). TOUTES les probas servant à
     trader sont hors-échantillon (OOS).
  3. Scaler + sélection de features fittés sur le TRAIN uniquement (Pipeline sklearn).
  4. Exécution à l'OUVERTURE du lendemain, jamais au prix qui a généré le signal.
  5. Coûts (frais + slippage) appliqués à chaque exécution.

LIMITES ASSUMÉES (documentées, pas cachées) :
  - `build_feature_matrix` remplit les NaN résiduels par la médiane de
    l'historique fourni (résidus épars après warmup → impact négligeable).
  - Macro : VIX / dollar = cotations Yahoo, taux FRED décalés de leur délai de
    publication (DataPipeline.fetch_macro_features, même chargeur que le live) ;
    FRED en dernière révision (pas de vintages ALFRED).
  - Biais du survivant : univers figé (univers du bot).
  - Titres européens : prix en EUR non convertis → univers par défaut = partie US
    de l'univers du bot (le rejeu du mémoire, lui, convertit au cours EUR/USD).

RÈGLES DE STRATÉGIE : toutes viennent de ml/strategy.py + section `strategy:` de
config.yaml — exactement celles du bot live (seuil + bonus de régime, taille sur
le capital × régime, contrôle de risque/corrélation, sortie stop/objectif/20 j,
coupe-circuit). Avant le 28/10/2026 le backtest avait ses propres constantes.

Usage :
    python -m ml.backtest                       # univers US par défaut, full history
    python -m ml.backtest --tickers NVDA,AMD --start 2018-01-01 --tearsheet
"""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

log = logging.getLogger("ml.backtest")

# ── Paramètres ─────────────────────────────────────────────────────────────────
# Spécifiques à la SIMULATION (le live a ses vrais frais/glissements) :
INITIAL_CAPITAL  = 100_000.0
FEE_PCT          = 0.001      # frais par ordre (idem momentum)
SLIP_PCT         = 0.0005     # slippage (achat plus haut, vente plus bas)
CORR_WINDOW      = 120        # séances pour le contrôle de corrélation (= live)
# Version des features : entre dans la clé du cache des probas OOS (un changement
# de features invalide les probas déjà calculées).
FEATURES_VERSION = "pit1"     # pit1 = macro point-in-time (28/10/2026)

# Règles de STRATÉGIE : source unique partagée avec le live.
from ml import strategy as strat  # noqa: E402

PARAMS = strat.load_params()
MAX_HOLD_DAYS = PARAMS.max_hold_days      # rétro-compat CLI


@dataclass
class _Trade:
    """Minimal pour momentum.report.compute_metrics (pnl, r_multiple, reason)."""
    ticker:     str
    entry_date: str
    exit_date:  str
    pnl:        float
    r_multiple: float
    reason:     str


@dataclass
class _Position:
    ticker:      str
    entry_date:  pd.Timestamp
    entry_price: float
    shares:      int
    stop:        float
    take:        float


def _regime(vix: float, params: "strat.StrategyParams | None" = None) -> tuple[bool, float, float]:
    """(entrées_autorisées, bonus_proba, mult_taille) depuis le VIX du jour —
    classement VIX seul (l'historique du filtre de tendance n'est pas rejoué)."""
    p = params or PARAMS
    r = strat.regime_rules(strat.regime_from_vix(vix, p), p)
    return r["allow_new"], r["prob_bonus"], r["size_mult"]


def _trend_regime_series(dp) -> "pd.Series | None":
    """Régime ml_bot (normal/stress/crise) jour par jour, calculé comme en live :
    momentum.regime (clôture/SMA50/SMA200 du S&P 500 + VIX + hystérésis), mappé
    par ml.market_regime._TREND_MAP. Index = dates des barres (UTC)."""
    try:
        from ml.data_pipeline import load_config
        if not (load_config().get("regime") or {}).get("use_trend_filter", True):
            return None
        from ml.market_regime import _TREND_MAP
        from momentum.cfg import load_config as mom_cfg
        from momentum.regime import compute_regime_series
        cfg = mom_cfg()
        idx = dp.fetch_ohlcv(cfg.get("regime", {}).get("index_symbol", "^GSPC"), period="max")
        vix = dp.fetch_ohlcv(cfg.get("regime", {}).get("vix_symbol", "^VIX"), period="max")
        if idx.empty or vix.empty:
            return None
        series = compute_regime_series(idx["close"], vix["close"], cfg)["regime"]
        return series.map(_TREND_MAP).dropna()
    except Exception as e:
        log.warning(f"Régime tendance indisponible ({e}) → VIX seul")
        return None


# ── Prédictions hors-échantillon (walk-forward) ───────────────────────────────

def oos_probabilities(X: pd.DataFrame, y: pd.Series, *, folds: int = 60,
                      train_window: int = 504) -> pd.Series:
    """Probas OOS pour chaque date via walk-forward (modèle ré-entraîné sur le
    passé seulement). Fenêtres de test contiguës (step = test_window)."""
    from ml.ml_model import MLModel, WalkForwardValidator

    test_window = 63
    val = WalkForwardValidator(train_window=train_window, test_window=test_window,
                               step=test_window, gap=PARAMS.forward_days, n_folds=folds)
    proba = pd.Series(index=X.index, dtype=float)
    for train_idx, test_idx in val.split(X, y):
        ytr = y.iloc[train_idx]
        if ytr.nunique() < 2:            # un seul label → modèle inutile
            continue
        model = MLModel(model_type="xgb")
        model.train(X.iloc[train_idx], ytr)
        _, probas = model.predict(X.iloc[test_idx])
        proba.iloc[test_idx] = probas    # fenêtres contiguës → pas d'écrasement
    return proba.dropna()


_CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "ml_backtest_cache"


def _cached_oos(ticker: str, X: pd.DataFrame, y: pd.Series, folds: int,
                history_start: str, refresh: bool) -> pd.Series:
    """Probas OOS mises en cache (parquet) — clé = ticker + historique + folds.
    Évite de ré-entraîner des centaines de modèles à chaque itération de la
    simulation (kill-switch, coûts…). `refresh=True` force le recalcul."""
    key = f"oos_{ticker}_{history_start}_{folds}_{FEATURES_VERSION}".replace("^", "").replace("=", "")
    path = _CACHE_DIR / f"{key}.parquet"
    if not refresh and path.exists():
        log.info(f"  cache OOS {ticker}")
        return pd.read_parquet(path)["proba"]
    log.info(f"  walk-forward {ticker} ({len(X)} échantillons)…")
    s = oos_probabilities(X, y, folds=folds)
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    s.to_frame("proba").to_parquet(path)
    return s


# ── Simulation de portefeuille ────────────────────────────────────────────────

def run_backtest(tickers: list[str], *, start: str | None = None,
                 end: str | None = None, folds: int = 200,
                 max_hold: int | None = None,
                 history_start: str = "2010-01-01",
                 dd_kill: float | None = None, cost_mult: float = 1.0,
                 refresh: bool = False,
                 params: "strat.StrategyParams | None" = None):
    """Backtest complet de la stratégie ML. Retourne un momentum BacktestResult.

    Les règles viennent de `params` (défaut : config.yaml, section strategy) ;
    max_hold / dd_kill, s'ils sont fournis, surchargent les paramètres (CLI)."""
    import dataclasses

    from ml.data_pipeline import DataPipeline
    from ml.feature_engineering import FeatureEngineer
    from ml.risk_manager import RiskManager, RiskState
    from momentum.backtester import BacktestResult

    p = params or PARAMS
    overrides = {}
    if max_hold is not None:
        overrides["max_hold_days"] = int(max_hold)
    if dd_kill is not None:
        overrides["max_drawdown_stop"] = float(dd_kill)
    if overrides:
        p = dataclasses.replace(p, **overrides)

    dp = DataPipeline()
    fe = FeatureEngineer()
    rm = RiskManager()

    log.info(f"Chargement OHLCV ({len(tickers)} tickers) + macro + VIX…")
    prices = dp.fetch_multiple(tickers, period="max")
    prices = {t: df for t, df in prices.items() if df is not None and not df.empty}
    # Limiter l'historique : le live entraîne sur ~2 ans ; 1982 n'est pas pertinent
    # et empêcherait le walk-forward d'atteindre les années récentes.
    if history_start:
        for t, df in list(prices.items()):
            hs = pd.Timestamp(history_start)
            if df.index.tz is not None and hs.tz is None:
                hs = hs.tz_localize(df.index.tz)
            prices[t] = df[df.index >= hs]
    try:
        macro = dp.fetch_macro_features(start_date="2008-01-01")
        if macro is not None and macro.empty:
            macro = None
    except Exception as e:
        log.warning(f"Macro indisponible : {e}")
        macro = None
    try:
        spy = dp.fetch_ohlcv("SPY", period="max")
    except Exception:
        spy = pd.DataFrame()
    try:
        vix_df = dp.fetch_ohlcv("^VIX", period="max")
        vix_series = vix_df["close"].sort_index() if not vix_df.empty else None
    except Exception:
        vix_series = None
    # Régime du LIVE (tendance S&P 500 + VIX, momentum.regime) rejoué jour par jour ;
    # repli sur le VIX seul si désactivé (regime.use_trend_filter: false) ou indisponible.
    trend_regime = _trend_regime_series(dp)

    fee, slip = FEE_PCT * cost_mult, SLIP_PCT * cost_mult

    # 1. Probas OOS par ticker (le gros du calcul : 1 walk-forward par ticker,
    #    mis en cache parquet → itérations rapides sur la simulation).
    signals: dict[str, pd.Series] = {}
    for t, df in prices.items():
        try:
            X, y = fe.build_feature_matrix(df, macro, forward_days=p.forward_days,
                                           threshold=p.target_threshold, ticker=t)
            if len(X) < 600:
                continue
            signals[t] = _cached_oos(t, X, y, folds, history_start, refresh)
        except Exception as e:
            log.warning(f"  {t} ignoré : {e}")
    if not signals:
        raise RuntimeError("Aucun signal généré (données insuffisantes ?)")

    # Clôtures alignées (contrôle de corrélation, comme en live)
    closes = pd.DataFrame({t: df["close"] for t, df in prices.items()}).sort_index()

    # 2. Calendrier de trading (dates communes, fenêtre demandée)
    all_dates = sorted(set().union(*[set(s.index) for s in signals.values()]))
    cal = pd.DatetimeIndex(all_dates)
    tz = cal.tz

    def _bound(s):                          # aligne la borne sur le fuseau des données
        ts = pd.Timestamp(s)
        return ts.tz_localize(tz) if (tz is not None and ts.tz is None) else ts

    if start:
        cal = cal[cal >= _bound(start)]
    if end:
        cal = cal[cal <= _bound(end)]

    cash = INITIAL_CAPITAL
    equity_peak = INITIAL_CAPITAL
    positions: dict[str, _Position] = {}
    pending: list = []                      # (ticker, proba, règles) à ouvrir à l'open J+1
    trades: list[_Trade] = []
    eq_curve, expo_curve = {}, {}

    def _vix_on(date) -> float:
        if vix_series is None:
            return float("nan")
        v = vix_series.asof(date)
        return float(v) if v is not None and not pd.isna(v) else float("nan")

    for date in cal:
        # --- A. Sorties (stop / objectif intraday, sinon durée max) : strat.exit_reason ---
        for t in list(positions):
            df = prices.get(t)
            if df is None or date not in df.index:
                continue
            bar = df.loc[date]
            pos = positions[t]
            reason = strat.exit_reason(stop=pos.stop, take=pos.take,
                                       entry_date=pos.entry_date, today=date,
                                       low=float(bar["low"]), high=float(bar["high"]), p=p)
            if reason is None:
                continue
            exit_px = {"stop_loss": pos.stop, "take_profit": pos.take}.get(
                reason, float(bar["close"])) * (1 - slip)
            cash += pos.shares * exit_px * (1 - fee)
            pnl = (exit_px - pos.entry_price) * pos.shares
            rmult = ((exit_px - pos.entry_price) / (pos.entry_price - pos.stop)
                     if pos.entry_price > pos.stop else 0.0)
            trades.append(_Trade(t, str(pos.entry_date.date()), str(date.date()),
                                 round(pnl, 2), round(rmult, 3), reason))
            del positions[t]

        # --- Coupe-circuit de drawdown (strat.kill_switch, comme le live) ---
        equity_est = cash + sum(q.shares * float(prices[q.ticker].loc[date]["close"])
                                for q in positions.values()
                                if date in prices[q.ticker].index)
        drawdown = equity_est / equity_peak - 1 if equity_peak else 0.0
        trading_open = not strat.kill_switch(drawdown, p)

        # --- B. Entrées en attente, exécutées à l'OUVERTURE du jour ---
        orders = 0
        if trading_open:
            for t, sig_prob, rules in pending:
                if t in positions or t not in prices or date not in prices[t].index:
                    continue
                if orders >= p.max_orders_per_cycle or len(positions) >= p.max_positions:
                    break
                open_ = float(prices[t].loc[date]["open"])
                entry = open_ * (1 + slip)
                budget = strat.entry_budget(cash, equity_est, p)
                order = rm.size_position(t, "buy", entry,
                                         strat.position_capital(equity_est, rules),
                                         win_prob=sig_prob)
                if order.qty < 1:
                    continue
                state = RiskState(capital_total=equity_est, cash_available=max(budget, 0.0),
                                  deployed=equity_est - cash, exposure_pct=0.0,
                                  drawdown_current=drawdown)
                held = {k: {"market_value": v.shares * v.entry_price}
                        for k, v in positions.items()}
                window = closes.loc[:date].iloc[-CORR_WINDOW - 1:-1]   # passé uniquement
                matrix = window[list(held) + [t]] if held and t in window.columns else None
                order = rm.approve(order, state, held, matrix)
                if not order.approved:
                    continue
                cost = order.qty * entry * (1 + fee)
                if cost > budget or order.notional < p.min_order_notional:
                    continue
                cash -= cost
                positions[t] = _Position(t, date, entry, order.qty, order.stop_loss,
                                         order.take_profit)
                orders += 1
        pending = []

        # --- C. Scan des signaux à la CLÔTURE → exécution à l'open J+1 ---
        if trading_open:
            if trend_regime is not None:
                name = trend_regime.asof(date)
                rules = strat.regime_rules(name if isinstance(name, str) else "normal", p)
            else:
                allowed, bonus, mult = _regime(_vix_on(date), p)
                rules = {"allow_new": allowed, "prob_bonus": bonus, "size_mult": mult}
            for t, s in signals.items():
                prob = s.get(date)
                if t not in positions and strat.wants_entry(prob, p, rules):
                    pending.append((t, float(prob), rules))

        # --- D. Equity de fin de journée + mise à jour du pic ---
        mv = sum(q.shares * float(prices[q.ticker].loc[date]["close"])
                 for q in positions.values() if date in prices[q.ticker].index)
        equity_close = cash + mv
        eq_curve[date] = equity_close
        expo_curve[date] = (mv / equity_close) if equity_close else 0.0
        equity_peak = max(equity_peak, equity_close)

    if not eq_curve:
        raise RuntimeError(
            "Aucune date tradée : les probas OOS ne couvrent pas la fenêtre demandée. "
            "Augmente --folds ou élargis --start/--end.")
    equity = pd.Series(eq_curve).sort_index()
    bench = None
    if not spy.empty:
        bc = spy["close"].reindex(equity.index).ffill()
        if bc.notna().any():
            bench = bc / bc.dropna().iloc[0] * equity.iloc[0]
    return BacktestResult(equity=equity, exposure=pd.Series(expo_curve).sort_index(),
                          regimes=pd.DataFrame(), trades=trades, benchmark=bench)


# ── Verdict d'acceptation (préfigure la Phase C) ──────────────────────────────

def acceptance(metrics: dict) -> dict:
    """Critères objectifs avant tout passage en réel (mêmes seuils que momentum)."""
    checks = {
        "sharpe >= 1.0":      metrics["sharpe"] >= 1.0,
        "max_dd <= 25%":      metrics["max_dd"] <= 0.25,
        "profit_factor >= 1.3": metrics["profit_factor"] >= 1.3,
        "bat le benchmark":   (metrics.get("benchmark_cagr") is None
                               or metrics["cagr"] >= metrics["benchmark_cagr"]),
    }
    checks["ALL_PASS"] = all(checks.values())
    return checks


def main() -> int:
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")

    from ml.data_pipeline import load_config
    u = load_config().get("universes", {})
    # Univers TRADÉ par le bot (partie US : les prix EUR ne sont pas convertis ici)
    us_default = [t for t in (u.get("passive_etf", []) + u.get("us_stocks", []))
                  if "." not in t and "=" not in t]

    ap = argparse.ArgumentParser(description="Backtester de la stratégie ML")
    ap.add_argument("--tickers", default=None, help="liste séparée par des virgules")
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--folds", type=int, default=200,
                    help="plafond de fenêtres walk-forward (auto-borné aux données)")
    ap.add_argument("--max-hold", type=int, default=None,
                    help="surcharge strategy.max_hold_days (défaut : config)")
    ap.add_argument("--history-start", default="2010-01-01",
                    help="début de l'historique utilisé (défaut 2010-01-01)")
    ap.add_argument("--dd-kill", type=float, default=None,
                    help="surcharge strategy.max_drawdown_stop (défaut : config)")
    ap.add_argument("--cost-mult", type=float, default=1.0,
                    help="multiplicateur de coûts (sensibilité, ex. 2.0)")
    ap.add_argument("--refresh", action="store_true",
                    help="ignorer le cache des probas OOS (recalcul complet)")
    ap.add_argument("--tearsheet", action="store_true")
    args = ap.parse_args()

    tickers = args.tickers.split(",") if args.tickers else us_default
    log.info(f"Univers : {len(tickers)} tickers")

    from momentum.report import compute_metrics
    result = run_backtest(tickers, start=args.start, end=args.end,
                          folds=args.folds, max_hold=args.max_hold,
                          history_start=args.history_start, dd_kill=args.dd_kill,
                          cost_mult=args.cost_mult, refresh=args.refresh)
    m = compute_metrics(result, {})
    checks = acceptance(m)

    print("\n" + "=" * 58)
    print(f"  BACKTEST STRATÉGIE ML  {m['start']} → {m['end']}")
    print("=" * 58)
    print(f"  Equity finale   : {result.equity.iloc[-1]:>12,.0f} $")
    print(f"  CAGR            : {m['cagr']:>10.2%}"
          + (f"   (SPY B&H : {m['benchmark_cagr']:.2%})" if m.get("benchmark_cagr") else ""))
    print(f"  Volatilité ann. : {m['volatility']:>10.2%}")
    print(f"  Sharpe / Sortino: {m['sharpe']:>6.2f} / {m['sortino']:.2f}")
    print(f"  Max drawdown    : {m['max_dd']:>10.2%}")
    print(f"  Profit factor   : {m['profit_factor']:>10.2f}")
    print(f"  Win rate        : {m['win_rate']:>10.1%}  ({len(result.trades)} trades)")
    print(f"  Sorties         : {m['exit_reasons']}")
    dd = args.dd_kill if args.dd_kill is not None else PARAMS.max_drawdown_stop
    mh = args.max_hold if args.max_hold is not None else PARAMS.max_hold_days
    print(f"  Réglages        : DD-kill {dd:.0%} · coûts ×{args.cost_mult:g}"
          f" · max_hold {mh}j · seuil {PARAMS.min_probability:.0%}")
    print("=" * 58)
    print("  Acceptation :",
          " · ".join(f"{k}={'✅' if v else '❌'}" for k, v in checks.items()))

    if args.tearsheet:
        import tearsheet
        path = tearsheet.generate(result.equity, name="ml_strategy",
                                  benchmark=result.benchmark,
                                  title="Stratégie ML — backtest walk-forward")
        print(f"  Tearsheet HTML : {path}")
    return 0 if checks["ALL_PASS"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
