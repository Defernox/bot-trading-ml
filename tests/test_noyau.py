"""Noyau d'allocation (ml/noyau.py) et son branchement dans ml_bot :
tranches (calendrier, SGOV/DBC à la tranche 1, idempotence après redémarrage),
bandes de rééquilibrage, migration de GLD, contrats IBKR, prévisualisation."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from ml import noyau as noy

RACINE = Path(__file__).resolve().parent.parent
CFG = yaml.safe_load((RACINE / "config" / "config.yaml").read_text(encoding="utf-8"))
P = noy.ParamsNoyau.from_config(CFG)
PRIX_US = {"SPY": 733.0, "QQQ": 647.0, "IEF": 92.0, "GLD": 375.0, "DBC": 31.5,
           "SGOV": 100.45, "VT": 151.4}
PRIX_EU = {"SXR8.DE": 719.88, "PANX.PA": 77.2, "BTMA.AS": 150.95, "4GLD.DE": 117.92,
           "SXRS.DE": 9.0, "XEON.DE": 150.71, "IWDA.AS": 127.47}


def _etat(compte="alpaca", nav=50_000.0, cash=None, quantites=None, fractionnaire=True,
          reserve=0.0, exclues=()):
    prix = PRIX_US if compte == "alpaca" else PRIX_EU
    q = dict(quantites or {})
    investi = sum(q[s] * prix[s] for s in q)
    return noy.EtatCompte(compte, nav, nav - investi if cash is None else cash, q, dict(prix),
                          fractionnaire, frozenset(exclues), reserve)


def _par_ligne(ordres):
    return {o.ligne: o for o in ordres}


# ── Paramètres ────────────────────────────────────────────────────────────────

def test_config_du_depot():
    assert P.actif
    for regime in ("base", "escalade", "desescalade"):
        assert sum(P.cibles[regime].values()) == pytest.approx(0.92)
    assert P.poche_ml == pytest.approx(0.08)
    assert P.tranches == (date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23),
                          date(2026, 11, 30))
    assert noy.symbole(P, "alpaca", "SPY") == "SPY"
    assert noy.symbole(P, "ibkr", "SPY") == "SXR8.DE"
    assert noy.symbole(P, "ibkr", "SGOV") == "XEON.DE"
    assert "VT" in noy.univers(P, "alpaca") and "IWDA.AS" in noy.univers(P, "ibkr")
    assert P.migration_vers_noyau == ("GLD", "PANX.PA")
    assert P.cibles["escalade"]["SPY"] == 0.17 and P.cibles["escalade"]["SGOV"] == 0.40


def test_sans_section_noyau_inactif():
    assert not noy.ParamsNoyau.from_config({}).actif


# ── Tranches ──────────────────────────────────────────────────────────────────

def test_calendrier_des_tranches():
    assert noy.tranche_due(P, set(), date(2026, 11, 8)) is None
    assert noy.tranche_due(P, set(), date(2026, 11, 9)) == 1
    assert noy.tranche_due(P, {1}, date(2026, 11, 10)) is None
    assert noy.tranche_due(P, {1}, date(2026, 11, 16)) == 2
    # tranche manquée (bot arrêté) : on rattrape avec la plus récente échue
    assert noy.tranche_due(P, set(), date(2026, 11, 17)) == 2
    assert noy.tranche_due(P, {1, 2, 3, 4}, date(2026, 12, 7)) is None


def test_tranche_1_sgov_dbc_complets_et_25_pct_du_reste():
    o = _par_ligne(noy.plan_tranche(P, _etat(), "base", 1))
    assert o["SGOV"].montant == pytest.approx(12_500)
    assert o["DBC"].montant == pytest.approx(5_000)
    assert o["SPY"].montant == pytest.approx(3_750)      # 25 % de 15 000
    assert o["QQQ"].montant == pytest.approx(625)
    assert o["IEF"].montant == pytest.approx(1_500)
    assert o["GLD"].montant == pytest.approx(1_250)
    assert all(x.sens == "buy" and x.notionnel is not None for x in o.values())   # fractionnaire


def test_positions_existantes_comptent_dans_leurs_lignes():
    # DCA (SPY 450 $, QQQ 300 $) et GLD migré (8 parts) comptent ; VT jamais touché
    e = _etat(quantites={"SPY": 450 / 733, "QQQ": 300 / 647, "GLD": 8, "VT": 250 / 151.4})
    o = _par_ligne(noy.plan_tranche(P, e, "base", 1))
    assert o["SPY"].montant == pytest.approx((15_000 - 450) / 4)
    assert o["GLD"].montant == pytest.approx((5_000 - 3_000) / 4)
    assert "VT" not in o


def test_quatre_tranches_atteignent_la_cible():
    e = _etat()
    faites = set()
    for k, jour in enumerate(P.tranches, 1):
        action, info = noy.action_du_jour(P, {"tranches_faites": sorted(faites)}, jour)
        assert action == "tranche" and info["k"] == k
        for o in noy.planifier(P, action, info, e, "base"):
            e.quantites[o.symbole] = e.quantites.get(o.symbole, 0) + o.montant / o.prix
            e.cash -= o.montant
        faites.add(k)
    for ligne, poids in P.cibles["base"].items():
        assert e.valeur(ligne) / e.valeur_nette == pytest.approx(poids, abs=1e-6)


def test_tranches_manquees_rattrapees_d_un_coup():
    o = _par_ligne(noy.plan_tranche(P, _etat(), "base", 2, derniere_faite=0))
    assert o["SPY"].montant == pytest.approx(7_500)      # 2/4 de l'écart


def test_tranche_ne_vend_jamais():
    e = _etat(quantites={"QQQ": 4_000 / 647})            # 8 % pour 5 % visés
    assert "QQQ" not in _par_ligne(noy.plan_tranche(P, e, "base", 1))


def test_parts_entieres_sur_ibkr():
    e = _etat("ibkr", fractionnaire=False)
    o = _par_ligne(noy.plan_tranche(P, e, "base", 1))
    assert o["SGOV"].symbole == "XEON.DE" and o["SGOV"].quantite == 82
    assert o["SPY"].quantite == 5 and o["SPY"].montant == pytest.approx(5 * 719.88)
    for x in o.values():
        assert float(x.quantite).is_integer() and x.notionnel is None


def test_pas_d_ordre_sous_100():
    e = _etat(quantites={"SPY": (15_000 - 300) / 733})   # écart de 300 → tranche de 75 $
    assert "SPY" not in _par_ligne(noy.plan_tranche(P, e, "base", 1))


def test_achats_bornes_au_cash_hors_reserve():
    e = _etat(cash=10_000, reserve=4_250)
    ordres = noy.plan_tranche(P, e, "base", 1)
    assert sum(o.montant for o in ordres) <= 10_000 - 4_250 + 1e-6
    assert any(o.remarque == "réduit au cash disponible" for o in ordres)


def test_ligne_exclue_sautee():
    e = _etat("ibkr", fractionnaire=False, exclues={"IEF"})
    assert "IEF" not in _par_ligne(noy.plan_tranche(P, e, "base", 1))


# ── Rééquilibrage et bandes ───────────────────────────────────────────────────

def _a_la_cible(**ecarts):
    q = {}
    for ligne, poids in P.cibles["base"].items():
        q[ligne] = (poids + ecarts.get(ligne, 0.0)) * 50_000 / PRIX_US[ligne]
    return _etat(quantites=q)


def test_bande_seules_les_lignes_hors_bande():
    e = _a_la_cible(SPY=-0.04, QQQ=+0.01, SGOV=+0.035)
    ordres = noy.plan_reequilibrage(P, e, "base", bande=P.bande, motif="mensuel")
    o = _par_ligne(ordres)
    assert set(o) == {"SPY", "SGOV"}                      # QQQ à +1 pt : dans la bande
    assert o["SPY"].sens == "buy" and o["SPY"].montant == pytest.approx(2_000, rel=1e-6)
    assert o["SGOV"].sens == "sell" and o["SGOV"].montant == pytest.approx(1_750, rel=1e-6)
    assert ordres[0].sens == "sell"                        # ventes d'abord


def test_bande_exactement_3_points_pas_d_ordre():
    e = _a_la_cible(SPY=-0.03)
    assert noy.plan_reequilibrage(P, e, "base", bande=0.03, motif="m") == []


def test_reequilibrage_ne_vend_jamais_hors_univers():
    e = _a_la_cible()
    e.quantites.update({"VT": 2.0, "NVDA": 15.0, "TTE.PA": 36.0})
    e.prix.update({"NVDA": 186.0, "TTE.PA": 82.0})
    for bande in (0.0, 0.03):
        syms = {o.symbole for o in noy.plan_reequilibrage(P, e, "base", bande=bande, motif="m")}
        assert not syms & {"VT", "NVDA", "TTE.PA"}


def test_escalade_pendant_la_montee_ventes_et_sgov_seulement():
    e = _a_la_cible()                                     # cibles base atteintes
    o = _par_ligne(noy.planifier(P, "defensif", {}, e, "escalade"))
    assert o["SPY"].sens == "sell" and o["QQQ"].sens == "sell"
    assert o["SGOV"].sens == "buy"
    assert set(o) == {"SPY", "QQQ", "SGOV"}


def test_actions_du_jour():
    jour = date(2026, 12, 1)
    assert noy.action_du_jour(P, {"tranches_faites": [1, 2], "reequilibrage_regime": True},
                              jour)[0] == "defensif"
    assert noy.action_du_jour(P, {"tranches_faites": [1, 2, 3, 4], "reequilibrage_regime": True},
                              jour)[0] == "regime"
    assert noy.action_du_jour(P, {"tranches_faites": [1, 2, 3, 4],
                                  "dernier_reequilibrage": "2026-11"}, jour) == ("mensuel", {"mois": "2026-12"})
    assert noy.action_du_jour(P, {"tranches_faites": [1, 2, 3, 4],
                                  "dernier_reequilibrage": "2026-12"}, jour)[0] == "rien"
    # pas de rééquilibrage mensuel avant la fin de la montée en charge
    assert noy.action_du_jour(P, {"tranches_faites": [1]}, date(2026, 11, 12))[0] == "rien"


def test_derniere_tranche_vaut_reequilibrage_du_mois(tmp_path):
    e = noy.EtatNoyau(tmp_path / "noyau.json")
    e.terminer("alpaca", "tranche", {"k": 4, "derniere": 3, "n": 4}, date(2026, 11, 30))
    assert noy.action_du_jour(P, e.compte("alpaca"), date(2026, 11, 30))[0] == "rien"
    assert noy.action_du_jour(P, e.compte("alpaca"), date(2026, 12, 1))[0] == "mensuel"


# ── État persistant ───────────────────────────────────────────────────────────

def test_etat_persistant_ligne_par_ligne(tmp_path):
    f = tmp_path / "noyau.json"
    e = noy.EtatNoyau(f)
    e.noter_ligne("alpaca", "tranche-1", "SPY", "envoyé")
    e2 = noy.EtatNoyau(f)                                  # « redémarrage »
    assert e2.statut_ligne("alpaca", "tranche-1", "SPY") == "envoyé"
    assert e2.statut_ligne("alpaca", "tranche-1", "QQQ") is None
    e2.terminer("alpaca", "tranche", {"k": 1, "n": 4}, date(2026, 11, 9))
    assert noy.EtatNoyau(f).compte("alpaca")["tranches_faites"] == [1]


def test_changement_de_regime_persiste(tmp_path):
    e = noy.EtatNoyau(tmp_path / "noyau.json")
    e.changer_regime("escalade", "Escalade : VIX 30.0 ≥ 28", datetime(2026, 11, 12, tzinfo=timezone.utc))
    e2 = noy.EtatNoyau(tmp_path / "noyau.json")
    assert e2.regime == "escalade"
    assert e2.compte("alpaca")["reequilibrage_regime"] and e2.compte("ibkr")["reequilibrage_regime"]
    assert e2.data["regime"]["historique"][-1]["de"] == "base"


# ── Branchement dans le bot ───────────────────────────────────────────────────

def _bot(tmp_path, monkeypatch, *, etat=None):
    import ml_bot
    from exploitation.limites import GardeFous, Limites
    from ml import strategy as strat
    from ml.positions_book import PositionsBook

    b = ml_bot.MLBot.__new__(ml_bot.MLBot)
    b.cfg, b.dry_run = CFG, False
    b.params = strat.StrategyParams.from_config(CFG)
    b.sizing = strat.SizingParams.from_config(CFG)
    b.noyau_params = P
    b.etat_noyau = etat or noy.EtatNoyau(tmp_path / "noyau.json")
    b._regime_noyau = b.etat_noyau.regime
    b.book = PositionsBook(tmp_path / "book.json")
    b._once_marks, b._protect_checked = {}, {}
    b.alerts = MagicMock()
    b.engine = MagicMock()
    b.engine.alpaca.est_fractionnable.return_value = True
    b.engine.ordre_simple.return_value = {"status": "accepted", "id": "o1"}
    b.garde_fous = GardeFous(Limites(), fichier=tmp_path / "garde_fous.json")
    b._brokers_ok = {"alpaca"}
    b._broker_equity = {"alpaca": 50_000.0, "ibkr": 0.0}
    b._broker_cash = {"alpaca": 50_000.0, "ibkr": 0.0}
    b._expo = {"alpaca": 0.0, "ibkr": 0.0}
    b.suivi = None
    monkeypatch.setattr(b, "_market_open", lambda t: True)
    monkeypatch.setattr(b, "_prix_noyau", lambda s: {**PRIX_US, **PRIX_EU}.get(s))
    monkeypatch.setattr(b, "_system_alert", MagicMock())
    return b


LUNDI = datetime(2026, 11, 9, 15, 0, tzinfo=timezone.utc)


def test_tranche_envoyee_puis_jamais_rejouee(tmp_path, monkeypatch):
    b = _bot(tmp_path, monkeypatch)
    b._cycle_noyau(LUNDI, [])
    envoyes = [c.args[0] for c in b.engine.ordre_simple.call_args_list]
    assert set(envoyes) == {"SPY", "QQQ", "IEF", "GLD", "DBC", "SGOV"}
    assert b.garde_fous.etat["ordres"] == 6
    assert b.alerts.notifier.call_args[0][0].startswith("🧱 Noyau ALPACA")
    # redémarrage : nouvel état lu sur disque, nouveau bot → rien n'est renvoyé
    b2 = _bot(tmp_path, monkeypatch, etat=noy.EtatNoyau(tmp_path / "noyau.json"))
    b2._cycle_noyau(LUNDI.replace(hour=16), [])
    b2.engine.ordre_simple.assert_not_called()
    assert b2.etat_noyau.compte("alpaca")["tranches_faites"] == [1]


def test_redemarrage_au_milieu_d_une_tranche(tmp_path, monkeypatch):
    e = noy.EtatNoyau(tmp_path / "noyau.json")
    e.noter_ligne("alpaca", "tranche-1", "SPY", "envoyé")     # envoyé avant le plantage
    e.noter_ligne("alpaca", "tranche-1", "SGOV", "envoyé")
    b = _bot(tmp_path, monkeypatch, etat=e)
    b._cycle_noyau(LUNDI, [])
    envoyes = {c.args[0] for c in b.engine.ordre_simple.call_args_list}
    assert envoyes == {"QQQ", "IEF", "GLD", "DBC"}


def test_limite_noyau_bloque_sgov_sans_la_limite_dediee(tmp_path, monkeypatch):
    from exploitation.limites import GardeFous, Limites
    b = _bot(tmp_path, monkeypatch)
    b.garde_fous = GardeFous(Limites(position_noyau_pct=0.10), fichier=tmp_path / "g.json")
    b._cycle_noyau(LUNDI, [])
    envoyes = {c.args[0] for c in b.engine.ordre_simple.call_args_list}
    assert "SGOV" not in envoyes and "SPY" in envoyes
    assert "refusé" in b.etat_noyau.statut_ligne("alpaca", "tranche-1", "SGOV")
    assert "LIMITE_POSITION_NOYAU_PCT" in b.alerts.notifier.call_args[0][1]


def test_simulation_n_envoie_rien_et_ne_marque_rien(tmp_path, monkeypatch):
    b = _bot(tmp_path, monkeypatch)
    b.dry_run = True
    b._cycle_noyau(LUNDI, [])
    b.engine.ordre_simple.assert_not_called()
    assert b.etat_noyau.compte("alpaca")["tranches_faites"] == []


def test_marche_ferme_rien(tmp_path, monkeypatch):
    b = _bot(tmp_path, monkeypatch)
    monkeypatch.setattr(b, "_market_open", lambda t: False)
    b._cycle_noyau(LUNDI, [])
    b.engine.ordre_simple.assert_not_called()


def test_echec_reseau_reessaye_puis_abandonne(tmp_path, monkeypatch):
    b = _bot(tmp_path, monkeypatch)
    b.engine.ordre_simple.side_effect = RuntimeError("réseau")
    for _ in range(3):
        b._cycle_noyau(LUNDI, [])
    assert b.etat_noyau.statut_ligne("alpaca", "tranche-1", "SPY").startswith("échec")
    assert b.etat_noyau.compte("alpaca")["tranches_faites"] == [1]


def test_contrat_ibkr_non_resolu_ligne_sautee_et_alerte(tmp_path, monkeypatch):
    b = _bot(tmp_path, monkeypatch)
    b.TRADE_IBKR = True
    b._noyau_ibkr = None
    b.engine.ibkr.devise_base.return_value = "EUR"
    b.engine.ibkr.verifier_contrats.side_effect = lambda ts: {
        t: ("contrat non résolu" if t == "BTMA.AS" else None) for t in ts}
    b._brokers_ok = {"ibkr"}
    b._broker_equity = {"alpaca": 0.0, "ibkr": 50_000.0}
    b._broker_cash = {"alpaca": 0.0, "ibkr": 50_000.0}
    b._cycle_noyau(LUNDI.replace(hour=9), [])
    envoyes = {c.args[0] for c in b.engine.ordre_simple.call_args_list}
    assert "BTMA.AS" not in envoyes and "XEON.DE" in envoyes
    assert b._system_alert.call_args_list[0][0][0] == "⚠️ Contrats IBKR non résolus"
    for c in b.engine.ordre_simple.call_args_list:              # parts entières
        assert float(c.kwargs["quantite"]).is_integer() and c.kwargs["notionnel"] is None


def test_devise_ibkr_inattendue_noyau_ibkr_coupe(tmp_path, monkeypatch):
    b = _bot(tmp_path, monkeypatch)
    b.TRADE_IBKR = True
    b._noyau_ibkr = None
    b.engine.ibkr.devise_base.return_value = "USD"
    b._brokers_ok = {"ibkr"}
    b._broker_equity = {"alpaca": 0.0, "ibkr": 50_000.0}
    b._cycle_noyau(LUNDI.replace(hour=9), [])
    b.engine.ordre_simple.assert_not_called()
    assert b._system_alert.call_args[0][0] == "⚠️ Noyau IBKR désactivé"


def test_noms_ibkr_resolus_avant_la_lecture_des_positions(tmp_path, monkeypatch):
    """Fausse alerte « positions inconnues » du 12/11/2026 : au premier cycle, les
    positions étaient lues avant que les contrats du noyau ne soient résolus."""
    b = _bot(tmp_path, monkeypatch)
    b.TRADE_IBKR, b._noyau_ibkr, b.iteration = True, None, 1
    ordre = []
    b.engine.ibkr.devise_base.return_value = "EUR"
    b.engine.ibkr.verifier_contrats.side_effect = lambda ts: ordre.append("contrats") or {t: None for t in ts}
    monkeypatch.setattr(b, "_get_account_state", lambda: ordre.append("positions") or (None, []))
    b.engine._ibkr.is_connected.return_value = False
    b._run_cycle({})
    assert ordre == ["positions"]                    # IBKR injoignable : rien n'est tenté
    b.engine._ibkr.is_connected.return_value = True
    b._run_cycle({})
    b._run_cycle({})
    assert ordre == ["positions", "contrats", "positions", "positions"]   # une seule résolution


# ── Migration unique ──────────────────────────────────────────────────────────

def _registre_du_serveur(book):
    book.add("GLD", broker="alpaca", qty=8, entry_price=370.72, stop=341.06, take=430.04,
             entry_date="2026-11-04")
    book.add("NVDA", broker="alpaca", qty=15, entry_price=189.24, stop=174.10, take=219.51,
             entry_date="2026-11-05")
    book.add("AVGO", broker="alpaca", qty=6, entry_price=313.55, stop=288.47, take=363.72,
             entry_date="2026-11-05")
    for t in ("GLD", "NVDA", "AVGO"):            # entrées d'avant le champ « modele »
        e = book.get(t)
        e.pop("modele"), e.pop("qty_commandee")
    book.save()


POSITIONS = [{"symbol": "GLD", "qty": 8, "current_price": 372.4, "market_value": 2979.2, "broker": "alpaca"},
             {"symbol": "NVDA", "qty": 15, "current_price": 186.7, "market_value": 2800.5, "broker": "alpaca"},
             {"symbol": "AVGO", "qty": 9, "current_price": 302.3, "market_value": 2720.7, "broker": "alpaca"}]


def test_migration_gld_unique_journalisee_idempotente(tmp_path, monkeypatch):
    b = _bot(tmp_path, monkeypatch)
    _registre_du_serveur(b.book)
    courtier = MagicMock()
    courtier.get_open_orders.return_value = []
    b.engine.route.return_value = courtier
    b._migrer(POSITIONS)
    courtier._cancel_orders_for.assert_called_once_with("GLD")
    assert "GLD" not in b.book.tickers()
    m = b.etat_noyau.migration_faite()
    assert m["GLD"]["statut"] == "migrée" and m["GLD"]["qty"] == 8
    assert m["PANX.PA"]["statut"] == "absente du registre"
    assert b.book.get("NVDA")["modele"] == "xgb"
    assert b.book.get("AVGO")["qty"] == 9 and b.book.get("AVGO")["qty_commandee"] == 9
    assert "_terminee" in m
    # une seconde fois : rien
    b._migrer(POSITIONS)
    courtier._cancel_orders_for.assert_called_once()
    assert b._system_alert.call_args_list[0][0][0] == "🔀 Migration vers le noyau"


def test_migration_attend_que_le_stop_soit_annule(tmp_path, monkeypatch):
    b = _bot(tmp_path, monkeypatch)
    _registre_du_serveur(b.book)
    courtier = MagicMock()
    courtier.get_open_orders.return_value = [{"side": "sell", "type": "stop"}]
    b.engine.route.return_value = courtier
    b._migrer(POSITIONS)
    assert "GLD" in b.book.tickers()                          # pas retiré tant que le stop vit
    assert "_terminee" not in b.etat_noyau.migration_faite()
    courtier.get_open_orders.return_value = []
    b._migrer(POSITIONS)
    assert "GLD" not in b.book.tickers()


def test_migration_attend_le_courtier_non_lu(tmp_path, monkeypatch):
    b = _bot(tmp_path, monkeypatch)
    b.book.add("PANX.PA", broker="ibkr", qty=37, entry_price=81.03, stop=74.55, take=93.99,
               entry_date="2026-11-05")
    b._migrer([])
    assert "PANX.PA" in b.book.tickers()
    assert "_terminee" not in b.etat_noyau.migration_faite()


def test_lignes_du_noyau_jamais_inconnues(tmp_path, monkeypatch):
    b = _bot(tmp_path, monkeypatch)
    b.__dict__["_reconcilies"] = set()
    b._reconcilier([{"symbol": "SGOV", "qty": 120, "broker": "alpaca"},
                    {"symbol": "XEON.DE", "qty": 82, "broker": "alpaca"}])
    assert not any("inconnue" in str(c) for c in b._system_alert.call_args_list)


# ── Ordres simples (moteur d'exécution) ───────────────────────────────────────

def test_ordre_simple_refuse_les_achats_si_interrupteur(monkeypatch):
    from exploitation import interrupteur
    from ml.execution_engine import ExecutionEngine
    eng = ExecutionEngine()
    eng._alpaca = MagicMock()
    eng._alpaca.passer_ordre_simple.return_value = {"id": "v1", "status": "accepted"}
    monkeypatch.setattr(interrupteur, "raison_arret", lambda: "fichier STOP")
    assert eng.ordre_simple("SPY", "buy", notionnel=1_000)["status"] == "refuse_arret"
    eng._alpaca.passer_ordre_simple.assert_not_called()
    eng.ordre_simple("SPY", "sell", notionnel=500)          # une vente reste permise
    eng._alpaca.passer_ordre_simple.assert_called_once()


def test_alpaca_ordre_simple_en_montant_fractionnaire():
    from ml.execution_engine import AlpacaBroker
    a = AlpacaBroker.__new__(AlpacaBroker)
    envoyes = []
    a._post = lambda path, payload: envoyes.append(payload) or {"id": "1"}
    a.passer_ordre_simple("SGOV", "buy", notionnel=12_500.004)
    a.passer_ordre_simple("VT", "sell", quantite=1.65)
    assert envoyes[0]["notional"] == "12500.0" and "qty" not in envoyes[0]
    assert envoyes[0]["time_in_force"] == "day" and envoyes[0]["client_order_id"].startswith("ml-noyau-SGOV")
    assert envoyes[1]["qty"] == "1.65" and "notional" not in envoyes[1]


def test_limite_dediee_au_noyau():
    from exploitation.limites import GardeFous, Limites
    lim = Limites.depuis_env({})
    assert lim.position_pct == 0.10 and lim.position_noyau_pct == 0.41
    assert Limites.depuis_env({"LIMITE_POSITION_NOYAU_PCT": "30"}).position_noyau_pct == 0.30
    gf = GardeFous(lim, fichier=Path(__import__("tempfile").mkdtemp()) / "g.json")
    lundi = datetime(2026, 11, 9, 15, tzinfo=timezone.utc)
    assert gf.verifier_entree(lundi, 12_500, 50_000, 0) is not None          # ML : > 10 %
    assert gf.verifier_entree(lundi, 20_000, 50_000, 0, noyau=True) is None  # SGOV 40 % en escalade
    assert "LIMITE_POSITION_NOYAU_PCT" in gf.verifier_entree(lundi, 21_000, 50_000, 0, noyau=True)


# ── Prévisualisation ─────────────────────────────────────────────────────────

def test_plan_sur_positions_fictives(capsys):
    fichier = RACINE / "tests" / "donnees" / "positions_contexte.json"
    assert noy.main(["--plan", "--positions", str(fichier), "--date", "2026-11-09"]) == 0
    sortie = capsys.readouterr().out
    assert "AUCUN ordre envoyé" in sortie
    assert "Migration : GLD 8 parts → noyau" in sortie
    assert "NVDA −9 (reste 5" in sortie and "GOOGL −7 (reste 3" in sortie
    assert "ACHAT SGOV" in sortie and "12 500" in sortie
    assert "ACHAT XEON.DE" in sortie and "82 parts" in sortie
    assert "Achats prévus ce jour : 12" in sortie
