"""Tests watchdog externe — alerte si le stack meurt, dédup, rétablissement."""

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))
import watchdog as wd


@pytest.fixture
def env(tmp_path, monkeypatch):
    state = tmp_path / "watchdog_state.txt"
    flag = tmp_path / "watchdog_autorestart.flag"
    monkeypatch.setattr(wd, "STATE", state)
    monkeypatch.setattr(wd, "AUTORESTART_FLAG", flag)
    notifications = []
    monkeypatch.setattr(wd, "_notify",
                        lambda title, message, color: notifications.append(title))
    return state, flag, notifications


def test_stack_down_alerts_and_records(env, monkeypatch):
    state, _, notif = env
    monkeypatch.setattr(wd, "stack_running", lambda: False)
    assert wd.main() == 1
    assert len(notif) == 1 and "NE TOURNE PLUS" in notif[0]
    assert state.exists()                      # épisode enregistré


def test_no_realert_within_window(env, monkeypatch):
    state, _, notif = env
    state.write_text(datetime.now().isoformat(), encoding="utf-8")
    monkeypatch.setattr(wd, "stack_running", lambda: False)
    assert wd.main() == 1
    assert notif == []                         # déjà alerté il y a < 6 h


def test_realert_after_window(env, monkeypatch):
    state, _, notif = env
    old = datetime.now() - timedelta(hours=7)
    state.write_text(old.isoformat(), encoding="utf-8")
    monkeypatch.setattr(wd, "stack_running", lambda: False)
    wd.main()
    assert len(notif) == 1                     # re-alerte après 6 h


def test_recovery_notifies_and_clears(env, monkeypatch):
    state, _, notif = env
    state.write_text(datetime.now().isoformat(), encoding="utf-8")
    monkeypatch.setattr(wd, "stack_running", lambda: True)
    assert wd.main() == 0
    assert len(notif) == 1 and "retour en ligne" in notif[0]
    assert not state.exists()                  # épisode clos


def test_running_quiet(env, monkeypatch):
    _, _, notif = env
    monkeypatch.setattr(wd, "stack_running", lambda: True)
    assert wd.main() == 0
    assert notif == []                         # tout va bien → silence
