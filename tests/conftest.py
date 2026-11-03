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
    for var in ("ARRET_ENTREES", "MODE_TRADING", "CONFIRMER_LIVE", "ENTRAINEMENT_HEURE",
                "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SIMULATION"):
        monkeypatch.delenv(var, raising=False)
    # Alertes : jamais de vrai Telegram depuis un test (client mis en cache vide)
    import ml.alert_system as _alertes
    monkeypatch.setattr(_alertes, "_tg_cache", {"tg": None})
    monkeypatch.setattr(_alertes, "_simulation", False)


@pytest.fixture
def bot_cycle(tmp_path, monkeypatch):
    """MLBot sans __init__, prêt pour _run_cycle : courtiers, données et
    régime simulés (aucun accès réseau). Compte Alpaca de 100 000 $."""
    from unittest.mock import MagicMock

    import ml.market_regime as mr
    import ml_bot
    from exploitation.limites import GardeFous, Limites
    from ml import strategy as strat
    from ml.positions_book import PositionsBook
    from ml.risk_manager import RiskManager

    b = ml_bot.MLBot.__new__(ml_bot.MLBot)
    b.cfg, b.dry_run = {}, False
    b.params = strat.load_params()
    b.models, b.last_train = {}, {}
    b._once_marks, b._signal_sent, b._protect_checked = {}, {}, {}
    b._stale_this_cycle = []
    b._rules = strat.regime_rules("normal", b.params)
    b.book = PositionsBook(tmp_path / "book.json")
    b.risk = RiskManager()
    b.alerts = MagicMock()
    b.engine = MagicMock()
    b.engine.ensure_protection.return_value = "ok"
    b.pipeline = MagicMock()
    b.fe = MagicMock()
    b.tracker = MagicMock()
    b.tracker.equity_curve.return_value = None
    b.tracker.check_allocation_drift.return_value = []
    b.garde_fous = GardeFous(Limites(), fichier=tmp_path / "garde_fous.json")
    b.iteration = 1
    b.etat_comptes = {"equite": {"alpaca": 100_000.0, "ibkr": 0.0},
                      "cash": {"alpaca": 50_000.0, "ibkr": 0.0},
                      "ok": {"alpaca"}, "positions": []}

    def _etat():
        e = b.etat_comptes
        b._broker_cash = dict(e["cash"])
        b._broker_equity = dict(e["equite"])
        b._brokers_ok = set(e["ok"])
        total = sum(e["equite"].values())
        return {"portfolio_value": total, "cash": sum(e["cash"].values())}, list(e["positions"])
    monkeypatch.setattr(b, "_get_account_state", _etat)
    monkeypatch.setattr(b, "_sync_book", MagicMock())
    for nom in ("_manage_exits", "_scan_pocket", "_maybe_dca", "_report_stale_data",
                "_system_alert"):
        monkeypatch.setattr(b, nom, MagicMock(return_value=[]))
    monkeypatch.setattr(b, "_fetch_macro_safe", lambda now=None: None)
    monkeypatch.setattr(b, "_get_open_order_tickers", lambda: set())
    monkeypatch.setattr(b, "_should_send_daily_report", lambda now: False)
    monkeypatch.setattr(mr, "get_regime", lambda: {
        "regime": "normal", "vix": 15.0, "allow_new": True, "prob_bonus": 0.0, "size_mult": 1.0})
    return b
