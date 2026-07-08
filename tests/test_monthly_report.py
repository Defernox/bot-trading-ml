"""Tests du bilan mensuel — collect/build_embed avec loaders injectés (offline)."""

from monthly_report import build_embed, collect, month_bounds


def _snap(day: str, value: float, ret: float, alpaca=None, ibkr=None) -> dict:
    return {"timestamp": f"{day}T21:00:00+00:00", "portfolio_value": value,
            "daily_return": ret, "sharpe_30d": 1.2, "max_drawdown": -0.02,
            "equity_alpaca": alpaca, "equity_ibkr": ibkr}


SNAPS = [
    _snap("2026-06-30", 100_000, 0.0,   100_000, 0),
    _snap("2026-07-01", 100_500, 0.005, 100_500, 0),
    _snap("2026-07-02", 100_198, -0.003, 100_198, 0),
    _snap("2026-07-03", 101_200, 0.01,  101_200, 0),
]
SPY = (["2026-06-30", "2026-07-01", "2026-07-02", "2026-07-03"],
       [600.0, 603.0, 601.0, 605.0])
TRADES = [
    {"date": "2026-07-02T14:00:00", "notional": 2000.0, "ia_reason": "Bot ML (alpaca)"},
    {"date": "2026-07-03T15:00:00", "notional": 500.0,  "ia_reason": "DCA passif"},
    {"date": "2026-06-15T15:00:00", "notional": 900.0,  "ia_reason": "DCA passif"},  # hors mois
]
CALIB = {"n_evaluated": 10, "hit_rate": 0.6, "avg_prob": 0.68, "avg_ret": 0.012}


class TestMonthBounds:
    def test_mois_normal(self):
        assert month_bounds(2026, 7) == ("2026-07-01", "2026-07-31")

    def test_decembre(self):
        assert month_bounds(2026, 12) == ("2026-12-01", "2026-12-31")

    def test_fevrier_bissextile(self):
        assert month_bounds(2028, 2) == ("2028-02-01", "2028-02-29")


class TestCollect:
    def test_mois_sans_donnees(self):
        assert collect(2026, 5, snaps=SNAPS, spy=SPY, trades=[], calib={}) is None

    def test_mois_complet(self):
        d = collect(2026, 7, snaps=SNAPS, spy=SPY, trades=TRADES, calib=CALIB)
        assert d is not None
        # P&L du mois : 100 000 (30/06) → 101 200 = +1 200 $
        assert abs(d["perf"]["pnl"] - 1_200.0) < 0.01
        assert d["n_days"] == 3
        # SPY : réf 30/06 (600) → 605 = +0.83 %
        assert abs(d["spy_pct"] - round((605 / 600 - 1) * 100, 2)) < 0.01
        assert d["alpha"] is not None
        assert d["best"][0] == "2026-07-03" and d["worst"][0] == "2026-07-02"
        # Le trade de juin est exclu, ML et DCA comptés
        assert d["strategies"]["Bot ML"]["n"] == 1
        assert d["strategies"]["DCA"]["notional"] == 500.0

    def test_embed(self):
        d = collect(2026, 7, snaps=SNAPS, spy=SPY, trades=TRADES, calib=CALIB)
        title, desc, fields, color = build_embed(d)
        assert "juillet 2026" in title
        assert "101,200" in desc.replace(" ", ",").replace(" ", ",") or "101" in desc
        assert color == "green"
        names = " ".join(f["name"] for f in fields)
        assert "journée" in names and "Calibration" in names and "Risque" in names
