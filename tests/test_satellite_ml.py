"""Satellite ML (revue de novembre 2026) : Kelly réel, poches par modèle et par
compte (2 positions max), arbitrage d'un titre signalé par deux modèles,
réduction au plafond avec stop/objectif replacés, régression logistique du
rejeu, features relatives opt-in, registre (champ modele)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
import yaml

from ml import strategy as strat

RACINE = Path(__file__).resolve().parent.parent
CFG = yaml.safe_load((RACINE / "config" / "config.yaml").read_text(encoding="utf-8"))
SZ = strat.SizingParams.from_config(CFG)
NORMAL = {"size_mult": 1.0}


# ── Kelly ─────────────────────────────────────────────────────────────────────

def test_config_sizing_et_poches():
    assert SZ.kelly_reel and SZ.modeles == ["xgb", "logit"]
    assert SZ.kelly_fraction == 0.25 and SZ.plafond_position == 0.02 and SZ.seuil_reduction == 1.25
    x, l = SZ.poche("xgb"), SZ.poche("logit")
    assert (x.part, x.max_positions, x.avg_win, x.avg_loss) == (0.04, 2, 0.103, 0.054)
    assert (l.part, l.max_positions, l.avg_win, l.avg_loss) == (0.04, 2, 0.098, 0.059)
    assert strat.SizingParams.from_config({}).modeles == ["xgb"]       # historique


def test_kelly_reel_valeurs():
    # rejeu : 46 % de gagnants, +10,3 % / −5,4 % → quart de Kelly ≈ 4,4 %
    b = 0.103 / 0.054
    assert strat.kelly_reel(0.46, 0.103, 0.054, 0.25) == pytest.approx(0.25 * (0.46 - 0.54 / b))
    assert strat.kelly_reel(0.46, 0.103, 0.054, 0.25) == pytest.approx(0.0442, abs=1e-4)
    assert strat.kelly_reel(0.30, 0.103, 0.054, 0.25) == 0.0          # Kelly ≤ 0
    assert strat.kelly_reel(float("nan"), 0.103, 0.054, 0.25) == 0.0


def test_montant_plafonne_a_2_pct_sans_plancher():
    m, _ = strat.montant_entree_ml(capital=50_000, prob=0.65, modele="xgb", sz=SZ, rules=NORMAL,
                                   investi_modele=0, positions_modele=0)
    assert m == pytest.approx(1_000)                                 # plafond 2 %
    m, _ = strat.montant_entree_ml(capital=50_000, prob=0.37, modele="xgb", sz=SZ, rules=NORMAL,
                                   investi_modele=0, positions_modele=0)
    assert m == pytest.approx(50_000 * strat.kelly_reel(0.37, 0.103, 0.054, 0.25))   # < plafond
    assert m < 1_000
    m, r = strat.montant_entree_ml(capital=50_000, prob=0.30, modele="xgb", sz=SZ, rules=NORMAL,
                                   investi_modele=0, positions_modele=0)
    assert m == 0 and "Kelly ≤ 0" in r
    m, _ = strat.montant_entree_ml(capital=50_000, prob=0.65, modele="xgb", sz=SZ,
                                   rules={"size_mult": 0.6}, investi_modele=0, positions_modele=0)
    assert m == pytest.approx(600)                                   # stress


def test_plancher_supprime_en_kelly_reel_mais_garde_en_historique():
    from ml.risk_manager import RiskManager
    rm = RiskManager()
    ancien = rm.size_position("NVDA", "buy", 100.0, 50_000, win_prob=0.65)
    assert ancien.notional == pytest.approx(3_000)                   # 6 % : plancher/plafond d'origine
    nouveau = rm.size_position("NVDA", "buy", 100.0, 50_000, win_prob=0.65, target_notional=1_000)
    assert nouveau.notional == pytest.approx(1_000) and nouveau.qty == 10
    assert nouveau.stop_loss == ancien.stop_loss and nouveau.take_profit == ancien.take_profit


# ── Poches ────────────────────────────────────────────────────────────────────

def test_poche_limitee_a_2_positions_et_4_pct():
    m, r = strat.montant_entree_ml(capital=50_000, prob=0.8, modele="logit", sz=SZ, rules=NORMAL,
                                   investi_modele=2_000, positions_modele=2)
    assert m == 0 and "pleine" in r
    m, _ = strat.montant_entree_ml(capital=50_000, prob=0.8, modele="logit", sz=SZ, rules=NORMAL,
                                   investi_modele=1_500, positions_modele=1)
    assert m == pytest.approx(500)                                   # reste de la poche 4 %


def test_meme_titre_deux_modeles_une_seule_position():
    g = strat.arbitrer_signaux([
        {"ticker": "NVDA", "modele": "xgb", "prob": 0.70},
        {"ticker": "NVDA", "modele": "logit", "prob": 0.81},
        {"ticker": "AMD", "modele": "xgb", "prob": 0.90}])
    assert [x["ticker"] for x in g] == ["AMD", "NVDA"]               # meilleures probas d'abord
    nvda = g[1]
    assert [m for m, _ in nvda["modeles"]] == ["logit", "xgb"]


def _bot_signal(bot_cycle, monkeypatch, prob_xgb=0.80, prob_logit=0.70):
    """Bot en mode kelly_reel dont les deux modèles signalent NVDA."""
    import ml_bot
    b = bot_cycle
    b.cfg = CFG
    b.sizing = SZ
    monkeypatch.setattr(ml_bot, "data_health", lambda t, df: {"ok": True})
    b.pipeline.fetch_ohlcv.return_value = pd.DataFrame(
        {"close": [200.0] * 250}, index=pd.date_range("2025-11-04", periods=250, freq="B", tz="UTC"))
    b.fe.build_feature_matrix.return_value = (pd.DataFrame({"a": [1.0, 2.0]}), pd.Series([0, 1]))
    b.fe.latest_features.return_value = pd.DataFrame({"a": [1.5]})
    modeles = {"xgb": MagicMock(), "logit": MagicMock()}
    modeles["xgb"].predict_latest.return_value = (1, prob_xgb)
    modeles["logit"].predict_latest.return_value = (1, prob_logit)
    monkeypatch.setattr(b, "_get_or_train_model", lambda t, X, y, m="xgb": modeles[m])
    monkeypatch.setattr(b, "_live_price", lambda t, c: 200.0)
    monkeypatch.setattr(b, "_price_matrix", lambda tickers: None)
    monkeypatch.setattr(b, "_market_open", lambda t: True)
    b._brokers_ok = {"alpaca"}
    b._broker_equity = {"alpaca": 50_000.0, "ibkr": 0.0}
    b._cycle_budget = {"alpaca": 30_000.0, "ibkr": 0.0}
    b._cycle_orders = 0
    b._expo = {"alpaca": 0.0, "ibkr": 0.0}
    b.engine.execute_signal.return_value = {"status": "submitted", "entry_price": 200.0,
                                            "order_id": "x", "broker": "alpaca"}
    from ml.journal_signaux import JournalSignaux
    from exploitation import chemins
    b.journal = JournalSignaux(chemins.DONNEES)
    return b


def _traiter(b, ticker="NVDA"):
    from ml.risk_manager import RiskState
    rs = RiskState(capital_total=50_000, cash_available=30_000, deployed=0, exposure_pct=0,
                   drawdown_current=0)
    return b._process_ticker(ticker, "active_stocks", None, rs, set())


def test_une_position_attribuee_a_la_plus_forte_proba(bot_cycle, monkeypatch):
    b = _bot_signal(bot_cycle, monkeypatch)
    assert _traiter(b) is not None
    order = b.engine.execute_signal.call_args[0][0]
    assert order.notional == pytest.approx(1_000) and order.qty == 5       # 2 % de 50 000
    assert b.book.get("NVDA")["modele"] == "xgb"
    j = b.journal.signaux.df().set_index("modele")
    assert j.loc["xgb", "execute"] == "oui"
    assert j.loc["logit", "execute"] == "non" and "attribué à xgb" in j.loc["logit", "motif"]
    assert len(b.journal.previsions.df()) == 2


def test_poche_pleine_repli_sur_l_autre_modele(bot_cycle, monkeypatch):
    b = _bot_signal(bot_cycle, monkeypatch)
    for t in ("AAPL", "AMD"):
        b.book.add(t, broker="alpaca", qty=3, entry_price=300, stop=276, take=348,
                   entry_date="2026-11-05", modele="xgb")
    assert _traiter(b) is not None
    assert b.book.get("NVDA")["modele"] == "logit"
    j = b.journal.signaux.df().set_index("modele")
    assert j.loc["xgb", "execute"] == "non" and j.loc["logit", "execute"] == "oui"


def test_deux_poches_pleines_aucun_achat_et_journal(bot_cycle, monkeypatch):
    b = _bot_signal(bot_cycle, monkeypatch)
    for t, m in (("AAPL", "xgb"), ("AMD", "xgb"), ("AVGO", "logit"), ("META", "logit")):
        b.book.add(t, broker="alpaca", qty=3, entry_price=300, stop=276, take=348,
                   entry_date="2026-11-05", modele=m)
    assert _traiter(b) is None
    b.engine.execute_signal.assert_not_called()
    j = b.journal.signaux.df()
    assert set(j["execute"]) == {"non"} and j["motif"].str.contains("pleine").all()


def test_poches_comptees_par_compte(bot_cycle, monkeypatch):
    b = _bot_signal(bot_cycle, monkeypatch)
    for t in ("MC.PA", "TTE.PA"):                       # 2 positions xgb… sur IBKR
        b.book.add(t, broker="ibkr", qty=2, entry_price=400, stop=368, take=464,
                   entry_date="2026-11-05", modele="xgb")
    assert _traiter(b) is not None
    assert b.book.get("NVDA")["modele"] == "xgb"        # la poche xgb d'Alpaca est vide


# ── Réduction au plafond ──────────────────────────────────────────────────────

def test_quantite_a_vendre():
    assert strat.quantite_a_vendre(15, 186.73, 49_217.47, SZ) == 10      # NVDA → 5 parts ≈ 934 $
    assert strat.quantite_a_vendre(10, 284.29, 49_217.47, SZ) == 7       # GOOGL → 3 parts
    assert strat.quantite_a_vendre(4, 300.0, 50_000, SZ) == 0            # 1 200 ≤ 1,25 × 1 000
    assert strat.quantite_a_vendre(2, 1_100.0, 50_000, SZ) == 1          # 1 part tolérée
    assert strat.quantite_a_vendre(15, 186.73, 49_217.47, strat.SizingParams()) == 0   # historique


def test_bot_ramene_au_plafond_et_replace_la_protection(bot_cycle, monkeypatch):
    b = bot_cycle
    b.sizing = SZ
    monkeypatch.setattr(b, "_market_open", lambda t: True)
    b._brokers_ok = {"alpaca"}
    b._broker_equity = {"alpaca": 49_217.47}
    b.book.add("NVDA", broker="alpaca", qty=15, entry_price=189.24, stop=174.10, take=219.51,
               entry_date="2026-11-05")
    b._reduire_au_plafond({"NVDA": 186.73})
    entree, vend = b.engine.reduire_position.call_args[0][:2]
    assert vend == 10 and entree["stop"] == 174.10 and entree["take"] == 219.51
    assert b.book.get("NVDA")["qty"] == 5 and b.book.get("NVDA")["qty_commandee"] == 5
    assert b._system_alert.call_args[0][0] == "✂️ Position ramenée au plafond"
    b.engine.reduire_position.reset_mock()
    b._reduire_au_plafond({"NVDA": 186.73})             # cycle suivant : rien de plus
    b.engine.reduire_position.assert_not_called()


def test_reduction_attend_l_ouverture(bot_cycle, monkeypatch):
    b = bot_cycle
    b.sizing = SZ
    monkeypatch.setattr(b, "_market_open", lambda t: False)
    b._brokers_ok = {"alpaca"}
    b._broker_equity = {"alpaca": 50_000.0}
    b.book.add("GOOGL", broker="alpaca", qty=10, entry_price=289.65, stop=266.48, take=336.0,
               entry_date="2026-11-04")
    b._reduire_au_plafond({"GOOGL": 284.29})
    b.engine.reduire_position.assert_not_called()
    assert b.book.get("GOOGL")["qty"] == 10


def test_alpaca_reduction_annule_vend_puis_repose_aux_memes_prix(monkeypatch):
    from ml.execution_engine import AlpacaBroker
    a = AlpacaBroker.__new__(AlpacaBroker)
    a._cancel_orders_for = MagicMock()
    a.get_open_orders = MagicMock(return_value=[])
    envoyes = []
    a._post = lambda path, payload: envoyes.append(payload) or {"id": str(len(envoyes))}
    a.reduire_position("NVDA", 10, 5, 174.10, 219.51)
    a._cancel_orders_for.assert_called_once_with("NVDA")
    vente, oco = envoyes
    assert vente["side"] == "sell" and vente["qty"] == "10" and vente["type"] == "market"
    assert oco["order_class"] == "oco" and oco["qty"] == "5"
    assert oco["stop_loss"]["stop_price"] == "174.1" and oco["take_profit"]["limit_price"] == "219.51"
    assert oco["time_in_force"] == "gtc"


def test_alpaca_reduction_reportee_si_le_stop_reste_ouvert(monkeypatch):
    from ml import execution_engine as ee
    a = ee.AlpacaBroker.__new__(ee.AlpacaBroker)
    a._cancel_orders_for = MagicMock()
    a.get_open_orders = MagicMock(return_value=[{"side": "sell"}])
    a._post = MagicMock()
    monkeypatch.setattr(ee.time, "sleep", lambda s: None)
    t = iter(range(0, 1000, 5))
    monkeypatch.setattr(ee.time, "monotonic", lambda: next(t))
    with pytest.raises(RuntimeError):
        a.reduire_position("NVDA", 10, 5, 174.10, 219.51)
    a._post.assert_not_called()                          # jamais de vente sans stop annulé


def test_ibkr_reduction_vend_puis_repose_oca():
    from ml.execution_engine import IBKRBroker
    ib = MagicMock()
    ib.isConnected.return_value = True
    ib.openTrades.return_value = []
    br = IBKRBroker(ib=ib, mode="paper")
    br._connected = True
    br._round_to_tick = lambda c, p: p
    br.reduire_position("MC.PA", 5, 2, 382.95, 482.85)
    ordres = [c.args[1] for c in ib.placeOrder.call_args_list]
    assert ordres[0].action == "SELL" and ordres[0].totalQuantity == 5
    stop, objectif = ordres[1], ordres[2]
    assert stop.totalQuantity == 2 and stop.auxPrice == 382.95
    assert objectif.totalQuantity == 2 and objectif.lmtPrice == 482.85
    assert stop.ocaGroup == objectif.ocaGroup and stop.tif == "GTC"


# ── Régression logistique du rejeu ────────────────────────────────────────────

def test_logit_identique_au_pipeline_du_rejeu():
    from sklearn.feature_selection import SelectKBest, f_classif
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler

    from ml.ml_model import MLModel
    rng = np.random.default_rng(3)
    X = pd.DataFrame(rng.normal(size=(400, 30)), columns=[f"f{i}" for i in range(30)])
    y = pd.Series((X["f0"] + rng.normal(size=400) > 0).astype(int))
    m = MLModel(model_type="logit").train(X, y)
    rejeu = Pipeline([("scaler", StandardScaler()),
                      ("selector", SelectKBest(f_classif, k=min(20, X.shape[1]))),
                      ("model", LogisticRegression(max_iter=2000, C=1.0))])
    rejeu.fit(X.values.astype(float), y.values.astype(int))
    np.testing.assert_allclose(m.predict(X)[1], rejeu.predict_proba(X.values)[:, 1], atol=1e-12)
    assert m.model_type == "logit" and m.feature_importance()


def test_logit_sauve_et_recharge(tmp_path, monkeypatch):
    from ml import ml_model
    monkeypatch.setattr(ml_model, "MODELS_DIR", tmp_path)
    rng = np.random.default_rng(4)
    X = pd.DataFrame(rng.normal(size=(200, 5)), columns=list("abcde"))
    y = pd.Series((X["a"] > 0).astype(int))
    ml_model.MLModel(model_type="logit").train(X, y).save("NVDA")
    assert (tmp_path / "NVDA_logit.joblib").exists() and (tmp_path / "NVDA_xgb.joblib").exists() is False
    assert ml_model.MLModel.load("NVDA", "logit").model_type == "logit"


def test_modele_incompatible_reentraine_sans_planter(bot_cycle, tmp_path, monkeypatch):
    from ml import ml_model
    import ml_bot
    monkeypatch.setattr(ml_model, "MODELS_DIR", tmp_path)
    monkeypatch.setattr(ml_bot, "MODELS_DIR", tmp_path)
    b = bot_cycle
    b._heure_entrainement = None
    rng = np.random.default_rng(5)
    X_ancien = pd.DataFrame(rng.normal(size=(120, 3)), columns=["a", "b", "c"])
    y = pd.Series((X_ancien["a"] > 0).astype(int))
    ml_model.MLModel(model_type="logit").train(X_ancien, y).save("NVDA")
    X_neuf = X_ancien.assign(rel_ret_5d=0.01)
    m = b._get_or_train_model("NVDA", X_neuf, y, "logit")
    assert list(m.feature_names_in) == ["a", "b", "c", "rel_ret_5d"]
    assert b._system_alert.call_args[0][0] == "🔁 Modèles incompatibles"


# ── Features relatives (opt-in) ───────────────────────────────────────────────

def _prix(graine, n=400, tz="UTC"):
    rng = np.random.default_rng(graine)
    idx = pd.bdate_range("2024-01-01", periods=n, tz=tz)
    c = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.015, n)))
    return pd.DataFrame({"open": c, "high": c * 1.01, "low": c * 0.99, "close": c,
                         "volume": 1e6}, index=idx)


def test_features_relatives_desactivees_par_defaut():
    from ml.feature_engineering import FeatureEngineer, contexte_relatif
    fe = FeatureEngineer()
    assert fe.relatives is False and CFG["strategy"]["features"]["relatives"] is False
    df, spy = _prix(1), _prix(2)
    ctx = contexte_relatif("NVDA", spy["close"], {"NVDA": df["close"], "AMD": _prix(3)["close"]})
    X1, _ = fe.build_feature_matrix(df, None, ticker="NVDA", contexte=ctx)
    X0, _ = fe.build_feature_matrix(df, None, ticker="NVDA")
    pd.testing.assert_frame_equal(X0, X1)                      # option à false : aucun effet


def test_features_relatives_actives():
    from ml.feature_engineering import FeatureEngineer, contexte_relatif
    fe = FeatureEngineer()
    fe.relatives = True
    df, spy, amd = _prix(1), _prix(2), _prix(3)
    ctx = contexte_relatif("NVDA", spy["close"], {"NVDA": df["close"], "AMD": amd["close"]})
    X, _ = fe.build_feature_matrix(df, None, ticker="NVDA", contexte=ctx)
    assert list(X.columns[-4:]) == FeatureEngineer.RELATIVE_COLS
    d = X.index[-1]
    r_t = df["close"].loc[d] / df["close"].shift(20).loc[d] - 1
    r_i = spy["close"].loc[d] / spy["close"].shift(20).loc[d] - 1
    assert X.loc[d, "rel_ret_20d"] == pytest.approx(r_t - r_i)
    assert set(X["rang_univers"].dropna().unique()) <= {0.5, 1.0}     # 2 titres : rang 0,5 ou 1
    live = fe.latest_features(df, None, ticker="NVDA", contexte=ctx)
    assert list(live.columns) == list(X.columns)
    # sans contexte (cas du rejeu du mémoire) : features d'origine, même option active
    X_rejeu, _ = fe.build_feature_matrix(df, None)
    assert list(X_rejeu.columns) == [c for c in FeatureEngineer.FEATURE_COLS if c in X_rejeu.columns]


def test_indice_de_reference():
    from ml.feature_engineering import indice_de_reference
    assert indice_de_reference("NVDA") == "SPY" and indice_de_reference("MC.PA") == "^FCHI"


# ── Univers et registre ───────────────────────────────────────────────────────

def test_univers_ml_sans_etf():
    u = CFG["universes"]
    assert u["passive_etf"] == []
    for etf in ("SPY", "QQQ", "GLD", "IWDA.AS", "PANX.PA"):
        assert etf not in u["us_stocks"] + u["cac40"]
    assert CFG["dca"]["enabled"] is False


def test_registre_modele_et_remplissage_partiel(tmp_path):
    from ml.positions_book import PositionsBook
    b = PositionsBook(tmp_path / "b.json")
    b.add("NVDA", broker="alpaca", qty=9, entry_price=200, stop=184, take=232,
          entry_date="2026-11-09", modele="logit")
    assert b.get("NVDA")["modele"] == "logit" and b.get("NVDA")["qty_commandee"] == 9
    b.reconcile([{"symbol": "NVDA", "qty": 6, "broker": "alpaca"}], brokers_ok={"alpaca"})
    assert b.get("NVDA")["qty"] == 6                          # remplissage partiel
    b.reconcile([{"symbol": "NVDA", "qty": 9, "broker": "alpaca"}], brokers_ok={"alpaca"})
    assert b.get("NVDA")["qty"] == 9                          # le reste arrive : recalé
    b.reconcile([{"symbol": "NVDA", "qty": 12, "broker": "alpaca"}], brokers_ok={"alpaca"})
    assert b.get("NVDA")["qty"] == 9                          # jamais au-delà de l'ordre
    assert PositionsBook.modele_de({"ticker": "X"}) == "xgb"
