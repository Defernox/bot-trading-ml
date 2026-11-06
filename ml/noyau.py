"""
ml/noyau.py — Noyau d'allocation diversifié (revue stratégique, novembre 2026)
================================================================================
Remplace le DCA (dca.enabled: false, code conservé). Cibles en % de la valeur
nette de CHAQUE compte, identiques sur Alpaca et IBKR (config.yaml, section
noyau:) ; les 8 % restants forment la poche ML et restent en cash tant qu'elle
n'est pas investie.

  - Montée en charge en tranches hebdomadaires : SGOV et DBC entièrement à la
    tranche 1, les autres lignes par parts égales de l'écart restant.
  - Puis rééquilibrage mensuel (première séance du mois), bande ±3 points :
    seules les lignes hors bande reviennent à la cible.
  - Changement de régime macro (ml/regime_macro.py) : rééquilibrage immédiat ;
    pendant la montée en charge, seules les ventes et les lignes défensives
    (SGOV) partent tout de suite, le reste suit les tranches.
  - Jamais de vente d'un actif hors de l'univers du noyau (VT, positions ML,
    orphelines…), jamais d'ordre sous ordre_min, parts entières sur IBKR,
    fractionnaires sur Alpaca.
  - IBKR (résident européen, PRIIPs : ETF américains refusés, constaté le
    06/11/2026) : lignes UCITS en EUR de la table noyau.lignes.ibkr.

Ce module est la LOGIQUE PURE (aucun réseau) + l'état persistant
(/data/noyau.json). ml_bot.py l'appelle à chaque cycle ; les ordres passent par
les mêmes garde-fous que le reste (SIMULATION, interrupteur, limites, planning).

Prévisualisation (n'envoie RIEN) :
    python -m ml.noyau --plan
    python -m ml.noyau --plan --positions positions_fictives.json [--date 2026-11-09]
Sur le serveur :
    docker compose exec bot python -m ml.noyau --plan
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import yaml

log = logging.getLogger("noyau")

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "config.yaml"
COMPTES = ("alpaca", "ibkr")
DEVISES = {"alpaca": "$", "ibkr": "€"}


# ── Paramètres ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ParamsNoyau:
    actif:                   bool  = False
    cibles:                  dict  = field(default_factory=dict)   # régime → {ligne: poids}
    lignes:                  dict  = field(default_factory=dict)   # compte → {ligne: symbole}
    tranches:                tuple = ()                            # dates des tranches
    lignes_tranche_complete: tuple = ("SGOV", "DBC")
    lignes_defensives:       tuple = ("SGOV",)
    bande:                   float = 0.03
    ordre_min:               float = 100.0
    frais_reserve:           float = 0.005    # part du compte jamais engagée (frais, arrondis)
    poche_ml:                float = 0.08     # cash réservé au satellite ML
    devise_ibkr:             str   = "EUR"
    migration_vers_noyau:    tuple = ()       # positions ML qui passent au noyau (une fois)

    @classmethod
    def from_config(cls, cfg: Optional[dict]) -> "ParamsNoyau":
        n = (cfg or {}).get("noyau") or {}
        if not n:
            return cls()
        poches = ((cfg or {}).get("strategy") or {}).get("poches") or {}
        poche_ml = sum(float((q or {}).get("part", 0)) for q in poches.values())
        base = (n.get("cibles") or {}).get("base") or {}
        if not poche_ml:
            poche_ml = max(0.0, 1.0 - sum(float(v) for v in base.values()))
        return cls(
            actif=bool(n.get("actif", True)),
            cibles={str(r): {str(k): float(v) for k, v in (c or {}).items()}
                    for r, c in (n.get("cibles") or {}).items()},
            lignes={str(c): {str(k): str(v) for k, v in (m or {}).items()}
                    for c, m in (n.get("lignes") or {}).items()},
            tranches=tuple(date.fromisoformat(str(d)) for d in (n.get("tranches") or [])),
            lignes_tranche_complete=tuple(n.get("lignes_tranche_complete") or ("SGOV", "DBC")),
            lignes_defensives=tuple(n.get("lignes_defensives") or ("SGOV",)),
            bande=float(n.get("bande", 0.03)),
            ordre_min=float(n.get("ordre_min", 100.0)),
            frais_reserve=float(n.get("frais_reserve", 0.005)),
            poche_ml=float(n.get("poche_ml", poche_ml)),
            devise_ibkr=str(n.get("devise_ibkr", "EUR")),
            migration_vers_noyau=tuple(n.get("migration_vers_noyau") or ()),
        )


def load_params(config_path: Path | str = CONFIG_PATH) -> ParamsNoyau:
    try:
        with open(config_path, encoding="utf-8") as f:
            return ParamsNoyau.from_config(yaml.safe_load(f) or {})
    except (OSError, yaml.YAMLError):
        return ParamsNoyau()


def symbole(p: ParamsNoyau, compte: str, ligne: str) -> str:
    """Instrument d'une ligne sur un compte (Alpaca : le symbole US lui-même)."""
    return (p.lignes.get(compte) or {}).get(ligne, ligne)


