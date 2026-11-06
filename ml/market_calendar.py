"""
ml/market_calendar.py — Calendrier des places de cotation (sans dépendance externe)
==================================================================================
Répond aux trois questions dont dépend la qualité des données du bot :

  1. La barre quotidienne d'un titre est-elle TERMINÉE ?  (bar_is_complete)
     → le modèle est entraîné sur des barres complètes ; prédire sur la barre du
       jour en cours (volume partiel, plus haut/bas provisoires) fausse tout.
  2. À quel moment une information devient-elle UTILISABLE ?  (decision_time)
     → une barre datée J sert à décider à l'ouverture suivante ; une donnée macro
       n'est utilisable qu'une fois publiée. Même règle à l'entraînement et en live.
  3. Une série est-elle EN RETARD ?  (missing_sessions)
     → nombre de séances attendues mais absentes (0 = à jour).

Places couvertes : NYSE/Nasdaq (XNYS), Euronext Paris (XPAR) et Amsterdam (XAMS),
forex (FX, 24h/5j), indices CBOE (^VIX…) et ICE (DX-Y.NYB). Jours fériés calculés
par règle (Pâques comprise) ; une fermeture exceptionnelle non prévue se traduit au
pire par une série jugée « en retard » une journée → le bot s'abstient (sûr).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd

# Délai laissé à Yahoo pour figer la barre après la clôture officielle.
SETTLE_BUFFER = timedelta(minutes=20)


@dataclass(frozen=True)
class Venue:
    code:     str
    tz:       str
    open:     time
    close:    time
    holidays: str        # "nyse" | "euronext" | "none"


VENUES: dict[str, Venue] = {
    "XNYS":   Venue("XNYS",   "America/New_York", time(9, 30),  time(16, 0),  "nyse"),
    "XPAR":   Venue("XPAR",   "Europe/Paris",     time(9, 0),   time(17, 35), "euronext"),
    "XAMS":   Venue("XAMS",   "Europe/Amsterdam", time(9, 0),   time(17, 35), "euronext"),
    # Xetra : mêmes heures et quasi mêmes jours fériés qu'Euronext (lignes du noyau IBKR)
    "XETR":   Venue("XETR",   "Europe/Berlin",    time(9, 0),   time(17, 30), "euronext"),
    # Barre quotidienne Yahoo du forex = journée de Londres (minuit → minuit).
    "FX":     Venue("FX",     "Europe/London",    time(0, 0),   time(23, 59), "none"),
    "IDX_US": Venue("IDX_US", "America/New_York", time(9, 30),  time(16, 15), "nyse"),
    "ICE_US": Venue("ICE_US", "America/New_York", time(9, 30),  time(17, 0),  "nyse"),
}


def venue_for(ticker: str) -> Venue:
    """Place de cotation d'un symbole yfinance."""
    t = (ticker or "").upper()
    if t.endswith("=X"):
        return VENUES["FX"]
    if t.endswith(".PA"):
        return VENUES["XPAR"]
    if t.endswith(".AS"):
        return VENUES["XAMS"]
    if t.endswith(".DE"):
        return VENUES["XETR"]
    if t == "^FCHI":                     # CAC 40 : clôture de Paris, pas de New York
        return VENUES["XPAR"]
    if t.endswith(".NYB"):
        return VENUES["ICE_US"]
    if t.startswith("^"):
        return VENUES["IDX_US"]
    return VENUES["XNYS"]


# ── Jours fériés ──────────────────────────────────────────────────────────────

def easter_sunday(year: int) -> date:
    """Dimanche de Pâques (algorithme grégorien anonyme)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month, day = divmod(h + ell - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """n-ième jour `weekday` (0=lundi) du mois ; n=-1 → le dernier."""
    if n > 0:
        d = date(year, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    d = nxt - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    """Règle NYSE : samedi → vendredi, dimanche → lundi."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


@lru_cache(maxsize=None)
def _holidays(kind: str, year: int) -> frozenset:
    if kind == "nyse":
        gf = easter_sunday(year) - timedelta(days=2)
        days = {
            gf,
            _nth_weekday(year, 1, 0, 3),          # Martin Luther King
            _nth_weekday(year, 2, 0, 3),          # Presidents' Day
            _nth_weekday(year, 5, 0, -1),         # Memorial Day
            _observed(date(year, 7, 4)),          # Independence Day
            _nth_weekday(year, 9, 0, 1),          # Labor Day
            _nth_weekday(year, 11, 3, 4),         # Thanksgiving
            _observed(date(year, 12, 25)),        # Noël
        }
        if year >= 2022:
            days.add(_observed(date(year, 6, 19)))  # Juneteenth
        ny = date(year, 1, 1)
        if ny.weekday() == 6:                      # 1er janvier dimanche → lundi
            days.add(ny + timedelta(days=1))
        elif ny.weekday() < 5:                     # samedi : pas de report (NYSE)
            days.add(ny)
        return frozenset(days)
    if kind == "euronext":
        easter = easter_sunday(year)
        return frozenset({
            date(year, 1, 1),
            easter - timedelta(days=2),            # Vendredi saint
            easter + timedelta(days=1),            # Lundi de Pâques
            date(year, 5, 1),
            date(year, 12, 25),
            date(year, 12, 26),
        })
    return frozenset()


