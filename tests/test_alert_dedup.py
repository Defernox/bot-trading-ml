"""Tests alert_dedup — anti-doublon quotidien des alertes (critique : un bug
ici = spam Discord ou alertes perdues)."""

import pytest

import alert_dedup as ad


@pytest.fixture(autouse=True)
def tmp_state(tmp_path, monkeypatch):
    monkeypatch.setattr(ad, "STATE_FILE", str(tmp_path / "sent_alerts.json"))
    # reset du cache mémoire module-level entre les tests
    monkeypatch.setattr(ad, "_mem", {"date": "", "hashes": set()})
    monkeypatch.setattr(ad, "_loaded", False)
    return tmp_path


def _alert(ticker="NVDA", direction="HAUSSE"):
    return {"type": "PRIX", "ticker": ticker, "direction": direction}


def test_roundtrip():
    a = _alert()
    assert ad.already_sent(a) is False
    ad.mark_sent(a)
    assert ad.already_sent(a) is True


def test_distinct_alerts_independent():
    ad.mark_sent(_alert("NVDA", "HAUSSE"))
    assert ad.already_sent(_alert("NVDA", "BAISSE")) is False   # direction ≠
    assert ad.already_sent(_alert("AMD", "HAUSSE")) is False    # ticker ≠


def test_persists_to_disk(tmp_path):
    ad.mark_sent(_alert())
    # nouveau "process" : cache mémoire vidé, relecture disque
    ad._mem = {"date": "", "hashes": set()}
    ad._loaded = False
    assert ad.already_sent(_alert()) is True


def test_new_day_resets():
    import json
    ad.mark_sent(_alert())
    assert ad.already_sent(_alert()) is True
    # simulate : mémoire ET disque datés d'HIER → reset au passage de minuit
    ad._mem["date"] = "2020-01-01"
    ad._loaded = False
    data = json.loads(open(ad.STATE_FILE, encoding="utf-8").read())
    data["date"] = "2020-01-01"
    open(ad.STATE_FILE, "w", encoding="utf-8").write(json.dumps(data))
    assert ad.already_sent(_alert()) is False
