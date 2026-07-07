"""
ml/execution_engine.py — Moteur d'exécution dual-broker
========================================================
Brokers supportés :
  - Alpaca   : actions US, ETF, options (paper + live)
  - IBKR     : actions EU (CAC 40), Forex (via IB Gateway/TWS)

Routing automatique :
  - Ticker US (pas de suffixe) → Alpaca
  - Ticker .PA, .AS, .L, ...   → IBKR
  - Forex (=X)                  → IBKR

Prérequis IBKR :
  - IB Gateway ou TWS lancé en local
  - API activée dans les paramètres (port 4002 paper / 4001 live)
  - pip install ib_insync

Variables d'environnement :
  ALPACA_API_KEY, ALPACA_SECRET_KEY, ALPACA_MODE
  IBKR_HOST (défaut 127.0.0.1), IBKR_PORT (défaut 4002), IBKR_CLIENT_ID (défaut 1)
"""

from __future__ import annotations

import json
import logging
import os
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import http_client
import requests
from dotenv import load_dotenv

from ml.risk_manager import PositionOrder

load_dotenv()

log = logging.getLogger("execution_engine")

TRADE_LOG_FILE = Path(__file__).parent.parent / "logs" / "ml_trades.json"
TRADE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

# ── IBKR : import optionnel ────────────────────────────────────────────────────
# eventkit (dépendance ib_insync) appelle get_event_loop() à l'import,
# ce qui lève RuntimeError en Python 3.12+ si aucune boucle n'existe.
try:
    import asyncio as _asyncio
    try:
        _asyncio.get_event_loop()
    except RuntimeError:
        _asyncio.set_event_loop(_asyncio.new_event_loop())

    # Workaround Python 3.14 : eventkit (dépendance d'ib_insync) appelle
    # asyncio.get_event_loop() à l'import, ce qui lève RuntimeError sur 3.14
    # s'il n'y a pas de boucle. On en crée une avant l'import.
    import asyncio as _asyncio
    try:
        _asyncio.get_event_loop()
    except RuntimeError:
        _asyncio.set_event_loop(_asyncio.new_event_loop())
    from ib_insync import (
        IB, Stock, Forex, Contract,
        MarketOrder, LimitOrder, StopOrder,
    )
    IB_AVAILABLE = True
except Exception as _e:   # ImportError OU RuntimeError (boucle asyncio)
    IB_AVAILABLE = False
    log.warning("ib_insync non disponible — IBKR désactivé (%s). pip install ib-insync", _e)


# ── Broker abstrait ────────────────────────────────────────────────────────────

class BrokerBase(ABC):
    """Interface commune pour tous les brokers."""

    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def get_account(self) -> dict: ...

    @abstractmethod
    def get_positions(self) -> list[dict]: ...

    @abstractmethod
    def get_orders(self, status: str = "all", limit: int = 20) -> list[dict]: ...

    @abstractmethod
    def place_bracket_order(
        self,
        ticker:     str,
        side:       str,
        qty:        int,
        stop_price: float,
        take_profit_price: float,
    ) -> dict: ...

    @abstractmethod
    def close_position(self, ticker: str) -> dict: ...

    @abstractmethod
    def cancel_all_orders(self) -> None: ...


# ── Alpaca Broker ──────────────────────────────────────────────────────────────

