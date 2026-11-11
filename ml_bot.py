"""
ml_bot.py — Orchestrateur principal du bot ML
===============================================
Point d'entrée autonome qui tourne en boucle (un cycle toutes les 5 min) :
  1. Lit les comptes (Alpaca + IBKR) et réconcilie le REGISTRE des positions ML
  2. Met à jour le suivi du portefeuille → drawdown → coupe-circuit
  3. Gère les sorties des positions ML (stop / objectif / durée max) et vérifie
     que chacune a bien sa protection posée chez le broker
  4. Régime de marché (tendance + VIX)
  5. Données : barres TERMINÉES uniquement, macro à la bonne date, contrôle de
     fraîcheur (un titre aux cours en retard n'est pas tradé)
  6. Signaux → règles de ml/strategy.py (les MÊMES que le backtest) → risque →
     exécution (uniquement marché ouvert)
  7. DCA poche passive, rapport HTML quotidien

La STRATÉGIE (seuils, tailles, sorties, coupe-circuit) vit dans ml/strategy.py et
la section `strategy:` de config/config.yaml. Ce fichier n'est que la plomberie.

Lancer avec :
    python ml_bot.py
    python ml_bot.py --dry-run      # simulation sans ordres réels
    python ml_bot.py --retrain      # force le ré-entraînement au démarrage
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import yaml

# Console UTF-8 sûre (évite un crash cp1252 sur les emojis sous Windows)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# Ajouter le répertoire racine au path
ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

from exploitation import (                             # noqa: E402
    battement, chemins, empreinte, interrupteur, journaux, planning, reglages,
)
from exploitation.limites import GardeFous, Limites     # noqa: E402
from exploitation.telegram import EcouteCommandes, Telegram  # noqa: E402
from exploitation import veille                        # noqa: E402
from exploitation.actualites import ActualitesAlpaca   # noqa: E402
from ml import noyau as noy                            # noqa: E402
from ml import sentinelle as sen                       # noqa: E402
from ml import regime_macro                            # noqa: E402
from ml import strategy as strat                       # noqa: E402
from ml.alert_system       import MLAlertSystem        # noqa: E402
from ml.data_pipeline      import DataPipeline, data_health  # noqa: E402
from ml.execution_engine   import ExecutionEngine, IBKRBroker  # noqa: E402
from ml.feature_engineering import FeatureEngineer, contexte_relatif, indice_de_reference  # noqa: E402
from ml.journal_signaux    import JournalSignaux       # noqa: E402
from ml.ml_model           import MODELS_DIR, MLModel  # noqa: E402
from ml.portfolio_tracker  import PortfolioTracker     # noqa: E402
from ml.positions_book     import PositionsBook        # noqa: E402
from ml.rapport_mensuel    import SuiviPoches, mois_ecoule, texte_rapport  # noqa: E402
from ml.risk_manager       import RiskManager, RiskState  # noqa: E402

# Statuts retournés par execution_engine considérés comme un succès
# (dry-run → "simulated" ; live Alpaca → "submitted"/"accepted"/"new"/"filled")
_OK_STATUSES = {
    "executed", "simulated", "submitted", "accepted",
    "new", "filled", "pending_new", "partially_filled",
}

# Écart max toléré entre le prix temps réel et la dernière clôture (cours aberrant)
_MAX_PRICE_GAP = 0.25
# Fenêtre (séances) pour le contrôle de corrélation entre positions
_CORR_WINDOW = 120
# Vérification des protections chez le broker : au plus toutes les 30 min / titre
_PROTECTION_CHECK_S = 1800


PARIS = planning.PARIS


def _duree(secondes: float) -> str:
    """1234 s → « 20 min » ; 7500 s → « 2 h 05 »."""
    m = int(secondes // 60)
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d}"


def _version() -> str:
    """Version déployée (fichier VERSION écrit par deploiement/deployer.sh)."""
    try:
        return (ROOT / "VERSION").read_text(encoding="utf-8").strip() or "inconnue"
    except OSError:
        return "dépôt local (pas de fichier VERSION)"


def _heure_reglee(variable: str, defaut: str):
    return planning.heure_entrainement(os.getenv(variable, "") or defaut)


# ── Logging ────────────────────────────────────────────────────────────────────

def _setup_logging(level: str = "INFO") -> None:
    """Journaux sur la sortie standard, une ligne par événement, heure UTC +
    heures de marché, secrets masqués (exploitation/journaux.py). Fichier en
    plus seulement si FICHIER_JOURNAL est fixé."""
    journaux.configurer(level)


log = logging.getLogger("ml_bot")


# ── Chargement config ──────────────────────────────────────────────────────────

def _load_cfg(path: str = "config/config.yaml") -> dict:
    p = ROOT / path
    try:
        with open(p, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        log.error(f"Fichier de configuration introuvable : {p}")
        return {}


def _broker_of(ticker: str) -> str:
    """US → Alpaca ; actions européennes (.PA, .AS…) et forex (=X) → IBKR."""
    return "ibkr" if ("=X" in ticker or "." in ticker) else "alpaca"


# ── Bot principal ──────────────────────────────────────────────────────────────

class MLBot:
    """
    Orchestrateur du bot de trading ML.

    États internes :
      - models     : {ticker → MLModel}
      - last_train : {ticker → datetime d'entraînement du modèle}
      - book       : registre des positions ouvertes PAR LE BOT (data/ml_positions.json)
    """

    SCAN_INTERVAL_SEC: int = 300        # 5 min entre chaque cycle (config bot.scan_interval_sec)
    DAILY_REPORT_H:    int = 23         # rapport HTML à 23h UTC
    TICK_S:            int = 30         # boucle rapide : battement, interrupteur, connexion IBKR
                                         # (BOUCLE_RAPIDE_S) ; un cycle de décision part à
                                         # l'intervalle normal OU dès l'ouverture d'un marché

    # Exploitation (valeurs par défaut au niveau de la classe : les tests
    # construisent le bot sans __init__)
    _heure_entrainement = None          # ENTRAINEMENT_HEURE (Paris) → entraînement de nuit
    _dernier_cycle: Optional[datetime] = None
    _forcer_cycle: bool = False         # cycle immédiat (retour de connexion IBKR)
    _arret_actif: Optional[str] = None  # dernière raison d'arrêt des entrées vue
    garde_fous: Optional[GardeFous] = None   # limites dures (exploitation/limites.py)
    # Alertes d'exploitation
    ALERTE_IBKR_S: int = 300            # coupure IBKR signalée au-delà de 5 min…
    RAPPEL_IBKR_S: int = 3600           # … puis rappel toutes les heures
    _ibkr_alerte_a: Optional[float] = None   # durée de coupure au dernier message
    _ibkr_coupure_max: float = 0.0
    _ibkr_compte_signale: bool = False
    _ecoute: Optional[EcouteCommandes] = None
    _heure_resume = planning.heure_entrainement("22:30")   # RESUME_HEURE (Paris)
    _heure_rappel = planning.heure_entrainement("19:00")   # RAPPEL_DIMANCHE_HEURE (Paris)

    # Noyau d'allocation + satellite ML à deux modèles (revue de novembre 2026).
    # Défauts de classe = noyau inactif, mode « historique » (tests sans __init__).
    noyau_params: noy.ParamsNoyau = noy.ParamsNoyau()
    sizing: strat.SizingParams = strat.SizingParams()
    etat_noyau: Optional[noy.EtatNoyau] = None
    journal: Optional[JournalSignaux] = None
    suivi: Optional[SuiviPoches] = None
    _regime_noyau: str = "base"
    _noyau_ibkr: Optional[dict] = None       # {"ok", "exclues", "raison"} : contrôle IBKR fait
    _contextes: Optional[dict] = None        # ticker → ContexteRelatif (features relatives)
    _dernier_regime_macro: Optional[dict] = None
    # Sentinelle (actualités, chocs de prix, résultats) — None = absente (tests sans __init__)
    veilleur: Optional[veille.Veilleur] = None

    TRADE_IBKR:          bool  = True  # ✅ exécution IBKR (actions EU) validée en live
                                         # (tick Euronext arrondi + routage SMART → ordres remplis).
    TRADE_FOREX:          bool  = False # ⚠️ forex : IBKR rejette (err 201 — synchro permission
                                         # paper en attente). Peut être activé SANS redémarrer via
                                         # le fichier témoin data/forex_enabled.flag
                                         # (créé par check_forex_permission.py quand IBKR accepte).
    _FOREX_FLAG = chemins.DONNEES / "forex_enabled.flag"

    def _forex_allowed(self) -> bool:
        """Forex autorisé si TRADE_FOREX=True OU si le fichier témoin existe
        (posé par check_forex_permission.py après validation IBKR)."""
        return self.TRADE_FOREX or self._FOREX_FLAG.exists()

    def __init__(
        self,
        config_path: str = "config/config.yaml",
        dry_run:     bool = False,
        force_retrain: bool = False,
    ):
        self.cfg          = _load_cfg(config_path)
        self.dry_run      = dry_run
        self.force_retrain = force_retrain

        # Stratégie (source unique, partagée avec ml/backtest.py)
        self.params = strat.StrategyParams.from_config(self.cfg)
        bot_cfg = self.cfg.get("bot") or {}
        self.SCAN_INTERVAL_SEC = int(bot_cfg.get("scan_interval_sec", self.SCAN_INTERVAL_SEC))

        # Modules ML
        self.pipeline   = DataPipeline(config_path)
        self.fe         = FeatureEngineer(config_path)
        self.risk       = RiskManager(config_path)
        self.engine     = ExecutionEngine()
        self.tracker    = PortfolioTracker(config_path)
        self.alerts     = MLAlertSystem(simulation=dry_run)
        self.book       = PositionsBook()

        # État interne
        self.models:      dict[str, MLModel]   = {}
        self.last_train:  dict[str, datetime]  = {}
        self.last_daily:  Optional[datetime]   = None
        self.iteration:   int                  = 0
        self._running:    bool                 = False
        self._once_marks: dict[str, str]       = {}   # clé → jour (actions 1×/jour)
        self._signal_sent: dict[str, str]      = {}   # ticker → séance déjà signalée
        self._protect_checked: dict[str, float] = {}  # ticker → monotonic
        self._stale_this_cycle: list[dict]     = []
        self._rules: dict = strat.regime_rules("normal", self.params)

        # Dossiers d'état (volumes Docker sur le serveur)
        for d in (chemins.DONNEES, chemins.JOURNAUX):
            d.mkdir(parents=True, exist_ok=True)
        self.TICK_S = int(os.getenv("BOUCLE_RAPIDE_S", "") or self.TICK_S)
        self._heure_entrainement = planning.heure_entrainement(os.getenv("ENTRAINEMENT_HEURE", ""))
        self.garde_fous = GardeFous(Limites.depuis_env())
        self._heure_resume = _heure_reglee("RESUME_HEURE", "22:30")
        self._heure_rappel = _heure_reglee("RAPPEL_DIMANCHE_HEURE", "19:00")
        self._reconcilies: set[str] = set()     # courtiers réconciliés depuis le (re)démarrage

        # Noyau d'allocation, satellite ML (poches, Kelly réel), journal, rapport
        self.noyau_params = noy.ParamsNoyau.from_config(self.cfg)
        self.sizing = strat.SizingParams.from_config(self.cfg)
        self.etat_noyau = noy.EtatNoyau() if self.noyau_params.actif else None
        self._regime_noyau = self.etat_noyau.regime if self.etat_noyau else "base"
        self.journal = JournalSignaux()
        self.suivi = SuiviPoches()

        # Sentinelle : réaction aux actualités et aux chocs de prix (ml/sentinelle.py)
        p_sen = sen.ParamsSentinelle.from_config(self.cfg)
        if p_sen.actif:
            self.veilleur = veille.Veilleur(self, p_sen, source=ActualitesAlpaca.depuis_env())

    # ── Démarrage ─────────────────────────────────────────────────────────

    def start(self) -> None:
        """Démarre la boucle principale."""
        p = self.params
        log.info("ML Bot — démarrage")
        log.info(f"dry_run={self.dry_run} | force_retrain={self.force_retrain} | "
                 f"cycle {self.SCAN_INTERVAL_SEC} s + ouvertures | boucle rapide {self.TICK_S} s | "
                 f"entraînement {self._heure_entrainement.strftime('%H:%M') + ' (Paris)' if self._heure_entrainement else 'dans le cycle (24 h)'}")
        log.info(f"Stratégie : proba ≥ {p.min_probability:.0%} (+{p.stress_prob_bonus:.0%} en stress) "
                 f"| sortie {p.max_hold_days} j | ≤ {p.max_positions} positions "
                 f"| coupe-circuit DD {p.max_drawdown_stop:.0%}")
        sz = self.sizing
        if sz.kelly_reel:
            log.info("Satellite ML : " + " · ".join(
                f"{q.modele} {q.part:.0%} ({q.max_positions} pos., gain {q.avg_win:.1%} / perte "
                f"{q.avg_loss:.1%})" for q in sz.poches)
                + f" | quart de Kelly plafonné à {sz.plafond_position:.0%} par position")
        if self.noyau_params.actif:
            log.info(f"Noyau d'allocation : régime {self._regime_noyau} | cibles "
                     + ", ".join(f"{k} {v:.0%}" for k, v in noy.cibles(self.noyau_params, self._regime_noyau).items())
                     + f" | tranches {', '.join(d.strftime('%d/%m') for d in self.noyau_params.tranches)}")
        self._log_empreinte_modeles()

        e = empreinte.empreinte_modeles(MODELS_DIR)
        auj = datetime.now(PARIS).date()
        a_venir = [d for d in self.noyau_params.tranches if d >= auj]
        self.alerts.bot_started({
            "Mode": "simulation, aucun ordre envoyé" if self.dry_run else "paper (comptes d'entraînement)",
            "Noyau": ((f"régime {self._regime_noyau}, "
                       + (f"prochaine tranche le {a_venir[0]:%d/%m}" if a_venir else "montée en charge terminée"))
                      if self.noyau_params.actif else "inactif"),
            "Satellite ML": ((f"{sum(q.part for q in self.sizing.poches):.0%} du compte, "
                              if self.sizing.kelly_reel else "")
                             + f"entrée si probabilité ≥ {p.min_probability:.0%}"),
            "Sentinelle": (f"mode {self.veilleur.p.mode}" if self.veilleur is not None else "inactive"),
            "Modèles": (f"{e['n']} entraînés" if e["n"] else "aucun, entraînement au premier cycle"),
            "Version": _version().split(" — ")[0],
        })   # le détail (limites, régimes, positions) se demande par /risque et /positions
        self._demarrer_commandes()

        self._running = True

        # Pré-charger les univers
        universes = self._load_universes()

        # Entraîner les modèles au démarrage si demandé
        if self.force_retrain:
            log.info("Force ré-entraînement au démarrage...")
            self._retrain_all(universes)

        # Retour d'IBKR après une coupure → cycle complet immédiat (état relu,
        # protections revérifiées)
        self._brancher_reconnexion()

        # Boucle rapide (TICK_S) : battement, interrupteur, connexion ; cycle de
        # décision quand il est dû (intervalle normal ou ouverture d'un marché)
        try:
            while self._running:
                self._tour(universes, datetime.now(timezone.utc))
                self._attendre(self.TICK_S)
        except KeyboardInterrupt:
            log.info("Arrêt demandé par l'utilisateur (Ctrl+C)")
            self.alerts.bot_stopped("Arrêt manuel (Ctrl+C)")
            return
        except Exception as e:
            log.exception(f"Erreur fatale : {e}")
            self.alerts.system_error("ml_bot", str(e), "Boucle principale")
            self.alerts.bot_stopped(f"Erreur fatale : {e}")
            raise
        finally:
            if self._ecoute is not None:
                self._ecoute.arreter()
            ib = getattr(self.engine, "_ibkr", None)
            if ib is not None:
                try:
                    ib.disconnect()
                except Exception:
                    pass
        self.alerts.bot_stopped("Arrêt demandé")

    def stop(self) -> None:
        """Arrête proprement la boucle (à la fin du tour en cours)."""
        self._running = False
        log.info("Arrêt du bot ML...")

    # ── Boucle rapide ─────────────────────────────────────────────────────

    def _tour(self, universes: dict[str, list[str]], now: datetime) -> None:
        """Un tour de boucle rapide."""
        battement.battre(f"cycle {self.iteration}")
        self._surveiller_interrupteur()
        if self.TRADE_IBKR:
            try:
                self.engine.ibkr.connect()       # no-op si connecté ; essais espacés sinon
            except Exception as e:
                log.debug(f"[IBKR] indisponible : {e}")
            self._surveiller_ibkr()
        if self._forcer_cycle or planning.cycle_du(now, self._dernier_cycle, self.SCAN_INTERVAL_SEC):
            self._forcer_cycle = False
            self._dernier_cycle = now
            self.iteration += 1
            self._run_cycle(universes)
            battement.battre(f"cycle {self.iteration} terminé")
        if self.veilleur is not None:
            self._alpaca_open_cache = None       # horloge du marché relue à chaque relève
            self.veilleur.tour(now)
        self._entrainement_nocturne(universes, now)
        self._resume_quotidien(now)
        self._rappel_dimanche(now)

    def _attendre(self, secondes: float) -> None:
        """Attente par tranches d'une seconde : un arrêt demandé (SIGTERM de
        Docker) est pris en compte sans attendre la fin du délai, et ib_async
        traite ses messages pendant ce temps."""
        fin = time.monotonic() + secondes
        while self._running:
            reste = fin - time.monotonic()
            if reste <= 0:
                break
            self.engine.attendre(min(1.0, reste))

    def _surveiller_interrupteur(self) -> Optional[str]:
        """Raison d'arrêt des entrées (None = entrées permises). Journalise
        chaque changement d'état."""
        raison = interrupteur.raison_arret()
        if raison != self._arret_actif:
            if raison:
                log.warning(f"⏸ Interrupteur d'arrêt ACTIF ({raison}) — aucune nouvelle entrée, "
                            f"surveillance et protection des positions maintenues")
                self._system_alert("⏸ Interrupteur d'arrêt actif",
                                   f"Plus aucune nouvelle entrée ({raison}). Les positions "
                                   f"ouvertes restent surveillées et protégées.\n"
                                   f"Reprise, sur le serveur : docker compose exec bot rm /data/STOP")
            elif self._arret_actif:
                log.info("▶ Interrupteur d'arrêt levé — entrées de nouveau permises")
                self._system_alert("▶ Interrupteur d'arrêt levé", "Les entrées sont de nouveau permises.")
            self._arret_actif = raison
        return raison

    def _brancher_reconnexion(self) -> None:
        if not self.TRADE_IBKR:
            return
        try:
            ib = self.engine.ibkr
        except Exception as e:
            log.warning(f"[IBKR] non disponible au démarrage : {e}")
            return

        def _au_retour() -> None:
            self._protect_checked.clear()       # protections revérifiées au prochain cycle
            self.__dict__.setdefault("_reconcilies", set()).discard("ibkr")   # + réconciliation
            self._forcer_cycle = True

        ib.sur_reconnexion.append(_au_retour)

    def _log_empreinte_modeles(self) -> None:
        e = empreinte.empreinte_modeles(MODELS_DIR)
        if not e["n"]:
            log.warning(f"Modèles : aucun dans {MODELS_DIR} — entraînement au premier cycle")
            return
        log.info(f"Modèles : {e['n']} fichiers, empreinte {e['empreinte']}, "
                 f"entraînés du {e['du']} au {e['au']} (UTC)")

    # ── Utilitaires ───────────────────────────────────────────────────────

    def _once(self, key: str, now: Optional[datetime] = None) -> bool:
        """True la première fois de la journée (UTC) pour cette clé."""
        day = (now or datetime.now(timezone.utc)).date().isoformat()
        if self._once_marks.get(key) == day:
            return False
        self._once_marks[key] = day
        return True

    def _system_alert(self, title: str, message: str) -> None:
        try:
            self.alerts.notifier(title, message)
        except Exception as e:
            log.debug(f"Alerte système non envoyée : {e}")

    # ── Alertes d'exploitation (Telegram) ─────────────────────────────────

    def _surveiller_ibkr(self) -> None:
        """Coupure IBKR > 5 min → alerte, puis rappel horaire ; retour → alerte.
        Le redémarrage quotidien (1-2 min) ne déclenche rien."""
        ib = getattr(self.engine, "_ibkr", None)
        if ib is None:
            return
        if getattr(ib, "compte_refuse", None):
            if not self._ibkr_compte_signale:
                self._ibkr_compte_signale = True
                self._system_alert("🚫 Compte IBKR réel refusé",
                                   f"La passerelle sert un compte réel ({ib.compte_refuse}) alors que "
                                   f"le bot est en paper : IBKR coupé jusqu'au redémarrage du bot. "
                                   f"Vérifier TWS_USERID dans le .env (identifiant PAPER).")
            return
        coupure = ib.coupure_s()
        if coupure is None:
            if self._ibkr_alerte_a is not None:
                self._system_alert("✅ IBKR reconnecté",
                                   f"Connexion rétablie après environ {_duree(self._ibkr_coupure_max)}. "
                                   f"État relu chez IBKR, protections revérifiées.")
            self._ibkr_alerte_a = None
            self._ibkr_coupure_max = 0.0
            return
        self._ibkr_coupure_max = max(self._ibkr_coupure_max, coupure)
        if coupure >= self.ALERTE_IBKR_S and (
                self._ibkr_alerte_a is None or coupure - self._ibkr_alerte_a >= self.RAPPEL_IBKR_S):
            self._ibkr_alerte_a = coupure
            self._system_alert("🔌 IBKR injoignable",
                               f"Pas de connexion à IB Gateway depuis {_duree(coupure)}. Actions "
                               f"européennes en pause, Alpaca continue, positions protégées par "
                               f"leurs stops chez IBKR.\nSi IBKR Mobile demande une validation, "
                               f"accepte-la. Sinon, sur le serveur : docker compose logs ib-gateway")

    def _texte_etat(self, now: Optional[datetime] = None) -> str:
        """État du bot en quelques lignes (résumé quotidien et commande /etat).
        Lecture seule : peut être appelé depuis le fil des commandes."""
        now = now or datetime.now(timezone.utc)
        lignes = ["Mode : " + ("SIMULATION (aucun ordre envoyé)" if self.dry_run else "PAPER")]
        gf = self.garde_fous
        eq = dict(getattr(self, "_broker_equity", {}) or {})
        lus = set(getattr(self, "_brokers_ok", set()) or set())
        if gf is not None:
            ref = dict(gf.etat.get("reference") or {})
            comptes, base, pnl = [], 0.0, 0.0
            for b, nom, devise in (("alpaca", "Alpaca", " $"), ("ibkr", "IBKR", " €")):
                v = float(eq.get(b) or 0)
                if b in lus and b in ref and v > 0 and ref[b] > 0:
                    base += ref[b]
                    pnl += v - ref[b]
                    comptes.append(f"{nom} {v:,.0f}{devise} ({(v - ref[b]) / ref[b]:+.2%})")
            if base > 0:
                lignes.append(f"P&L du jour : {pnl / base:+.2%} ({pnl:+,.0f})")
            if comptes:
                lignes.append("Comptes : " + " · ".join(comptes))
            lignes.append(f"Achats aujourd'hui : {gf.etat.get('ordres', 0)} "
                          f"(limite {gf.limites.ordres_jour})")
        positions = sorted(self.book.tickers())
        lignes.append(f"Positions du bot : {len(positions)}"
                      + (f" — {', '.join(positions)}" if positions else ""))
        if self.noyau_params.actif:
            lignes.append(f"Noyau : régime macro {self._regime_noyau}")
        if self.TRADE_IBKR:
            ib = getattr(self.engine, "_ibkr", None)
            if ib is not None and ib.is_connected():
                lignes.append("IBKR : connecté" + (f" ({ib.reconnexions} reconnexion(s) depuis le "
                                                    f"démarrage)" if ib.reconnexions else ""))
            elif ib is not None and ib.coupure_s():
                lignes.append(f"IBKR : injoignable depuis {_duree(ib.coupure_s())}")
            else:
                lignes.append("IBKR : non connecté")
        raison = interrupteur.raison_arret()
        bloque = None
        if gf is not None:
            if gf.etat.get("bloque"):
                bloque = gf.etat["bloque"]
            elif gf.etat.get("ordres", 0) >= gf.limites.ordres_jour:
                bloque = "limite d'achats du jour atteinte"
        if raison:
            lignes.append(f"Entrées : ⏸ suspendues ({raison})")
        elif bloque:
            lignes.append(f"Entrées : 🛑 bloquées jusqu'à demain ({bloque})")
        else:
            lignes.append("Entrées : permises")
        if self._dernier_cycle is not None:
            lignes.append(f"Dernier cycle : {self._dernier_cycle.astimezone(PARIS):%d/%m %H:%M} (Paris)")
        return "\n".join(lignes)

    def _une_fois_par_jour(self, nom_fichier: str, jour: str) -> bool:
        """True (et mémorise) si l'action du jour n'a pas encore été faite —
        mémoire sur disque : un redémarrage ne renvoie pas le message."""
        marque = chemins.DONNEES / nom_fichier
        try:
            if marque.read_text(encoding="utf-8").strip() == jour:
                return False
        except OSError:
            pass
        try:
            marque.parent.mkdir(parents=True, exist_ok=True)
            marque.write_text(jour, encoding="utf-8")
        except OSError:
            pass
        return True

    def _resume_quotidien(self, now: datetime) -> None:
        """Du lundi au vendredi, après RESUME_HEURE (Paris, 22:30 = après la
        clôture de New York) : P&L, positions, achats, état d'IBKR."""
        local = now.astimezone(PARIS)
        if local.weekday() >= 5 or local.time() < self._heure_resume:
            return
        if not self._une_fois_par_jour("dernier_resume.txt", local.date().isoformat()):
            return
        self.alerts.notifier(f"📊 Résumé du {local:%d/%m/%Y}", self._texte_etat(now),
                             categorie="RESUME", couleur="info", toujours=True)

    def _rappel_dimanche(self, now: datetime) -> None:
        """Dimanche soir : rappel de la validation IBKR hebdomadaire."""
        if not self.TRADE_IBKR:
            return
        local = now.astimezone(PARIS)
        if local.weekday() != 6 or local.time() < self._heure_rappel:
            return
        if not self._une_fois_par_jour("dernier_rappel.txt", local.date().isoformat()):
            return
        ib = getattr(self.engine, "_ibkr", None)
        if ib is not None and ib.is_connected():
            texte = ("IBKR est connecté ✓.\nIB Gateway redémarre chaque matin à 7h00. Une fois par "
                     "semaine, IBKR peut demander une validation : si IBKR Mobile t'envoie une "
                     "notification de connexion, accepte-la.")
        else:
            depuis = ib.coupure_s() if ib is not None else None
            texte = ("IBKR n'est PAS connecté" + (f" (depuis {_duree(depuis)})" if depuis else "")
                     + ".\nOuvre IBKR Mobile et valide la connexion en attente. Sans validation, "
                       "pas d'ordres sur les actions européennes ; Alpaca continue.")
        self.alerts.notifier("📱 Rappel du dimanche : connexion IBKR", texte,
                             categorie="RESUME", couleur="info", toujours=True)

    # ── Commandes Telegram (/etat, /stop) ─────────────────────────────────

    def _demarrer_commandes(self) -> None:
        tg = Telegram.depuis_env()
        if tg is None or not reglages.oui(os.getenv("TELEGRAM_COMMANDES", "oui")):
            return
        self._ecoute = EcouteCommandes(tg, {
            "/etat": lambda: "📋 État du bot\n" + self._texte_etat(),
            "/stop": self._commande_stop,
            "/rapport": self._commande_rapport,
            "/positions": lambda: veille.texte_positions(self, self.veilleur),
            "/risque": lambda: veille.texte_risque(self, self.veilleur),
            "/actus": lambda: (self.veilleur.texte_actus() if self.veilleur is not None
                               else "Sentinelle inactive."),
            "/sentinelle": lambda: (self.veilleur.texte_sentinelle() if self.veilleur is not None
                                    else "Sentinelle inactive (sentinelle.actif: false)."),
            "/aide": self._commande_aide,
        })
        self._ecoute.demarrer()
        log.info("Telegram : commandes /etat, /positions, /risque, /actus, /sentinelle, "
                 "/rapport, /stop et /aide actives")

    def _commande_stop(self) -> str:
        interrupteur.activer("commande Telegram /stop")
        return ("⏸ Interrupteur d'arrêt activé : plus aucune nouvelle entrée (effectif sous 30 s). "
                "Les positions ouvertes restent surveillées et protégées.\n"
                "Reprise, sur le serveur : docker compose exec bot rm /data/STOP")

    @staticmethod
    def _commande_aide() -> str:
        return ("/etat — état du bot (P&L du jour, positions, IBKR)\n"
                "/positions — chaque position : P&L, distance au stop, âge, résultats à venir\n"
                "/risque — régimes, exposition, drawdown, limites\n"
                "/actus — derniers événements relevés par la sentinelle\n"
                "/sentinelle — mode, entrées suspendues, bilan des alertes\n"
                "/rapport — rapport par poche (noyau, xgb, logit) du mois en cours\n"
                "/stop — plus aucune nouvelle entrée (les positions restent protégées)\n"
                "La reprise se fait sur le serveur, volontairement : un téléphone perdu ne "
                "peut pas relancer les achats.")

    def _market_open(self, ticker: str) -> bool:
        """Marché du titre ouvert ? (horloge Alpaca pour les US, calendrier pour IBKR)."""
        try:
            if _broker_of(ticker) == "ibkr":
                return IBKRBroker.is_market_open(ticker)
            cache = getattr(self, "_alpaca_open_cache", None)
            if cache is None:
                cache = self.engine.alpaca.is_market_open()
                self._alpaca_open_cache = cache
            return bool(cache)
        except Exception:
            return False

    # ── Cycle principal ───────────────────────────────────────────────────

    def _run_cycle(self, universes: dict[str, list[str]]) -> None:
        """Exécute un cycle complet : comptes → sorties → signaux → exécution."""
        now = datetime.now(timezone.utc)
        p = self.params
        log.info(f"\n── Cycle #{self.iteration} — {now.strftime('%Y-%m-%d %H:%M UTC')} ──")
        self._alpaca_open_cache = None
        self._stale_this_cycle = []

        try:
            # 0. Noms des lignes IBKR du noyau, AVANT la première lecture des positions
            self._preparer_noms_ibkr()

            # 1. Comptes + positions des deux brokers
            account, positions = self._get_account_state()
            if account is None:
                log.warning("Impossible de récupérer le compte — cycle ignoré")
                return
            current_prices = {pp["symbol"]: float(pp.get("current_price", 0))
                              for pp in positions if pp.get("current_price")}
            self._prix_courants = current_prices

            # 2. Registre ML ↔ brokers (positions fermées chez le broker par stop/objectif)
            self._sync_book(positions, current_prices)

            # 2 bis. Migration unique (GLD, PANX.PA → noyau ; modèle des positions ML)
            self._migrer(positions)

            # 2 ter. Réconciliation (démarrage / retour d'IBKR) : chaque position du
            # bot a son stop chez le courtier ; les inconnues sont signalées
            self._reconcilier(positions)

            # 3. Suivi du portefeuille + drawdown (coupe-circuit)
            snapshot = self.tracker.update(account, positions, current_prices)
            if not self.noyau_params.actif and self._once("drift", now):
                drift_alerts = self.tracker.check_allocation_drift()
                if drift_alerts:
                    self.alerts.allocation_drift(drift_alerts)
            risk_state = self.risk.compute_state(account, positions,
                                                 history=self.tracker.equity_curve())
            self._risk_state = risk_state
            log.info(
                f"  Compte : ${risk_state.capital_total:,.0f} | "
                f"cash ${risk_state.cash_available:,.0f} | "
                f"expo {risk_state.exposure_pct:.0%} | "
                f"DD {risk_state.drawdown_current:.1%} | "
                f"positions ML {len(self.book)} | mode={risk_state.mode}"
            )

            # 3 bis. Garde-fous : exposition par courtier, perte du jour
            self._expo = {b: sum(abs(float(pp.get("market_value") or 0)) for pp in positions
                                 if pp.get("broker") == b) for b in ("alpaca", "ibkr")}
            if self.garde_fous is not None:
                franchie = self.garde_fous.suivre_pertes(
                    now, getattr(self, "_broker_equity", {}), getattr(self, "_brokers_ok", set()))
                if franchie:
                    log.critical(f"🛑 PERTE MAXIMALE DU JOUR : {franchie} — plus aucune entrée "
                                 f"jusqu'à demain (positions et stops toujours gérés)")
                    self._system_alert("🛑 Perte maximale du jour atteinte",
                                       f"{franchie}. Plus aucune entrée jusqu'à demain ; "
                                       f"positions et stops toujours gérés.")

            # 4. Sorties des positions ML + protections chez le broker (+ réduction
            #    au plafond des positions trop grosses)
            self._manage_exits(current_prices, now)

            # 4 a. Macro à la bonne date → régime macro du noyau (message à chaque
            #      changement, même interrupteur actif) ; suivi des poches, journal
            macro = self._fetch_macro_safe(now)
            self._regime_macro(macro, now, positions)
            self._suivi_poches(positions, now)

            # 4 bis. Interrupteur d'arrêt : sorties et protections ont tourné
            # ci-dessus ; aucune entrée (noyau, signaux ML) tant qu'il est actif
            if self._surveiller_interrupteur():
                log.info("  Interrupteur d'arrêt actif — aucune entrée ce cycle")
                return

            # 4 ter. Limites du jour (perte max, nombre d'achats) : pas d'entrée
            blocage = self.garde_fous.raison_blocage(now) if self.garde_fous is not None else None
            if blocage:
                log.warning(f"  Garde-fou : {blocage} — aucune entrée ce cycle")
                return

            # 4 quater. Noyau d'allocation (tranches, rééquilibrage) : son propre
            # régime macro, indépendant du coupe-circuit et du filtre VIX du ML
            self._cycle_noyau(now, positions)

            # 5. Coupe-circuit de drawdown (même règle que le backtest)
            if strat.kill_switch(risk_state.drawdown_current, p):
                log.critical(
                    f"Drawdown {risk_state.drawdown_current:.1%} ≥ "
                    f"{p.max_drawdown_stop:.0%} — aucune nouvelle entrée"
                )
                if self._once("kill_switch", now):
                    self.alerts.drawdown_alert(risk_state.drawdown_current,
                                               -p.max_drawdown_stop,
                                               risk_state.capital_total)
                return

            # 6. Régime de marché (tendance + VIX) → règles de la stratégie
            from ml.market_regime import get_regime
            reg = get_regime()
            self._regime = reg
            self._rules = strat.regime_rules(reg["regime"], p)
            prev_regime = getattr(self, "_last_regime_name", None)
            if reg["regime"] != prev_regime:
                log.info(f"  Régime marché : {reg['regime'].upper()} "
                         f"(VIX {reg['vix']}) — seuil "
                         f"{strat.entry_threshold(p, self._rules):.0%}, "
                         f"tailles ×{self._rules['size_mult']}")
                if prev_regime is not None:   # pas d'alerte au tout 1er cycle
                    self._notify_regime_change(prev_regime, reg)
                self._last_regime_name = reg["regime"]

            if not self._rules["allow_new"]:
                log.warning(f"  RÉGIME CRISE (VIX {reg['vix']}) — "
                            f"aucune nouvelle entrée, gestion des sorties uniquement")
                return

            # 7. Régime macro en escalade : aucune nouvelle entrée ML (les positions
            #    ouvertes gardent leurs stops)
            if self.noyau_params.actif and self._regime_noyau == "escalade":
                log.warning("  Régime macro ESCALADE — aucune nouvelle entrée ML")
                return

            # 7 bis. Features relatives (si activées) : indices + univers du cycle
            self._preparer_contextes(universes)

            # 8. Budgets du cycle PAR BROKER : cash − réserve (fraction du capital)
            self._cycle_budget = {
                b: strat.entry_budget(self._broker_cash.get(b, 0.0),
                                      self._broker_equity.get(b, 0.0), p)
                for b in ("alpaca", "ibkr")
            }
            self._cycle_orders = 0
            # Tickers avec ordre en attente → exclus du scan (anti-rachat en boucle)
            self._open_order_tickers = self._get_open_order_tickers()
            if self._open_order_tickers:
                log.info(f"  Ordres en attente (exclus) : {', '.join(sorted(self._open_order_tickers))}")

            # 9. Scanner les univers
            all_signals: list[dict] = []
            for pocket, tickers in universes.items():
                all_signals.extend(self._scan_pocket(pocket, tickers, macro, risk_state, positions))

            if all_signals:
                log.info(f"  {len(all_signals)} ordre(s) d'entrée passé(s)")
            else:
                log.info("  Aucune entrée cette itération")
            self._report_stale_data(now)

            # 10. DCA poche passive — remplacé par le noyau (dca.enabled: false,
            #     code conservé : sans effet tant que la config ne le réactive pas)
            self._maybe_dca(snapshot)

            # 11. Rapport quotidien (si 23h UTC)
            if self._should_send_daily_report(now):
                self._send_daily_report(snapshot, positions)

        except Exception as e:
            log.error(f"Erreur dans le cycle #{self.iteration} : {e}", exc_info=True)
            self.alerts.system_error("cycle", str(e))

    # ── Registre des positions ML ─────────────────────────────────────────

    def _sync_book(self, positions: list[dict], current_prices: dict[str, float]) -> None:
        """Initialise (1re fois) puis réconcilie le registre avec les brokers."""
        try:
            if not self.book.exists():
                self.book.bootstrap(positions, risk_manager=self.risk)
            removed = self.book.reconcile(positions,
                                          brokers_ok=getattr(self, "_brokers_ok", {"alpaca"}))
        except Exception as e:
            log.warning(f"  Registre ML : réconciliation impossible ({e})")
            return
        for e in removed:
            t = e.get("ticker", "?")
            entry = float(e.get("entry_price") or 0)
            last = current_prices.get(t) or self._last_close(t) or entry
            kind = "take_profit" if (e.get("take") and last >= 0.99 * float(e["take"])) else "stop_loss"
            pnl = (last - entry) / entry if entry > 0 else 0.0
            log.info(f"  Position ML {t} fermée chez le broker ({kind}, ~{pnl:+.1%})")
            self._flux(PositionsBook.modele_de(e), e.get("broker", "alpaca"), t,
                       -float(e.get("qty") or 0) * float(last))
            try:
                self.alerts.stop_hit(ticker=t, stop_type=kind, entry=entry,
                                     exit_price=last, pnl_pct=pnl)
            except Exception:
                pass

    def _reconcilier(self, positions: list[dict]) -> None:
        """Au démarrage, puis à chaque retour d'IBKR : l'état réel des comptes
        fait foi. Chaque position du bot doit avoir son stop chez le courtier
        (reposé sinon, marché ouvert ou non, avec alerte). Une position que le
        bot ne connaît pas est SIGNALÉE, jamais liquidée. Les ETF de la poche
        DCA (sans stop par construction) ne sont pas « inconnus »."""
        faits = self.__dict__.setdefault("_reconcilies", set())
        a_faire = set(getattr(self, "_brokers_ok", set())) - faits
        if not a_faire:
            return
        dca = set(_dca_etf_weights(self.cfg.get("dca") or {}))
        dca |= noy.univers_global(self.noyau_params)        # lignes du noyau : sans stop
        livre = dict(self.book.items())
        inconnues = [f"{pp.get('symbol')} ×{float(pp.get('qty') or 0):g} "
                     f"({'IBKR' if pp.get('broker') == 'ibkr' else 'Alpaca'})"
                     for pp in positions
                     if pp.get("broker") in a_faire and pp.get("symbol")
                     and pp["symbol"] not in livre and pp["symbol"] not in dca]
        verifiees = reposees = 0
        for t, e in livre.items():
            if e.get("broker", "alpaca") not in a_faire:
                continue
            verifiees += 1
            try:
                status = self.engine.ensure_protection(e, dry_run=self.dry_run)
            except Exception as ex:
                log.warning(f"    [{t}] Réconciliation : protection non vérifiée ({ex})")
                continue
            self._protect_checked[t] = time.monotonic()
            if status in ("placed", "dry_run"):
                reposees += 1
            self._suite_protection(t, e, status)
        if inconnues:
            log.warning(f"  Position(s) inconnue(s) du bot : {', '.join(inconnues)} — "
                        f"non gérées, jamais liquidées automatiquement")
            self._system_alert(
                "⚠️ Positions que le bot ne connaît pas",
                "Présentes sur le compte, mais pas ouvertes par le bot :\n"
                + "\n".join(f"• {i}" for i in inconnues)
                + "\nLe bot n'y touche pas : ni stop, ni vente automatique.")
        faits |= a_faire
        log.info(f"  Réconciliation {'+'.join(sorted(a_faire))} : {verifiees} position(s) du bot "
                 f"vérifiée(s), {reposees} stop(s) reposé(s), {len(inconnues)} inconnue(s)")

    def _manage_exits(self, current_prices: dict[str, float], now: datetime) -> None:
        """Sorties stop / objectif / durée max des positions ML, puis vérification
        de leur protection chez le broker (stop + objectif GTC)."""
        book = dict(self.book.items())
        if not book:
            return
        # Prix manquant (IBKR non lu) → dernière clôture connue
        prices = dict(current_prices)
        for t in book:
            if not prices.get(t):
                px = self._last_close(t)
                if px:
                    prices[t] = px

        for hit in self.risk.check_exits(book, prices, today=now, params=self.params):
            ticker = hit["ticker"]
            if not self._market_open(ticker):
                log.debug(f"    [{ticker}] sortie {hit['type']} due mais marché fermé — reportée")
                continue
            log.info(f"  {'🎯' if hit['type'] == 'take_profit' else '⏱️' if hit['type'] == 'time' else '🛑'} "
                     f"Sortie {hit['type']} — {ticker} | P&L={hit['pnl_pct']:+.2%}")
            try:
                res = self.engine.close_position(ticker, dry_run=self.dry_run,
                                                 qty=hit.get("qty"), reason=hit["type"])
            except Exception as e:
                log.warning(f"    [{ticker}] Clôture impossible : {e}")
                continue
            if (res or {}).get("status", "submitted") in _OK_STATUSES or "id" in (res or {}):
                if not self.dry_run:
                    e = self.book.remove(ticker) or book.get(ticker) or {}
                    self._flux(PositionsBook.modele_de(e), e.get("broker", "alpaca"), ticker,
                               -float(e.get("qty") or 0) * float(hit["current_price"]))
                self.alerts.stop_hit(ticker=ticker, stop_type=hit["type"],
                                     entry=hit.get("entry_price", 0),
                                     exit_price=hit["current_price"], pnl_pct=hit["pnl_pct"])

        # Positions plus grosses que 1,25 × le plafond → ramenées au plafond
        self._reduire_au_plafond(prices)

        # Protection chez le broker (au plus toutes les 30 min par position)
        mono = time.monotonic()
        for t, e in self.book.items():
            if mono - self._protect_checked.get(t, 0.0) < _PROTECTION_CHECK_S:
                continue
            if not self._market_open(t):
                continue
            if e.get("broker", "alpaca") == "ibkr" and "ibkr" not in getattr(self, "_brokers_ok", set()):
                continue
            self._protect_checked[t] = mono
            try:
                status = self.engine.ensure_protection(e, dry_run=self.dry_run)
                self._suite_protection(t, e, status)
            except Exception as ex:
                log.warning(f"    [{t}] Protection non vérifiée : {ex}")

    def _suite_protection(self, ticker: str, e: dict, status: str) -> None:
        """Journal + alerte selon le résultat d'ensure_protection."""
        broker = str(e.get("broker", "alpaca")).upper()
        if status == "placed":
            log.warning(f"  🛡️ {ticker} : position SANS stop chez {broker} — stop {e['stop']:.2f} / "
                        f"objectif {e['take']:.2f} reposés")
            self._system_alert("🛡️ Stop reposé",
                               f"{ticker} ({broker}) n'avait pas de stop chez le courtier : "
                               f"stop {e['stop']:.2f} / objectif {e['take']:.2f} reposés.")
        elif status == "invisible" and self._once(f"protection-invisible-{ticker}"):
            log.error(f"  {ticker} : stop reposé il y a moins de 6 h mais toujours invisible chez "
                      f"{broker} — à vérifier à la main")
            self._system_alert("⚠️ Stop invisible",
                               f"{ticker} ({broker}) : la protection reposée n'apparaît pas dans "
                               f"les ordres ouverts. Vérifier dans le portail du courtier.")

    def _last_close(self, ticker: str) -> Optional[float]:
        try:
            df = self.pipeline.fetch_ohlcv(ticker, period=self.params.history_period)
            return float(df["close"].iloc[-1]) if not df.empty else None
        except Exception:
            return None

    # ── Scan par poche ────────────────────────────────────────────────────

    def _scan_pocket(
        self,
        pocket:     str,
        tickers:    list[str],
        macro:      object,
        risk_state: RiskState,
        positions:  list[dict],
    ) -> list[dict]:
        """Scanne une poche en deux temps : (1) proba de chaque modèle pour chaque
        titre (journal des prévisions) ; (2) signaux classés par proba
        décroissante → poche du modèle, taille, risque, exécution : les
        meilleures probas prennent les places des poches en premier."""
        signals = []
        if not tickers:
            return signals

        log.debug(f"  Scan poche '{pocket}' — {len(tickers)} ticker(s)")
        # « Déjà engagé » = position (tout propriétaire : jamais deux stratégies sur
        # le même symbole), ordre en attente, ou position ML d'un broker non lu.
        existing = {pp.get("symbol", "") for pp in positions}
        existing |= getattr(self, "_open_order_tickers", set())
        existing |= self.book.tickers()

        candidats: list[dict] = []
        for ticker in tickers:
            battement.battre(f"cycle {self.iteration} {ticker}")
            try:
                candidats.extend(self._evaluer_ticker(ticker, macro, existing))
            except Exception as e:
                log.warning(f"    [{ticker}] Erreur : {e}")
                continue

        for groupe in strat.arbitrer_signaux(candidats):
            if groupe["ticker"] in existing:
                continue
            # Sentinelle : titre sous surveillance, choc de marché, résultats imminents
            motif = (self.veilleur.veto(groupe["ticker"], datetime.now(timezone.utc))
                     if self.veilleur is not None else None)
            if motif:
                log.info(f"    [{groupe['ticker']}] signal non exécuté — {motif}")
                for c in groupe["candidats"]:
                    self._noter_signal(c, False, f"sentinelle : {motif}")
                continue
            try:
                signal = self._executer_groupe(groupe, risk_state)
            except Exception as e:
                log.warning(f"    [{groupe['ticker']}] Erreur : {e}")
                continue
            if signal:
                signals.append(signal)
                existing.add(groupe["ticker"])
        return signals

    def _modeles(self) -> list[str]:
        """Modèles du satellite (xgb seul en mode historique)."""
        return self.sizing.modeles

    def _process_ticker(
        self,
        ticker:     str,
        pocket:     str,
        macro:      object,
        risk_state: RiskState,
        existing:   set[str],
    ) -> Optional[dict]:
        """Un titre de bout en bout : évaluation par chaque modèle puis exécution."""
        for groupe in strat.arbitrer_signaux(self._evaluer_ticker(ticker, macro, existing)):
            return self._executer_groupe(groupe, risk_state)
        return None

    def _evaluer_ticker(self, ticker: str, macro: object, existing: set[str]) -> list[dict]:
        """Données → features → proba de chaque modèle. Toutes les probas vont au
        journal des prévisions ; renvoie les candidats au-dessus du seuil."""
        p = self.params
        if ticker in existing:
            log.debug(f"    [{ticker}] Position déjà ouverte — skip")
            return []

        # Données : barres terminées + contrôle de fraîcheur
        df = self.pipeline.fetch_ohlcv(ticker, period=p.history_period)
        health = data_health(ticker, df)
        if not health["ok"]:
            self._stale_this_cycle.append(health)
            return []
        if len(df) < 200:
            log.debug(f"    [{ticker}] Données insuffisantes ({len(df)} barres)")
            return []

        # Features (+ relatives si l'option est active : contexte du cycle)
        ctx = (self._contextes or {}).get(ticker)
        X, y = self.fe.build_feature_matrix(df, macro, forward_days=p.forward_days,
                                            threshold=p.target_threshold, ticker=ticker,
                                            contexte=ctx)
        if X.empty:
            return []

        # Indicateurs de la DERNIÈRE séance terminée (pas X.iloc[-1] : X s'arrête
        # forward_days séances plus tôt — bug corrigé le 28/10/2026)
        X_live = self.fe.latest_features(df, macro, fill_values=X.median(numeric_only=True),
                                         ticker=ticker, contexte=ctx)
        if X_live.empty:
            return []
        bar_date = str(df.index[-1].date())
        prix_ref = float(df["close"].iloc[-1])

        rules = self._rules
        candidats = []
        for modele in self._modeles():
            model = self._get_or_train_model(ticker, X, y, modele)
            if model is None:
                continue
            _, prob = model.predict_latest(X_live)
            log.debug(f"    [{ticker}] {modele} séance {bar_date} | prob={prob:.2%}")
            if self.journal is not None:
                self.journal.noter_prevision(bar_date, ticker, modele, prob, prix_ref)
            # Règle d'entrée (seuil + bonus de régime) — identique au backtest
            if not strat.wants_entry(prob, p, rules):
                if prob >= p.min_probability and self._once(f"regime-skip-{ticker}-{modele}-{bar_date}"):
                    log.info(f"    [{ticker}] {modele} prob {prob:.0%} < seuil "
                             f"{strat.entry_threshold(p, rules):.0%} — écarté (régime {rules['regime']})")
                continue
            candidats.append({"ticker": ticker, "modele": modele, "prob": float(prob),
                              "model": model, "df": df, "X_live": X_live,
                              "bar_date": bar_date, "prix_ref": prix_ref})
        return candidats

    def _noter_signal(self, c: dict, execute: bool, motif: str = "") -> None:
        if self.journal is not None:
            self.journal.noter_signal(c["bar_date"], c["ticker"], c["modele"], c["prob"],
                                      c["prix_ref"], execute, motif)

    def _taille_ml(self, c: dict, broker: str, equity: float, entry_price: float,
                   asset_type: str, atr: Optional[float]):
        """Ordre dimensionné pour le candidat `c`, ou (None, raison).
        Mode historique : Kelly d'origine. Mode kelly_reel : quart de Kelly réel
        du modèle, plafonné, borné par la poche du modèle sur ce compte."""
        rules = self._rules
        ticker, prob = c["ticker"], c["prob"]
        if not self.sizing.kelly_reel:
            return self.risk.size_position(
                ticker=ticker, side="buy", entry_price=entry_price,
                capital=strat.position_capital(equity, rules),
                win_prob=prob, asset_type=asset_type, atr=atr), ""
        prix = getattr(self, "_prix_courants", None) or {}
        miennes = [(t, e) for t, e in self.book.items()
                   if e.get("broker", "alpaca") == broker and PositionsBook.modele_de(e) == c["modele"]]
        investi = sum(float(e.get("qty") or 0) * float(prix.get(t) or e.get("entry_price") or 0)
                      for t, e in miennes)
        montant, raison = strat.montant_entree_ml(
            capital=equity, prob=prob, modele=c["modele"], sz=self.sizing, rules=rules,
            investi_modele=investi, positions_modele=len(miennes))
        if montant <= 0:
            return None, raison
        q = self.sizing.poche(c["modele"])
        k = strat.kelly_reel(prob, q.avg_win, q.avg_loss, self.sizing.kelly_fraction)
        order = self.risk.size_position(
            ticker=ticker, side="buy", entry_price=entry_price, capital=equity,
            win_prob=prob, asset_type=asset_type, atr=atr,
            target_notional=montant, kelly_f=round(k, 4))
        if order.qty < 1:
            return None, f"{montant:,.0f} ne paie pas 1 titre à {entry_price:,.2f}"
        return order, ""

    def _executer_groupe(self, groupe: dict, risk_state: RiskState) -> Optional[dict]:
        """Un titre signalé par un ou deux modèles → UNE seule position, attribuée
        au modèle de plus forte proba (repli sur l'autre si sa poche est pleine).
        Chaque signal va au journal, exécuté ou non (avec le motif)."""
        p = self.params
        ticker = groupe["ticker"]
        c0 = groupe["candidats"][0]
        df, X_live, bar_date = c0["df"], c0["X_live"], c0["bar_date"]

        # Destination
        is_forex   = "=X" in ticker
        broker     = _broker_of(ticker)
        asset_type = "forex" if is_forex else "stock"
        dest = None
        if broker == "ibkr" and not self.TRADE_IBKR:
            dest = "IBKR désactivé"
        elif is_forex and not self._forex_allowed():
            dest = "permission forex IBKR en attente"
        elif broker not in getattr(self, "_brokers_ok", {"alpaca"}):
            dest = f"{broker.upper()} non connecté (IB Gateway éteint ?)"
        if dest:
            for c in groupe["candidats"]:
                self._noter_signal(c, False, dest)
            return self._signal_only(ticker, bar_date, c0["prob"], c0["model"], dest)

        # Prix d'entrée estimé (contrôlé contre la dernière clôture)
        last_close = float(df["close"].iloc[-1])
        entry_price = self._live_price(ticker, last_close)
        if entry_price is None:
            for c in groupe["candidats"]:
                self._noter_signal(c, False, "prix temps réel incohérent")
            return None

        # Taille : fraction Kelly du CAPITAL du compte (× régime), bornée par le budget
        equity = float(self._broker_equity.get(broker, 0.0))
        budget = float(self._cycle_budget.get(broker, 0.0))
        atr = None
        if "atr_14" in X_live.columns:
            v = float(X_live["atr_14"].iloc[-1])
            atr = v if v > 0 else None
        choisi, order, motifs = None, None, {}
        for c in groupe["candidats"]:
            o, motif = self._taille_ml(c, broker, equity, entry_price, asset_type, atr)
            if o is not None:
                choisi, order = c, o
                break
            motifs[c["modele"]] = motif
        if choisi is None:
            for c in groupe["candidats"]:
                self._noter_signal(c, False, motifs.get(c["modele"], "non retenu"))
            if self._once(f"poche-{ticker}-{bar_date}"):
                log.info(f"    [{ticker}] signal non retenu : " + " ; ".join(
                    f"{m} {motif}" for m, motif in motifs.items()))
            return None
        for c in groupe["candidats"]:
            if c is not choisi:
                self._noter_signal(c, False, f"même titre, attribué à {choisi['modele']} "
                                             f"(proba {choisi['prob']:.0%})")
        prob, model, modele = choisi["prob"], choisi["model"], choisi["modele"]
        state_b = RiskState(
            capital_total=equity, cash_available=max(budget, 0.0),
            deployed=risk_state.deployed, exposure_pct=risk_state.exposure_pct,
            drawdown_current=risk_state.drawdown_current, mode=risk_state.mode,
        )
        if order.qty >= 1:
            book_pos = {t: {"market_value": float(e.get("qty", 0)) * float(e.get("entry_price", 0))}
                        for t, e in self.book.items()}
            order = self.risk.approve(order, state_b, book_pos,
                                      self._price_matrix(list(book_pos) + [ticker]))
        if not order.approved or order.qty < 1:
            raison = order.reject_reason or "budget insuffisant pour 1 titre"
            self._noter_signal(choisi, False, raison)
            if self._once(f"reject-{ticker}-{bar_date}"):
                log.info(f"    [{ticker}] signal {prob:.0%} non retenu : {raison}")
            return None

        # Alerte signal : UNE par titre et par séance (avant : à chaque cycle)
        self._alert_signal(ticker, bar_date, prob, model, order)

        # ── Garde-fous d'exécution ───────────────────────────────────────
        if not self._market_open(ticker):
            self._noter_signal(choisi, False, "en attente de l'ouverture du marché")
            log.debug(f"    [{ticker}] signal valide — exécution à l'ouverture")
            return None
        if self._cycle_orders >= p.max_orders_per_cycle:
            self._noter_signal(choisi, False, "plafond d'ordres du cycle")
            log.info(f"    [{ticker}] Plafond {p.max_orders_per_cycle} ordres/cycle atteint — reporté")
            return None
        if len(self.book) + self._cycle_orders >= p.max_positions:
            self._noter_signal(choisi, False, f"{p.max_positions} positions ML déjà ouvertes")
            log.info(f"    [{ticker}] {p.max_positions} positions ML déjà ouvertes — skip")
            return None
        if order.notional < p.min_order_notional:
            self._noter_signal(choisi, False, "ordre dérisoire")
            log.info(f"    [{ticker}] Ordre dérisoire (${order.notional:,.0f}) — skip")
            return None
        if order.notional > budget:
            self._noter_signal(choisi, False, f"cash {broker} insuffisant")
            log.info(f"    [{ticker}] Cash {broker} insuffisant (reste ${budget:,.0f}) — skip")
            return None

        # Limites dures (dernier rempart, indépendant de la stratégie)
        now = datetime.now(timezone.utc)
        expo = getattr(self, "_expo", {})
        if self.garde_fous is not None:
            refus = self.garde_fous.verifier_entree(now, order.notional, equity, expo.get(broker, 0.0))
            if refus:
                self._noter_signal(choisi, False, f"garde-fou : {refus}")
                log.warning(f"    [{ticker}] Garde-fou : {refus} — ordre non passé")
                return None

        # Exécution
        result = self.engine.execute_signal(order, dry_run=self.dry_run)
        if result.get("status") not in _OK_STATUSES:
            self._noter_signal(choisi, False, "exécution échouée")
            log.warning(f"    [{ticker}] Exécution échouée : "
                        f"{result.get('error') or result.get('status') or 'statut inconnu'}")
            return None
        self._noter_signal(choisi, not self.dry_run, "simulation" if self.dry_run else "")

        self.alerts.order_executed(result)
        if not self.dry_run:
            if self.garde_fous is not None:
                self.garde_fous.noter_achat(now)
            expo[broker] = expo.get(broker, 0.0) + order.notional
            if result.get("protection_incomplete"):
                # jambe stop/objectif rejetée : vérification au prochain cycle,
                # sans attendre le délai de 30 min
                self._protect_checked.pop(ticker, None)
                self._system_alert("⚠️ Protection incomplète",
                                   f"{ticker} : stop ou objectif rejeté par IBKR à l'entrée — "
                                   f"repose automatique au prochain cycle.")
            # Registre ML : la position appartient au bot (sorties, protection)
            self.book.add(ticker, broker=broker, qty=order.qty,
                          entry_price=float(result.get("entry_price") or entry_price),
                          stop=order.stop_loss, take=order.take_profit,
                          entry_date=datetime.now(timezone.utc).date().isoformat(),
                          order_id=str(result.get("order_id", "")), modele=modele)
            self._flux(modele, broker, ticker, order.notional)
            try:
                from trading_engine import log_trade
                log_trade(ticker, order.side, order.notional,
                          score=int(prob * 100), order=result,
                          ia_reason=f"Bot ML {modele} ({broker})")
            except Exception:
                log.debug("trade_log non mis à jour", exc_info=True)
        self._cycle_budget[broker] = budget - order.notional
        self._cycle_orders += 1
        log.info(
            f"  ✅ [{ticker}] Ordre {'[DRY-RUN] ' if self.dry_run else ''}exécuté "
            f"({broker}, {modele}) — {order.qty} × ${entry_price:,.2f} = ${order.notional:,.0f} "
            f"| prob={prob:.0%} | ordre {self._cycle_orders}/{p.max_orders_per_cycle} du cycle"
        )
        return result

    def _signal_only(self, ticker, bar_date, prob, model, why: str) -> None:
        if self._signal_sent.get(ticker) != bar_date:
            self._signal_sent[ticker] = bar_date
            log.info(f"    [{ticker}] Signal {prob:.0%} NON exécuté ({why})")
            self.alerts.signal(ticker=ticker, side="buy", prob=prob,
                               model=getattr(model, "model_type", "xgb"),
                               features=model.feature_importance())
        return None

    def _alert_signal(self, ticker, bar_date, prob, model, order) -> None:
        if self._signal_sent.get(ticker) == bar_date:
            return
        self._signal_sent[ticker] = bar_date
        self.alerts.signal(ticker=ticker, side="buy", prob=prob,
                           model=getattr(model, "model_type", "xgb"),
                           features=model.feature_importance(),
                           kelly_f=order.kelly_f, notional=order.notional)

    def _live_price(self, ticker: str, last_close: float) -> Optional[float]:
        """Dernier prix (yfinance) — rejeté s'il s'écarte de plus de 25 % de la
        dernière clôture (cours aberrant) ; repli sur la clôture si indisponible."""
        try:
            import yfinance as yf
            px = float(yf.Ticker(ticker).fast_info.last_price)
        except Exception:
            px = 0.0
        if not px or px <= 0:
            return last_close if last_close > 0 else None
        if last_close > 0 and abs(px / last_close - 1) > _MAX_PRICE_GAP:
            log.warning(f"    [{ticker}] prix {px:.2f} incohérent avec la clôture "
                        f"{last_close:.2f} — ordre écarté")
            return None
        return px

    def _price_matrix(self, tickers: list[str]):
        """Clôtures récentes (barres terminées) pour le contrôle de corrélation."""
        import pandas as pd
        cols = {}
        for t in dict.fromkeys(tickers):
            try:
                df = self.pipeline.fetch_ohlcv(t, period=self.params.history_period)
                if not df.empty:
                    s = df["close"].copy()
                    s.index = pd.DatetimeIndex([d.date() for d in s.index])
                    cols[t] = s
            except Exception:
                continue
        if not cols:
            return None
        return pd.DataFrame(cols).sort_index().tail(_CORR_WINDOW)

    def _report_stale_data(self, now: datetime) -> None:
        """Titres écartés pour cours en retard : log du cycle + alerte 1×/jour."""
        stale = self._stale_this_cycle
        if not stale:
            return
        desc = ", ".join(f"{h['ticker']} ({h['last_bar'] or 'vide'}"
                         + (", cache périmé" if h.get("stale_cache") else "")
                         + (f", {h['missing']} séance(s) manquante(s)" if h.get("missing") else "")
                         + ")" for h in stale)
        log.warning(f"  Cours en retard — titres non tradés : {desc}")
        if self._once("stale-ohlcv", now):
            self._system_alert("⚠️ Données de cours en retard",
                               f"Titres écartés (pas de décision sur des cours anciens) : {desc}")

    # ── Modèles ───────────────────────────────────────────────────────────

    @staticmethod
    def _model_saved_at(ticker: str, model_type: str = "xgb") -> Optional[datetime]:
        """Date d'entraînement d'un modèle sur disque (méta, sinon date du fichier)."""
        meta = MODELS_DIR / f"{ticker}_{model_type}_meta.json"
        try:
            dt = datetime.fromisoformat(json.loads(meta.read_text(encoding="utf-8"))["saved_at"])
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            pass
        path = MODELS_DIR / f"{ticker}_{model_type}.joblib"
        if path.exists():
            return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        return None

    def _get_or_train_model(
        self,
        ticker: str,
        X:      object,
        y:      object,
        modele: str = "xgb",
    ) -> Optional[MLModel]:
        """
        Charge le modèle (`modele` : xgb ou logit) depuis le disque ou l'entraîne
        si nécessaire. L'âge d'un modèle chargé est sa VRAIE date d'entraînement.
        Un modèle entraîné sur d'autres colonnes (ex. features relatives activées
        depuis) ne fait jamais planter le bot : il est ré-entraîné sur-le-champ,
        avec une alerte ; si l'entraînement échoue, le titre est ignoré.
        """
        now = datetime.now(timezone.utc)
        retrain_delta = timedelta(hours=self.params.retrain_interval_h)
        cle = ticker if modele == "xgb" else f"{ticker}#{modele}"

        if cle not in self.models:
            try:
                m = MLModel.load(ticker, modele)
                if list(m.feature_names_in or []) == list(X.columns):
                    self.models[cle] = m
                    self.last_train[cle] = self._model_saved_at(ticker, modele) \
                        or datetime.min.replace(tzinfo=timezone.utc)
                    log.debug(f"    [{ticker}] Modèle {modele} chargé depuis le disque")
                else:
                    log.warning(f"    [{ticker}] Modèle {modele} entraîné sur d'autres features "
                                f"({len(m.feature_names_in or [])} colonnes, {len(X.columns)} attendues) "
                                f"— ré-entraînement")
                    if self._once("modeles-incompatibles", now):
                        self._system_alert("🔁 Modèles incompatibles",
                                           "Des modèles enregistrés ne correspondent plus aux features "
                                           "de la config (features relatives ?) : ré-entraînement "
                                           "automatique au fil du cycle.")
            except FileNotFoundError:
                pass   # sera entraîné ci-dessous
            except Exception as e:
                log.warning(f"    [{ticker}] Modèle {modele} illisible ({e}) — ré-entraînement")

        last = self.last_train.get(cle, datetime.min.replace(tzinfo=timezone.utc))
        if self._heure_entrainement is not None:
            # Entraînement de nuit : en séance, on n'entraîne QUE le modèle absent
            # ou incompatible ; un modèle simplement âgé attend la fenêtre de nuit
            needs_train = cle not in self.models
            if not needs_train and (now - last) >= retrain_delta + timedelta(hours=24) \
                    and self._once(f"modele-age-{cle}", now):
                log.warning(f"    [{ticker}] modèle {modele} de {(now - last).total_seconds() / 3600:.0f} h "
                            f"— entraînement de nuit manqué ?")
        else:
            needs_train = cle not in self.models or (now - last) >= retrain_delta

        if needs_train:
            log.info(f"    [{ticker}] Entraînement du modèle {modele}...")
            try:
                model = MLModel(model_type=modele)
                model.train(X, y)
                model.save(ticker)
                self.models[cle]     = model
                self.last_train[cle] = now
                log.info(f"    [{ticker}] Modèle {modele} entraîné et sauvegardé")
            except Exception as e:
                log.warning(f"    [{ticker}] Échec entraînement {modele} : {e}")
                return self.models.get(cle)

        return self.models.get(cle)

    def _retrain_all(self, universes: dict[str, list[str]],
                     age_min_h: Optional[float] = None) -> int:
        """Ré-entraîne les modèles des univers configurés (tous, ou seulement
        ceux de plus de `age_min_h` heures). Renvoie le nombre entraîné."""
        p = self.params
        now = datetime.now(timezone.utc)
        macro = self._fetch_macro_safe(now)
        self._preparer_contextes(universes)
        n = 0
        for pocket, tickers in universes.items():
            for ticker in tickers:
                if not self._running and age_min_h is not None:
                    log.info("  Entraînement interrompu (arrêt demandé)")
                    return n
                a_faire = []
                for modele in self._modeles():
                    if age_min_h is not None:
                        saved = self._model_saved_at(ticker, modele)
                        if saved and (now - saved).total_seconds() < age_min_h * 3600:
                            continue
                    a_faire.append(modele)
                if not a_faire:
                    continue
                battement.battre(f"entraînement {ticker}")
                try:
                    log.info(f"  Entraînement [{ticker}] ({', '.join(a_faire)})...")
                    df = self.pipeline.fetch_ohlcv(ticker, period=p.history_period)
                    if df.empty or len(df) < 200:
                        continue
                    X, y = self.fe.build_feature_matrix(df, macro, forward_days=p.forward_days,
                                                        threshold=p.target_threshold, ticker=ticker,
                                                        contexte=(self._contextes or {}).get(ticker))
                    if X.empty:
                        continue
                    for modele in a_faire:
                        model = MLModel(model_type=modele)
                        model.train(X, y)
                        model.save(ticker)
                        cle = ticker if modele == "xgb" else f"{ticker}#{modele}"
                        self.models[cle] = model
                        self.last_train[cle] = datetime.now(timezone.utc)
                        n += 1
                except Exception as e:
                    log.warning(f"  [{ticker}] Erreur entraînement : {e}")
        return n

    _FICHIER_ENTRAINEMENT = "dernier_entrainement.txt"

    def _entrainement_nocturne(self, universes: dict[str, list[str]], now: datetime) -> None:
        """Entraînement de nuit à heure fixe (ENTRAINEMENT_HEURE, heure de Paris,
        fenêtre de 3 h), une fois par jour, mémorisé sur disque (un redémarrage
        ne ré-entraîne pas deux fois). Même fréquence que l'ancien entraînement
        « au fil des cycles » (strategy.retrain_interval_h), mais hors séance."""
        if self._heure_entrainement is None:
            return
        jour = planning.fenetre_entrainement(now, self._heure_entrainement)
        if jour is None:
            return
        marque = chemins.DONNEES / self._FICHIER_ENTRAINEMENT
        try:
            if marque.read_text(encoding="utf-8").strip() == jour:
                return
        except OSError:
            pass
        age_min = max(float(self.params.retrain_interval_h) - 6, 1.0)
        log.info(f"Entraînement de nuit du {jour} — modèles de plus de {age_min:.0f} h")
        t0 = time.monotonic()
        n = self._retrain_all(universes, age_min_h=age_min)
        if not self._running:
            return
        marque.parent.mkdir(parents=True, exist_ok=True)
        marque.write_text(jour, encoding="utf-8")
        log.info(f"Entraînement de nuit terminé : {n} modèle(s) en {time.monotonic() - t0:.0f} s")
        self._log_empreinte_modeles()

    # ── Compte broker ─────────────────────────────────────────────────────

    @staticmethod
    def _normalize_positions(positions: list[dict], broker: str) -> list[dict]:
        """
        Normalise les positions des deux brokers vers un schéma commun :
        {symbol, qty, avg_entry_price, current_price, market_value, unrealized_pl, broker}.

        IBKR ne fournit ni current_price ni la market_value courante (seulement la
        valeur d'entrée) → on récupère le prix courant via yfinance et on recalcule.
        Sans ça, les positions IBKR échappent au contrôle des stops du bot.
        """
        import yfinance as yf
        out = []
        for p in positions:
            symbol = p.get("symbol", "")
            if not symbol:
                continue
            qty       = float(p.get("qty", 0) or 0)
            avg_entry = float(p.get("avg_entry_price", 0) or 0)
            current   = float(p.get("current_price", 0) or 0)
            if current <= 0:   # IBKR : prix courant absent → fetch
                try:
                    current = float(yf.Ticker(symbol).fast_info.last_price)
                except Exception:
                    current = avg_entry
            out.append({
                "symbol":          symbol,
                "qty":             qty,
                "avg_entry_price": avg_entry,
                "current_price":   round(current, 4),
                "market_value":    round(abs(qty) * current, 2),
                "unrealized_pl":   round((current - avg_entry) * qty, 2),
                "broker":          broker,
            })
        return out

    def _get_open_order_tickers(self) -> set:
        """
        Tickers ayant un ordre d'ENTRÉE en attente chez l'un des brokers.
        Évite de re-soumettre un ordre déjà placé tant qu'il n'est pas rempli
        (cas critique EU/IBKR : ordre 'PreSubmitted' → pas encore de position).
        """
        pending = {"presubmitted", "submitted", "pendingsubmit", "pending_new",
                   "accepted", "new", "partially_filled"}
        tickers: set = set()
        try:
            for o in self.engine.alpaca.get_orders(status="open", limit=100):
                s = o.get("symbol")
                if s:
                    tickers.add(s)
        except Exception:
            pass
        if "ibkr" in getattr(self, "_brokers_ok", set()):
            try:
                for o in self.engine.ibkr.get_orders(limit=100):
                    if str(o.get("status", "")).lower() in pending:
                        s = o.get("symbol")
                        if s:
                            tickers.add(s)
            except Exception:
                pass   # IBKR down → on se contente des positions
        return tickers

    def _get_account_state(self) -> tuple[Optional[dict], list[dict]]:
        """
        Retourne (account COMBINÉ, positions normalisées) des deux brokers.
        Le compte combiné agrège le capital Alpaca + IBKR ; capital et cash PAR
        broker sont stockés (self._broker_equity / self._broker_cash) pour un
        sizing correct (ordre US → compte Alpaca, ordre EU → compte IBKR), et
        self._brokers_ok liste les brokers lus avec succès ce cycle.
        """
        try:
            # ── Alpaca ───────────────────────────────────────────────
            alpaca = self.engine.alpaca
            a_acct = alpaca.get_account()
            positions = self._normalize_positions(alpaca.get_positions(), "alpaca")
            a_equity = float(a_acct.get("portfolio_value", a_acct.get("equity", 0)) or 0)
            a_cash   = float(a_acct.get("cash", 0) or 0)
            a_last   = float(a_acct.get("last_equity", a_equity) or a_equity)
            brokers_ok = {"alpaca"}

            # ── IBKR (si connecté) ───────────────────────────────────
            i_equity = i_cash = 0.0
            i_read_ok = False
            try:
                ibkr = self.engine.ibkr
                i_acct = ibkr.get_account()   # dict de tags (NetLiquidation, …)
                i_equity = float(i_acct.get("NetLiquidation", 0) or 0)
                i_cash   = float(i_acct.get("TotalCashValue",
                                 i_acct.get("AvailableFunds", 0)) or 0)
                i_positions = self._normalize_positions(ibkr.get_positions(), "ibkr")
                i_read_ok = i_equity > 0
                if i_read_ok:
                    positions.extend(i_positions)
                    brokers_ok.add("ibkr")
            except Exception:
                pass   # IBKR down → on continue avec Alpaca seul

            # Robustesse du cash IBKR : un hoquet de Gateway pendant la lecture
            # laissait i_cash=0 → budget EU du cycle nul. On garde le dernier
            # cash connu si la lecture échoue OU renvoie 0 alors que le compte a
            # clairement de l'equity.
            if i_read_ok and i_cash > 0:
                self._last_ibkr_cash = i_cash
            elif (i_equity > 0 and i_cash <= 0) or not i_read_ok:
                i_cash = float(getattr(self, "_last_ibkr_cash", 0.0))

            # Même lissage pour l'EQUITY (assiette du tracker : un hoquet de
            # Gateway faisait disparaître ~1 M$ → daily_return/drawdown aberrants).
            if i_read_ok:
                self._last_ibkr_equity = i_equity
            else:
                i_equity = float(getattr(self, "_last_ibkr_equity", 0.0))

            self._broker_cash   = {"alpaca": a_cash, "ibkr": i_cash}
            self._broker_equity = {"alpaca": a_equity, "ibkr": i_equity}
            self._brokers_ok    = brokers_ok

            # Compte combiné : capital total = Alpaca + IBKR. Le détail PAR
            # BROKER est transmis au tracker : le P&L quotidien se calcule
            # broker par broker (un compte qui apparaît/disparaît — Gateway
            # on/off — ne doit jamais compter comme du P&L).
            account = {
                "portfolio_value": round(a_equity + i_equity, 2),
                "equity":          round(a_equity + i_equity, 2),
                "cash":            round(a_cash + i_cash, 2),
                "last_equity":     round(a_last + i_equity, 2),
                "equity_alpaca":   round(a_equity, 2),
                "equity_ibkr":     round(i_equity, 2),
            }
            return account, positions
        except Exception as e:
            log.error(f"Erreur récupération compte : {e}")
            return None, []

    # ── Macro ─────────────────────────────────────────────────────────────

    def _fetch_macro_safe(self, now: Optional[datetime] = None) -> Optional[object]:
        """Features macro « à la bonne date » (VIX/dollar Yahoo, taux FRED avec leur
        délai de publication). Une série en retard est signalée (1×/jour), plus
        jamais recopiée en silence."""
        try:
            macro = self.pipeline.fetch_macro_features(now=now)
        except Exception as e:
            log.warning(f"Données macro non disponibles : {e}")
            return None
        health = macro.attrs.get("health", {}) if macro is not None else {}
        stale = {k: h for k, h in health.items() if h.get("stale")}
        if stale and self._once("macro-stale", now):
            desc = " ; ".join(f"{k} ({h.get('source')}, dernière valeur {h.get('last_obs')}, "
                              f"{h.get('missing')} séance(s) de retard)" for k, h in stale.items())
            self._system_alert("⚠️ Données macro en retard", desc)
        return macro

    # ── Univers ───────────────────────────────────────────────────────────

    def _load_universes(self) -> dict[str, list[str]]:
        """Charge les univers de tickers depuis la config."""
        u = self.cfg.get("universes", {})
        universes = {
            "passive_etf":   u.get("passive_etf", []),
            "active_stocks": u.get("us_stocks", []) + u.get("cac40", []),
            "forex_options": u.get("forex", []),
        }
        total = sum(len(v) for v in universes.values())
        log.info(f"Univers chargés : {total} ticker(s)")
        for pocket, tickers in universes.items():
            log.info(f"  {pocket}: {tickers}")
        return universes

    # ── Rapport quotidien ─────────────────────────────────────────────────

    def _should_send_daily_report(self, now: datetime) -> bool:
        if now.hour != self.DAILY_REPORT_H:
            return False
        if self.last_daily and (now - self.last_daily).total_seconds() < 3600:
            return False
        return True

    def _send_daily_report(
        self,
        snapshot: dict,
        positions: list[dict],
    ) -> None:
        """Génère le rapport HTML quotidien (data/portfolio_report.html).

        L'embed Discord de 23h UTC (= 1h du matin à Paris) est retiré (07/07) :
        il faisait doublon avec le « Résumé de séance » de daily_summary.py
        envoyé après la clôture US, qui couvre déjà marché + portefeuille +
        trades ML + activité watchlist."""
        self.tracker.generate_html_report()
        self.last_daily = datetime.now(timezone.utc)
        log.info("Rapport HTML quotidien généré")

    # ── Satellite ML : flux, réduction au plafond, migration ────────────────

    def _flux(self, poche: str, compte: str, ticker: str, montant: float) -> None:
        """Flux d'une poche (achat +, vente −) pour le P&L du rapport mensuel.
        Avant la première photo des poches, rien : la photo les compte déjà."""
        if self.suivi is None or self.dry_run or not montant:
            return
        try:
            if self.suivi.a_des_flux():
                self.suivi.flux(poche, compte, ticker, montant)
        except Exception as e:
            log.debug(f"flux de poche non noté : {e}")

    def _reduire_au_plafond(self, prices: dict[str, float]) -> None:
        """Toute position ML de plus de seuil_reduction × plafond est ramenée au
        plafond : stop et objectif annulés puis reposés aux MÊMES prix sur la
        quantité restante. Une sortie : jamais bloquée par les limites d'achat."""
        sz = self.sizing
        if not sz.kelly_reel:
            return
        for t, e in self.book.items():
            broker = e.get("broker", "alpaca")
            if broker not in getattr(self, "_brokers_ok", {"alpaca"}):
                continue
            px = float(prices.get(t) or 0)
            equite = float((getattr(self, "_broker_equity", {}) or {}).get(broker, 0))
            vend = strat.quantite_a_vendre(float(e.get("qty") or 0), px, equite, sz)
            if vend <= 0:
                continue
            garde = int(float(e.get("qty") or 0)) - vend
            if not self._market_open(t):
                if self._once(f"reduc-attente-{t}"):
                    log.info(f"  ✂️ {t} : {vend} titre(s) à vendre pour revenir au plafond — "
                             f"à l'ouverture du marché")
                continue
            if self.dry_run:
                if self._once(f"reduc-{t}"):
                    log.info(f"  ✂️ [SIMULATION] {t} ramené au plafond : −{vend}, reste {garde}")
                continue
            try:
                self.engine.reduire_position(dict(e, ticker=t), vend, dry_run=False)
            except Exception as ex:
                log.warning(f"    [{t}] Réduction au plafond impossible : {ex}")
                continue
            if garde >= 1:
                self.book.maj(t, qty=float(garde), qty_commandee=float(garde))
            else:
                self.book.remove(t)
            self._protect_checked[t] = time.monotonic()
            self._flux(PositionsBook.modele_de(e), broker, t, -vend * px)
            msg = (f"{t} ({broker}) : −{vend} titres au marché, reste {garde} (≈ {garde * px:,.0f}) ; "
                   f"plafond {sz.plafond_position:.0%} du compte = {sz.plafond_position * equite:,.0f}. "
                   f"Stop {float(e.get('stop') or 0):.2f} et objectif {float(e.get('take') or 0):.2f} "
                   f"reposés sur {garde} titre(s).")
            log.info("  ✂️ Réduction au plafond — " + msg)
            self._system_alert("✂️ Position ramenée au plafond", msg)

    def _migrer(self, positions: list[dict]) -> None:
        """Migration UNIQUE (revue de novembre 2026), journalisée dans
        /data/noyau.json et idempotente : les positions ML de
        noyau.migration_vers_noyau (GLD, PANX.PA) passent au noyau (stop et
        objectif annulés, retirées du registre) ; les autres positions ML sont
        rattachées à xgb et leur quantité recalée sur le courtier (reste d'un
        remplissage partiel, ex. AVGO 6 → 9)."""
        p = self.noyau_params
        if self.etat_noyau is None or not p.actif:
            return
        faites = self.etat_noyau.migration_faite()
        if faites.get("_terminee"):
            return
        lus = getattr(self, "_brokers_ok", set())
        held = {pp.get("symbol"): pp for pp in positions if pp.get("symbol")}
        registre = dict(self.book.items())
        reste = False
        for t in p.migration_vers_noyau:
            if t in faites:
                continue
            e = registre.get(t)
            if e is None:
                if not self.dry_run:
                    self.etat_noyau.noter_migration(t, {"statut": "absente du registre"})
                continue
            broker = e.get("broker", "alpaca")
            if broker not in lus:
                reste = True
                continue
            if self.dry_run:
                if self._once(f"migr-{t}"):
                    log.info(f"  [SIMULATION] Migration {t} → noyau (stop/objectif annulés, "
                             f"retiré du registre ML)")
                reste = True
                continue
            try:
                courtier = self.engine.route(t)
                courtier._cancel_orders_for(t)
                restants = [o for o in courtier.get_open_orders(t)
                            if str(o.get("side", "")).lower() == "sell"]
            except Exception as ex:
                log.warning(f"  Migration {t} : annulation impossible ({ex}) — nouvel essai au prochain cycle")
                reste = True
                continue
            if restants:
                log.info(f"  Migration {t} : {len(restants)} ordre(s) encore ouvert(s) — "
                         f"vérification au prochain cycle")
                reste = True
                continue
            self.book.remove(t)
            self._protect_checked.pop(t, None)
            px = float((held.get(t) or {}).get("current_price") or e.get("entry_price") or 0)
            valeur = float(e.get("qty") or 0) * px
            self._flux(PositionsBook.modele_de(e), broker, t, -valeur)
            self._flux("noyau", broker, t, valeur)
            self.etat_noyau.noter_migration(t, {"statut": "migrée", "broker": broker,
                                                "qty": e.get("qty"), "stop": e.get("stop"),
                                                "take": e.get("take"), "valeur": round(valeur, 2)})
            msg = (f"{t} ×{float(e.get('qty') or 0):g} ({broker}) : stop et objectif annulés, retiré du "
                   f"registre ML. Compté désormais dans la ligne du noyau, sans stop.")
            log.info("  🔀 Migration vers le noyau — " + msg)
            self._system_alert("🔀 Migration vers le noyau", msg)

        if self.dry_run:
            return
        noyau_syms = noy.univers_global(p)
        for t, e in self.book.items():
            broker = e.get("broker", "alpaca")
            champs = {}
            if not e.get("modele"):
                champs["modele"] = "xgb"
            if not e.get("qty_commandee"):
                if broker not in lus:
                    reste = True
                else:
                    bq = abs(float((held.get(t) or {}).get("qty") or 0))
                    q = float(e.get("qty") or 0)
                    if t not in noyau_syms and bq > q:
                        champs.update(qty=bq)
                        log.warning(f"  Registre : {t} {q:g} → {bq:g} titres (reste d'un remplissage "
                                    f"partiel jamais recalé)")
                    champs["qty_commandee"] = max(bq if t not in noyau_syms else 0.0, q)
            if champs:
                self.book.maj(t, **champs)
        if not reste:
            self.etat_noyau.noter_migration("_terminee", {
                "positions_ml": {t: {"modele": PositionsBook.modele_de(e), "qty": e.get("qty")}
                                 for t, e in self.book.items()}})
            log.info("  Migration terminée : " + ", ".join(
                f"{t} ({PositionsBook.modele_de(e)})" for t, e in self.book.items()))

    # ── Noyau d'allocation ────────────────────────────────────────────────

    def _controle_ibkr_noyau(self) -> dict:
        """Une fois : devise de base du compte IBKR et qualifyContracts de chaque
        ligne UCITS. Contrat non résolu → ligne sautée + alerte, jamais de plantage."""
        if self._noyau_ibkr is not None:
            return self._noyau_ibkr
        p = self.noyau_params
        inv = noy.univers(p, "ibkr")
        try:
            ib = self.engine.ibkr
            devise = ib.devise_base()
            if devise and devise != p.devise_ibkr:
                res = {"ok": False, "exclues": set(),
                       "raison": f"devise de base {devise} ≠ {p.devise_ibkr} (lignes de la table)"}
                self._system_alert("⚠️ Noyau IBKR désactivé",
                                   f"Compte IBKR en {devise}, lignes du noyau en {p.devise_ibkr} : "
                                   f"aucun ordre du noyau sur IBKR (table noyau.lignes.ibkr à revoir).")
            else:
                resultats = ib.verifier_contrats(sorted(inv))
                ko = {t: r for t, r in resultats.items() if r}
                res = {"ok": True, "exclues": {inv[t] for t in ko}, "raison": ""}
                log.info(f"  Noyau IBKR : devise {devise}, {len(resultats) - len(ko)}/{len(resultats)} "
                         f"contrats résolus" + (f" — sautés : {', '.join(ko)}" if ko else ""))
                if ko:
                    self._system_alert("⚠️ Contrats IBKR non résolus",
                                       f"{', '.join(f'{t} ({r})' for t, r in ko.items())} : ligne(s) "
                                       f"du noyau sautée(s) sur IBKR. Le reste continue.")
        except Exception as e:
            log.warning(f"  Noyau IBKR : contrôle impossible ({e}) — nouvel essai au prochain cycle")
            return {"ok": False, "exclues": set(), "raison": str(e)}
        self._noyau_ibkr = res
        return res

    def _preparer_noms_ibkr(self) -> None:
        """IBKR rend ses positions sans place de cotation : SXR8.DE revient « SXR8 »,
        SXRS.DE « SXRS.PA ». Le bon nom vient des contrats résolus par
        _controle_ibkr_noyau, qui ne tournait qu'APRÈS la lecture des positions :
        au premier cycle suivant un démarrage, les lignes du noyau étaient donc
        « inconnues » (fausse alerte du 12/11/2026) et, un jour de tranche, comptées
        pour zéro — donc rachetées. On résout les contrats avant de lire."""
        if not self.noyau_params.actif or not self.TRADE_IBKR or self._noyau_ibkr is not None:
            return
        ib = getattr(self.engine, "_ibkr", None)
        try:
            if ib is not None and ib.is_connected():
                self._controle_ibkr_noyau()
        except Exception as e:
            log.debug(f"  Noms IBKR du noyau non préparés : {e}")

    def _prix_noyau(self, sym: str) -> Optional[float]:
        try:
            import yfinance as yf
            px = float(yf.Ticker(sym).fast_info.last_price)
            if px > 0:
                return px
        except Exception:
            pass
        return self._last_close(sym)

    def _etat_noyau_compte(self, compte: str, positions: list[dict]) -> Optional[noy.EtatCompte]:
        p = self.noyau_params
        equite = float((getattr(self, "_broker_equity", {}) or {}).get(compte, 0))
        cash = float((getattr(self, "_broker_cash", {}) or {}).get(compte, 0))
        if equite <= 0:
            return None
        prix_pos = {pp["symbol"]: float(pp.get("current_price") or 0) for pp in positions
                    if pp.get("broker") == compte and pp.get("symbol")}
        prix_supp = {}
        for s in noy.univers(p, compte):
            if not prix_pos.get(s):
                px = self._prix_noyau(s)
                if px:
                    prix_supp[s] = px
        investi_ml = sum(float(e.get("qty") or 0) * float(prix_pos.get(t) or e.get("entry_price") or 0)
                         for t, e in self.book.items() if e.get("broker", "alpaca") == compte)
        if compte == "alpaca":
            fractionnaire = all(self.engine.alpaca.est_fractionnable(s) for s in noy.univers(p, compte))
            exclues = set()
        else:
            fractionnaire = False
            exclues = set(self._controle_ibkr_noyau().get("exclues") or set())
        return noy.etat_compte(p, compte, valeur_nette=equite, cash=cash, positions=positions,
                               prix_supp=prix_supp, fractionnaire=fractionnaire, exclues=exclues,
                               reserve=noy.reserve_cash(p, equite, investi_ml))

    def _cycle_noyau(self, now: datetime, positions: list[dict]) -> None:
        """Tranches de montée en charge, rééquilibrage mensuel ou de régime, compte
        par compte, pendant la séance du marché concerné. Chaque ligne envoyée est
        notée aussitôt dans /data/noyau.json : jamais renvoyée après un redémarrage."""
        if not self.noyau_params.actif or self.etat_noyau is None:
            return
        jour = now.astimezone(PARIS).date()
        for compte in noy.COMPTES:
            try:
                self._noyau_compte(compte, now, jour, positions)
            except Exception as e:
                log.warning(f"  Noyau {compte} : erreur ({e})", exc_info=True)

    _ESSAIS_MAX = 3

    def _noyau_compte(self, compte: str, now: datetime, jour, positions: list[dict]) -> None:
        p = self.noyau_params
        if compte not in getattr(self, "_brokers_ok", set()):
            return
        if compte == "ibkr" and (not self.TRADE_IBKR or not self._controle_ibkr_noyau().get("ok")):
            return
        action, info = noy.action_du_jour(p, self.etat_noyau.compte(compte), jour)
        if action == "rien":
            return
        if not self._market_open(noy.symbole(p, compte, "SPY")):
            return
        e = self._etat_noyau_compte(compte, positions)
        if e is None:
            return
        regime = self._regime_noyau
        ordres = noy.planifier(p, action, info, e, regime)
        cle = self.etat_noyau.cle_operation(action, info)
        libelle = {"tranche": f"tranche {info.get('k')}/{len(p.tranches)}",
                   "mensuel": f"rééquilibrage mensuel {info.get('mois')}",
                   "regime": f"rééquilibrage du régime {regime}",
                   "defensif": f"mouvements défensifs du régime {regime}"}.get(action, action)
        if self.dry_run:
            if self._once(f"noyau-{compte}-{cle}", now):
                log.info(f"  🧱 [SIMULATION] Noyau {compte} — {libelle} : "
                         + (" | ".join(o.texte() for o in ordres) or "aucun ordre"))
            return
        essais = self.__dict__.setdefault("_essais_noyau", {})
        expo = self.__dict__.setdefault("_expo", {})
        equite = float(self._broker_equity.get(compte, 0))
        envoyes, refus, incomplet = [], [], False
        for o in ordres:
            if self.etat_noyau.statut_ligne(compte, cle, o.ligne):
                continue                                  # déjà traitée (redémarrage)
            battement.battre(f"noyau {compte} {o.symbole}")
            if o.sens == "buy" and self.garde_fous is not None:
                r = self.garde_fous.verifier_entree(now, o.montant, equite, expo.get(compte, 0.0),
                                                    noyau=True)
                if r:
                    refus.append(f"{o.symbole} : {r}")
                    self.etat_noyau.noter_ligne(compte, cle, o.ligne, f"refusé : {r}")
                    continue
            try:
                res = self.engine.ordre_simple(o.symbole, o.sens, quantite=o.quantite,
                                               notionnel=o.notionnel)
            except Exception as ex:
                k = (compte, cle, o.ligne)
                essais[k] = essais.get(k, 0) + 1
                if essais[k] >= self._ESSAIS_MAX:
                    refus.append(f"{o.symbole} : échec ({ex})")
                    self.etat_noyau.noter_ligne(compte, cle, o.ligne, f"échec : {type(ex).__name__}")
                else:
                    incomplet = True
                    log.warning(f"  Noyau {compte} {o.symbole} : échec ({ex}) — nouvel essai au prochain cycle")
                continue
            statut = str(res.get("status", ""))
            if statut == "refuse_arret":
                log.info("  Noyau : interrupteur d'arrêt activé entre-temps — reste reporté")
                return
            if statut == "rejected":
                refus.append(f"{o.symbole} : {res.get('error', 'rejeté')}")
                self.etat_noyau.noter_ligne(compte, cle, o.ligne, "rejeté")
                continue
            self.etat_noyau.noter_ligne(compte, cle, o.ligne, "envoyé")
            envoyes.append(o)
            if o.sens == "buy":
                if self.garde_fous is not None:
                    self.garde_fous.noter_achat(now)
                expo[compte] = expo.get(compte, 0.0) + o.montant
            else:
                expo[compte] = expo.get(compte, 0.0) - o.montant
            self._flux("noyau", compte, o.symbole, o.montant if o.sens == "buy" else -o.montant)
            try:
                from trading_engine import log_trade
                log_trade(o.symbole, o.sens, o.montant, score=0, order=res,
                          ia_reason=f"Noyau ({libelle})")
            except Exception:
                log.debug("trade_log non mis à jour", exc_info=True)
        if incomplet:
            return
        self.etat_noyau.terminer(compte, action, info, jour)
        dev = noy.DEVISES.get(compte, "")
        log.info(f"  🧱 Noyau {compte} — {libelle} : {len(envoyes)} ordre(s), {len(refus)} refus")
        if envoyes or refus:
            texte = "\n".join(["• " + o.texte() for o in envoyes] or ["aucun ordre envoyé"])
            if refus:
                texte += "\nRefusés / sautés :\n" + "\n".join(f"• {r}" for r in refus)
            total = sum(o.montant for o in envoyes if o.sens == "buy")
            self.alerts.notifier(f"🧱 Noyau {compte.upper()} — {libelle}",
                                 texte + f"\nAchats : {total:,.0f} {dev}".replace(",", " "),
                                 categorie="ORDRE", couleur="info", toujours=True)

    def _regime_macro(self, macro, now: datetime, positions: list[dict]) -> None:
        """Régime macro du noyau (Brent, VIX, 10 ans US) ; à chaque changement,
        message Telegram avec la cause et les ordres prévus."""
        if not self.noyau_params.actif or self.etat_noyau is None:
            return
        try:
            hist = regime_macro.historique_quotidien(macro)
            ok = (chemins.DONNEES / "desescalade_ok").exists()
            dec = regime_macro.evaluer(self._regime_noyau, hist, ok,
                                       regime_macro.SeuilsRegime.from_config(self.cfg))
        except Exception as e:
            log.warning(f"  Régime macro non évalué : {e}")
            return
        self._dernier_regime_macro = dec.valeurs
        if not dec.change:
            return
        avant, self._regime_noyau = self._regime_noyau, dec.etat
        if not self.dry_run:
            self.etat_noyau.changer_regime(dec.etat, dec.cause, now)
        v = dec.valeurs
        lignes = [f"{dec.cause}.",
                  f"Dernières valeurs ({v.get('date')}) : Brent {v.get('brent')}, VIX {v.get('vix')}, "
                  f"10 ans {v.get('taux_10a')} %.",
                  "Cibles : " + ", ".join(f"{k} {w:.0%}" for k, w in
                                          noy.cibles(self.noyau_params, dec.etat).items())]
        if dec.etat == "escalade":
            lignes.append("Aucune nouvelle entrée ML ; les positions ouvertes gardent leurs stops.")
        lignes.append("Ordres prévus à la prochaine séance de chaque marché :")
        for compte in noy.COMPTES:
            try:
                e = self._etat_noyau_compte(compte, positions) \
                    if compte in getattr(self, "_brokers_ok", set()) else None
                if e is None:
                    lignes.append(f"  {compte} : compte non lu")
                    continue
                act, info = noy.action_du_jour(self.noyau_params, self.etat_noyau.compte(compte),
                                               now.astimezone(PARIS).date())
                if act not in ("regime", "defensif"):
                    act = "defensif"
                ordres = noy.planifier(self.noyau_params, act, info, e, dec.etat)
                lignes += [f"  {o.texte()}" for o in ordres] or [f"  {compte} : aucun ordre"]
            except Exception as ex:
                lignes.append(f"  {compte} : aperçu impossible ({ex})")
        texte = "\n".join(lignes)
        log.warning(f"🧭 Régime macro : {avant} → {dec.etat} — {dec.cause}")
        self.alerts.notifier(f"🧭 Régime macro : {avant} → {dec.etat}", texte,
                             categorie="MARCHE",
                             couleur="critical" if dec.etat == "escalade" else "warning",
                             toujours=True)

    # ── Suivi des poches, journal des signaux, rapport mensuel ───────────

    def _valeurs_poches(self, positions: list[dict]) -> dict:
        p = self.noyau_params
        out = {q: {c: 0.0 for c in noy.COMPTES} for q in ("noyau", "xgb", "logit")}
        livre = dict(self.book.items())
        for pp in positions:
            c, s = pp.get("broker"), pp.get("symbol")
            if c not in noy.COMPTES or not s:
                continue
            mv = float(pp.get("market_value") or 0)
            if s in livre:
                m = PositionsBook.modele_de(livre[s])
                if m in out:
                    out[m][c] += min(mv, float(livre[s].get("qty") or 0) * float(pp.get("current_price") or 0))
            elif s in noy.univers(p, c):
                out["noyau"][c] += mv
        return {q: {c: round(v, 2) for c, v in d.items()} for q, d in out.items()}

    def _suivi_poches(self, positions: list[dict], now: datetime) -> None:
        if self.suivi is None or not self.noyau_params.actif:
            return
        try:
            valeurs = self._valeurs_poches(positions)
            eq = dict(getattr(self, "_broker_equity", {}) or {})
            cash = dict(getattr(self, "_broker_cash", {}) or {})
            if not self.dry_run:
                self.suivi.initialiser(valeurs)
            pnl = self.suivi.pnl(valeurs)
            lignes = {}
            for c in noy.COMPTES:
                nav = float(eq.get(c) or 0)
                if nav <= 0:
                    continue
                vals = {pp["symbol"]: float(pp.get("market_value") or 0) for pp in positions
                        if pp.get("broker") == c and pp.get("symbol")}
                lignes[c] = {l: {"symbole": noy.symbole(self.noyau_params, c, l),
                                 "poids": vals.get(noy.symbole(self.noyau_params, c, l), 0.0) / nav,
                                 "cible": w}
                             for l, w in noy.cibles(self.noyau_params, self._regime_noyau).items()}
            self.suivi.ecrire_etat({
                "ts": now.isoformat(timespec="seconds"), "regime": self._regime_noyau,
                "comptes": {c: {"valeur_nette": eq.get(c, 0.0), "cash": cash.get(c, 0.0)}
                            for c in noy.COMPTES},
                "valeurs": valeurs, "pnl": pnl, "noyau_lignes": lignes})
            self._murir_journal(now)
            mois = now.astimezone(PARIS).strftime("%Y-%m")
            if not self.dry_run and self.suivi.noter_repere(mois, pnl):
                precedent = mois_ecoule(now.astimezone(PARIS).date())
                if precedent in self.suivi.reperes():
                    self._envoyer_rapport(precedent, ecoule=True)
        except Exception as e:
            log.warning(f"  Suivi des poches : {e}")

    def _murir_journal(self, now: datetime) -> None:
        """Une fois par jour : rendement à 5 séances et excès des signaux mûrs."""
        if self.journal is None or not self._once("murir-journal", now):
            return
        u = self.cfg.get("universes") or {}
        groupes = {t: g for g in ("us_stocks", "cac40") for t in (u.get(g) or [])}
        closes = {}
        for t in groupes:
            try:
                df = self.pipeline.fetch_ohlcv(t, period=self.params.history_period)
                if df is not None and not df.empty:
                    closes[t] = df["close"]
            except Exception:
                continue
        n = self.journal.murir(closes, groupes, horizon=self.params.forward_days)
        if n:
            log.info(f"  Journal des signaux : {n} ligne(s) arrivée(s) à maturité")

    def _texte_rapport(self, mois: str, ecoule: bool) -> str:
        etat = self.suivi.lire_etat() if self.suivi is not None else {}
        if not etat:
            return "Pas encore de données de poches (attendre la fin d'un cycle)."
        j = JournalSignaux()                  # instance fraîche : lecture seule, fil Telegram
        stats = [j.stats(m, seuil_cible=self.params.target_threshold) for m in ("xgb", "logit")]
        return texte_rapport(etat, self.suivi.reperes(), stats, mois=mois, ecoule=ecoule)

    def _envoyer_rapport(self, mois: str, ecoule: bool) -> None:
        try:
            self.alerts.notifier("📅 Rapport mensuel", self._texte_rapport(mois, ecoule),
                                 categorie="RESUME", couleur="info", toujours=True)
        except Exception as e:
            log.warning(f"  Rapport mensuel non envoyé : {e}")

    def _commande_rapport(self) -> str:
        """/rapport (fil Telegram) : lecture des fichiers uniquement, aucun appel courtier."""
        return self._texte_rapport(datetime.now(PARIS).strftime("%Y-%m"), ecoule=False)

    def _preparer_contextes(self, universes: dict[str, list[str]]) -> None:
        """Features relatives (si strategy.features.relatives) : indice de
        référence et rang de chaque titre dans son univers, pour ce cycle."""
        if not getattr(self.fe, "relatives", False):
            self._contextes = None
            return
        u = self.cfg.get("universes") or {}
        ctx = {}
        for g in ("us_stocks", "cac40"):
            tickers = list(u.get(g) or [])
            if not tickers:
                continue
            closes = {}
            for t in tickers:
                try:
                    df = self.pipeline.fetch_ohlcv(t, period=self.params.history_period)
                    if df is not None and not df.empty:
                        closes[t] = df["close"]
                except Exception:
                    continue
            try:
                ind = self.pipeline.fetch_ohlcv(indice_de_reference(tickers[0]),
                                                period=self.params.history_period)["close"]
            except Exception:
                ind = None
            for t in tickers:
                ctx[t] = contexte_relatif(t, ind, closes, self.fe.rang_horizon)
        self._contextes = ctx

    # ── Régime de marché & DCA passif ──────────────────────────────────────

    def _notify_regime_change(self, prev: str, regime: dict) -> None:
        """Alerte Discord+dashboard quand le régime VIX change (stress↔normal…)."""
        try:
            couleurs = {"normal": "info", "stress": "warning", "crise": "critical"}
            self.alerts.notifier(
                f"📊 Régime marché : {prev.upper()} → {regime['regime'].upper()}",
                (f"VIX {regime['vix']}. "
                 + ("Aucune nouvelle entrée (stops gérés)." if not regime["allow_new"]
                    else f"Seuil prob +{regime['prob_bonus']:.0%}, tailles ×{regime['size_mult']}."
                    if regime["prob_bonus"] else "Comportement standard rétabli.")),
                categorie="MARCHE", couleur=couleurs.get(regime["regime"], "warning"),
            )
        except Exception as e:
            log.debug(f"Alerte régime non envoyée : {e}")

    _DCA_STAMP = chemins.DONNEES / "last_dca.txt"

    def _maybe_dca(self, snapshot: dict) -> None:
        """
        DCA automatique vers la poche passive_etf (cible 50%) : le bot n'achète
        que sur signaux ML et SPY/QQQ passent rarement le seuil → le cash dort.
        On comble par tranches de tranche_pct (2%) du cash Alpaca, RÉPARTIES sur
        plusieurs ETF (SPY/QQQ/VT), espacées de min_days_between jours, demi-tranche
        en stress, rien en crise.
        """
        cfg = (self.cfg.get("dca") or {})
        if not cfg.get("enabled", False):
            return
        regime = getattr(self, "_regime", None) or {"regime": "normal", "allow_new": True}
        if not regime.get("allow_new", True):
            return                                   # crise → pas d'accumulation

        # Espacement : au moins min_days_between jours depuis la dernière tranche
        # (persistant à travers les redémarrages via data/last_dca.txt)
        today = datetime.now(timezone.utc).date()
        min_days = int(cfg.get("min_days_between", 3))
        try:
            if self._DCA_STAMP.exists():
                last = datetime.fromisoformat(self._DCA_STAMP.read_text().strip()).date()
                if (today - last).days < min_days:
                    return
        except Exception:
            pass

        # Dérive de la poche passive vs cible
        target = float(self.cfg.get("portfolio", {}).get("pockets", {})
                       .get("passive_etf", {}).get("weight", 0.50))
        total = float(snapshot.get("portfolio_value", 0) or 0)
        if total <= 0:
            return
        pockets = snapshot.get("pockets") or {}
        pv = pockets.get("passive_etf", {})
        passive_val = float(pv.get("market_value", pv) if isinstance(pv, dict) else pv or 0)
        drift = target - (passive_val / total)
        if drift < float(cfg.get("drift_min", 0.20)):
            return                                   # poche proche de la cible

        # Marché US ouvert requis (prix fiable, exécution immédiate)
        try:
            from trading_engine import is_market_open
            if not is_market_open():
                log.debug("  DCA : marché US fermé — reporté")
                return
        except Exception:
            return

        # Tranche : % du cash Alpaca, réduite en stress
        alpaca_cash = float(getattr(self, "_broker_cash", {}).get("alpaca", 0))
        tranche = alpaca_cash * float(cfg.get("tranche_pct", 0.02))
        if regime["regime"] == "stress":
            tranche *= float(cfg.get("stress_factor", 0.5))
        if tranche < 50:                              # trop petit pour valoir un ordre
            return

        # Répartition sur plusieurs ETF (diversifie l'accumulation passive)
        weights = _dca_etf_weights(cfg)
        legs = [(sym, round(tranche * w, 2)) for sym, w in weights.items()
                if tranche * w >= 1.0]               # Alpaca : notionnel ≥ $1
        if not legs:
            return

        legs_str = ", ".join(f"{s} ${a:,.0f}" for s, a in legs)
        log.info(f"  DCA passif : {legs_str} "
                 f"(poche {passive_val/total:.1%} vs cible {target:.0%}, régime {regime['regime']})")
        if self.dry_run:
            log.info("  DCA : [DRY-RUN] ordres non envoyés")
            return

        from trading_engine import log_trade, place_simple_order
        placed = []
        now = datetime.now(timezone.utc)
        expo = getattr(self, "_expo", {})
        equite = float(getattr(self, "_broker_equity", {}).get("alpaca", 0))
        gf = getattr(self, "garde_fous", None)
        for sym, amount in legs:
            if gf is not None:
                refus = gf.verifier_entree(now, amount, equite, expo.get("alpaca", 0.0))
                if refus:
                    log.warning(f"  DCA : {sym} non acheté — garde-fou : {refus}")
                    continue
            try:
                result = place_simple_order(sym, "buy", amount)
                placed.append((sym, amount))
                if gf is not None:
                    gf.noter_achat(now)
                expo["alpaca"] = expo.get("alpaca", 0.0) + amount
                log.info(f"  DCA : {sym} ${amount:,.0f} envoyé (id {result.get('id', '?')})")
                try:
                    log_trade(sym, "buy", amount, score=0, order=result, ia_reason="DCA passif")
                except Exception:
                    log.debug("trade_log DCA non mis à jour", exc_info=True)
            except Exception as e:
                log.warning(f"  DCA : échec ordre {sym} : {e}")

        if not placed:
            return                                    # rien n'est passé → pas de tampon
        # Tampon quotidien posé seulement si au moins une jambe a réussi
        self._DCA_STAMP.parent.mkdir(exist_ok=True)
        self._DCA_STAMP.write_text(today.isoformat())
        try:
            total_placed = sum(a for _, a in placed)
            self.alerts.notifier(
                f"🧺 DCA passif : ${total_placed:,.0f} réparti",
                (f"{', '.join(f'{s} ${a:,.0f}' for s, a in placed)}. "
                 f"Poche passive {passive_val/total:.1%} → cible {target:.0%}, "
                 f"régime {regime['regime']}, 1 tranche / {min_days} j."),
                categorie="ORDRE", couleur="info",
            )
        except Exception:
            pass


