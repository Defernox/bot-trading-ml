import os
import asyncio
import requests
import discord
from dotenv import load_dotenv

load_dotenv()

# Validation des variables d'environnement au démarrage
_bot_token  = os.getenv("DISCORD_BOT_TOKEN")
_channel_id = os.getenv("DISCORD_CHANNEL_ID")

if not _bot_token:
    raise RuntimeError("DISCORD_BOT_TOKEN manquant dans le fichier .env")
if not _channel_id:
    raise RuntimeError("DISCORD_CHANNEL_ID manquant dans le fichier .env")

BOT_TOKEN  = _bot_token
CHANNEL_ID = int(_channel_id)
OLLAMA_URL   = "http://localhost:11434/api/chat"
OLLAMA_MODEL = "llama3.2"

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

# Sémaphore : 1 seule requête Ollama à la fois (évite les timeouts en cascade)
_ollama_sem = asyncio.Semaphore(1)


# Notifications de passage d'ordres / exécutions à NE PAS analyser
# (l'IA explique tout SAUF les confirmations d'ordres : ouverture, stop, take-profit)
_ORDER_KEYWORDS = (
    "ordre exécuté", "ordre execute",
    "take-profit", "take profit",
    "stop-loss", "stop loss",
    "fermée automatiquement", "fermee automatiquement",
    "ordre passé", "ordre passe",
)


def is_order_notification(embeds: list[discord.Embed]) -> bool:
    """True si l'embed est une confirmation de passage d'ordre (à ignorer)."""
    for embed in embeds:
        text = ((embed.title or "") + " " + (embed.description or "")).lower()
        if any(kw in text for kw in _ORDER_KEYWORDS):
            return True
    return False


def embeds_to_text(embeds: list[discord.Embed]) -> str:
    parts = []
    for embed in embeds:
        if embed.title:
            parts.append(f"ALERTE: {embed.title}")
        if embed.description:
            parts.append(embed.description)
        for field in embed.fields:
            parts.append(f"  {field.name}: {field.value}")
        parts.append("")
    return "\n".join(parts).strip()


def split_message(text: str, limit: int = 1900) -> list[str]:
    """Découpe le texte aux sauts de ligne pour ne pas casser le markdown."""
    if len(text) <= limit:
        return [text]

    chunks = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > limit:
            if current:
                chunks.append(current.rstrip())
            current = line
        else:
            current += line
    if current.strip():
        chunks.append(current.rstrip())
    return chunks


def get_explanation(alert_text: str) -> str:
    payload = {
        "model": OLLAMA_MODEL,
        "stream": False,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Tu es un analyste financier senior spécialisé en trading quantitatif et analyse technique. "
                    "Tu travailles pour un hedge fund et tu reçois des alertes de surveillance en temps réel. "
                    "Ton rôle est d'interpréter chaque signal avec rigueur : contexte macro, structure de marché, "
                    "niveaux techniques clés, flux institutionnels, et probabilité de continuation. "
                    "Tu parles à un investisseur averti qui comprend les termes financiers. "
                    "Sois direct, précis, et dense en information. Termine toujours par un disclaimer."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Alertes reçues :\n\n{alert_text}\n\n"
                    "Pour chaque alerte, analyse :\n"
                    "**Signal** : nature exacte du mouvement détecté\n"
                    "**Contexte macro/sectoriel** : qu'est-ce qui peut expliquer ce signal aujourd'hui ?\n"
                    "**Structure technique** : niveaux supports/résistances, tendance en cours, momentum\n"
                    "**Flux & sentiment** : ce que le volume ou les insiders révèlent sur le comportement institutionnel\n"
                    "**Probabilité & scénarios** : scénario haussier vs baissier, niveaux à surveiller\n"
                    "**Risque** : qu'est-ce qui pourrait invalider ce signal ?\n\n"
                    "Réponds en français. Format lisible Discord (gras, tirets). "
                    "⚠️ Disclaimer obligatoire en fin de message."
                ),
            },
        ],
    }
    resp = requests.post(OLLAMA_URL, json=payload, timeout=120)
    resp.raise_for_status()

    data = resp.json()
    # Robustesse : gérer les formats de réponse inattendus
    if "message" not in data or "content" not in data["message"]:
        raise ValueError(f"Réponse Ollama inattendue : {list(data.keys())}")
    return data["message"]["content"]


@client.event
async def on_ready():
    print(f"[BOT] Connecté en tant que {client.user}")
    print(f"[BOT] Écoute du channel {CHANNEL_ID}")


@client.event
async def on_message(message: discord.Message):
    if message.channel.id != CHANNEL_ID:
        return
    if not message.webhook_id:
        return
    if not message.embeds:
        return

    titles = [e.title or "" for e in message.embeds]
    if all("Alertes Marche Boursier" in t or t == "" for t in titles):
        return

    # Ne pas analyser les passages d'ordres (exécutions, stops, take-profit)
    if is_order_notification(message.embeds):
        print("[BOT] Passage d'ordre détecté — analyse IA ignorée")
        return

    alert_text = embeds_to_text(message.embeds)
    if not alert_text:
        return

    # Message déjà analysé (fil existant) — ex. redémarrage du bot
    if message.flags.has_thread:
        return

    try:
        thread = await message.create_thread(
            name="Analyse IA",
            auto_archive_duration=60,
        )

        # On attend notre tour (Ollama ne tourne qu'une analyse à la fois)
        async with _ollama_sem:
            async with thread.typing():
                explanation = await asyncio.to_thread(get_explanation, alert_text)

        for chunk in split_message(explanation):
            await thread.send(chunk)

    except discord.HTTPException as e:
        if e.code == 160004:   # "A thread has already been created" → bénin
            return
        print(f"[BOT] Erreur Discord : {e}")
    except requests.RequestException as e:
        print(f"[BOT] Erreur Ollama (réseau) : {e}")
    except ValueError as e:
        print(f"[BOT] Erreur Ollama (format) : {e}")


if __name__ == "__main__":
    client.run(BOT_TOKEN)
