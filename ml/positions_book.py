"""
ml/positions_book.py — Registre des positions OUVERTES PAR LE BOT ML
====================================================================
Le compte Alpaca est partagé (bot ML, DCA passif, allocateur, ancien système à
règles). Sans registre, le bot appliquait son stop −8 % à TOUTES les positions du
compte (il a tenté 7 fois de vendre VRT, qui n'était pas à lui) et ne savait pas
depuis quand il détenait les siennes (pas de sortie à 20 jours possible).

Le registre (data/ml_positions.json, écriture atomique) mémorise pour chaque
position ML : broker, quantité, prix d'entrée, stop, objectif, date d'entrée.
  - add()       : après un ordre d'entrée accepté
  - remove()    : après une clôture par le bot
  - reconcile() : à chaque cycle, retire ce que le broker a déjà fermé (stop ou
                  objectif déclenché chez lui) et aligne les quantités
  - bootstrap() : première mise en service — retrouve les positions ML encore
                  ouvertes à partir du journal d'ordres logs/ml_trades.json
"""

from __future__ import annotations

import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger("positions_book")

ROOT = Path(__file__).resolve().parent.parent
from exploitation import chemins as _chemins  # noqa: E402
BOOK_FILE = _chemins.DONNEES / "ml_positions.json"
ML_TRADES_FILE = _chemins.JOURNAUX / "ml_trades.json"

_LIVE_ENTRY_STATUSES = {"submitted", "accepted", "new", "filled", "pending_new",
                        "partially_filled", "executed"}


