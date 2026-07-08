"""Tests de period_pnl / benchmark_period_pct — P&L et benchmark par période."""

from ml.portfolio_tracker import benchmark_period_pct, period_pnl


def _snap(day: str, alpaca: float, ibkr: float, ret: float) -> dict:
    return {
        "timestamp": f"{day}T21:00:00+00:00",
        "portfolio_value": alpaca + ibkr,
        "daily_return": ret,
        "equity_alpaca": alpaca,
        "equity_ibkr": ibkr,
    }


class TestPeriodPnl:
    def test_cumul_simple_alpaca(self):
        snaps = [
            _snap("2026-07-01", 100_000, 0, 0.0),
            _snap("2026-07-02", 101_000, 0, 0.01),
            _snap("2026-07-03", 102_010, 0, 0.01),
        ]
        out = period_pnl(snaps, "2026-07-02")
        assert out["pnl"] == 2_010.0
        assert abs(out["pct"] - 2.01) < 0.01     # (1.01 × 1.01) − 1

    def test_periode_sans_snapshot(self):
        snaps = [_snap("2026-07-01", 100_000, 0, 0.0)]
        out = period_pnl(snaps, "2026-07-10")
        assert out == {"pnl": 0.0, "pct": 0.0}

    def test_ibkr_apparait_en_cours_de_periode(self):
        # Le 1 M$ IBKR qui se connecte le 03 ne doit PAS compter comme gain
        # de la semaine — seul son delta du lendemain (+10 k$) compte.
        snaps = [
            _snap("2026-07-01", 100_000, 0, 0.0),
            _snap("2026-07-02", 100_000, 0, 0.0),
            _snap("2026-07-03", 100_000, 1_000_000, 0.0),
            _snap("2026-07-04", 100_000, 1_010_000, 10_000 / 1_100_000),
        ]
        out = period_pnl(snaps, "2026-07-01")
        assert out["pnl"] == 10_000.0
        assert abs(out["pct"] - round(10_000 / 1_100_000 * 100, 2)) < 0.01

    def test_legacy_sans_detail_broker_garde(self):
        # Vieux snapshots sans equity_* : delta total, saut d'assiette ignoré
        snaps = [
            {"timestamp": "2026-07-01T21:00:00+00:00", "portfolio_value": 100_000, "daily_return": 0.0},
            {"timestamp": "2026-07-02T21:00:00+00:00", "portfolio_value": 101_000, "daily_return": 0.01},
            {"timestamp": "2026-07-03T21:00:00+00:00", "portfolio_value": 1_101_000, "daily_return": 0.0},
        ]
        out = period_pnl(snaps, "2026-07-01")
        assert out["pnl"] == 1_000.0             # le saut ×11 est exclu
        assert abs(out["pct"] - 1.0) < 0.01


class TestBenchmarkPeriodPct:
    DATES  = ["2026-07-01", "2026-07-02", "2026-07-03", "2026-07-06", "2026-07-07"]
    CLOSES = [600.0, 606.0, 603.0, 609.0, 612.0]

    def test_depuis_une_date_en_cours(self):
        # Réf = dernière clôture AVANT le 06 (= 603 le 03) → 612/603 − 1
        pct = benchmark_period_pct(self.DATES, self.CLOSES, "2026-07-06")
        assert abs(pct - round((612 / 603 - 1) * 100, 2)) < 0.01

    def test_periode_plus_vieille_que_lhistorique(self):
        # start avant la 1re clôture → réf = 1re clôture disponible
        pct = benchmark_period_pct(self.DATES, self.CLOSES, "2026-01-01")
        assert abs(pct - round((612 / 600 - 1) * 100, 2)) < 0.01

    def test_week_end_sans_seance_depuis_le_start(self):
        # start un samedi, aucune clôture depuis → réf = dernière clôture → 0 %
        pct = benchmark_period_pct(self.DATES, self.CLOSES, "2026-07-08")
        assert pct == 0.0

    def test_donnees_invalides(self):
        assert benchmark_period_pct([], [], "2026-07-01") is None
        assert benchmark_period_pct(["2026-07-01"], [], "2026-07-01") is None