def is_session_day(venue: Venue, d: date) -> bool:
    return d.weekday() < 5 and d not in _holidays(venue.holidays, d.year)


def previous_session(venue: Venue, d: date) -> date:
    d -= timedelta(days=1)
    while not is_session_day(venue, d):
        d -= timedelta(days=1)
    return d


def next_session(venue: Venue, d: date) -> date:
    d += timedelta(days=1)
    while not is_session_day(venue, d):
        d += timedelta(days=1)
    return d


def add_sessions(venue: Venue, d: date, n: int) -> date:
    """Décale d de n séances (n ≥ 0). Si d n'est pas une séance, le décalage part
    de la séance précédente."""
    if not is_session_day(venue, d):
        d = previous_session(venue, d)
    for _ in range(n):
        d = next_session(venue, d)
    return d


# ── Horaires ──────────────────────────────────────────────────────────────────

def _at(venue: Venue, d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=ZoneInfo(venue.tz)).astimezone(timezone.utc)


def session_close(venue: Venue, d: date) -> datetime:
    """Clôture de la séance d (UTC)."""
    return _at(venue, d, venue.close)


def session_open(venue: Venue, d: date) -> datetime:
    """Ouverture de la séance d (UTC)."""
    return _at(venue, d, venue.open)


def _utc(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _bar_date(x) -> date:
    return x.date() if hasattr(x, "date") else x


def bar_is_complete(ticker: str, bar_date, now: Optional[datetime] = None) -> bool:
    """La barre quotidienne datée bar_date est-elle définitive ?"""
    v = venue_for(ticker)
    return _utc(now) >= session_close(v, _bar_date(bar_date)) + SETTLE_BUFFER


def last_complete_session(ticker: str, now: Optional[datetime] = None) -> date:
    """Dernière séance dont la barre est définitive à l'instant now."""
    v = venue_for(ticker)
    now = _utc(now)
    d = now.astimezone(ZoneInfo(v.tz)).date()
    if not is_session_day(v, d):
        d = previous_session(v, d)
    while now < session_close(v, d) + SETTLE_BUFFER:
        d = previous_session(v, d)
    return d


def completion_boundary(ticker: str, now: Optional[datetime] = None) -> datetime:
    """Instant (UTC) où la dernière barre définitive l'est devenue. Un cache écrit
    avant cet instant peut contenir une barre partielle → à rafraîchir."""
    v = venue_for(ticker)
    return session_close(v, last_complete_session(ticker, now)) + SETTLE_BUFFER


def drop_incomplete(df: pd.DataFrame, ticker: str,
                    now: Optional[datetime] = None) -> pd.DataFrame:
    """Retire la (ou les) barre(s) de séance non terminée(s) en fin de série."""
    if df is None or df.empty:
        return df
    last_ok = last_complete_session(ticker, now)
    dates = pd.Index([_bar_date(x) for x in df.index])
    keep = dates <= last_ok
    if keep.all():
        return df
    return df.loc[keep]


def missing_sessions(ticker: str, last_bar, now: Optional[datetime] = None) -> int:
    """Nombre de séances terminées absentes après last_bar (0 = à jour)."""
    v = venue_for(ticker)
    expected = last_complete_session(ticker, now)
    d = _bar_date(last_bar)
    n = 0
    while d < expected:
        d = next_session(v, d)
        n += 1
        if n > 400:            # garde-fou (série vide/ancienne)
            break
    return n


def decision_time(ticker: str, bar_date) -> datetime:
    """Moment où la barre bar_date sert à décider : ouverture de la séance suivante
    (le signal de la clôture J est exécuté à l'ouverture J+1, comme au backtest)."""
    return _decision_time(venue_for(ticker).code, _bar_date(bar_date))


@lru_cache(maxsize=200_000)
def _decision_time(venue_code: str, d: date) -> datetime:
    v = VENUES[venue_code]
    if v.code == "FX":
        # Forex quasi continu : décision dès que la barre est figée.
        return session_close(v, d) + SETTLE_BUFFER
    return session_open(v, next_session(v, d))


def is_open(ticker: str, now: Optional[datetime] = None) -> bool:
    """Le marché du titre est-il ouvert (séance régulière, fériés compris) ?"""
    v = venue_for(ticker)
    now = _utc(now)
    if v.code == "FX":
        ny = now.astimezone(ZoneInfo("America/New_York"))
        wd, hm = ny.weekday(), ny.hour * 60 + ny.minute
        if wd == 5:
            return False
        if wd == 6:
            return hm >= 17 * 60          # ouverture dimanche 17h NY
        if wd == 4:
            return hm < 17 * 60           # fermeture vendredi 17h NY
        return True
    d = now.astimezone(ZoneInfo(v.tz)).date()
    if not is_session_day(v, d):
        return False
    return session_open(v, d) <= now < session_close(v, d)
