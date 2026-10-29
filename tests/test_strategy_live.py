"""
tests/test_strategy_live.py — Règles de stratégie partagées + plomberie live
============================================================================
(refonte 28/10/2026) ml/strategy.py, registre des positions ML, sorties
stop/objectif/durée, protections GTC chez le broker, reconnexion IBKR espacée,
coupe-circuit, et orchestration ml_bot (sans réseau ni broker réel).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from ml import strategy as strat
from ml.positions_book import PositionsBook
from ml.risk_manager import RiskManager, RiskState

P = strat.StrategyParams()


# ── ml/strategy.py ────────────────────────────────────────────────────────────

class TestStrategyRules:
    def test_from_config_reads_strategy_and_regime(self):
        p = strat.StrategyParams.from_config({
            "strategy": {"min_probability": 0.7, "max_hold_days": 10},
            "regime": {"stress_prob_bonus": 0.08, "use_trend_filter": True},
        })
        assert p.min_probability == 0.7 and p.max_hold_days == 10
        assert p.stress_prob_bonus == 0.08

    def test_config_file_is_the_source(self):
        p = strat.load_params()
        assert p.min_probability == 0.65 and p.max_hold_days == 20

    def test_stress_bonus_is_effective(self):
        """Avant : seuil effectif 65 % en normal ET en stress (bonus absorbé)."""
        normal = strat.regime_rules("normal", P)
        stress = strat.regime_rules("stress", P)
        assert strat.entry_threshold(P, normal) == pytest.approx(0.65)
        assert strat.entry_threshold(P, stress) == pytest.approx(0.70)
        assert strat.wants_entry(0.67, P, normal)
        assert not strat.wants_entry(0.67, P, stress)

    def test_crisis_blocks_entries(self):
        crise = strat.regime_rules("crise", P)
        assert not strat.wants_entry(0.99, P, crise)
        assert strat.position_capital(100_000, crise) == 0.0

    def test_nan_prob_never_enters(self):
        assert not strat.wants_entry(float("nan"), P, strat.regime_rules("normal", P))
        assert not strat.wants_entry(None, P, strat.regime_rules("normal", P))

    def test_regime_from_vix(self):
        assert strat.regime_from_vix(15, P) == "normal"
        assert strat.regime_from_vix(24, P) == "stress"
        assert strat.regime_from_vix(30, P) == "crise"
        assert strat.regime_from_vix(float("nan"), P) == "normal"

    def test_sizing_on_capital_with_regime(self):
        assert strat.position_capital(100_000, strat.regime_rules("stress", P)) == 60_000
        assert strat.position_capital(-5, strat.regime_rules("normal", P)) == 0.0
        assert strat.entry_budget(40_000, 100_000, P) == 30_000

    def test_exit_reason_order(self):
        d0 = date(2026, 7, 27)
        kw = dict(stop=92.0, take=116.0, entry_date=d0, p=P)
        assert strat.exit_reason(today=d0, low=91, high=117, **kw) == "stop_loss"
        assert strat.exit_reason(today=d0, low=95, high=117, **kw) == "take_profit"
        assert strat.exit_reason(today=d0 + timedelta(days=20), low=95, high=100, **kw) == "time"
        assert strat.exit_reason(today=d0 + timedelta(days=19), low=95, high=100, **kw) is None

    def test_kill_switch(self):
        assert strat.kill_switch(-0.15, P)
        assert not strat.kill_switch(-0.149, P)


def test_backtest_uses_shared_rules():
    from ml import backtest as bt
    assert bt.PARAMS == strat.load_params()
    allowed, bonus, mult = bt._regime(24.0)
    assert (allowed, bonus, mult) == (True, P.stress_prob_bonus, P.stress_size_mult)


def test_backtest_replays_live_trend_regime():
    """Le backtest rejoue le régime tendance+VIX du live (pas le VIX seul)."""
    from ml import backtest as bt
    idx = pd.date_range("2018-01-01", periods=400, freq="B", tz="UTC")
    up = pd.DataFrame({"close": np.linspace(2000, 4000, 400)}, index=idx)
    vix = pd.DataFrame({"close": np.full(400, 14.0)}, index=idx)
    dp = MagicMock()
    dp.fetch_ohlcv.side_effect = lambda sym, **kw: vix if "VIX" in sym else up
    s = bt._trend_regime_series(dp)
    assert set(s.unique()) <= {"normal", "stress", "crise"}
    assert s.iloc[0] == "crise" and s.iloc[-1] == "normal"   # prudence avant la SMA200


# ── Registre des positions ML ─────────────────────────────────────────────────

@pytest.fixture
def book(tmp_path):
    return PositionsBook(tmp_path / "book.json")


def _pos(sym, qty, broker="alpaca", entry=100.0):
    return {"symbol": sym, "qty": qty, "avg_entry_price": entry,
            "current_price": entry, "broker": broker}


class TestPositionsBook:
    def test_add_remove_persist(self, book):
        book.add("NVDA", broker="alpaca", qty=5, entry_price=100, stop=92, take=116,
                 entry_date="2026-10-01")
        again = PositionsBook(book.path)
        assert again.get("NVDA")["qty"] == 5
        assert again.remove("NVDA")["ticker"] == "NVDA"
        assert PositionsBook(book.path).tickers() == set()

    def test_reconcile_removes_positions_closed_by_broker(self, book):
        book.add("NVDA", broker="alpaca", qty=5, entry_price=100, stop=92, take=116,
                 entry_date="2026-10-01")
        book.add("MC.PA", broker="ibkr", qty=3, entry_price=600, stop=552, take=696,
                 entry_date="2026-10-01")
        removed = book.reconcile([_pos("AAPL", 1)], brokers_ok={"alpaca"})
        assert [e["ticker"] for e in removed] == ["NVDA"]
        assert "MC.PA" in book.tickers()        # IBKR non lu : on ne conclut rien

    def test_reconcile_partial_close(self, book):
        book.add("NVDA", broker="alpaca", qty=5, entry_price=100, stop=92, take=116,
                 entry_date="2026-10-01")
        book.reconcile([_pos("NVDA", 2)])
        assert book.get("NVDA")["qty"] == 2

    def test_bootstrap_adopts_only_ml_positions(self, book, tmp_path):
        trades = [
            {"symbol": "MSFT", "side": "buy", "qty": 6, "status": "pending_new",
             "timestamp": "2026-07-27T17:41:19+00:00", "stop_loss": 360.5,
             "take_profit": 454.6, "broker": "alpaca", "order_id": "a"},
            {"symbol": "ASML", "side": "buy", "qty": 2, "status": "simulated", "dry_run": True,
             "timestamp": "2026-07-28T10:00:00+00:00"},
            {"symbol": "ASML", "side": "buy", "qty": 1, "status": "pending_new",
             "timestamp": "2026-07-27T17:41:22+00:00", "stop_loss": 1487.7,
             "take_profit": 1875.9, "broker": "alpaca"},
        ]
        f = tmp_path / "trades.json"
        f.write_text(json.dumps(trades), encoding="utf-8")
        held = [_pos("MSFT", 6, entry=391.9), _pos("ASML", 1, entry=1617.2),
                _pos("TSLA", 2), _pos("SPY", 28.1)]
        adopted = book.bootstrap(held, trades_file=f)
        assert sorted(adopted) == ["ASML", "MSFT"]          # TSLA/SPY : pas au bot
        assert book.get("MSFT")["entry_date"] == "2026-07-27"
        assert book.get("MSFT")["entry_price"] == 391.9

    def test_corrupted_file_is_kept_aside(self, book):
        book.path.write_text("{pas du json", encoding="utf-8")
        assert book.load() == {}
        assert book.path.with_suffix(".corrompu.json").exists()


# ── Risque : sizing et sorties ────────────────────────────────────────────────

class TestRisk:
    rm = RiskManager()

    def test_negative_capital_gives_no_order(self):
        o = self.rm.size_position("NVDA", "buy", 180.0, capital=-4000, win_prob=0.9)
        assert o.qty == 0 and o.notional == 0 and not o.approved

    def test_no_forced_single_share(self):
        o = self.rm.size_position("ASML", "buy", 1600.0, capital=10_000, win_prob=0.9)
        assert o.qty == 0                      # 6 % de 10 k$ < 1 action à 1 600 $

    def test_notional_is_what_is_spent(self):
        o = self.rm.size_position("NVDA", "buy", 180.0, capital=100_000, win_prob=0.9)
        assert o.notional == pytest.approx(o.qty * 180.0)
        assert o.notional <= 100_000 * self.rm.max_risk_per_trade * 3

    def test_check_exits_only_book_positions(self):
        book = {"MSFT": {"entry_price": 391.9, "stop": 360.5, "take": 454.6,
                         "entry_date": "2026-07-27", "qty": 6, "broker": "alpaca"}}
        prices = {"MSFT": 400.0, "VRT": 1.0}            # VRT effondré mais pas au bot
        hits = self.rm.check_exits(book, prices, today=date(2026, 8, 3), params=P)
        assert hits == []
        hits = self.rm.check_exits(book, prices, today=date(2026, 10, 28), params=P)
        assert [(h["ticker"], h["type"], h["qty"]) for h in hits] == [("MSFT", "time", 6)]
        hits = self.rm.check_exits(book, {"MSFT": 527.4}, today=date(2026, 7, 30), params=P)
        assert hits[0]["type"] == "take_profit"

    def test_correlation_check_active_with_book(self):
        idx = pd.date_range("2026-01-01", periods=130, freq="B")
        base = np.cumsum(np.random.default_rng(0).normal(0, 1, 130)) + 100
        matrix = pd.DataFrame({"NVDA": base, "AMD": base * 1.01 + 0.01}, index=idx)
        o = self.rm.size_position("AMD", "buy", 100.0, capital=100_000, win_prob=0.9)
        state = RiskState(capital_total=100_000, cash_available=50_000, deployed=0,
                          exposure_pct=0, drawdown_current=0)
        o = self.rm.approve(o, state, {"NVDA": {"market_value": 6000}}, matrix)
        assert not o.approved and "Corrélation" in o.reject_reason


def test_tracker_current_drawdown(tmp_path, monkeypatch):
    from ml import portfolio_tracker as pt
    monkeypatch.setattr(pt, "SNAPSHOT_FILE", tmp_path / "s.json")
    t = pt.PortfolioTracker()
    t.snapshots = [{"daily_return": 0.0}, {"daily_return": 0.10},
                   {"daily_return": -0.20}, {"daily_return": 0.05}]
    assert t.current_drawdown() == pytest.approx(0.8 * 1.05 - 1)
    t.snapshots = []
    assert t.current_drawdown() == 0.0


# ── Exécution ─────────────────────────────────────────────────────────────────

class TestExecution:
    def _alpaca(self, monkeypatch):
        monkeypatch.setenv("ALPACA_API_KEY", "k")
        monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
        from ml.execution_engine import AlpacaBroker
        return AlpacaBroker()

    def test_bracket_is_gtc_and_tagged(self, monkeypatch):
        a = self._alpaca(monkeypatch)
        with patch.object(a, "_post", return_value={"id": "1"}) as post:
            a.place_bracket_order("NVDA", "buy", 5, 92.0, 116.0)
        payload = post.call_args[0][1]
        assert payload["time_in_force"] == "gtc"
        assert payload["client_order_id"].startswith("ml-entry-NVDA-")

    def test_oco_exit_payload(self, monkeypatch):
        a = self._alpaca(monkeypatch)
        with patch.object(a, "_post", return_value={"id": "2"}) as post:
            a.place_oco_exit("MSFT", 6, 360.52, 454.57)
        payload = post.call_args[0][1]
        assert payload["order_class"] == "oco" and payload["time_in_force"] == "gtc"
        assert payload["side"] == "sell" and payload["qty"] == "6"

    def test_ensure_protection(self):
        from ml.execution_engine import ExecutionEngine
        eng = ExecutionEngine()
        broker = MagicMock()
        eng.route = MagicMock(return_value=broker)
        entry = {"ticker": "MSFT", "qty": 6, "stop": 360.5, "take": 454.6}
        broker.get_open_orders.return_value = [{"side": "sell", "type": "stop"}]
        assert eng.ensure_protection(entry) == "ok"
        broker.get_open_orders.return_value = []
        assert eng.ensure_protection(entry, dry_run=True) == "dry_run"
        broker.place_oco_exit.assert_not_called()
        assert eng.ensure_protection(entry) == "placed"
        broker.place_oco_exit.assert_called_once_with("MSFT", 6, 360.5, 454.6)

    def test_close_only_ml_quantity(self, monkeypatch):
        a = self._alpaca(monkeypatch)
        resp = MagicMock(ok=True)
        resp.json.return_value = {"id": "3", "status": "accepted"}
        with patch.object(a, "_cancel_orders_for"), \
             patch("ml.execution_engine.requests.delete", return_value=resp) as d:
            a.close_position("SPY", qty=4)
        assert d.call_args.kwargs["params"] == {"qty": "4"}

    def test_ibkr_reconnect_backoff(self):
        from ml import execution_engine as ee
        if not ee.IB_AVAILABLE:
            pytest.skip("ib_insync absent")
        b = ee.IBKRBroker()
        b.ib = MagicMock()
        b.ib.isConnected.return_value = False
        b.ib.connect.side_effect = ConnectionRefusedError("refusé")
        assert b.connect() is False
        assert b.connect() is False            # dans la fenêtre d'attente
        assert b.ib.connect.call_count == 1


# ── Orchestration ml_bot ──────────────────────────────────────────────────────

@pytest.fixture
def bot(tmp_path, monkeypatch):
    import ml_bot
    b = ml_bot.MLBot.__new__(ml_bot.MLBot)
    b.cfg, b.dry_run = {}, False
    b.params = P
    b.models, b.last_train = {}, {}
    b._once_marks, b._signal_sent, b._protect_checked = {}, {}, {}
    b._stale_this_cycle = []
    b._rules = strat.regime_rules("normal", P)
    b.book = PositionsBook(tmp_path / "book.json")
    b.risk = RiskManager()
    b.alerts = MagicMock()
    b.engine = MagicMock()
    b.pipeline = MagicMock()
    b.fe = MagicMock()
    return b


def test_bot_skips_ticker_with_stale_prices(bot):
    old = pd.DataFrame({"close": [1.0] * 250},
                       index=pd.date_range("2025-01-01", periods=250, freq="B", tz="UTC"))
    bot.pipeline.fetch_ohlcv.return_value = old
    rs = RiskState(capital_total=1e5, cash_available=5e4, deployed=0, exposure_pct=0,
                   drawdown_current=0)
    assert bot._process_ticker("NVDA", "active_stocks", None, rs, set()) is None
    assert bot._stale_this_cycle and bot._stale_this_cycle[0]["ticker"] == "NVDA"
    bot.fe.build_feature_matrix.assert_not_called()


def test_bot_retrains_old_model_from_disk(bot, monkeypatch):
    import ml_bot
    X = pd.DataFrame({"a": [1.0, 2.0]})
    y = pd.Series([0, 1])
    old = MagicMock(feature_names_in=["a"])
    monkeypatch.setattr(ml_bot.MLModel, "load", classmethod(lambda cls, t, k="xgb": old))
    monkeypatch.setattr(ml_bot.MLBot, "_model_saved_at",
                        staticmethod(lambda t, k="xgb": datetime(2026, 9, 29, tzinfo=timezone.utc)))
    trained = MagicMock()
    monkeypatch.setattr(ml_bot, "MLModel", MagicMock(return_value=trained, load=ml_bot.MLModel.load))
    m = bot._get_or_train_model("NVDA", X, y)
    assert m is trained                       # modèle d'un mois → ré-entraîné
    trained.train.assert_called_once()


def test_bot_exits_and_alerts_time_stop(bot, monkeypatch):
    bot.book.add("MSFT", broker="alpaca", qty=6, entry_price=391.9, stop=360.5,
                 take=454.6, entry_date="2026-07-27")
    monkeypatch.setattr(bot, "_market_open", lambda t: True)
    bot.engine.close_position.return_value = {"id": "x", "status": "accepted"}
    bot.engine.ensure_protection.return_value = "ok"
    bot._manage_exits({"MSFT": 420.0}, datetime(2026, 10, 28, 15, tzinfo=timezone.utc))
    bot.engine.close_position.assert_called_once_with("MSFT", dry_run=False, qty=6.0,
                                                      reason="time")
    assert "MSFT" not in bot.book.tickers()
    assert bot.alerts.stop_hit.call_args.kwargs["stop_type"] == "time"


def test_bot_signal_alert_once_per_session(bot):
    model, order = MagicMock(), MagicMock(kelly_f=0.08, notional=6000)
    bot._alert_signal("NVDA", "2026-10-27", 0.7, model, order)
    bot._alert_signal("NVDA", "2026-10-27", 0.71, model, order)
    bot._alert_signal("NVDA", "2026-10-28", 0.7, model, order)
    assert bot.alerts.signal.call_count == 2


def test_bot_live_price_sanity(bot):
    with patch("yfinance.Ticker") as T:
        T.return_value.fast_info.last_price = 500.0
        assert bot._live_price("NVDA", 180.0) is None        # +178 % : aberrant
        T.return_value.fast_info.last_price = 182.0
        assert bot._live_price("NVDA", 180.0) == 182.0