# ── Helpers DCA ────────────────────────────────────────────────────────────────

def _dca_etf_weights(cfg: dict) -> dict[str, float]:
    """Répartition normalisée de la tranche DCA (rétro-compat `etf:` simple)."""
    etfs = cfg.get("etfs")
    if not etfs:
        return {cfg.get("etf", "SPY"): 1.0}
    total = sum(float(w) for w in etfs.values()) or 1.0
    return {sym: float(w) / total for sym, w in etfs.items()}


# ── Garde mono-instance (empêche 2 bots = ordres en double) ────────────────────
# Verrou par SOCKET localhost (single_instance.py) : l'OS garantit l'exclusivité
# et libère le verrou à la mort du process, même après un kill forcé.
# (l'ancien fichier PID était fail-open : un lock périmé/illisible était VOLÉ
#  → 2 ml_bot ont tourné en même temps le 10/06. Plus possible avec la socket.)

_instance_lock = None   # socket gardée vivante tant que le process tourne


def _acquire_single_instance() -> bool:
    """
    Garantit qu'UN SEUL ml_bot tourne (sinon ordres en double).
    Retourne False si une autre instance vivante est détectée.
    """
    global _instance_lock
    from single_instance import acquire
    _instance_lock = acquire("ml_bot")
    if _instance_lock is None:
        log.error(
            "Une autre instance ml_bot tourne déjà — "
            "cette instance s'arrête pour éviter les ordres en double."
        )
        return False
    return True


