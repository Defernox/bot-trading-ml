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
  - pip install ib_async

Variables d'environnement :
  ALPACA_API_KEY, ALPACA_SECRET_KEY, ALPACA_MODE
  IBKR_HOST (défaut 127.0.0.1), IBKR_PORT (défaut 4002), IBKR_CLIENT_ID (défaut 1)
"""

from __future__ import annotations

import json
import logging
import math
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

from exploitation import chemins as _chemins  # noqa: E402
TRADE_LOG_FILE = _chemins.JOURNAUX / "ml_trades.json"
TRADE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)


def _client_order_id(ticker: str, kind: str = "entry") -> str:
    """Identifiant d'ordre lisible et unique : « ml-entry-NVDA-<horodatage> ».
    Permet d'attribuer sans ambiguïté un ordre du compte partagé au bot ML."""
    import uuid
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return f"ml-{kind}-{ticker}-{stamp}-{uuid.uuid4().hex[:6]}"


# Statuts IBKR d'un ordre qui ne travaillera pas (rejeté / annulé / inactif)
_STATUTS_REJET = {"Cancelled", "ApiCancelled", "Inactive"}


def _statut(trade) -> str:
    try:
        return str(trade.orderStatus.status or "")
    except AttributeError:
        return ""


def _est_un_stop(ordre: dict) -> bool:
    """Ordre de type stop (Alpaca : stop / stop_limit / trailing_stop ;
    IBKR : STP / STP LMT / TRAIL)."""
    t = str(ordre.get("type") or ordre.get("order_type") or "").upper().replace("_", " ")
    return t.startswith(("STOP", "STP", "TRAIL"))


def _quantite_couverte(stops: list[dict]) -> float:
    """Quantité couverte par des stops ; inconnue → considérée couverte (pas
    de repose sur une information manquante)."""
    total = 0.0
    for o in stops:
        try:
            total += abs(float(o["qty"]))
        except (KeyError, TypeError, ValueError):
            return float("inf")
    return total

# ── IBKR : import optionnel ────────────────────────────────────────────────────
# ib_async = suite maintenue d'ib_insync (archivé depuis 2024), même API.
try:
    from ib_async import (
        IB, Stock, Forex, Contract,
        MarketOrder, LimitOrder, StopOrder,
    )
    IB_AVAILABLE = True
