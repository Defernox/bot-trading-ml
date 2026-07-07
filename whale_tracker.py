"""
whale_tracker.py — Suivi des portefeuilles institutionnels majeurs ("whales")
==============================================================================
Surveille les dépôts 13F trimestriels des grands gérants (Buffett, Burry,
Ackman, Tepper, Druckenmiller…) via SEC EDGAR — GRATUIT, sans clé API.

Détecte entre deux trimestres :
  • Nouvelles positions (le fonds a ouvert une ligne)
  • Renforcements / allègements significatifs
  • Sorties complètes

Émet des alertes vers :
  • Le dashboard (alert_db, type="WHALE")
  • Discord (embed)

Robustesse :
  • Aucune dépendance externe obligatoire (SEC EDGAR ne requiert qu'un User-Agent).
  • Toutes les requêtes réseau sont protégées → ne plante jamais le bot.
  • Les snapshots sont stockés dans data/whale_holdings.json ;
    les alertes ne se déclenchent qu'au changement de dépôt (pas de spam).

Lancement autonome :
    python whale_tracker.py            # un scan complet
    python whale_tracker.py --list     # liste les fonds suivis
    python whale_tracker.py --quiet    # scan sans envoyer d'alertes (peuplement)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import http_client
import requests

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

log = logging.getLogger("whale_tracker")

ROOT          = Path(__file__).parent
SNAPSHOT_FILE = ROOT / "data" / "whale_holdings.json"
SNAPSHOT_FILE.parent.mkdir(exist_ok=True)

# User-Agent requis par la SEC (identification). Personnalisable via .env.
import os
from dotenv import load_dotenv
load_dotenv()
SEC_UA = os.getenv("SEC_EDGAR_USER_AGENT", "").strip() or "MarketAgent research contact@example.com"

# Seuil de variation pour alerter sur un renforcement/allègement (en % de parts)
CHANGE_THRESHOLD_PCT = 20.0
# Nombre max de positions affichées / alertées par fonds et par scan
TOP_N = 10


# ── Fonds suivis (CIK SEC officiels) ─────────────────────────────────────────
TRACKED_WHALES: list[dict] = [
    {"name": "Berkshire Hathaway",   "manager": "Warren Buffett",        "cik": 1067983},
    {"name": "Scion Asset Mgmt",     "manager": "Michael Burry",         "cik": 1649339},
    {"name": "Pershing Square",      "manager": "Bill Ackman",           "cik": 1336528},
    {"name": "Bridgewater",          "manager": "Ray Dalio",             "cik": 1350694},
    {"name": "Appaloosa",            "manager": "David Tepper",          "cik": 1656456},
    {"name": "Duquesne Family Off.", "manager": "Stanley Druckenmiller", "cik": 1536411},
    {"name": "Renaissance Tech",     "manager": "Jim Simons",            "cik": 1037389},
    {"name": "Third Point",          "manager": "Dan Loeb",              "cik": 1040273},
    {"name": "Greenlight Capital",   "manager": "David Einhorn",         "cik": 1079114},
    {"name": "Tiger Global",         "manager": "Chase Coleman",         "cik": 1167483},
]

_HEADERS = {"User-Agent": SEC_UA, "Accept-Encoding": "gzip, deflate"}


# ── Accès SEC EDGAR ──────────────────────────────────────────────────────────

def _sec_get(url: str, as_json: bool = True):
    """GET SEC avec User-Agent et rate-limit (10 req/s max imposé par la SEC)."""
    time.sleep(0.12)
    r = http_client.get(url, headers=_HEADERS, timeout=20)
    r.raise_for_status()
    return r.json() if as_json else r.text


def _latest_13f_accession(cik: int) -> tuple[str, str] | tuple[None, None]:
    """Retourne (accession_number, filing_date) du dernier 13F-HR du fonds."""
    cik10 = f"{int(cik):010d}"
    sub   = _sec_get(f"https://data.sec.gov/submissions/CIK{cik10}.json")
    recent = sub.get("filings", {}).get("recent", {})
    forms  = recent.get("form", [])
    accs   = recent.get("accessionNumber", [])
    dates  = recent.get("filingDate", [])
    for form, acc, fdate in zip(forms, accs, dates):
        if form and form.startswith("13F-HR"):
            return acc, fdate
    return None, None


def _find_infotable_url(cik: int, accession: str) -> str | None:
    """Localise le fichier XML 'information table' dans le dossier du dépôt."""
    acc_nodash = accession.replace("-", "")
    idx_url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_nodash}/index.json"
    idx = _sec_get(idx_url)
    items = idx.get("directory", {}).get("item", [])
    candidates = []
    for it in items:
        orig = it.get("name") or ""          # nom original (casse préservée pour l'URL)
        low  = orig.lower()                   # version minuscule pour le scoring
        if low.endswith(".xml"):
            # Exclure le fichier "primary_doc.xml" (en-tête, pas les holdings)
            if "primary_doc" in low:
                continue
            score = 0
            if "infotable" in low or "info_table" in low: score += 3
            if "table"   in low: score += 2
            if "holding" in low: score += 2
            if "form13f" in low: score += 1
            candidates.append((score, orig))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    best = candidates[0][1]                    # nom original, casse intacte
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_nodash}/{best}"


def _strip_ns(tag: str) -> str:
    """Retire le namespace XML d'un tag : '{ns}infoTable' → 'infoTable'."""
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _parse_infotable(xml_text: str) -> dict[str, dict]:
    """
    Parse le XML de la table d'information 13F.
    Retourne {cusip: {issuer, value, shares}} agrégé par CUSIP.
    """
    holdings: dict[str, dict] = {}
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        log.warning("  XML 13F illisible : %s", e)
        return holdings

    for elem in root.iter():
        if _strip_ns(elem.tag) != "infoTable":
            continue
        issuer = cusip = ""
        value  = shares = 0.0
        for child in elem:
            tag = _strip_ns(child.tag)
            txt = (child.text or "").strip()
            if tag == "nameOfIssuer":
                issuer = txt
            elif tag == "cusip":
                cusip = txt
            elif tag == "value":
                try: value = float(txt)
                except ValueError: pass
            elif tag == "shrsOrPrnAmt":
                for sub in child:
                    if _strip_ns(sub.tag) == "sshPrnamt":
                        try: shares = float((sub.text or "0").strip())
                        except ValueError: pass
        if not cusip:
            continue
        if cusip in holdings:
            holdings[cusip]["value"]  += value
            holdings[cusip]["shares"] += shares
        else:
            holdings[cusip] = {"issuer": issuer, "value": value, "shares": shares}
    return holdings


