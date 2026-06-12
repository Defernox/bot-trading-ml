"""
daily_summary.py — Résumé journalier Discord, envoyé après la clôture US.

UN message par jour de bourse (~16h10 ET = 22h10 Paris) qui condense tout :
  - marché (SPY/QQQ/VIX du jour) + régime
  - portefeuille (equity Alpaca+IBKR, P&L du jour, positions)
  - trades du bot ML du jour
  - activité watchlist agrégée depuis alerts.db (mouvements, volumes,
    signaux techniques, insiders) — tout ce qui ne pousse plus en continu

Appelé par main.py à chaque passage (maybe_send, coût quasi nul grâce au
tampon data/last_summary.txt). Test manuel :
    .\\venv\\Scripts\\python.exe daily_summary.py --print   # n'envoie pas
    .\\venv\\Scripts\\python.exe daily_summary.py --force   # envoie maintenant
"""

from __future__ import annotations

import sys
from datetime import date, datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import alert_db

ET = ZoneInfo("America/New_York")
STAMP = Path(__file__).parent / "data" / "last_summary.txt"
CLOSE = dtime(16, 0)   # clôture NYSE


def _cfg() -> dict:
    try:
        from config import NOTIFY
        return dict(NOTIFY.get("daily_summary") or {})
    except Exception:
        return {}


# ── Collecte ──────────────────────────────────────────────────

def _market_snapshot() -> dict:
    """SPY/QQQ/VIX du jour via yfinance (échec partiel toléré)."""
    out = {}
    try:
        import yfinance as yf
        for sym, key in (("SPY", "spy"), ("QQQ", "qqq"), ("^VIX", "vix")):
            try:
                fi = yf.Ticker(sym).fast_info
                last, prev = float(fi.last_price), float(fi.previous_close)
                out[key] = {"last": round(last, 2),
                            "pct": round((last / prev - 1.0) * 100, 2)}
            except Exception:
                pass
    except Exception:
        pass
    return out


def _regime() -> dict:
    try:
        from ml.market_regime import get_regime
        return get_regime()
    except Exception:
        return {}


def _portfolio() -> dict:
    """Equity Alpaca (+ P&L jour) et IBKR NetLiquidation, positions."""
    out = {"alpaca": None, "ibkr": None, "positions": []}
    try:
        import trading_engine
        acct = trading_engine.get_account()
        equity, last = float(acct["equity"]), float(acct["last_equity"])
        out["alpaca"] = {"equity": equity, "day_pnl": equity - last,
                         "day_pct": (equity / last - 1.0) * 100 if last else 0.0}
        for p in trading_engine.get_positions():
            out["positions"].append({
                "symbol": p.get("symbol"), "qty": p.get("qty"),
                "pnl_pct": float(p.get("unrealized_plpc") or 0) * 100,
            })
    except Exception:
        pass
    try:
        import ibkr_account
        ib = ibkr_account.get_account()
        if ib and ib.get("net_liquidation"):
            out["ibkr"] = {"equity": float(ib["net_liquidation"])}
    except Exception:
        pass
    return out


def _ml_trades_today() -> list[dict]:
    """Signaux/ordres ML du jour (data/ml_signals.json)."""
    import json
    path = Path(__file__).parent / "data" / "ml_signals.json"
    today = date.today().isoformat()
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
        return [e for e in entries if str(e.get("ts", "")).startswith(today)]
    except Exception:
        return []


def _alerts_today() -> dict[str, list[dict]]:
    today = date.today().isoformat()
    groups: dict[str, list[dict]] = {}
    for a in alert_db.query_alerts(since_date=today, limit=500):
        if a.get("type") in ("RESUME", "_dedup"):
            continue
        groups.setdefault(a["type"], []).append(a)
    return groups


def _pockets_day_change() -> dict:
    """Valeur + variation jour de chaque poche (2 derniers snapshots)."""
    import json
    path = Path(__file__).parent / "data" / "portfolio_snapshots.json"
    try:
        snaps = json.loads(path.read_text(encoding="utf-8"))
        if not snaps:
            return {}

        def _val(p):
            return float(p.get("market_value", 0) if isinstance(p, dict) else p or 0)

        last = {k: _val(v) for k, v in (snaps[-1].get("pockets") or {}).items()}
        prev = {k: _val(v) for k, v in (snaps[-2].get("pockets") or {}).items()} \
            if len(snaps) >= 2 else {}
        return {k: {"value": v, "change": v - prev.get(k, v)}
                for k, v in last.items()}
    except Exception:
        return {}