except Exception as _e:
    IB_AVAILABLE = False
    log.warning("ib_async non disponible — IBKR désactivé (%s). pip install ib_async", _e)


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
    def close_position(self, ticker: str, qty: Optional[float] = None) -> dict: ...

    @abstractmethod
    def get_open_orders(self, ticker: str) -> list[dict]: ...

    @abstractmethod
    def place_oco_exit(self, ticker: str, qty: int, stop_price: float,
                       take_profit_price: float) -> dict: ...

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
            # GTC et non "day" : avec "day", le stop et l'objectif du bracket
            # EXPIRAIENT à la clôture du jour d'achat → positions sans aucune
            # protection chez le broker dès le lendemain (MSFT/GOOGL/ASML depuis
            # le 27/07, MSFT à +35 % bien au-delà de son objectif +16 %).
            "time_in_force": "gtc",
            "qty":           str(qty),
            "order_class":   "bracket",
            "stop_loss":     {"stop_price": str(round(stop_price, 2))},
            "take_profit":   {"limit_price": str(round(take_profit_price, 2))},
            "client_order_id": _client_order_id(ticker),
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

    def get_open_orders(self, ticker: str) -> list[dict]:
        """Ordres ouverts d'un symbole (y compris les jambes stop/objectif)."""
        orders = self._get("/v2/orders", params={"status": "open", "symbols": ticker,
                                                 "nested": "true"})
        out = []
        for o in orders or []:
            out.append(o)
            out.extend(o.get("legs") or [])
        return [o for o in out if o.get("symbol") == ticker]

    def place_oco_exit(self, ticker: str, qty: int, stop_price: float,
                       take_profit_price: float) -> dict:
        """Pose (ou repose) la protection d'une position existante : un ordre
        objectif + un ordre stop liés (l'un annule l'autre), valables jusqu'à
        annulation."""
        payload = {
            "symbol":        ticker,
            "side":          "sell",
            "type":          "limit",
            "time_in_force": "gtc",
            "qty":           str(int(qty)),
            "order_class":   "oco",
            "take_profit":   {"limit_price": str(round(take_profit_price, 2))},
            "stop_loss":     {"stop_price": str(round(stop_price, 2))},
            "client_order_id": _client_order_id(ticker, "exit"),
        }
        result = self._post("/v2/orders", payload)
        log.info(f"[ALPACA] Protection posée {ticker} ×{qty} | stop={stop_price:.2f} | "
                 f"tp={take_profit_price:.2f} | id={result.get('id', '?')}")
        return result

    def close_position(self, ticker: str, qty: Optional[float] = None) -> dict:
        """Ferme la position (ou seulement `qty` titres : la part du bot ML quand
        le symbole est aussi détenu par une autre stratégie du compte)."""
        # D'abord lever les ordres bracket qui « tiennent » la position
        self._cancel_orders_for(ticker)
        params = {"qty": str(qty)} if qty else None
        last_err = None
        for attempt in range(self.RETRY_MAX):
            try:
                r = requests.delete(
                    f"{self.base_url}/v2/positions/{ticker}",
                    headers=self._headers(),
                    params=params,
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

    # ── Ordres simples et réduction (noyau, plafond ML) ──────────────────

    def est_fractionnable(self, ticker: str) -> bool:
        """Alpaca accepte-t-il des parts fractionnaires sur ce titre ? (mis en cache)"""
        cache = self.__dict__.setdefault("_fractionnable", {})
        if ticker not in cache:
            try:
                cache[ticker] = bool(self._get(f"/v2/assets/{ticker}").get("fractionable"))  # type: ignore[union-attr]
            except Exception:
                return False                     # doute → parts entières
        return cache[ticker]

    def passer_ordre_simple(self, ticker: str, sens: str, *, notionnel: Optional[float] = None,
                            quantite: Optional[float] = None) -> dict:
        """Ordre au marché sans stop ni objectif (noyau d'allocation), valable la
        journée : en montant (parts fractionnaires) ou en quantité."""
        payload = {"symbol": ticker, "side": sens, "type": "market", "time_in_force": "day",
                   "client_order_id": _client_order_id(ticker, "noyau")}
        if notionnel is not None:
            payload["notional"] = str(round(float(notionnel), 2))
        else:
            payload["qty"] = str(quantite)
        res = self._post("/v2/orders", payload)
        log.info(f"[ALPACA] {sens.upper()} {ticker} "
                 f"{('$' + payload['notional']) if 'notional' in payload else '×' + payload['qty']} "
                 f"(noyau) | id={res.get('id', '?')}")
        return res

    def _attendre_annulation(self, ticker: str, delai_s: float = 10.0) -> bool:
        fin = time.monotonic() + delai_s
        while time.monotonic() < fin:
            try:
                if not self.get_open_orders(ticker):
                    return True
            except Exception:
                pass
            time.sleep(1)
        return False

    def reduire_position(self, ticker: str, qte_vendue: int, qte_gardee: int,
                         stop: float, take: float) -> dict:
        """Ramène une position ML à `qte_gardee` titres : annule le stop et
        l'objectif (ils tiennent toute la quantité), vend le surplus au marché,
        puis repose stop + objectif aux MÊMES prix sur la quantité restante."""
        self._cancel_orders_for(ticker)
        if not self._attendre_annulation(ticker):
            raise RuntimeError(f"{ticker} : ordres stop/objectif toujours ouverts, réduction reportée")
        vente = self._post("/v2/orders", {
            "symbol": ticker, "side": "sell", "type": "market", "time_in_force": "day",
            "qty": str(int(qte_vendue)), "client_order_id": _client_order_id(ticker, "reduc")})
        protection = None
        if qte_gardee >= 1:
            protection = self.place_oco_exit(ticker, int(qte_gardee), stop, take)
        log.info(f"[ALPACA] Réduction {ticker} : −{qte_vendue}, reste {qte_gardee} protégé")
        return {"broker": "alpaca", "status": "submitted", "vente": vente.get("id"),
                "protection": (protection or {}).get("id")}


# ── IBKR Broker ───────────────────────────────────────────────────────────────

class IBKRBroker(BrokerBase):
    """
    Broker Interactive Brokers via ib_async.
    Nécessite IB Gateway ou TWS en cours d'exécution.

    Réglages (environnement, cf. exploitation/reglages.py) :
      IB_HOST / IB_PORT / IB_CLIENT_ID   (repli : IBKR_HOST / IBKR_PORT / IBKR_CLIENT_ID)
      IB_RECONNEXION_MAX_S               attente max entre deux essais (défaut 120 s)

    Sûreté : en MODE_TRADING=paper, un compte IBKR réel (numéro ne commençant
    pas par « D ») est refusé — connexion coupée, plus aucun essai jusqu'au
    redémarrage du bot.
    """

    # Reconnexion : 5 s, 10 s, 20 s, 40 s… plafonnée (120 s par défaut). IB
    # Gateway redémarre chaque jour : le bot doit revenir vite, sans inonder les
    # journaux (une ligne au 1er échec, puis une tous les 10 essais).
    RECONNECT_BASE_S = 5
    RECONNECT_MAX_S  = 120

    def __init__(self, ib=None, horloge=time.monotonic, mode: Optional[str] = None):
        if ib is None and not IB_AVAILABLE:
            raise ImportError(
                "ib_async non installé. Exécuter : pip install ib_async\n"
                "IB Gateway ou TWS doit être actif sur le port configuré."
            )
        from exploitation import reglages
        cx = reglages.connexion_ib()
        self.host, self.port, self.client_id = cx.host, cx.port, cx.client_id
        if mode is None:
            try:
                mode = reglages.mode_trading()
            except reglages.ReglageInvalide:
                mode = "paper"                  # doute → le plus restrictif
        self.mode = mode
        self.reconnect_max_s = float(os.getenv("IB_RECONNEXION_MAX_S", "") or self.RECONNECT_MAX_S)
        self.ib        = ib if ib is not None else IB()
        self._horloge  = horloge
        self._connected = False
        self._tick_rules_cache: dict = {}   # marketRuleId → table d'incréments (ticks variables)
        self._conid_ticker: dict = {}       # conId → ticker (fiabilise la reconstruction)
        self._ticker_conid: dict = {}       # ticker → conId (retrouver SES ordres après un redémarrage)
        self._fail_count = 0
        self._next_attempt = 0.0            # horloge : pas de nouvel essai avant
        self._bad_contracts: dict[str, str] = {}   # ticker → date (contrat introuvable)
        self._deja_connecte = False
        self.perdue_depuis: Optional[float] = None  # horloge : début de la coupure en cours
        self.reconnexions = 0                        # reconnexions réussies depuis le démarrage
        self.compte_refuse: Optional[str] = None     # compte réel vu en mode paper
        self.sur_reconnexion: list = []              # rappels après chaque (re)connexion

    def connect(self) -> bool:
        """Établit (ou rétablit) la connexion à IB Gateway, essais espacés.

        Au retour, l'état est RELU chez IBKR (positions, tous les ordres ouverts)
        et les rappels `sur_reconnexion` sont appelés : le bot repart de l'état
        réel du compte, pas de sa mémoire."""
        if self._connected and self.ib.isConnected():
            return True
        now = self._horloge()
        if self._connected:                      # tombée depuis le dernier passage
            self._connected = False
            self._fail_count = 0
            self._next_attempt = 0.0
            self.perdue_depuis = now
            log.warning("[IBKR] Connexion perdue — reconnexion automatique")
        if self.compte_refuse:
            return False
        if now < self._next_attempt:
            return False
        if self.perdue_depuis is None:
            self.perdue_depuis = now
        try:
            self.ib.connect(self.host, self.port, clientId=self.client_id, timeout=10)
        except Exception as e:
            self._echec(now, f"{type(e).__name__}: {e}".rstrip(": "))
            return False
        if not self._verifier_compte(now):
            return False

        coupure = now - self.perdue_depuis if self.perdue_depuis is not None else 0.0
        self._connected = True
        self._fail_count = 0
        self._next_attempt = 0.0
        self.perdue_depuis = None
        if self._deja_connecte:
            self.reconnexions += 1
            log.info(f"[IBKR] Reconnecté à {self.host}:{self.port} après {coupure:.0f} s "
                     f"(reconnexion n°{self.reconnexions})")
        else:
            log.info(f"[IBKR] Connecté à {self.host}:{self.port} (clientId={self.client_id})")
        self._deja_connecte = True
        self._relire_etat()
        for rappel in list(self.sur_reconnexion):
            try:
                rappel()
            except Exception as e:
                log.warning(f"[IBKR] Rappel après reconnexion en échec : {e}")
        return True

    def _echec(self, now: float, raison: str) -> None:
        self._fail_count += 1
        wait = min(self.RECONNECT_BASE_S * 2 ** (self._fail_count - 1), self.reconnect_max_s)
        self._next_attempt = now + wait
        msg = (f"[IBKR] Connexion impossible ({raison}) — essai n°{self._fail_count}, "
               f"prochain dans {wait:.0f} s")
        if self._fail_count == 1 or self._fail_count % 10 == 0:
            log.error(msg)
        else:
            log.debug(msg)

    def _verifier_compte(self, now: float) -> bool:
        """Contrôle paper/réel du compte servi par la passerelle."""
        from exploitation.reglages import compte_paper, masquer_compte
        try:
            comptes = [c for c in (self.ib.managedAccounts() or []) if c]
        except Exception:
            comptes = []
        if not comptes:
            self.ib.disconnect()
            self._echec(now, "compte IBKR illisible, nature paper/réel invérifiable")
            return False
        abreges = ", ".join(masquer_compte(c) for c in comptes)
        papier = all(compte_paper(c) for c in comptes)
        if self.mode == "paper" and not papier:
            self.compte_refuse = abreges
            self.ib.disconnect()
            log.critical(f"[IBKR] Compte RÉEL détecté ({abreges}) alors que MODE_TRADING=paper "
                         f"— connexion coupée, aucun ordre IBKR jusqu'au redémarrage")
            return False
        if self.mode == "live" and papier:
            log.warning(f"[IBKR] Compte paper ({abreges}) alors que MODE_TRADING=live")
        log.info(f"[IBKR] Compte {abreges} ({'paper' if papier else 'réel'})")
        return True

    def _relire_etat(self) -> None:
        """Relit chez IBKR les positions et TOUS les ordres ouverts (y compris
        ceux passés lors d'une session précédente)."""
        try:
            ordres = self.ib.reqAllOpenOrders()
            positions = self.ib.positions()
            log.info(f"[IBKR] État relu chez IBKR : {len(positions)} position(s), "
                     f"{len(ordres)} ordre(s) ouvert(s)")
        except Exception as e:
            log.warning(f"[IBKR] Relecture de l'état impossible : {e}")

    def coupure_s(self) -> Optional[float]:
        """Durée de la coupure en cours (s), None si connecté ou jamais tenté."""
        if self.is_connected() or self.perdue_depuis is None:
            return None
        return self._horloge() - self.perdue_depuis

    def disconnect(self) -> None:
        if self._connected or self.ib.isConnected():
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
        today = datetime.now(timezone.utc).date().isoformat()
        if self._bad_contracts.get(ticker) == today:
            raise RuntimeError(f"Contrat IBKR introuvable pour {ticker} (déjà constaté aujourd'hui)")
        self._ensure_connected()
        contract = self._resolve_contract(ticker)
        qualified = self.ib.qualifyContracts(contract)
        # Contrat non résolu (ex. symbole/exchange invalide) → ne PAS envoyer un
        # ordre invalide qu'IBKR annulerait (cas SAN.PA error 200). Mémorisé pour
        # la journée : avant, l'échec se répétait à chaque cycle (119 fois).
        if not qualified or not getattr(contract, "conId", 0):
            self._bad_contracts[ticker] = today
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

        # Jambes stop/objectif en GTC : par défaut IBKR les crée « DAY » → elles
        # expiraient le soir même (même défaut que chez Alpaca).
        stop = StopOrder(exit_side, qty, stop_price)
        stop.parentId  = parent.orderId
        stop.tif       = "GTC"
        stop.transmit  = False

        tp = LimitOrder(exit_side, qty, take_profit_price)
        tp.parentId  = parent.orderId
        tp.tif       = "GTC"
        tp.transmit  = True   # dernier ordre → transmet tout le groupe

        # Marque commune « ml-entry-… » : les trois jambes sont identifiables comme
        # ordres du bot dans TWS / le portail IBKR (comme client_order_id chez Alpaca)
        ref = _client_order_id(ticker)
        for o in (parent, stop, tp):
            o.orderRef = ref

        jambes = {
            "entrée":   self.ib.placeOrder(contract, parent),
            "stop":     self.ib.placeOrder(contract, stop),
            "objectif": self.ib.placeOrder(contract, tp),
        }
        self.ib.sleep(1)   # laisser la passerelle confirmer

        # Rejet immédiat d'une jambe (prix hors tick, permission, marge…) : une
        # entrée rejetée = pas d'ordre ; un stop/objectif rejeté = position
        # potentiellement SANS protection → signalé pour repose immédiate.
        rejets = {nom: _statut(t) for nom, t in jambes.items() if _statut(t) in _STATUTS_REJET}
        if "entrée" in rejets:
            log.error(f"[IBKR] {ticker} : ordre groupé rejeté ({rejets})")
            return {"broker": "ibkr", "symbol": ticker, "side": side, "qty": qty,
                    "order_id": parent.orderId, "status": "rejected",
                    "error": f"ordre groupé rejeté par IBKR ({rejets})"}
        if rejets:
            log.critical(f"[IBKR] {ticker} : jambe(s) de protection rejetée(s) {rejets} — "
                         f"position possiblement SANS stop, repose demandée")

        log.info(
            f"[IBKR] {ib_side} {qty}×{ticker} | "
            f"stop={stop_price} | tp={take_profit_price} (arrondis au tick) | réf {ref}"
        )
        return {
            "broker":       "ibkr",
            "symbol":       ticker,
            "side":         side,
            "qty":          qty,
            "order_id":     parent.orderId,
            "stop_price":   stop_price,
            "take_profit":  take_profit_price,
            "status":       "submitted",
            "protection_incomplete": bool(rejets),
        }

    def _conid_de(self, ticker: str) -> int:
        """conId du contrat d'un ticker (mis en cache). Les ordres relus après un
        redémarrage arrivent en « SMART » sans place principale : leur nom seul
        ne redonne pas le suffixe (TTE ≠ TTE.PA). Incident du 06/11/2026 : stops
        reposés en double à chaque démarrage, annulations sans effet."""
        cid = self._ticker_conid.get(ticker)
        if cid:
            return cid
        for c, t in self._conid_ticker.items():
            if t == ticker and c:
                self._ticker_conid[ticker] = c
                return c
        contract = self._resolve_contract(ticker)
        try:
            self.ib.qualifyContracts(contract)
        except Exception as e:
            log.warning(f"[IBKR] contrat de {ticker} non résolu ({type(e).__name__})")
            return 0
        cid = int(getattr(contract, "conId", 0) or 0)
        if cid:
            self._ticker_conid[ticker] = cid
            self._conid_ticker[cid] = ticker
        return cid

    def _ordres_du_ticker(self, ticker: str) -> list:
        """Ordres ouverts d'un ticker, reconnus par conId (nom en repli)."""
        cid = self._conid_de(ticker)
        return [t for t in self.ib.openTrades()
                if (cid and getattr(t.contract, "conId", 0) == cid)
                or self._contract_to_ticker(t.contract) == ticker]

    def get_open_orders(self, ticker: str) -> list[dict]:
        """Ordres ouverts (non remplis) d'un ticker."""
        self._ensure_connected()
        return [{"id": t.order.orderId, "symbol": ticker,
                 "side": t.order.action.lower(), "type": t.order.orderType,
                 "qty": t.order.totalQuantity, "status": t.orderStatus.status}
                for t in self._ordres_du_ticker(ticker)]

    def _cancel_orders_for(self, ticker: str) -> None:
        """Annule les ordres ouverts du ticker (jambes stop/objectif GTC) : sans
        ça, une jambe restée vivante après une clôture ouvrirait une position
        inverse en se déclenchant."""
        n = 0
        for t in self._ordres_du_ticker(ticker):
            self.ib.cancelOrder(t.order)
            n += 1
        if n:
            self.ib.sleep(1)
            log.info(f"[IBKR] {n} ordre(s) ouvert(s) annulé(s) sur {ticker}")

    def place_oco_exit(self, ticker: str, qty: int, stop_price: float,
                       take_profit_price: float) -> dict:
        """Protection d'une position existante : stop + objectif liés (groupe OCA,
        l'un annule l'autre), GTC."""
        self._ensure_connected()
        contract = self._resolve_contract(ticker)
        self.ib.qualifyContracts(contract)
        stop_price = self._round_to_tick(contract, stop_price)
        take_profit_price = self._round_to_tick(contract, take_profit_price)
        group = f"ml-{ticker}-{int(time.time())}"
        ref = _client_order_id(ticker, "exit")
        orders = []
        for o in (StopOrder("SELL", qty, stop_price), LimitOrder("SELL", qty, take_profit_price)):
            o.tif, o.ocaGroup, o.ocaType, o.orderRef = "GTC", group, 1, ref
            self.ib.placeOrder(contract, o)
            orders.append(o.orderId)
        self.ib.sleep(1)
        log.info(f"[IBKR] Protection posée {ticker} ×{qty} | stop={stop_price} | tp={take_profit_price}")
        return {"broker": "ibkr", "symbol": ticker, "order_ids": orders}

    def close_position(self, ticker: str, qty: Optional[float] = None) -> dict:
        self._ensure_connected()
        positions = self.get_positions()
        # get_positions renvoie le ticker reconstruit (MC.PA, EURUSD=X) → match direct
        pos = next((p for p in positions if p["symbol"] == ticker), None)
        if not pos:
            raise ValueError(f"Position {ticker} introuvable dans IBKR")

        self._cancel_orders_for(ticker)
        contract = self._resolve_contract(ticker)
        self.ib.qualifyContracts(contract)
        held  = abs(int(pos["qty"]))
        qty   = min(int(qty), held) if qty else held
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

    # ── Noyau d'allocation : devise, contrats, ordres simples ────────────

    def devise_base(self) -> Optional[str]:
        """Devise de base du compte (celle de NetLiquidation), ex. « EUR »."""
        self._ensure_connected()
        for item in self.ib.accountSummary():
            if item.tag == "NetLiquidation" and getattr(item, "currency", ""):
                return str(item.currency)
        return None

    def verifier_contrats(self, tickers: list[str]) -> dict[str, Optional[str]]:
        """qualifyContracts sur chaque ligne : {ticker: None si résolu, sinon raison}.
        Les conId résolus fiabilisent ensuite la lecture des positions."""
        self._ensure_connected()
        out: dict[str, Optional[str]] = {}
        for t in tickers:
            c = self._resolve_contract(t)
            try:
                q = self.ib.qualifyContracts(c)
                ok = bool(q) and bool(getattr(c, "conId", 0))
            except Exception as e:
                out[t] = f"erreur {type(e).__name__}"
                continue
            if ok:
                self._conid_ticker[c.conId] = t
                out[t] = None
            else:
                out[t] = "contrat non résolu"
        return out

    def passer_ordre_simple(self, ticker: str, sens: str, quantite: int) -> dict:
        """Ordre au marché sans stop ni objectif (noyau d'allocation), parts entières."""
        self._ensure_connected()
        contract = self._resolve_contract(ticker)
        qualified = self.ib.qualifyContracts(contract)
        if not qualified or not getattr(contract, "conId", 0):
            raise RuntimeError(f"Contrat IBKR non résolu pour {ticker}")
        self._conid_ticker[contract.conId] = ticker
        ordre = MarketOrder(sens.upper(), int(quantite))
        ordre.tif = "DAY"
        ordre.orderRef = _client_order_id(ticker, "noyau")
        trade = self.ib.placeOrder(contract, ordre)
        self.ib.sleep(1)
        statut = _statut(trade)
        if statut in _STATUTS_REJET:
            log.error(f"[IBKR] {sens.upper()} {quantite}×{ticker} rejeté ({statut})")
            return {"broker": "ibkr", "symbol": ticker, "status": "rejected",
                    "error": f"ordre rejeté par IBKR ({statut})"}
        log.info(f"[IBKR] {sens.upper()} {quantite}×{ticker} (noyau) | réf {ordre.orderRef}")
        return {"broker": "ibkr", "symbol": ticker, "status": "submitted",
                "order_id": ordre.orderId, "qty": int(quantite)}

    def reduire_position(self, ticker: str, qte_vendue: int, qte_gardee: int,
                         stop: float, take: float) -> dict:
        """Ramène une position ML à `qte_gardee` titres : annule stop/objectif,
        vend le surplus au marché, repose stop + objectif (mêmes prix) sur le reste."""
        self._ensure_connected()
        self._cancel_orders_for(ticker)
        contract = self._resolve_contract(ticker)
        self.ib.qualifyContracts(contract)
        vente = MarketOrder("SELL", int(qte_vendue))
        vente.orderRef = _client_order_id(ticker, "reduc")
        self.ib.placeOrder(contract, vente)
        self.ib.sleep(1)
        if qte_gardee >= 1:
            self.place_oco_exit(ticker, int(qte_gardee), stop, take)
        log.info(f"[IBKR] Réduction {ticker} : −{qte_vendue}, reste {qte_gardee} protégé")
        return {"broker": "ibkr", "status": "submitted"}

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
        try:                                          # jours fériés Euronext
            from ml import market_calendar as mcal
            if not mcal.is_session_day(mcal.VENUES["XPAR"], paris.date()):
                return False
        except Exception:
            pass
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

    # Protection reposée récemment mais toujours invisible chez le courtier :
    # on ne recommence pas avant ce délai (pas de boucle annuler / reposer)
    REPOSE_RECENTE_S = 6 * 3600

    def __init__(self):
        self._alpaca: Optional[AlpacaBroker] = None
        self._ibkr:   Optional[IBKRBroker]   = None
        self._reposes: dict[str, float] = {}     # ticker → horloge de la dernière repose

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

    def attendre(self, secondes: float) -> None:
        """Pause qui laisse ib_async traiter ses messages pendant l'attente
        (exécutions, perte de connexion) — time.sleep le bloquait."""
        if self._ibkr is not None and self._ibkr.is_connected():
            try:
                self._ibkr.ib.sleep(secondes)
                return
            except Exception as e:
                log.debug(f"[IBKR] attente interrompue ({e})")
        time.sleep(secondes)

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

        # Interrupteur d'arrêt : aucune nouvelle entrée, quel que soit l'appelant
        from exploitation import interrupteur
        arret = interrupteur.raison_arret()
        if arret and not dry_run:
            log.warning(f"[ENGINE] Entrée {order.ticker} refusée — interrupteur d'arrêt actif ({arret})")
            return {"symbol": order.ticker, "ticker": order.ticker, "status": "refuse_arret",
                    "error": f"interrupteur d'arrêt actif ({arret})"}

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
                "error":        raw.get("error"),
                "protection_incomplete": bool(raw.get("protection_incomplete")),
                "timestamp":    datetime.now(timezone.utc).isoformat(),
                "kelly_f":      order.kelly_f,
                "risk_pct":     order.risk_pct,
            }

        self._log_trade(result)
        return result

    def close_position(self, ticker: str, dry_run: bool = False,
                       qty: Optional[float] = None, reason: str = "") -> dict:
        """Ferme une position via le broker approprié (seulement `qty` titres si
        précisé : la part du bot ML)."""
        broker = self.route(ticker)
        broker_name = "alpaca" if isinstance(broker, AlpacaBroker) else "ibkr"

        if dry_run:
            log.info(f"[ENGINE] CLOSE {ticker}{f' ×{qty}' if qty else ''} [DRY RUN]")
            return {"symbol": ticker, "status": "simulated", "broker": broker_name}

        result = broker.close_position(ticker, qty=qty)
        self._log_trade({
            "symbol": ticker, "side": "close", "qty": qty,
            "broker": broker_name, "reason": reason,
            "status": (result or {}).get("status", "submitted"),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        return result

    def ensure_protection(self, entry: dict, dry_run: bool = False) -> str:
        """Vérifie qu'une position du bot a bien son STOP chez le courtier (un
        objectif seul ne protège de rien) pour toute sa quantité ; sinon repose
        stop + objectif liés (ordres expirés, jambe rejetée, position reprise).

        Returns:
            "ok" (protégée) | "placed" | "dry_run" | "skipped" |
            "invisible" (reposée il y a moins de 6 h mais toujours pas vue)
        """
        ticker = entry.get("ticker", "")
        stop, take = float(entry.get("stop") or 0), float(entry.get("take") or 0)
        qty = int(float(entry.get("qty") or 0))
        if not ticker or qty < 1 or stop <= 0 or take <= 0:
            return "skipped"
        broker = self.route(ticker)
        open_orders = broker.get_open_orders(ticker)
        exits = [o for o in open_orders if str(o.get("side", "")).lower() == "sell"]
        stops = [o for o in exits if _est_un_stop(o)]
        couvert = _quantite_couverte(stops) if stops else 0.0
        # plusieurs stops qui couvrent plus que la position = doublons (un stop
        # unique plus large que le registre peut venir d'un registre en retard
        # sur le courtier : on n'y touche pas)
        trop = len(stops) > 1 and math.isfinite(couvert) and couvert > qty
        if stops and couvert >= qty and not trop:
            return "ok"
        if trop:
            # plus de stops que de titres : un déclenchement vendrait à découvert
            log.warning(f"[ENGINE] {ticker} : stops sur {couvert:g} titres pour {qty} détenus — "
                        f"protection remise à une seule paire")
        if dry_run:
            log.info(f"[ENGINE] {ticker} sans stop complet — stop/objectif à reposer [DRY RUN]")
            return "dry_run"
        derniere = self._reposes.get(ticker)
        if not trop and derniere is not None and time.monotonic() - derniere < self.REPOSE_RECENTE_S:
            return "invisible"
        if exits:
            # objectif seul ou stop partiel : on repart d'une protection complète
            # (sinon deux ordres de vente pourraient vendre plus que la position)
            broker._cancel_orders_for(ticker)
        broker.place_oco_exit(ticker, qty, stop, take)
        self._reposes[ticker] = time.monotonic()
        return "placed"

    def ordre_simple(self, ticker: str, sens: str, *, quantite: Optional[float] = None,
                     notionnel: Optional[float] = None, dry_run: bool = False) -> dict:
        """Ordre au marché du noyau d'allocation (sans stop). Alpaca : montant
        (fractionnaire) ou quantité ; IBKR : quantité entière. Un ACHAT est refusé
        tant que l'interrupteur d'arrêt est actif (comme toute entrée)."""
        broker = self.route(ticker)
        nom = "alpaca" if isinstance(broker, AlpacaBroker) else "ibkr"
        if sens == "buy" and not dry_run:
            from exploitation import interrupteur
            arret = interrupteur.raison_arret()
            if arret:
                return {"broker": nom, "symbol": ticker, "status": "refuse_arret",
                        "error": f"interrupteur d'arrêt actif ({arret})"}
        if dry_run:
            return {"broker": nom, "symbol": ticker, "status": "simulated",
                    "qty": quantite, "notional": notionnel}
        if nom == "alpaca":
            res = broker.passer_ordre_simple(ticker, sens, notionnel=notionnel, quantite=quantite)
        else:
            res = broker.passer_ordre_simple(ticker, sens, int(quantite or 0))
        res.setdefault("status", "submitted")
        self._log_trade({"symbol": ticker, "side": sens, "qty": quantite, "notional": notionnel,
                         "broker": nom, "reason": "noyau", "status": res.get("status"),
                         "order_id": res.get("id", res.get("order_id")),
                         "timestamp": datetime.now(timezone.utc).isoformat()})
        return res

    def reduire_position(self, entry: dict, qte_vendue: int, dry_run: bool = False) -> dict:
        """Réduction d'une position ML au plafond (vente partielle + protection
        reposée aux mêmes prix sur la quantité restante)."""
        ticker = entry["ticker"]
        garde = int(float(entry.get("qty") or 0)) - int(qte_vendue)
        if dry_run:
            log.info(f"[ENGINE] Réduction {ticker} −{qte_vendue} (reste {garde}) [DRY RUN]")
            return {"symbol": ticker, "status": "simulated"}
        broker = self.route(ticker)
        res = broker.reduire_position(ticker, int(qte_vendue), garde,
                                      float(entry.get("stop") or 0), float(entry.get("take") or 0))
        self._reposes[ticker] = time.monotonic()
        self._log_trade({"symbol": ticker, "side": "sell", "qty": int(qte_vendue),
                         "broker": res.get("broker"), "reason": "reduction_plafond",
                         "status": res.get("status"),
                         "timestamp": datetime.now(timezone.utc).isoformat()})
        return res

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
