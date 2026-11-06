"""Journal des signaux (maturité, excès), suivi des poches et rapport mensuel."""

from __future__ import annotations

from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from ml.journal_signaux import JournalSignaux, auc, exces_moyen_ic
from ml.rapport_mensuel import SuiviPoches, mois_ecoule, texte_rapport


def _closes():
    idx = pd.bdate_range("2026-11-02", periods=12, tz="UTC")
    return {"NVDA": pd.Series(np.linspace(100, 111, 12), index=idx),     # +1 par séance
            "AMD": pd.Series([200.0] * 12, index=idx),                     # plat
            "MC.PA": pd.Series(np.linspace(400, 389, 12), index=idx)}      # autre univers


GROUPES = {"NVDA": "us_stocks", "AMD": "us_stocks", "MC.PA": "cac40"}


def test_signal_non_puis_execute_jamais_l_inverse(tmp_path):
    j = JournalSignaux(tmp_path)
    j.noter_signal("2026-11-02", "NVDA", "xgb", 0.81, 100.0, False, "en attente de l'ouverture du marché")
    j.noter_signal("2026-11-02", "NVDA", "xgb", 0.81, 100.0, True)
    j.noter_signal("2026-11-02", "NVDA", "xgb", 0.81, 100.0, False, "poche pleine")
    d = j.signaux.df()
    assert len(d) == 1 and d.iloc[0]["execute"] == "oui"
    j.noter_signal("2026-11-02", "NVDA", "logit", 0.70, 100.0, False, "même titre, attribué à xgb")
    assert len(JournalSignaux(tmp_path).signaux.df()) == 2           # relu depuis le disque


def test_maturite_a_5_seances_et_exces_sur_l_univers(tmp_path):
    j = JournalSignaux(tmp_path)
    j.noter_signal("2026-11-02", "NVDA", "xgb", 0.81, 100.0, True)
    j.noter_signal("2026-11-12", "NVDA", "xgb", 0.75, 108.0, False, "poche pleine")   # trop récent
    j.noter_prevision("2026-11-02", "AMD", "xgb", 0.40, 200.0)
    n = j.murir(_closes(), GROUPES, horizon=5)
    d = j.signaux.df().set_index("date")
    r = 105 / 100 - 1                                    # clôture J+5 / clôture J
    moyenne_us = (r + 0.0) / 2                          # NVDA et AMD le même jour (pas MC.PA)
    assert d.loc["2026-11-02", "rendement_5j"] == pytest.approx(r)
    assert d.loc["2026-11-02", "exces_5j"] == pytest.approx(r - moyenne_us)
    assert pd.isna(d.loc["2026-11-12", "rendement_5j"])
    p = j.previsions.df().iloc[0]
    assert p["rendement_5j"] == pytest.approx(0.0) and p["exces_5j"] == pytest.approx(-moyenne_us)
    assert n == 2
    assert j.murir(_closes(), GROUPES, horizon=5) == 0   # déjà mûres


def test_ic_bootstrap_et_auc():
    m, bas, haut = exces_moyen_ic([0.01, 0.02, 0.03, -0.01, 0.015] * 10)
    assert bas < m < haut and m == pytest.approx(0.013)
    assert exces_moyen_ic([0.01, 0.02] * 5) == exces_moyen_ic([0.01, 0.02] * 5)   # reproductible
    assert exces_moyen_ic([]) == (None, None, None)
    rng = np.random.default_rng(0)
    y = rng.integers(0, 2, 200)
    assert auc(y + rng.normal(0, 0.5, 200), y) > 0.7
    assert auc([0.6] * 10, [1, 0] * 5) is None            # trop peu d'observations


def test_stats_modele(tmp_path):
    j = JournalSignaux(tmp_path)
    j.noter_signal("2026-11-02", "NVDA", "xgb", 0.81, 100.0, True)
    j.noter_signal("2026-11-02", "AMD", "xgb", 0.70, 200.0, False, "poche pleine")
    j.murir(_closes(), GROUPES, horizon=5)
    s = j.stats("xgb")
    assert s["signaux_murs"] == 2 and s["executes"] == 1
    assert s["exces_moyen"] == pytest.approx(0.0)        # +2,5 pts et −2,5 pts
    assert s["auc"] is None and j.stats("logit")["signaux_murs"] == 0


# ── Suivi des poches ──────────────────────────────────────────────────────────

def test_pnl_par_poche(tmp_path):
    s = SuiviPoches(tmp_path)
    valeurs = {"noyau": {"alpaca": 1_000.0, "ibkr": 0.0}, "xgb": {"alpaca": 2_800.0, "ibkr": 0.0},
               "logit": {"alpaca": 0.0, "ibkr": 0.0}}
    assert s.initialiser(valeurs) and not s.initialiser(valeurs)
    assert s.pnl(valeurs)["noyau"]["alpaca"] == pytest.approx(0)
    s.flux("noyau", "alpaca", "SGOV", 12_500)            # achat
    s.flux("xgb", "alpaca", "NVDA", -1_800)              # réduction (vente)
    p = s.pnl({"noyau": {"alpaca": 13_600.0}, "xgb": {"alpaca": 1_050.0}, "logit": {}})
    assert p["noyau"]["alpaca"] == pytest.approx(100)
    assert p["xgb"]["alpaca"] == pytest.approx(50)
    assert s.noter_repere("2026-11", p) and not s.noter_repere("2026-11", p)


