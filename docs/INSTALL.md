# Installation serveur

NoDock s'installe sur un serveur Debian/Ubuntu unique. Il reste un outil local/LAN : les
apps déployées sont du code de confiance, exécuté directement sur l'hôte.

## Prérequis

- Debian/Ubuntu avec `systemd`
- Python 3.12 ou plus récent pour NoDock lui-même (les apps ont leurs propres runtimes)
- `sudo`
- accès réseau : paquets, runtimes Python/Node, registre aqua, GitHub
- Git authentifié sur le serveur si tes dépôts d'apps sont privés (clé SSH ou jeton)

## Installation

```bash
git clone https://github.com/lfpoulain/nodock.git
cd nodock
sudo bash scripts/install.sh
```

À la fin, l'installateur affiche le compte `admin` et le **mot de passe qu'il a généré** :
note-le, puis change-le si tu veux dans **Paramètres > Compte administrateur**. Pour choisir
le mot de passe dès l'installation :

```bash
sudo env NODOCK_ADMIN_PASSWORD='un-mot-de-passe-solide' bash scripts/install.sh
```

Ouvre ensuite `http://<ip-du-serveur>:8080`. Les variables `NODOCK_ADMIN_*` ne servent qu'au
tout premier démarrage ; une installation existante garde son fichier `nodock.env` et son
mot de passe.

Après 5 mots de passe faux en 15 minutes depuis une même adresse, la connexion est bloquée
pour cette adresse jusqu'à la fin de la fenêtre (voir [SECURITY.md](../SECURITY.md)).

### Ce que fait l'installateur

`scripts/install.sh` est idempotent. Il :

- installe les paquets système nécessaires (Git, Python, venv, Node.js/npm, outils de
  build), ainsi que PM2 s'il est absent ;
- crée l'utilisateur système `nodock` et le dossier de données `/opt/nodock` ;
- installe NoDock dans un venv (`/opt/nodock/venv`) avec les dépendances de
  `requirements.lock` ;
- crée `/etc/nodock/nodock.env` s'il n'existe pas (un fichier existant est conservé) ;
- crée deux services :
  - `nodock-pm2` : le démon PM2 des apps, avec un environnement minimal ;
  - `nodock` : le tableau de bord, qui écrit ses logs dans `/opt/nodock/logs/` ;
- ajoute une rotation des logs (`/etc/logrotate.d/nodock`), puis active et démarre les
  services.

### Installation personnalisée

Les variables d'environnement de l'installateur adaptent l'emplacement et l'utilisateur.
Par exemple, pour un utilisateur existant :

```bash
sudo env NODOCK_HOME=/home/alice/.nodock NODOCK_USER=alice \
  NODOCK_VENV_DIR=/home/alice/nodock/.venv bash scripts/install.sh
```

Lors des mises à jour, réutilise toujours les mêmes valeurs : l'installateur régénère les
services avec les paramètres qu'on lui donne.

## Configuration

Le fichier `/etc/nodock/nodock.env` est lu par le service `nodock` :

```env
NODOCK_HOME="/opt/nodock"
NODOCK_HOST="0.0.0.0"
NODOCK_PORT="8080"
NODOCK_ADMIN_USER="admin"
NODOCK_ADMIN_PASSWORD="change-me"
NODOCK_APP_PORT_MIN="18000"
NODOCK_APP_PORT_MAX="18999"
NODOCK_PM2="/usr/local/bin/pm2"
NODOCK_SECURE_COOKIES="false"
NODOCK_SNAPSHOT_PREDEPLOY_RETENTION="5"
PM2_HOME="/opt/nodock/.pm2"
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
```

| Variable | Défaut | Rôle |
| --- | --- | --- |
| `NODOCK_HOME` | `/opt/nodock` | Données : apps, base, logs, runtimes, outils |
| `NODOCK_HOST` / `NODOCK_PORT` | `0.0.0.0` / `8080` | Adresse d'écoute du tableau de bord |
| `NODOCK_APP_PORT_MIN` / `MAX` | `18000` / `18999` | Plage des ports attribués automatiquement |
| `NODOCK_APP_URL_TEMPLATE` | vide | Liens des apps, ex. `https://{subdomain}.example.com` |
| `NODOCK_APP_HOST` | vide | IP ou hôte des liens directs IP:port |
| `NODOCK_PM2` | `pm2` | Binaire PM2 |
| `NODOCK_SECURE_COOKIES` | `false` | `true` derrière HTTPS |
| `NODOCK_SNAPSHOT_PREDEPLOY_RETENTION` | `5` | Sauvegardes automatiques gardées par app |
| `NODOCK_GITHUB_TOKEN` | vide | Jeton GitHub pour l'API (versions aqua, runtimes) |

