# Déployer le bot de trading sur le serveur (paper)

Le bot tourne dans `/opt/trading` sur le portable `dreamjob`, à côté de DreamJob
qu'il ne touche pas. Deux conteneurs : **IB Gateway** (connexion IBKR) et **le
bot**. Rien n'est ouvert vers l'extérieur.

Toutes les commandes se tapent dans **Git Bash**, sur ton PC, sauf l'étape 3
(PowerShell administrateur). Pour coller dans Git Bash : clic droit → Paste, ou
`Shift + Inser`.

> **Ne colle jamais un mot de passe, une clé ou un jeton dans une conversation.**
> Ils vont uniquement dans `/opt/trading/.env`, sur le serveur (étape 4).

**Avant de commencer**, une vérification du serveur :

```bash
ssh ubuntu@dreamjob "uname -m && df -h / | tail -1 && free -h | head -2"
```

Attendu : `x86_64` (l'image du bot est prévue pour ce processeur), au moins
5 Go libres sur `/`, et la mémoire disponible (DreamJob tourne déjà).

---

## Étape 1 — Côté IBKR (navigateur, Portail client)

Dans le Portail client IBKR, menu **Paramètres → Paramètres du compte →
Compte de paper trading** :

1. **Identifiant paper** : note le *nom d'utilisateur paper* affiché (différent de
   ton identifiant réel). Si tu n'as pas son mot de passe, réinitialise-le sur
   cette page.
2. **Remise à zéro** : « Réinitialiser le compte de paper trading », montant
   **50 000**. IBKR l'applique en général **le lendemain** : déploie après.
3. **Données de marché** : active « Partager les abonnements aux données de
   marché en temps réel avec le compte paper » (pris en compte sous 24 h). Le bot
   calcule ses signaux avec les cours Yahoo, mais IBKR peut refuser un ordre sur
   une action européenne sans données de marché.

Ensuite, **ne te connecte plus avec l'identifiant paper ailleurs** (TWS, IB
Gateway du PC, application) : IBKR n'accepte qu'une session par identifiant, et
le serveur serait déconnecté.

## Étape 2 — Côté Alpaca (navigateur)

Sur app.alpaca.markets, dans le compte **Paper** :

1. **Remise à zéro** à **50 000 $** (menu du compte paper → *Reset*).
2. **Clés API** : *API Keys → Generate*. Note la clé et le secret (le secret
   n'est affiché qu'une fois). Ils iront directement dans le `.env` du serveur à
   l'étape 4. Les anciennes clés du PC ne marcheront plus : c'est normal.

## Étape 3 — Arrêter l'ancien bot du PC (PowerShell administrateur)

Le bot ne doit tourner qu'à un seul endroit (sinon : ordres en double, et deux
IB Gateway qui se déconnectent l'une l'autre).

1. Ne lance plus le raccourci « Market Agent » ni `launch_bot.bat`.
2. Clic droit sur le menu Démarrer → **Terminal (administrateur)**, puis :

```powershell
schtasks /change /tn "MarketAgent-Allocator" /disable
```
```powershell
schtasks /change /tn "MarketAgent-MomentumPaper" /disable
```

L'allocateur passait chaque soir à 20h des ordres sur le compte Alpaca paper : il
ne doit plus le faire. (Les tâches *Startup* et *Watchdog* sont déjà désactivées ;
*Backup* ne fait que des sauvegardes, on la traitera au ménage final.)

Vérification (doit afficher « Désactivé ») :

```powershell
schtasks /query /tn "MarketAgent-Allocator"
```

## Étape 4 — Déposer les secrets sur le serveur

Dans Git Bash, place-toi dans le dossier du bot :

```bash
cd /c/Users/maxim/market_agent
```

Crée le dossier du bot sur le serveur et dépose le modèle de `.env` (sans aucun
secret dedans) :

```bash
ssh ubuntu@dreamjob "sudo mkdir -p /opt/trading"
```
```bash
tr -d '\r' < deploiement/.env.example | ssh ubuntu@dreamjob "sudo tee /opt/trading/.env >/dev/null && sudo chmod 600 /opt/trading/.env"
```

Puis remplis-le **directement sur le serveur** :

```bash
ssh -t ubuntu@dreamjob "sudo nano /opt/trading/.env"
```

Remplis, après le `=` et sans espace ni guillemets :

| Ligne | Valeur |
|---|---|
| `TWS_USERID` / `TWS_PASSWORD` | identifiant et mot de passe **paper** IBKR (étape 1) |
| `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` | clés paper Alpaca (étape 2) |
| `FRED_API_KEY` | la même que dans le `.env` de ton PC |
| `TELEGRAM_BOT_TOKEN` | le jeton donné par @BotFather |
| `TELEGRAM_CHAT_ID` | ton identifiant Telegram (le même que pour DreamJob) |

Laisse **`SIMULATION=oui`** : au premier démarrage, le bot n'envoie aucun ordre.

Dans nano : flèches pour se déplacer, **Ctrl+O** puis **Entrée** pour enregistrer,
**Ctrl+X** pour quitter.

Vérification (doit afficher `600 root`) :

```bash
ssh ubuntu@dreamjob "sudo stat -c '%a %U' /opt/trading/.env"
```

## Étape 5 — Premier déploiement (en simulation)

```bash
bash deploiement/deployer.sh dreamjob
```

La première fois, comptez 10 à 15 minutes (téléchargement d'IB Gateway et des
bibliothèques). Le script s'arrête avec un message clair s'il manque quelque
chose (par exemple une ligne vide dans le `.env`).

## Étape 6 — Validation sur le téléphone (si IBKR la demande)