def fetch_holdings(cik: int) -> dict | None:
    """
    Récupère les holdings du dernier 13F d'un fonds via SEC EDGAR.
    Retourne {accession, filing_date, holdings:{cusip:{...}}} ou None si indisponible.
    """
    try:
        acc, fdate = _latest_13f_accession(cik)
        if not acc:
            log.info("  Aucun 13F-HR trouvé pour CIK %s", cik)
            return None
        url = _find_infotable_url(cik, acc)
        if not url:
            log.info("  Table d'info introuvable pour CIK %s (%s)", cik, acc)
            return None
        xml_text = _sec_get(url, as_json=False)
        holdings = _parse_infotable(xml_text)
        if not holdings:
            return None
        return {"accession": acc, "filing_date": fdate, "holdings": holdings}
    except requests.HTTPError as e:
        log.warning("  HTTP SEC pour CIK %s : %s", cik, e)
        return None
    except Exception as e:
        log.warning("  Erreur fetch_holdings CIK %s : %s", cik, e)
        return None


# ── Stockage des snapshots ───────────────────────────────────────────────────

def _load_snapshots() -> dict:
    if SNAPSHOT_FILE.exists():
        try:
            return json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_snapshots(data: dict) -> None:
    try:
        from safe_json import dump_atomic
        dump_atomic(SNAPSHOT_FILE, data, indent=1)
    except Exception as e:
        log.warning("Sauvegarde snapshots échouée : %s", e)


# ── Détection de changements ─────────────────────────────────────────────────