Après modification : `sudo systemctl restart nodock`. Redémarrer NoDock n'arrête pas les
apps, qui tournent dans `nodock-pm2`.

## Dossiers

```text
/opt/nodock/
  apps/<app>/        current/ (code), data/ (dossier persistant), venv/ ou node/, aqua/,
                     logs/, snapshots/, nodock.yml (prochain deploy), .env, .nodock/ (état)
  config/            réglages de l'instance (adresses des apps…)
  data/              base SQLite, clé de session
  logs/              logs NoDock et logs des tâches
  runtimes/          Python standalone et Node officiels
  tools/             aqua
```

## Commandes utiles

```bash
sudo systemctl status nodock nodock-pm2
sudo systemctl restart nodock
sudo tail -f /opt/nodock/logs/nodock.err.log
```

Les logs de NoDock sont aussi lisibles dans l'interface (**Journal NoDock**).

## Redémarrage du serveur

Au démarrage, NoDock relance chaque app déployée dont l'état voulu est « en marche ».
L'état voulu est stocké dans `apps/<app>/.nodock/desired-state.json` :

- un deploy, **Démarrer**, **Redémarrer** ou une restauration le passent à « en marche » ;
- **Arrêter** le passe à « arrêté ».

Une app arrêtée volontairement reste donc arrêtée. Si NoDock s'arrête en plein deploy,
la version précédente est restaurée à son redémarrage.

Ne configure pas `pm2 startup` en plus : `pm2 resurrect` relancerait aussi les apps
arrêtées volontairement.

## Mise à jour

1. **Sauvegarde** (voir plus bas).
2. Mets à jour le code, puis relance l'installateur avec les mêmes paramètres :

   ```bash
   cd nodock
   git pull --ff-only
   sudo bash scripts/install.sh
   ```

3. Vérifie le résultat :

   ```bash
   systemctl is-active nodock nodock-pm2
   curl -s http://127.0.0.1:8080/health
   ```

   Puis contrôle tes apps dans l'interface.

La base est migrée automatiquement (Alembic). Le fichier `nodock.env` et les données sont
conservés.

Depuis une version 1.0.x, l'installateur crée le service `nodock-pm2` et remplace une fois
l'ancien démon PM2 : les apps en marche redémarrent une fois.

## Sauvegarde

Sauvegarde au minimum :

- `/etc/nodock/nodock.env` ;
- tout `NODOCK_HOME` : `apps/`, `config/`, `data/`, `runtimes/`, `tools/` ;
- la base SQLite. Copie-la pendant que NoDock tourne avec l'API de sauvegarde SQLite :

  ```bash
  python3 -c "import sqlite3; s=sqlite3.connect('/opt/nodock/data/nodock.db'); d=sqlite3.connect('nodock-backup.db'); s.backup(d)"
  ```

Les sauvegardes de chaque app sont dans `apps/<app>/snapshots/`.

## Accès réseau et sécurité

- N'expose pas NoDock directement sur Internet : passe par un VPN, un tunnel privé ou un
  reverse proxy protégé. `NODOCK_HOST=127.0.0.1` limite l'accès à la machine locale.
- NoDock ne configure pas de reverse proxy : utilise Caddy, Nginx ou Nginx Proxy Manager
  vers le port de chaque app.
- Les apps ne reçoivent jamais l'environnement de NoDock (mot de passe, clés, jetons) :
  seulement leurs propres variables et les variables `NODOCK_APP_*`.

## Désinstallation

```bash
sudo systemctl disable --now nodock nodock-pm2
sudo rm -f /etc/systemd/system/nodock.service /etc/systemd/system/nodock-pm2.service /etc/logrotate.d/nodock
sudo systemctl daemon-reload
```

Les données restent dans `NODOCK_HOME` : supprime ce dossier seulement si tu veux effacer
NoDock et toutes ses apps.
