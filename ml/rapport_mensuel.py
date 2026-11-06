"""
ml/rapport_mensuel.py — Suivi par poche (noyau, xgb, logit) et rapport mensuel
================================================================================
P&L d'une poche = valeur actuelle + ventes − achats (flux enregistrés par le bot
à chaque ordre ; la valeur de départ de chaque poche compte comme un achat).
Montants estimés au prix connu à l'envoi : un écart de quelques dollars avec le
relevé du courtier est normal. Chaque compte garde sa devise (Alpaca $, IBKR €).

  /data/poches_flux.csv      ts, poche, compte, ticker, montant (+ achat, − vente)
  /data/poches_etat.json     dernier état écrit par le bot (lu par /rapport, qui
                             tourne dans le fil Telegram : jamais d'appel courtier)
  /data/poches_mensuel.json  P&L cumulé au premier cycle de chaque mois

Rapport Telegram le premier jour de chaque mois (mois écoulé) et à la demande
(/rapport : mois en cours) : P&L du mois et depuis le début par poche, écart
aux cibles du noyau, qualité des signaux de chaque modèle (signaux mûrs, excès
moyen à 5 jours avec IC 95 % bootstrap, AUC s'il y a assez d'observations).
"""

from __future__ import annotations

import csv
import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger("rapport_mensuel")

POCHES = ("noyau", "xgb", "logit")
COMPTES = ("alpaca", "ibkr")
DEVISES = {"alpaca": "$", "ibkr": "€"}
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]


def _mois_precedent(mois: str) -> str:
    a, m = int(mois[:4]), int(mois[5:7])
    return f"{a - 1}-12" if m == 1 else f"{a}-{m - 1:02d}"


def _nom_mois(mois: str) -> str:
    return f"{MOIS[int(mois[5:7]) - 1]} {mois[:4]}"


def _fmt(v: Optional[float], dev: str = "", signe: bool = True) -> str:
    if v is None:
        return "—"
    s = f"{v:+,.0f}" if signe else f"{v:,.0f}"
    return s.replace(",", " ") + (f" {dev}" if dev else "")


