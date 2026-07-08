"""
monthly_report.py — Bilan mensuel Discord, envoyé au premier passage d'un
nouveau mois (rattrapage automatique si le PC était éteint le 1er).

UN message par mois qui condense le mois ÉCOULÉ :
  - P&L du mois ($ et %, rendements « pontés » par broker) vs SPY + alpha
  - valeur du portefeuille en fin de mois (détail Alpaca / IBKR)
  - meilleure et pire journée
  - activité par stratégie (Bot ML / DCA / manuel, depuis trade_log.json)
  - calibration ML (réussite réelle vs prob annoncée)
  - risque (Sharpe 30 j, drawdown)

Appelé par la boucle de main.py via maybe_send() (tampon data/last_monthly.txt,
format "YYYY-MM" du dernier mois TRAITÉ). Mois sans aucune donnée → pas de
message, mais le tampon est posé (pas de spam au premier déploiement).

Test manuel :
    .\\venv\\Scripts\\python.exe monthly_report.py --month 2026-07 --print
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path

log = logging.getLogger("monthly_report")

ROOT  = Path(__file__).parent
STAMP = ROOT / "data" / "last_monthly.txt"

MOIS_FR = ["", "janvier", "février", "mars", "avril", "mai", "juin", "juillet",
           "août", "septembre", "octobre", "novembre", "décembre"]


def _cfg() -> dict:
    try:
        from config import NOTIFY
        return dict(NOTIFY.get("monthly_report") or {})
    except Exception:
        return {}


def month_bounds(year: int, month: int) -> tuple[str, str]:
    """(1er jour, dernier jour) du mois en ISO."""
    start = date(year, month, 1)
    end = (date(year + 1, 1, 1) if month == 12
           else date(year, month + 1, 1)) - timedelta(days=1)
    return start.isoformat(), end.isoformat()


# ── Collecte (loaders injectables → testable hors ligne) ─────────────────────

def _load_snaps() -> list[dict]:
    try:
        return json.loads((ROOT / "data" / "portfolio_snapshots.json")
                          .read_text(encoding="utf-8"))
    except Exception:
        return []


def _load_spy() -> tuple[list[str], list[float]] | None:
    try:
        import yfinance as yf
        h = yf.Ticker("SPY").history(period="1y", interval="1d")["Close"].dropna()
        return [d.date().isoformat() for d in h.index], [float(v) for v in h.values]
    except Exception:
        return None


def _load_trades() -> list[dict]:
    try:
        from trading_engine import get_trade_log
        return get_trade_log()
    except Exception:
        return []


def _load_calib() -> dict:
    try:
        from ml.calibration import summary
        return summary()
    except Exception:
        return {}


def collect(year: int, month: int, *, snaps=None, spy=None,
            trades=None, calib=None) -> dict | None:
    """Toutes les données du bilan. None si le mois n'a aucun snapshot."""
    from ml.portfolio_tracker import benchmark_period_pct, period_pnl

    snaps  = _load_snaps() if snaps is None else snaps
    start, end = month_bounds(year, month)
    in_month = [s for s in snaps if start <= str(s.get("timestamp", ""))[:10] <= end]
    if not in_month:
        return None
    upto = [s for s in snaps if str(s.get("timestamp", ""))[:10] <= end]

    perf = period_pnl(upto, start)

    # SPY à périmètre égal (fenêtre bornée au 1er snapshot si l'historique
    # démarre en cours de mois — même règle que le dashboard)
    spy = _load_spy() if spy is None else spy
    spy_pct = alpha = None
    if spy:
        first_day = str(upto[0].get("timestamp", ""))[:10]
        bench_start = ((date.fromisoformat(first_day) + timedelta(days=1)).isoformat()
                       if start <= first_day else start)
        s_dates  = [d for d in spy[0] if d <= end]
        s_closes = spy[1][:len(s_dates)]
        spy_pct = benchmark_period_pct(s_dates, s_closes, bench_start)
        if spy_pct is not None:
            alpha = round(perf["pct"] - spy_pct, 2)

    # Meilleure / pire journée du mois
    days = [(str(s["timestamp"])[:10], float(s.get("daily_return", 0) or 0))
            for s in in_month]
    best  = max(days, key=lambda x: x[1])
    worst = min(days, key=lambda x: x[1])

    # Activité par stratégie (trade_log garde les ~100 derniers ordres)
    trades = _load_trades() if trades is None else trades
    strat: dict[str, dict] = {}
    prefix = f"{year}-{month:02d}"
    for t in trades:
        if not str(t.get("date", "")).startswith(prefix):
            continue
        reason = str(t.get("ia_reason") or "manuel")
        name = ("Bot ML" if reason.startswith("Bot ML")
                else "DCA" if reason.startswith("DCA")
                else "Allocateur" if "llocateur" in reason else "manuel")
        s = strat.setdefault(name, {"n": 0, "notional": 0.0})
        s["n"] += 1
        s["notional"] += float(t.get("notional") or 0)

    last = in_month[-1]
    return {
        "year": year, "month": month, "start": start, "end": end,
        "perf": perf, "spy_pct": spy_pct, "alpha": alpha,
        "end_value":  float(last.get("portfolio_value", 0) or 0),
        "end_alpaca": last.get("equity_alpaca"),
        "end_ibkr":   last.get("equity_ibkr"),
        "best": best, "worst": worst,
        "n_days": len(in_month),
        "strategies": strat,
        "calibration": _load_calib() if calib is None else calib,
        "sharpe_30d":   last.get("sharpe_30d"),
        "max_drawdown": last.get("max_drawdown"),
    }


