import requests
import os
from dotenv import load_dotenv

load_dotenv()

WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")

embeds = [
    {
        "title": "Alertes Marche Boursier — 2026-05-08 14:30",
        "description": "**2 alerte(s) detectee(s)**\nRegime marche : **NORMAL** | VIX : **18.4**",
        "color": 0x16a34a,
        "footer": {"text": "Agent IA — Yahoo Finance | Pas un conseil financier"},
    },
    {
        "title": "[PRIX] FORTE HAUSSE — NVDA",
        "color": 0x16a34a,
        "fields": [
            {"name": "Variation",           "value": "**+6.2%**",  "inline": True},
            {"name": "Prix actuel",         "value": "$142.80",    "inline": True},
            {"name": "Prix precedent (1h)", "value": "$134.46",    "inline": True},
        ],
    },
    {
        "title": "[WHALE] VOLUME ANORMAL — AMD",
        "color": 0x7c3aed,
        "fields": [
            {"name": "Ratio volume",           "value": "**3.8x** la moyenne", "inline": True},
            {"name": "Volume aujourd'hui",     "value": "94,200,000",           "inline": True},
            {"name": "Volume moyen (20j)",     "value": "24,800,000",           "inline": True},
            {"name": "Prix actuel",            "value": "$118.50",              "inline": True},
            {"name": "Valeur totale echangee", "value": "$11,162,700,000",      "inline": True},
        ],
    },
]

resp = requests.post(WEBHOOK_URL, json={"embeds": embeds}, timeout=10)
print(f"Status : {resp.status_code}")
