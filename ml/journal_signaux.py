"""
ml/journal_signaux.py — Journal des signaux ML et mesure de leur qualité
=========================================================================
Revue de novembre 2026 : le test le plus utile porte sur les signaux eux-mêmes,
bien plus nombreux que les mois de performance.

  /data/journal_signaux.csv    chaque signal au-dessus du seuil, exécuté ou non
                               (poche pleine, titre pris par l'autre modèle…) :
                               date, ticker, modèle, proba, prix de référence,
                               exécuté oui/non, motif
  /data/journal_previsions.csv TOUTES les probas du jour (une ligne par titre et
                               par modèle) : sans elles, une AUC n'a pas de sens
                               (les signaux seuls ne couvrent que le haut de la
                               distribution)

À maturité (5 séances plus tard), chaque ligne reçoit le rendement à 5 jours
(clôture à clôture, depuis la clôture de la séance du signal) et l'excès sur la
moyenne de son univers (us_stocks ou cac40) le même jour.

Fonctions statistiques (IC bootstrap, AUC) partagées avec le rapport mensuel
et le backtest.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

log = logging.getLogger("journal_signaux")

COLONNES_SIGNAUX = ["date", "ticker", "modele", "proba", "prix_ref", "execute", "motif",
                    "rendement_5j", "exces_5j"]
COLONNES_PREVISIONS = ["date", "ticker", "modele", "proba", "prix_ref",
                       "rendement_5j", "exces_5j"]
_CLE = ["date", "ticker", "modele"]


# ── Statistiques ──────────────────────────────────────────────────────────────

def exces_moyen_ic(exces, n_boot: int = 2000, niveau: float = 0.95,
                   graine: int = 0) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Moyenne et intervalle de confiance bootstrap (percentiles) d'une série
    d'excès de rendement. (None, None, None) sans observation."""
    x = np.asarray([v for v in exces if v is not None and v == v], dtype=float)
    if len(x) == 0:
        return None, None, None
    if len(x) == 1:
        return float(x[0]), None, None
    rng = np.random.default_rng(graine)
    moyennes = rng.choice(x, size=(n_boot, len(x)), replace=True).mean(axis=1)
    a = (1 - niveau) / 2
    return float(x.mean()), float(np.quantile(moyennes, a)), float(np.quantile(moyennes, 1 - a))


def auc(probas, y, n_min: int = 50, classe_min: int = 5) -> Optional[float]:
    """AUC des probas contre l'issue (1/0) ; None si trop peu d'observations."""
    p = np.asarray(probas, dtype=float)
    t = np.asarray(y, dtype=float)
    ok = ~(np.isnan(p) | np.isnan(t))
    p, t = p[ok], t[ok].astype(int)
    if len(p) < n_min or t.sum() < classe_min or (len(t) - t.sum()) < classe_min:
        return None
    from sklearn.metrics import roc_auc_score
    return float(roc_auc_score(t, p))


def rendements_futurs(closes: dict[str, pd.Series], horizon: int = 5) -> pd.DataFrame:
    """Rendement clôture à clôture sur `horizon` séances, par date de départ
    (dates sans fuseau × tickers). NaN tant que la fenêtre n'est pas complète."""
    cols = {}
    for t, s in closes.items():
        if s is None or not len(s):
            continue
        s = pd.Series(s.to_numpy(dtype=float), index=_dates(s.index))
        s = s[~s.index.duplicated(keep="last")].sort_index()
        cols[t] = s.shift(-horizon) / s - 1
    return pd.DataFrame(cols).sort_index() if cols else pd.DataFrame()


def _dates(index) -> pd.DatetimeIndex:
    idx = pd.DatetimeIndex(index)
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    return idx.normalize()


# ── Tables CSV ────────────────────────────────────────────────────────────────