def cibles(p: ParamsNoyau, regime: str) -> dict[str, float]:
    return dict(p.cibles.get(regime) or p.cibles.get("base") or {})


def univers(p: ParamsNoyau, compte: str) -> dict[str, str]:
    """{symbole: ligne} de toutes les lignes possibles du compte (tous régimes)."""
    out = {}
    for c in p.cibles.values():
        for ligne in c:
            out[symbole(p, compte, ligne)] = ligne
    return out


def univers_global(p: ParamsNoyau) -> set[str]:
    return {s for c in COMPTES for s in univers(p, c)}


# ── État d'un compte et ordres ────────────────────────────────────────────────

@dataclass
class EtatCompte:
    compte:        str
    valeur_nette:  float
    cash:          float
    quantites:     dict                 # symbole → quantité détenue
    prix:          dict                 # symbole → dernier prix
    fractionnaire: bool = False
    exclues:       frozenset = frozenset()   # lignes sautées (contrat non résolu)
    reserve:       float = 0.0              # cash à ne jamais engager

    def valeur(self, sym: str) -> float:
        return float(self.quantites.get(sym, 0) or 0) * float(self.prix.get(sym, 0) or 0)


@dataclass
class Ordre:
    compte:       str
    ligne:        str
    symbole:      str
    sens:         str            # "buy" | "sell"
    montant:      float          # montant estimé engagé
    quantite:     Optional[float]
    notionnel:    Optional[float]
    prix:         float
    poids_actuel: float
    poids_cible:  float
    motif:        str
    remarque:     str = ""

    def texte(self) -> str:
        dev = DEVISES.get(self.compte, "")
        taille = (f"{self.quantite:g} parts" if self.quantite is not None
                  else f"{_n(self.notionnel, 2)} {dev}")
        return (f"{'ACHAT' if self.sens == 'buy' else 'VENTE'} {self.symbole:8} {taille:>14} "
                f"≈ {_n(self.montant):>9} {dev}"
                + f"  ({self.ligne} {self.poids_actuel:.1%} → {self.poids_cible:.1%}) — {self.motif}"
                + (f" ⚠ {self.remarque}" if self.remarque else ""))


def _n(v: float, decimales: int = 0) -> str:
    """12345.6 → « 12 346 » (espace comme séparateur des milliers)."""
    return f"{v:,.{decimales}f}".replace(",", " ")


def etat_compte(p: ParamsNoyau, compte: str, *, valeur_nette: float, cash: float,
                positions: list[dict], prix_supp: Optional[dict] = None,
                fractionnaire: bool = False, exclues=frozenset(), reserve: float = 0.0) -> EtatCompte:
    """EtatCompte à partir des positions normalisées du bot ({symbol, qty,
    current_price, broker}) ; `prix_supp` complète les prix des lignes non détenues."""
    quant, prix = {}, dict(prix_supp or {})
    for pp in positions:
        if pp.get("broker", compte) != compte or not pp.get("symbol"):
            continue
        quant[pp["symbol"]] = float(pp.get("qty") or 0)
        if pp.get("current_price"):
            prix[pp["symbol"]] = float(pp["current_price"])
    return EtatCompte(compte, float(valeur_nette), float(cash), quant, prix,
                      fractionnaire, frozenset(exclues), float(reserve))


def reserve_cash(p: ParamsNoyau, valeur_nette: float, investi_ml: float) -> float:
    """Cash que le noyau n'engage pas : poche ML non investie + frais."""
    return max(0.0, p.poche_ml * valeur_nette - max(0.0, investi_ml)) + p.frais_reserve * valeur_nette