Avec un identifiant paper, IBKR ne demande en général pas de validation. Si une
notification **IBKR Mobile** arrive, accepte-la dans les 3 minutes ; sinon la
passerelle réessaie seule. Le bot te prévient sur Telegram si IBKR reste
injoignable plus de 5 minutes.

---

## Vérifications après le démarrage

Attends 5 minutes après la fin du déploiement, puis lance chaque commande et
compare au résultat attendu.

**1. Conteneurs sains**

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose ps"
```
Attendu : deux lignes `Up … (healthy)` (la passerelle peut rester `starting` 3 minutes).

**2. Passerelle connectée au compte paper**

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose logs bot | grep 'IBKR\]'"
```
Attendu : `Compte DU…xx (paper)`, `Connecté à ib-gateway:4004`, `État relu chez IBKR`.

**3. Bot démarré, en simulation**

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose logs bot | grep -E 'Mode |SIMULATION|Version|Modèles|Réconciliation|Cycle #'"
```
Attendu : `Mode PAPER`, `SIMULATION : aucun ordre ne sera envoyé`, la version, `Réconciliation … 0 inconnue(s)`, des lignes `Cycle #`.

**4. Signal de vie à jour**

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose exec -T bot python -m exploitation.battement"
```
Attendu : `dernier battement il y a N s`, avec N inférieur à 60.

**5. Telegram** : sur ton téléphone, le message `🧪 [SIMULATION] 🚀 ML Bot démarré` est arrivé. Envoie `/etat` au bot : il répond avec son état. Si rien n'arrive, test de Telegram seul :

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose exec -T bot python -m exploitation.telegram"
```
Attendu : `message de test envoyé`, et le message sur ton téléphone.

**6. Mémoire de la machine (DreamJob compris)**

```bash
ssh ubuntu@dreamjob "free -h && sudo docker stats --no-stream"
```
Attendu : passerelle sous 1,5 Go, bot sous 1 Go, et au moins 2 Go dans la colonne `available`.

**7. Aucun port IBKR ouvert sur la machine**

```bash
ssh ubuntu@dreamjob "sudo ss -tlnp | grep -E ':(400[1-4]|5900)' || echo 'aucun port IBKR ouvert'"
```
Attendu : `aucun port IBKR ouvert`.

**8. Aucun secret dans les journaux**

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose logs | grep -ciE 'api.telegram.org/bot[0-9]|APCA-API-SECRET'"
```
Attendu : `0`.

**9. Version déployée**

```bash
ssh ubuntu@dreamjob "cat /opt/trading/VERSION"
```
Attendu : le dernier commit (identifiant, date, titre).

Colle-moi les sorties : on corrige ensemble ce qui coince.

---

## Ensuite

**Passer aux ordres paper** (après les vérifications et l'ordre de test) : dans
le `.env`, `SIMULATION=non`, puis recréer le bot.

```bash
ssh -t ubuntu@dreamjob "sudo nano /opt/trading/.env"
```
```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose up -d bot"
```

**Mettre à jour le bot** : committer sur le PC, puis relancer
`bash deploiement/deployer.sh dreamjob`. L'état et les modèles (volumes Docker)
sont conservés.

**Arrêter les achats** sans rien couper : `/stop` sur Telegram, ou

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose exec -T bot touch /data/STOP"
```

Reprise (uniquement depuis le serveur, volontairement) :

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose exec -T bot rm /data/STOP"
```

**Noyau d'allocation** (depuis novembre 2026) — voir les ordres prévus sans rien
envoyer (comptes réels, lecture seule) :

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose exec -T bot python -m ml.noyau --plan"
```

Autoriser la désescalade (après la levée du blocus d'Ormuz ; le bot attend en
plus 10 séances de Brent sous 85 $) :

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose exec -T bot touch /data/desescalade_ok"
```

Rapport par poche à la demande : `/rapport` sur Telegram. Ré-entraîner tous les
modèles (après un changement de features), puis relancer le bot :

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose exec -T bot python -m ml.reentrainer"
```
```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose restart bot"
```

**Tout arrêter** (les positions gardent leurs stops chez les courtiers) :

```bash
ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose stop"
```

## Si ça coince

| Symptôme | Piste |
|---|---|
| Le script dit « … manquant dans .env » | La ligne est vide dans `/opt/trading/.env` : la remplir (étape 4). |
| Passerelle `unhealthy` | Elle se relance seule si son API reste fermée plus de 30 min (`deploiement/ib_sante.sh`, incident du dimanche 08/11). Sinon : `ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose logs --tail 60 ib-gateway"`, et relance à la main `ssh ubuntu@dreamjob "cd /opt/trading && sudo docker compose restart ib-gateway"` ; pour voir son écran : `docker-compose.vnc.yml` (mode d'emploi en tête du fichier). |
| Telegram « Compte IBKR réel refusé » | `TWS_USERID` est l'identifiant réel : mettre l'identifiant **paper**. |
| Ordres européens refusés (données de marché) | Vérifier l'étape 1.3 ; on en reparle avant de changer quoi que ce soit. |
| Construction de l'image en échec | Colle-moi la fin de la sortie du script. |

Ne lance jamais `docker compose config` **sans** `--quiet` : il afficherait les
secrets du `.env` à l'écran.

## Mettre à jour les dépendances

`requirements-bot.txt` fige les versions du conteneur (celles du venv du PC où
les tests passent). Pour en changer une : la mettre à jour dans le venv du PC,
relancer les tests (`venv/Scripts/python.exe -m pytest tests -q`), reporter la
nouvelle version dans `requirements-bot.txt` (xgboost : paquet `xgboost-cpu`,
même numéro), committer, redéployer.
