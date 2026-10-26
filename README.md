<p align="center"><img src="docs/logo.png" alt="NoDock" width="220"></p>

# NoDock

**Déployer un script Python, un petit site Node ou un site statique depuis Git, sur un
serveur Debian/Ubuntu, sans Docker, et toujours savoir ce qui tourne.**

NoDock est un tableau de bord web pour un seul serveur. Tu colles l'URL d'un dépôt Git,
NoDock détecte comment lancer l'app, te montre un récap, puis la déploie avec son propre
runtime, son environnement, son port et un process PM2. Les fichiers restent des fichiers,
les logs restent des logs : rien n'est caché dans une image.

## Pourquoi NoDock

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

## Ce que NoDock sait faire

| | |
| --- | --- |
| Apps | Python (scripts, FastAPI, Flask…), Node.js (Express, Vite…), sites statiques |
| Types d'exécution | service permanent, script ponctuel (`once`), script planifié (`cron`) |
| Processus | un process public sur `$PORT`, plus des workers ou API en `start.processes` |
| Configuration | formulaire, éditeur `nodock.yml` avec validation, import du `nodock.yml` du dépôt |
| Variables | fichier `.env` hors dépôt, masquées dans l'UI, suggestions depuis `.env.example` |
| Données | dossier `data/` et fichiers conservés entre les deploys (base SQLite, uploads…) |
| Sauvegardes | avant chaque deploy et à la demande, restauration normale ou copie complète |
| Outils | binaires par app via aqua (version figée, test, suggestions d'après le code) |
| Accès | sous-domaine par app (template d'URL) et lien IP:port |

## Démarrage rapide

Sur un serveur Debian/Ubuntu avec `systemd` :

```bash
git clone https://github.com/lfpoulain/nodock.git
cd nodock
sudo env NODOCK_ADMIN_PASSWORD='change-me' bash scripts/install.sh
```

Ouvre `http://<ip-du-serveur>:8080`, connecte-toi (`admin` / `change-me`), puis
**Nouvelle app** → colle l'URL Git → **Continuer** → **Lancer le premier deploy**.
Si aucun Python ou Node n'est installé, le premier deploy installe la version recommandée.

Le détail de l'installation, des mises à jour et des sauvegardes est dans
[docs/INSTALL.md](docs/INSTALL.md).

## Comprendre le modèle en 30 secondes

```text
 Dépôt Git ──► Prochain deploy ──[ Deployer + récap ]──► Déployé ──► Dossier persistant
 (commits)     (nodock.yml + .env    (rien ne change         (current/, PM2,     (data/, survit
                que tu modifies)      avant confirmation)     commit en ligne)    aux deploys)
```

Quand « Prochain deploy » diffère de « Déployé », NoDock affiche des **modifications en
attente**. `Redémarrer` relance la version déployée telle quelle ; seul `Deployer` applique
les changements. Tout est expliqué dans [docs/CONCEPTS.md](docs/CONCEPTS.md).

## Exemple de `nodock.yml`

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

## Documentation

| Document | Contenu |
| --- | --- |
| [docs/CONCEPTS.md](docs/CONCEPTS.md) | Les quatre états, les parcours, ce qui protège tes apps |
| [docs/GUIDE.md](docs/GUIDE.md) | Utilisation au quotidien : créer, déployer, variables, fichiers, sauvegardes, outils, logs |
| [docs/INSTALL.md](docs/INSTALL.md) | Installation serveur, configuration, mise à jour, sauvegarde, désinstallation |
| [docs/nodock-yml.md](docs/nodock-yml.md) | Référence complète de `nodock.yml` (en anglais) |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | Architecture, environnement de dev, tests, publication |
| [CHANGELOG.md](CHANGELOG.md) | Historique des versions |
| [ROADMAP.md](ROADMAP.md) | Prochaines évolutions |

## Limites assumées

- **Un seul serveur**, usage local/LAN : n'expose pas NoDock directement sur Internet.
- **Code de confiance** : les apps tournent sous l'utilisateur de NoDock, sans isolation forte.
- **Pas de reverse proxy intégré** : configure Caddy ou Nginx à côté ; NoDock génère les liens.
- **Pas de sonde HTTP** : « en marche » signifie que le process PM2 est stable.

## Stack

FastAPI · Jinja · JavaScript sans framework · SQLite (Alembic) · PM2 · aqua ·
Python standalone ([python-build-standalone](https://github.com/astral-sh/python-build-standalone))
· Node.js officiel. Python 3.12+ pour NoDock lui-même.
