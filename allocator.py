"""
allocator.py — Allocateur passif diversifié RÉACTIF (objectif B). PHASE 1 (dry-run).

Tient une allocation cible « all-weather » et pilote l'EXPOSITION selon le régime VIX
(réduit en stress, coupe en crise) → c'est la « réactivité au marché ». Stratégie validée
en backtest 2007-2026 (Balanced + overlay) :  Sharpe 0,92 · DD 12,5 % · CAGR 5,9 %
(vs SPY seul : Sharpe 0,63 · DD 55 %).

Depuis le 07/07/2026, l'allocateur ne gère que SA poche (BUDGET_FRACTION = 50 %
du compte, la poche passive) et ne touche jamais aux positions des autres
stratégies (bot ML, DCA) qui partagent le même compte Alpaca.

⚠️ PHASE 1 = DRY-RUN UNIQUEMENT : calcule et affiche les ordres de rééquilibrage,
   NE PLACE RIEN. La logique pure (régime, cibles, ordres) est couverte par
   tests/test_allocator.py. Le branchement Alpaca paper viendra en Phase 2.

Lancement :
    .\\venv\\Scripts\\python.exe allocator.py          # dry-run : propose le plan
"""

from __future__ import annotations

import argparse
import logging
from datetime import date
from pathlib import Path

log = logging.getLogger("allocator")

# ── Stratégie (validée 20/06 ; tout est ici, aucun nombre magique ailleurs) ──
TARGET_WEIGHTS = {"SPY": 0.40, "IEF": 0.30, "GLD": 0.15, "DBC": 0.15}  # « équilibré »
VIX_NORMAL, VIX_CRISIS = 21.0, 28.0
VIX_HYSTERESIS = 2.0   # bande anti flip-flop : on ne redescend de régime qu'au-delà
REGIME_EXPOSURE = {"NORMAL": 1.00, "STRESS": 0.60, "CRISIS": 0.25}
# Part du compte gérée par l'allocateur = la poche passive (cible 50 % de
# config.yaml). Avant le 07/07 il visait 100 % de l'equity ET liquidait tout
# actif hors cible → il écrasait les positions du bot ML et du DCA à chaque
# rééquilibrage. Désormais il ne pilote QUE sa poche et ignore le reste.
BUDGET_FRACTION = 0.50
DRIFT_BAND = 0.03      # ne rééquilibre une ligne que si elle s'écarte de > 3 % de l'equity
MIN_ORDER  = 50.0      # ordre minimum en $ (évite la poussière)
REBALANCE_MIN_DAYS = 28   # rééquilibrage périodique (sinon : sur changement de régime)
STATE_FILE = Path(__file__).resolve().parent / "data" / "allocator_state.json"


# ── Logique pure (testable, sans réseau) ─────────────────────────────────────

def regime_from_vix(vix: float | None, prev: str | None = None) -> str:
    """VIX → régime, avec HYSTÉRÉSIS vs le régime précédent (anti flip-flop aux seuils).
    Sans `prev` : seuils nets (21 / 28). Avec `prev` : on ne REDESCEND de régime que si
    le VIX repasse sous le seuil moins la bande (VIX_HYSTERESIS)."""
    if vix is None or vix != vix:            # None ou NaN → prudence = NORMAL
        return "NORMAL"
    dn_stress = VIX_NORMAL - VIX_HYSTERESIS   # sortie STRESS→NORMAL (ex. 19)
    dn_crisis = VIX_CRISIS - VIX_HYSTERESIS   # sortie CRISIS→STRESS (ex. 26)
    if prev == "CRISIS":
        if vix >= dn_crisis:
            return "CRISIS"
        return "STRESS" if vix >= dn_stress else "NORMAL"
    if prev == "STRESS":
        if vix >= VIX_CRISIS:
            return "CRISIS"
        return "STRESS" if vix >= dn_stress else "NORMAL"
    # prev NORMAL ou None → seuils de montée nets
    if vix >= VIX_CRISIS:
        return "CRISIS"
    if vix >= VIX_NORMAL:
        return "STRESS"
    return "NORMAL"


