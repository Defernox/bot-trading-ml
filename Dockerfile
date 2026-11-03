# Image du bot de trading ML pour le serveur (Linux). Construite sur le serveur
# par `docker compose up -d --build`, depuis /opt/trading. Aucun secret dedans :
# .env est exclu (.dockerignore) et les réglages arrivent par docker-compose.yml.
FROM python:3.14.5-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Europe/Paris

# Base des fuseaux horaires du système (heure de Paris / New York des journaux)
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dépendances figées d'abord : cette couche n'est reconstruite que si la liste change
COPY requirements-bot.txt .
RUN pip install -r requirements-bot.txt

# Utilisateur sans droits ; il ne possède QUE ses dossiers d'état. Le code
# appartient à root : le bot ne peut pas le modifier.
RUN groupadd --gid 10001 bot \
 && useradd --uid 10001 --gid bot --no-create-home --shell /usr/sbin/nologin bot \
 && mkdir -p /data /modeles \
 && chown bot:bot /data /modeles

COPY . .

ENV DOSSIER_DONNEES=/data \
    DOSSIER_MODELES=/modeles \
    DOSSIER_JOURNAUX=/data/journaux \
    JOURNAUX_CONSOLE_SEULE=oui \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/cache

USER bot
CMD ["python", "ml_bot.py"]