class _Table:
    def __init__(self, fichier: Path, colonnes: list[str]):
        self.fichier = Path(fichier)
        self.colonnes = colonnes
        self._df: Optional[pd.DataFrame] = None

    def df(self) -> pd.DataFrame:
        if self._df is None:
            try:
                d = pd.read_csv(self.fichier, dtype={"date": str, "ticker": str, "modele": str,
                                                     "execute": str, "motif": str})
                for c in self.colonnes:
                    if c not in d.columns:
                        d[c] = np.nan
                self._df = d[self.colonnes]
            except (OSError, ValueError, pd.errors.EmptyDataError):
                self._df = pd.DataFrame(columns=self.colonnes)
        return self._df

    def ecrire(self) -> None:
        if self._df is None:
            return
        self.fichier.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.fichier.with_suffix(".tmp")
        self._df.to_csv(tmp, index=False)
        tmp.replace(self.fichier)

    def upsert(self, ligne: dict) -> bool:
        """Ajoute ou met à jour la ligne (clé date/ticker/modèle). Un signal déjà
        noté « exécuté oui » ne repasse jamais à « non ». True si changement."""
        d = self.df()
        masque = ((d["date"] == ligne["date"]) & (d["ticker"] == ligne["ticker"])
                  & (d["modele"] == ligne["modele"]))
        if not masque.any():
            nouvelle = {c: ligne.get(c, np.nan) for c in self.colonnes}
            self._df = pd.concat([d, pd.DataFrame([nouvelle])], ignore_index=True) \
                if len(d) else pd.DataFrame([nouvelle], columns=self.colonnes)
            self.ecrire()
            return True
        i = d.index[masque][0]
        change = False
        for c, v in ligne.items():
            if c not in self.colonnes or c in _CLE:
                continue
            if c == "execute" and str(d.at[i, c]) == "oui":
                continue
            if c == "motif" and str(d.at[i, "execute"]) == "oui":
                continue
            ancien = d.at[i, c]
            if (pd.isna(ancien) and not pd.isna(v)) or (not pd.isna(v) and ancien != v):
                d.at[i, c] = v
                change = True
        if change:
            self.ecrire()
        return change


class JournalSignaux:
    def __init__(self, dossier: Optional[Path] = None):
        if dossier is None:
            from exploitation import chemins
            dossier = chemins.DONNEES
        self.signaux = _Table(Path(dossier) / "journal_signaux.csv", COLONNES_SIGNAUX)
        self.previsions = _Table(Path(dossier) / "journal_previsions.csv", COLONNES_PREVISIONS)

    def noter_prevision(self, date: str, ticker: str, modele: str, proba: float,
                        prix_ref: float) -> None:
        try:
            self.previsions.upsert({"date": str(date), "ticker": ticker, "modele": modele,
                                    "proba": round(float(proba), 6), "prix_ref": float(prix_ref)})
        except Exception as e:
            log.debug(f"journal des prévisions : {e}")

    def noter_signal(self, date: str, ticker: str, modele: str, proba: float, prix_ref: float,
                     execute: bool, motif: str = "") -> None:
        try:
            self.signaux.upsert({"date": str(date), "ticker": ticker, "modele": modele,
                                 "proba": round(float(proba), 6), "prix_ref": float(prix_ref),
                                 "execute": "oui" if execute else "non",
                                 "motif": "" if execute else str(motif)})
        except Exception as e:
            log.debug(f"journal des signaux : {e}")

    def murir(self, closes: dict[str, pd.Series], groupes: dict[str, str],
              horizon: int = 5) -> int:
        """Renseigne rendement_5j et exces_5j des lignes devenues mûres.
        `groupes` : ticker → univers (us_stocks / cac40). Renvoie le nombre de
        lignes complétées."""
        fut = rendements_futurs(closes, horizon)
        if fut.empty:
            return 0
        moyennes = {}
        for g in set(groupes.values()):
            membres = [t for t, gg in groupes.items() if gg == g and t in fut.columns]
            if membres:
                moyennes[g] = fut[membres].mean(axis=1, skipna=True)
        n = 0
        for table in (self.signaux, self.previsions):
            d = table.df()
            if d.empty:
                continue
            a_faire = d["rendement_5j"].isna()
            change = False
            for i in d.index[a_faire]:
                t, jour = d.at[i, "ticker"], pd.Timestamp(str(d.at[i, "date"]))
                if t not in fut.columns or jour not in fut.index:
                    continue
                r = fut.at[jour, t]
                if r != r:
                    continue
                d.at[i, "rendement_5j"] = float(r)
                m = moyennes.get(groupes.get(t, ""))
                if m is not None and jour in m.index and m.at[jour] == m.at[jour]:
                    d.at[i, "exces_5j"] = float(r - m.at[jour])
                change = True
                n += 1
            if change:
                table.ecrire()
        return n

    def stats(self, modele: str, seuil_cible: float = 0.01, n_min_auc: int = 50) -> dict:
        """Signaux mûrs, excès moyen à 5 j avec IC 95 % (bootstrap), AUC des prévisions."""
        s = self.signaux.df()
        s = s[(s["modele"] == modele) & s["exces_5j"].notna()] if not s.empty else s
        moy, bas, haut = exces_moyen_ic(s["exces_5j"].astype(float).tolist() if len(s) else [])
        p = self.previsions.df()
        p = p[(p["modele"] == modele) & p["rendement_5j"].notna()] if not p.empty else p
        a = None
        if len(p):
            a = auc(p["proba"].astype(float), (p["rendement_5j"].astype(float) > seuil_cible)
                    .astype(float), n_min=n_min_auc)
        return {"modele": modele, "signaux_murs": int(len(s)),
                "executes": int((s["execute"] == "oui").sum()) if len(s) else 0,
                "exces_moyen": moy, "ic_bas": bas, "ic_haut": haut,
                "auc": a, "previsions_mures": int(len(p))}