def target_dollars(equity: float, regime: str,
                   weights: dict[str, float] = TARGET_WEIGHTS) -> dict[str, float]:
    """Montant cible par actif = equity × part gérée × exposition(régime) × poids.
    La part gérée (BUDGET_FRACTION) laisse le reste du compte au bot ML/DCA."""
    expo = REGIME_EXPOSURE.get(regime, 1.0)
    invested = max(equity, 0.0) * BUDGET_FRACTION * expo
    return {t: round(invested * w, 2) for t, w in weights.items()}


def rebalance_orders(current: dict[str, float], target: dict[str, float],
                     equity: float, drift_band: float = DRIFT_BAND,
                     min_order: float = MIN_ORDER) -> list[dict]:
    """Ordres pour rapprocher `current` (valeur $ par actif) de `target`.
    On ne touche une ligne que si l'écart dépasse la bande de tolérance ET le min.

    ⚠️ SEULS les actifs de l'univers cible (TARGET_WEIGHTS) sont touchés : les
    positions hors univers (actions du bot ML, ETF du DCA…) appartiennent aux
    autres stratégies du même compte — l'allocateur ne les liquide JAMAIS.
    (Avant le 07/07 : « hors cible → toujours liquidé » → il vendait NVDA/QQQ/VT.)"""
    orders = []
    for t in sorted(target):
        cur = float(current.get(t, 0.0))
        tgt = float(target.get(t, 0.0))
        diff = tgt - cur
        if abs(diff) < min_order:
            continue
        if equity > 0 and abs(diff) / equity < drift_band:
            continue   # dans la bande de tolérance → pas de churn
        orders.append({"ticker": t, "side": "buy" if diff > 0 else "sell",
                       "notional": round(abs(diff), 2),
                       "current": round(cur, 2), "target": round(tgt, 2)})
    return orders


# ── Données live (réseau) ─────────────────────────────────────────────────────

def current_vix() -> float | None:
    try:
        import yfinance as yf
        h = yf.Ticker("^VIX").history(period="5d")
        return round(float(h["Close"].dropna().iloc[-1]), 2)
    except Exception as e:
        log.warning(f"VIX indisponible : {e}")
        return None


def current_state() -> tuple[float | None, dict[str, float]]:
    """(equity Alpaca, {ticker: valeur $}) ou (None, {}) si Alpaca non configuré."""
    try:
        from trading_engine import ALPACA_API_KEY, get_account, get_positions
        if not ALPACA_API_KEY:
            return None, {}
        equity = float(get_account().get("equity", 0) or 0)
        current = {p.get("symbol"): float(p.get("market_value", 0) or 0)
                   for p in get_positions()}
        return equity, current
    except Exception as e:
        log.warning(f"État Alpaca indisponible : {e}")
        return None, {}


# ── État + déclencheur de rééquilibrage ──────────────────────────────────────

def _load_state() -> dict:
    import json
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(regime: str) -> None:
    from safe_json import dump_atomic
    dump_atomic(STATE_FILE, {"last_rebalance": date.today().isoformat(),
                             "last_regime": regime}, indent=2)


def should_rebalance(state: dict, regime: str, today: date,
                     min_days: int = REBALANCE_MIN_DAYS) -> tuple[bool, str]:
    """Rééquilibrer si : 1re fois, OU changement de régime (réactivité), OU ≥ min_days."""
    if not state or "last_rebalance" not in state:
        return True, "première allocation"
    if state.get("last_regime") != regime:
        return True, f"changement de régime ({state.get('last_regime')} → {regime})"
    try:
        elapsed = (today - date.fromisoformat(state["last_rebalance"])).days
    except Exception:
        return True, "état illisible"
    if elapsed >= min_days:
        return True, f"périodique ({elapsed} j)"
    return False, f"dernier il y a {elapsed} j, régime {regime} inchangé"


# ── Exécution paper (séquence ventes → achats) ───────────────────────────────