def _trades_by_strategy() -> dict:
    """Activité du jour par stratégie (trade_log.json, champ ia_reason)."""
    import json
    path = Path(__file__).parent / "trade_log.json"
    today = date.today().isoformat()
    out: dict[str, dict] = {}
    try:
        for t in json.loads(path.read_text(encoding="utf-8")):
            if not str(t.get("date", "")).startswith(today):
                continue
            reason = str(t.get("ia_reason") or "manuel")
            strategy = ("Bot ML" if reason.startswith("Bot ML")
                        else "DCA" if reason.startswith("DCA")
                        else "manuel")
            s = out.setdefault(strategy, {"n": 0, "notional": 0.0})
            s["n"] += 1
            s["notional"] += float(t.get("notional") or 0)
    except Exception:
        pass
    return out


def _reconciliation() -> list[str]:
    try:
        import reconcile
        return reconcile.run_checks()
    except Exception as e:
        return [f"contrôles indisponibles : {e}"]


def collect() -> dict:
    return {"date": date.today().isoformat(), "market": _market_snapshot(),
            "regime": _regime(), "portfolio": _portfolio(),
            "ml_trades": _ml_trades_today(), "alerts": _alerts_today(),
            "pockets": _pockets_day_change(),
            "strategies": _trades_by_strategy(),
            "anomalies": _reconciliation()}


# ── Mise en forme ─────────────────────────────────────────────

def _fmt_pct(v: float) -> str:
    return f"{v:+.2f}%"


def build_fields(d: dict) -> tuple[str, list[dict]]:
    """(description, fields) de l'embed résumé — fonction pure, testable."""
    m, reg, pf = d["market"], d["regime"], d["portfolio"]

    desc = []
    if m.get("spy"):
        desc.append(f"**SPY** {_fmt_pct(m['spy']['pct'])}")
    if m.get("qqq"):
        desc.append(f"**QQQ** {_fmt_pct(m['qqq']['pct'])}")
    if m.get("vix"):
        desc.append(f"**VIX** {m['vix']['last']}")
    line = " · ".join(desc) if desc else "Données marché indisponibles"
    if reg.get("regime"):
        line += f"\nRégime : **{reg['regime'].upper()}**"
        if reg.get("source") and "trend" in str(reg["source"]):
            line += f" ({reg['source']})"
    fields: list[dict] = []

    # Portefeuille
    pf_lines = []
    total = 0.0
    if pf.get("alpaca"):
        a = pf["alpaca"]
        total += a["equity"]
        pf_lines.append(f"Alpaca **${a['equity']:,.0f}** "
                        f"({_fmt_pct(a['day_pct'])} · {a['day_pnl']:+,.0f}$ aujourd'hui)")
    if pf.get("ibkr"):
        total += pf["ibkr"]["equity"]
        pf_lines.append(f"IBKR **${pf['ibkr']['equity']:,.0f}**")
    if len(pf_lines) > 1:
        pf_lines.insert(0, f"Total **${total:,.0f}**")
    pos = pf.get("positions") or []
    if pos:
        top = sorted(pos, key=lambda p: -abs(p["pnl_pct"]))[:6]
        pf_lines.append(", ".join(f"{p['symbol']} {_fmt_pct(p['pnl_pct'])}" for p in top)
                        + (f" (+{len(pos) - 6} autres)" if len(pos) > 6 else ""))
    if pf_lines:
        fields.append({"name": f"💼 Portefeuille ({len(pos)} positions)",
                       "value": "\n".join(pf_lines), "inline": False})

    # Trades ML du jour — seuls les ordres EXÉCUTÉS sont détaillés ; les
    # simples signaux (non tradés) ne sont que comptés.
    trades = d["ml_trades"]
    from constants import ML_STATUS_SIGNAL_ONLY
    executed = [t for t in trades
                if float(t.get("notional") or 0) > 0
                and str(t.get("status", "")).lower() not in ML_STATUS_SIGNAL_ONLY]
    if executed:
        lines = [f"**{t.get('ticker')}** {t.get('side', '?').upper()} "
                 f"~${float(t.get('notional') or 0):,.0f} "
                 f"(prob {float(t.get('prob') or 0):.0%}, {t.get('status', '?')})"
                 for t in executed[:8]]
        if len(trades) > len(executed):
            lines.append(f"*+ {len(trades) - len(executed)} signal(aux) étudié(s) non tradé(s)*")
        fields.append({"name": f"🤖 Bot ML — {len(executed)} ordre(s) exécuté(s)",
                       "value": "\n".join(lines), "inline": False})
    elif trades:
        best = max(float(t.get("prob") or 0) for t in trades)
        fields.append({"name": "🤖 Bot ML",
                       "value": f"Aucun ordre exécuté · {len(trades)} signal(aux) "
                                f"étudié(s) (meilleure prob {best:.0%})",
                       "inline": False})
    else:
        fields.append({"name": "🤖 Bot ML", "value": "Aucun trade aujourd'hui",
                       "inline": False})

    # Par poche (valeur + variation jour) et activité par stratégie
    pockets = d.get("pockets") or {}
    if pockets:
        labels = {"passive_etf": "ETF passif", "active_stocks": "Actions",
                  "forex_options": "Forex/Opt", "cash_reserve": "Cash"}
        lines = [f"{labels.get(k, k)} **${v['value']:,.0f}** ({v['change']:+,.0f}$)"
                 for k, v in sorted(pockets.items(), key=lambda x: -x[1]["value"])]
        strat = d.get("strategies") or {}
        if strat:
            lines.append("Ordres du jour : " + " · ".join(
                f"{name} {s['n']}× (${s['notional']:,.0f})"
                for name, s in strat.items()))
        fields.append({"name": "📂 Par poche / stratégie",
                       "value": "\n".join(lines)[:1024], "inline": False})

    # Contrôles de réconciliation broker (reconcile.py)
    anomalies = d.get("anomalies") or []
    fields.append({"name": "🔎 Contrôles broker",
                   "value": ("✅ Tous les contrôles passent" if not anomalies
                             else "\n".join(f"⚠️ {a}" for a in anomalies[:6])),
                   "inline": False})

    # Activité watchlist (agrégée depuis alerts.db)
    al = d["alerts"]
    act = []
    if al.get("PRIX"):
        moves = sorted(al["PRIX"],
                       key=lambda a: -abs(a.get("data", {}).get("pct_change") or 0))
        tops = ", ".join(f"{a['ticker']} {_fmt_pct(a.get('data', {}).get('pct_change') or 0)}"
                         for a in moves[:5])
        act.append(f"**{len(moves)} mouvement(s)** vs marché : {tops}")
    if al.get("VOLUME"):
        act.append(f"**{len(al['VOLUME'])} volume(s) anormal(aux)** : "
                   + ", ".join(a["ticker"] for a in al["VOLUME"][:6]))
    if al.get("TECHNIQUE"):
        by_sig: dict[str, list[str]] = {}
        for a in al["TECHNIQUE"]:
            sig = a.get("title", "?").split(" ")[0]
            by_sig.setdefault(sig, []).append(a["ticker"])
        act.append("Signaux : " + " · ".join(
            f"{sig} ({', '.join(t[:5])})" for sig, t in by_sig.items()))
    if al.get("INSIDER"):
        act.append(f"**{len(al['INSIDER'])} transaction(s) insider** : "
                   + ", ".join({a["ticker"] for a in al["INSIDER"]}))
    if al.get("WHALE"):
        act.append(f"🐋 {len(al['WHALE'])} alerte(s) whale 13F")
    if act:
        fields.append({"name": "📡 Activité watchlist du jour",
                       "value": "\n".join(act)[:1024], "inline": False})
    else:
        fields.append({"name": "📡 Activité watchlist",
                       "value": "Journée calme — rien de notable", "inline": False})
    return line, fields


