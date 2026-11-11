"""
ml/alert_system.py — Système d'alertes du bot ML
=================================================
Canal : Telegram (TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID, bot distinct de
DreamJob — exploitation/telegram.py) dès qu'il est configuré ; sinon l'ancien
webhook Discord (DISCORD_WEBHOOK_URL), en attendant sa suppression.
En simulation (MLAlertSystem(simulation=True)), chaque message poussé porte
« 🧪 [SIMULATION] ».
Formats dédiés :
  - Signal ML (ticker, proba, features importantes)
  - Ordre exécuté (broker, côté, prix, SL, TP)
  - Stop touché / take-profit
  - Dérive d'allocation de poche
  - Drawdown critique
  - Rapport quotidien de performance
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Optional

import http_client
import requests

from exploitation.messages import Fiche, a_la_francaise, devise_de, montant, nombre, pct, quantite

log = logging.getLogger("alert_system")

from exploitation import chemins as _chemins  # noqa: E402
_ML_SIGNAL_LOG = _chemins.DONNEES / "ml_signals.json"
_ML_SIGNAL_LOG.parent.mkdir(exist_ok=True)

def _log_ml_signal(entry: dict) -> None:
    """Sauvegarde le signal ML localement pour le dashboard (200 max)."""
    try:
        history = []
        if _ML_SIGNAL_LOG.exists():
            try:
                history = json.loads(_ML_SIGNAL_LOG.read_text(encoding="utf-8"))
            except Exception:
                history = []
        history.insert(0, entry)
        from safe_json import dump_atomic
        dump_atomic(_ML_SIGNAL_LOG, history[:200])
    except Exception as e:
        log.warning(f"[ML SIGNAL LOG] {e}")


# ── Configuration ──────────────────────────────────────────────────────────────

WEBHOOK_URL: str = os.getenv("DISCORD_WEBHOOK_URL", "")
BOT_NAME:    str = "ML Trading Bot"
AVATAR_URL:  str = (
    "https://cdn.jsdelivr.net/gh/twitter/twemoji@14/assets/72x72/1f916.png"
)  # emoji robot

# Couleurs Discord (décimal)
_COLOR = {
    "buy":      0x3FB950,   # vert
    "sell":     0xF85149,   # rouge
    "info":     0x58A6FF,   # bleu
    "warning":  0xD29922,   # orange
    "critical": 0xFF0000,   # rouge vif
    "neutral":  0x8B949E,   # gris
}


# ── Envoi bas-niveau ───────────────────────────────────────────────────────────

def _send_embed(embed: dict, username: str = BOT_NAME) -> bool:
    """
    Envoie un embed Discord via webhook.

    Returns:
        True si envoi réussi, False sinon.
    """
    if not WEBHOOK_URL:
        log.warning("DISCORD_WEBHOOK_URL non configurée — alerte non envoyée")
        return False

    # Discord affiche ce timestamp dans le fuseau horaire du LECTEUR → l'heure
    # est toujours juste, quel que soit le fuseau de la machine qui envoie.
    embed.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
    payload = {
        "username":   username,
        "avatar_url": AVATAR_URL,
        "embeds":     [embed],
    }
    try:
        resp = http_client.post(WEBHOOK_URL, json=payload, timeout=10)
        resp.raise_for_status()
        return True
    except requests.RequestException as e:
        log.error(f"Erreur envoi Discord : {e}")
        return False


def _send_plain(message: str, username: str = BOT_NAME) -> bool:
    """Envoie un message texte simple."""
    if not WEBHOOK_URL:
        return False
    payload = {"username": username, "content": message}
    try:
        resp = http_client.post(WEBHOOK_URL, json=payload, timeout=10)
        resp.raise_for_status()
        return True
    except requests.RequestException as e:
        log.error(f"Erreur envoi Discord : {e}")
        return False


# ── Canal Telegram (prioritaire) ──────────────────────────────────────────────

_PREFIXE_SIMULATION = "🧪 [SIMULATION] "
_simulation: bool = False
_tg_cache: dict = {}


def _telegram():
    """Client Telegram depuis l'environnement (lu une fois), ou None."""
    if "tg" not in _tg_cache:
        from exploitation.telegram import Telegram
        _tg_cache["tg"] = Telegram.depuis_env()
        if _tg_cache["tg"] is None and not WEBHOOK_URL:
            log.warning("Ni Telegram ni Discord configuré — alertes visibles dans les journaux seulement")
    return _tg_cache["tg"]