def _ordre(p: ParamsNoyau, e: EtatCompte, ligne: str, sens: str, montant: float,
           poids_cible: float, motif: str) -> Optional[Ordre]:
    sym = symbole(p, e.compte, ligne)
    prix = float(e.prix.get(sym) or 0)
    if prix <= 0 or montant <= 0 or e.valeur_nette <= 0:
        return None
    detenu = float(e.quantites.get(sym, 0) or 0)
    if sens == "sell":
        montant = min(montant, detenu * prix)
    if e.fractionnaire:
        if sens == "sell" and montant >= detenu * prix - 0.01:
            quantite, notionnel, reel = detenu, None, detenu * prix     # vente totale
        else:
            quantite, notionnel, reel = None, round(montant, 2), round(montant, 2)
    else:
        q = math.floor(montant / prix + 1e-9)
        if sens == "sell":
            q = min(q, int(detenu))
        if q < 1:
            return None
        quantite, notionnel, reel = float(q), None, q * prix
    if reel < p.ordre_min:
        return None
    return Ordre(e.compte, ligne, sym, sens, reel, quantite, notionnel, prix,
                 e.valeur(sym) / e.valeur_nette, poids_cible, motif)


def _plafonner_cash(p: ParamsNoyau, e: EtatCompte, ordres: list[Ordre]) -> list[Ordre]:
    """Ventes d'abord ; achats bornés au cash disponible (ventes comprises),
    moins la réserve (poche ML non investie + frais)."""
    ventes = [o for o in ordres if o.sens == "sell"]
    achats = [o for o in ordres if o.sens == "buy"]
    dispo = e.cash + sum(o.montant for o in ventes) - e.reserve
    out = list(ventes)
    for o in achats:
        if o.montant <= dispo + 1e-6:
            out.append(o)
            dispo -= o.montant
            continue
        if dispo >= p.ordre_min:
            o2 = _ordre(p, e, o.ligne, "buy", dispo, o.poids_cible, o.motif)
            if o2 is not None:
                o2.remarque = "réduit au cash disponible"
                out.append(o2)
                dispo -= o2.montant
    return out


def plan_tranche(p: ParamsNoyau, e: EtatCompte, regime: str, k: int,
                 derniere_faite: int = 0) -> list[Ordre]:
    """Tranche k : SGOV/DBC complétés, autres lignes à (k − dernière) / (n −
    dernière) de leur écart (25 % par semaine si aucune n'a été manquée).
    Seulement des achats : une ligne au-dessus de sa cible attend le mensuel."""
    n = max(1, len(p.tranches))
    frac = (k - derniere_faite) / max(1, n - derniere_faite)
    ordres = []
    for ligne, poids in cibles(p, regime).items():
        if ligne in e.exclues:
            continue
        ecart = poids * e.valeur_nette - e.valeur(symbole(p, e.compte, ligne))
        if ecart <= 0:
            continue
        montant = ecart if ligne in p.lignes_tranche_complete else ecart * frac
        o = _ordre(p, e, ligne, "buy", montant, poids, f"tranche {k}/{n}")
        if o is not None:
            ordres.append(o)
    return _plafonner_cash(p, e, ordres)


def plan_reequilibrage(p: ParamsNoyau, e: EtatCompte, regime: str, *, bande: float,
                       motif: str, filtre: Optional[Callable[[str, str], bool]] = None) -> list[Ordre]:
    """Lignes dont le poids s'écarte de plus de `bande` → retour à la cible.
    Seules les lignes du régime en cours sont touchées (jamais une vente hors univers)."""
    ordres = []
    for ligne, poids in cibles(p, regime).items():
        if ligne in e.exclues:
            continue
        sym = symbole(p, e.compte, ligne)
        actuel = e.valeur(sym)
        if abs(actuel / e.valeur_nette - poids) <= bande + 1e-12:
            continue
        diff = poids * e.valeur_nette - actuel
        sens = "buy" if diff > 0 else "sell"
        if filtre is not None and not filtre(ligne, sens):
            continue
        o = _ordre(p, e, ligne, sens, abs(diff), poids, motif)
        if o is not None:
            ordres.append(o)
    return _plafonner_cash(p, e, ordres)


# ── Calendrier : que faire aujourd'hui ? ──────────────────────────────────────

