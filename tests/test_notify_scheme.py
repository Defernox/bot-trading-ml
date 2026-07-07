"""Tests du schéma de notifications (refonte 17/06) :
routage temps réel/digest + composition du digest horaire."""

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from ml import alert_system as als


# ── Routage temps réel vs digest ─────────────────────────────────────────────

class TestRouting:
    def test_order_pushes_realtime(self):
        """Un ordre exécuté est poussé en direct ET persisté."""
        with patch.object(als, "_send_embed", return_value=True) as send, \
             patch.object(als, "_persist_db") as persist, \
             patch.object(als, "_realtime_allowed", return_value=True):
            a = als.MLAlertSystem()
            a.order_executed({"ticker": "NVDA", "side": "buy", "broker": "alpaca",
                              "qty": 3, "entry_price": 100.0, "stop_loss": 92.0,
                              "take_profit": 110.0, "notional": 300.0})
        send.assert_called_once()
        persist.assert_called_once()
        assert persist.call_args[0][0] == "ORDRE"

    def test_order_reads_symbol_and_entry(self):
        """Régression 17/06 : execute_signal renvoie 'symbol' (pas 'ticker') et
        'entry_price' — la notif affichait « ? » et $0.00. L'embed doit être correct."""
        captured = {}
        def grab(cat, embed, **kw):
            captured["embed"] = embed
            return True
        with patch.object(als, "_route", side_effect=grab), \
             patch.object(als, "_realtime_allowed", return_value=True):
            a = als.MLAlertSystem()
            a.order_executed({"symbol": "VRT", "side": "buy", "broker": "alpaca",
                              "qty": 10, "entry_price": 403.30, "stop_loss": 353.67,
                              "take_profit": 445.93, "notional": 4033.0})
        emb = captured["embed"]
        assert "VRT" in emb["title"]               # plus de « ? »
        assert "?" not in emb["title"]
        body = emb["description"] + " ".join(f["value"] for f in emb["fields"])
        assert "403" in body                       # prix d'entrée affiché (plus $0.00)

    def test_signal_does_not_push(self):
        """Un signal ML n'est PAS poussé en direct (→ digest), mais persisté."""
        with patch.object(als, "_send_embed", return_value=True) as send, \
             patch.object(als, "_persist_db") as persist:
            a = als.MLAlertSystem()
            a.signal(ticker="NVDA", side="buy", prob=0.78)
        send.assert_not_called()           # pas de push individuel
        persist.assert_called_once()
        assert persist.call_args[0][0] == "SIGNAL"

    def test_allocation_drift_does_not_push(self):
        with patch.object(als, "_send_embed", return_value=True) as send, \
             patch.object(als, "_persist_db") as persist:
            a = als.MLAlertSystem()
            a.allocation_drift([{"pocket": "passive_etf", "current": 0.01,
                                 "target": 0.50, "drift": -0.49, "severity": "CRITIQUE"}])
        send.assert_not_called()
        assert persist.call_args[0][0] == "DERIVE"

    def test_stop_pushes_realtime(self):
        with patch.object(als, "_send_embed", return_value=True) as send, \
             patch.object(als, "_persist_db"), \
             patch.object(als, "_realtime_allowed", return_value=True):
            a = als.MLAlertSystem()
            a.stop_hit("AAPL", "stop_loss", entry=100, exit_price=92, pnl_pct=-0.08)
        send.assert_called_once()

    def test_system_error_throttled(self):
        """La même erreur n'est poussée qu'une fois (anti-spam par cycle)."""
        with patch.object(als, "_send_embed", return_value=True) as send, \
             patch.object(als, "_persist_db"), \
             patch.object(als, "_realtime_allowed", return_value=True):
            a = als.MLAlertSystem()
            a.system_error("ml_bot", "boom")   # 1er → push
            a.system_error("ml_bot", "boom")   # 2e identique → throttlé
        assert send.call_count == 1

    def test_realtime_allowed_reads_config(self):
        with patch("config.NOTIFY", {"realtime_types": ["ORDRE", "STOP", "SYSTEME"]}):
            assert als._realtime_allowed("ORDRE") is True
            assert als._realtime_allowed("SIGNAL") is False


# ── Digest horaire ───────────────────────────────────────────────────────────

import hourly_digest as hd


class TestDigest:
    def test_build_digest_groups_alerts(self):
        rows = [
            {"type": "SIGNAL", "ticker": "NVDA", "message": "BUY prob 78%"},
            {"type": "SIGNAL", "ticker": "MSFT", "message": "BUY prob 71%"},
            {"type": "PRIX",   "ticker": "TSLA", "message": "+5%"},
            {"type": "ORDRE",  "ticker": "AAPL", "message": "ignoré (temps réel)"},
        ]
        with patch("alert_db.query_alerts", return_value=rows), \
             patch.object(hd, "_portfolio_line", return_value="PF $100k"), \
             patch.object(hd, "_regime_line", return_value="NORMAL"):
            embed = hd.build_digest()
        assert embed is not None
        names = " ".join(f["name"] for f in embed["fields"])
        assert "2 signal" in names           # 2 SIGNAL groupés
        assert "Mouvements" in names         # PRIX présent
        # ORDRE exclu (déjà notifié en temps réel) → pas dans le décompte
        assert "1 évènement" in embed["title"] or "3 évènement" in embed["title"]

    def test_build_digest_calm_hour(self):
        """Heure calme : header P&L/régime mais pas d'erreur."""
        with patch("alert_db.query_alerts", return_value=[]), \
             patch.object(hd, "_portfolio_line", return_value="PF $100k"), \
             patch.object(hd, "_regime_line", return_value="NORMAL"):
            embed = hd.build_digest()
        assert embed is not None
        assert "calme" in embed["message"].lower()

    def test_build_digest_none_when_truly_empty(self):
        with patch("alert_db.query_alerts", return_value=[]), \
             patch.object(hd, "_portfolio_line", return_value=""), \
             patch.object(hd, "_regime_line", return_value=""):
            assert hd.build_digest() is None

    def test_realtime_types_excluded(self):
        rows = [{"type": "ORDRE", "ticker": "X"}, {"type": "STOP", "ticker": "Y"},
                {"type": "SYSTEME", "ticker": ""}]
        with patch("alert_db.query_alerts", return_value=rows), \
             patch.object(hd, "_portfolio_line", return_value="PF"), \
             patch.object(hd, "_regime_line", return_value=""):
            embed = hd.build_digest()
        # tous temps réel → aucun field de contenu, header seul
        assert embed is not None
        assert embed["fields"] == [] or all("signal" not in f["name"].lower()
                                            for f in embed["fields"])
