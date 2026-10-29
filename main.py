"""
Agent de surveillance des marches boursiers — v3
-------------------------------------------------
Lancement : python main.py

Mode continu : l'agent tourne en boucle permanente sans attente.
  → Prix, Volume, VIX   : à chaque passage (données temps réel)
  → Technique, Insiders : toutes les 60 min max (données journalières)

Performance :
  - Appels yfinance (volume, technicals) pré-fetched en parallèle
  - Rate-limit Finnhub (60 req/min) géré avec un sleep séquentiel
  - Caches TTL dans volume_monitor et technical_monitor
"""

import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

# Console UTF-8 sûre (évite un crash cp1252 sur les emojis sous Windows)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from log_setup import setup_logging
log = setup_logging("main")   # logs/main.log rotatif + console

import alpaca_stream   # démarre le WebSocket Alpaca en arrière-plan
from config import NOTIFY, STOCKS, USER_INTERVALS, WATCHLISTS
from price_monitor     import check_price_change, get_pct_change
from volume_monitor    import check_volume_spike
from insider_monitor   import check_insider_trades
from insider_cluster   import check_insider_cluster
from vix_monitor       import get_vix_regime, check_vix_alerts, check_market_concentration
from technical_monitor import check_technicals
from alert_dedup       import already_sent, mark_sent
from discord_alert     import send_alerts
from trading_engine    import auto_execute, is_auto_trade_enabled

# Système de trading à règles : retiré (seul le bot ML trade). Voir la boucle.
RULES_TRADING_ENABLED = False

# Intervalles pilotés par le dashboard (page Config → user_config.json) :
#   slow_interval = délai min entre deux vérifs techniques/insiders (défaut 60 min)
#   fast_interval = pause entre deux passages complets (défaut : quasi-continu, 2 s)
SLOW_CHECK_INTERVAL = timedelta(minutes=int(USER_INTERVALS.get("slow_interval", 60)))
_fast_min = int(USER_INTERVALS.get("fast_interval", 0))
PASS_PAUSE_SEC = _fast_min * 60 if _fast_min > 0 else 2

last_slow_check: datetime | None = None
last_whale_scan_date: str | None = None   # scan 13F : 1×/jour (données trimestrielles)
last_calib_date: str | None = None        # calibration signaux ML : 1×/jour

# ── Surveillance taille des fichiers d'état (anti-emballement) ───────────────
import os as _os
_STATE_FILES = [
    "trade_log.json", "data/ml_signals.json", "data/portfolio_snapshots.json",
    "data/whale_holdings.json", "logs/ml_trades.json", "data/ml_trades.json",
]
_state_alert_day: dict[str, str] = {}   # fichier → jour de dernière alerte (anti-spam)


def _check_state_files() -> None:
    """Alerte SYSTÈME (temps réel) si un JSON d'état dépasse la taille max — détection
    précoce d'un emballement comme le trade_log.json de 11 Go (16/06). 1 alerte/jour/fichier."""
    try:
        max_mb = float(NOTIFY.get("state_file_max_mb", 50))
    except Exception:
        max_mb = 50.0
    base = _os.path.dirname(_os.path.abspath(__file__))
    today = datetime.now().strftime("%Y-%m-%d")
    for rel in _STATE_FILES:
        path = _os.path.join(base, rel)
        try:
            if not _os.path.exists(path):
                continue
            size_mb = _os.path.getsize(path) / (1024 * 1024)
        except OSError:
            continue
        if size_mb <= max_mb:
            continue
        if _state_alert_day.get(rel) == today:
            continue   # déjà alerté aujourd'hui
        _state_alert_day[rel] = today
        log.error(f"[STATE] {rel} = {size_mb:.0f} Mo (> {max_mb:.0f}) — emballement probable")
        try:
            from discord_alert import send_custom_alert
            send_custom_alert(
                alert_type="SYSTEME",
                title=f"🚨 Fichier d'état anormalement gros — {rel}",
                message=(f"**{rel}** atteint **{size_mb:,.0f} Mo** (seuil {max_mb:.0f} Mo).\n"
                         f"👉 En clair : un fichier interne grossit anormalement — possible "
                         f"emballement (écritures en boucle). À vérifier avant qu'il sature "
                         f"le disque ou bloque le dashboard."),
                color="red",
            )
        except Exception as e:
            log.debug(f"alerte taille fichier non envoyée : {e}")

# Nombre de workers pour les pré-fetches yfinance (pas de rate-limit)
_YFINANCE_WORKERS = min(10, len(STOCKS))