def _detect_changes(prev: dict, curr: dict) -> dict:
    """
    Compare deux jeux de holdings (par CUSIP).
    Retourne {new:[], exited:[], increased:[], decreased:[]}.
    """
    prev_h = prev.get("holdings", {}) if prev else {}
    curr_h = curr.get("holdings", {})

    new, exited, increased, decreased = [], [], [], []

    for cusip, h in curr_h.items():
        if cusip not in prev_h:
            new.append({"issuer": h["issuer"], "value": h["value"], "shares": h["shares"]})
        else:
            old_sh = prev_h[cusip].get("shares", 0)
            new_sh = h.get("shares", 0)
            if old_sh > 0:
                delta = (new_sh - old_sh) / old_sh * 100
                if delta >= CHANGE_THRESHOLD_PCT:
                    increased.append({"issuer": h["issuer"], "delta_pct": round(delta, 1),
                                      "value": h["value"]})
                elif delta <= -CHANGE_THRESHOLD_PCT:
                    decreased.append({"issuer": h["issuer"], "delta_pct": round(delta, 1),
                                      "value": h["value"]})

    for cusip, h in prev_h.items():
        if cusip not in curr_h:
            exited.append({"issuer": h["issuer"], "value": h.get("value", 0)})

    # Trier par valeur décroissante
    new.sort(key=lambda x: x["value"], reverse=True)
    increased.sort(key=lambda x: x["value"], reverse=True)
    decreased.sort(key=lambda x: x["value"], reverse=True)
    exited.sort(key=lambda x: x["value"], reverse=True)
    return {"new": new, "exited": exited, "increased": increased, "decreased": decreased}


def _top_holdings(curr: dict, n: int = TOP_N) -> list[dict]:
    h = curr.get("holdings", {})
    items = [{"issuer": v["issuer"], "value": v["value"], "shares": v["shares"]}
             for v in h.values()]
    items.sort(key=lambda x: x["value"], reverse=True)
    total = sum(i["value"] for i in items) or 1
    for i in items:
        i["weight_pct"] = round(i["value"] / total * 100, 1)
    return items[:n]


def _fmt_usd(dollars: float) -> str:
    """Formate une valeur 13F (en dollars depuis la réforme SEC 2023) lisiblement."""
    if dollars >= 1e9:  return f"${dollars/1e9:.1f}Md"
    if dollars >= 1e6:  return f"${dollars/1e6:.0f}M"
    if dollars >= 1e3:  return f"${dollars/1e3:.0f}k"
    return f"${dollars:.0f}"


# ── Alertes ──────────────────────────────────────────────────────────────────

def _emit_alert(whale: dict, changes: dict, curr: dict, quiet: bool = False) -> int:
    """Construit et envoie l'alerte de changements pour un fonds. Retourne nb d'items."""
    n_changes = len(changes["new"]) + len(changes["exited"]) + \
                len(changes["increased"]) + len(changes["decreased"])
    if n_changes == 0:
        return 0
    if quiet:
        return n_changes

    label = f"{whale['name']} ({whale['manager']})"
    lines = []
    fields = []

    if changes["new"]:
        top = changes["new"][:5]
        val = "\n".join(f"🟢 **{x['issuer'][:28]}** — {_fmt_usd(x['value'])}" for x in top)
        fields.append({"name": f"Nouvelles positions ({len(changes['new'])})", "value": val, "inline": False})
        lines.append(f"{len(changes['new'])} nouvelle(s) position(s)")
    if changes["increased"]:
        top = changes["increased"][:4]
        val = "\n".join(f"⬆️ **{x['issuer'][:28]}** +{x['delta_pct']}%" for x in top)
        fields.append({"name": f"Renforcements ({len(changes['increased'])})", "value": val, "inline": True})
        lines.append(f"{len(changes['increased'])} renforcement(s)")
    if changes["decreased"]:
        top = changes["decreased"][:4]
        val = "\n".join(f"⬇️ **{x['issuer'][:28]}** {x['delta_pct']}%" for x in top)
        fields.append({"name": f"Allègements ({len(changes['decreased'])})", "value": val, "inline": True})
        lines.append(f"{len(changes['decreased'])} allègement(s)")
    if changes["exited"]:
        top = changes["exited"][:5]
        val = "\n".join(f"🔴 **{x['issuer'][:28]}**" for x in top)
        fields.append({"name": f"Sorties ({len(changes['exited'])})", "value": val, "inline": False})
        lines.append(f"{len(changes['exited'])} sortie(s)")

    message = f"Dépôt 13F du {curr.get('filing_date','?')} — " + ", ".join(lines)

    try:
        from discord_alert import send_custom_alert
        send_custom_alert(
            alert_type="WHALE",
            title=f"[WHALE] {label}",
            message=message,
            color="#7c3aed",
            fields=fields,
            data={"cik": whale["cik"], "manager": whale["manager"],
                  "filing_date": curr.get("filing_date"), "changes": changes},
        )
    except Exception as e:
        log.warning("Envoi alerte whale échoué : %s", e)
    return n_changes