class AlpacaBroker(BrokerBase):
    """
    Broker Alpaca via REST API (actions US, ETF).
    Réutilise les clés déjà configurées dans .env.
    """

    PAPER_URL = "https://paper-api.alpaca.markets"
    LIVE_URL  = "https://api.alpaca.markets"
    RETRY_MAX = 3

    def __init__(self):
        self.api_key    = os.getenv("ALPACA_API_KEY", "")
        self.secret_key = os.getenv("ALPACA_SECRET_KEY", "")
        self.mode       = os.getenv("ALPACA_MODE", "paper")
        # Fail-safe : LIVE uniquement si "live" explicite ; toute autre valeur → PAPER.
        _live = self.mode.strip().lower() == "live"
        if self.mode.strip().lower() not in ("paper", "live"):
            log.warning(f"ALPACA_MODE='{self.mode}' inconnu → repli sur PAPER")
        self.base_url   = self.LIVE_URL if _live else self.PAPER_URL

        if not self.api_key or not self.secret_key:
            raise EnvironmentError("ALPACA_API_KEY / ALPACA_SECRET_KEY manquants dans .env")

    def _headers(self) -> dict:
        return {
            "APCA-API-KEY-ID":     self.api_key,
            "APCA-API-SECRET-KEY": self.secret_key,
            "Content-Type":        "application/json",
        }

    def _get(self, path: str, params: dict | None = None) -> dict | list:
        for attempt in range(self.RETRY_MAX):
            try:
                r = http_client.get(
                    f"{self.base_url}{path}",
                    headers=self._headers(),
                    params=params,
                    timeout=15,
                )
                r.raise_for_status()
                return r.json()
            except requests.RequestException as e:
                log.warning(f"Alpaca GET {path} (tentative {attempt+1}) : {e}")
                if attempt < self.RETRY_MAX - 1:
                    time.sleep(2 ** attempt)
        raise RuntimeError(f"Alpaca API indisponible après {self.RETRY_MAX} tentatives")

    def _post(self, path: str, payload: dict) -> dict:
        for attempt in range(self.RETRY_MAX):
            try:
                r = http_client.post(
                    f"{self.base_url}{path}",
                    headers=self._headers(),
                    json=payload,
                    timeout=15,
                )
                if not r.ok:
                    msg = r.json().get("message", r.text)
                    raise requests.HTTPError(f"{r.status_code} — {msg}")
                return r.json()
            except requests.HTTPError:
                raise   # Erreur métier → ne pas retry
            except requests.RequestException as e:
                log.warning(f"Alpaca POST {path} (tentative {attempt+1}) : {e}")
                if attempt < self.RETRY_MAX - 1:
                    time.sleep(2 ** attempt)
        raise RuntimeError(f"Alpaca API indisponible après {self.RETRY_MAX} tentatives")

    def is_connected(self) -> bool:
        try:
            self._get("/v2/account")
            return True
        except Exception:
            return False

    def get_account(self) -> dict:
        return self._get("/v2/account")  # type: ignore[return-value]

    def get_positions(self) -> list[dict]:
        return self._get("/v2/positions")  # type: ignore[return-value]

    def get_orders(self, status: str = "all", limit: int = 20) -> list[dict]:
        return self._get("/v2/orders", params={"status": status, "limit": limit})  # type: ignore[return-value]

    def place_bracket_order(
        self,
        ticker:            str,
        side:              str,
        qty:               int,
        stop_price:        float,
        take_profit_price: float,
    ) -> dict:
        """
        Passe un bracket order (market + stop-loss + take-profit).
        Alpaca n'accepte que des quantités entières pour les bracket orders.
        """
        payload = {
            "symbol":        ticker,
            "side":          side,
            "type":          "market",
            "time_in_force": "day",
            "qty":           str(qty),
            "order_class":   "bracket",
            "stop_loss":     {"stop_price": str(round(stop_price, 2))},
            "take_profit":   {"limit_price": str(round(take_profit_price, 2))},
        }
        result = self._post("/v2/orders", payload)
        log.info(
            f"[ALPACA] {side.upper()} {qty}×{ticker} | "
            f"stop={stop_price:.2f} | tp={take_profit_price:.2f} | "
            f"id={result.get('id', '?')}"
        )
        return result

    def _cancel_orders_for(self, ticker: str) -> None:
        """Annule les ordres ouverts d'un symbole (bracket stop/tp) avant de clôturer,
        sinon Alpaca refuse la clôture (403 : position tenue par des ordres)."""
        try:
            orders = self._get("/v2/orders", params={"status": "open", "symbols": ticker})
            for o in (orders or []):
                oid = o.get("id")
                if oid:
                    try:
                        requests.delete(f"{self.base_url}/v2/orders/{oid}",
                                        headers=self._headers(), timeout=10)
                    except Exception as e:
                        # la clôture suivante échouera en 403 — garder la cause
                        log.warning(f"[ALPACA] cancel ordre {oid} ({ticker}) : {e}")
        except Exception as e:
            log.warning(f"[ALPACA] listing ordres ouverts {ticker} : {e}")

    def close_position(self, ticker: str) -> dict:
        # D'abord lever les ordres bracket qui « tiennent » la position
        self._cancel_orders_for(ticker)
        last_err = None
        for attempt in range(self.RETRY_MAX):
            try:
                r = requests.delete(
                    f"{self.base_url}/v2/positions/{ticker}",
                    headers=self._headers(),
                    timeout=15,
                )
                if not r.ok:
                    # capturer le message Alpaca (raison du 403/422) pour diagnostic
                    try:
                        msg = r.json().get("message", r.text)
                    except Exception:
                        msg = r.text
                    raise requests.HTTPError(f"{r.status_code} — {msg}")
                log.info(f"[ALPACA] CLOSE {ticker}")
                return r.json()
            except requests.RequestException as e:
                last_err = e
                log.warning(f"Alpaca CLOSE {ticker} (tentative {attempt+1}) : {e}")
                if attempt < self.RETRY_MAX - 1:
                    time.sleep(2 ** attempt)
        raise RuntimeError(f"Impossible de fermer la position {ticker} : {last_err}")

    def cancel_all_orders(self) -> None:
        try:
            requests.delete(
                f"{self.base_url}/v2/orders",
                headers=self._headers(),
                timeout=15,
            )
            log.info("[ALPACA] Tous les ordres annulés")
        except Exception as e:
            log.error(f"Erreur annulation ordres Alpaca : {e}")

    def is_market_open(self) -> bool:
        try:
            clock = self._get("/v2/clock")
            return bool(clock.get("is_open", False))  # type: ignore[union-attr]
        except Exception:
            return False


