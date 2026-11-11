"""Mise en page commune des messages Telegram (exploitation/messages.py)."""

from __future__ import annotations

from types import SimpleNamespace

from exploitation.messages import Fiche, devise_de, montant, nombre, pct, quantite
from exploitation.telegram import Telegram


def test_nombres_a_la_francaise():
    assert montant(1234.5, "€") == "1 234,50 €" and montant(6051.4, "$", 0) == "6 051 $"
    assert montant(None) == "—" and montant(0) == "—"
    assert pct(0.032) == "+3,2 %" and pct(-0.08) == "−8,0 %" and pct(0.65, 0, signe=False) == "65 %"
    assert pct(0.0) == "0,0 %" and pct(-0.0001) == "0,0 %" and pct(None) == "—"
    assert nombre(-1234.567, 2) == "−1 234,57"
    assert quantite(1) == "1 titre" and quantite(29) == "29 titres" and quantite(0.5) == "0,5 titre"
    assert devise_de("MC.PA") == "€" and devise_de("NVDA") == "$" and devise_de(broker="ibkr") == "€"


def test_fiche_quatre_parties():
    f = (Fiche(titre="✅ Achat · MC.PA", phrase="2 titres à 612,40 € sur IBKR.",
               note="Revente automatique si le stop est touché.")
         .ligne("Stop", "563,40 € (−8,0 %)").ligne("Vide", "").ligne("Rien", None))
    assert f.texte() == ("✅ Achat · MC.PA\n2 titres à 612,40 € sur IBKR.\n\n"
                         "Stop : 563,40 € (−8,0 %)\n\nRevente automatique si le stop est touché.")
    h = f.html()
    assert h.startswith("<b>✅ Achat · MC.PA</b>\n2 titres")
    assert "<b>Stop</b> : 563,40 €" in h and h.endswith("<i>Revente automatique si le stop est touché.</i>")
    assert "Vide" not in h and "Rien" not in h                  # lignes sans valeur : absentes


def test_fiche_echappe_le_html():
    h = Fiche(titre="A & B <test>", phrase="x < y").html()
    assert "<b>A &amp; B &lt;test&gt;</b>" in h and "x &lt; y" in h


def test_message_libre_range_de_la_meme_facon():
    f = Fiche.depuis_texte("📊 Résumé du 12/11/2026",
                           "Mode : PAPER\nP&L du jour : +0,42 % (+210)\n"
                           "• ACHAT SXR8.DE         2 parts ≈     1 234 EUR\n"
                           "Une phrase ordinaire, avec une virgule : pas un libellé.\n"
                           "Les positions ouvertes restent protégées.")
    h = f.html()
    assert h.startswith("<b>📊 Résumé du 12/11/2026</b>\n<b>Mode</b> : PAPER")
    assert "<b>P&amp;L du jour</b> : +0,42 % (+210)" in h
    assert "• ACHAT SXR8.DE 2 parts ≈ 1 234 EUR" in h           # colonnes resserrées
    assert "<b>Une phrase" not in h
    assert f.texte().splitlines()[1] == "Mode : PAPER"
    assert Fiche.depuis_texte("Seul", "").html() == "<b>Seul</b>"


def test_nombres_d_un_texte_libre_remis_a_la_francaise():
    from exploitation.messages import a_la_francaise
    assert a_la_francaise("P&L du jour : +0.42% (+415)") == "P&L du jour : +0,42 % (+415)"
    assert a_la_francaise("Alpaca 99,144 $ (-0.31%)") == "Alpaca 99 144 $ (−0,31 %)"
    assert a_la_francaise("seuil 65%, limite 15") == "seuil 65 %, limite 15"
    assert a_la_francaise("le 12/11 à 22:28, AAPL, AVGO, version 1.2") == "le 12/11 à 22:28, AAPL, AVGO, version 1.2"


class _HTTP:
    def __init__(self, refuser_html=False):
        self.charges, self.refuser_html = [], refuser_html

    def post(self, url, json=None, timeout=None):
        self.charges.append(json)
        code = 400 if self.refuser_html and "parse_mode" in json else 200
        return SimpleNamespace(status_code=code, json=lambda: {"ok": True})


def test_envoi_mis_en_page_puis_repli_en_texte_brut():
    f = Fiche(titre="Titre", phrase="Phrase.").ligne("Stop", "1 $")
    http = _HTTP()
    assert Telegram("j", "1", session=http).envoyer_fiche(f) is True
    assert http.charges[0]["parse_mode"] == "HTML" and "<b>Titre</b>" in http.charges[0]["text"]
    http = _HTTP(refuser_html=True)                # Telegram refuse la mise en forme
    assert Telegram("j", "1", session=http).envoyer_fiche(f) is True
    assert len(http.charges) == 2 and "parse_mode" not in http.charges[1]
    assert http.charges[1]["text"] == f.texte()    # le message part quand même


def test_toutes_les_alertes_ont_une_fiche(monkeypatch):
    """Chaque alerte poussée sur le téléphone passe par la mise en page commune."""
    from unittest.mock import MagicMock

    import ml.alert_system as a
    tg = MagicMock()
    monkeypatch.setattr(a, "_telegram", lambda: tg)
    monkeypatch.setattr(a, "_persist_db", lambda *x, **k: None)
    monkeypatch.setattr(a, "_log_ml_signal", lambda e: None)
    s = a.MLAlertSystem(simulation=False)
    s._err_throttle.clear()
    s.order_executed({"ticker": "MC.PA", "side": "buy", "broker": "ibkr", "qty": 2,
                      "entry_price": 612.4, "stop_loss": 563.4, "take_profit": 710.4})
    s.stop_hit("MSFT", "take_profit", 391.9, 455.4, 0.162)
    s.drawdown_alert(-0.16, -0.15, 98_000)
    s.system_error("cycle", "délai dépassé")
    s.bot_started({"Mode": "paper", "Limites": None})
    s.bot_stopped("Arrêt demandé")
    s.notifier("🔌 IBKR injoignable", "Pas de connexion depuis 6 min.")
    textes = [c.args[0].texte() for c in tg.envoyer_fiche.call_args_list]
    assert len(textes) == 7
    assert textes[0].splitlines()[:2] == ["✅ Achat · MC.PA", "2 titres à 612,40 € sur IBKR, soit 1 225 €."]
    assert "Objectif : 710,40 € (+16,0 %)" in textes[0]
    assert textes[1].splitlines()[:2] == ["🎯 Objectif atteint · MSFT", "Position vendue avec un gain de 16,20 %."]
    s.stop_hit("MSFT", "stop_loss", 391.9, 360.5, -0.0801)
    assert "une perte de 8,01 %." in tg.envoyer_fiche.call_args.args[0].texte()   # pas de double négation
    assert "a perdu 16,0 % depuis son plus haut" in textes[2] and "Valeur actuelle : 98 000 $" in textes[2]
    assert textes[3].startswith("⚠️ Erreur du bot\ndélai dépassé")
    assert textes[4] == "🚀 Bot démarré\nLe bot surveille les marchés.\n\nMode : paper"
    assert textes[5].startswith("🛑 Bot arrêté\nArrêt demandé.")
    assert all("**" not in t and "`" not in t and "$1" not in t for t in textes)