def _sans_markdown(t) -> str:
    return re.sub(r"\*\*|`", "", str(t or ""))


def _embed_en_texte(embed: dict) -> str:
    """Embed Discord → texte brut lisible sur téléphone (sans mise en forme,
    donc sans risque de caractère mal échappé)."""
    lignes = [_sans_markdown(embed.get("title")).strip()]
    desc = _sans_markdown(embed.get("description")).strip()
    if desc:
        lignes += ["", desc]
    champs = embed.get("fields") or []
    if champs:
        lignes.append("")
        for f in champs:
            nom, val = _sans_markdown(f.get("name")).strip(), _sans_markdown(f.get("value")).strip()
            lignes += [f"{nom} :", val] if "\n" in val else [f"{nom} : {val}"]
    return "\n".join(lignes).strip()


def _fiche_generique(embed: dict):
    """Embed sans fiche dédiée → même mise en page (titre, texte, libellés en gras)."""
    corps = [_sans_markdown(embed.get("description")).strip()]
    for f in embed.get("fields") or []:
        nom, val = _sans_markdown(f.get("name")).strip(), _sans_markdown(f.get("value")).strip()
        corps.append(f"{nom} :\n{val}" if "\n" in val else f"{nom} : {val}")
    return Fiche.depuis_texte(_sans_markdown(embed.get("title")).strip(),
                              "\n".join(c for c in corps if c))


def _pousser(embed: dict) -> bool:
    """Envoie l'alerte sur Telegram (ou Discord à défaut). Sur Telegram, c'est
    la FICHE de l'alerte (embed["fiche"], exploitation/messages.py) qui part :
    l'embed ne sert plus qu'au repli Discord et au tableau de bord."""
    embed = dict(embed)
    fiche = embed.pop("fiche", None)
    if _simulation and "SIMULATION" not in str(embed.get("title", "")):
        embed["title"] = _PREFIXE_SIMULATION + str(embed.get("title", ""))
        if fiche is not None:
            fiche.titre = _PREFIXE_SIMULATION + fiche.titre
    tg = _telegram()
    if tg is not None:
        return tg.envoyer_fiche(fiche if fiche is not None else _fiche_generique(embed))
    return _send_embed(embed)


# ── Routage temps réel / digest (refonte 17/06) ──────────────────────────────
# Chaque alerte est TOUJOURS persistée (dashboard + digest horaire). Elle n'est
# POUSSÉE en direct sur Discord que si sa catégorie est dans notify.realtime_types
# (ORDRE, STOP, SYSTEME). Le reste (SIGNAL, DERIVE, …) est repris dans le digest
# horaire → fini le spam d'un message par signal/cycle.

def _realtime_allowed(category: str) -> bool:
    try:
        from config import NOTIFY
        rt = NOTIFY.get("realtime_types")
        if not rt:
            return True   # config absente → comportement historique (push)
        return category.upper() in {str(t).upper() for t in rt}
    except Exception:
        return True


def _persist_db(category: str, ticker: str, title: str, message: str,
                color_int: int, data: Optional[dict] = None) -> None:
    """Enregistre l'alerte en SQLite (dashboard + source du digest horaire)."""
    try:
        import alert_db
        alert_db.insert_alerts([{
            "ts":      datetime.now().isoformat(timespec="seconds"),
            "type":    category.upper(),
            "ticker":  ticker or "",
            "title":   title,
            "message": message,
            "color":   "#%06x" % color_int,
            "data":    data or {},
        }])
    except Exception as e:
        log.debug(f"[alert persist] {e}")


