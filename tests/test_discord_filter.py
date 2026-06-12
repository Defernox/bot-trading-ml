"""Tests du filtre Market Explainer : exclure les passages d'ordres."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

# discord_bot exige DISCORD_BOT_TOKEN + le package discord ; on skip sinon.
try:
    import discord_bot
    _IMPORTABLE = True
except Exception:
    _IMPORTABLE = False

pytestmark = pytest.mark.skipif(not _IMPORTABLE, reason="discord_bot non importable")


class FakeEmbed:
    def __init__(self, title="", description=""):
        self.title = title
        self.description = description
        self.fields = []


# ── Doivent être IGNORÉS (passages d'ordres) ──────────────────

def test_order_executed_ignored():
    assert discord_bot.is_order_notification([FakeEmbed("🟢 Ordre exécuté — NVDA")]) is True


def test_order_executed_dryrun_ignored():
    assert discord_bot.is_order_notification([FakeEmbed("🟢 Ordre exécuté [DRY-RUN] — TSLA")]) is True


def test_stop_loss_ignored():
    assert discord_bot.is_order_notification([FakeEmbed("🛑 Stop-loss déclenché — AAPL")]) is True


def test_take_profit_ignored():
    assert discord_bot.is_order_notification([FakeEmbed("🎯 Take-profit atteint — MSFT")]) is True


def test_position_closed_desc_ignored():
    assert discord_bot.is_order_notification(
        [FakeEmbed("Quelque chose", "Position **NVDA** fermée automatiquement")]
    ) is True


# ── Doivent être ANALYSÉS (tout le reste) ─────────────────────

def test_ml_signal_not_ignored():
    assert discord_bot.is_order_notification([FakeEmbed("📈 Signal ACHAT — NVDA")]) is False


def test_whale_not_ignored():
    assert discord_bot.is_order_notification([FakeEmbed("[WHALE] Berkshire Hathaway")]) is False


def test_vix_not_ignored():
    assert discord_bot.is_order_notification([FakeEmbed("[VIX] SPIKE VIX — PANIQUE")]) is False


def test_insider_not_ignored():
    assert discord_bot.is_order_notification([FakeEmbed("[INSIDER] NOUVEL ACHAT — TSLA")]) is False


def test_price_alert_not_ignored():
    assert discord_bot.is_order_notification([FakeEmbed("[PRIX] FORTE HAUSSE — NVDA")]) is False


def test_empty_not_ignored():
    assert discord_bot.is_order_notification([FakeEmbed("")]) is False