class SuiviPoches:
    def __init__(self, dossier: Optional[Path] = None):
        if dossier is None:
            from exploitation import chemins
            dossier = chemins.DONNEES
        d = Path(dossier)
        self.f_flux = d / "poches_flux.csv"
        self.f_etat = d / "poches_etat.json"
        self.f_mensuel = d / "poches_mensuel.json"

    # ── Flux ──────────────────────────────────────────────────────────────
    def a_des_flux(self) -> bool:
        return self.f_flux.exists() and self.f_flux.stat().st_size > 0

    def flux(self, poche: str, compte: str, ticker: str, montant: float) -> None:
        """Achat : montant positif ; vente : négatif."""
        try:
            self.f_flux.parent.mkdir(parents=True, exist_ok=True)
            neuf = not self.a_des_flux()
            with open(self.f_flux, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if neuf:
                    w.writerow(["ts", "poche", "compte", "ticker", "montant"])
                w.writerow([datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            poche, compte, ticker, round(float(montant), 2)])
        except OSError as e:
            log.warning(f"flux de poche non enregistré : {e}")

    def initialiser(self, valeurs: dict) -> bool:
        """Première fois : la valeur de chaque poche compte comme apport initial."""
        if self.a_des_flux():
            return False
        for poche, par_compte in valeurs.items():
            for compte, v in par_compte.items():
                if v:
                    self.flux(poche, compte, "apport initial", v)
        if not self.a_des_flux():            # tout à zéro : on marque quand même le départ
            self.flux("noyau", "alpaca", "apport initial", 0.0)
        return True

    def flux_cumules(self) -> dict:
        out = {p: {c: 0.0 for c in COMPTES} for p in POCHES}
        try:
            with open(self.f_flux, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    p, c = r.get("poche"), r.get("compte")
                    if p in out and c in out[p]:
                        out[p][c] += float(r.get("montant") or 0)
        except (OSError, ValueError):
            pass
        return out

    def pnl(self, valeurs: dict) -> dict:
        cum = self.flux_cumules()
        return {p: {c: float(valeurs.get(p, {}).get(c, 0.0)) - cum[p][c] for c in COMPTES}
                for p in POCHES}

    # ── État et repères mensuels ──────────────────────────────────────────
    def ecrire_etat(self, etat: dict) -> None:
        try:
            from safe_json import dump_atomic
            self.f_etat.parent.mkdir(parents=True, exist_ok=True)
            dump_atomic(self.f_etat, etat, indent=1)
        except Exception as e:
            log.debug(f"état des poches non écrit : {e}")

    def lire_etat(self) -> dict:
        try:
            return json.loads(self.f_etat.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def reperes(self) -> dict:
        try:
            return json.loads(self.f_mensuel.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def noter_repere(self, mois: str, pnl: dict) -> bool:
        """P&L cumulé au début du mois (une seule fois par mois)."""
        r = self.reperes()
        if mois in r:
            return False
        r[mois] = {"pnl": pnl, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        try:
            from safe_json import dump_atomic
            dump_atomic(self.f_mensuel, r, indent=1)
        except Exception as e:
            log.warning(f"repère mensuel non écrit : {e}")
        return True


def texte_rapport(etat: dict, reperes: dict, stats_modeles: list[dict], *, mois: str,
                  ecoule: bool, aujourd_hui: Optional[date] = None) -> str:
    """Texte Telegram. `mois` = mois couvert ; `ecoule` = mois terminé (envoi du 1er)."""
    aujourd_hui = aujourd_hui or datetime.now().date()
    pnl_now = etat.get("pnl") or {}
    debut = (reperes.get(mois) or {}).get("pnl")
    fin = (reperes.get(_suivant(mois)) or {}).get("pnl") if ecoule else None
    fin = fin or pnl_now
    comptes = etat.get("comptes") or {}
    L = [("📅 Rapport mensuel — " if ecoule else "📊 Rapport — ") + _nom_mois(mois)
         + ("" if ecoule else " (mois en cours)") + f", au {aujourd_hui:%d/%m/%Y}",
         f"Régime macro : {etat.get('regime', '?')}"]
    for poche in POCHES:
        L.append("")
        L.append(poche.upper())
        for c in COMPTES:
            nav = float((comptes.get(c) or {}).get("valeur_nette") or 0)
            if nav <= 0:
                continue
            dev = DEVISES[c]
            total = (fin.get(poche) or {}).get(c)
            mens = None
            if debut is not None and total is not None:
                mens = total - float((debut.get(poche) or {}).get(c, 0.0))
            val = ((etat.get("valeurs") or {}).get(poche) or {}).get(c, 0.0)
            pct = (f" ({mens / nav:+.2%} du compte)" if mens is not None else "")
            L.append(f"  {c.capitalize()} : valeur {_fmt(val, dev, False)} · mois {_fmt(mens, dev)}{pct}"
                     f" · depuis le début {_fmt(total, dev)}")
        if poche == "noyau":
            for c in COMPTES:
                lignes = (etat.get("noyau_lignes") or {}).get(c) or {}
                if lignes:
                    ecarts = " · ".join(f"{l} {(v['poids'] - v['cible']) * 100:+.1f}"
                                        for l, v in lignes.items())
                    L.append(f"  Écart aux cibles (points) {c.capitalize()} : {ecarts}")
        else:
            s = next((x for x in stats_modeles if x.get("modele") == poche), None)
            if s:
                if s["exces_moyen"] is None:
                    L.append(f"  Signaux mûrs : {s['signaux_murs']} — pas encore d'excès mesurable")
                else:
                    ic = ("" if s["ic_bas"] is None
                          else f" [IC 95 % {s['ic_bas'] * 100:+.2f} ; {s['ic_haut'] * 100:+.2f}]")
                    L.append(f"  Signaux mûrs : {s['signaux_murs']} (dont {s['executes']} exécutés) · "
                             f"excès moyen à 5 j {s['exces_moyen'] * 100:+.2f} pt{ic}")
                L.append(f"  AUC : {s['auc']:.3f} sur {s['previsions_mures']} prévisions"
                         if s.get("auc") is not None else
                         f"  AUC : pas assez d'observations ({s['previsions_mures']} prévisions mûres)")
    L.append("")
    L.append("Montants estimés au prix d'envoi des ordres ; chaque compte dans sa devise.")
    return "\n".join(L)


def _suivant(mois: str) -> str:
    a, m = int(mois[:4]), int(mois[5:7])
    return f"{a + 1}-01" if m == 12 else f"{a}-{m + 1:02d}"


def mois_ecoule(aujourd_hui: date) -> str:
    return _mois_precedent(aujourd_hui.strftime("%Y-%m"))
