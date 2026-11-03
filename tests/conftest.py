"""conftest.py — met la racine du projet (et tools/) sur sys.path AVANT la
collecte, pour tous les tests. Avant, chaque test comptait sur l'insert d'un
module collecté plus tôt dans l'ordre alphabétique : fragile (cassé en CI dès
qu'un test 'test_a*' importait un module racine)."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)


@pytest.fixture(autouse=True)
def _isole_fichiers_etat(tmp_path, monkeypatch):
    """Aucun test ne doit écrire les VRAIS fichiers d'état du bot.

    Incident du 08/07/2026 : test_market_regime mockait place_simple_order
    mais PAS log_trade → chaque run de pytest injectait ~10 faux ordres
    « DCA passif » (order_id='ok') dans le vrai trade_log.json. Les 100
    entrées du journal (dashboard, bilans) étaient de la pollution de tests.
    Ici on redirige les chemins d'état vers tmp_path pour TOUS les tests —
    un oubli de mock ne peut plus toucher les données réelles."""
    import trading_engine
    monkeypatch.setattr(trading_engine, "TRADE_LOG_FILE",
                        str(tmp_path / "trade_log.json"))
    monkeypatch.setattr(trading_engine, "AUTO_TRADE_FILE",
                        str(tmp_path / "auto_trade.json"))
    # Journal d'ordres du moteur ML + registre des positions ML (28/10/2026)
    from ml import execution_engine, positions_book
    monkeypatch.setattr(execution_engine, "TRADE_LOG_FILE", tmp_path / "ml_trades.json")
    monkeypatch.setattr(positions_book, "BOOK_FILE", tmp_path / "ml_positions.json")
    monkeypatch.setattr(positions_book, "ML_TRADES_FILE", tmp_path / "ml_trades.json")
    # Dossiers d'exploitation (11/2026) : fichier STOP, battement, marque
    # d'entraînement… jamais dans le vrai data/ ; variables du serveur neutralisées
    from exploitation import chemins
    monkeypatch.setattr(chemins, "DONNEES", tmp_path / "donnees")
    monkeypatch.setattr(chemins, "JOURNAUX", tmp_path / "journaux")
    for var in ("ARRET_ENTREES", "MODE_TRADING", "CONFIRMER_LIVE", "ENTRAINEMENT_HEURE"):
        monkeypatch.delenv(var, raising=False)
