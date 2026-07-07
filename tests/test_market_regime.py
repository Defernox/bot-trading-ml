"""Tests market_regime.py + DCA passif (ml_bot._maybe_dca) — tout mocké."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from ml import market_regime

_CFG = {"vix_stress": 21.0, "vix_crise": 28.0,
        "stress_prob_bonus": 0.05, "stress_size_mult": 0.60}


# ── Classification ───────────────────────────────────────────────────────────

class TestClassify:
    def test_normal_below_stress(self):
        assert market_regime.classify(20.9, _CFG) == "normal"

    def test_stress_at_threshold(self):
        assert market_regime.classify(21.0, _CFG) == "stress"

    def test_stress_below_crise(self):
        assert market_regime.classify(27.9, _CFG) == "stress"

    def test_crise_at_threshold(self):
        assert market_regime.classify(28.0, _CFG) == "crise"

    def test_unknown_vix_is_normal(self):
        # VIX indisponible → pas de blocage aveugle
        assert market_regime.classify(None, _CFG) == "normal"


class TestGetRegime:
    def test_normal_params(self):
        r = market_regime.get_regime(vix=15.0)
        assert r["regime"] == "normal"
        assert r["prob_bonus"] == 0.0
        assert r["size_mult"] == 1.0
        assert r["allow_new"] is True

    def test_stress_params(self):
        r = market_regime.get_regime(vix=23.0)
        assert r["regime"] == "stress"
        assert r["prob_bonus"] == pytest.approx(0.05)
        assert r["size_mult"] == pytest.approx(0.60)
        assert r["allow_new"] is True

    def test_crise_blocks_entries(self):
        r = market_regime.get_regime(vix=31.0)
        assert r["regime"] == "crise"
        assert r["allow_new"] is False
        assert r["size_mult"] == 0.0


class TestTrendFilter:
    """get_regime() sans vix → régime tendance+VIX (momentum), repli VIX-seul."""

    def test_trend_riskoff_maps_to_crise(self):
        with patch("ml.market_regime._trend_regime",
                   return_value={"regime": "RISK_OFF", "vix": 19.0}):
            r = market_regime.get_regime()
        assert r["regime"] == "crise" and r["allow_new"] is False
        assert "RISK_OFF" in r["source"]

    def test_explicit_vix_ignores_trend(self):
        # vix explicite (tests/simulation) → jamais d'appel réseau tendance
        with patch("ml.market_regime._trend_regime") as t:
            r = market_regime.get_regime(vix=15.0)
        t.assert_not_called()
        assert r["regime"] == "normal" and r["source"] == "vix_only"

    def test_fallback_vix_only_when_trend_unavailable(self):
        with patch("ml.market_regime._trend_regime", return_value=None), \
             patch("ml.market_regime.get_vix", return_value=23.0):
            r = market_regime.get_regime()
        assert r["regime"] == "stress" and r["source"] == "vix_only"


# ── DCA passif ───────────────────────────────────────────────────────────────

from ml_bot import MLBot   # noqa: E402


def _dummy(tmp_path, *, regime="stress", enabled=True, dry_run=False,
           cash=90_000.0, dca_extra=None):
    """Objet minimal portant tout ce que _maybe_dca consulte."""
    class D:
        pass
    d = D()
    dca = {"enabled": enabled, "etf": "SPY", "drift_min": 0.20,
           "tranche_pct": 0.02, "stress_factor": 0.5, "min_days_between": 3}
    if dca_extra:
        dca.update(dca_extra)
    d.cfg = {
        "dca": dca,
        "portfolio": {"pockets": {"passive_etf": {"weight": 0.50}}},
    }
    d._regime = market_regime.get_regime(
        vix={"normal": 15.0, "stress": 23.0, "crise": 31.0}[regime])
    d._broker_cash = {"alpaca": cash}
    d.dry_run = dry_run
    d._DCA_STAMP = tmp_path / "last_dca.txt"
    return d


_SNAPSHOT = {"portfolio_value": 100_000.0,
             "pockets": {"passive_etf": {"market_value": 700.0}}}   # 0.7% vs 50%


@pytest.fixture(autouse=True)
def _no_discord():
    with patch("discord_alert.send_custom_alert"):
        yield


class TestDCA:
    def test_buys_half_tranche_in_stress(self, tmp_path):
        d = _dummy(tmp_path, regime="stress")
        with patch("trading_engine.is_market_open", return_value=True), \
             patch("trading_engine.place_simple_order",
                   return_value={"id": "ok"}) as order:
            MLBot._maybe_dca(d, _SNAPSHOT)
        order.assert_called_once()
        ticker, side, notional = order.call_args[0]
        assert (ticker, side) == ("SPY", "buy")
        # 90 000 × 2% × 0.5 (stress) = 900
        assert notional == pytest.approx(900.0)
        assert d._DCA_STAMP.read_text().strip() != ""   # tampon quotidien posé

    def test_full_tranche_in_normal(self, tmp_path):
        d = _dummy(tmp_path, regime="normal")
        with patch("trading_engine.is_market_open", return_value=True), \
             patch("trading_engine.place_simple_order",
                   return_value={"id": "ok"}) as order:
            MLBot._maybe_dca(d, _SNAPSHOT)
        assert order.call_args[0][2] == pytest.approx(1800.0)   # 90k × 2%

    def test_no_dca_in_crise(self, tmp_path):
        d = _dummy(tmp_path, regime="crise")
        with patch("trading_engine.place_simple_order") as order:
            MLBot._maybe_dca(d, _SNAPSHOT)
        order.assert_not_called()

    def test_no_dca_if_disabled(self, tmp_path):
        d = _dummy(tmp_path, enabled=False)
        with patch("trading_engine.place_simple_order") as order:
            MLBot._maybe_dca(d, _SNAPSHOT)
        order.assert_not_called()

    def test_spacing_blocks_within_min_days(self, tmp_path):
        from datetime import datetime, timezone, timedelta
        d = _dummy(tmp_path)   # min_days_between=3
        recent = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        d._DCA_STAMP.write_text(recent)
        with patch("trading_engine.is_market_open", return_value=True), \
             patch("trading_engine.place_simple_order") as order:
            MLBot._maybe_dca(d, _SNAPSHOT)
        order.assert_not_called()   # 1 jour < 3 → bloqué

    def test_spacing_allows_after_min_days(self, tmp_path):
        from datetime import datetime, timezone, timedelta
        d = _dummy(tmp_path)
        old = (datetime.now(timezone.utc).date() - timedelta(days=4)).isoformat()
        d._DCA_STAMP.write_text(old)
        with patch("trading_engine.is_market_open", return_value=True), \
             patch("trading_engine.place_simple_order", return_value={"id": "ok"}) as order:
            MLBot._maybe_dca(d, _SNAPSHOT)
        order.assert_called()       # 4 jours ≥ 3 → autorisé

    def test_multi_etf_split(self, tmp_path):
        d = _dummy(tmp_path, regime="normal", cash=100_000.0,
                   dca_extra={"etfs": {"SPY": 0.45, "QQQ": 0.30, "VT": 0.25}})
        with patch("trading_engine.is_market_open", return_value=True), \
             patch("trading_engine.place_simple_order", return_value={"id": "ok"}) as order:
            MLBot._maybe_dca(d, _SNAPSHOT)
        # tranche = 100k × 2% = 2000 → réparti 900/600/500
        legs = {c.args[0]: c.args[2] for c in order.call_args_list}
        assert legs["SPY"] == pytest.approx(900.0)
        assert legs["QQQ"] == pytest.approx(600.0)
        assert legs["VT"] == pytest.approx(500.0)
        assert order.call_count == 3

    def test_no_dca_when_pocket_near_target(self, tmp_path):
        d = _dummy(tmp_path)
        snapshot = {"portfolio_value": 100_000.0,
                    "pockets": {"passive_etf": {"market_value": 45_000.0}}}  # 45% vs 50%
        with patch("trading_engine.is_market_open", return_value=True), \
             patch("trading_engine.place_simple_order") as order:
            MLBot._maybe_dca(d, snapshot)
        order.assert_not_called()

    def test_no_dca_market_closed(self, tmp_path):
        d = _dummy(tmp_path)
        with patch("trading_engine.is_market_open", return_value=False), \
             patch("trading_engine.place_simple_order") as order:
            MLBot._maybe_dca(d, _SNAPSHOT)
        order.assert_not_called()

    def test_dry_run_no_order(self, tmp_path):
        d = _dummy(tmp_path, dry_run=True)
        with patch("trading_engine.is_market_open", return_value=True), \
             patch("trading_engine.place_simple_order") as order:
            MLBot._maybe_dca(d, _SNAPSHOT)
        order.assert_not_called()
