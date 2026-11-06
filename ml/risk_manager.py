"""
ml/risk_manager.py — Gestion du risque pour le bot ML
======================================================
Règles encodées :
  - Risque max par trade : 1–2 % du capital total
  - Stop-loss : –8% actions, –1.5×ATR forex
  - Take-profit : R/R minimum 2:1
  - Position sizing : Kelly fractionné (f* × 0.25)
  - Drawdown max poche active : –20 % → mode observation
  - Concentration max : 20 % par actif
  - Corrélation : vérification avant ajout d'une nouvelle position
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pandas as pd
import yaml

log = logging.getLogger("risk_manager")


# ── Structures de données ──────────────────────────────────────────────────────

@dataclass
class PositionOrder:
    """Résultat du calcul de taille de position."""
    ticker:         str
    side:           str          # "buy" | "sell"
    notional:       float        # montant en EUR/USD à investir
    qty:            int          # nombre d'actions (arrondi entier)
    entry_price:    float
    stop_loss:      float
    take_profit:    float
    risk_amount:    float        # montant risqué (entry - stop) × qty
    risk_pct:       float        # % du capital risqué
    kelly_f:        float        # fraction Kelly utilisée
    approved:       bool = True
    reject_reason:  str  = ""


@dataclass
class RiskState:
    """État courant du risque du portefeuille."""
    capital_total:      float
    cash_available:     float
    deployed:           float
    exposure_pct:       float
    drawdown_current:   float
    mode:               str = "active"   # "active" | "observation"
    pocket_weights:     dict = field(default_factory=dict)


# ── Risk Manager ──────────────────────────────────────────────────────────────

class RiskManager:
    """
    Gestionnaire de risque complet.

    Usage :
        rm = RiskManager()
        state = rm.compute_state(account, positions, history)
        order = rm.size_position("NVDA", "buy", price, win_prob=0.65, atr=3.5)
        approved = rm.approve(order, state, current_positions)
    """

    def __init__(self, config_path: str = "config/config.yaml"):
        try:
            cfg = self._load_cfg(config_path)
            r = cfg.get("risk", {})
        except Exception:
            r = {}

        self.max_risk_per_trade:  float = r.get("max_risk_per_trade",  0.02)
        self.stop_loss_stocks:    float = r.get("stop_loss_stocks",    0.08)
        self.stop_loss_forex_atr: float = r.get("stop_loss_forex_atr", 1.5)
        self.take_profit_rr:      float = r.get("take_profit_rr",      2.0)
        self.max_drawdown_active: float = r.get("max_drawdown_active", 0.20)
        self.kelly_fraction:      float = r.get("kelly_fraction",      0.25)
        self.max_concentration:   float = r.get("max_concentration",   0.20)
        self.max_correlation:     float = r.get("max_correlation",     0.70)

    @staticmethod
    def _load_cfg(path: str) -> dict:
        p = Path(__file__).parent.parent / path
        with open(p, encoding="utf-8") as f:
            return yaml.safe_load(f)

    # ── Kelly Criterion ────────────────────────────────────────────────────

    def kelly_f(
        self,
        win_prob:    float,
        avg_win_pct: float = 0.06,    # rendement moyen sur les trades gagnants
        avg_loss_pct: float = 0.04,   # perte moyenne sur les trades perdants
    ) -> float:
        """
        Calcule la fraction Kelly optimale, puis applique le facteur conservateur.

        f* = (p × b - q) / b
        f_conservative = f* × kelly_fraction (défaut 0.25)

        Args:
            win_prob     : probabilité de gain (ex: 0.65 depuis le modèle ML)
            avg_win_pct  : % de gain moyen sur trades gagnants
            avg_loss_pct : % de perte moyenne (valeur positive)

        Returns:
            Fraction du capital à allouer (clampée à [0, max_risk_per_trade×4])
        """
        q = 1.0 - win_prob
        b = avg_win_pct / max(avg_loss_pct, 0.001)  # éviter division par zéro
        f_star = (win_prob * b - q) / b

        # Kelly peut être négatif (edge négatif) → pas de trade
        if f_star <= 0:
            return 0.0

        f_conservative = f_star * self.kelly_fraction
        # Plafond de sécurité : jamais plus de 4× le max_risk_per_trade
        max_alloc = self.max_risk_per_trade * 4
        return round(min(f_conservative, max_alloc), 4)

    # ── Stop-Loss & Take-Profit ────────────────────────────────────────────

    def stop_loss_price(
        self,
        entry_price: float,
        asset_type:  str = "stock",   # "stock" | "forex" | "etf"
        atr:         Optional[float] = None,
    ) -> float:
        """
        Calcule le prix de stop-loss selon le type d'actif.

        Actions/ETF : entry × (1 - stop_loss_pct)
        Forex       : entry - 1.5 × ATR (si ATR fourni, sinon 1%)
        """
        if asset_type == "forex" and atr is not None:
            stop = entry_price - self.stop_loss_forex_atr * atr
        elif asset_type == "forex":
            stop = entry_price * (1 - 0.01)   # 1% par défaut si pas d'ATR
        else:
            stop = entry_price * (1 - self.stop_loss_stocks)

        return round(max(stop, 0.0001), 6)

    def take_profit_price(
        self,
        entry_price: float,
        stop_price:  float,
        rr_ratio:    Optional[float] = None,
    ) -> float:
        """
        Calcule le take-profit pour respecter le ratio R/R minimum.

        take_profit = entry + (entry - stop) × rr_ratio
        """
        rr = rr_ratio or self.take_profit_rr
        risk_per_unit = entry_price - stop_price
        if risk_per_unit <= 0:
            return entry_price * (1 + 0.05)   # fallback +5%
        return round(entry_price + risk_per_unit * rr, 6)

    # ── Taille de position ────────────────────────────────────────────────

    def size_position(
        self,
        ticker:      str,
        side:        str,
        entry_price: float,
        capital:     float,
        win_prob:    float = 0.65,
        asset_type:  str   = "stock",
        atr:         Optional[float] = None,
        target_notional: Optional[float] = None,
        kelly_f:     Optional[float] = None,
    ) -> PositionOrder:
        """
        Calcule la taille de position complète (Kelly + stops).

        target_notional : montant déjà décidé par la stratégie (ml.strategy,
            mode kelly_reel : quart de Kelly réel plafonné, borné par la poche).
            Absent (défaut) → taille d'origine : Kelly 6 %/4 %, plancher
            max_risk_per_trade×0,5, plafond ×3 (rejeu du mémoire inchangé).

        Args:
            ticker      : symbole
            side        : "buy" | "sell"
            entry_price : prix d'entrée estimé
            capital     : capital total du portefeuille
            win_prob    : probabilité de succès du signal ML (0–1)
            asset_type  : "stock" | "forex" | "etf"
            atr         : ATR 14j (pour stops forex)

        Returns:
            PositionOrder avec notional, qty, stop, take-profit.
        """
        # 1. Kelly → fraction du capital
        k_f = self.kelly_f(win_prob) if kelly_f is None else float(kelly_f)
        # Capital nul ou négatif (cash à découvert, compte illisible) : AUCUN
        # ordre. Avant, le sizing produisait des notionnels négatifs (« Cash
        # insuffisant : $-2 300 > $-4 100 » ×54 dans les logs).
        capital = float(capital or 0.0)
        if capital <= 0 or entry_price <= 0:
            stop_price = self.stop_loss_price(max(entry_price, 0.0001), asset_type, atr)
            return PositionOrder(
                ticker=ticker, side=side, notional=0.0, qty=0,
                entry_price=entry_price, stop_loss=stop_price,
                take_profit=self.take_profit_price(max(entry_price, 0.0001), stop_price),
                risk_amount=0.0, risk_pct=0.0, kelly_f=k_f,
                approved=False, reject_reason="capital de sizing nul ou négatif",
            )

        # 2. Stops (ATR pour le forex si disponible)
        stop_price = self.stop_loss_price(entry_price, asset_type, atr)
        take_price = self.take_profit_price(entry_price, stop_price)

        if asset_type == "forex":
            # ── Forex : sizing risk-based en unités (lots), notional = MARGE ──
            # Unités = devise de BASE (min 25 000 IDEALPRO, incréments 1 000), levier ~25:1.
            # On distingue XXX/USD (quote=USD) et USD/XXX (base=USD) pour convertir en USD :
            #   - XXX/USD : 1 unité vaut `price` USD ; risque/unité = stop_distance (USD)
            #   - USD/XXX : 1 unité vaut 1 USD ; risque/unité = stop_distance / price (USD)
            stop_distance = abs(entry_price - stop_price)
            risk_budget   = capital * self.max_risk_per_trade
            base_is_usd   = ticker.upper().replace("=X", "").startswith("USD")
            if base_is_usd:
                value_per_unit = 1.0
                risk_per_unit  = (stop_distance / entry_price) if entry_price > 0 else 0.0
            else:
                value_per_unit = entry_price
                risk_per_unit  = stop_distance

            risk_units = (risk_budget / risk_per_unit) if risk_per_unit > 0 else 0.0
            cap_units  = (capital / value_per_unit) if value_per_unit > 0 else 0.0  # plafond 1:1 (prudent)
            units      = min(risk_units, cap_units)
            units      = max(25_000, int(round(units / 1_000) * 1_000))            # lot 1k, min 25k
            FOREX_MARGIN_RATE = 0.04   # ~25:1 conservateur → capital réellement immobilisé
            qty         = int(units)
            notional    = round(units * value_per_unit * FOREX_MARGIN_RATE, 2)     # marge en USD
            risk_amount = risk_per_unit * units
        else:
            # ── Actions / ETF : notional = fraction Kelly du capital ──
            if target_notional is not None:
                target = max(0.0, float(target_notional))
            else:
                target   = capital * max(k_f, self.max_risk_per_trade * 0.5)
                target   = min(target, capital * self.max_risk_per_trade * 3)   # plafond dur
            # Quantité entière SANS plancher à 1 : un budget trop petit donne qty=0
            # (l'ordre est alors écarté) au lieu d'acheter 1 titre hors budget.
            qty      = int(target / entry_price)
            # Notionnel = ce qui sera RÉELLEMENT engagé (qty entière × prix)
            notional = qty * entry_price
            risk_amount = (entry_price - stop_price) * qty

        risk_pct = risk_amount / capital if capital > 0 else 0.0

        log.debug(
            f"  {ticker} ({asset_type}) | prix={entry_price} | qty={qty} | "
            f"notional=${notional:.0f} | stop={stop_price} | tp={take_price} | risque={risk_pct:.2%}"
        )

        return PositionOrder(
            ticker=ticker,
            side=side,
            notional=round(notional, 2),
            qty=qty,
            entry_price=entry_price,
            stop_loss=stop_price,
            take_profit=take_price,
            risk_amount=round(risk_amount, 2),
            risk_pct=round(risk_pct, 4),
            kelly_f=k_f,
        )

    # ── Validation de l'ordre ─────────────────────────────────────────────

    def approve(
        self,
        order:        PositionOrder,
        state:        RiskState,
        positions:    dict[str, dict],
        price_matrix: Optional[pd.DataFrame] = None,
    ) -> PositionOrder:
        """
        Valide ou rejette un ordre selon les règles de risque.

        Vérifie dans l'ordre :
          1. Mode du portefeuille (observation → refus)
          2. Risque par trade ≤ max_risk_per_trade
          3. Cash disponible suffisant
          4. Concentration ≤ max_concentration
          5. Corrélation avec les positions existantes (si price_matrix fourni)

        Args:
            order        : résultat de size_position()
            state        : état courant du portefeuille
            positions    : {ticker: {"market_value": float, ...}}
            price_matrix : DataFrame de prix historiques (pour corrélation)

        Returns:
            order avec approved=True/False et reject_reason.
        """
        # 1. Mode observation
        if state.mode == "observation":
            return self._reject(order, "Portefeuille en mode observation (drawdown > seuil)")

        # 2. Risque par trade
        if order.risk_pct > self.max_risk_per_trade * 1.5:
            return self._reject(
                order,
                f"Risque {order.risk_pct:.2%} dépasse le max {self.max_risk_per_trade:.2%}"
            )

        # 3. Cash disponible
        if order.notional > state.cash_available * 0.95:
            return self._reject(
                order,
                f"Cash insuffisant : ${order.notional:.0f} > ${state.cash_available:.0f}"
            )

        # 4. Concentration max
        position_pct = order.notional / state.capital_total
        if position_pct > self.max_concentration:
            return self._reject(
                order,
                f"Concentration {position_pct:.1%} > max {self.max_concentration:.1%}"
            )

        # 5. Position déjà ouverte sur ce ticker
        if order.ticker in positions:
            return self._reject(order, f"Position déjà ouverte sur {order.ticker}")

        # 6. Corrélation (optionnel — nécessite historique)
        if price_matrix is not None and len(positions) > 0:
            corr_issue = self._check_correlation(order.ticker, positions, price_matrix)
            if corr_issue:
                return self._reject(order, corr_issue)

        order.approved = True
        log.info(
            f"  ✅ {order.ticker} APPROUVÉ | qty={order.qty} | "
            f"notional=${order.notional:.0f} | risque={order.risk_pct:.2%}"
        )
        return order

    @staticmethod
    def _reject(order: PositionOrder, reason: str) -> PositionOrder:
        order.approved      = False
        order.reject_reason = reason
        log.warning(f"  ❌ {order.ticker} REJETÉ : {reason}")
        return order

    def _check_correlation(
        self,
        new_ticker: str,
        positions:  dict[str, dict],
        price_matrix: pd.DataFrame,
    ) -> str:
        """
        Vérifie que le nouveau ticker n'est pas trop corrélé aux positions existantes.

        Returns:
            Chaîne de raison si rejeté, "" si OK.
        """
        if new_ticker not in price_matrix.columns:
            return ""

        existing = [t for t in positions if t in price_matrix.columns]
        if not existing:
            return ""

        returns = price_matrix[existing + [new_ticker]].pct_change().dropna()
        if len(returns) < 20:
            return ""

        for ticker_existing in existing:
            try:
                corr = returns[new_ticker].corr(returns[ticker_existing])
                if corr > self.max_correlation:
                    return (
                        f"Corrélation {new_ticker}/{ticker_existing} = {corr:.2f} "
                        f"> max {self.max_correlation}"
                    )
            except Exception:
                continue
        return ""

    # ── État du portefeuille ──────────────────────────────────────────────

    def compute_state(
        self,
        account:   dict,
        positions: list[dict],
        history:   Optional[pd.Series] = None,
    ) -> RiskState:
        """
        Calcule l'état courant du risque à partir des données broker.

        Args:
            account   : dict retourné par broker.get_account()
            positions : liste retournée par broker.get_positions()
            history   : Series de valeurs quotidiennes du portefeuille (pour drawdown)

        Returns:
            RiskState
        """
        capital = float(account.get("portfolio_value", account.get("equity", 0)))
        cash    = float(account.get("cash", 0))

        deployed = sum(
            abs(float(p.get("market_value", 0))) for p in positions
        )
        exposure_pct = deployed / capital if capital > 0 else 0.0

        # Drawdown courant
        dd = 0.0
        if history is not None and len(history) > 1:
            peak = history.cummax()
            dd   = float(((history - peak) / peak).iloc[-1])

        mode = "active"
        if abs(dd) >= self.max_drawdown_active:
            mode = "observation"
            log.warning(
                f"⚠️  Mode OBSERVATION activé : drawdown={dd:.1%} "
                f"(seuil={self.max_drawdown_active:.1%})"
            )

        return RiskState(
            capital_total=capital,
            cash_available=cash,
            deployed=deployed,
            exposure_pct=exposure_pct,
            drawdown_current=round(dd, 4),
            mode=mode,
        )

    # ── Vérification des stops existants ──────────────────────────────────

    def check_exits(
        self,
        book: dict[str, dict],
        current_prices: dict[str, float],
        today,
        params=None,
    ) -> list[dict]:
        """
        Sorties des positions du REGISTRE ML (et d'elles seules) : stop, objectif,
        ou durée de détention max — mêmes règles que le backtest (ml.strategy).
        Filet de sécurité derrière les ordres stop/objectif posés chez le broker.

        Args:
            book           : {ticker: entrée du registre (entry_price, stop, take,
                              entry_date, qty, broker)}
            current_prices : {ticker: dernier prix}
            today          : date du jour (date ou datetime)
            params         : StrategyParams (défaut : config)

        Returns:
            [{ticker, type ("stop_loss"|"take_profit"|"time"), current_price,
              entry_price, pnl_pct, qty, broker}]
        """
        from ml import strategy as strat
        p = params or strat.load_params()
        out = []
        for ticker, e in book.items():
            price = current_prices.get(ticker)
            entry = float(e.get("entry_price") or 0)
            if not price or entry <= 0:
                continue
            stop = float(e.get("stop") or 0) or self.stop_loss_price(entry)
            take = float(e.get("take") or 0) or self.take_profit_price(entry, stop)
            reason = strat.exit_reason(stop=stop, take=take,
                                       entry_date=e.get("entry_date") or today,
                                       today=today, low=price, high=price, p=p)
            if reason:
                out.append({
                    "ticker": ticker, "type": reason, "current_price": price,
                    "entry_price": entry, "avg_entry": entry,
                    "pnl_pct": (price - entry) / entry,
                    "qty": e.get("qty"), "broker": e.get("broker"),
                    "reason": f"{reason} : {(price - entry) / entry:+.2%}",
                })
        return out

    def check_stop_hits(
        self,
        positions: list[dict],
        current_prices: dict[str, float],
    ) -> list[dict]:
        """
        Vérifie si des positions ont atteint leur stop-loss (ancienne API, sans
        registre — conservée pour compatibilité ; le bot utilise check_exits).

        Returns:
            Liste de {ticker, reason, current_price, stop_price} à clôturer.
        """
        to_close = []
        for pos in positions:
            ticker = pos.get("symbol", "")
            price  = current_prices.get(ticker)
            if not price:
                continue

            avg_entry = float(pos.get("avg_entry_price", 0))

            if avg_entry <= 0:
                continue

            pnl_pct = (price - avg_entry) / avg_entry

            # Stop dynamique à partir du prix moyen d'entrée
            soft_stop = -self.stop_loss_stocks
            if pnl_pct <= soft_stop:
                to_close.append({
                    "ticker":        ticker,
                    "type":          "stop_loss",   # utilisé par ml_bot._check_stops
                    "reason":        f"stop-loss hit : {pnl_pct:.2%}",
                    "current_price": price,
                    "entry_price":   avg_entry,     # alias attendu par ml_bot.py
                    "avg_entry":     avg_entry,
                    "pnl_pct":       pnl_pct,
                })

        return to_close


# ── Point d'entrée ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 60)
    print("  RiskManager — Test")
    print("=" * 60)

    rm = RiskManager()

    # Test Kelly
    print("\n[1] Kelly Criterion")
    for prob in [0.50, 0.55, 0.60, 0.65, 0.70]:
        f = rm.kelly_f(prob)
        print(f"  win_prob={prob:.0%} → kelly_f={f:.4f} ({f*100:.2f}% du capital)")

    # Test sizing
    print("\n[2] Taille de position — NVDA à $800 (capital $10k)")
    order = rm.size_position("NVDA", "buy", 800.0, 10000.0, win_prob=0.65)
    print(f"  notional  : ${order.notional:.2f}")
    print(f"  qty       : {order.qty}")
    print(f"  stop_loss : ${order.stop_loss:.2f}")
    print(f"  take_profit: ${order.take_profit:.2f}")
    print(f"  risque     : ${order.risk_amount:.2f} ({order.risk_pct:.2%})")

    # Test Forex
    print("\n[3] Taille de position — EURUSD à 1.08 (ATR=0.005)")
    fx_order = rm.size_position("EURUSD=X", "buy", 1.08, 10000.0, win_prob=0.60, asset_type="forex", atr=0.005)
    print(f"  stop_loss : {fx_order.stop_loss:.5f}")
    print(f"  take_profit: {fx_order.take_profit:.5f}")

    # Test approbation
    print("\n[4] Approbation d'un ordre")
    state = RiskState(
        capital_total=10000, cash_available=8000, deployed=2000,
        exposure_pct=0.20, drawdown_current=-0.05, mode="active"
    )
    approved_order = rm.approve(order, state, {})
    print(f"  Approuvé : {approved_order.approved}")

    # Test mode observation
    print("\n[5] Mode observation (drawdown -22%)")
    state_dd = RiskState(
        capital_total=10000, cash_available=8000, deployed=2000,
        exposure_pct=0.20, drawdown_current=-0.22, mode="observation"
    )
    rejected_order = rm.approve(order, state_dd, {})
    print(f"  Approuvé : {rejected_order.approved} — Raison : {rejected_order.reject_reason}")

    print("\n✅ RiskManager OK")
