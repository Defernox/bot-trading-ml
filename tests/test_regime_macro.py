"""Régime macro du noyau (ml/regime_macro.py) : transitions, hystérésis,
désescalade manuelle, et effet dans le bot (message, ML coupé en escalade)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
import yaml

from ml import regime_macro as rm

RACINE = Path(__file__).resolve().parent.parent
CFG = yaml.safe_load((RACINE / "config" / "config.yaml").read_text(encoding="utf-8"))
S = rm.SeuilsRegime.from_config(CFG)


def _hist(brent, vix=18.0, taux=4.6):
    n = len(brent)
    idx = pd.bdate_range("2026-10-01", periods=n)
    def _serie(v):
        return list(v) if isinstance(v, (list, tuple)) else [v] * n
    return pd.DataFrame({"brent": _serie(brent), "vix": _serie(vix), "taux_10a": _serie(taux)},
                        index=idx)


def test_seuils_lus_dans_la_config():
    assert (S.brent_escalade, S.vix_escalade, S.taux10_escalade) == (120, 28, 5.25)
    assert (S.brent_sortie, S.vix_sortie, S.taux10_sortie, S.seances_sortie) == (110, 24, 5.0, 5)
    assert (S.brent_desescalade, S.seances_desescalade) == (85, 10)


@pytest.mark.parametrize("brent,vix,taux,attendu", [
    (121, 18, 4.6, True),       # Brent > 120
    (120, 18, 4.6, False),      # strictement au-dessus
    (99, 28, 4.6, True),        # VIX ≥ 28
    (99, 27.9, 4.6, False),
    (99, 18, 5.26, True),       # 10 ans > 5,25 %
    (99, 18, 5.25, False),
])
def test_declencheurs_d_escalade(brent, vix, taux, attendu):
    d = rm.evaluer("base", _hist([brent] * 3, vix, taux), False, S)
    assert (d.etat == "escalade") is attendu
    assert d.change is attendu
    if attendu:
        assert d.cause.startswith("Escalade : ")


def test_hysteresis_sortie_apres_5_seances():
    # Brent à 115 : plus de déclencheur, mais pas encore sous 110 → reste en escalade
    assert rm.evaluer("escalade", _hist([115] * 6), False, S).etat == "escalade"
    # 4 séances sous les seuils de sortie : pas assez
    assert rm.evaluer("escalade", _hist([115, 112, 105, 104, 103, 102]), False, S).etat == "escalade"
    # 5 séances d'affilée : sortie
    d = rm.evaluer("escalade", _hist([115, 105, 104, 103, 102, 101]), False, S)
    assert d.etat == "base" and d.change and "5 séances" in d.cause


def test_sortie_exige_les_trois_conditions():
    assert rm.evaluer("escalade", _hist([100] * 5, vix=25.0), False, S).etat == "escalade"
    assert rm.evaluer("escalade", _hist([100] * 5, taux=5.1), False, S).etat == "escalade"
    serie_cassee = _hist([100] * 5, vix=[20, 20, 25, 20, 20])
    assert rm.evaluer("escalade", serie_cassee, False, S).etat == "escalade"


def test_donnee_manquante_ne_fait_pas_sortir():
    h = _hist([100] * 5)
    h.iloc[2, 0] = np.nan
    assert rm.evaluer("escalade", h, False, S).etat == "escalade"
    assert rm.evaluer("base", pd.DataFrame(columns=list(rm.COLONNES)), False, S).etat == "base"


def test_desescalade_exige_fichier_et_10_seances():
    assert rm.evaluer("base", _hist([84] * 10), False, S).etat == "base"           # pas de fichier
    assert rm.evaluer("base", _hist([90] + [84] * 9), True, S).etat == "base"      # 9 séances
    d = rm.evaluer("base", _hist([84] * 10), True, S)
    assert d.etat == "desescalade" and d.change


def test_fin_de_desescalade_et_escalade_prioritaire():
    assert rm.evaluer("desescalade", _hist([84] * 10), True, S).etat == "desescalade"
    d = rm.evaluer("desescalade", _hist([84] * 10), False, S)
    assert d.etat == "base" and "retiré" in d.cause
    assert rm.evaluer("desescalade", _hist([84] * 9 + [125]), True, S).etat == "escalade"


def test_historique_quotidien_depuis_fetch_macro_features():
    # index = instants de disponibilité (UTC), plusieurs par jour, séries décalées
    idx = pd.DatetimeIndex(["2026-11-02 21:20", "2026-11-02 21:20", "2026-11-03 21:20",
                            "2026-11-04 13:00", "2026-11-04 21:20"], tz="UTC")
    macro = pd.DataFrame({"vix": [17.0, 17.0, 18.0, 18.0, 19.0],
                          "brent": [95.0, 95.0, 94.6, 94.6, 99.2],
                          "taux_10a": [4.9, 4.9, 4.9, 4.89, 4.89]}, index=idx)
    h = rm.historique_quotidien(macro)
    assert list(h.index.strftime("%Y-%m-%d")) == ["2026-11-02", "2026-11-03", "2026-11-04"]
    assert h.iloc[-1].to_dict() == {"brent": 99.2, "vix": 19.0, "taux_10a": 4.89}


def test_brent_et_taux_10a_dans_la_config_macro_mais_pas_dans_les_features():
    from ml.feature_engineering import FeatureEngineer
    mf = CFG["macro_features"]
    assert mf["brent"] == {"source": "yahoo", "symbol": "BZ=F"}
    assert mf["taux_10a"] == {"source": "fred", "series": "DGS10", "lag_sessions": 1}
    assert "brent" not in FeatureEngineer.MACRO_COLS and "brent" not in FeatureEngineer.FEATURE_COLS


# ── Dans le bot ───────────────────────────────────────────────────────────────

def _macro_escalade():
    idx = pd.date_range("2026-11-02 21:20", periods=6, freq="B", tz="UTC")
    return pd.DataFrame({"vix": [18, 19, 22, 25, 29, 30.0], "brent": [99.0] * 6,
                         "taux_10a": [4.9] * 6}, index=idx)


def test_bot_passe_en_escalade_message_et_etat(tmp_path, monkeypatch):
    from test_noyau import _bot
    b = _bot(tmp_path, monkeypatch)
    b._regime_macro(_macro_escalade(), datetime(2026, 11, 12, 15, tzinfo=timezone.utc), [])
    assert b._regime_noyau == "escalade"
    assert b.etat_noyau.regime == "escalade"
    assert b.etat_noyau.compte("alpaca")["reequilibrage_regime"]
    titre, texte = b.alerts.notifier.call_args[0][:2]
    assert titre == "🧭 Régime macro : base → escalade"
    assert "VIX 30.0 ≥ 28" in texte and "Aucune nouvelle entrée ML" in texte
    assert "VENTE SPY" in texte or "ACHAT SGOV" in texte or "aucun ordre" in texte
    # deuxième passage : pas de nouveau message
    b.alerts.notifier.reset_mock()
    b._regime_macro(_macro_escalade(), datetime(2026, 11, 12, 15, 5, tzinfo=timezone.utc), [])
    b.alerts.notifier.assert_not_called()


def test_bot_escalade_coupe_les_entrees_ml(bot_cycle, tmp_path):
    from ml import noyau as noy
    b = bot_cycle
    b.noyau_params = noy.ParamsNoyau.from_config(CFG)
    b.etat_noyau = noy.EtatNoyau(tmp_path / "noyau.json")
    b._regime_noyau = "escalade"
    b._cycle_noyau = MagicMock()
    b._regime_macro = MagicMock()
    b._run_cycle({"active_stocks": ["NVDA"]})
    b._manage_exits.assert_called_once()               # stops toujours gérés
    b._cycle_noyau.assert_called_once()                # noyau toujours actif
    b._scan_pocket.assert_not_called()                 # aucune entrée ML
    b._regime_noyau = "base"
    b._run_cycle({"active_stocks": ["NVDA"]})
    b._scan_pocket.assert_called_once()
