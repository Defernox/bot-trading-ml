"""
risk.py — Sizing, plafonds de portefeuille, kill-switch (PRIORITAIRE sur tout).

Interdictions absolues codées en dur (lever une exception si tentative) :
  - pas de levier (exposition cash uniquement)
  - pas de vente à découvert (shares > 0)
  - pas de moyenne à la baisse (le moteur n'appelle jamais size() sur un titre détenu)
  - pas de dépassement des plafonds
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import pandas as pd

from momentum.cfg import get
from momentum.portfolio import Portfolio
from momentum.regime import BULL, RISK_OFF

log = logging.getLogger("momentum.risk")

# Mapping secteur approximatif (GICS simplifié) — extensible via universe.csv v2
SECTOR_MAP = {
    "SPY": "etf", "QQQ": "etf", "IWM": "etf", "EFA": "etf", "GLD": "etf",
    "XLK": "etf", "XLE": "etf", "XLF": "etf", "XLI": "etf", "XLV": "etf", "XLP": "etf",
    "NVDA": "tech", "MSFT": "tech", "GOOGL": "tech", "AMZN": "tech", "META": "tech",
    "AAPL": "tech", "TSLA": "tech", "AMD": "tech", "AVGO": "tech",
    "ASML": "semis", "TSM": "semis", "AMAT": "semis", "LRCX": "semis", "KLAC": "semis",
    "LMT": "defense", "RTX": "defense", "NOC": "defense", "HII": "defense",
    "CCJ": "materials", "FCX": "materials", "ALB": "materials", "RIO": "materials",
    "BHP": "materials", "MP": "materials",
    "VRT": "industrials", "ETN": "industrials", "GEV": "industrials",
    "CEG": "utilities", "VST": "utilities", "NEE": "utilities",
    "RSP": "etf", "BRK-B": "financials",
}


class RiskViolation(Exception):
    """Tentative de violation d'une interdiction absolue."""


@dataclass
class KillSwitchState:
    """État persistant du risk management global (sérialisable)."""
    half_until: str | None = None      # ISO date : expo /2 + pas d'entrée jusqu'à
    flat: bool = False                 # liquidation totale active
    flat_bull_since: str | None = None # 1re date de régime BULL depuis le flat
    no_entry_until: str | None = None  # stop journalier : pas d'entrée jusqu'à
    last_day_equity: float | None = None

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in
                ("half_until", "flat", "flat_bull_since", "no_entry_until", "last_day_equity")}

    @classmethod
    def from_dict(cls, d: dict) -> "KillSwitchState":
        return cls(**{k: d.get(k) for k in
                      ("half_until", "flat", "flat_bull_since", "no_entry_until", "last_day_equity")})


def position_size(equity: float, entry_price: float, stop_price: float,
                  cfg: dict, size_mult: float = 1.0) -> float:
    """
    Nombre d'actions : (equity × risk_per_trade × size_mult) / (entrée − stop),
    plafonné à max_position_pct de l'equity. Retourne un nombre ENTIER d'actions.
    """
    if entry_price <= 0 or stop_price <= 0:
        raise RiskViolation("Prix d'entrée/stop invalide")
    if stop_price >= entry_price:
        raise RiskViolation("Stop au-dessus de l'entrée (short interdit)")
    risk_pct = float(get(cfg, "risk.risk_per_trade", 0.008))
    risk_amount = equity * risk_pct * size_mult
    shares = risk_amount / (entry_price - stop_price)
    max_value = equity * float(get(cfg, "risk.max_position_pct", 0.12))
    shares = min(shares, max_value / entry_price)
    return float(int(shares))


def max_positions(regime: str, current_dd: float, cfg: dict) -> int:
    base = int(get(cfg, "risk.max_positions", 8))
    if regime == BULL and current_dd < float(get(cfg, "risk.bull_extra_dd_max", 0.05)):
        return int(get(cfg, "risk.max_positions_bull", 10))
    return base


def correlation_ok(ticker: str, pf: Portfolio,
                   data: dict[str, pd.DataFrame], date: pd.Timestamp,
                   cfg: dict) -> bool:
    """
    Règle de corrélation : max N positions dont la corrélation des rendements
    60 j entre elles dépasse le seuil. Si l'ajout du nouveau titre crée plus
    de `corr_max_pairs` titres mutuellement corrélés > seuil → rejet.
    """
    window = int(get(cfg, "risk.corr_window", 60))
    thresh = float(get(cfg, "risk.corr_threshold", 0.8))
    max_corr = int(get(cfg, "risk.corr_max_pairs", 3))
    held = [t for t in pf.positions if t in data]
    if len(held) < max_corr - 1 or ticker not in data:
        return True
    rets = {}
    for t in held + [ticker]:
        close = data[t]["Close"].loc[:date].tail(window + 1)
        if len(close) < window:
            continue
        rets[t] = close.pct_change().dropna()
    if ticker not in rets:
        return True
    new_ret = rets[ticker]
    correlated = 1   # le candidat lui-même
    for t in held:
        if t not in rets:
            continue
        joined = pd.concat([new_ret, rets[t]], axis=1).dropna()
        if len(joined) >= window // 2 and joined.corr().iloc[0, 1] > thresh:
            correlated += 1
    return correlated <= max_corr


