#!/usr/bin/env bash
# Envoie le dernier commit du bot de trading sur le serveur, puis (re)construit
# et relance ses conteneurs. Depuis ton PC, dans Git Bash, dossier du bot :
#
#     bash deploiement/deployer.sh dreamjob
#
# « dreamjob » est le nom du serveur sur Tailscale (son adresse IP marche aussi) ;
# compte « ubuntu » par défaut, un autre s'écrit en entier (moi@dreamjob).
# Rien ne passe par GitHub : le code part de ton PC.
#
# Le fichier .env n'est JAMAIS envoyé : les secrets se déposent à la main, une
# fois (deploiement/GUIDE.md, étape 4). Le script ne touche à rien en dehors de
# /opt/trading : ni DreamJob, ni tailscale serve, ni le pare-feu.
set -euo pipefail

SERVEUR="${1:?Usage : bash deploiement/deployer.sh <serveur>}"
if [[ "$SERVEUR" == *@* ]]; then CIBLE="$SERVEUR"; else CIBLE="ubuntu@${SERVEUR}"; fi

DOSSIER=/opt/trading
# Essai local du script uniquement (dossier jetable dont le nom contient « essai »)
if [[ "${DEPLOIEMENT_ESSAI:-}" == 1 && "${DOSSIER_ESSAI:-}" == *essai* ]]; then
  DOSSIER="$DOSSIER_ESSAI"
fi

RACINE="$(cd "$(dirname "$0")/.." && pwd)"
cd "$RACINE"

if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo "Attention : des modifications ne sont pas committées — c'est le dernier commit qui part." >&2
fi

# sudo sans mot de passe (réglé sur le serveur lors de l'installation de DreamJob) :
# sans terminal, il ne pourrait pas en demander un.
if ! ssh "$CIBLE" "sudo -n true" 2>/dev/null; then
  echo "Connexion à $CIBLE impossible, ou sudo y demande un mot de passe." >&2
  exit 1
fi

# Les secrets doivent être déposés AVANT le premier déploiement
if ! ssh "$CIBLE" "sudo test -f $DOSSIER/.env"; then
  echo "Il manque $DOSSIER/.env sur le serveur : dépose-le d'abord (deploiement/GUIDE.md, étape 4)." >&2
  exit 1
fi
DROITS="$(ssh "$CIBLE" "sudo stat -c %a $DOSSIER/.env")"
if [[ "$DROITS" != "600" ]]; then
  echo "Attention : $DOSSIER/.env a les droits $DROITS au lieu de 600." >&2
  echo "   Corrige avec :  ssh $CIBLE \"sudo chmod 600 $DOSSIER/.env\"" >&2
fi

VERSION="$(git log -1 --format='%h du %cs — %s')"
echo "== Code : $VERSION"
# git archive n'envoie que ce que git suit : ni .env, ni data/, ni models/, ni venv/.
# core.autocrlf=false : fins de ligne Linux, quel que soit le réglage du PC.
ssh "$CIBLE" "sudo rm -rf $DOSSIER/.nouveau && sudo mkdir -p $DOSSIER/.nouveau"
git -c core.autocrlf=false archive --format=tar HEAD | ssh "$CIBLE" "sudo tar -x -C $DOSSIER/.nouveau"
printf '%s\n' "$VERSION" | ssh "$CIBLE" "sudo tee $DOSSIER/.nouveau/VERSION >/dev/null"

# Remplacement complet du code (un fichier supprimé du dépôt disparaît aussi du
# serveur), sauf .env. L'état du bot et ses modèles vivent dans des volumes
# Docker, pas dans ce dossier : ils ne sont pas touchés.
ssh "$CIBLE" "sudo test -f $DOSSIER/.nouveau/docker-compose.yml \
  && sudo find $DOSSIER -mindepth 1 -maxdepth 1 ! -name .env ! -name .nouveau -exec rm -rf {} + \
  && sudo bash -c 'shopt -s dotglob && mv $DOSSIER/.nouveau/* $DOSSIER/ && rmdir $DOSSIER/.nouveau'"

echo "== Vérification de la configuration (variables du .env)"
# --quiet : valide sans RIEN afficher (la configuration complète contiendrait les secrets)
ssh "$CIBLE" "cd $DOSSIER && sudo docker compose config --quiet"

echo "== Construction et (re)démarrage (10 à 15 minutes la première fois)"
ssh "$CIBLE" "cd $DOSSIER && sudo docker compose up -d --build && sudo docker compose ps"

echo
echo "Déployé : $VERSION"
echo "Journaux du bot :  ssh $CIBLE \"cd $DOSSIER && sudo docker compose logs -f bot\""