# ── IBKR Broker ───────────────────────────────────────────────────────────────

class IBKRBroker(BrokerBase):
    """
    Broker Interactive Brokers via ib_insync.
    Nécessite IB Gateway ou TWS en cours d'exécution.

    Configuration dans .env :
      IBKR_HOST      = 127.0.0.1
      IBKR_PORT      = 4002      (IB Gateway paper) | 4001 (live) | 7497 (TWS paper)
      IBKR_CLIENT_ID = 1
    """

    def __init__(self):
        if not IB_AVAILABLE:
            raise ImportError(
                "ib_insync non installé. Exécuter : pip install ib-insync\n"
                "IB Gateway ou TWS doit être actif sur le port configuré."
            )

        self.host      = os.getenv("IBKR_HOST",      "127.0.0.1")
        self.port      = int(os.getenv("IBKR_PORT",  "4002"))
        self.client_id = int(os.getenv("IBKR_CLIENT_ID", "1"))
        self.ib        = IB()
        self._connected = False
        self._tick_rules_cache: dict = {}   # marketRuleId → table d'incréments (ticks variables)
        self._conid_ticker: dict = {}       # conId → ticker (fiabilise la reconstruction)

    def connect(self) -> bool:
        """Établit la connexion à IB Gateway/TWS."""
        if self._connected and self.ib.isConnected():
            return True
        try:
            self.ib.connect(self.host, self.port, clientId=self.client_id, timeout=10)
            self._connected = True
            log.info(
                f"[IBKR] Connecté à {self.host}:{self.port} "
                f"(clientId={self.client_id})"
            )
            return True
        except Exception as e:
            log.error(f"[IBKR] Connexion échouée : {e}")
            return False

    def disconnect(self) -> None:
        if self._connected:
            self.ib.disconnect()
            self._connected = False
            log.info("[IBKR] Déconnecté")

    def is_connected(self) -> bool:
        return self._connected and self.ib.isConnected()

    def _ensure_connected(self):
        if not self.is_connected():
            if not self.connect():
                raise RuntimeError(
                    "IBKR non connecté. Vérifier que IB Gateway / TWS est actif."
                )

    def _resolve_contract(self, ticker: str) -> Contract:
        """
        Construit le contrat IBKR adapté au ticker.
        - "EURUSD=X" → Forex
        - "MC.PA"    → Stock sur SBF (Paris)
        - "ASML"     → Stock sur NASDAQ
        """
        if "=X" in ticker:
            pair = ticker.replace("=X", "")
            return Forex(pair)

        # Détection d'exchange par suffixe → SMART routing + primaryExchange
        # (le routage direct "SBF" fait rejeter les ordres « Order discarded » ;
        #  SMART + primaryExchange est la méthode recommandée par IBKR)
        exchange_map = {
            ".PA": ("SBF",   "EUR"),   # Euronext Paris
            ".AS": ("AEB",   "EUR"),   # Euronext Amsterdam
            ".L":  ("LSE",   "GBP"),   # London Stock Exchange
            ".DE": ("IBIS",  "EUR"),   # Xetra (Frankfurt) — code IBKR = IBIS
            ".MI": ("BVME",  "EUR"),   # Milan
        }
        for suffix, (primary, currency) in exchange_map.items():
            if ticker.endswith(suffix):
                symbol = ticker[:-len(suffix)]
                return Stock(symbol, "SMART", currency, primaryExchange=primary)

        # Défaut : marché US (SMART routing)
        return Stock(ticker, "SMART", "USD")

    def get_account(self) -> dict:
        self._ensure_connected()
        summary = self.ib.accountSummary()
        return {item.tag: item.value for item in summary}

    # Reverse de _resolve_contract : exchange IBKR → suffixe ticker
    _REVERSE_EXCHANGE = {
        "SBF": ".PA", "AEB": ".AS", "LSE": ".L", "IBIS": ".DE",
        "XETRA": ".DE", "BVME": ".MI", "EBS": ".ZU", "TSE": ".TO",
    }

    def _contract_to_ticker(self, contract) -> str:
        """
        Reconstruit le ticker de TRADING depuis un contrat IBKR.
        Indispensable pour la déduplication (sinon le bot rachète en boucle) :
          - Forex (CASH) : EUR + USD       → "EURUSD=X"
          - Action EU    : MC + exchange SBF → "MC.PA"
          - Action US    : "NVDA"          → "NVDA"
        """
        # 1. Cache conId→ticker (rempli au passage d'ordre) — le plus fiable
        cid = getattr(contract, "conId", 0)
        if cid and cid in self._conid_ticker:
            return self._conid_ticker[cid]
        # 2. Reconstruction par type + exchange
        sec = getattr(contract, "secType", "")
        sym = getattr(contract, "symbol", "")
        if sec == "CASH":   # forex
            return f"{sym}{getattr(contract, 'currency', '')}=X"
        if sec == "STK":
            exch = getattr(contract, "primaryExchange", "") or getattr(contract, "exchange", "")
            suffix = self._REVERSE_EXCHANGE.get(exch, "")
            return sym + suffix
        return sym

    def _round_to_tick(self, contract, price: float) -> float:
        """
        Arrondit un prix au tick VALIDE de l'instrument.
        Euronext applique des ticks variables par palier de prix (ex. 0.05 entre
        200-500€, 0.1 entre 500-1000€). Un prix non conforme → IBKR rejette/annule
        tout le bracket. On lit la table d'incréments (marketRule) et on arrondit.
        """
        try:
            cds = self.ib.reqContractDetails(contract)
            if not cds:
                return round(price, 2)
            rule_ids = str(cds[0].marketRuleIds or "").split(",")
            rid = int(rule_ids[0].strip())
            if rid not in self._tick_rules_cache:
                self._tick_rules_cache[rid] = sorted(
                    self.ib.reqMarketRule(rid), key=lambda x: x.lowEdge
                )
            increments = self._tick_rules_cache[rid]
            if not increments:
                return round(price, 2)
            tick = increments[0].increment
            for pi in increments:          # dernier palier dont lowEdge ≤ price
                if price >= pi.lowEdge:
                    tick = pi.increment
            if tick <= 0:
                return round(price, 2)
            return round(round(price / tick) * tick, 6)
        except Exception as e:
            log.warning(f"[IBKR] tick non déterminé ({getattr(contract,'symbol','?')}): {e}")
            return round(price, 2)

    def get_positions(self) -> list[dict]:
        self._ensure_connected()
        raw = self.ib.positions()
        return [
            {
                "symbol":          self._contract_to_ticker(pos.contract),
                "qty":             pos.position,
                "avg_entry_price": pos.avgCost,
                "market_value":    float(pos.position) * float(pos.avgCost),
            }
            for pos in raw
        ]

    def get_orders(self, status: str = "all", limit: int = 20) -> list[dict]:
        self._ensure_connected()
        trades = self.ib.trades()
        return [
            {
                "id":     t.order.orderId,
                "symbol": self._contract_to_ticker(t.contract),   # format ticker (MC.PA…)
                "side":   t.order.action.lower(),
                "qty":    t.order.totalQuantity,
                "status": t.orderStatus.status,
            }
            for t in trades[:limit]
        ]

    def place_bracket_order(
        self,
        ticker:            str,
        side:              str,
        qty:               int,
        stop_price:        float,
        take_profit_price: float,
    ) -> dict:
        self._ensure_connected()
        contract = self._resolve_contract(ticker)
        qualified = self.ib.qualifyContracts(contract)
        # Contrat non résolu (ex. symbole/exchange invalide) → ne PAS envoyer un
        # ordre invalide qu'IBKR annulerait (cas SAN.PA error 200).
        if not qualified or not getattr(contract, "conId", 0):
            raise RuntimeError(
                f"Contrat IBKR non résolu pour {ticker} — ordre annulé (vérifier symbole/exchange)"
            )
        # Mémoriser conId→ticker pour fiabiliser la reconstruction (positions/ordres)
        self._conid_ticker[contract.conId] = ticker

        # Arrondir stop & take-profit au tick VALIDE (sinon Euronext rejette tout le bracket)
        stop_price        = self._round_to_tick(contract, stop_price)
        take_profit_price = self._round_to_tick(contract, take_profit_price)

        ib_side = side.upper()
        exit_side = "SELL" if ib_side == "BUY" else "BUY"

        # Bracket : market entry + stop-loss + take-profit
        parent = MarketOrder(ib_side, qty)
        parent.orderId   = self.ib.client.getReqId()
        parent.transmit  = False

        stop = StopOrder(exit_side, qty, stop_price)
        stop.parentId  = parent.orderId
        stop.transmit  = False

        tp = LimitOrder(exit_side, qty, take_profit_price)
        tp.parentId  = parent.orderId
        tp.transmit  = True   # dernier ordre → transmet tout le groupe

        self.ib.placeOrder(contract, parent)
        self.ib.placeOrder(contract, stop)
        self.ib.placeOrder(contract, tp)
        self.ib.sleep(1)   # laisser TWS confirmer

        log.info(
            f"[IBKR] {ib_side} {qty}×{ticker} | "
            f"stop={stop_price} | tp={take_profit_price} (arrondis au tick)"
        )
        return {
            "broker":       "ibkr",
            "symbol":       ticker,
            "side":         side,
            "qty":          qty,
            "order_id":     parent.orderId,
            "stop_price":   stop_price,
            "take_profit":  take_profit_price,
        }

    def close_position(self, ticker: str) -> dict:
        self._ensure_connected()
        positions = self.get_positions()
        # get_positions renvoie le ticker reconstruit (MC.PA, EURUSD=X) → match direct
        pos = next((p for p in positions if p["symbol"] == ticker), None)
        if not pos:
            raise ValueError(f"Position {ticker} introuvable dans IBKR")

        contract = self._resolve_contract(ticker)
        self.ib.qualifyContracts(contract)
        qty   = abs(int(pos["qty"]))
        side  = "SELL" if float(pos["qty"]) > 0 else "BUY"
        order = MarketOrder(side, qty)
        self.ib.placeOrder(contract, order)
        self.ib.sleep(1)
        log.info(f"[IBKR] CLOSE {ticker} ({qty} shares)")
        return {"broker": "ibkr", "symbol": ticker, "side": "close"}

    def cancel_all_orders(self) -> None:
        self._ensure_connected()
        self.ib.reqGlobalCancel()
        log.info("[IBKR] Tous les ordres annulés")

    @staticmethod
    def is_market_open(ticker: str = "", now_utc=None) -> bool:
        """
        Vérifie (par l'horloge) si le marché du ticker est ouvert.
          - Forex (=X)   : 24/5 (dim 22h UTC → ven 22h UTC)
          - Actions EU   : Euronext 9h00–17h30 (Europe/Paris), lun–ven
        Évite d'envoyer des ordres IBKR hors séance.
        `now_utc` : datetime tz-aware UTC (par défaut : maintenant) — pour les tests.
        """
        from datetime import datetime, timezone, timedelta
        if now_utc is None:
            now_utc = datetime.now(timezone.utc)
        wd = now_utc.weekday()   # 0=lun … 6=dim

        if "=X" in ticker:   # Forex 24/5
            if wd == 5:                              # samedi : fermé
                return False
            if wd == 6 and now_utc.hour < 22:        # dimanche avant 22h UTC : fermé
                return False
            if wd == 4 and now_utc.hour >= 22:       # vendredi après 22h UTC : fermé
                return False
            return True

        # Actions EU (Euronext) — heures de Paris
        try:
            from zoneinfo import ZoneInfo
            paris = now_utc.astimezone(ZoneInfo("Europe/Paris"))
        except Exception:
            paris = now_utc + timedelta(hours=1)     # fallback CET (UTC+1)
        if paris.weekday() >= 5:                      # week-end
            return False
        cur_min = paris.hour * 60 + paris.minute
        return (9 * 60) <= cur_min < (17 * 60 + 30)  # 09:00 → 17:30