# ── Mise en forme (pure, testable) ────────────────────────────────────────────

def build_embed(d: dict) -> tuple[str, str, list[dict], str]:
    """(title, description, fields, color) de l'embed bilan."""
    mois = f"{MOIS_FR[d['month']]} {d['year']}"
    p = d["perf"]
    up = p["pnl"] >= 0

    desc = (f"Portefeuille en fin de mois : **${d['end_value']:,.0f}**"
            + (f" (Alpaca ${d['end_alpaca']:,.0f} · IBKR ${d['end_ibkr']:,.0f})"
               if d.get("end_alpaca") and d.get("end_ibkr") else "")
            + f"\n**P&L du mois : {'+' if up else ''}{p['pnl']:,.0f} $ "
              f"({p['pct']:+.2f} %)**")
    if d.get("spy_pct") is not None:
        verdict = "devant" if d["alpha"] >= 0 else "derrière"
        desc += (f" · SPY {d['spy_pct']:+.2f} % → **{verdict} l'indice "
                 f"(α {d['alpha']:+.2f} pt)**")
    desc += (f"\n👉 En clair : sur {d['n_days']} jour(s) suivi(s), le portefeuille "
             + ("a gagné" if up else "a perdu")
             + f" {abs(p['pnl']):,.0f} $ ce mois-ci.")

    fields: list[dict] = []
    fields.append({"name": "📈 Meilleure / 📉 pire journée", "inline": False,
                   "value": (f"{d['best'][0]} : **{d['best'][1]*100:+.2f} %** · "
                             f"{d['worst'][0]} : **{d['worst'][1]*100:+.2f} %**")})

    strat = d.get("strategies") or {}
    if strat:
        fields.append({"name": "🤖 Activité du mois", "inline": False,
                       "value": " · ".join(f"{k} {v['n']}× (${v['notional']:,.0f})"
                                           for k, v in sorted(strat.items()))})
    else:
        fields.append({"name": "🤖 Activité du mois", "inline": False,
                       "value": "Aucun ordre ce mois-ci"})

    c = d.get("calibration") or {}
    if c.get("n_evaluated"):
        gap = (c["hit_rate"] - c["avg_prob"]) * 100
        fields.append({"name": "🎯 Calibration ML (cumul)", "inline": False,
                       "value": (f"{c['n_evaluated']} signaux évalués — prob moyenne "
                                 f"{c['avg_prob']:.0%} → **{c['hit_rate']:.0%} gagnants** "
                                 f"(écart {gap:+.0f} pt)")})

    risk_bits = []
    if d.get("sharpe_30d") is not None:
        risk_bits.append(f"Sharpe 30 j **{d['sharpe_30d']:.2f}**")
    if d.get("max_drawdown") is not None:
        risk_bits.append(f"drawdown **{d['max_drawdown']*100:.2f} %**")
    if risk_bits:
        fields.append({"name": "🛡️ Risque", "value": " · ".join(risk_bits),
                       "inline": False})

    return (f"📆 Bilan mensuel — {mois}", desc, fields,
            "green" if up else "red")


# ── Envoi / planification ─────────────────────────────────────────────────────

def send(year: int, month: int, dry: bool = False) -> bool:
    d = collect(year, month)
    if d is None:
        log.info(f"[monthly] {year}-{month:02d} : aucun snapshot — bilan sauté")
        return False
    title, desc, fields, color = build_embed(d)
    if dry:
        print(title)
        print(desc)
        print(json.dumps(fields, indent=2, ensure_ascii=False))
        return True
    from discord_alert import send_custom_alert
    return send_custom_alert(alert_type="RESUME", title=title, message=desc,
                             fields=fields, color=color,
                             data={"month": f"{year}-{month:02d}"})


def maybe_send() -> bool:
    """À appeler dans la boucle de main.py — 1 bilan par mois (mois précédent),
    envoyé au premier passage du nouveau mois, rattrapé si PC éteint le 1er."""
    cfg = _cfg()
    if not cfg.get("enabled", True):
        return False
    today = date.today()
    cur = today.strftime("%Y-%m")
    try:
        if STAMP.exists() and STAMP.read_text(encoding="utf-8").strip() == cur:
            return False
    except Exception:
        pass
    prev_end = today.replace(day=1) - timedelta(days=1)
    ok = send(prev_end.year, prev_end.month)
    # Tampon posé même si mois vide (sinon re-tentative à chaque passage)
    STAMP.parent.mkdir(exist_ok=True)
    STAMP.write_text(cur, encoding="utf-8")
    if ok:
        print(f"  📆 Bilan mensuel {MOIS_FR[prev_end.month]} envoyé")
    return ok


if __name__ == "__main__":
    import argparse
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Bilan mensuel Discord")
    ap.add_argument("--month", help="mois cible YYYY-MM (défaut : mois précédent)")
    ap.add_argument("--print", action="store_true", dest="dry",
                    help="afficher sans envoyer")
    a = ap.parse_args()
    if a.month:
        y, m = int(a.month[:4]), int(a.month[5:7])
    else:
        pe = date.today().replace(day=1) - timedelta(days=1)
        y, m = pe.year, pe.month
    ok = send(y, m, dry=a.dry)
    print("OK" if ok else "Rien à envoyer (mois sans données)")