def _route(category: str, embed: dict, *, ticker: str = "", message: str = "",
           data: Optional[dict] = None, realtime: bool = False) -> bool:
    """Persiste l'alerte puis la pousse seulement si temps réel & autorisée."""
    _persist_db(category, ticker, embed.get("title", ""),
                message or embed.get("description", ""),
                embed.get("color", _COLOR["neutral"]), data)
    if realtime and _realtime_allowed(category):
        return _pousser(embed)
    return True   # sinon : vit sur le dashboard + digest horaire


# ── Formatters ─────────────────────────────────────────────────────────────────

def _fmt_pct(v: float) -> str:
    return f"{v*100:+.2f}%"


def _fmt_price(v: float, currency: str = "$") -> str:
    return f"{currency}{v:,.2f}"


def _now_str() -> str:
    # Heure LOCALE pour l'affichage (les footers en UTC décalaient toutes les
    # heures de 1-2 h pour l'utilisateur). L'heure exacte machine-lisible est
    # portée par le champ "timestamp" de l'embed (rendu par Discord dans le
    # fuseau du lecteur).
    return datetime.now().strftime("%d/%m/%Y %H:%M")


# ── Alertes spécialisées ───────────────────────────────────────────────────────

class MLAlertSystem:
    """
    Système d'alertes Discord dédié au bot ML.

    Usage :
        alerts = MLAlertSystem()
        alerts.signal(ticker="NVDA", side="buy", prob=0.78, features={"rsi": 32.1})
        alerts.order_executed(result_dict)
        alerts.daily_report(metrics_dict, allocation_dict)
    """

    def __init__(self, webhook_url: Optional[str] = None, simulation: bool = False):
        global WEBHOOK_URL, _simulation
        if webhook_url:
            WEBHOOK_URL = webhook_url
        elif not WEBHOOK_URL:
            WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
        _simulation = bool(simulation)

    # ── Message libre (système, marché, garde-fous…) ──────────────────────

    def notifier(self, titre: str, message: str, categorie: str = "SYSTEME",
                 couleur: str = "warning", toujours: bool = False) -> bool:
        """Alerte simple titre + texte, persistée. Poussée sur le téléphone si
        sa catégorie est « temps réel » (ORDRE, STOP, SYSTEME — notify.realtime_types)
        ou si `toujours` (résumé quotidien, rappels)."""
        embed = {"title": titre, "description": message,
                 "color": _COLOR.get(couleur, _COLOR["warning"]),
                 "footer": {"text": f"ML Bot • {_now_str()}"},
                 "fiche": Fiche.depuis_texte(titre, message)}
        log.info(f"[ALERT] {titre} — {message[:160]}")
        if toujours:
            _persist_db(categorie, "", titre, message, embed["color"])
            return _pousser(embed)
        return _route(categorie, embed, message=message, realtime=True)

    # ── Signal ML ─────────────────────────────────────────────────────────

    def signal(
        self,
        ticker:   str,
        side:     str,
        prob:     float,
        model:    str = "XGBoost",
        features: Optional[dict] = None,
        kelly_f:  float = 0.0,
        notional: float = 0.0,
    ) -> bool:
        """
        Alerte de signal ML avant exécution.

        Args:
            ticker   : symbole (ex: "NVDA")
            side     : "buy" ou "sell"
            prob     : probabilité de succès (0–1)
            model    : nom du modèle
            features : dict des features importantes {nom: valeur}
            kelly_f  : fraction Kelly calculée
            notional : montant prévu
        """
        color = _COLOR["buy"] if side.lower() == "buy" else _COLOR["sell"]
        emoji = "🟢" if side.lower() == "buy" else "🔴"
        side_label = side.upper()

        fields = [
            {"name": "Probabilité", "value": f"**{prob:.1%}**", "inline": True},
            {"name": "Modèle",      "value": model,             "inline": True},
        ]
        if kelly_f > 0:
            fields.append({"name": "Kelly f*",  "value": f"{kelly_f:.3f}", "inline": True})
        if notional > 0:
            fields.append({"name": "Notionnel", "value": f"${notional:,.0f}", "inline": True})

        if features:
            top = sorted(features.items(), key=lambda x: abs(float(x[1])), reverse=True)[:6]
            feat_str = "\n".join(f"`{k}`: {v:.3f}" for k, v in top)
            fields.append({"name": "Features clés", "value": feat_str, "inline": False})

        embed = {
            "title":       f"{emoji} Signal {side_label} — {ticker}",
            "description": f"Signal ML détecté sur **{ticker}**",
            "color":       color,
            "fields":      fields,
            "footer":      {"text": f"ML Bot • {_now_str()}"},
        }
        log.info(f"[ALERT] Signal {side_label} {ticker} | prob={prob:.1%}")
        _log_ml_signal({
            # ISO local (cohérent avec alert_db et trade_log) — l'ancien format
            # "YYYY-MM-DD HH:MM UTC" n'était ni triable ni parsable proprement.
            "ts":      datetime.now().isoformat(timespec="seconds"),
            "ticker":  ticker,
            "side":    side,
            "prob":    round(prob, 4),
            "model":   model,
            "kelly_f": round(kelly_f, 4),
            "notional": round(notional, 2),
            "status":  "signal",
            "features": {k: round(float(v), 4) for k, v in (features or {}).items()},
        })
        # Catégorie SIGNAL → digest horaire (pas de push individuel = fini le spam)
        return _route("SIGNAL", embed, ticker=ticker,
                      message=f"{side_label} prob {prob:.0%}",
                      data={"prob": prob, "notional": notional}, realtime=False)

    # ── Ordre exécuté ─────────────────────────────────────────────────────

    def order_executed(self, result: dict) -> bool:
        """
        Alerte après exécution d'un ordre.

        Args:
            result : dict retourné par ExecutionEngine.execute_signal()
        """
        ticker  = result.get("ticker") or result.get("symbol", "?")
        side    = result.get("side", "buy")
        broker  = result.get("broker", "?")
        qty     = result.get("qty", 0)
        entry   = result.get("entry_price") or result.get("entry") or 0
        sl      = result.get("stop_loss", 0)
        tp      = result.get("take_profit", 0)
        notional = result.get("notional", 0)
        dry_run = result.get("dry_run", False)

        color    = _COLOR["buy"] if side == "buy" else _COLOR["sell"]
        emoji    = "✅" if not dry_run else "🧪"
        libelle  = "Ordre simulé [SIMULATION]" if dry_run else "Ordre passé"
        sl_pct   = (sl / entry - 1) if entry > 0 and sl > 0 else 0
        tp_pct   = (tp / entry - 1) if entry > 0 and tp > 0 else 0

        fields = [
            {"name": "Broker",  "value": broker.upper(), "inline": True},
            {"name": "Côté",    "value": side.upper(),   "inline": True},
            {"name": "Qté",     "value": str(qty),       "inline": True},
            {"name": "Prix d'entrée", "value": f"${entry:,.2f}", "inline": True},
            {"name": "Stop-loss",     "value": f"${sl:,.2f} ({sl_pct:+.1%})",  "inline": True},
            {"name": "Take-profit",   "value": f"${tp:,.2f} ({tp_pct:+.1%})",  "inline": True},
        ]
        if notional:
            fields.append({"name": "Notionnel", "value": f"${notional:,.0f}", "inline": True})

        sens = "achat" if side == "buy" else "vente"
        en_clair = (f"👉 En clair : {sens} de {qty} {ticker} à ~${entry:,.2f}"
                    + (f" (sécurité : revente auto si ça tombe à ${sl:,.2f} ou monte à ${tp:,.2f})."
                       if sl and tp else ".")
                    + (" — simulation, aucun argent réel." if dry_run else ""))
        embed = {
            "title":       f"{emoji} {libelle} — {ticker}",
            "description": f"Ordre **{side.upper()}** sur **{ticker}** via {broker}\n{en_clair}",
            "color":       color,
            "fields":      fields,
            "footer":      {"text": f"ML Bot • {_now_str()} • Pas un conseil financier"},
        }
        dev = devise_de(ticker)
        courtier = "IBKR" if str(broker).lower() == "ibkr" else str(broker).capitalize()
        total = notional or float(qty or 0) * float(entry or 0)
        fiche = Fiche(
            titre=f"{emoji} {'Achat' if side == 'buy' else 'Vente'} · {ticker}",
            phrase=(f"{quantite(qty)} à {montant(entry, dev)} sur {courtier}"
                    + (f", soit {montant(total, dev, 0)}" if total else "") + "."))
        if sl:
            fiche.ligne("Stop", f"{montant(sl, dev)} ({pct(sl_pct)})")
        if tp:
            fiche.ligne("Objectif", f"{montant(tp, dev)} ({pct(tp_pct)})")
        if result.get("prob"):
            fiche.ligne("Probabilité", pct(result["prob"], 0, signe=False)
                        + (f" · modèle {result['model']}" if result.get("model") else ""))
        notes = []
        if sl and tp:
            notes.append("Revente automatique chez le courtier si l'un des deux cours est touché.")
        if dry_run:
            notes.append("Simulation : aucun ordre envoyé.")
        fiche.note = " ".join(notes)
        embed["fiche"] = fiche
        log.info(f"[ALERT] {libelle} {side} {ticker} @ {entry:.2f}")
        return _route("ORDRE", embed, ticker=ticker,
                      message=f"{side.upper()} {qty}×{ticker} @ ${entry:,.2f}",
                      data=result, realtime=True)

    # ── Stop touché / Take-profit ──────────────────────────────────────────

    def stop_hit(
        self,
        ticker:    str,
        stop_type: str,   # "stop_loss" ou "take_profit"
        entry:     float,
        exit_price: float,
        pnl_pct:   float,
    ) -> bool:
        """
        Alerte quand un stop-loss ou take-profit est déclenché.
        """
        if stop_type == "take_profit":
            emoji, color, label = "🎯", _COLOR["buy"], "Take-profit atteint"
        elif stop_type == "time":
            emoji, color, label = "⏱️", _COLOR["neutral"], "Sortie à échéance"
        else:
            emoji, color, label = "🛑", _COLOR["sell"], "Stop-loss déclenché"

        pnl_str = f"{pnl_pct:+.2%}"
        gain = pnl_pct >= 0
        en_clair = (f"👉 En clair : la position {ticker} a été revendue automatiquement "
                    + ("avec un GAIN" if gain else "à PERTE")
                    + f" de {pnl_str} (entrée ${entry:,.2f} → sortie ${exit_price:,.2f}). "
                    + ("Objectif de gain atteint." if stop_type == "take_profit"
                       else "Durée de détention maximale atteinte (horizon de la stratégie)."
                       if stop_type == "time"
                       else "Filet de sécurité déclenché pour limiter la perte."))
        embed = {
            "title":       f"{emoji} {label} — {ticker}",
            "description": f"Position **{ticker}** fermée automatiquement\n{en_clair}",
            "color":       color,
            "fields": [
                {"name": "Prix d'entrée", "value": f"${entry:,.2f}",    "inline": True},
                {"name": "Prix de sortie","value": f"${exit_price:,.2f}","inline": True},
                {"name": "P&L",           "value": pnl_str,             "inline": True},
            ],
            "footer": {"text": f"ML Bot • {_now_str()} • Pas un conseil financier"},
        }
        dev = devise_de(ticker)
        titre_tg = {"take_profit": "Objectif atteint",
                    "time": "Sortie à l'échéance"}.get(stop_type, "Stop touché")
        cause = {"take_profit": "L'objectif de gain a été atteint.",
                 "time": "Durée de détention maximale atteinte."}.get(stop_type, "Le stop a limité la perte.")
        embed["fiche"] = (Fiche(titre=f"{emoji} {titre_tg} · {ticker}",
                                phrase=f"Position vendue avec {'un gain' if gain else 'une perte'} "
                                       f"de {pct(abs(pnl_pct), 2, signe=False)}.",
                                note=cause)
                          .ligne("Entrée", montant(entry, dev))
                          .ligne("Sortie", montant(exit_price, dev)))
        log.info(f"[ALERT] {label} {ticker} | P&L={pnl_str}")
        return _route("STOP", embed, ticker=ticker,
                      message=f"{label} {ticker} P&L {pnl_str}",
                      data={"pnl_pct": pnl_pct, "type": stop_type}, realtime=True)

    # ── Dérive d'allocation ────────────────────────────────────────────────

    def allocation_drift(self, alerts: list[dict]) -> bool:
        """
        Alerte si des poches ont dérivé de leur allocation cible.

        Args:
            alerts : liste retournée par PortfolioTracker.check_allocation_drift()
        """
        if not alerts:
            return False

        lines = []
        for a in alerts:
            severity_emoji = "🔴" if a["severity"] == "CRITIQUE" else "🟡"
            lines.append(
                f"{severity_emoji} **{a['pocket']}** : "
                f"{a['current']:.1%} vs cible {a['target']:.1%} "
                f"(dérive {a['drift']:+.1%})"
            )

        embed = {
            "title":       "⚖️ Dérive d'allocation détectée",
            "description": "\n".join(lines),
            "color":       _COLOR["warning"],
            "footer":      {"text": f"ML Bot • {_now_str()}"},
        }
        log.warning(f"[ALERT] Dérive allocation : {len(alerts)} poche(s)")
        # DERIVE → digest seulement (se déclenchait à CHAQUE cycle = spam majeur)
        return _route("DERIVE", embed, message=f"{len(alerts)} poche(s) en dérive",
                      data={"alerts": alerts}, realtime=False)

    # ── Drawdown critique ─────────────────────────────────────────────────

    def drawdown_alert(
        self,
        current_dd:    float,
        threshold_dd:  float = -0.10,
        portfolio_value: float = 0,
    ) -> bool:
        """
        Alerte si le drawdown courant dépasse un seuil critique.
        """
        embed = {
            "title":       "🚨 Drawdown critique",
            "description": (
                f"Le portefeuille a perdu **{current_dd:.1%}** depuis son pic.\n"
                f"Seuil d'alerte : {threshold_dd:.1%}"
            ),
            "color": _COLOR["critical"],
            "fields": [],
            "footer": {"text": f"ML Bot • {_now_str()}"},
        }
        if portfolio_value > 0:
            embed["fields"].append(
                {"name": "Valeur courante", "value": f"${portfolio_value:,.0f}", "inline": True}
            )
        embed["description"] += (f"\n👉 En clair : le portefeuille a reculé de "
                                 f"{abs(current_dd):.0%} depuis son plus haut — le bot se met "
                                 f"en prudence (plus de nouvelles entrées).")
        embed["fiche"] = (Fiche(titre="🚨 Portefeuille en net recul",
                                phrase=f"Le portefeuille a perdu {pct(abs(current_dd), signe=False)} "
                                       f"depuis son plus haut.",
                                note="Le bot n'ouvre plus de nouvelle position. Les positions "
                                     "ouvertes gardent leurs stops.")
                          .ligne("Seuil du coupe-circuit", pct(abs(threshold_dd), 0, signe=False))
                          .ligne("Valeur actuelle", montant(portfolio_value, "$", 0)))
        log.critical(f"[ALERT] Drawdown critique : {current_dd:.1%}")
        # SYSTEME → temps réel (rare et important pour le capital)
        return _route("SYSTEME", embed, message=f"Drawdown {current_dd:.1%}",
                      data={"dd": current_dd}, realtime=True)

    # ── Rapport quotidien ─────────────────────────────────────────────────

    def daily_report(
        self,
        metrics:    dict,
        allocation: Optional[dict] = None,
        top_movers: Optional[list[dict]] = None,
    ) -> bool:
        """
        Rapport quotidien de performance.

        Args:
            metrics    : dict de current_metrics() du PortfolioTracker
            allocation : dict des poches {nom: {current_weight, target_weight}}
            top_movers : list[{ticker, pnl_pct}] — top positions
        """
        val      = metrics.get("portfolio_value", 0)
        day_ret  = metrics.get("daily_return", 0)
        sharpe   = metrics.get("sharpe_30d", 0)
        dd       = metrics.get("max_drawdown", 0)
        tot_ret  = metrics.get("total_return_pct", 0)
        n_snaps  = metrics.get("n_snapshots", 0)

        day_emoji = "📈" if day_ret >= 0 else "📉"
        color     = _COLOR["buy"] if day_ret >= 0 else _COLOR["sell"]

        fields = [
            {"name": "Valeur totale",  "value": f"**${val:,.0f}**",    "inline": True},
            {"name": "Rendement J",    "value": f"{day_ret:+.2%}",      "inline": True},
            {"name": "Retour total",   "value": f"{tot_ret:+.2f}%",     "inline": True},
            {"name": "Sharpe 30j",     "value": f"{sharpe:.2f}",        "inline": True},
            {"name": "Max Drawdown",   "value": f"{dd:.1%}",            "inline": True},
            {"name": "Jours suivis",   "value": str(n_snaps),           "inline": True},
        ]

        if allocation:
            alloc_lines = []
            for name, data in allocation.items():
                cur = data.get("current_weight", 0)
                tgt = data.get("target_weight", 0)
                drift = cur - tgt
                drift_str = f"{drift:+.1%}" if abs(drift) > 0.02 else "✓"
                alloc_lines.append(f"`{name[:12]}` {cur:.1%} (cible {tgt:.1%}) {drift_str}")
            fields.append({
                "name": "Allocation par poche",
                "value": "\n".join(alloc_lines),
                "inline": False,
            })

        if top_movers:
            movers_lines = []
            for pos in top_movers[:5]:
                t   = pos.get("ticker", "?")
                pnl = pos.get("pnl_pct", 0)
                em  = "📈" if pnl >= 0 else "📉"
                movers_lines.append(f"{em} **{t}** : {pnl:+.2%}")
            fields.append({
                "name": "Top positions",
                "value": "\n".join(movers_lines) if movers_lines else "—",
                "inline": False,
            })

        embed = {
            "title":       f"{day_emoji} Rapport quotidien — {datetime.now().strftime('%d/%m/%Y')}",
            "description": "Performance du portefeuille ML",
            "color":       color,
            "fields":      fields,
            "footer":      {"text": f"ML Bot • {_now_str()}"},
        }
        fiche = (Fiche(titre=f"{day_emoji} Rapport du {datetime.now().strftime('%d/%m/%Y')}",
                       phrase=f"Portefeuille : {montant(val, '$', 0)} ({pct(day_ret, 2)} aujourd'hui).")
                 .ligne("Depuis le début", pct(tot_ret / 100, 2))
                 .ligne("Plus forte baisse", pct(dd))
                 .ligne("Sharpe 30 jours", nombre(sharpe, 2)))
        for name, data in (allocation or {}).items():
            fiche.puces.append(f"{name} : {pct(data.get('current_weight', 0), signe=False)} "
                               f"(cible {pct(data.get('target_weight', 0), 0, signe=False)})")
        for pos in (top_movers or [])[:5]:
            fiche.puces.append(f"{pos.get('ticker', '?')} : {pct(pos.get('pnl_pct', 0), 2)}")
        embed["fiche"] = fiche
        log.info(f"[ALERT] Rapport quotidien envoyé | J={day_ret:+.2%} | total={tot_ret:+.2f}%")
        return _pousser(embed)

    # ── Erreur système ────────────────────────────────────────────────────

    _err_throttle: dict = {}   # (module,erreur) → dernier envoi (anti-spam par cycle)

    def system_error(self, module: str, error: str, context: str = "") -> bool:
        """Alerte d'erreur système (module planté, API down, etc.).
        Anti-spam : une même erreur (module+message) n'est poussée qu'1×/heure."""
        import time as _t
        key = f"{module}:{error[:80]}"
        now = _t.monotonic()
        last = self._err_throttle.get(key, 0)
        throttled = (now - last) < 3600
        self._err_throttle[key] = now

        desc = f"**Module :** `{module}`\n**Erreur :** {error}"
        if context:
            desc += f"\n**Contexte :** {context}"
        embed = {
            "title":       f"⚠️ Erreur système — {module}",
            "description": desc,
            "color":       _COLOR["critical"],
            "footer":      {"text": f"ML Bot • {_now_str()}"},
        }
        embed["fiche"] = (Fiche(titre="⚠️ Erreur du bot", phrase=str(error)[:300],
                                note="Le bot continue ; les stops restent chez le courtier. "
                                     "La même erreur n'est signalée qu'une fois par heure.")
                          .ligne("Partie concernée", module)
                          .ligne("Contexte", context))
        log.error(f"[ALERT] Erreur système dans {module}: {error}")
        # Persisté toujours ; poussé en temps réel sauf si déjà signalé < 1h
        return _route("SYSTEME", embed, message=f"{module}: {error[:120]}",
                      data={"module": module}, realtime=not throttled)

    # ── Démarrage / arrêt ─────────────────────────────────────────────────

    def bot_started(self, config_summary: Optional[dict] = None) -> bool:
        """Notifie le démarrage du bot."""
        desc = "Le bot ML est démarré et actif."
        if config_summary:
            desc += "\n\n**Config :**\n"
            for k, v in config_summary.items():
                desc += f"• {k}: {v}\n"
        embed = {
            "title":       "🚀 ML Bot démarré",
            "description": desc,
            "color":       _COLOR["info"],
            "footer":      {"text": f"ML Bot • {_now_str()}"},
        }
        fiche = Fiche(titre="🚀 Bot démarré", phrase="Le bot surveille les marchés.")
        for k, v in (config_summary or {}).items():
            fiche.ligne(k, a_la_francaise(str(v)) if v else v)
        embed["fiche"] = fiche
        return _pousser(embed)

    def bot_stopped(self, reason: str = "Arrêt normal") -> bool:
        """Notifie l'arrêt du bot."""
        embed = {
            "title":       "🛑 ML Bot arrêté",
            "description": f"Raison : {reason}",
            "color":       _COLOR["neutral"],
            "footer":      {"text": f"ML Bot • {_now_str()}"},
            "fiche":       Fiche(titre="🛑 Bot arrêté", phrase=f"{str(reason).rstrip('.')}.",
                                 note="Les positions ouvertes restent protégées par leurs stops "
                                      "chez le courtier."),
        }
        return _pousser(embed)


