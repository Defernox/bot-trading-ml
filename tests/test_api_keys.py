"""Tests du registre central des clés API (api_keys.py)."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import api_keys


def test_registry_non_empty():
    assert len(api_keys.REGISTRY) >= 8


def test_every_entry_has_required_fields():
    required = {"id", "name", "purpose", "url", "tier", "category", "required"}
    for entry in api_keys.REGISTRY:
        assert required.issubset(entry.keys()), f"Champs manquants dans {entry}"


def test_ids_are_unique():
    ids = [e["id"] for e in api_keys.REGISTRY]
    assert len(ids) == len(set(ids))


def test_categories_are_known():
    allowed = {"core", "trading", "data", "whales", "notif"}
    for e in api_keys.REGISTRY:
        assert e["category"] in allowed


def test_status_never_exposes_values(monkeypatch):
    monkeypatch.setenv("FINNHUB_API_KEY", "super_secret_value_123")
    st = api_keys.status()
    flat = str(st)
    assert "super_secret_value_123" not in flat
    # mais le statut configured doit être True
    finn = next(s for s in st if s["id"] == "FINNHUB_API_KEY")
    assert finn["configured"] is True


def test_is_configured_true_false(monkeypatch):
    monkeypatch.setenv("POLYGON_API_KEY", "abc")
    assert api_keys.is_configured("POLYGON_API_KEY") is True
    monkeypatch.setenv("POLYGON_API_KEY", "")
    assert api_keys.is_configured("POLYGON_API_KEY") is False


def test_is_configured_whitespace_only(monkeypatch):
    monkeypatch.setenv("NEWSAPI_KEY", "   ")
    assert api_keys.is_configured("NEWSAPI_KEY") is False


def test_summary_structure():
    sm = api_keys.summary()
    assert {"total", "configured", "required_missing", "by_category"}.issubset(sm.keys())
    assert sm["total"] == len(api_keys.REGISTRY)
    assert isinstance(sm["required_missing"], list)


def test_status_has_configured_bool():
    for s in api_keys.status():
        assert isinstance(s["configured"], bool)


def test_get_returns_default_when_absent(monkeypatch):
    monkeypatch.delenv("DOES_NOT_EXIST_KEY", raising=False)
    assert api_keys.get("DOES_NOT_EXIST_KEY", "fallback") == "fallback"
