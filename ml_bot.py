"""
ml_bot.py — Orchestrateur principal du bot ML
===============================================
Point d'entrée autonome qui :
  1. Charge la configuration YAML
  2. Initialise tous les modules ML
  3. Tourne en boucle continue :
       - Fetch données OHLCV + macro
       - Calcule les features
       - Charge (ou entraîne) les modèles
       - Génère les signaux
       - Passe par le risk manager
       - Exécute via l'execution engine
       - Met à jour le portfolio tracker
       - Envoie les alertes Discord
  4. Rapport quotidien à 23h UTC

Lancer avec :
    python ml_bot.py
    python ml_bot.py --dry-run      # simulation sans ordres réels
    python ml_bot.py --retrain      # force le ré-entraînement au démarrage
"""

from __future__ import annotations

import argparse
import logging
import sys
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

from ml.data_pipeline      import DataPipeline
from ml.feature_engineering import FeatureEngineer
from ml.ml_model           import MLModel
from ml.risk_manager       import RiskManager, RiskState
from ml.execution_engine   import ExecutionEngine, IBKRBroker
from ml.portfolio_tracker  import PortfolioTracker
from ml.alert_system       import MLAlertSystem

# Statuts retournés par execution_engine considérés comme un succès
# (dry-run → "simulated" ; live Alpaca → "submitted"/"accepted"/"new"/"filled")
_OK_STATUSES = {
    "executed", "simulated", "submitted", "accepted",
    "new", "filled", "pending_new", "partially_filled",
}


# ── Logging ────────────────────────────────────────────────────────────────────

