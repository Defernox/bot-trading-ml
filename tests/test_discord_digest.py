"""Tests anti-spam Discord — digests groupés et tri Discord vs dashboard."""

import discord_alert as da


def _price(t, pct, now=100.0):
    return {"type": "PRIX", "ticker": t, "pct_change": pct,
            "direction": "HAUSSE" if pct > 0 else "BAISSE",
            "price_now": now, "price_before": now / (1 + pct / 100)}


def _tech(t, typ):
    return {"type": typ, "ticker": t, "price": 100.0, "message": "x"}


def test_price_digest_one_embed_two_columns():
    alerts = [_price("NVDA", 4.2), _price("AMD", -3.1), _price("TSLA", -2.5)]
    e = da._price_digest(alerts)
    assert "3 mouvement" in e["title"]
    names = [f["name"] for f in e["fields"]]
    assert any("Hausses (1)" in n for n in names)
    assert any("Baisses (2)" in n for n in names)
    # baisses triées par ampleur : AMD avant TSLA
    baisses = next(f["value"] for f in e["fields"] if "Baisses" in f["name"])
    assert baisses.index("AMD") < baisses.index("TSLA")


def test_technical_digest_groups_by_type():
    alerts = [_tech("ETN", "MACD_BEARISH"), _tech("VRT", "MACD_BEARISH"),
              _tech("NVDA", "GOLDEN_CROSS")]
    e = da._technical_digest(alerts)
    assert "ETN, VRT" in e["description"]
    assert "Golden Cross" in e["description"]


def test_send_alerts_digest_and_muting(monkeypatch):
    """Digest activé : 1 embed PRIX groupé ; MACD muet sur Discord mais en base."""
    posted, logged = [], []
    monkeypatch.setattr(da, "_post", lambda embeds: posted.append(embeds) or True)
    monkeypatch.setattr(da, "_log_alerts_batch", lambda b: logged.extend(b))

    ok = da.send_alerts(
        price_alerts=[_price("NVDA", 4.2), _price("AMD", -3.1)],
        volume_alerts=[], insider_alerts=[], timestamp="11/06/2026 à 16:00",
        vix_data={"regime": "NORMAL", "vix": 18.0},
        technical_alerts=[_tech("ETN", "MACD_BEARISH"),
                          _tech("NVDA", "GOLDEN_CROSS")],
    )
    assert ok
    embeds = posted[0]
    # header + 1 digest PRIX + 1 digest TECHNIQUE = 3 embeds (pas 5)
    assert len(embeds) == 3
    assert "+ 1 signal(aux) mineur(s)" in embeds[0]["description"]
    # le MACD muet est quand même persisté pour le dashboard
    assert any(b["type"] == "TECHNIQUE" and "MACD_BEARISH" in b["title"]
               for b in logged)


def test_send_alerts_skips_post_when_only_minor(monkeypatch):
    """Que des signaux mineurs → rien sur Discord, mais persistés + succès."""
    posted, logged = [], []
    monkeypatch.setattr(da, "_post", lambda embeds: posted.append(embeds) or True)
    monkeypatch.setattr(da, "_log_alerts_batch", lambda b: logged.extend(b))

    ok = da.send_alerts(
        price_alerts=[], volume_alerts=[], insider_alerts=[],
        timestamp="11/06/2026 à 16:00", vix_data=None,
        technical_alerts=[_tech("ETN", "MACD_BEARISH")],
    )
    assert ok
    assert not posted          # aucun envoi Discord
    assert len(logged) == 1    # mais bien en base pour le dashboard