def _run_whale_scan_bg() -> None:
    """Scan 13F des grands fonds en arrière-plan (ne bloque pas la surveillance)."""
    try:
        import whale_tracker
        print("  🐋 Scan whales 13F lancé en arrière-plan (SEC EDGAR)...")
        res = whale_tracker.run_scan(quiet=False)
        print(f"  🐋 Whales : {res['updated']} dépôt(s) mis à jour, {res['alerts']} alerte(s)")
    except Exception:
        log.exception("Scan whales 13F en échec")


def _run_ml_calibration_bg() -> None:
    """Calibration des signaux ML (prob vs réalisé J+5) — 1×/jour, en fond."""
    try:
        from ml.calibration import run_update
        s = run_update(quiet=True)
        if s.get("n_evaluated"):
            print(f"  🎯 Calibration ML : {s['n_evaluated']} signal(aux) évalué(s) — "
                  f"réussite {s['hit_rate']:.0%} (prob moyenne {s['avg_prob']:.0%})")
    except Exception:
        log.exception("Calibration ML en échec")


# ── Vérification temps réel (chaque passage) ─────────────────

def run_fast_checks() -> list[dict]:
    """Prix, Volume, VIX — retourne toutes les alertes détectées."""
    now = datetime.now()
    print(f"\n[{now.strftime('%H:%M:%S')}] ⚡ Prix / Volume / VIX...")

    vix_data   = get_vix_regime()
    vix_alerts = [a for a in check_vix_alerts(vix_data or {}) if not already_sent(a)]
    if vix_data:
        print(f"  VIX={vix_data['vix']:.1f} | {vix_data['regime']} | {vix_data['vix_change']:+.1f}%")

    # ── Pré-fetch volumes en parallèle (yfinance, pas de rate-limit) ─
    print(f"  Pré-fetch volumes ({len(STOCKS)} tickers)...", end=" ", flush=True)
    volume_prefetch: dict[str, dict | None] = {}
    with ThreadPoolExecutor(max_workers=_YFINANCE_WORKERS) as ex:
        futures = {ex.submit(check_volume_spike, t): t for t in STOCKS}
        for fut in as_completed(futures):
            volume_prefetch[futures[fut]] = fut.result()
    print("OK")

    price_alerts  = []
    volume_alerts = []

    for ticker in STOCKS:
        print(f"  {ticker:<8}", end="", flush=True)

        # Le sleep ne sert qu'au rate-limit Finnhub (60 req/min). Si le prix
        # vient du WebSocket Alpaca (~30 symboles), aucun appel REST n'a lieu
        # → pas d'attente. Passage ~5s au lieu de ~40s quand le stream est actif.
        streamed = alpaca_stream.get_price(ticker) is not None

        price = check_price_change(ticker)
        if price and not already_sent(price):
            price_alerts.append(price)
            print(f" | PRIX {price['direction']} {price['pct_change']:+.1f}%", end="")

        # yfinance — pré-fetché, résultat instantané
        volume = volume_prefetch.get(ticker)
        if volume and not already_sent(volume):
            volume_alerts.append(volume)
            print(f" | VOL {volume['volume_ratio']}x", end="")

        print()
        if not streamed:
            time.sleep(1.0)   # Finnhub : max 60 req/min

    # ── Filtre de marché : ne garder que les titres qui se DISTINGUENT ──
    # Quand tout le marché baisse de 2 %, 25 alertes "BAISSE" individuelles
    # n'apportent rien : on les absorbe et on émet UNE alerte MARCHE globale.
    spy_pct = get_pct_change("SPY")
    if spy_pct is not None and price_alerts:
        rel_min = NOTIFY["price_rel_market_pct"]
        abs_min = NOTIFY["price_abs_pct"]
        kept = [a for a in price_alerts
                if abs(a["pct_change"] - spy_pct) >= rel_min
                or abs(a["pct_change"]) >= abs_min]
        dropped = len(price_alerts) - len(kept)
        if dropped:
            print(f"  Filtre marché : {dropped} alerte(s) prix absorbée(s) "
                  f"(SPY {spy_pct:+.1f}%)")
        price_alerts = kept
    if spy_pct is not None and abs(spy_pct) >= NOTIFY["market_move_pct"]:
        market_alert = {"type": "MARCHE", "ticker": "SPY",
                        "direction": "HAUSSE" if spy_pct > 0 else "BAISSE"}
        if not already_sent(market_alert):
            from discord_alert import send_custom_alert
            direction = "hausse" if spy_pct > 0 else "baisse"
            if send_custom_alert(
                    alert_type="MARCHE", ticker="SPY",
                    title=f"Marché en {direction} généralisée — SPY {spy_pct:+.1f}%",
                    message=("Mouvement d'ensemble du marché : les alertes prix "
                             "des titres qui suivent simplement l'indice sont "
                             "regroupées ici (détail par titre sur le dashboard)."),
                    color="green" if spy_pct > 0 else "red"):
                mark_sent(market_alert)

    total = len(price_alerts) + len(volume_alerts) + len(vix_alerts)
    if total == 0:
        print("  Rien à signaler.")
        return []

    ok = send_alerts(
        price_alerts   = price_alerts,
        volume_alerts  = volume_alerts,
        insider_alerts = [],
        timestamp      = now.strftime("%d/%m/%Y à %H:%M"),
        vix_data       = vix_data,
        vix_alerts     = vix_alerts,
    )
    if ok:
        for a in price_alerts + volume_alerts + vix_alerts:
            mark_sent(a)
        log.info(f"Alertes traitées : {total} (prix/volume/vix)")
    else:
        log.warning("Échec Discord — alertes non marquées, seront renvoyées")

    return price_alerts + volume_alerts + vix_alerts