# ── Scan principal ───────────────────────────────────────────────────────────

def run_scan(quiet: bool = False) -> dict:
    """
    Scanne tous les fonds suivis. Pour chaque nouveau dépôt 13F détecté,
    calcule les changements et émet une alerte.
    Retourne un résumé {scanned, updated, alerts}.
    """
    log.info("Scan whales — %d fonds (SEC EDGAR)", len(TRACKED_WHALES))
    if SEC_UA.endswith("example.com"):
        log.info("  (Astuce : définis SEC_EDGAR_USER_AGENT='Nom email' dans .env "
                 "pour un accès SEC nominatif)")

    snapshots = _load_snapshots()
    scanned = updated = alerts = 0

    for whale in TRACKED_WHALES:
        cik = str(whale["cik"])
        scanned += 1
        log.info("  • %s (%s)…", whale["name"], whale["manager"])
        curr = fetch_holdings(whale["cik"])
        if not curr:
            continue

        prev = snapshots.get(cik)
        prev_acc = prev.get("accession") if prev else None

        # Nouveau dépôt ?
        if prev_acc != curr["accession"]:
            changes = _detect_changes(prev or {}, curr)
            # Premier passage (pas de prev) → on stocke sans alerter (évite le spam)
            if prev is not None:
                n = _emit_alert(whale, changes, curr, quiet=quiet)
                if n:
                    alerts += 1
            updated += 1

        # Toujours stocker l'état courant + le top pour le dashboard
        snapshots[cik] = {
            "name":        whale["name"],
            "manager":     whale["manager"],
            "cik":         whale["cik"],
            "accession":   curr["accession"],
            "filing_date": curr["filing_date"],
            "updated_at":  datetime.now().isoformat(timespec="seconds"),
            "top":         _top_holdings(curr),
            "n_positions": len(curr["holdings"]),
            "total_value": sum(h["value"] for h in curr["holdings"].values()),
            # On garde les holdings complets (par cusip) pour le diff du prochain trimestre
            "holdings":    curr["holdings"],
        }

    _save_snapshots(snapshots)
    log.info("Scan terminé : %d scannés, %d mis à jour, %d alerte(s)", scanned, updated, alerts)
    return {"scanned": scanned, "updated": updated, "alerts": alerts}


# ── API pour le dashboard ────────────────────────────────────────────────────

def get_all_whales() -> list[dict]:
    """Retourne l'état de tous les fonds suivis (sans le détail par cusip)."""
    snaps = _load_snapshots()
    out = []
    for whale in TRACKED_WHALES:
        cik = str(whale["cik"])
        snap = snaps.get(cik)
        if snap:
            out.append({
                "name":        snap["name"],
                "manager":     snap["manager"],
                "cik":         whale["cik"],
                "filing_date": snap.get("filing_date"),
                "updated_at":  snap.get("updated_at"),
                "n_positions": snap.get("n_positions", 0),
                "total_value": snap.get("total_value", 0),
                "top":         snap.get("top", []),
            })
        else:
            out.append({
                "name": whale["name"], "manager": whale["manager"], "cik": whale["cik"],
                "filing_date": None, "n_positions": 0, "total_value": 0, "top": [],
            })
    return out


# ── CLI ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)s  %(message)s")
    parser = argparse.ArgumentParser(description="Suivi 13F des grands fonds")
    parser.add_argument("--list",  action="store_true", help="Lister les fonds suivis")
    parser.add_argument("--quiet", action="store_true", help="Scanner sans envoyer d'alertes")
    args = parser.parse_args()

    if args.list:
        print(f"{'Fonds':<26}{'Gérant':<26}{'CIK'}")
        print("-" * 64)
        for w in TRACKED_WHALES:
            print(f"{w['name']:<26}{w['manager']:<26}{w['cik']}")
    else:
        res = run_scan(quiet=args.quiet)
        print(f"\nRésumé : {res}")