def execute_plan(orders: list[dict]) -> list[dict]:
    """Place les ordres : VENTES d'abord (libère le cash), puis ACHATS.
    Tous en notionnel — l'allocateur n'émet plus de liquidation totale
    (il ne gère que son univers, jamais les positions des autres stratégies)."""
    import time

    from trading_engine import place_simple_order
    results, sells, buys = [], [], []
    for o in orders:
        (sells if o["side"] == "sell" else buys).append(o)
    for o in sells:
        try:
            place_simple_order(o["ticker"], "sell", o["notional"])
            results.append({**o, "status": "ok"})
        except Exception as e:
            results.append({**o, "status": f"ERREUR: {e}"})
    if sells:
        time.sleep(5)                            # laisser le cash des ventes se libérer
    for o in buys:
        try:
            place_simple_order(o["ticker"], "buy", o["notional"])
            results.append({**o, "status": "ok"})
        except Exception as e:
            results.append({**o, "status": f"ERREUR: {e}"})
    return results


def _notify_rebalance(regime: str, results: list[dict]) -> None:
    try:
        from discord_alert import send_custom_alert
        ok = [r for r in results if r["status"] == "ok"]
        lines = "\n".join(f"{r['side'].upper()} {r['ticker']} {r['notional']:,.0f}$"
                          for r in ok) or "(aucun)"
        send_custom_alert(alert_type="SYSTEME",
                          title=f"⚖️ Allocateur rééquilibré — régime {regime}",
                          message=f"{len(ok)}/{len(results)} ordres placés (paper) :\n{lines}",
                          color="blue")
    except Exception as e:
        log.warning(f"Notif Discord : {e}")


def run_once(execute: bool = False, force: bool = False) -> list[dict]:
    state = _load_state()
    vix = current_vix()
    regime = regime_from_vix(vix, state.get("last_regime"))   # hystérésis vs dernier régime
    equity, current = current_state()
    if equity is None:
        if execute:
            print("Alpaca non configuré → impossible d'exécuter. Abandon.")
            return []
        print("Alpaca non configuré → dry-run sur capital fictif de 100 000 $.")
        equity, current = 100_000.0, {}

    target = target_dollars(equity, regime)
    orders = rebalance_orders(current, target, equity)

    print("=" * 60)
    print(f"  ALLOCATEUR — VIX {vix} → régime {regime} "
          f"(exposition {REGIME_EXPOSURE[regime]:.0%})")
    print(f"  Equity : {equity:,.0f} $")
    print("=" * 60)
    print("  Cibles  : " + " · ".join(f"{t} {v:,.0f}$" for t, v in target.items()))
    print("  Détenu  : " + (" · ".join(f"{t} {v:,.0f}$" for t, v in current.items())
                            if current else "(rien)"))
    print("  ── Plan de rééquilibrage ──")
    if not orders:
        print("    Rien à faire (tout est dans la bande de tolérance).")
    for o in orders:
        print(f"    {o['side'].upper():4} {o['ticker']:4} {o['notional']:>9,.0f}$"
              f"   (actuel {o['current']:,.0f}$ → cible {o['target']:,.0f}$)")
    print("=" * 60)

    if not execute:
        print("[DRY-RUN] Aucun ordre placé.  (--live pour exécuter en paper)")
        return orders

    # ── Exécution paper ──────────────────────────────────────────
    from trading_engine import is_market_open
    if not is_market_open():
        print("[LIVE] Marché fermé — aucun ordre (réessaie en séance).")
        return orders
    go, why = should_rebalance(state, regime, date.today())
    if force and not go:
        go, why = True, "forcé (--force)"
    if not go:
        print(f"[LIVE] Pas de rééquilibrage dû : {why}.")
        return orders
    if not orders:
        _save_state(regime)
        print("[LIVE] Déjà à la cible — état mis à jour, rien à placer.")
        return orders
    print(f"[LIVE] Rééquilibrage ({why}) — placement des ordres…")
    results = execute_plan(orders)
    _save_state(regime)
    ok = sum(1 for r in results if r["status"] == "ok")
    print(f"[LIVE] {ok}/{len(results)} ordres placés.")
    for r in results:
        if r["status"] != "ok":
            print(f"   ⚠️ {r['side'].upper()} {r['ticker']} : {r['status']}")
    _notify_rebalance(regime, results)
    return orders


def main() -> int:
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Allocateur passif réactif (objectif B)")
    ap.add_argument("--live", action="store_true",
                    help="placer réellement les ordres en PAPER (sinon : dry-run)")
    ap.add_argument("--force", action="store_true",
                    help="rééquilibrer maintenant même hors fenêtre mensuelle")
    args = ap.parse_args()
    run_once(execute=args.live, force=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
