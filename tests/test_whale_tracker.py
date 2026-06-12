"""Tests du suivi whales 13F (whale_tracker.py) — sans accès réseau."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import whale_tracker as wt


# ── Fonds suivis ──────────────────────────────────────────────

def test_tracked_whales_non_empty():
    assert len(wt.TRACKED_WHALES) >= 5


def test_tracked_whales_have_valid_cik():
    for w in wt.TRACKED_WHALES:
        assert isinstance(w["cik"], int) and w["cik"] > 0
        assert w["name"] and w["manager"]


def test_cik_unique():
    ciks = [w["cik"] for w in wt.TRACKED_WHALES]
    assert len(ciks) == len(set(ciks))


# ── Formatage des montants ────────────────────────────────────

def test_fmt_usd_billions():
    assert wt._fmt_usd(57_800_000_000) == "$57.8Md"


def test_fmt_usd_millions():
    assert wt._fmt_usd(912_000_000) == "$912M"


def test_fmt_usd_thousands():
    assert wt._fmt_usd(13_000) == "$13k"


# ── Parsing XML 13F ───────────────────────────────────────────

_SAMPLE_13F = """<?xml version="1.0"?>
<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">
  <infoTable>
    <nameOfIssuer>APPLE INC</nameOfIssuer>
    <cusip>037833100</cusip>
    <value>57800000000</value>
    <shrsOrPrnAmt><sshPrnamt>915000000</sshPrnamt></shrsOrPrnAmt>
  </infoTable>
  <infoTable>
    <nameOfIssuer>COCA COLA CO</nameOfIssuer>
    <cusip>191216100</cusip>
    <value>30000000000</value>
    <shrsOrPrnAmt><sshPrnamt>400000000</sshPrnamt></shrsOrPrnAmt>
  </infoTable>
</informationTable>"""


def test_parse_infotable_basic():
    h = wt._parse_infotable(_SAMPLE_13F)
    assert len(h) == 2
    assert h["037833100"]["issuer"] == "APPLE INC"
    assert h["037833100"]["value"] == 57_800_000_000
    assert h["037833100"]["shares"] == 915_000_000


def test_parse_infotable_aggregates_same_cusip():
    xml = _SAMPLE_13F.replace("COCA COLA CO", "APPLE INC").replace("191216100", "037833100")
    h = wt._parse_infotable(xml)
    # les deux lignes APPLE doivent être agrégées
    assert len(h) == 1
    assert h["037833100"]["value"] == 57_800_000_000 + 30_000_000_000


def test_parse_infotable_empty_on_garbage():
    assert wt._parse_infotable("not xml at all <<<") == {}


def test_strip_ns():
    assert wt._strip_ns("{http://x}infoTable") == "infoTable"
    assert wt._strip_ns("infoTable") == "infoTable"


# ── Détection de changements ──────────────────────────────────

def _holdings(*items):
    return {"holdings": {cusip: {"issuer": iss, "value": v, "shares": s}
                         for cusip, iss, v, s in items}}


def test_detect_new_position():
    prev = _holdings(("A", "Apple", 100, 10))
    curr = _holdings(("A", "Apple", 100, 10), ("B", "Nvidia", 200, 20))
    ch = wt._detect_changes(prev, curr)
    assert len(ch["new"]) == 1
    assert ch["new"][0]["issuer"] == "Nvidia"


def test_detect_exited_position():
    prev = _holdings(("A", "Apple", 100, 10), ("B", "Nvidia", 200, 20))
    curr = _holdings(("A", "Apple", 100, 10))
    ch = wt._detect_changes(prev, curr)
    assert len(ch["exited"]) == 1
    assert ch["exited"][0]["issuer"] == "Nvidia"


def test_detect_increase():
    prev = _holdings(("A", "Apple", 100, 100))
    curr = _holdings(("A", "Apple", 150, 150))   # +50% de parts
    ch = wt._detect_changes(prev, curr)
    assert len(ch["increased"]) == 1
    assert ch["increased"][0]["delta_pct"] == 50.0


def test_detect_decrease():
    prev = _holdings(("A", "Apple", 100, 100))
    curr = _holdings(("A", "Apple", 50, 50))   # -50%
    ch = wt._detect_changes(prev, curr)
    assert len(ch["decreased"]) == 1


def test_small_change_ignored():
    prev = _holdings(("A", "Apple", 100, 100))
    curr = _holdings(("A", "Apple", 105, 105))   # +5% < seuil 20%
    ch = wt._detect_changes(prev, curr)
    assert ch["increased"] == [] and ch["decreased"] == []


def test_top_holdings_sorted_and_weighted():
    curr = _holdings(("A", "Small", 10, 1), ("B", "Big", 90, 9))
    top = wt._top_holdings(curr, n=5)
    assert top[0]["issuer"] == "Big"
    assert top[0]["weight_pct"] == 90.0


def test_detect_changes_empty_prev():
    """Premier passage : prev vide → tout est 'new', pas de crash."""
    curr = _holdings(("A", "Apple", 100, 10))
    ch = wt._detect_changes({}, curr)
    assert len(ch["new"]) == 1