def _setup_logging(level: str = "INFO") -> None:
    fmt = "%(asctime)s  %(levelname)-8s  %(name)s — %(message)s"
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format=fmt,
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(ROOT / "logs" / "ml_bot.log", encoding="utf-8"),
        ],
    )
    # Réduire le bruit : ib_insync dumpe chaque ordre/statut en INFO (logs énormes)
    for noisy in ("ib_insync", "ib_insync.wrapper", "ib_insync.client", "ib_insync.ib"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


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


# ── Bot principal ──────────────────────────────────────────────────────────────

class MLBot:
    """
    Orchestrateur du bot de trading ML.

    États internes :
      - models     : {ticker → MLModel}
      - last_train : {ticker → datetime}
      - last_daily : datetime de l'envoi du dernier rapport journalier
    """

    # Intervalles par défaut (modifiables via config)
    SCAN_INTERVAL_SEC:  int = 300       # 5 min entre chaque scan
    RETRAIN_INTERVAL_H: int = 24        # ré-entraînement toutes les 24h
    DAILY_REPORT_H:     int = 23        # rapport à 23h UTC
    MIN_PROB:           float = 0.60    # probabilité minimale pour agir
    MAX_DD_STOP:        float = 0.15    # arrêt auto si drawdown > 15%

    # Garde-fous d'exécution (anti-burst à l'ouverture)
    MAX_ORDERS_PER_CYCLE: int   = 3     # max 3 ordres par cycle (évite le burst)
    MIN_CASH_RESERVE:     float = 0.10  # garder ≥10% de cash non engagé
    MIN_ORDER_NOTIONAL:   float = 200.0 # notionnel min d'un ordre (sous ce seuil =
                                         # budget broker à ~0 → on reporte, pas de qty=1)
    TRADE_IBKR:           bool  = True  # ✅ exécution IBKR (actions EU) validée en live
                                         # (tick Euronext arrondi + routage SMART → ordres remplis).
    TRADE_FOREX:          bool  = False # ⚠️ forex : IBKR rejette (err 201 — synchro permission
                                         # paper en attente). Peut être activé SANS redémarrer via
                                         # le fichier témoin data/forex_enabled.flag
                                         # (créé par check_forex_permission.py quand IBKR accepte).
    _FOREX_FLAG = Path(__file__).parent / "data" / "forex_enabled.flag"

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

        # Paramètres depuis config
        bot_cfg = self.cfg.get("bot", {})
        self.SCAN_INTERVAL_SEC  = bot_cfg.get("scan_interval_sec",  self.SCAN_INTERVAL_SEC)
        self.RETRAIN_INTERVAL_H = bot_cfg.get("retrain_interval_h", self.RETRAIN_INTERVAL_H)
        self.MIN_PROB           = bot_cfg.get("min_probability",     self.MIN_PROB)
        self.MAX_DD_STOP        = bot_cfg.get("max_drawdown_stop",   self.MAX_DD_STOP)

        # Modules ML
        self.pipeline   = DataPipeline(config_path)
        self.fe         = FeatureEngineer(config_path)
        self.risk       = RiskManager(config_path)
        self.engine     = ExecutionEngine()
        self.tracker    = PortfolioTracker(config_path)
        self.alerts     = MLAlertSystem()

        # État interne
        self.models:      dict[str, MLModel]   = {}
        self.last_train:  dict[str, datetime]  = {}
        self.last_daily:  Optional[datetime]   = None
        self.iteration:   int                  = 0
        self._running:    bool                 = False

        # Créer le répertoire de logs
        (ROOT / "logs").mkdir(exist_ok=True)

    # ── Démarrage ─────────────────────────────────────────────────────────

    def start(self) -> None:
        """Démarre la boucle principale."""
        log.info("=" * 60)
        log.info("  ML Bot — Démarrage")
        log.info(f"  dry_run={self.dry_run} | force_retrain={self.force_retrain}")
        log.info("=" * 60)

        self.alerts.bot_started({
            "dry_run":      self.dry_run,
            "scan_interval": f"{self.SCAN_INTERVAL_SEC}s",
            "min_prob":     f"{self.MIN_PROB:.0%}",
        })

        self._running = True

        # Pré-charger les univers
        universes = self._load_universes()

        # Entraîner les modèles au démarrage si demandé
        if self.force_retrain:
            log.info("Force ré-entraînement au démarrage...")
            self._retrain_all(universes)

        # Boucle principale
        try:
            while self._running:
                self.iteration += 1
                self._run_cycle(universes)
                log.debug(f"  Cycle #{self.iteration} terminé. Prochaine exécution dans {self.SCAN_INTERVAL_SEC}s")
                time.sleep(self.SCAN_INTERVAL_SEC)
        except KeyboardInterrupt:
            log.info("Arrêt demandé par l'utilisateur (Ctrl+C)")
            self.alerts.bot_stopped("Arrêt manuel (Ctrl+C)")
        except Exception as e:
            log.exception(f"Erreur fatale : {e}")
            self.alerts.system_error("ml_bot", str(e), "Boucle principale")
            self.alerts.bot_stopped(f"Erreur fatale : {e}")
            raise

    def stop(self) -> None:
        """Arrête proprement la boucle."""
        self._running = False
        log.info("Arrêt du bot ML...")

    # ── Cycle principal ───────────────────────────────────────────────────

    def _run_cycle(self, universes: dict[str, list[str]]) -> None:
        """Exécute un cycle complet de scan → signal → exécution."""
        now = datetime.now(timezone.utc)
        log.info(f"\n── Cycle #{self.iteration} — {now.strftime('%Y-%m-%d %H:%M UTC')} ──")

        try:
            # 1. Données macro (une fois par cycle)
            macro = self._fetch_macro_safe()

            # 2. Récupérer l'état du compte et des positions
            account, positions = self._get_account_state()
            if account is None:
                log.warning("Impossible de récupérer le compte — cycle ignoré")
                return

            # 3. Calculer l'état du risque
            current_prices = {p["symbol"]: float(p.get("current_price", 0))
                              for p in positions if p.get("current_price")}
            risk_state = self.risk.compute_state(account, positions)
            log.info(
                f"  Compte : ${risk_state.capital_total:,.0f} | "
                f"cash ${risk_state.cash_available:,.0f} | "
                f"expo {risk_state.exposure_pct:.0%} | "
                f"mode={risk_state.mode}"
            )

            # 4. Vérifier le drawdown critique
            if risk_state.drawdown_current <= -self.MAX_DD_STOP:
                log.critical(
                    f"Drawdown critique {risk_state.drawdown_current:.1%} ≥ "
                    f"{self.MAX_DD_STOP:.0%} — bot en pause"
                )
                self.alerts.drawdown_alert(
                    risk_state.drawdown_current,
                    -self.MAX_DD_STOP,
                    risk_state.capital_total,
                )
                return  # ne pas trader

            # 5. Vérifier les stops sur positions ouvertes
            if positions and current_prices:
                self._check_stops(positions, current_prices, risk_state)

            # 6. Mise à jour du tracker
            snapshot = self.tracker.update(account, positions, current_prices)
            drift_alerts = self.tracker.check_allocation_drift()
            if drift_alerts:
                self.alerts.allocation_drift(drift_alerts)

            # 6bis. Régime de marché (filtre VIX) — adapte l'agressivité du bot
            from ml.market_regime import get_regime
            self._regime = get_regime()
            prev_regime = getattr(self, "_last_regime_name", None)
            if self._regime["regime"] != prev_regime:
                log.info(f"  Régime marché : {self._regime['regime'].upper()} "
                         f"(VIX {self._regime['vix']}) — "
                         f"seuil prob +{self._regime['prob_bonus']:.0%}, "
                         f"tailles ×{self._regime['size_mult']}")
                if prev_regime is not None:   # pas d'alerte au tout 1er cycle
                    self._notify_regime_change(prev_regime, self._regime)
                self._last_regime_name = self._regime["regime"]

            if not self._regime["allow_new"]:
                log.warning(f"  RÉGIME CRISE (VIX {self._regime['vix']}) — "
                            f"aucune nouvelle entrée, gestion des stops uniquement")
                return

            # 7. Budget d'exécution du cycle PAR BROKER (compta unifiée) :
            #    un ordre US tire sur le cash Alpaca, un ordre EU sur le cash IBKR.
            reserve = 1 - self.MIN_CASH_RESERVE
            bc = getattr(self, "_broker_cash", {})
            self._cycle_cash_by_broker = {
                "alpaca": float(bc.get("alpaca", risk_state.cash_available)) * reserve,
                "ibkr":   float(bc.get("ibkr", 0)) * reserve,
            }
            self._cycle_orders = 0
            # Tickers avec ordre en attente → exclus du scan (anti-rachat en boucle)
            self._open_order_tickers = self._get_open_order_tickers()
            if self._open_order_tickers:
                log.info(f"  Ordres en attente (exclus) : {', '.join(sorted(self._open_order_tickers))}")

            # 8. Scanner les univers pour des signaux
            all_signals: list[dict] = []
            for pocket, tickers in universes.items():
                pocket_signals = self._scan_pocket(
                    pocket, tickers, macro, risk_state, positions
                )
                all_signals.extend(pocket_signals)

            if all_signals:
                log.info(f"  {len(all_signals)} signal(s) généré(s)")
            else:
                log.info("  Aucun signal cette itération")

            # 8bis. DCA poche passive (rééquilibrage automatique vers la cible 50%)
            self._maybe_dca(snapshot)

            # 9. Rapport quotidien (si 23h UTC)
            if self._should_send_daily_report(now):
                self._send_daily_report(snapshot, positions)

        except Exception as e:
            log.error(f"Erreur dans le cycle #{self.iteration} : {e}", exc_info=True)
            self.alerts.system_error("cycle", str(e))

    # ── Scan par poche ────────────────────────────────────────────────────

    def _scan_pocket(
        self,
        pocket:     str,
        tickers:    list[str],
        macro:      object,
        risk_state: RiskState,
        positions:  list[dict],
    ) -> list[dict]:
        """Scanne tous les tickers d'une poche et retourne les signaux actionnables."""
        signals = []
        if not tickers:
            return signals

        log.debug(f"  Scan poche '{pocket}' — {len(tickers)} ticker(s)")
        # "Déjà engagé" = position ouverte OU ordre en attente (évite le rachat en
        # boucle si un ordre EU/IBKR n'est pas encore rempli).
        existing = {p.get("symbol", "") for p in positions}
        existing |= getattr(self, "_open_order_tickers", set())

        for ticker in tickers:
            try:
                signal = self._process_ticker(ticker, pocket, macro, risk_state, existing)
                if signal:
                    signals.append(signal)
            except Exception as e:
                log.warning(f"    [{ticker}] Erreur : {e}")
                continue

        return signals

    def _process_ticker(
        self,
        ticker:     str,
        pocket:     str,
        macro:      object,
        risk_state: RiskState,
        existing:   set[str],
    ) -> Optional[dict]:
        """
        Traite un ticker :
          - Fetch OHLCV → features → prédiction → sizing → exécution
        """
        # Éviter les doublons
        if ticker in existing:
            log.debug(f"    [{ticker}] Position déjà ouverte — skip")
            return None

        # Fetch données
        df = self.pipeline.fetch_ohlcv(ticker, period="2y")
        if df.empty or len(df) < 200:
            log.debug(f"    [{ticker}] Données insuffisantes ({len(df)} barres)")
            return None

        # Features
        X, y = self.fe.build_feature_matrix(df, macro, forward_days=5, threshold=0.01)
        if X.empty:
            return None

        # Charger ou entraîner le modèle
        model = self._get_or_train_model(ticker, X, y)
        if model is None:
            return None

        # Prédiction — seuil relevé en régime stress (signaux à forte conviction)
        signal_val, prob = model.predict_latest(X)
        log.debug(f"    [{ticker}] signal={signal_val} | prob={prob:.2%}")

        regime = getattr(self, "_regime", None) or {"prob_bonus": 0.0, "size_mult": 1.0}
        min_prob = self.MIN_PROB + regime["prob_bonus"]
        if signal_val != 1 or prob < min_prob:
            if signal_val == 1 and prob >= self.MIN_PROB:
                log.info(f"    [{ticker}] prob {prob:.0%} < seuil stress {min_prob:.0%} — écarté (régime {regime.get('regime','?')})")
            return None

        # Prix courant
        try:
            import yfinance as yf
            entry_price = float(yf.Ticker(ticker).fast_info.last_price)
            if entry_price <= 0:
                return None
        except Exception as e:
            log.warning(f"    [{ticker}] Impossible d'obtenir le prix : {e}")
            return None

        # Type d'actif + broker de destination (compta unifiée)
        is_forex   = "=X" in ticker
        is_ibkr    = is_forex or ("." in ticker)
        asset_type = "forex" if is_forex else "stock"
        broker     = "ibkr" if is_ibkr else "alpaca"

        # ATR courant (pour des stops forex adaptés à la volatilité)
        atr = None
        try:
            if "atr_14" in X.columns:
                v = float(X["atr_14"].iloc[-1])
                atr = v if v > 0 else None
        except Exception:
            atr = None

        # Sizing via Kelly — contre le cash du BON broker (US→Alpaca, EU→IBKR),
        # décrémenté à chaque ordre du cycle (évite le sur-engagement).
        # En régime stress, le capital de sizing est réduit (×size_mult).
        cycle_cash = getattr(self, "_cycle_cash_by_broker", {}).get(broker, risk_state.cash_available)
        order = self.risk.size_position(
            ticker=ticker,
            side="buy",
            entry_price=entry_price,
            capital=cycle_cash * regime["size_mult"],
            win_prob=prob,
            asset_type=asset_type,
            atr=atr,
        )

        # Approbation risque
        order = self.risk.approve(order, risk_state, [], {})

        if not order.approved:
            log.debug(f"    [{ticker}] Ordre refusé : {order.reject_reason}")
            return None

        # Alerte signal — TOUJOURS envoyée (visible dans le dashboard même si non exécuté)
        self.alerts.signal(
            ticker=ticker,
            side="buy",
            prob=prob,
            model=getattr(model, "model_type", "XGBoost"),
            features=model.feature_importance(),
            kelly_f=order.kelly_f,
            notional=order.notional,
        )

        # ── Garde-fous d'exécution ───────────────────────────────────────
        # 1. IBKR globalement désactivé (sécurité)
        if is_ibkr and not self.TRADE_IBKR:
            log.info(f"    [{ticker}] Signal généré mais NON exécuté (IBKR désactivé)")
            return None
        # 2. Forex : non exécuté tant que la permission IBKR n'est pas validée
        #    (flag dynamique — check_forex_permission.py l'active sans redémarrage)
        if is_forex and not self._forex_allowed():
            log.info(f"    [{ticker}] Signal forex généré mais NON exécuté (permission IBKR en attente)")
            return None
        # 3. Plafond d'ordres par cycle (anti-burst à l'ouverture)
        if getattr(self, "_cycle_orders", 0) >= self.MAX_ORDERS_PER_CYCLE:
            log.info(f"    [{ticker}] Plafond {self.MAX_ORDERS_PER_CYCLE} ordres/cycle atteint — reporté au prochain cycle")
            return None
        # 4. Ordre dérisoire : budget broker à ~0 (ex. cash IBKR illisible) → le
        #    sizing retombe sur qty=1 / notionnel $0. On REFUSE plutôt que de
        #    polluer le compte d'ordres d'1 action (bug MC.PA/OR.PA accumulés 1 à 1).
        if order.notional < self.MIN_ORDER_NOTIONAL or order.qty < 1:
            log.info(f"    [{ticker}] Ordre dérisoire (notionnel ${order.notional:,.0f}) — "
                     f"budget {broker} insuffisant ce cycle, reporté")
            return None
        # 5. Cash restant suffisant SUR LE BON BROKER (US→Alpaca, EU→IBKR)
        broker_remaining = getattr(self, "_cycle_cash_by_broker", {}).get(broker, 0)
        if order.notional > broker_remaining:
            log.info(f"    [{ticker}] Cash {broker} insuffisant (reste ${broker_remaining:,.0f}) — skip")
            return None

        # Exécution
        result = self.engine.execute_signal(order, dry_run=self.dry_run)

        if result.get("status") in _OK_STATUSES:
            self.alerts.order_executed(result)
            # Trade log (page Ordres du dashboard) : avant, seul le système à
            # règles (mort) y écrivait → l'historique semblait gelé.
            if not self.dry_run:
                try:
                    from trading_engine import log_trade
                    log_trade(ticker, order.side, order.notional,
                              score=int(prob * 100), order=result,
                              ia_reason=f"Bot ML ({broker})")
                except Exception:
                    log.debug("trade_log non mis à jour", exc_info=True)
            # Décrémenter le budget du BON broker (anti sur-engagement, par compte)
            if hasattr(self, "_cycle_cash_by_broker"):
                self._cycle_cash_by_broker[broker] = \
                    self._cycle_cash_by_broker.get(broker, 0) - order.notional
            self._cycle_orders = getattr(self, "_cycle_orders", 0) + 1
            log.info(
                f"  ✅ [{ticker}] Ordre {'[DRY-RUN] ' if self.dry_run else ''}exécuté "
                f"({broker}) — notionnel ${order.notional:,.0f} | prob={prob:.0%} "
                f"| ordre {self._cycle_orders}/{self.MAX_ORDERS_PER_CYCLE} du cycle"
            )
            return result
        else:
            log.warning(f"    [{ticker}] Exécution échouée : "
                        f"{result.get('error') or result.get('status') or 'statut inconnu'}")
            return None

    # ── Modèles ───────────────────────────────────────────────────────────

    def _get_or_train_model(
        self,
        ticker: str,
        X:      object,
        y:      object,
    ) -> Optional[MLModel]:
        """
        Charge le modèle depuis le disque ou l'entraîne si nécessaire.
        """
        now = datetime.now(timezone.utc)
        retrain_delta = timedelta(hours=self.RETRAIN_INTERVAL_H)

        # Essayer de charger depuis le disque
        if ticker not in self.models:
            try:
                m = MLModel.load(ticker, "xgb")
                self.models[ticker]     = m
                self.last_train[ticker] = now
                log.debug(f"    [{ticker}] Modèle chargé depuis le disque")
            except FileNotFoundError:
                pass   # sera entraîné ci-dessous

        # Ré-entraîner si trop vieux ou absent
        needs_train = (
            ticker not in self.models
            or ticker not in self.last_train
            or (now - self.last_train.get(ticker, datetime.min.replace(tzinfo=timezone.utc))) >= retrain_delta
        )

        if needs_train:
            log.info(f"    [{ticker}] Entraînement du modèle...")
            try:
                model = MLModel(model_type="xgb")
                model.train(X, y)
                model.save(ticker)
                self.models[ticker]     = model
                self.last_train[ticker] = now
                log.info(f"    [{ticker}] Modèle entraîné et sauvegardé")
            except Exception as e:
                log.warning(f"    [{ticker}] Échec entraînement : {e}")
                return None

        return self.models.get(ticker)

    def _retrain_all(self, universes: dict[str, list[str]]) -> None:
        """Ré-entraîne tous les modèles des univers configurés."""
        macro = self._fetch_macro_safe()
        for pocket, tickers in universes.items():
            for ticker in tickers:
                try:
                    log.info(f"  Entraînement [{ticker}]...")
                    df = self.pipeline.fetch_ohlcv(ticker, period="2y")
                    if df.empty or len(df) < 200:
                        continue
                    X, y = self.fe.build_feature_matrix(df, macro)
                    if X.empty:
                        continue
                    model = MLModel(model_type="xgb")
                    model.train(X, y)
                    model.save(ticker)
                    self.models[ticker] = model
                    self.last_train[ticker] = datetime.now(timezone.utc)
                except Exception as e:
                    log.warning(f"  [{ticker}] Erreur entraînement : {e}")

    # ── Gestion des stops ─────────────────────────────────────────────────

    def _check_stops(
        self,
        positions:      list[dict],
        current_prices: dict[str, float],
        risk_state:     RiskState,
    ) -> None:
        """Vérifie et ferme les positions qui ont touché leur stop."""
        hits = self.risk.check_stop_hits(positions, current_prices)
        for hit in hits:
            ticker  = hit["ticker"]
            is_ibkr = ("=X" in ticker) or ("." in ticker)

            # Ne pas tenter de clôturer si le marché du broker est FERMÉ : l'ordre de
            # clôture (market) serait rejeté (403 Alpaca) → on reporte au prochain cycle.
            try:
                market_open = (IBKRBroker.is_market_open(ticker) if is_ibkr
                               else self.engine.alpaca.is_market_open())
            except Exception:
                market_open = True   # en cas de doute, on tente
            if not market_open:
                log.debug(f"    [{ticker}] Stop {hit['type']} touché mais marché fermé — clôture reportée")
                continue

            log.info(
                f"  {'🎯' if hit['type'] == 'take_profit' else '🛑'} "
                f"Stop {hit['type']} touché — {ticker} | P&L={hit['pnl_pct']:+.2%}"
            )
            # Clôture protégée : un échec ne doit pas planter le cycle ni spammer Discord
            try:
                close_result = self.engine.close_position(ticker, dry_run=self.dry_run)
            except Exception as e:
                log.warning(f"    [{ticker}] Clôture impossible : {e}")
                continue
            if close_result.get("status") in _OK_STATUSES:
                self.alerts.stop_hit(
                    ticker=ticker,
                    stop_type=hit["type"],
                    entry=hit.get("entry_price", 0),
                    exit_price=current_prices.get(ticker, 0),
                    pnl_pct=hit["pnl_pct"],
                )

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
        Tickers ayant un ordre EN ATTENTE chez l'un des brokers.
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
        Le compte combiné agrège le capital Alpaca + IBKR ; le cash par broker est
        stocké dans self._broker_cash pour un sizing correct (ordre US → cash Alpaca,
        ordre EU → cash IBKR). C'est l'unification compta multi-compte.
        """
        try:
            # ── Alpaca ───────────────────────────────────────────────
            alpaca = self.engine.alpaca
            a_acct = alpaca.get_account()
            positions = self._normalize_positions(alpaca.get_positions(), "alpaca")
            a_equity = float(a_acct.get("portfolio_value", a_acct.get("equity", 0)) or 0)
            a_cash   = float(a_acct.get("cash", 0) or 0)
            a_last   = float(a_acct.get("last_equity", a_equity) or a_equity)

            # ── IBKR (si connecté) ───────────────────────────────────
            i_equity = i_cash = 0.0
            i_read_ok = False
            try:
                ibkr = self.engine.ibkr
                i_acct = ibkr.get_account()   # dict de tags (NetLiquidation, …)
                i_equity = float(i_acct.get("NetLiquidation", 0) or 0)
                i_cash   = float(i_acct.get("TotalCashValue",
                                 i_acct.get("AvailableFunds", 0)) or 0)
                positions.extend(self._normalize_positions(ibkr.get_positions(), "ibkr"))
                i_read_ok = i_equity > 0
            except Exception:
                pass   # IBKR down → on continue avec Alpaca seul

            # Robustesse du cash IBKR : un hoquet de Gateway pendant la lecture
            # laissait i_cash=0 → budget EU du cycle nul → sizing à qty=1 (notionnel
            # $0). On garde le dernier cash connu et on l'utilise si la lecture
            # échoue OU renvoie 0 alors que le compte a clairement de l'equity.
            if i_read_ok and i_cash > 0:
                self._last_ibkr_cash = i_cash
            elif i_equity > 0 and i_cash <= 0:
                # connecté mais cash illisible → repli sur le dernier connu
                i_cash = float(getattr(self, "_last_ibkr_cash", 0.0))
            elif not i_read_ok:
                # lecture totalement échouée → repli sur le dernier connu
                i_cash = float(getattr(self, "_last_ibkr_cash", 0.0))

            # Même lissage pour l'EQUITY : un hoquet de Gateway pendant la
            # lecture faisait disparaître ~1 M$ de l'assiette du portefeuille
            # → daily_return/drawdown aberrants dans le tracker. On garde le
            # dernier equity connu tant que le process vit.
            if i_read_ok:
                self._last_ibkr_equity = i_equity
            else:
                i_equity = float(getattr(self, "_last_ibkr_equity", 0.0))

            # Cash disponible par broker (pour le sizing par broker)
            self._broker_cash = {"alpaca": a_cash, "ibkr": i_cash}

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

    def _fetch_macro_safe(self) -> Optional[object]:
        """Récupère les données macro FRED sans planter le cycle en cas d'erreur."""
        try:
            # NAPM (ISM PMI) retiré : série discontinuée sur FRED ("does not exist")
            return self.pipeline.fetch_macro(
                self.cfg.get("data", {}).get("fred_series",
                    ["DGS10", "DGS2", "T10Y2Y", "CPIAUCSL", "VIXCLS",
                     "DTWEXBGS", "FEDFUNDS"])
            )
        except Exception as e:
            log.warning(f"Données macro non disponibles : {e}")
            return None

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

    # ── Régime de marché & DCA passif ──────────────────────────────────────

    def _notify_regime_change(self, prev: str, regime: dict) -> None:
        """Alerte Discord+dashboard quand le régime VIX change (stress↔normal…)."""
        try:
            from discord_alert import send_custom_alert
            colors = {"normal": "green", "stress": "yellow", "crise": "red"}
            send_custom_alert(
                alert_type="MARCHE",
                title=f"📊 Régime marché : {prev.upper()} → {regime['regime'].upper()}",
                message=(f"VIX {regime['vix']}. "
                         + ("Aucune nouvelle entrée (stops gérés)." if not regime["allow_new"]
                            else f"Seuil prob +{regime['prob_bonus']:.0%}, tailles ×{regime['size_mult']}."
                            if regime["prob_bonus"] else "Comportement standard rétabli.")),
                color=colors.get(regime["regime"], "yellow"),
            )
        except Exception as e:
            log.debug(f"Alerte régime non envoyée : {e}")

    _DCA_STAMP = Path(__file__).parent / "data" / "last_dca.txt"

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
        for sym, amount in legs:
            try:
                result = place_simple_order(sym, "buy", amount)
                placed.append((sym, amount))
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
            from discord_alert import send_custom_alert
            total_placed = sum(a for _, a in placed)
            send_custom_alert(
                alert_type="ML",
                title=f"🧺 DCA passif : ${total_placed:,.0f} réparti",
                message=(f"{', '.join(f'{s} ${a:,.0f}' for s, a in placed)}. "
                         f"Poche passive {passive_val/total:.1%} → cible {target:.0%}, "
                         f"régime {regime['regime']}, 1 tranche / {min_days} j."),
                color="blue",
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

    # Garde mono-instance : refuse de démarrer si un autre ml_bot tourne déjà
    if not _acquire_single_instance():
        sys.exit(1)

    try:
        bot = MLBot(
            config_path=args.config,
            dry_run=args.dry_run,
            force_retrain=args.retrain,
        )
        bot.start()
    finally:
        _release_single_instance()


if __name__ == "__main__":
    main()
