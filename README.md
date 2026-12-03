<p align="center"><img src="docs/logo.png" alt="NoDock" width="200"></p>

<p align="center"><b>Deploy Python scripts, small Node apps and static sites from Git to one Debian/Ubuntu server.<br>
No Docker, and you always know what is running.</b></p>

<p align="center">
  <a href="https://github.com/lfpoulain/nodock/actions/workflows/tests.yml"><img src="https://github.com/lfpoulain/nodock/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-3b82f6" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/platform-Debian%20%7C%20Ubuntu-22c7ee" alt="Debian / Ubuntu">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-34d399" alt="MIT license"></a>
</p>

<p align="center"><a href="#english">English</a> · <a href="#français">Français</a></p>

<p align="center"><img src="docs/screenshots/dashboard.png" alt="NoDock dashboard: running apps, apps to check, pending changes and new commits" width="900"></p>

## English

NoDock is a small web dashboard for a single server. Paste a Git URL: NoDock detects how to
run the app, shows you a recap, then deploys it with its own runtime, environment, port and
PM2 process. Files stay files and logs stay logs: nothing is hidden in an image.

- **No Docker** for a bot, a scheduled script or a small API: less memory, nothing to
  rebuild, debugging straight on the host.
- **Reproducible without the host**: each app gets a standalone Python or an official Node
  (SHA-256 checked), its own venv or npm, and pinned CLI tools (`yq`, `ffmpeg`…) through
  [aqua](https://aquaproj.github.io), without `apt`.
- **Readable**: each app shows the version online and, right above it, what an update would
  bring: the new commits (subject, author, date) and your saved settings. Saving never
  changes what runs; every deploy goes through a recap.
- **Recoverable**: automatic rollback when a deploy fails, a backup before each deploy,
  restores (down to a full copy of the venv), and apps restarted after a reboot.
- **Ready for a VPS**: HTTPS through Caddy, two-factor login, firewall, and a Publication
  tab that puts any app online on its own domain (DNS check, IP allowlist, password).

```bash
git clone https://github.com/lfpoulain/nodock.git
cd nodock
sudo bash scripts/install.sh    # prints the generated admin password at the end
```

Then open `http://<server-ip>:8080`. The interface and the documentation are in French.
Read [SECURITY.md](SECURITY.md) before installing: NoDock runs trusted code on its host and
belongs on a local network, a VPN or behind HTTPS with 2FA (`NODOCK_DOMAIN=...`, see docs/INSTALL.md).

## Français

NoDock est un tableau de bord web pour un seul serveur. Tu colles l'URL d'un dépôt Git,
NoDock détecte comment lancer l'app, te montre un récap, puis la déploie avec son propre
runtime, son environnement, son port et un process PM2. Les fichiers restent des fichiers,
les logs restent des logs : rien n'est caché dans une image.

### Pourquoi NoDock

- **Pas de Docker** pour un bot, un script planifié ou une petite API : moins de mémoire,
  rien à reconstruire, débogage direct sur l'hôte.
- **Reproductible sans l'hôte** : chaque app a son Python standalone ou son Node officiel
  (vérifiés par SHA-256), son venv ou son npm, et ses binaires (`yq`, `ffmpeg`…) installés
  par [aqua](https://aquaproj.github.io) avec une version figée, sans `apt`.
- **Lisible** : chaque app montre sa version en ligne et, juste au-dessus, ce qu'une mise à
  jour apporterait : les nouveaux commits du dépôt (titre, auteur, date) et tes réglages
  enregistrés. Le **dossier persistant** (`data/`) est à part. Enregistrer ne change jamais
  ce qui tourne ; tout passe par un récap avant d'être appliqué.
- **Récupérable** : retour arrière automatique si un deploy échoue, sauvegarde avant chaque
  deploy, restauration (jusqu'à la copie complète du venv), relance des apps après un reboot.
- **Prêt pour un VPS** : HTTPS avec Caddy, double authentification, pare-feu, et un onglet
  **Publication** qui met chaque app en ligne sur son domaine en quelques clics.

### En images

| Aperçu d'une app | Récap avant deploy |
| --- | --- |
| <img src="docs/screenshots/overview.png" alt="Carte Version : nouveaux commits et réglages au-dessus de la version en ligne"> | <img src="docs/screenshots/deploy-recap.png" alt="Récap du deploy : commits, configuration et variables"> |
| **Configuration** | **Sur mobile** |
| <img src="docs/screenshots/configuration.png" alt="Configuration rangée par moment d'application"> | <p align="center"><img src="docs/screenshots/mobile.png" alt="Aperçu d'une app sur mobile" width="260"></p> |

### Ce que NoDock sait faire

| | |
| --- | --- |
| Apps | Python (scripts, FastAPI, Flask…), Node.js (Express, Vite…), sites statiques |
| Types d'exécution | service permanent, script ponctuel (`once`), script planifié (`cron`) |
| Processus | un process public sur `$PORT`, plus des workers ou API en `start.processes` |
| Configuration | formulaire, éditeur `nodock.yml` avec validation, import du `nodock.yml` du dépôt |
| Variables | fichier `.env` hors dépôt, masquées dans l'UI, suggestions depuis `.env.example` |
| Données | dossier persistant `data/` et fichiers conservés entre les deploys (base SQLite, uploads…) |
| Sauvegardes | avant chaque deploy et à la demande, restauration normale ou copie complète |
| Outils | binaires par app via aqua (version figée, test, suggestions d'après le code) |
| Dépôts privés | connexion GitHub en un clic (app privée, lecture seule des dépôts choisis), ou clé SSH |
| Publication | onglet par app : domaine en HTTPS (Caddy, Let's Encrypt), vérification DNS, IP autorisées, mot de passe, journal des visites |
| Sécurité | apps isolées de NoDock (utilisateur dédié), double authentification, en-têtes stricts, mode VPS (HTTPS, pare-feu), services systemd isolés |
| Accès | sous-domaine par app (template d'URL) et lien IP:port |

### Démarrage rapide

Sur un serveur Debian/Ubuntu avec `systemd` :

```bash
git clone https://github.com/lfpoulain/nodock.git
cd nodock
sudo bash scripts/install.sh
```

L'installateur affiche à la fin le mot de passe `admin` qu'il a généré (pour choisir le tien :
`sudo env NODOCK_ADMIN_PASSWORD='...' bash scripts/install.sh`). Ouvre
`http://<ip-du-serveur>:8080`, connecte-toi, puis **Nouvelle app** → colle l'URL Git →
**Continuer** → **Lancer le premier deploy**. Si aucun Python ou Node n'est installé, le
premier deploy installe la version recommandée.

Sur un VPS joignable depuis Internet, donne un nom de domaine : NoDock passe derrière Caddy
en HTTPS, n'écoute plus que localement et le pare-feu ne laisse ouverts que SSH, 80 et 443.
Active ensuite la double authentification dans **Paramètres**.

```bash
sudo env NODOCK_DOMAIN=nodock.example.com bash scripts/install.sh
```

Le détail de l'installation, du mode VPS, des mises à jour et des sauvegardes est dans
[docs/INSTALL.md](docs/INSTALL.md).

### Comprendre le modèle en 30 secondes

```text
 Dépôt Git ──► Prochain deploy ──[ Deployer + récap ]──► Déployé ──► Dossier persistant
 (commits)     (nodock.yml + .env    (rien ne change         (current/, PM2,     (data/, survit
                que tu modifies)      avant confirmation)     commit en ligne)    aux deploys)
```

Quand « Prochain deploy » diffère de « Déployé », NoDock affiche une **mise à jour
disponible**. `Redémarrer` relance la version déployée telle quelle ; seul `Deployer`
applique les changements. Tout est expliqué dans [docs/CONCEPTS.md](docs/CONCEPTS.md).

### Exemple de `nodock.yml`

Facultatif : NoDock détecte la plupart des projets. Un fichier dans le dépôt sert de modèle
importable.

```yaml
runtime:
  type: python
  version: "3.13"
start:
  command: python bot.py
storage:
  paths:
    - db.sqlite3
tools:
  manager: aqua
  packages:
    - name: mikefarah/yq
      version: v4.45.1
```

Un script lancé chaque nuit :

```yaml
start:
  command: python backup.py
  mode: cron
  cron: "0 3 * * *"
```

Toutes les clés sont décrites dans la [référence nodock.yml](docs/nodock-yml.md).

### Documentation

| Document | Contenu |
| --- | --- |
| [docs/CONCEPTS.md](docs/CONCEPTS.md) | Les quatre états, les parcours, ce qui protège tes apps |
| [docs/GUIDE.md](docs/GUIDE.md) | Utilisation au quotidien : créer, déployer, variables, fichiers, sauvegardes, outils, logs |
| [docs/INSTALL.md](docs/INSTALL.md) | Installation serveur, configuration, mise à jour, sauvegarde, désinstallation |
| [docs/nodock-yml.md](docs/nodock-yml.md) | Référence complète de `nodock.yml` (en anglais) |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | Architecture, environnement de dev, tests, publication |
| [CHANGELOG.md](CHANGELOG.md) | Historique des versions |
| [ROADMAP.md](ROADMAP.md) | Prochaines évolutions |
| [SECURITY.md](SECURITY.md) | Modèle de menace et signalement d'une faille |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Signaler un bug, proposer une évolution, contribuer |

### Limites assumées

- **Un seul serveur**, usage local/LAN : n'expose pas NoDock directement sur Internet.
- **Code de confiance** : les apps tournent sous l'utilisateur de NoDock, sans isolation forte.
- **Pas de reverse proxy intégré** : configure Caddy ou Nginx à côté ; NoDock génère les liens.
- **Pas de sonde HTTP** : « en marche » signifie que le process PM2 est stable.

### Stack

FastAPI · Jinja · JavaScript sans framework · SQLite (Alembic) · PM2 · aqua ·
Python standalone ([python-build-standalone](https://github.com/astral-sh/python-build-standalone))
· Node.js officiel. Python 3.12+ pour NoDock lui-même.

### Licence

[MIT](LICENSE).