def tranche_due(p: ParamsNoyau, faites: set[int], jour: date) -> Optional[int]:
    """Tranche à exécuter (la plus récente échue non faite ; les tranches
    manquées sont rattrapées en une fois), ou None."""
    dues = [k for k, d in enumerate(p.tranches, 1) if d <= jour and k not in faites]
    return max(dues) if dues else None


def montee_finie(p: ParamsNoyau, faites: set[int]) -> bool:
    return not p.tranches or len(p.tranches) in faites


def action_du_jour(p: ParamsNoyau, compte_etat: dict, jour: date) -> tuple[str, dict]:
    """("tranche" | "defensif" | "regime" | "mensuel" | "rien", infos)."""
    faites = {int(k) for k in compte_etat.get("tranches_faites") or []}
    finie = montee_finie(p, faites)
    if compte_etat.get("reequilibrage_regime"):
        return ("regime" if finie else "defensif"), {}
    k = tranche_due(p, faites, jour)
    if k is not None:
        return "tranche", {"k": k, "derniere": max(faites, default=0), "n": len(p.tranches)}
    mois = jour.strftime("%Y-%m")
    if finie and compte_etat.get("dernier_reequilibrage") != mois:
        return "mensuel", {"mois": mois}
    return "rien", {}


def planifier(p: ParamsNoyau, action: str, info: dict, e: EtatCompte, regime: str) -> list[Ordre]:
    if action == "tranche":
        return plan_tranche(p, e, regime, info["k"], info.get("derniere", 0))
    if action == "mensuel":
        return plan_reequilibrage(p, e, regime, bande=p.bande, motif="rééquilibrage mensuel")
    if action == "regime":
        return plan_reequilibrage(p, e, regime, bande=0.0, motif=f"régime {regime}")
    if action == "defensif":
        return plan_reequilibrage(p, e, regime, bande=0.0, motif=f"régime {regime} (défensif)",
                                  filtre=lambda ligne, sens: sens == "sell"
                                  or ligne in p.lignes_defensives)
    return []


def migrations_a_faire(p: ParamsNoyau, registre: dict[str, dict], faites: dict) -> list[dict]:
    """Positions du registre ML qui passent au noyau (GLD…), pas encore migrées."""
    return [dict(e, ticker=t) for t, e in registre.items()
            if t in p.migration_vers_noyau and t not in faites]


# ── État persistant (/data/noyau.json) ────────────────────────────────────────

