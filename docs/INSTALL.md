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
| `NODOCK_SECURE_COOKIES` | `false` | `true` derrière HTTPS (active aussi HSTS) |
| `NODOCK_TRUSTED_PROXIES` | `127.0.0.1` | Reverse proxies dont `X-Forwarded-For` est cru (limite de connexions par vraie adresse) |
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

- Sur un réseau local, l'installation par défaut écoute sur `0.0.0.0:8080` en HTTP.
  `NODOCK_HOST=127.0.0.1` limite l'accès à la machine locale.
- Pour un serveur joignable depuis Internet (VPS), utilise une des options ci-dessous :
  jamais le port 8080 en HTTP ouvert sur Internet.
- Les apps ne reçoivent jamais l'environnement de NoDock (mot de passe, clés, jetons) :
  seulement leurs propres variables et les variables `NODOCK_APP_*`.

## Déployer sur un VPS

Deux façons de gérer NoDock à distance. Choisis-en une.

### Option A — VPN (le plus sûr)

NoDock n'est joignable que par ton réseau privé : rien n'est exposé sur Internet.
Avec [Tailscale](https://tailscale.com) (ou WireGuard) installé sur le VPS et sur tes
appareils :

```bash
sudo env NODOCK_HOST=100.x.y.z bash scripts/install.sh   # l'IP Tailscale du VPS
```

Puis ouvre `http://100.x.y.z:8080` depuis un appareil du tailnet, et ferme le reste avec le
pare-feu (`sudo ufw allow OpenSSH && sudo ufw enable`). Le trafic est chiffré par le VPN.

### Option B — HTTPS public avec un nom de domaine

1. Crée un enregistrement DNS `A` (et `AAAA` si IPv6) `nodock.example.com` → IP du VPS.
2. Lance l'installateur avec le domaine :

   ```bash
   sudo env NODOCK_DOMAIN=nodock.example.com bash scripts/install.sh
   ```

   L'installateur alors :
   - fait écouter NoDock sur `127.0.0.1` seulement, avec des cookies `Secure` et HSTS ;
   - installe **Caddy**, qui obtient un certificat Let's Encrypt et sert
     `https://nodock.example.com` (fichier `/etc/caddy/nodock.caddy`, importé par
     `/etc/caddy/Caddyfile`) ;
   - active le pare-feu **ufw** : seuls SSH (ports lus dans la config de `sshd`), 80 et 443
     restent ouverts. Le port 8080 et les ports des apps (18000-18999) sont fermés depuis
     l'extérieur. Une règle SSH déjà présente (par exemple limitée à ton IP) est gardée
     telle quelle : l'installateur n'ouvre pas le port SSH à tout le monde par-dessus.
3. Connecte-toi, puis **Paramètres → Double authentification → Activer** : ajoute la clé
   dans Aegis, 2FAS, Google Authenticator, Bitwarden… À chaque connexion, NoDock demande
   ensuite le mot de passe puis un code à 6 chiffres.

Options de l'installateur en mode VPS :

| Variable | Défaut | Rôle |
| --- | --- | --- |
| `NODOCK_DOMAIN` | vide | Active le mode VPS (Caddy + HTTPS + écoute locale) et la publication des apps |
| `NODOCK_PROXY` | `1` avec un domaine | `1` sans domaine : publication des apps seulement (NoDock reste privé) |
| `NODOCK_PUBLIC_IPS` | vide | IP publiques du serveur pour la vérification DNS (serveur derrière un NAT) |
| `NODOCK_ALLOWED_IPS` | vide | N'accepte que ces IP/plages, ex. `"203.0.113.4 2001:db8::/32"` |
| `NODOCK_FIREWALL` | `1` avec un domaine | `0` pour ne pas toucher au pare-feu |
| `NODOCK_HARDEN` | `1` | `0` pour retirer le bac à sable systemd des services |
| `NODOCK_SEPARATE_APPS` | `1` | `0` : les apps tournent avec l'utilisateur de NoDock (sans isolation) |
| `NODOCK_APPS_HOST` | `127.0.0.1` avec la publication, sinon `0.0.0.0` | Adresse d'écoute des commandes de démarrage proposées par NoDock (à mettre dans `nodock.env`) |
| `NODOCK_CADDY_ADMIN_SOCKET` | `1` | Avec la publication : l'API admin de Caddy passe du port 2019 à un socket Unix réservé à `caddy`. `0` pour ne pas y toucher. Une directive `admin` déjà présente dans le Caddyfile est gardée |

Une installation existante passe en mode VPS en relançant l'installateur avec
`NODOCK_DOMAIN` (et les mêmes `NODOCK_HOME`, `NODOCK_USER`… qu'avant) : `NODOCK_HOST` et
`NODOCK_SECURE_COOKIES` sont mis à jour dans `nodock.env`.

### Publier les apps sur Internet

En mode VPS, chaque app a un onglet **Publication** : un nom de domaine, et l'app est en ligne
en HTTPS (certificat Let's Encrypt obtenu par Caddy), sans toucher à un fichier de config.

- **Vérification DNS** avant de publier : NoDock vérifie que le domaine pointe vers ce serveur
  (sinon Let's Encrypt échoue). Derrière un NAT, indique l'IP publique avec
  `NODOCK_PUBLIC_IPS`, ou coche « publier quand même ».
- **Certificat** : l'onglet affiche l'état HTTPS (en attente, valide, jours restants).
- **Protection** facultative par app : liste d'IP autorisées et/ou mot de passe (le navigateur
  le demande ; seule une empreinte bcrypt est gardée).
- **Visites** : les 100 dernières requêtes (heure, IP, URL, statut, durée).
- **App arrêtée** : les visiteurs voient une page « service momentanément indisponible ».
- **Suppression** : une app supprimée disparaît de Caddy. **Retirer d'Internet** la dépublie
  en gardant ses réglages.

Une publication s'applique tout de suite et suit les deploys (le port déployé). La liste de
toutes les apps publiées est dans **Paramètres → Publication des apps sur Internet**.

Pour publier les apps sans exposer NoDock lui-même (NoDock par Tailscale, apps publiques) :

```bash
sudo env NODOCK_PROXY=1 NODOCK_HOST=100.x.y.z bash scripts/install.sh
```

**Sécurité** : les apps tournent avec le même utilisateur que NoDock, donc NoDock ne reçoit
aucun droit sur Caddy. Il écrit seulement une liste (`NODOCK_HOME/config/proxy/sites.json` :
domaines, port, IP, empreinte). L'unité root `nodock-proxy.path` la relit avec
`/usr/local/lib/nodock/proxy-apply.py` (copie appartenant à root), refuse tout ce qui n'est pas
un domaine vers un port local (jamais le domaine de NoDock, ni le port de NoDock ou l'API admin
de Caddy), écrit `/etc/caddy/nodock-apps.caddy`, le fait valider par Caddy puis recharge Caddy.
En cas de refus, la configuration précédente reste en place et l'erreur s'affiche dans NoDock.

Diagnostic : `systemctl status nodock-proxy.path nodock-proxy caddy`,
`cat /var/lib/nodock-proxy/status.json`, journaux d'accès dans `/var/log/caddy/nodock/`.

Pour un port brut sans Caddy : `sudo ufw allow 18001/tcp`.

### Dépôts privés GitHub

**Paramètres → GitHub** connecte une app GitHub privée (voir [GUIDE.md](GUIDE.md#dépôts-privés-github)).
Sa clé privée est dans `NODOCK_HOME/data/github/` (lisible par l'utilisateur NoDock seulement).
Les jetons demandés à GitHub sont limités aux dépôts choisis, en lecture seule, et valables une
heure ; Git les reçoit par variables d'environnement, jamais dans une URL, une commande ou un log.
Il faut `openssl` sur le serveur (installé par l'installateur).

Autre possibilité, pour GitLab, Gitea ou un autre hébergeur : une clé SSH de déploiement pour
l'utilisateur NoDock (`sudo -u nodock ssh-keygen -t ed25519`, puis ajoute la clé publique
`/opt/nodock/.ssh/id_ed25519.pub` au dépôt) et une URL `git@...`.

### Isolation des apps

Par défaut (`NODOCK_SEPARATE_APPS=1`), les apps ne tournent plus avec l'utilisateur de NoDock :

- l'utilisateur `nodock-apps` fait tourner PM2, les apps, et toutes les commandes qui
  exécutent leur code (installation, build, migrations, `pip freeze`, outils) ;
- il ne peut lire ni la base de NoDock, ni la clé de session, ni la double authentification,
  ni la clé GitHub, ni les variables partagées, ni `/etc/nodock/nodock.env` : une app
  compromise ne peut pas prendre la main sur NoDock ;
- NoDock lui passe ces commandes par le service `nodock-runner` (socket local, sans root ni
  `sudo`). S'il est arrêté, rien ne se lance à la place avec l'utilisateur de NoDock :
  `sudo systemctl status nodock-runner`.

**Mise à jour d'une installation existante** : l'installateur crée `nodock-apps`, donne les
dossiers des apps au groupe `nodock-apps`, puis démarre un nouveau démon PM2 avec cet
utilisateur. NoDock relance aussitôt les apps qui doivent tourner : elles s'arrêtent quelques
secondes.

**Limite** : si `NODOCK_HOME` est dans un dossier personnel (`/home/alice/...`),
`nodock-apps` ne peut pas y accéder ; l'installateur le signale et garde les apps sous
l'utilisateur de NoDock. Utilise `NODOCK_HOME=/opt/nodock` pour l'isolation.

Les apps partagent encore un même utilisateur et peuvent lire les fichiers des autres apps.
`NODOCK_SEPARATE_APPS=0` revient à l'ancien fonctionnement.

### Bac à sable systemd

Par défaut (`NODOCK_HARDEN=1`), `nodock` et `nodock-pm2` tournent avec `NoNewPrivileges`,
`ProtectSystem=full`, `PrivateTmp`, sans aucune capability, et `ProtectHome` quand
`NODOCK_HOME` n'est pas sous `/home` (`nodock-runner` aussi). Une app ne peut donc ni utiliser `sudo`, ni écrire dans
`/usr` ou `/etc`. Si une app en a vraiment besoin, réinstalle avec `NODOCK_HARDEN=0`.

### Secours : 2FA ou mot de passe perdu

Sur le serveur, en SSH (adapte l'utilisateur, `NODOCK_HOME` et le venv à ton installation) :

```bash
# Téléphone perdu : désactive la double authentification
sudo -u nodock env NODOCK_HOME=/opt/nodock /opt/nodock/venv/bin/nodock disable-2fa

# Mot de passe oublié : en saisir un nouveau
sudo -u nodock env NODOCK_HOME=/opt/nodock /opt/nodock/venv/bin/nodock reset-password
```

Les deux commandes déconnectent toutes les sessions ouvertes.

### Bonnes pratiques

- SSH par clé uniquement (`PasswordAuthentication no`), et `unattended-upgrades` pour les
  mises à jour de sécurité de Debian/Ubuntu.
- Le mot de passe initial reste dans `/etc/nodock/nodock.env` (lisible par root seulement) ;
  il ne sert qu'au premier démarrage : change-le dans **Paramètres**.
- Ne déploie que du code de confiance : une app tourne avec l'utilisateur NoDock et peut lire
  les autres apps (voir [SECURITY.md](../SECURITY.md)).

## Désinstallation

```bash
sudo systemctl disable --now nodock nodock-pm2
sudo rm -f /etc/systemd/system/nodock.service /etc/systemd/system/nodock-pm2.service /etc/logrotate.d/nodock
sudo systemctl disable --now nodock-proxy.path
sudo rm -f /etc/systemd/system/nodock-proxy.* /usr/local/lib/nodock/proxy-apply.py /etc/nodock/proxy.conf
sudo rm -f /etc/caddy/nodock.caddy /etc/caddy/nodock-apps.caddy   # retire aussi les lignes import du Caddyfile
sudo systemctl daemon-reload
```

Les données restent dans `NODOCK_HOME` : supprime ce dossier seulement si tu veux effacer
NoDock et toutes ses apps.