# ── Execution Engine (routing + log) ──────────────────────────────────────────

class ExecutionEngine:
    """
    Moteur d'exécution central : route les ordres vers le bon broker.

    Routing :
      - ".PA", ".AS", ".L", ".DE"  → IBKR
      - "=X" (forex)               → IBKR
      - Tout le reste (US)          → Alpaca
    """

    IBKR_SUFFIXES = {".PA", ".AS", ".L", ".DE", ".MI", ".ZU", ".TO"}

    def __init__(self):
        self._alpaca: Optional[AlpacaBroker] = None
        self._ibkr:   Optional[IBKRBroker]   = None

    @property
    def alpaca(self) -> AlpacaBroker:
        if self._alpaca is None:
            self._alpaca = AlpacaBroker()
        return self._alpaca

    @property
    def ibkr(self) -> IBKRBroker:
        if self._ibkr is None:
            self._ibkr = IBKRBroker()
            self._ibkr.connect()
        return self._ibkr

    def route(self, ticker: str) -> BrokerBase:
        """Sélectionne le broker adapté au ticker."""
        if "=X" in ticker:
            return self.ibkr
        for suffix in self.IBKR_SUFFIXES:
            if ticker.endswith(suffix):
                return self.ibkr
        return self.alpaca

    def execute_signal(
        self,
        order:       PositionOrder,
        dry_run:     bool = False,
    ) -> dict:
        """
        Exécute un signal de trading approuvé par le RiskManager.

        Args:
            order   : PositionOrder approuvé (approved=True)
            dry_run : si True, simule sans passer d'ordre réel

        Returns:
            dict de confirmation avec broker, order_id, timestamp.
        """
        if not order.approved:
            raise ValueError(f"Ordre non approuvé pour {order.ticker} : {order.reject_reason}")

        broker = self.route(order.ticker)
        broker_name = "alpaca" if isinstance(broker, AlpacaBroker) else "ibkr"

        log.info(
            f"[ENGINE] Exécution {order.side.upper()} {order.qty}×{order.ticker} "
            f"via {broker_name.upper()} | "
            f"stop={order.stop_loss:.4f} | tp={order.take_profit:.4f}"
            + (" [DRY RUN]" if dry_run else "")
        )

        if dry_run:
            result = {
                "broker":       broker_name,
                "symbol":       order.ticker,
                "ticker":       order.ticker,        # alias (alert_system lit "ticker")
                "side":         order.side,
                "qty":          order.qty,
                "entry_price":  order.entry_price,   # manquait → notif affichait $0.00
                "notional":     order.notional,
                "stop_loss":    order.stop_loss,
                "take_profit":  order.take_profit,
                "order_id":     "DRY_RUN",
                "status":       "simulated",
                "dry_run":      True,
                "timestamp":    datetime.now(timezone.utc).isoformat(),
            }
        else:
            # Vérification horaire marché selon le broker
            if isinstance(broker, AlpacaBroker) and not broker.is_market_open():
                raise RuntimeError(
                    f"Marché fermé (Alpaca) — ordre {order.ticker} non exécuté"
                )
            if isinstance(broker, IBKRBroker) and not broker.is_market_open(order.ticker):
                raise RuntimeError(
                    f"Marché fermé (IBKR {order.ticker}) — ordre non exécuté"
                )

            raw = broker.place_bracket_order(
                ticker            = order.ticker,
                side              = order.side,
                qty               = order.qty,
                stop_price        = order.stop_loss,
                take_profit_price = order.take_profit,
            )
            # Prix de remplissage réel si Alpaca le renvoie, sinon prix d'entrée estimé
            fill = raw.get("filled_avg_price") or raw.get("filled_avg") or 0
            try:
                entry = float(fill) or float(order.entry_price)
            except (TypeError, ValueError):
                entry = float(order.entry_price)
            result = {
                "broker":       broker_name,
                "symbol":       order.ticker,
                "ticker":       order.ticker,        # alias (alert_system lit "ticker")
                "side":         order.side,
                "qty":          order.qty,
                "entry_price":  entry,               # manquait → notif affichait $0.00
                "notional":     order.notional,
                "stop_loss":    order.stop_loss,
                "take_profit":  order.take_profit,
                "order_id":     raw.get("id", raw.get("order_id", "?")),
                "status":       raw.get("status", "submitted"),
                "timestamp":    datetime.now(timezone.utc).isoformat(),
                "kelly_f":      order.kelly_f,
                "risk_pct":     order.risk_pct,
            }

        self._log_trade(result)
        return result

    def close_position(self, ticker: str, dry_run: bool = False) -> dict:
        """Ferme une position via le broker approprié."""
        broker = self.route(ticker)
        broker_name = "alpaca" if isinstance(broker, AlpacaBroker) else "ibkr"

        if dry_run:
            log.info(f"[ENGINE] CLOSE {ticker} [DRY RUN]")
            return {"symbol": ticker, "status": "simulated", "broker": broker_name}

        result = broker.close_position(ticker)
        self._log_trade({
            "symbol": ticker, "side": "close",
            "broker": broker_name,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        return result

    def get_all_positions(self) -> list[dict]:
        """Consolide les positions de tous les brokers connectés."""
        positions = []
        if self._alpaca:
            try:
                positions.extend(self._alpaca.get_positions())
            except Exception as e:
                log.warning(f"Alpaca positions : {e}")
        if self._ibkr and self._ibkr.is_connected():
            try:
                ibkr_pos = self._ibkr.get_positions()
                for p in ibkr_pos:
                    p["broker"] = "ibkr"
                positions.extend(ibkr_pos)
            except Exception as e:
                log.warning(f"IBKR positions : {e}")
        return positions

    @staticmethod
    def _log_trade(trade: dict) -> None:
        """Ajoute le trade au fichier de log JSON."""
        trades = []
        if TRADE_LOG_FILE.exists():
            try:
                trades = json.loads(TRADE_LOG_FILE.read_text(encoding="utf-8"))
            except Exception:
                trades = []
        trades.insert(0, trade)
        TRADE_LOG_FILE.write_text(
            json.dumps(trades[:500], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )


# ── Point d'entrée ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent))
    from ml.risk_manager import RiskManager

    print("=" * 60)
    print("  ExecutionEngine — Test (DRY RUN)")
    print("=" * 60)

    rm     = RiskManager()
    engine = ExecutionEngine()

    # Simuler un ordre NVDA
    order = rm.size_position("NVDA", "buy", 180.0, 10000.0, win_prob=0.67)
    order.approved = True   # Bypass approbation pour le test

    print(f"\n[1] Routing NVDA → {type(engine.route('NVDA')).__name__}")
    print(f"    Routing MC.PA → {type(engine.route('MC.PA')).__name__ if IB_AVAILABLE else 'IBKRBroker (non connecté)'}")
    print(f"    Routing EURUSD=X → {type(engine.route('EURUSD=X')).__name__ if IB_AVAILABLE else 'IBKRBroker (non connecté)'}")

    print(f"\n[2] Exécution DRY RUN — {order.ticker}")
    result = engine.execute_signal(order, dry_run=True)
    for k, v in result.items():
        print(f"    {k:<15} : {v}")

    print(f"\n[3] Log de trade écrit dans : {TRADE_LOG_FILE}")
    print("\n✅ ExecutionEngine OK (DRY RUN)")
