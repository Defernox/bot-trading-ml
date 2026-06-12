"""
portfolio.py — État des positions, stops, P&L, R-multiples.

Position = dataclass sérialisable (paper state JSON). Le portefeuille suit
l'equity, le plus-haut d'equity (pour le kill-switch) et les trades clôturés.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict

import pandas as pd


@dataclass
class Position:
    ticker: str
    setup: str                    # "A" / "B"
    entry_date: str               # ISO
    entry_price: float
    shares: float
    stop: float                   # stop courant (ne descend JAMAIS)
    initial_risk: float           # entry_price - stop_initial (par action)
    highest_close: float          # plus haut depuis l'entrée (chandelier)
    sector: str = "unknown"
    partial_done: bool = False    # 1/3 vendu à +2R ?
    breakeven_done: bool = False
    days_held: int = 0
    closes_below_ema50: int = 0   # compteur sorties de tendance
    reached_half_r: bool = False  # a atteint +0.5R (time stop)

    def r_multiple(self, price: float) -> float:
        """R-multiple courant au prix donné."""
        if self.initial_risk <= 0:
            return 0.0
        return (price - self.entry_price) / self.initial_risk

    def market_value(self, price: float) -> float:
        return self.shares * price

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Position":
        return cls(**d)


@dataclass
class ClosedTrade:
    ticker: str
    setup: str
    entry_date: str
    exit_date: str
    entry_price: float
    exit_price: float
    shares: float
    pnl: float
    r_multiple: float
    reason: str                   # stop_initial / trailing / ema50 / time_stop / regime / take_profit / kill_switch
    days_held: int


@dataclass
class Portfolio:
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    closed: list[ClosedTrade] = field(default_factory=list)
    equity_peak: float = 0.0

    def equity(self, prices: dict[str, float]) -> float:
        mv = sum(p.market_value(prices.get(t, p.entry_price))
                 for t, p in self.positions.items())
        return self.cash + mv

    def exposure(self, prices: dict[str, float]) -> float:
        eq = self.equity(prices)
        if eq <= 0:
            return 0.0
        mv = sum(p.market_value(prices.get(t, p.entry_price))
                 for t, p in self.positions.items())
        return mv / eq

    def drawdown(self, prices: dict[str, float]) -> float:
        """Drawdown courant depuis le plus haut d'equity (>= 0)."""
        eq = self.equity(prices)
        if eq > self.equity_peak:
            self.equity_peak = eq
        if self.equity_peak <= 0:
            return 0.0
        return 1.0 - eq / self.equity_peak

    def sector_exposure(self, sector: str, prices: dict[str, float]) -> float:
        eq = self.equity(prices)
        if eq <= 0:
            return 0.0
        mv = sum(p.market_value(prices.get(t, p.entry_price))
                 for t, p in self.positions.items() if p.sector == sector)
        return mv / eq

    def open_position(self, pos: Position, cost: float) -> None:
        """Débite le cash (prix × qty + frais). Lève si cash insuffisant."""
        if cost > self.cash + 1e-9:
            raise ValueError(f"Cash insuffisant pour {pos.ticker} ({cost:.0f} > {self.cash:.0f})")
        self.cash -= cost
        self.positions[pos.ticker] = pos

    def close_shares(self, ticker: str, shares: float, price: float,
                     fee: float, reason: str, date: pd.Timestamp) -> ClosedTrade:
        """Vend `shares` (partiel ou total) et journalise le trade."""
        pos = self.positions[ticker]
        shares = min(shares, pos.shares)
        proceeds = shares * price - fee
        self.cash += proceeds
        pnl = shares * (price - pos.entry_price) - fee
        trade = ClosedTrade(
            ticker=ticker, setup=pos.setup, entry_date=pos.entry_date,
            exit_date=date.date().isoformat(), entry_price=pos.entry_price,
            exit_price=price, shares=shares, pnl=pnl,
            r_multiple=pos.r_multiple(price), reason=reason,
            days_held=pos.days_held,
        )
        self.closed.append(trade)
        pos.shares -= shares
        if pos.shares <= 1e-9:
            del self.positions[ticker]
        return trade
