import json
import os
import hashlib
from datetime import datetime

STATE_FILE = os.path.join(os.path.dirname(__file__), "sent_alerts.json")

# ── Cache mémoire ────────────────────────────────────────────────────────────
# Evite une lecture disque à chaque appel already_sent/mark_sent.
# Réinitialisé automatiquement à minuit (changement de date).
_mem: dict = {"date": "", "hashes": set()}   # set → O(1) lookup
_loaded: bool = False


def _get_state() -> dict:
    """Retourne l'état du jour, en chargeant depuis le disque une seule fois."""
    global _mem, _loaded
    today = datetime.now().strftime("%Y-%m-%d")

    # Nouveau jour → reset complet
    if _mem["date"] != today:
        _mem = {"date": today, "hashes": set()}
        _loaded = False

    # Chargement disque initial (une seule fois par jour)
    if not _loaded:
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("date") == today:
                    _mem["hashes"] = set(data.get("hashes", []))
            except Exception:
                pass
        _loaded = True

    return _mem


def _save_state() -> None:
    """Persiste l'état courant sur disque (écriture atomique)."""
    from safe_json import dump_atomic
    dump_atomic(STATE_FILE, {"date": _mem["date"], "hashes": list(_mem["hashes"])})


def _make_hash(alert: dict) -> str:
    key = "-".join(str(alert.get(k, "")) for k in
                   ["type", "ticker", "direction", "insider", "transaction"])
    return hashlib.md5(key.encode()).hexdigest()


def already_sent(alert: dict) -> bool:
    """Vérifie si l'alerte a déjà été envoyée aujourd'hui — O(1), sans I/O."""
    state = _get_state()
    return _make_hash(alert) in state["hashes"]


def mark_sent(alert: dict) -> None:
    """Marque l'alerte comme envoyée. À appeler APRÈS un envoi Discord réussi."""
    state = _get_state()
    h = _make_hash(alert)
    if h not in state["hashes"]:
        state["hashes"].add(h)
        _save_state()
