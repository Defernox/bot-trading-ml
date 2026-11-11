"""
ml/sentinelle.py — Réaction aux événements (logique pure, sans réseau ni courtier)
==================================================================================
Le bot décidait une fois par cycle sur des barres JOURNALIÈRES : une nouvelle
tombée à 15 h n'existait pour lui que le lendemain. La sentinelle regarde, à
chaque minute, trois familles d'événements :

  actualité   un titre de presse sur une valeur suivie, classé par un lexique
              (catégorie + gravité 0 à 3) ;
  choc_prix   le cours d'une position s'écarte de sa clôture de plus de
              `choc_sigma` fois SA volatilité quotidienne (seuil propre à chaque
              titre, qui suit de lui-même le régime de volatilité) ;
  résultats   publication trimestrielle dans moins de `blocage_resultats_seances`
              séances : pas d'entrée (un stop ne protège pas d'un écart à l'ouverture).

Ce qu'elle fait d'un événement (`decider`) :

  vigilance   message + plus d'ENTRÉE sur le titre pendant `quarantaine_h` ;
  couper      vente de la position ML au marché — jamais sur un simple choc de
              prix : sur les 21 titres du bot (2015→2026), vendre à −3 σ fait
              PERDRE en moyenne (rebond dans 56 % des cas à 5 séances). Il faut
              une actualité grave (gravité ≥ `gravite_coupe`) ET une baisse qui
              la confirme (≤ −`confirmation_sigma`).

Trois modes (`sentinelle.mode` de config.yaml) :

  observation  ne vend jamais ; note ce qu'une coupe aurait donné ;
  actif        coupe sur actualité grave confirmée ;
  auto         coupe une catégorie seulement quand SON bilan le justifie
               (≥ `auto_min_evenements` cas mûris et coupe gagnante en moyenne).

Le bilan (`JournalSentinelle.bilan`) compare, pour chaque événement, le cours
au moment de l'alerte et la clôture `horizon_bilan_seances` séances plus tard :
c'est lui qui dit, chiffres à l'appui, si réagir rapporte.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from exploitation import chemins as _chemins

FICHIER = _chemins.DONNEES / "sentinelle.json"
MODES = ("observation", "actif", "auto")
MARCHE = "*"                    # clé de quarantaine « tout le marché »
_MAX_EVENEMENTS = 1000
_MAX_VUS = 3000
_MAX_OCTETS = 20 * 1024 * 1024  # garde-fou : un fichier d'état emballé n'est pas relu


@dataclass(frozen=True)
class ParamsSentinelle:
    actif:                     bool  = False
    mode:                      str   = "observation"
    intervalle_s:              int   = 60      # relève des actualités et des cours
    choc_sigma:                float = 3.0     # choc de prix d'un titre (en σ quotidiens)
    choc_marche_sigma:         float = 2.5     # choc de l'indice → plus d'entrée du tout
    indice_marche:             str   = "SPY"
    confirmation_sigma:        float = 1.5     # baisse qui confirme une actualité grave
    gravite_vigilance:         int   = 2
    gravite_coupe:             int   = 3
    quarantaine_h:             float = 48.0
    quarantaine_marche_h:      float = 20.0
    blocage_resultats_seances: int   = 2
    age_max_actu_min:          int   = 90      # une actualité plus vieille n'est plus « à chaud »
    max_symboles_par_actu:     int   = 5       # au-delà : revue de marché, pas une nouvelle du titre
    horizon_bilan_seances:     int   = 5
    auto_min_evenements:       int   = 20

    @classmethod
    def from_config(cls, cfg: Optional[dict]) -> "ParamsSentinelle":
        s = (cfg or {}).get("sentinelle") or {}
        kwargs = {}
        for f in fields(cls):
            v = s.get(f.name)
            if v is not None:
                defaut = getattr(cls, f.name)
                kwargs[f.name] = bool(v) if isinstance(defaut, bool) else type(defaut)(v)
        p = cls(**kwargs)
        if p.mode not in MODES:
            p = cls(**{**kwargs, "mode": "observation"})
        return p


# ── Classement d'une actualité ────────────────────────────────────────────────
# (catégorie, gravité, motifs). Titres en anglais (fil Benzinga d'Alpaca) et
# quelques tournures françaises. Le premier motif de la gravité la plus haute gagne.

_LEXIQUE: tuple[tuple[str, int, tuple[str, ...]], ...] = (
    ("fraude_enquete", 3, (
        r"\bfraud", r"accounting (irregularit|scandal|probe)", r"\brestat(e|es|ed|ement)\b",
        r"\b(sec|doj|ftc|justice department) (probe|investigat|charges|sues|subpoena)",
        r"\bsubpoena", r"criminal (probe|investigation|charges)", r"\bfraude\b",
        r"\bindict(ed|ment)\b", r"short[- ]seller report")),
    ("faillite", 3, (
        r"\bbankruptcy\b", r"chapter 11", r"going concern", r"\bdefaults? on\b", r"\bfaillite\b",
        r"\binsolven")),
    ("interdiction_sanction", 3, (
        r"export (ban|curb|restriction|control|license|licence)", r"\bbans? (the )?(sale|sales|export|exports|import|imports)",
        r"restrict\w* (chip|sales|exports?|shipments?)", r"\bsanction(s|ed)?\b", r"\bblacklist",
        r"entity list", r"licen[sc]e requirement", r"\bhalts? (sales|shipments|production)",
        r"\binterdiction\b")),
    ("avertissement_resultats", 3, (
        r"profit warning", r"(cuts?|lowers?|slashes|reduces|trims) (its |full[- ]year |annual |fy\d* )?(guidance|forecast|outlook)",
        r"withdraws? (its )?(guidance|forecast|outlook)", r"warns? (of|on) (lower|weaker|slower|revenue|sales|profit)",
        r"\$[\d.,]+ ?(billion|bn|b|million|m)? (charge|write[- ]?down|write[- ]?off|impairment)",
        r"avertissement sur (ses )?résultats", r"abaisse (ses )?(prévisions|objectifs)")),
    ("resultats_decevants", 2, (
        r"miss(es|ed)? (on )?(q\d |quarterly |revenue |earnings |profit |sales )?(estimates|expectations|forecasts|consensus)",
        r"falls? short", r"\bdisappoint", r"below (estimates|expectations|consensus)", r"weak (guidance|outlook|forecast|demand)")),
    ("degradation", 2, (
        r"\bdowngrad", r"cuts? (price target|rating)", r"lowers? price target", r"\bdégrad")),
    ("litige_regulation", 2, (
        r"\blawsuit\b", r"\bantitrust\b", r"\bsue[sd]?\b", r"class action", r"\brecall(s|ed)?\b",
        r"data breach", r"\bhack(ed|ers)?\b", r"cyber ?attack", r"\bfined?\b", r"\bprobe\b",
        r"\binvestigation\b")),
    ("dirigeant", 2, (
        r"\b(ceo|cfo|chief executive|chief financial officer|chairman) (to )?(resign|step|depart|leav|quit|fired|ousted|out\b)",
        r"(resigns|steps down|ousted|fired) as (ceo|cfo|chief|chairman)",
        r"\b(oust\w*|remov\w*|fires?|fired|firing|replac\w*) .{0,40}\b(ceo|cfo|chief executive|chairman|founder)\b",
        r"\b(ceo|cfo|chief executive|chairman)\b.{0,40}\b(ousted|removed|fired|steps? down|resign\w*|to leave|departure|exit)\b",
        r"prepar\w+ to (remove|oust|replace|fire)\b")),
    ("droits_de_douane", 2, (
        r"\btariffs?\b", r"trade war", r"droits de douane")),
    ("mouvement", 1, (
        r"\b(plunge|plummet|tumble|sink|slump|crash|nosedive)\w*", r"shares (fall|drop|slide|dive)",
        r"\boffering\b", r"\bdilut")),
)
_POSITIF = (
    r"\bbeats?\b", r"(raises?|lifts?|boosts?|hikes?) (its |full[- ]year |annual )?(guidance|forecast|outlook|dividend)",
    r"\bupgrad", r"record (revenue|profit|sales|quarter)", r"\bbuyback\b", r"share repurchase",
    r"(wins?|secures?|lands?) .{0,40}(contract|deal|order)")
_COMPILE = tuple((cat, g, tuple(re.compile(m, re.I) for m in motifs)) for cat, g, motifs in _LEXIQUE)
_COMPILE_POSITIF = tuple(re.compile(m, re.I) for m in _POSITIF)

LIBELLES = {
    "fraude_enquete": "fraude / enquête", "faillite": "faillite / défaut",
    "interdiction_sanction": "interdiction / sanction",
    "avertissement_resultats": "avertissement sur résultats",
    "resultats_decevants": "résultats décevants", "degradation": "dégradation d'analyste",
    "litige_regulation": "litige / régulation", "dirigeant": "départ d'un dirigeant",
    "droits_de_douane": "droits de douane", "mouvement": "forte baisse signalée",
    "choc_prix": "choc de prix", "choc_marche": "choc de marché",
    "positif": "nouvelle favorable", "neutre": "sans portée",
}


@dataclass(frozen=True)
class Classement:
    categorie: str
    gravite:   int      # 0 (rien) → 3 (grave)
    motif:     str = ""


def classer(titre: str, resume: str = "") -> Classement:
    """Catégorie et gravité d'une actualité. Seul le TITRE décide : sur les
    dépêches réelles (essai du 12/11/2026), le résumé créait de fausses alertes
    (un mot comme « fraud » ou « probe » au détour d'un rappel historique)."""
    titre = titre or ""
    meilleur = Classement("neutre", 0)
    for cat, g, motifs in _COMPILE:
        for m in motifs:
            t = m.search(titre)
            if not t:
                continue
            if g > meilleur.gravite:
                meilleur = Classement(cat, g, t.group(0).lower())
            break
    if meilleur.gravite == 0 and any(m.search(titre) for m in _COMPILE_POSITIF):
        return Classement("positif", 0)
    return meilleur


# ── Chocs de prix ─────────────────────────────────────────────────────────────

def sigma_quotidien(clotures, fenetre: int = 60) -> Optional[float]:
    """Écart-type des rendements quotidiens sur `fenetre` séances terminées."""
    try:
        r = clotures.astype(float).pct_change().dropna().tail(fenetre)
    except (AttributeError, TypeError, ValueError):
        return None
    if len(r) < 20:
        return None
    s = float(r.std())
    return s if s == s and s > 0 else None


def ampleur(prix: Optional[float], cloture: Optional[float], sigma: Optional[float]) -> Optional[float]:
    """Écart du cours à la dernière clôture, en σ quotidiens du titre (−3 = forte baisse)."""
    if not prix or not cloture or not sigma or prix <= 0 or cloture <= 0:
        return None
    return (float(prix) / float(cloture) - 1.0) / float(sigma)


# ── Décision ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Decision:
    action:    str            # "ignorer" | "vigilance" | "couper"
    regle:     str            # catégorie retenue pour le bilan
    candidate: bool           # une coupe était-elle envisageable (position + règle) ?
    raison:    str = ""


def bilan_favorable(stat: Optional[dict], p: ParamsSentinelle) -> bool:
    """Mode auto : la coupe d'une catégorie n'est permise que si son bilan le justifie."""
    return bool(stat) and stat.get("n", 0) >= p.auto_min_evenements and stat.get("evite_moy", 0) > 0


def decider(*, classement: Classement, z: Optional[float], en_position: bool,
            p: ParamsSentinelle, bilan: Optional[dict] = None) -> Decision:
    """Que faire d'un événement sur un titre. `z` = ampleur du mouvement en σ
    (None si inconnue : une donnée manquante ne déclenche jamais de vente)."""
    grave = classement.gravite >= p.gravite_coupe
    confirme = z is not None and z <= -abs(p.confirmation_sigma)
    choc = z is not None and z <= -abs(p.choc_sigma)

    if grave and confirme:
        regle = classement.categorie
    elif choc and classement.gravite < p.gravite_vigilance:
        regle = "choc_prix"
    else:
        regle = classement.categorie
    candidate = en_position and ((grave and confirme) or choc)

    if not (classement.gravite >= p.gravite_vigilance or choc):
        return Decision("ignorer", regle, False)

    if candidate:
        if p.mode == "actif" and grave and confirme:
            return Decision("couper", regle, True, "actualité grave confirmée par la baisse")
        if p.mode == "auto" and bilan_favorable((bilan or {}).get(regle), p):
            return Decision("couper", regle, True, f"bilan favorable de la règle « {LIBELLES.get(regle, regle)} »")
        if p.mode == "observation":
            return Decision("vigilance", regle, True, "mode observation : rien n'est vendu")
        if p.mode == "auto":
            return Decision("vigilance", regle, True, "bilan de cette règle encore insuffisant pour vendre")
        return Decision("vigilance", regle, True,
                        "simple choc de prix : pas de vente (historiquement, le cours rebondit plus souvent)")
    if en_position and grave:
        return Decision("vigilance", regle, False, "actualité grave mais baisse non confirmée")
    return Decision("vigilance", regle, False)


# ── Résultats trimestriels ────────────────────────────────────────────────────

def bloque_par_resultats(seances_avant: Optional[int], p: ParamsSentinelle) -> bool:
    """Pas d'entrée si la publication tombe dans les prochaines séances (0 = aujourd'hui)."""
    return (p.blocage_resultats_seances > 0 and seances_avant is not None
            and 0 <= seances_avant <= p.blocage_resultats_seances)


# ── Bilan d'un événement ──────────────────────────────────────────────────────

def evite(prix_evenement: float, clotures, date_evenement, horizon: int) -> Optional[float]:
    """Ce qu'une vente au moment de l'alerte aurait ÉVITÉ (+) ou coûté (−) :
    prix de l'alerte / clôture `horizon` séances APRÈS le jour de l'événement − 1.
    None tant que cette séance n'est pas terminée."""
    try:
        jours = [d.date() if hasattr(d, "date") else d for d in clotures.index]
        jour = date_evenement.date() if hasattr(date_evenement, "date") else date_evenement
        apres = [i for i, d in enumerate(jours) if d > jour]
        if len(apres) < horizon or not prix_evenement or prix_evenement <= 0:
            return None
        fut = float(clotures.iloc[apres[horizon - 1]])
        return float(prix_evenement) / fut - 1.0 if fut > 0 else None
    except (AttributeError, TypeError, ValueError, IndexError):
        return None


# ── Journal (état sur disque) ─────────────────────────────────────────────────

def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).isoformat(timespec="seconds")


