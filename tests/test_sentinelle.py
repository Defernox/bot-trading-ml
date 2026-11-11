"""Sentinelle : classement des actualités, décision, journal, sources, branchement au bot."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from exploitation import veille
from exploitation.actualites import ActualitesAlpaca, CalendrierResultats, est_americaine
from ml import sentinelle as sen
from ml import strategy as strat
from ml.positions_book import PositionsBook

P = sen.ParamsSentinelle(actif=True)
NOW = datetime(2026, 11, 12, 15, 30, tzinfo=timezone.utc)


# ── Classement ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("titre, categorie, gravite", [
    ("Nvidia expects $5.5 billion charge as U.S. restricts chip exports to China", "interdiction_sanction", 3),
    ("US imposes new export controls on advanced AI chips", "interdiction_sanction", 3),
    ("Company X cuts full-year guidance on weak demand", "avertissement_resultats", 3),
    ("SEC probe into accounting at Company Y widens", "fraude_enquete", 3),
    ("Retailer files for Chapter 11", "faillite", 3),
    ("Tesla misses estimates as deliveries slow", "resultats_decevants", 2),
    ("Morgan Stanley downgrades AMD to equal-weight", "degradation", 2),
    ("Apple hit with antitrust lawsuit in EU", "litige_regulation", 2),
    ("Intel CEO steps down effective immediately", "dirigeant", 2),
    ("Nvidia beats estimates, raises guidance", "positif", 0),
    ("Microsoft to hold annual developer conference in May", "neutre", 0),
])
def test_classer(titre, categorie, gravite):
    c = sen.classer(titre)
    assert (c.categorie, c.gravite) == (categorie, gravite)


def test_le_resume_ne_cree_pas_d_alerte():
    assert sen.classer("Chipmakers in focus today", "Analysts discuss a possible export ban").gravite == 0


@pytest.mark.parametrize("titre, categorie, gravite", [     # dépêches réelles du 11/11/2026
    ("'Nvidia is Preparing to Oust Nvidia CEO Jensen Huang'- WSJ", "dirigeant", 2),
    ("Nvidia Stock Tumbles as Company Prepares To Remove Huang Following Second Affair (UPDATED)", "dirigeant", 2),
    ("SEC Completes Distribution of Fair Fund from 2018 Tesla Settlement", "neutre", 0),
    ("Microsoft Announces 2026 Partner of the Year Award Winners", "neutre", 0),
    ("What Is Going On With Snap Stock on Wednesday?", "neutre", 0),
])
def test_classer_depeches_reelles(titre, categorie, gravite):
    c = sen.classer(titre)
    assert (c.categorie, c.gravite) == (categorie, gravite)


# ── Chocs de prix ─────────────────────────────────────────────────────────────

def _clotures(n=120, sigma=0.02, dernier=100.0):
    rng = np.random.default_rng(0)
    r = rng.normal(0, sigma, n)
    c = 100 * np.cumprod(1 + r)
    c = c * dernier / c[-1]
    return pd.Series(c, index=pd.date_range("2026-05-01", periods=n, freq="B", tz="UTC"))


def test_ampleur_en_sigma():
    s = sen.sigma_quotidien(_clotures())
    assert 0.015 < s < 0.025
    assert sen.ampleur(94.0, 100.0, 0.02) == pytest.approx(-3.0)
    assert sen.ampleur(None, 100.0, 0.02) is None and sen.ampleur(94.0, 100.0, None) is None
    assert sen.sigma_quotidien(_clotures(n=10)) is None


# ── Décision ──────────────────────────────────────────────────────────────────

GRAVE = sen.Classement("interdiction_sanction", 3)
MOYEN = sen.Classement("degradation", 2)
RIEN = sen.Classement("choc_prix", 0)


def _dec(cls, z, pos=True, mode="actif", bilan=None):
    return sen.decider(classement=cls, z=z, en_position=pos,
                       p=sen.ParamsSentinelle(actif=True, mode=mode), bilan=bilan)


def test_actualite_grave_confirmee_fait_vendre_en_mode_actif():
    d = _dec(GRAVE, -2.0)
    assert d.action == "couper" and d.regle == "interdiction_sanction"


def test_actualite_grave_sans_baisse_ne_vend_pas():
    assert _dec(GRAVE, -0.5).action == "vigilance"
    assert _dec(GRAVE, None).action == "vigilance"       # cours inconnu : jamais de vente


def test_simple_choc_de_prix_ne_vend_jamais_en_mode_actif():
    d = _dec(RIEN, -4.0)
    assert d.action == "vigilance" and d.regle == "choc_prix" and d.candidate


def test_mode_observation_ne_vend_jamais_mais_note_la_candidate():
    d = _dec(GRAVE, -3.0, mode="observation")
    assert d.action == "vigilance" and d.candidate


def test_mode_auto_attend_un_bilan_favorable():
    assert _dec(RIEN, -4.0, mode="auto", bilan={}).action == "vigilance"
    peu = {"choc_prix": {"n": 5, "evite_moy": 0.03, "pct_gagnant": 0.8}}
    assert _dec(RIEN, -4.0, mode="auto", bilan=peu).action == "vigilance"
    perdant = {"choc_prix": {"n": 40, "evite_moy": -0.01, "pct_gagnant": 0.4}}
    assert _dec(RIEN, -4.0, mode="auto", bilan=perdant).action == "vigilance"
    bon = {"choc_prix": {"n": 40, "evite_moy": 0.02, "pct_gagnant": 0.6}}
    assert _dec(RIEN, -4.0, mode="auto", bilan=bon).action == "couper"


def test_hors_position_jamais_de_vente_et_petites_nouvelles_ignorees():
    assert _dec(GRAVE, -3.0, pos=False).action == "vigilance"
    assert _dec(MOYEN, 0.0, pos=False).action == "vigilance"
    assert _dec(sen.Classement("mouvement", 1), -1.0).action == "ignorer"
    assert _dec(sen.Classement("positif", 0), 2.0).action == "ignorer"


def test_resultats_imminents():
    assert sen.bloque_par_resultats(0, P) and sen.bloque_par_resultats(2, P)
    assert not sen.bloque_par_resultats(3, P) and not sen.bloque_par_resultats(None, P)
    assert not sen.bloque_par_resultats(1, sen.ParamsSentinelle(blocage_resultats_seances=0))


def test_params_depuis_config():
    p = sen.ParamsSentinelle.from_config({"sentinelle": {"actif": True, "mode": "n'importe quoi",
                                                         "choc_sigma": 4}})
    assert p.actif and p.mode == "observation" and p.choc_sigma == 4.0
    assert not sen.ParamsSentinelle.from_config({}).actif
    reel = sen.ParamsSentinelle.from_config(__import__("yaml").safe_load(
        open(strat.CONFIG_PATH, encoding="utf-8")))
    assert reel.actif and reel.mode == "observation"     # jamais « actif » par défaut


# ── Bilan et journal ──────────────────────────────────────────────────────────

def test_evite():
    c = _clotures(n=30, dernier=90.0)
    jour = c.index[-6].date()
    assert sen.evite(100.0, c, jour, 5) == pytest.approx(100.0 / 90.0 - 1)   # vendre à 100 a évité la baisse
    assert sen.evite(100.0, c, c.index[-3].date(), 5) is None                # pas encore 5 séances


def test_journal_quarantaine_et_bilan(tmp_path):
    j = sen.JournalSentinelle(tmp_path / "s.json")
    j.mettre_en_quarantaine("NVDA", NOW, 48, "interdiction", gravite=3, categorie="interdiction_sanction")
    j.mettre_en_quarantaine("NVDA", NOW + timedelta(hours=1), 1, "choc de prix")   # ne raccourcit ni n'efface
    q = j.quarantaine("NVDA", NOW + timedelta(hours=40))
    assert q["gravite"] == 3 and q["categorie"] == "interdiction_sanction"
    assert j.quarantaine("NVDA", NOW + timedelta(hours=49)) is None
    assert j.quarantaine("MSFT", NOW) is None
    j.marquer("a1")
    for v in (0.02, -0.01, 0.05):
        j.noter({"ticker": "NVDA", "regle": "choc_prix", "prix": 100.0, "evite": v})
    j.noter({"ticker": "AMD", "regle": "choc_prix", "prix": 50.0, "evite": None})
    j.sauver()
    j2 = sen.JournalSentinelle(tmp_path / "s.json")
    assert j2.deja_vu("a1") and not j2.deja_vu("a2")
    b = j2.bilan()["choc_prix"]
    assert b["n"] == 3 and b["evite_moy"] == pytest.approx(0.02) and b["pct_gagnant"] == pytest.approx(2 / 3)
    assert len(j2.a_murir()) == 1


def test_journal_illisible_ne_bloque_pas(tmp_path):
    f = tmp_path / "s.json"
    f.write_text("{pas du json", encoding="utf-8")
    assert sen.JournalSentinelle(f).etat["evenements"] == []


# ── Sources ───────────────────────────────────────────────────────────────────

class _Rep:
    def __init__(self, code, charge=None):
        self.status_code, self._c = code, charge

    def json(self):
        if self._c is None:
            raise ValueError
        return self._c


def test_actualites_alpaca():
    http = MagicMock()
    http.get.return_value = _Rep(200, {"news": [
        {"id": 7, "headline": " Nvidia hit by export ban ", "summary": "s", "symbols": ["nvda"],
         "created_at": "2026-11-12T15:00:00Z", "source": "benzinga", "url": "u"},
        {"id": 8, "headline": ""}]})
    src = ActualitesAlpaca("k", "s", session=http)
    actus = src.recentes(["NVDA", "MC.PA", "EURUSD=X"], NOW)
    assert len(actus) == 1 and actus[0]["id"] == "alpaca:7" and actus[0]["symboles"] == ["NVDA"]
    assert actus[0]["quand"] == datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
    assert http.get.call_args.kwargs["params"]["symbols"] == "NVDA"          # valeurs US seulement
    assert "k" not in repr(src)
    http.get.return_value = _Rep(401)
    assert src.recentes(["NVDA"], NOW) is None                               # panne ≠ liste vide
    http.get.side_effect = RuntimeError("réseau")
    assert src.recentes(["NVDA"], NOW) is None
    assert src.recentes(["MC.PA"], NOW) == []
    assert ActualitesAlpaca.depuis_env({}) is None
    assert est_americaine("NVDA") and not est_americaine("MC.PA") and not est_americaine("^VIX")


def test_calendrier_resultats():
    appels = []

    def lecteur(t):
        appels.append(t)
        if t == "PANNE":
            raise RuntimeError
        return {"NVDA": date(2026, 11, 17), "VIEUX": date(2026, 11, 1)}.get(t)

    cal = CalendrierResultats(lecteur)
    jour = date(2026, 11, 12)                      # jeudi → mardi 17 = 3 séances
    assert cal.seances_avant("NVDA", jour) == 3
    assert cal.seances_avant("NVDA", jour) == 3 and appels.count("NVDA") == 1   # une lecture par jour
    assert cal.seances_avant("NVDA", date(2026, 11, 17)) == 0
    assert cal.seances_avant("VIEUX", jour) is None and cal.seances_avant("PANNE", jour) is None


# ── Branchement au bot ────────────────────────────────────────────────────────

@pytest.fixture
def bot(tmp_path):
    import ml_bot
    b = ml_bot.MLBot.__new__(ml_bot.MLBot)
    b.cfg = {"universes": {"us_stocks": ["NVDA", "MSFT"], "cac40": ["MC.PA"], "forex": ["EURUSD=X"]}}
    b.dry_run = False
    b.params = strat.StrategyParams()
    b.book = PositionsBook(tmp_path / "book.json")
    b.alerts, b.engine, b.pipeline = MagicMock(), MagicMock(), MagicMock()
    b.pipeline.fetch_ohlcv.return_value = pd.DataFrame({"close": _clotures(sigma=0.02, dernier=100.0)})
    b.engine.close_position.return_value = {"id": "x", "status": "accepted"}
    b._market_open = lambda t: True
    b._prix_courants = {}
    return b


def _veilleur(bot, tmp_path, mode="actif", actus=(), prix=100.0, cal=None):
    source = MagicMock()
    source.recentes.return_value = list(actus)
    v = veille.Veilleur(bot, sen.ParamsSentinelle(actif=True, mode=mode),
                        journal=sen.JournalSentinelle(tmp_path / "s.json"), source=source,
                        calendrier=cal or CalendrierResultats(lambda t: None),
                        prix=lambda t: prix, horloge=lambda: 0.0)
    bot.veilleur = v
    return v


ACTU = {"id": "alpaca:1", "titre": "Nvidia hit as U.S. bans sales of AI chips to China", "resume": "",
        "quand": NOW, "symboles": ["NVDA"], "source": "benzinga", "url": ""}


def _sigma(bot):
    return sen.sigma_quotidien(bot.pipeline.fetch_ohlcv.return_value["close"])


def test_actualite_grave_et_baisse_vend_la_position(bot, tmp_path):
    bot.book.add("NVDA", broker="alpaca", qty=4, entry_price=105.0, stop=96.6, take=121.8,
                 entry_date="2026-11-05")
    v = _veilleur(bot, tmp_path, actus=[ACTU], prix=100.0 * (1 - 2.0 * _sigma(bot)))
    v.tour(NOW)
    bot.engine.close_position.assert_called_once_with("NVDA", dry_run=False, qty=4.0, reason="actualite")
    assert "NVDA" not in bot.book.tickers()
    titre, texte = bot.alerts.notifier.call_args.args[:2]
    assert "NVDA" in titre and "VENDUE" in texte and bot.alerts.notifier.call_args.kwargs["toujours"]
    assert "sous surveillance" in v.veto("NVDA", NOW) and v.veto("MSFT", NOW) is None
    v._dernier = None
    v.tour(NOW)                                            # même actualité relue : rien de plus
    assert bot.engine.close_position.call_count == 1 and bot.alerts.notifier.call_count == 1


def test_mode_observation_ne_vend_pas(bot, tmp_path):
    bot.book.add("NVDA", broker="alpaca", qty=4, entry_price=105.0, stop=96.6, take=121.8,
                 entry_date="2026-11-05")
    v = _veilleur(bot, tmp_path, mode="observation", actus=[ACTU], prix=100.0 * (1 - 2.0 * _sigma(bot)))
    v.tour(NOW)
    bot.engine.close_position.assert_not_called()
    assert "NVDA" in bot.book.tickers()
    e = v.journal.derniers(1)[0]
    assert e["candidate"] and not e["coupee"] and e["evite"] is None
    assert "gardée" in bot.alerts.notifier.call_args.args[1]


def test_actualite_grave_marche_ferme_puis_confirmee_a_l_ouverture(bot, tmp_path):
    bot.book.add("NVDA", broker="alpaca", qty=4, entry_price=105.0, stop=96.6, take=121.8,
                 entry_date="2026-11-05")
    v = _veilleur(bot, tmp_path, actus=[ACTU], prix=100.0)        # nouvelle hors séance, cours inchangé
    bot._market_open = lambda t: False
    v.tour(NOW)
    bot.engine.close_position.assert_not_called()
    assert v.journal.quarantaine("NVDA", NOW)["gravite"] == 3
    # le lendemain à l'ouverture : −2 σ suffit (au lieu de −3 σ) car l'actualité grave est en cours
    bot._market_open = lambda t: True
    v.source.recentes.return_value = []
    v._prix = lambda t: 100.0 * (1 - 2.0 * _sigma(bot))
    v._dernier = None
    v.tour(NOW + timedelta(hours=18))
    bot.engine.close_position.assert_called_once()


def test_choc_de_prix_seul_alerte_sans_vendre(bot, tmp_path):
    bot.book.add("MC.PA", broker="ibkr", qty=2, entry_price=600.0, stop=552.0, take=696.0,
                 entry_date="2026-11-05")
    v = _veilleur(bot, tmp_path, prix=100.0 * (1 - 3.5 * _sigma(bot)))
    v.tour(NOW)
    bot.engine.close_position.assert_not_called()
    assert any(e["regle"] == "choc_prix" and e["ticker"] == "MC.PA" for e in v.journal.derniers(5))
    assert v.veto("MC.PA", NOW)


def test_choc_de_marche_suspend_toutes_les_entrees(bot, tmp_path):
    v = _veilleur(bot, tmp_path, prix=100.0 * (1 - 2.6 * _sigma(bot)))
    v.tour(NOW)
    assert "choc de marché" in v.veto("MSFT", NOW)
    assert v.veto("MSFT", NOW + timedelta(hours=21)) is None
    assert "Choc de marché" in bot.alerts.notifier.call_args.args[0]


def test_veto_avant_resultats_et_message_si_position(bot, tmp_path):
    cal = CalendrierResultats(lambda t: date(2026, 11, 13) if t == "NVDA" else None)
    bot.book.add("NVDA", broker="alpaca", qty=4, entry_price=100.0, stop=92.0, take=116.0,
                 entry_date="2026-11-05")
    v = _veilleur(bot, tmp_path, cal=cal)
    assert v.veto("NVDA", NOW) == "résultats dans 1 séance(s)"
    v.tour(NOW)
    v._dernier = None
    v.tour(NOW)
    titres = [c.args[0] for c in bot.alerts.notifier.call_args_list]
    assert sum("publie ses résultats" in t for t in titres) == 1      # une seule fois


def test_panne_de_la_sentinelle_ne_remonte_jamais(bot, tmp_path):
    v = _veilleur(bot, tmp_path)
    v.source.recentes.side_effect = RuntimeError("boum")
    v.tour(NOW)                                           # ne lève pas
    v.source.recentes.side_effect = None
    v.source.recentes.return_value = None                 # fil injoignable
    v._dernier = None
    v.tour(NOW)
    assert "INJOIGNABLE" in v.texte_sentinelle(NOW)


def test_le_cycle_n_entre_pas_sur_un_titre_sous_surveillance(bot, tmp_path, monkeypatch):
    v = _veilleur(bot, tmp_path)
    v.journal.mettre_en_quarantaine("NVDA", datetime.now(timezone.utc), 48, "interdiction / sanction")
    bot.iteration, bot.journal = 1, MagicMock()
    c = {"ticker": "NVDA", "prob": 0.8, "modele": "xgb", "bar_date": "2026-11-11", "prix_ref": 100.0}
    monkeypatch.setattr(bot, "_evaluer_ticker", lambda t, m, ex: [c] if t == "NVDA" else [])
    monkeypatch.setattr(bot, "_executer_groupe", MagicMock(return_value={"ticker": "X"}))
    assert bot._scan_pocket("us_stocks", ["NVDA"], None, MagicMock(), []) == []
    bot._executer_groupe.assert_not_called()
    assert "sentinelle" in bot.journal.noter_signal.call_args.args[-1]


def test_textes_telegram(bot, tmp_path):
    bot.book.add("NVDA", broker="alpaca", qty=4, entry_price=100.0, stop=92.0, take=116.0,
                 entry_date="2026-11-05")
    bot._prix_courants = {"NVDA": 104.0}
    v = _veilleur(bot, tmp_path, actus=[ACTU], prix=104.0)
    v.tour(NOW)
    t = veille.texte_positions(bot, v, NOW)
    assert "NVDA ×4" in t and "P&L +4.0%" in t and "stop -11.5%" in t and "jour 7/20" in t
    assert "interdiction" in v.texte_actus()
    assert "mode observation" not in v.texte_sentinelle(NOW) and "NVDA jusqu'au" in v.texte_sentinelle(NOW)
    bot.garde_fous = None
    assert "Sentinelle : NVDA suspendu(s)" in veille.texte_risque(bot, v, NOW)
    assert "Aucune position" in veille.texte_positions(MagicMock(book=PositionsBook(tmp_path / "v.json")))