class EtatNoyau:
    """Tranches faites, opérations en cours (ligne par ligne : une ligne déjà
    envoyée n'est jamais renvoyée, même après un redémarrage), dernier
    rééquilibrage, régime macro, migrations faites."""

    NOM = "noyau.json"

    def __init__(self, fichier: Optional[Path] = None):
        if fichier is None:
            from exploitation import chemins
            fichier = chemins.DONNEES / self.NOM
        self.fichier = Path(fichier)
        self.data = self._charger()

    def _charger(self) -> dict:
        try:
            d = json.loads(self.fichier.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                d.setdefault("comptes", {})
                d.setdefault("regime", {"etat": "base"})
                d.setdefault("migration", {})
                return d
        except (OSError, ValueError):
            pass
        return {"comptes": {}, "regime": {"etat": "base"}, "migration": {}}

    def sauver(self) -> None:
        from safe_json import dump_atomic
        self.fichier.parent.mkdir(parents=True, exist_ok=True)
        dump_atomic(self.fichier, self.data, indent=1)

    # Comptes
    def compte(self, c: str) -> dict:
        return self.data["comptes"].setdefault(c, {
            "tranches_faites": [], "dernier_reequilibrage": None,
            "reequilibrage_regime": False, "operations": {}})

    def cle_operation(self, action: str, info: dict) -> str:
        if action == "tranche":
            return f"tranche-{info['k']}"
        if action == "mensuel":
            return f"mensuel-{info['mois']}"
        return f"{action}-{self.data['regime'].get('depuis', '')}"

    def statut_ligne(self, c: str, cle: str, ligne: str) -> Optional[str]:
        return ((self.compte(c)["operations"].get(cle) or {}).get("lignes") or {}).get(ligne)

    def noter_ligne(self, c: str, cle: str, ligne: str, statut: str) -> None:
        op = self.compte(c)["operations"].setdefault(cle, {"lignes": {}})
        op["lignes"][ligne] = statut
        self.sauver()

    def terminer(self, c: str, action: str, info: dict, jour: date) -> None:
        ce = self.compte(c)
        if action == "tranche":
            faites = set(ce["tranches_faites"]) | set(range(1, int(info["k"]) + 1))
            ce["tranches_faites"] = sorted(faites)
            if info.get("n") and int(info["k"]) >= int(info["n"]):
                ce["dernier_reequilibrage"] = jour.strftime("%Y-%m")
        elif action == "mensuel":
            ce["dernier_reequilibrage"] = info["mois"]
        elif action in ("regime", "defensif"):
            ce["reequilibrage_regime"] = False
        cle = self.cle_operation(action, info)
        ce["operations"].setdefault(cle, {"lignes": {}})["faite"] = \
            datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.sauver()

    # Régime
    @property
    def regime(self) -> str:
        return str(self.data["regime"].get("etat") or "base")

    def changer_regime(self, etat: str, cause: str, now: datetime) -> None:
        r = self.data["regime"]
        r.setdefault("historique", []).append(
            {"de": r.get("etat", "base"), "vers": etat, "cause": cause,
             "ts": now.isoformat(timespec="seconds")})
        r["historique"] = r["historique"][-50:]
        r.update(etat=etat, cause=cause, depuis=now.isoformat(timespec="seconds"))
        for c in COMPTES:
            self.compte(c)["reequilibrage_regime"] = True
        self.sauver()

    # Migration
    def migration_faite(self) -> dict:
        return self.data["migration"]

    def noter_migration(self, ticker: str, details: dict) -> None:
        self.data["migration"][ticker] = dict(
            details, ts=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        self.sauver()


# ── Prévisualisation (--plan) ─────────────────────────────────────────────────

def _prix_yahoo(symboles: list[str]) -> dict[str, float]:
    out = {}
    try:
        import yfinance as yf
    except Exception:
        return out
    for s in symboles:
        try:
            v = float(yf.Ticker(s).fast_info.last_price)
            if v > 0:
                out[s] = v
        except Exception:
            continue
    return out


def _lire_comptes_reels(p: ParamsNoyau) -> tuple[dict, list[str]]:
    """Comptes réels, en LECTURE SEULE. IBKR avec un clientId distinct de celui
    du bot (IB_CLIENT_ID_PLAN, défaut 97) : le bot reste connecté."""
    notes: list[str] = []
    comptes: dict = {}
    from ml.execution_engine import AlpacaBroker, IBKRBroker
    try:
        a = AlpacaBroker()
        acct = a.get_account()
        comptes["alpaca"] = {
            "valeur_nette": float(acct.get("equity") or 0), "cash": float(acct.get("cash") or 0),
            "devise": acct.get("currency", "USD"), "fractionnaire": True,
            "positions": {x["symbol"]: {"qty": float(x["qty"]), "prix": float(x["current_price"])}
                          for x in a.get_positions()}}
        notes.append("Alpaca : lu")
    except Exception as e:
        notes.append(f"Alpaca illisible ({type(e).__name__})")
    os.environ["IB_CLIENT_ID"] = os.getenv("IB_CLIENT_ID_PLAN", "") or "97"
    try:
        ib = IBKRBroker()
        if not ib.connect():
            raise RuntimeError("connexion impossible")
        tags = ib.get_account()
        devise = ib.devise_base()
        portefeuille = {}
        for it in ib.ib.portfolio():
            portefeuille[ib._contract_to_ticker(it.contract)] = {
                "qty": float(it.position), "prix": float(it.marketPrice or 0)}
        contrats = ib.verifier_contrats(sorted(univers(p, "ibkr")))
        comptes["ibkr"] = {
            "valeur_nette": float(tags.get("NetLiquidation") or 0),
            "cash": float(tags.get("TotalCashValue") or 0), "devise": devise,
            "fractionnaire": False, "positions": portefeuille,
            "contrats": {t: r for t, r in contrats.items()}}
        ib.disconnect()
        notes.append(f"IBKR : lu (devise de base {devise})")
    except Exception as e:
        notes.append(f"IBKR illisible ({type(e).__name__}: {e})")
    return comptes, notes


def _registre_depuis_disque() -> dict:
    from exploitation import chemins
    try:
        return json.loads((chemins.DONNEES / "ml_positions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def rendre_plan(p: ParamsNoyau, comptes: dict, registre: dict, etat: EtatNoyau,
                jour: date, cfg: dict, notes: Optional[list[str]] = None) -> str:
    """Texte de la prévisualisation (aucun ordre envoyé)."""
    from exploitation.limites import Limites
    from ml import strategy as strat

    sz = strat.SizingParams.from_config(cfg)
    lim = Limites.depuis_env()
    regime = etat.regime
    L = [f"══ Noyau d'allocation — prévisualisation du {jour:%d/%m/%Y} (AUCUN ordre envoyé) ══",
         f"Régime macro : {regime}" + (f" (depuis {etat.data['regime'].get('depuis')})"
                                       if etat.data["regime"].get("depuis") else ""),
         f"Limites : achat noyau ≤ {lim.position_noyau_pct:.0%} du compte · exposition ≤ "
         f"{lim.exposition_pct:.0%} · {lim.ordres_jour} achats/jour (tous comptes)"]
    L += [f"  ({n})" for n in (notes or [])]
    migr = migrations_a_faire(p, registre, etat.migration_faite())
    achats_total = 0
    for c in COMPTES:
        d = comptes.get(c)
        dev = DEVISES[c]
        L.append("")
        if not d:
            L.append(f"── {c.upper()} : non lu ──")
            continue
        nav, cash = float(d["valeur_nette"]), float(d["cash"])
        L.append(f"── {c.upper()} — valeur nette {_n(nav)} {dev}, cash {_n(cash)} {dev}, "
                 f"devise {d.get('devise', '?')} ──")
        if c == "ibkr" and d.get("devise") and d["devise"] != p.devise_ibkr:
            L.append(f"  ⚠ devise de base {d['devise']} ≠ {p.devise_ibkr} attendue : noyau IBKR "
                     f"désactivé (les lignes de la table sont en {p.devise_ibkr})")
            continue
        exclues = set()
        if "contrats" in d:
            ko = {t: r for t, r in d["contrats"].items() if r}
            L.append(f"  Contrats IBKR : {len(d['contrats']) - len(ko)}/{len(d['contrats'])} résolus"
                     + (f" — sautés : {', '.join(f'{t} ({r})' for t, r in ko.items())}" if ko else ""))
            inv = univers(p, c)
            exclues = {inv[t] for t in ko if t in inv}
        elif c == "ibkr":
            L.append("  Contrats IBKR : non vérifiés (positions fictives)")
        positions = [{"symbol": s, "qty": v.get("qty", 0), "current_price": v.get("prix", 0),
                      "broker": c} for s, v in (d.get("positions") or {}).items()]
        manquants = [symbole(p, c, l) for r in p.cibles.values() for l in r
                     if symbole(p, c, l) not in (d.get("positions") or {})]
        prix_supp = dict(d.get("prix") or {})
        prix_supp.update(_prix_yahoo([s for s in dict.fromkeys(manquants) if s not in prix_supp]))

        # Migration et réductions ML (registre)
        prix_pos = {pp["symbol"]: float(pp["current_price"] or 0) for pp in positions}
        for m in migr:
            if m.get("broker", "alpaca") == c:
                L.append(f"  Migration : {m['ticker']} {float(m.get('qty', 0)):g} parts → noyau "
                         f"(stop/objectif annulés, retiré du registre ML)")
        ml = {t: e for t, e in registre.items()
              if e.get("broker", "alpaca") == c and t not in p.migration_vers_noyau}
        investi_ml = 0.0
        reductions = []
        for t, e in ml.items():
            px = prix_pos.get(t, 0.0)
            q = float((d.get("positions") or {}).get(t, {}).get("qty", e.get("qty", 0)))
            vend = strat.quantite_a_vendre(q, px, nav, sz)
            investi_ml += (q - vend) * px
            if vend:
                reductions.append(f"{t} −{vend} (reste {int(q) - vend}, ≈ {_n((int(q) - vend) * px)} {dev})")
        if reductions:
            L.append(f"  Réductions ML au plafond ({sz.plafond_position:.0%} = "
                     f"{_n(sz.plafond_position * nav)} {dev}) : " + " · ".join(reductions))
        e = etat_compte(p, c, valeur_nette=nav, cash=cash, positions=positions,
                        prix_supp=prix_supp, fractionnaire=bool(d.get("fractionnaire")),
                        exclues=exclues, reserve=reserve_cash(p, nav, investi_ml))
        action, info = action_du_jour(p, etat.compte(c), jour)
        titre = action
        if action == "rien":
            faites = {int(k) for k in etat.compte(c).get("tranches_faites") or []}
            if not montee_finie(p, faites):
                k = min(k for k in range(1, len(p.tranches) + 1) if k not in faites)
                action, info = "tranche", {"k": k, "derniere": max(faites, default=0)}
                titre = f"prochaine tranche {k}/{len(p.tranches)} le {p.tranches[k - 1]:%d/%m}"
            else:
                action, info = "mensuel", {"mois": jour.strftime("%Y-%m")}
                titre = "rien d'échu ; si l'on rééquilibrait aujourd'hui (bande)"
        elif action == "tranche":
            titre = f"tranche {info['k']}/{len(p.tranches)} échue"
        ordres = planifier(p, action, info, e, regime)
        L.append(f"  Action : {titre} — séance de {'New York' if c == 'alpaca' else 'Paris/Xetra/Amsterdam'}")
        expo = sum(e.valeur(s) for s in e.quantites)
        for o in ordres:
            if o.sens == "buy":
                if o.montant > lim.position_noyau_pct * nav:
                    o.remarque = (o.remarque + " ; " if o.remarque else "") + \
                        f"refusé : achat > {lim.position_noyau_pct:.0%} du compte"
                elif expo + o.montant > lim.exposition_pct * nav:
                    o.remarque = (o.remarque + " ; " if o.remarque else "") + \
                        f"refusé : exposition > {lim.exposition_pct:.0%}"
                else:
                    expo += o.montant
                    achats_total += 1
            else:
                expo -= o.montant
            L.append("    " + o.texte())
        if not ordres:
            L.append("    (aucun ordre)")
        tot_a = sum(o.montant for o in ordres if o.sens == "buy" and "refusé" not in o.remarque)
        tot_v = sum(o.montant for o in ordres if o.sens == "sell")
        L.append(f"  Total : achats {_n(tot_a)} {dev} · ventes {_n(tot_v)} {dev} · réserve "
                 f"non engagée {_n(e.reserve)} {dev}")
        du_regime = {symbole(p, c, ligne) for ligne in cibles(p, regime)}
        hors = [s for s in e.quantites if s not in du_regime and s not in ml
                and s not in p.migration_vers_noyau and e.quantites.get(s)]
        if hors:
            L.append(f"  Hors cible du régime {regime}, jamais vendu par le noyau : "
                     f"{', '.join(sorted(hors))}")
    L.append("")
    L.append(f"Achats prévus ce jour : {achats_total} (limite {lim.ordres_jour}, ML compris)")
    return "\n".join(L)


def main(argv: Optional[list[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    logging.getLogger("ib_async").setLevel(logging.CRITICAL)
    ap = argparse.ArgumentParser(description="Noyau d'allocation — prévisualisation")
    ap.add_argument("--plan", action="store_true", help="affiche les ordres prévus (n'envoie rien)")
    ap.add_argument("--positions", default=None,
                    help="fichier JSON de positions fictives (sinon : comptes réels, lecture seule)")
    ap.add_argument("--date", default=None, help="jour simulé AAAA-MM-JJ (défaut : aujourd'hui)")
    ap.add_argument("--etat", default=None, help="fichier d'état du noyau (défaut : /data/noyau.json)")
    args = ap.parse_args(argv)
    if not args.plan:
        ap.print_help()
        return 0
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    p = ParamsNoyau.from_config(cfg)
    jour = date.fromisoformat(args.date) if args.date else datetime.now().date()
    if args.positions:
        donnees = json.loads(Path(args.positions).read_text(encoding="utf-8"))
        comptes = {c: donnees[c] for c in COMPTES if c in donnees}
        registre = donnees.get("registre") or {}
        notes = [f"positions fictives : {args.positions}"]
        import tempfile          # état vierge (jamais écrit) pour un jeu fictif
        etat = EtatNoyau(Path(args.etat) if args.etat
                         else Path(tempfile.gettempdir()) / "noyau_plan_fictif_inexistant.json")
    else:
        comptes, notes = _lire_comptes_reels(p)
        registre = _registre_depuis_disque()
        etat = EtatNoyau(Path(args.etat) if args.etat else None)
    print(rendre_plan(p, comptes, registre, etat, jour, cfg, notes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
