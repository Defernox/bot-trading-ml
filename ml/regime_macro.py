"""
ml/regime_macro.py — Régime macro du noyau d'allocation (logique pure)
=======================================================================
Revue stratégique de novembre 2026 : le marché suit le pétrole et les taux.
Trois états, tous les seuils dans config.yaml (noyau.regime) :

  base         cibles normales du noyau
  escalade     Brent > 120 $, OU VIX ≥ 28, OU 10 ans US > 5,25 % (dernières
               clôtures connues) → cibles défensives, aucune nouvelle entrée ML,
               rééquilibrage immédiat
               sortie : Brent < 110, VIX < 24 ET 10 ans < 5 % pendant 5 séances
               d'affilée (hystérésis : on ne ressort pas au premier recul)
  desescalade  Brent < 85 $ pendant 10 séances ET fichier /data/desescalade_ok
               posé à la main (levée du blocus constatée par l'humain) ;
               fin si le fichier est retiré. L'escalade prime toujours.

Données : DataPipeline.fetch_macro_features (brent = Yahoo BZ=F, taux_10a =
FRED DGS10 avec 1 séance de délai, vix = Yahoo ^VIX), même cache que le reste.
Le filtre VIX normal/stress/crise du ML (ml/market_regime.py) reste en place.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Optional

import numpy as np
import pandas as pd

ETATS = ("base", "escalade", "desescalade")
COLONNES = ("brent", "vix", "taux_10a")


@dataclass(frozen=True)
class SeuilsRegime:
    brent_escalade:      float = 120.0
    vix_escalade:        float = 28.0
    taux10_escalade:     float = 5.25
    brent_sortie:        float = 110.0
    vix_sortie:          float = 24.0
    taux10_sortie:       float = 5.0
    seances_sortie:      int   = 5
    brent_desescalade:   float = 85.0
    seances_desescalade: int   = 10

    @classmethod
    def from_config(cls, cfg: Optional[dict]) -> "SeuilsRegime":
        r = ((cfg or {}).get("noyau") or {}).get("regime") or {}
        connus = {f.name: f.type for f in fields(cls)}
        kwargs = {}
        for k, v in r.items():
            if k in connus and v is not None:
                kwargs[k] = type(getattr(cls, k))(v)
        return cls(**kwargs)


@dataclass(frozen=True)
class Decision:
    etat:    str
    change:  bool
    cause:   str
    valeurs: dict = field(default_factory=dict)


def historique_quotidien(macro: Optional[pd.DataFrame]) -> pd.DataFrame:
    """Une ligne par séance : dernière valeur connue de brent, vix, taux_10a.
    `macro` = sortie de fetch_macro_features (index = instant de disponibilité)."""
    if macro is None or macro.empty:
        return pd.DataFrame(columns=list(COLONNES))
    df = pd.DataFrame(index=macro.index)
    for c in COLONNES:
        df[c] = macro[c].astype(float) if c in macro.columns else np.nan
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    df.index = idx.normalize()
    df = df.groupby(level=0).last().ffill()
    return df[df.index.dayofweek < 5]


def _f(v) -> Optional[float]:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if v != v else v


def evaluer(etat: str, hist: pd.DataFrame, desescalade_ok: bool,
            s: SeuilsRegime) -> Decision:
    """Nouvel état du régime à partir de l'historique quotidien. Une donnée
    manquante ne déclenche ni ne termine rien (prudence)."""
    etat = etat if etat in ETATS else "base"
    if hist is None or hist.empty:
        return Decision(etat, False, "données macro indisponibles")
    der = hist.iloc[-1]
    brent, vix, taux = _f(der.get("brent")), _f(der.get("vix")), _f(der.get("taux_10a"))
    valeurs = {"brent": brent, "vix": vix, "taux_10a": taux,
               "date": str(hist.index[-1].date())}

    declencheurs = []
    if brent is not None and brent > s.brent_escalade:
        declencheurs.append(f"Brent {brent:.1f} $ > {s.brent_escalade:g} $")
    if vix is not None and vix >= s.vix_escalade:
        declencheurs.append(f"VIX {vix:.1f} ≥ {s.vix_escalade:g}")
    if taux is not None and taux > s.taux10_escalade:
        declencheurs.append(f"10 ans US {taux:.2f} % > {s.taux10_escalade:g} %")
    if declencheurs:
        return Decision("escalade", etat != "escalade",
                        "Escalade : " + ", ".join(declencheurs), valeurs)

    if etat == "escalade":
        n = s.seances_sortie
        fen = hist.tail(n)
        if (len(fen) >= n and fen[list(COLONNES)].notna().all().all()
                and (fen["brent"] < s.brent_sortie).all()
                and (fen["vix"] < s.vix_sortie).all()
                and (fen["taux_10a"] < s.taux10_sortie).all()):
            return Decision("base", True,
                            f"Sortie d'escalade : Brent < {s.brent_sortie:g} $, VIX < "
                            f"{s.vix_sortie:g} et 10 ans < {s.taux10_sortie:g} % depuis {n} séances",
                            valeurs)
        return Decision("escalade", False, "escalade maintenue (conditions de sortie non réunies)",
                        valeurs)

    if etat == "desescalade":
        if not desescalade_ok:
            return Decision("base", True,
                            "Fin de désescalade : fichier /data/desescalade_ok retiré", valeurs)
        return Decision("desescalade", False, "désescalade maintenue", valeurs)

    # base
    if desescalade_ok:
        n = s.seances_desescalade
        fen = hist["brent"].tail(n)
        if len(fen) >= n and fen.notna().all() and (fen < s.brent_desescalade).all():
            return Decision("desescalade", True,
                            f"Désescalade : Brent < {s.brent_desescalade:g} $ depuis {n} séances "
                            f"et feu vert manuel (/data/desescalade_ok)", valeurs)
    return Decision("base", False, "", valeurs)
