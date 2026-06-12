"""Tests daily_summary — mise en forme (pure) et planification."""

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import daily_summary as ds

ET = ZoneInfo("America/New_York")


def _data(**over):
    d = {
        "date": "2026-06-12",
        "market": {"spy": {"last": 612.0, "pct": -1.23},
                   "qqq": {"last": 540.0, "pct": -1.80},
                   "vix": {"last": 22.4, "pct": 8.0}},
        "regime": {"regime": "stress", "source": "trend+vix (NEUTRE)", "vix": 22.4},
        "portfolio": {
            "alpaca": {"equity": 102_500.0, "day_pnl": -350.0, "day_pct": -0.34},
            "ibkr": {"equity": 1_001_000.0},
            "positions": [{"symbol": "NVDA", "qty": "10", "pnl_pct": 4.2},
                          {"symbol": "MC.PA", "qty": "120", "pnl_pct": -1.1}],
        },
        "ml_trades": [{"ticker": "NVDA", "side": "buy", "notional": 5000.0,
                       "prob": 0.71, "status": "filled", "ts": "2026-06-12T15:30:00"}],
        "alerts": {
            "PRIX": [{"ticker": "AMD", "title": "BAISSE AMD",
                      "data": {"pct_change": -5.2}},
                     {"ticker": "VRT", "title": "HAUSSE VRT",
                      "data": {"pct_change": 4.4}}],
            "TECHNIQUE": [{"ticker": "ETN", "title": "MACD_BEARISH ETN", "data": {}}],
        },
    }
    d.update(over)
    return d


def test_build_fields_complete():
    desc, fields = ds.build_fields(_data())
    assert "SPY" in desc and "-1.23%" in desc
    assert "STRESS" in desc and "trend" in desc
    names = " ".join(f["name"] for f in fields)
    assert "Portefeuille" in names and "Bot ML" in names and "watchlist" in names
    pf = next(f for f in fields if "Portefeuille" in f["name"])
    assert "Total" in pf["value"] and "1,103,500" in pf["value"]
    ml = next(f for f in fields if "Bot ML" in f["name"])
    assert "NVDA" in ml["value"] and "71%" in ml["value"]
    act = next(f for f in fields if "watchlist" in f["name"])
    assert "AMD -5.20%" in act["value"]          # trié par ampleur
    assert "MACD_BEARISH" in act["value"]


def test_build_fields_quiet_day():
    d = _data(ml_trades=[], alerts={})
    _, fields = ds.build_fields(d)
    ml = next(f for f in fields if "Bot ML" in f["name"])
    assert "Aucun trade" in ml["value"]
    act = next(f for f in fields if "watchlist" in f["name"])
    assert "calme" in act["value"]


def test_build_fields_degraded():
    """Tout indisponible → embed quand même construit, sans crash."""
    d = _data(market={}, regime={}, portfolio={"positions": []},
              ml_trades=[], alerts={})
    desc, fields = ds.build_fields(d)
    assert "indisponibles" in desc
    assert fields                                 # au moins ML + watchlist


def _at(hour, minute, weekday_date="2026-06-12"):   # un vendredi
    return datetime.fromisoformat(f"{weekday_date}T{hour:02d}:{minute:02d}:00") \
        .replace(tzinfo=ET)


def test_maybe_send_before_close(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "STAMP", tmp_path / "stamp.txt")
    with patch("daily_summary.datetime") as mock_dt, \
         patch("daily_summary.send") as send:
        mock_dt.now.return_value = _at(15, 30)    # marché encore ouvert
        assert ds.maybe_send() is False
        send.assert_not_called()


def test_maybe_send_after_close(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "STAMP", tmp_path / "stamp.txt")
    with patch("daily_summary.datetime") as mock_dt, \
         patch("daily_summary.send", return_value=True) as send:
        mock_dt.now.return_value = _at(16, 15)    # 16h15 ET → envoi
        assert ds.maybe_send() is True
        send.assert_called_once()


def test_maybe_send_once_per_day(tmp_path, monkeypatch):
    from datetime import date
    stamp = tmp_path / "stamp.txt"
    stamp.write_text(date.today().isoformat(), encoding="utf-8")
    monkeypatch.setattr(ds, "STAMP", stamp)
    with patch("daily_summary.datetime") as mock_dt, \
         patch("daily_summary.send") as send:
        mock_dt.now.return_value = _at(16, 30)
        assert ds.maybe_send() is False           # déjà envoyé aujourd'hui
        send.assert_not_called()


def test_maybe_send_weekend(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "STAMP", tmp_path / "stamp.txt")
    with patch("daily_summary.datetime") as mock_dt, \
         patch("daily_summary.send") as send:
        mock_dt.now.return_value = _at(16, 30, "2026-06-13")   # samedi
        assert ds.maybe_send() is False
        send.assert_not_called()
