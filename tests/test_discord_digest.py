"""Tests notifications Discord — schéma à 3 niveaux (refonte 17/06/2026).

Push immédiat : uniquement les types de notify.push_types
([ORDRE, STOP, SYSTEME, RESUME, DIGEST]). Tout le reste (PRIX/VOLUME/TECHNIQUE/
INSIDER/VIX/CLUSTER/ML…) est persisté (dashboard + digest horaire + résumé de
clôture), jamais poussé en temps réel.
"""

import discord_alert as da


def _price(t, pct, now=100.0):
    return {"type": "PRIX", "ticker": t, "pct_change": pct,
            "direction": "HAUSSE" if pct > 0 else "BAISSE",
            "price_now": now, "price_before": now / (1 + pct / 100)}


def _tech(t, typ):
    return {"type": typ, "ticker": t, "price": 100.0, "message": "x"}


def _vix():
    return {"type": "VIX_SPIKE", "vix": 31.0, "pct_change": 12.0,
            "regime": "PANIQUE", "message": "spike"}


def _cluster(t):
    return {"type": "CLUSTER", "ticker": t, "insider_count": 3,
            "days_window": 30, "insiders": ["A", "B", "C"],
            "transaction_count": 4, "total_value": 1_000_000}


def test_price_volume_technical_never_push(monkeypatch):
    """Le tout-venant (prix/volume/technique) ne pousse JAMAIS — persisté seulement."""
    posted, logged = [], []
    monkeypatch.setattr(da, "_post", lambda e: posted.append(e) or True)
    monkeypatch.setattr(da, "_log_alerts_batch", lambda b: logged.extend(b))

    ok = da.send_alerts(
        price_alerts=[_price("NVDA", 4.2), _price("AMD", -3.1)],
        volume_alerts=[], insider_alerts=[],
        timestamp="12/06/2026 à 16:00",
        vix_data={"regime": "NORMAL", "vix": 18.0},
        technical_alerts=[_tech("ETN", "MACD_BEARISH"),
                          _tech("NVDA", "GOLDEN_CROSS")],
    )
    assert ok
    assert not posted                      # zéro push Discord
    assert len(logged) == 4                # mais tout en base pour le résumé
    assert {b["type"] for b in logged} == {"PRIX", "TECHNIQUE"}


def test_vix_and_cluster_no_longer_push(monkeypatch):
    """Refonte 17/06 : VIX et CLUSTER ne poussent plus en temps réel (seuls
    ORDRE/STOP/SYSTEME le font). Ils sont persistés pour le digest horaire /
    résumé de clôture — send_alerts ne pousse donc plus rien ici."""
    posted, logged = [], []
    monkeypatch.setattr(da, "_post", lambda e: posted.append(e) or True)
    monkeypatch.setattr(da, "_log_alerts_batch", lambda b: logged.extend(b))

    ok = da.send_alerts(
        price_alerts=[_price("NVDA", 4.2)],
        volume_alerts=[], insider_alerts=[],
        timestamp="12/06/2026 à 16:00",
        vix_data={"regime": "PANIQUE", "vix": 31.0},
        vix_alerts=[_vix()], cluster_alerts=[_cluster("TSM")],
    )
    assert ok
    assert not posted                      # zéro push temps réel
    assert {b["type"] for b in logged} == {"VIX", "PRIX", "CLUSTER"}


def test_send_custom_alert_gating(monkeypatch):
    """send_custom_alert : un type temps réel (ORDRE) pousse, un type calme
    (PRIX) non — mais les deux sont persistés (dashboard + digest)."""
    posted, logged = [], []
    monkeypatch.setattr(da, "_post", lambda e: posted.append(e) or True)
    monkeypatch.setattr(da, "_log_alerts_batch", lambda b: logged.extend(b))

    assert da.send_custom_alert(alert_type="ORDRE", title="Ordre exécuté NVDA")
    assert len(posted) == 1                # ORDRE ∈ push_types → push immédiat
    assert da.send_custom_alert(alert_type="PRIX", title="Hausse XYZ")
    assert len(posted) == 1                # PRIX ne pousse pas (calme)
    assert len(logged) == 2                # les deux sont en base


def test_push_allowed_fallback_without_config(monkeypatch):
    """Config absente → on pousse tout (pas de silence accidentel)."""
    import builtins
    real_import = builtins.__import__

    def broken(name, *a, **k):
        if name == "config":
            raise ImportError("no config")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", broken)
    assert da._push_allowed("PRIX") is True
