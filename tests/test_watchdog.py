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


# ── Relance auto : délai de grâce + lecture du flag (ajout 18/06) ─────────────

_NOW = datetime(2026, 6, 18, 12, 0, 0)


def test_no_restart_without_flag():
    """Flag absent → jamais de relance, même après un long arrêt."""
    assert wd._should_restart(_NOW, _NOW - timedelta(hours=2), False, 10) is False


def test_no_restart_on_first_detection():
    """1re détection (last_down=None) → on attend la sonde suivante (anti-blip)."""
    assert wd._should_restart(_NOW, None, True, 10) is False


def test_no_restart_before_grace():
    """Arrêt trop récent (< grâce) → on patiente."""
    assert wd._should_restart(_NOW, _NOW - timedelta(minutes=4), True, 10) is False


def test_restart_after_grace():
    """Flag présent ET arrêt confirmé depuis ≥ grâce → relance autorisée."""
    assert wd._should_restart(_NOW, _NOW - timedelta(minutes=12), True, 10) is True


def test_grace_minutes_from_flag(tmp_path, monkeypatch):
    flag = tmp_path / "autorestart.flag"
    flag.write_text("25", encoding="utf-8")
    monkeypatch.setattr(wd, "AUTORESTART_FLAG", flag)
    assert wd._restart_grace_minutes() == 25


def test_grace_minutes_default_when_empty(tmp_path, monkeypatch):
    flag = tmp_path / "autorestart.flag"
    flag.write_text("   ", encoding="utf-8")
    monkeypatch.setattr(wd, "AUTORESTART_FLAG", flag)
    assert wd._restart_grace_minutes() == wd.RESTART_GRACE_MIN_DEFAULT


def test_grace_minutes_default_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(wd, "AUTORESTART_FLAG", tmp_path / "nope.flag")
    assert wd._restart_grace_minutes() == wd.RESTART_GRACE_MIN_DEFAULT


def test_main_restarts_when_confirmed_down(env, monkeypatch):
    """Bout-en-bout : flag présent + arrêt confirmé (STATE ancien) → main()
    déclenche la relance (via _launch_stack, mocké)."""
    state, flag, _ = env
    flag.write_text("10", encoding="utf-8")
    state.write_text((datetime.now() - timedelta(minutes=15)).isoformat(),
                     encoding="utf-8")
    monkeypatch.setattr(wd, "stack_running", lambda: False)
    calls = []
    monkeypatch.setattr(wd, "_launch_stack", lambda: calls.append(True))
    assert wd.main() == 1
    assert len(calls) == 1                      # relance déclenchée


def test_stack_running_via_bind(monkeypatch):
    """stack_running() teste par bind : port tenu → True, port libre → False.
    (Régression : l'ancien create_connection timeoutait quand le backlog du
    verrou se remplissait → faux « stack absent ».)"""
    import socket as _s
    holder = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))           # port éphémère garanti libre
    holder.listen(1)
    port = holder.getsockname()[1]
    monkeypatch.setattr(wd, "STACK_PORT", port)
    try:
        assert wd.stack_running() is True    # port tenu → vivant
    finally:
        holder.close()
    assert wd.stack_running() is False       # port libéré → absent


def test_main_no_restart_first_detection(env, monkeypatch):
    """Flag présent mais 1re détection (pas de STATE) → alerte SANS relance."""
    state, flag, notif = env
    flag.write_text("10", encoding="utf-8")
    monkeypatch.setattr(wd, "stack_running", lambda: False)
    calls = []
    monkeypatch.setattr(wd, "_launch_stack", lambda: calls.append(True))
    assert wd.main() == 1
    assert calls == []                          # pas de relance au 1er passage
    assert len(notif) == 1                      # mais alerte envoyée
    assert state.exists()                       # épisode enregistré


def test_launch_stack_uses_interactive_task(monkeypatch):
    """_launch_stack passe par la tâche interactive Startup (schtasks /run),
    PAS par un Popen direct (qui hériterait de la session 0 du watchdog)."""
    ran = {}

    class _Ok:
        returncode = 0

    monkeypatch.setattr(wd.subprocess, "run",
                        lambda *a, **k: ran.update(argv=a[0]) or _Ok())
    popped = []
    monkeypatch.setattr(wd.subprocess, "Popen", lambda *a, **k: popped.append(a))
    wd._launch_stack()
    assert "schtasks" in ran["argv"] and "MarketAgent-Startup" in ran["argv"]
    assert popped == []                         # pas de repli Popen si schtasks OK