# ── Vérification journalière (toutes les 60 min max) ─────────

def run_slow_checks() -> list[dict]:
    """Technique, Insiders, Cluster, Concentration — retourne les alertes."""
    now = datetime.now()
    print(f"\n[{now.strftime('%H:%M:%S')}] 🔍 Technique / Insiders / Cluster...")

    # ── Pré-fetch technicals en parallèle (yfinance, pas de rate-limit) ─
    print(f"  Pré-fetch technicals ({len(STOCKS)} tickers)...", end=" ", flush=True)
    tech_prefetch: dict[str, list] = {}
    with ThreadPoolExecutor(max_workers=_YFINANCE_WORKERS) as ex:
        futures = {ex.submit(check_technicals, t): t for t in STOCKS}
        for fut in as_completed(futures):
            tech_prefetch[futures[fut]] = fut.result()
    print("OK")

    insider_alerts   = []
    cluster_alerts   = []
    technical_alerts = []

    for ticker in STOCKS:
        print(f"  {ticker:<8}", end="", flush=True)

        # Finnhub — rate-limited
        insiders = check_insider_trades(ticker)
        new_ins  = [a for a in insiders if not already_sent(a)]
        insider_alerts.extend(new_ins)
        if new_ins:
            print(f" | INSIDER x{len(new_ins)}", end="")

        cluster = check_insider_cluster(ticker)
        if cluster and not already_sent(cluster):
            cluster_alerts.append(cluster)
            print(f" | CLUSTER {cluster['insider_count']} insiders", end="")

        # yfinance — pré-fetché, résultat instantané
        technicals = tech_prefetch.get(ticker, [])
        new_tech   = [a for a in technicals if not already_sent(a)]
        technical_alerts.extend(new_tech)
        if new_tech:
            print(f" | TECH: {', '.join(a['type'] for a in new_tech)}", end="")

        print()
        time.sleep(1.0)   # Finnhub : max 60 req/min

    concentration = check_market_concentration()
    if concentration and already_sent(concentration):
        concentration = None

    vix_data = get_vix_regime()
    total = len(insider_alerts) + len(cluster_alerts) + len(technical_alerts) + (1 if concentration else 0)

    if total == 0:
        print("  Rien à signaler.")
        return []

    ok = send_alerts(
        price_alerts     = [],
        volume_alerts    = [],
        insider_alerts   = insider_alerts,
        timestamp        = now.strftime("%d/%m/%Y à %H:%M"),
        vix_data         = vix_data,
        vix_alerts       = [],
        technical_alerts = technical_alerts,
        cluster_alerts   = cluster_alerts,
        concentration    = concentration,
    )
    if ok:
        for a in insider_alerts + cluster_alerts + technical_alerts:
            mark_sent(a)
        if concentration:
            mark_sent(concentration)
        log.info(f"Alertes traitées : {total} (technique/insiders/cluster)")
    else:
        log.warning("Échec Discord — alertes non marquées, seront renvoyées")

    return insider_alerts + cluster_alerts + technical_alerts


# ── Boucle principale ─────────────────────────────────────────