def entries_allowed(date: pd.Timestamp, regime: str, ks: KillSwitchState,
                    cfg: dict) -> tuple[bool, str]:
    """Toutes les portes AVANT de considérer un signal. (autorisé, raison_refus)."""
    if regime == RISK_OFF:
        return False, "regime_risk_off"
    if ks.flat:
        return False, "kill_switch_flat"
    if ks.half_until and date.date().isoformat() <= ks.half_until:
        return False, "kill_switch_half"
    if ks.no_entry_until and date.date().isoformat() <= ks.no_entry_until:
        return False, "daily_loss_cooldown"
    # Filtre événements : pas d'entrée la VEILLE des dates listées
    for d in get(cfg, "kill_switch.event_blackout_dates", []) or []:
        delta = (pd.Timestamp(d) - date.normalize()).days
        if 0 <= delta <= 1:
            return False, f"event_blackout_{d}"
    return True, ""


def check_caps(pf: Portfolio, ticker: str, value: float, sector: str,
               prices: dict[str, float], exposure_cap: float, cfg: dict) -> bool:
    """Plafonds portefeuille AVANT une entrée : position, secteur, exposition régime."""
    eq = pf.equity(prices)
    if eq <= 0:
        return False
    if value > pf.cash:
        return False   # pas de levier : on n'achète qu'avec le cash disponible
    # tolérance 0.5 % : les frais d'ordre s'ajoutent à une taille déjà plafonnée
    if value > eq * float(get(cfg, "risk.max_position_pct", 0.12)) * 1.005:
        raise RiskViolation(f"{ticker}: position > plafond 12 %")
    sector_after = pf.sector_exposure(sector, prices) + value / eq
    if sector_after > float(get(cfg, "risk.max_sector_pct", 0.30)):
        return False
    exposure_after = pf.exposure(prices) + value / eq
    return exposure_after <= exposure_cap + 1e-9


def update_kill_switch(ks: KillSwitchState, pf: Portfolio, date: pd.Timestamp,
                       regime: str, prices: dict[str, float],
                       cfg: dict) -> list[str]:
    """
    Met à jour l'état kill-switch à la clôture du jour. Retourne la liste des
    actions à exécuter par le moteur : ["liquidate_all"], ["half_exposure"]...
    """
    actions: list[str] = []
    eq = pf.equity(prices)
    dd = pf.drawdown(prices)
    iso = date.date().isoformat()

    # Stop journalier : perte du jour > 3 %
    if ks.last_day_equity and ks.last_day_equity > 0:
        day_ret = eq / ks.last_day_equity - 1.0
        if day_ret < -float(get(cfg, "kill_switch.daily_loss_limit", 0.03)):
            cooldown = int(get(cfg, "kill_switch.daily_loss_cooldown_days", 5))
            until = (date + pd.tseries.offsets.BDay(cooldown)).date().isoformat()
            if ks.no_entry_until is None or until > ks.no_entry_until:
                ks.no_entry_until = until
                log.warning(f"{iso}: perte du jour {day_ret:.1%} → pas d'entrée avant {until}")
    ks.last_day_equity = eq

    # Kill-switch drawdown
    dd_flat = float(get(cfg, "kill_switch.dd_flat", 0.18))
    dd_half = float(get(cfg, "kill_switch.dd_half", 0.12))
    if not ks.flat and dd >= dd_flat:
        ks.flat = True
        ks.flat_bull_since = None
        actions.append("liquidate_all")
        log.warning(f"{iso}: DD {dd:.1%} ≥ {dd_flat:.0%} → LIQUIDATION TOTALE")
    elif not ks.flat and dd >= dd_half and not ks.half_until:
        cooldown = int(get(cfg, "kill_switch.dd_half_cooldown_days", 10))
        ks.half_until = (date + pd.tseries.offsets.BDay(cooldown)).date().isoformat()
        actions.append("half_exposure")
        log.warning(f"{iso}: DD {dd:.1%} ≥ {dd_half:.0%} → expo/2, pas d'entrée avant {ks.half_until}")
    elif ks.half_until and iso > ks.half_until and dd < dd_half:
        ks.half_until = None

    # Sortie du mode flat : régime BULL confirmé + N jours d'attente
    if ks.flat:
        if regime == BULL:
            if ks.flat_bull_since is None:
                ks.flat_bull_since = iso
            else:
                wait = int(get(cfg, "kill_switch.flat_resume_wait_days", 10))
                days_bull = len(pd.bdate_range(ks.flat_bull_since, iso)) - 1
                if days_bull >= wait:
                    ks.flat = False
                    ks.flat_bull_since = None
                    pf.equity_peak = eq   # nouveau référentiel après reprise
                    log.warning(f"{iso}: reprise après kill-switch (BULL + {wait} j)")
        else:
            ks.flat_bull_since = None
    return actions