# ── Point d'entrée ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 60)
    print("  MLAlertSystem — Test (dry-run, aucun message envoyé)")
    print("=" * 60)

    # Test sans webhook (mode log seulement)
    os.environ.pop("DISCORD_WEBHOOK_URL", None)
    alerts = MLAlertSystem()

    print("\n[1] Test signal BUY...")
    alerts.signal(
        ticker="NVDA", side="buy", prob=0.82, model="XGBoost",
        features={"rsi": 32.1, "price_vs_ema200": -0.05, "vix": 18.2},
        kelly_f=0.18, notional=850.0,
    )
    print("  OK (log only)")

    print("\n[2] Test ordre exécuté...")
    alerts.order_executed({
        "ticker": "NVDA", "side": "buy", "broker": "alpaca",
        "qty": 5, "entry_price": 170.0,
        "stop_loss": 156.4, "take_profit": 197.0,
        "notional": 850.0, "dry_run": True,
    })
    print("  OK (log only)")

    print("\n[3] Test rapport quotidien...")
    alerts.daily_report(
        metrics={
            "portfolio_value": 11250.0, "daily_return": 0.0082,
            "sharpe_30d": 1.34, "max_drawdown": -0.043,
            "total_return_pct": 12.5, "n_snapshots": 45,
        },
        allocation={
            "passive_etf":   {"current_weight": 0.52, "target_weight": 0.50},
            "active_stocks": {"current_weight": 0.23, "target_weight": 0.25},
            "forex_options": {"current_weight": 0.15, "target_weight": 0.15},
            "cash_reserve":  {"current_weight": 0.10, "target_weight": 0.10},
        },
    )
    print("  OK (log only)")

    print("\n✅ MLAlertSystem OK")