# ── Envoi / planification ─────────────────────────────────────

def send(force: bool = False, dry: bool = False) -> bool:
    d = collect()
    desc, fields = build_fields(d)
    if dry:
        import json
        print(desc)
        print(json.dumps(fields, indent=2, ensure_ascii=False))
        return True
    from discord_alert import send_custom_alert
    spy_pct = (d["market"].get("spy") or {}).get("pct") or 0.0
    ok = send_custom_alert(
        alert_type="RESUME",
        title=f"📊 Résumé de séance — {d['date']}",
        message=desc, fields=fields,
        color="green" if spy_pct >= 0 else "red",
        data={"date": d["date"]},
    )
    if ok:
        STAMP.parent.mkdir(exist_ok=True)
        STAMP.write_text(date.today().isoformat(), encoding="utf-8")
    return ok


def maybe_send() -> bool:
    """À appeler dans la boucle de main.py — envoie 1×/jour après la clôture."""
    cfg = _cfg()
    if not cfg.get("enabled", True):
        return False
    now_et = datetime.now(ET)
    if now_et.weekday() >= 5:          # week-end
        return False
    after = int(cfg.get("after_close_minutes", 10))
    close_dt = now_et.replace(hour=CLOSE.hour, minute=CLOSE.minute,
                              second=0, microsecond=0)
    if now_et < close_dt or (now_et - close_dt).total_seconds() < after * 60:
        return False
    try:
        if STAMP.exists() and STAMP.read_text(encoding="utf-8").strip() \
                == date.today().isoformat():
            return False
    except Exception:
        pass
    print(f"  📊 Envoi du résumé de séance ({now_et:%H:%M} ET)...")
    return send()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if "--print" in sys.argv:
        send(dry=True)
    elif "--force" in sys.argv:
        print("Envoyé" if send(force=True) else "Échec envoi")
    else:
        print("Usage : daily_summary.py --print | --force")