class PositionsBook:
    def __init__(self, path: Path | str | None = None):
        # Résolu à l'appel (et non à la définition) : les tests redirigent BOOK_FILE
        self.path = Path(path) if path else BOOK_FILE
        self._data: dict[str, dict] = {}
        self._loaded = False

    # ── Persistance ─────────────────────────────────────────────────────────

    def exists(self) -> bool:
        return self.path.exists()

    def load(self) -> dict[str, dict]:
        self._data = {}
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = {str(k): dict(v) for k, v in raw.items()
                                  if isinstance(v, dict)}
            except (OSError, ValueError) as e:
                # Fichier corrompu : on le met de côté (jamais d'écrasement muet)
                bad = self.path.with_suffix(".corrompu.json")
                try:
                    shutil.copy2(self.path, bad)
                except OSError:
                    pass
                log.error(f"Registre ML illisible ({e}) — copie dans {bad.name}, "
                          f"repart vide (reconcile/bootstrap le reconstruiront)")
        self._loaded = True
        return self._data

    def save(self) -> None:
        from safe_json import dump_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        dump_atomic(self.path, self._data, indent=2)

    def _ensure(self) -> None:
        if not self._loaded:
            self.load()

    # ── Accès ───────────────────────────────────────────────────────────────

    def tickers(self) -> set[str]:
        self._ensure()
        return set(self._data)

    def get(self, ticker: str) -> Optional[dict]:
        self._ensure()
        return self._data.get(ticker)

    def items(self) -> list[tuple[str, dict]]:
        self._ensure()
        return list(self._data.items())

    def __len__(self) -> int:
        self._ensure()
        return len(self._data)

    # ── Mutations ───────────────────────────────────────────────────────────

    def add(self, ticker: str, *, broker: str, qty: float, entry_price: float,
            stop: float, take: float, entry_date: str, order_id: str = "",
            source: str = "ml", modele: str = "xgb") -> dict:
        self._ensure()
        entry = {
            "ticker": ticker, "broker": broker, "qty": float(qty),
            "qty_commandee": float(qty),
            "entry_price": float(entry_price), "stop": float(stop),
            "take": float(take), "entry_date": str(entry_date)[:10],
            "order_id": str(order_id), "source": source, "modele": str(modele),
            "opened_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self._data[ticker] = entry
        self.save()
        return entry

    def maj(self, ticker: str, **champs) -> Optional[dict]:
        """Met à jour des champs d'une entrée (quantité après réduction, modèle…)."""
        self._ensure()
        e = self._data.get(ticker)
        if e is None:
            return None
        e.update(champs)
        self.save()
        return e

    @staticmethod
    def modele_de(entry: dict) -> str:
        """Modèle propriétaire d'une position (« xgb » pour les entrées d'avant le champ)."""
        return str(entry.get("modele") or "xgb")

    def remove(self, ticker: str) -> Optional[dict]:
        self._ensure()
        entry = self._data.pop(ticker, None)
        if entry is not None:
            self.save()
        return entry

    def reconcile(self, broker_positions: list[dict],
                  brokers_ok: Optional[set[str]] = None) -> list[dict]:
        """Aligne le registre sur les positions réelles des brokers.

        Args:
            broker_positions : positions normalisées {symbol, qty, broker, …}
            brokers_ok       : brokers lus AVEC SUCCÈS ce cycle (défaut : alpaca +
                               ceux présents dans broker_positions). Une position
                               d'un broker non lu (IBKR éteint) n'est jamais retirée.
        Returns:
            Entrées retirées (positions fermées côté broker : stop/objectif).
        """
        self._ensure()
        held = {p.get("symbol"): p for p in broker_positions if p.get("symbol")}
        if brokers_ok is None:
            brokers_ok = {"alpaca"} | {p.get("broker") for p in broker_positions}
        removed, changed = [], False
        for t, e in list(self._data.items()):
            pos = held.get(t)
            if pos is None:
                if e.get("broker", "alpaca") in brokers_ok:
                    removed.append(self._data.pop(t))
                    changed = True
                continue
            bqty = abs(float(pos.get("qty", 0) or 0))
            if bqty <= 0:
                removed.append(self._data.pop(t))
                changed = True
            elif bqty < float(e.get("qty", 0)):
                e["qty"] = bqty            # clôture partielle chez le broker
                changed = True
            elif bqty > float(e.get("qty", 0)) and bqty <= float(e.get("qty_commandee") or 0):
                e["qty"] = bqty            # reste d'un remplissage partiel arrivé après coup
                changed = True
        if changed:
            self.save()
        return removed

    def bootstrap(self, broker_positions: list[dict], risk_manager=None,
                  trades_file: Path | str | None = None) -> list[str]:
        """Première mise en service : reprend les positions ML encore ouvertes.

        Une position est reconnue comme ML si le journal du moteur d'exécution
        contient un ACHAT RÉEL (pas dry-run) de ce symbole par le bot, d'une
        quantité ≤ à celle détenue. Date, stop et objectif viennent de cet ordre.
        """
        self._ensure()
        try:
            trades = json.loads(Path(trades_file or ML_TRADES_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            trades = []
        buys: dict[str, dict] = {}
        for tr in trades if isinstance(trades, list) else []:
            if tr.get("dry_run") or str(tr.get("side", "")).lower() != "buy":
                continue
            if tr.get("reason") == "noyau":     # achat du noyau d'allocation, pas du ML
                continue
            if str(tr.get("status", "")).lower() not in _LIVE_ENTRY_STATUSES:
                continue
            sym = tr.get("symbol") or tr.get("ticker")
            ts = str(tr.get("timestamp", ""))
            if sym and ts > str(buys.get(sym, {}).get("timestamp", "")):
                buys[sym] = tr

        adopted = []
        for p in broker_positions:
            sym = p.get("symbol")
            tr = buys.get(sym)
            if not sym or tr is None or sym in self._data:
                continue
            bqty = abs(float(p.get("qty", 0) or 0))
            tqty = float(tr.get("qty", 0) or 0)
            if bqty <= 0 or tqty <= 0 or tqty > bqty + 1e-9:
                continue
            entry_px = float(p.get("avg_entry_price") or tr.get("entry_price") or 0)
            stop = float(tr.get("stop_loss") or 0)
            take = float(tr.get("take_profit") or 0)
            if (not stop or not take) and risk_manager is not None and entry_px > 0:
                stop = risk_manager.stop_loss_price(entry_px)
                take = risk_manager.take_profit_price(entry_px, stop)
            self._data[sym] = {
                "ticker": sym, "broker": tr.get("broker") or p.get("broker", "alpaca"),
                "qty": tqty, "entry_price": entry_px, "stop": stop, "take": take,
                "entry_date": str(tr.get("timestamp", ""))[:10],
                "order_id": str(tr.get("order_id", "")), "source": "bootstrap",
                "opened_at": str(tr.get("timestamp", "")),
            }
            adopted.append(sym)
        self.save()
        if adopted:
            log.info(f"Registre ML initialisé — positions ML reprises : {', '.join(sorted(adopted))}")
        return adopted
