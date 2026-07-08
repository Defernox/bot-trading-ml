"""Tests de ml/calibration — fonctions pures (aucun réseau)."""

from ml.calibration import forward_return, summary


class TestForwardReturn:
    DATES  = ["2026-06-29", "2026-06-30", "2026-07-01", "2026-07-02",
              "2026-07-03", "2026-07-06", "2026-07-07", "2026-07-08"]
    CLOSES = [100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0]

    def test_rendement_5_jours_de_bourse(self):
        # Signal le 29/06 → entrée 100 (29/06), sortie 105 (5 séances après)
        ret = forward_return(self.DATES, self.CLOSES, "2026-06-29", horizon=5)
        assert abs(ret - 0.05) < 1e-9

    def test_signal_un_week_end_prend_la_seance_suivante(self):
        # Signal le samedi 04/07 → entrée = 1re séance >= 04/07 = le 06/07 (105)
        ret = forward_return(self.DATES, self.CLOSES, "2026-07-04", horizon=2)
        assert abs(ret - (107.0 / 105.0 - 1.0)) < 1e-9

    def test_pas_assez_de_barres(self):
        assert forward_return(self.DATES, self.CLOSES, "2026-07-07", horizon=5) is None

    def test_signal_apres_derniere_barre(self):
        assert forward_return(self.DATES, self.CLOSES, "2026-08-01") is None

    def test_donnees_invalides(self):
        assert forward_return([], [], "2026-07-01") is None
        assert forward_return(["2026-07-01"], [], "2026-07-01") is None


def _e(prob: float, ret: float | None, hit: bool | None = None) -> dict:
    return {"day": "2026-07-01", "ticker": "X", "side": "buy", "prob": prob,
            "realized_ret": ret, "hit": hit}


class TestSummary:
    def test_vide(self):
        s = summary([])
        assert s["n_signals"] == 0 and s["hit_rate"] is None

    def test_buckets_et_global(self):
        entries = [
            _e(0.62, 0.02,  True),    # bucket 60-65 : 1/2 gagnant
            _e(0.63, -0.03, False),
            _e(0.72, 0.04,  True),    # bucket 70-75 : 2/2 gagnants
            _e(0.74, 0.05,  True),
            _e(0.80, None),           # pas encore évalué → exclu des stats
        ]
        s = summary(entries)
        assert s["n_signals"] == 5 and s["n_evaluated"] == 4 and s["n_pending"] == 1
        assert abs(s["hit_rate"] - 0.75) < 1e-9
        by_range = {b["range"]: b for b in s["buckets"]}
        assert by_range["60%-65%"]["n"] == 2
        assert abs(by_range["60%-65%"]["hit_rate"] - 0.5) < 1e-9
        assert by_range["70%-75%"]["hit_rate"] == 1.0
        assert by_range["75%-100%"]["n"] == 0      # le None n'est pas compté