def main():
    global last_slow_check, last_whale_scan_date, last_calib_date

    print("=" * 60)
    print("  Agent Marché Boursier v3 — Mode continu")
    print("=" * 60)
    for secteur, tickers in WATCHLISTS.items():
        print(f"  {secteur:<20} : {', '.join(tickers)}")
    print(f"\n  Temps réel    : chaque passage (~35s / {len(STOCKS)} stocks)")
    print("  Journalier    : toutes les 60 min max")
    print(f"  Total actions : {len(STOCKS)}")
    print("=" * 60)
    print("\nAgent actif en continu. Ctrl+C pour arrêter.\n")

    # Démarrer le stream de prix Alpaca (temps réel, non-bloquant)
    # Limité à 30 symboles (plan gratuit) priorisés par l'intérêt des whales ;
    # le reste de la watchlist bascule sur yfinance (~1s de latence).
    from stream_symbols import get_stream_symbols
    stream_syms = get_stream_symbols()
    stream_ok = alpaca_stream.start(stream_syms)
    if stream_ok:
        print(f"  ✅ Alpaca WebSocket actif — {len(stream_syms)} symboles en temps réel "
              f"(priorisés whales)")
        time.sleep(2.0)   # laisse le stream s'initialiser avant le 1er scan
    else:
        print("  ⚠️  Alpaca WebSocket inactif — fallback Finnhub/yfinance REST")

    passage = 0

    while True:
        passage += 1
        print(f"\n{'─'*50}")
        print(f"  Passage #{passage} — {datetime.now().strftime('%H:%M:%S')}")
        print(f"{'─'*50}")

        all_alerts = []

        # ── Temps réel : chaque passage ──────────────────────
        try:
            fast_alerts = run_fast_checks()
            all_alerts.extend(fast_alerts)
        except Exception:
            log.exception("Fast checks en échec")

        # ── Journalier : seulement si 60 min écoulées ────────
        now = datetime.now()
        if last_slow_check is None or (now - last_slow_check) >= SLOW_CHECK_INTERVAL:
            last_slow_check = now   # mis à jour même en cas d'erreur pour éviter les tempêtes d'appels
            try:
                slow_alerts = run_slow_checks()
                all_alerts.extend(slow_alerts)
                next_slow = now + SLOW_CHECK_INTERVAL
                print(f"  Prochaine vérif. journalière : {next_slow.strftime('%H:%M:%S')}")
            except Exception:
                log.exception("Slow checks en échec — réessai dans 60 min")

        # ── Digest horaire (1 message/heure en séance — regroupe signaux,
        #    mouvements, P&L ; remplace le spam d'1 message par signal) ───────
        try:
            import hourly_digest
            hourly_digest.maybe_send()
        except Exception:
            log.exception("Digest horaire en échec")

        # ── Résumé journalier (1×/jour après la clôture US, tampon interne) ─
        try:
            import daily_summary
            daily_summary.maybe_send()
        except Exception:
            log.exception("Résumé journalier en échec")

        # ── Bilan mensuel (1×/mois au premier passage du nouveau mois) ─────
        try:
            import monthly_report
            monthly_report.maybe_send()
        except Exception:
            log.exception("Bilan mensuel en échec")

        # ── Surveillance taille des fichiers d'état (anti-emballement) ──────
        try:
            _check_state_files()
        except Exception:
            log.debug("check state files en échec", exc_info=True)

        # ── Suivi whales (13F SEC) : une fois par jour, en arrière-plan ────
        today_str = datetime.now().strftime("%Y-%m-%d")
        if last_whale_scan_date != today_str:
            last_whale_scan_date = today_str   # marqué avant pour éviter les re-essais en boucle
            threading.Thread(target=_run_whale_scan_bg, daemon=True,
                             name="whale-scan").start()

        # ── Calibration signaux ML (prob vs réalisé J+5) : 1×/jour, en fond ─
        if last_calib_date != today_str:
            last_calib_date = today_str
            threading.Thread(target=_run_ml_calibration_bg, daemon=True,
                             name="ml-calibration").start()

        # ── Trading automatique (système à RÈGLES — retiré) ───
        # Seul le bot ML trade (CONTEXT.md). auto_trade.json était resté à
        # enabled=true depuis le 10/06 : ce système achetait encore (TSLA, RTX)
        # sur le même compte, sans stop géré. Coupé dans le code : réactiver
        # demande de passer RULES_TRADING_ENABLED à True EN CONNAISSANCE DE CAUSE.
        if RULES_TRADING_ENABLED and all_alerts and is_auto_trade_enabled():
            try:
                trades = auto_execute(all_alerts)
                if trades:
                    print(f"  🤖 Trading — {len(trades)} ordre(s) passé(s)")
            except Exception:
                log.exception("Trading auto en échec")

        # Pause entre passages (configurable via le dashboard, page Config)
        time.sleep(PASS_PAUSE_SEC)


if __name__ == "__main__":
    main()