def _lire_iso(s) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(s))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


class JournalSentinelle:
    """Événements vus, quarantaines en cours et résultats mûris. Un seul fil
    écrit (la boucle du bot) ; les commandes Telegram ne font que lire."""

    def __init__(self, chemin: Path | str | None = None):
        self.chemin = Path(chemin) if chemin else FICHIER
        self.etat = {"vus": [], "quarantaines": {}, "evenements": []}
        self._charger()

    def _charger(self) -> None:
        try:
            if self.chemin.stat().st_size > _MAX_OCTETS:
                return
            d = json.loads(self.chemin.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(d, dict):
            self.etat["vus"] = list(d.get("vus") or [])[-_MAX_VUS:]
            self.etat["quarantaines"] = dict(d.get("quarantaines") or {})
            self.etat["evenements"] = list(d.get("evenements") or [])[-_MAX_EVENEMENTS:]

    def sauver(self) -> None:
        try:
            self.chemin.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.chemin.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.etat, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.chemin)
        except OSError:
            pass

    # Déjà vu (identifiant d'actualité, ou « titre|règle|jour » pour un choc)
    def deja_vu(self, cle: str) -> bool:
        return str(cle) in self.etat["vus"]

    def marquer(self, cle: str) -> None:
        if not self.deja_vu(cle):
            self.etat["vus"] = (self.etat["vus"] + [str(cle)])[-_MAX_VUS:]

    # Quarantaines (plus d'entrée sur le titre ; MARCHE = sur tout)
    def mettre_en_quarantaine(self, ticker: str, now: datetime, heures: float, raison: str,
                              gravite: int = 0, categorie: str = "") -> None:
        """Prolonge sans jamais raccourcir ; garde l'actualité la plus grave en
        cours (elle sert à réévaluer la position quand le cours bouge)."""
        fin = now + timedelta(hours=float(heures))
        q = self.etat["quarantaines"].get(ticker) or {}
        ancienne = _lire_iso(q.get("jusqua"))
        en_cours = bool(ancienne and ancienne > now)
        if en_cours and ancienne > fin:
            fin = ancienne
        if en_cours and int(q.get("gravite") or 0) > int(gravite):
            gravite, categorie, raison = int(q["gravite"]), q.get("categorie", ""), q.get("raison", raison)
        self.etat["quarantaines"][ticker] = {"jusqua": _iso(fin), "raison": raison,
                                             "gravite": int(gravite), "categorie": categorie}

    def quarantaine(self, ticker: str, now: datetime) -> Optional[dict]:
        q = self.etat["quarantaines"].get(ticker)
        if not q:
            return None
        fin = _lire_iso(q.get("jusqua"))
        return q if fin and fin > now else None

    def purger(self, now: datetime) -> None:
        self.etat["quarantaines"] = {t: q for t, q in self.etat["quarantaines"].items()
                                     if (_lire_iso(q.get("jusqua")) or now) > now}

    def quarantaines_actives(self, now: datetime) -> dict:
        return {t: q for t, q in self.etat["quarantaines"].items() if self.quarantaine(t, now)}

    # Événements
    def noter(self, evenement: dict) -> None:
        self.etat["evenements"] = (self.etat["evenements"] + [evenement])[-_MAX_EVENEMENTS:]

    def derniers(self, n: int = 8) -> list[dict]:
        return list(self.etat["evenements"][-n:])[::-1]

    def a_murir(self) -> list[dict]:
        return [e for e in self.etat["evenements"] if e.get("evite") is None and e.get("prix")]

    def bilan(self) -> dict:
        """Par règle : nombre de cas mûris, gain moyen d'une coupe, part des coupes gagnantes."""
        par: dict[str, list[float]] = {}
        for e in self.etat["evenements"]:
            if e.get("evite") is not None:
                par.setdefault(e.get("regle") or e.get("categorie") or "?", []).append(float(e["evite"]))
        return {k: {"n": len(v), "evite_moy": sum(v) / len(v),
                    "pct_gagnant": sum(1 for x in v if x > 0) / len(v)} for k, v in par.items()}
