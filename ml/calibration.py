"""
ml/calibration.py — Calibration des signaux ML : prob annoncée vs réalité.
===========================================================================
Répond à LA question : les probabilités du modèle veulent-elles dire quelque
chose ? (un « prob 75 % » gagne-t-il plus souvent qu'un « prob 62 % » ?)

Principe :
  1. sync_from_signals() : recopie les signaux de data/ml_signals.json dans un
     store CUMULATIF data/ml_calibration.json (ml_signals est plafonné à 200
     entrées et un signal persistant est relogué à CHAQUE cycle de 5 min →
     dédup : 1 entrée par (jour, ticker, side), première prob du jour).
  2. evaluate_pending() : pour chaque signal d'il y a ≥ 7 jours calendaires
     sans résultat, récupère les clôtures (yfinance) et calcule le rendement
     à HORIZON_DAYS jours de BOURSE après le jour du signal. hit = rendement
     > HIT_THRESHOLD (même définition que le label d'entraînement :
     build_feature_matrix(forward_days=5, threshold=0.01)).
  3. summary() : taux de réussite par tranche de probabilité + global.

Usage :
    .\\venv\\Scripts\\python.exe -m ml.calibration          # sync + éval + résumé
Appelé aussi 1×/jour par main.py (thread d'arrière-plan, comme le scan whales).
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path

log = logging.getLogger("ml_calibration")

from exploitation import chemins as _chemins  # noqa: E402
DATA_DIR    = _chemins.DONNEES
STORE_FILE  = DATA_DIR / "ml_calibration.json"
SIGNALS_FILE = DATA_DIR / "ml_signals.json"

HORIZON_DAYS  = 5      # jours de BOURSE (= forward_days du label d'entraînement)
HIT_THRESHOLD = 0.01   # +1 % à l'horizon = signal « gagnant » (= threshold du label)
MIN_AGE_DAYS  = 7      # calendaires avant d'évaluer (≈ 5 jours de bourse)

# Tranches de probabilité pour le diagnostic de calibration
BUCKETS = ((0.60, 0.65), (0.65, 0.70), (0.70, 0.75), (0.75, 1.001))


# ── Store ──────────────────────────────────────────────────────────────────────

def _load_store() -> list[dict]:
    try:
        data = json.loads(STORE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_store(entries: list[dict]) -> None:
    from safe_json import dump_atomic
    dump_atomic(STORE_FILE, entries)


def _entry_key(day: str, ticker: str, side: str) -> str:
    return f"{day}|{ticker}|{side}"


# ── 1. Synchronisation depuis ml_signals.json ─────────────────────────────────

def sync_from_signals() -> int:
    """Ajoute au store les signaux pas encore connus (1 par jour/ticker/side).
    Retourne le nombre d'entrées ajoutées."""
    try:
        signals = json.loads(SIGNALS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return 0

    store = _load_store()
    known = {_entry_key(e["day"], e["ticker"], e["side"]) for e in store}
    added = 0
    # ml_signals est trié plus récent en tête → on parcourt à l'envers pour
    # garder la PREMIÈRE prob du jour (celle qui a déclenché le signal)
    for s in reversed(signals):
        day    = str(s.get("ts", ""))[:10]           # ISO local ou legacy "... UTC"
        ticker = s.get("ticker", "")
        side   = str(s.get("side", "buy")).lower()
        prob   = float(s.get("prob") or 0)
        if not day or not ticker or prob <= 0:
            continue
        key = _entry_key(day, ticker, side)
        if key in known:
            continue
        known.add(key)
        store.append({"day": day, "ticker": ticker, "side": side,
                      "prob": round(prob, 4), "model": s.get("model", "?"),
                      "realized_ret": None, "hit": None})
        added += 1
    if added:
        store.sort(key=lambda e: e["day"])
        _save_store(store)
    return added


# ── 2. Évaluation des signaux arrivés à maturité ─────────────────────────────

def forward_return(dates: list[str], closes: list[float],
                   signal_day: str, horizon: int = HORIZON_DAYS) -> float | None:
    """Rendement clôture→clôture sur `horizon` jours de bourse à partir de la
    première séance >= signal_day. None si pas (encore) assez de barres.
    Fonction pure — testable sans réseau."""
    if not dates or len(dates) != len(closes):
        return None
    idx = None
    for i, d in enumerate(dates):
        if str(d) >= signal_day:
            idx = i
            break
    if idx is None or idx + horizon >= len(closes):
        return None
    entry, exit_ = float(closes[idx]), float(closes[idx + horizon])
    if entry <= 0:
        return None
    return exit_ / entry - 1.0


def _fetch_closes(ticker: str) -> tuple[list[str], list[float]] | None:
    try:
        import yfinance as yf
        h = yf.Ticker(ticker).history(period="3mo", interval="1d")["Close"].dropna()
        if h.empty:
            return None
        return [d.date().isoformat() for d in h.index], [float(v) for v in h.values]
    except Exception as e:
        log.debug(f"[calibration] clôtures {ticker} indisponibles : {e}")
        return None


def evaluate_pending(today: date | None = None) -> int:
    """Évalue les signaux mûrs (≥ MIN_AGE_DAYS) sans résultat.
    Retourne le nombre de signaux évalués (1 fetch yfinance max par ticker)."""
    today = today or date.today()
    cutoff = (today - timedelta(days=MIN_AGE_DAYS)).isoformat()
    store = _load_store()
    pending = [e for e in store if e.get("realized_ret") is None
               and e["day"] <= cutoff]
    if not pending:
        return 0

    closes_cache: dict[str, tuple | None] = {}
    evaluated = 0
    for e in pending:
        t = e["ticker"]
        if t not in closes_cache:
            closes_cache[t] = _fetch_closes(t)
        data = closes_cache[t]
        if not data:
            continue
        ret = forward_return(data[0], data[1], e["day"])
        if ret is None:
            continue                     # pas encore assez de séances
        e["realized_ret"] = round(ret, 6)
        # hit : le signal BUY promettait > +1 % à J+5 (définition du label)
        e["hit"] = bool(ret > HIT_THRESHOLD) if e["side"] == "buy" \
            else bool(ret < -HIT_THRESHOLD)
        evaluated += 1
    if evaluated:
        _save_store(store)
    return evaluated


# ── 3. Résumé (calibration par tranche de prob) ───────────────────────────────

def summary(entries: list[dict] | None = None) -> dict:
    """Stats de calibration — fonction pure si `entries` est fourni."""
    entries = _load_store() if entries is None else entries
    done = [e for e in entries if e.get("realized_ret") is not None]
    out = {
        "n_signals":   len(entries),
        "n_evaluated": len(done),
        "n_pending":   len(entries) - len(done),
        "hit_rate":    round(sum(1 for e in done if e["hit"]) / len(done), 4) if done else None,
        "avg_prob":    round(sum(e["prob"] for e in done) / len(done), 4) if done else None,
        "avg_ret":     round(sum(e["realized_ret"] for e in done) / len(done), 6) if done else None,
        "buckets":     [],
    }
    for lo, hi in BUCKETS:
        b = [e for e in done if lo <= e["prob"] < hi]
        out["buckets"].append({
            "range":    f"{lo:.0%}-{min(hi, 1.0):.0%}",
            "n":        len(b),
            "hit_rate": round(sum(1 for e in b if e["hit"]) / len(b), 4) if b else None,
            "avg_ret":  round(sum(e["realized_ret"] for e in b) / len(b), 6) if b else None,
        })
    return out


def run_update(quiet: bool = True) -> dict:
    """sync + évaluation + résumé — point d'entrée pour main.py et le CLI."""
    added = sync_from_signals()
    evaluated = evaluate_pending()
    s = summary()
    if not quiet:
        print(f"Calibration : +{added} signal(aux) synchronisé(s), "
              f"{evaluated} évalué(s), {s['n_pending']} en attente de maturité")
        if s["n_evaluated"]:
            print(f"Global : {s['n_evaluated']} évalués | prob moyenne "
                  f"{s['avg_prob']:.0%} | réussite {s['hit_rate']:.0%} | "
                  f"rendement moyen {s['avg_ret']:+.2%}")
            for b in s["buckets"]:
                if b["n"]:
                    print(f"  {b['range']:<8} n={b['n']:<4} réussite "
                          f"{b['hit_rate']:.0%}  rdt moyen {b['avg_ret']:+.2%}")
    log.info(f"[calibration] +{added} sync, {evaluated} évalués, "
             f"{s['n_evaluated']}/{s['n_signals']} au total")
    return s


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.path.insert(0, str(Path(__file__).parent.parent))
    run_update(quiet=False)