def _etat():
    return {"regime": "base",
            "comptes": {"alpaca": {"valeur_nette": 50_000}, "ibkr": {"valeur_nette": 49_800}},
            "valeurs": {"noyau": {"alpaca": 46_000, "ibkr": 45_500},
                        "xgb": {"alpaca": 1_900, "ibkr": 850}, "logit": {"alpaca": 950, "ibkr": 0}},
            "pnl": {"noyau": {"alpaca": 420.0, "ibkr": -80.0}, "xgb": {"alpaca": -35.0, "ibkr": 12.0},
                    "logit": {"alpaca": 18.0, "ibkr": 0.0}},
            "noyau_lignes": {"alpaca": {"SPY": {"poids": 0.31, "cible": 0.30},
                                        "SGOV": {"poids": 0.245, "cible": 0.25}}}}


def test_format_du_rapport_mensuel():
    reperes = {"2026-11": {"pnl": {"noyau": {"alpaca": 0.0, "ibkr": 0.0},
                                   "xgb": {"alpaca": 0.0, "ibkr": 0.0},
                                   "logit": {"alpaca": 0.0, "ibkr": 0.0}}},
               "2026-12": {"pnl": _etat()["pnl"]}}
    stats = [{"modele": "xgb", "signaux_murs": 23, "executes": 6, "exces_moyen": 0.008,
              "ic_bas": -0.002, "ic_haut": 0.019, "auc": 0.571, "previsions_mures": 412},
             {"modele": "logit", "signaux_murs": 4, "executes": 2, "exces_moyen": None,
              "ic_bas": None, "ic_haut": None, "auc": None, "previsions_mures": 30}]
    t = texte_rapport(_etat(), reperes, stats, mois="2026-11", ecoule=True,
                      aujourd_hui=date(2026, 12, 1))
    assert t.startswith("📅 Rapport mensuel — novembre 2026")
    for poche in ("NOYAU", "XGB", "LOGIT"):
        assert f"\n{poche}\n" in t
    assert "Alpaca : valeur 46 000 $ · mois +420 $ (+0.84% du compte) · depuis le début +420 $" in t
    assert "Ibkr : valeur 45 500 € · mois -80 €" in t
    assert "Écart aux cibles (points) Alpaca : SPY +1.0 · SGOV -0.5" in t
    assert "excès moyen à 5 j +0.80 pt [IC 95 % -0.20 ; +1.90]" in t
    assert "AUC : 0.571 sur 412 prévisions" in t
    assert "pas encore d'excès mesurable" in t and "pas assez d'observations (30" in t
    assert len(t) < 4000


def test_rapport_a_la_demande_mois_en_cours():
    t = texte_rapport(_etat(), {"2026-12": {"pnl": {"noyau": {"alpaca": 400.0}}}}, [],
                      mois="2026-12", ecoule=False, aujourd_hui=date(2026, 12, 15))
    assert "(mois en cours)" in t and "mois +20 $" in t
    assert mois_ecoule(date(2027, 1, 1)) == "2026-12"


def test_bot_envoie_le_rapport_au_changement_de_mois(tmp_path, monkeypatch):
    from test_noyau import _bot
    b = _bot(tmp_path, monkeypatch)
    b.suivi = SuiviPoches(tmp_path)
    b.journal = JournalSignaux(tmp_path)
    monkeypatch.setattr(b, "_murir_journal", lambda now: None)
    pos = [{"symbol": "SGOV", "qty": 120, "current_price": 100.45, "market_value": 12_054,
            "broker": "alpaca"}]
    b._suivi_poches(pos, datetime(2026, 11, 9, 16, tzinfo=timezone.utc))
    b.alerts.notifier.assert_not_called()                # premier mois suivi : rien à rapporter
    b._suivi_poches(pos, datetime(2026, 12, 1, 9, tzinfo=timezone.utc))
    titre, texte = b.alerts.notifier.call_args[0][:2]
    assert titre == "📅 Rapport mensuel" and "novembre 2026" in texte
    b.alerts.notifier.reset_mock()
    b._suivi_poches(pos, datetime(2026, 12, 1, 9, 5, tzinfo=timezone.utc))
    b.alerts.notifier.assert_not_called()                # une seule fois


def test_commande_rapport_lit_les_fichiers_sans_courtier(tmp_path, monkeypatch):
    from test_noyau import _bot
    b = _bot(tmp_path, monkeypatch)
    b.suivi = SuiviPoches(tmp_path)
    assert "Pas encore de données" in b._commande_rapport()
    b.suivi.ecrire_etat(_etat())
    texte = b._commande_rapport()
    assert "(mois en cours)" in texte and "NOYAU" in texte
    b.engine.assert_not_called()
    assert not b.engine.method_calls