def _release_single_instance() -> None:
    global _instance_lock
    try:
        if _instance_lock is not None:
            _instance_lock.close()
            _instance_lock = None
    except Exception:
        pass


# ── Chien de garde ─────────────────────────────────────────────────────────────

def _chien_de_garde(seuil_s: float, verif_s: float = 60.0, sortie=os._exit) -> threading.Thread:
    """Si la boucle principale ne bat plus depuis `seuil_s` secondes (appel réseau
    bloqué sans délai, blocage d'une bibliothèque…), le processus s'arrête net :
    Docker le relance (restart: unless-stopped). Un healthcheck « unhealthy »
    seul ne relance rien."""
    def _veiller() -> None:
        while True:
            time.sleep(verif_s)
            age = battement.age_secondes()
            if age is not None and age > seuil_s:
                log.critical(f"Chien de garde : boucle principale figée depuis {age:.0f} s "
                             f"— arrêt du processus pour relance par Docker")
                for h in logging.getLogger().handlers:
                    try:
                        h.flush()
                    except Exception:
                        pass
                sortie(3)
                return
    t = threading.Thread(target=_veiller, name="chien-de-garde", daemon=True)
    t.start()
    return t


# ── CLI ────────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="ML Trading Bot — Orchestre les signaux, exécutions et rapports"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulation : signaux calculés mais aucun ordre réel envoyé",
    )
    parser.add_argument(
        "--retrain",
        action="store_true",
        help="Force le ré-entraînement de tous les modèles au démarrage",
    )
    parser.add_argument(
        "--config",
        default="config/config.yaml",
        help="Chemin vers le fichier de configuration YAML",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Niveau de log (défaut: INFO)",
    )
    args = parser.parse_args()

    _setup_logging(args.log_level)

    # Réglages d'exécution : refus net de démarrer si incohérents (live non
    # confirmé, ALPACA_MODE contradictoire, heure d'entraînement illisible…)
    try:
        mode = reglages.mode_trading()
        cx = reglages.connexion_ib()
        planning.heure_entrainement(os.getenv("ENTRAINEMENT_HEURE", ""))
        limites = Limites.depuis_env()
        chien_s = float(os.getenv("CHIEN_DE_GARDE_S", "") or 1800)
    except (reglages.ReglageInvalide, ValueError) as e:
        log.critical(f"Démarrage refusé : {e}")
        sys.exit(2)
    os.environ.setdefault("ALPACA_MODE", mode)      # Alpaca suit MODE_TRADING
    log.info(f"Mode {mode.upper()} | IBKR {cx.host}:{cx.port} (clientId {cx.client_id}) | "
             f"données {chemins.DONNEES} | modèles {chemins.MODELES} | journaux d'ordres {chemins.JOURNAUX}")
    log.info(f"Limites dures : {limites.resume()}")
    log.info(f"Version : {_version()}")
    # SIMULATION=oui (1er déploiement) : tout est calculé, AUCUN ordre envoyé
    dry_run = args.dry_run or reglages.oui(os.getenv("SIMULATION"))
    if dry_run:
        log.warning("SIMULATION : aucun ordre ne sera envoyé (--dry-run ou SIMULATION=oui)")

    # Garde mono-instance : refuse de démarrer si un autre ml_bot tourne déjà
    if not _acquire_single_instance():
        sys.exit(1)

    try:
        bot = MLBot(
            config_path=args.config,
            dry_run=dry_run,
            force_retrain=args.retrain,
        )
        battement.battre("démarrage")            # le chien de garde part d'un battement frais
        if chien_s > 0:
            _chien_de_garde(chien_s)

        # docker stop envoie SIGTERM : on termine le tour en cours puis on sort
        def _sur_signal(signum, _frame):
            log.info(f"Signal {signal.Signals(signum).name} reçu — arrêt en fin de tour")
            bot.stop()
        signal.signal(signal.SIGTERM, _sur_signal)

        bot.start()
    finally:
        _release_single_instance()


if __name__ == "__main__":
    main()
