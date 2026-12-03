# Développement

## Principes

- NoDock cible **uniquement Debian/Ubuntu**. Le code est écrit pour Unix, et les tests
  tournent sous Linux. Sous Windows, développe et teste dans **WSL**.
- Interface en français **sans accents** (convention de l'UI, vérifiée par les tests),
  JavaScript sans framework ni étape de build, aucune dépendance CDN.
- Le `nodock.yml` local de chaque app fait autorité ; la base SQLite n'en est qu'un index.
- Enregistrer ne doit jamais modifier ce qui tourne : seul un deploy applique le
  « Prochain deploy ».
- Utiliser les API à jour des bibliothèques. Mettre à jour `CHANGELOG.md` (et la doc
  concernée) avec chaque évolution visible.

## Démarrer en local

```bash
bash scripts/dev-server.sh
```

Le script crée `.venv`, installe NoDock en mode éditable avec les dépendances de dev, puis
lance uvicorn en rechargement automatique sur `http://127.0.0.1:8080`.

- Données de dev : `.nodock-dev/` (`rm -rf .nodock-dev` pour repartir de zéro).
- Compte : `admin` / `admin`.
- Variables utiles : `NODOCK_PORT`, `NODOCK_HOME`, `NODOCK_DEV_VENV`, `NODOCK_SKIP_INSTALL=1`.

PM2 et Node doivent être installés pour déployer des apps (`sudo npm install -g pm2`).

## Architecture

```text
nodock/
  main.py              point d'entrée ASGI et commande `nodock`
  config.py            Settings (variables NODOCK_*), arborescence NODOCK_HOME
  models.py            modèles SQLAlchemy (apps, jobs, deploys, sauvegardes, runtimes)
  migrations/          Alembic (migrations appliquées au démarrage)
  security.py          sessions signées, CSRF, compte admin, double authentification
  totp.py              codes à usage unique (RFC 6238)
  cli.py               commandes de secours : `nodock disable-2fa`, `nodock reset-password`
  proxy_apply.py       côté root : valide la liste des publications, écrit la config Caddy
  services/            logique métier, sans HTTP
  web/
    application.py     create_app(), cycle de vie (migrations, reprises au démarrage)
    routes/            une classe de routes par domaine
    file_views.py      explorateur de fichiers (code / données)
    labels.py          libellés et filtres d'affichage (heures locales, tailles…)
  templates/           Jinja ; app_detail/ contient un fichier par onglet
  static/              app.css et un fichier JS par page
```

### Services principaux

| Domaine | Modules |
| --- | --- |
| Configuration | `nodock_config` (lecture et validation de `nodock.yml`), `app_config`, `config_yaml`, `config_edit`, `instance_config`, `tool_config`, `start_processes`, `run_mode` |
| États | `app_state` (déployé, modifications en attente), `deployed_state`, `git_status`, `git_updates` |
| Deploy | `deploy_plan` (checkout figé du commit cible), `deploy_preflight`, `deploy` (activation, retour arrière, reprise), `lifecycle` (étapes communes au deploy et à la restauration) |
| Processus | `pm2`, `app_processes` (start/stop, état voulu, reprise), `static_server`, `ports` |
| Runtimes | `runtimes` (Python), `node_runtimes`, `runtime_pool`, `runtime_usage`, `downloads` (SHA-256, installation atomique), `python_venv`, `node_environment` |
| Données | `persistence`, `kept_paths` (Conserver/Retirer), `snapshots`, `snapshot_archive`, `restore_backup`, `file_browser`, `paths` |
| Variables | `env_vars`, `app_env`, `global_env` |
| Outils | `aqua_tools`, `aqua_registry`, `aqua_catalog`, `tool_view`, `tool_suggestions`, `system_tools` |
| Création | `detection`, `git_remote`, `apps` |
| Jobs | `jobs` (file d'exécution, verrous par app, `run_command`, environnement assaini) |
| GitHub | `github_app` (app GitHub privée, jetons d'installation, en-tête `Authorization` passé à Git par `GIT_CONFIG_*` via `git_remote._run_git(auth_url=...)`) |
| Publication | `publishing` (réglages par app, liste pour Caddy, DNS, certificat, journal d'accès) ; `proxy_apply` est copié en root par l'installateur et ne doit importer que la bibliothèque standard |

### Règles d'implémentation à respecter

- Toute commande externe passe par `jobs.run_command` ou `jobs.capture_command`. Les
  démons (PM2) peuvent garder les sorties ouvertes : ne jamais attendre la fin d'un pipe.
- Les apps et leurs outils reçoivent un environnement assaini (`jobs.host_env`), jamais
  celui de NoDock.
- Les opérations disque lourdes passent par un thread (`file_io.run_file_operation`) ;
  les mutations d'une app prennent son verrou (`JobRunner.app_mutation`).
- Les valeurs Git (URL, branche) sont validées et passées après `--`.
- Aucun script inline dans les templates (Content-Security-Policy `script-src 'self'`) :
  le JavaScript va dans `static/js/`, les données dans un `<script type="application/json">`.
- Toute commande qui exécute du code d'une app (installation, build, pm2, `pip freeze`,
  binaire d'outil, aqua) passe `as_app=True` à `run_command` / `capture_command` : elle tourne
  alors avec l'utilisateur des apps via `nodock-runner` (`nodock/runner.py`, bibliothèque
  standard seulement). NoDock ne lance jamais Git ni un binaire dans un dossier où les apps
  écrivent (`current/`, `venv/`, `node/`) : les checkouts de deploy sont dans `data/deploy-plans/`.
- Lire un fichier d'app : `paths.read_app_text` (refuse un lien qui sort du dossier). Supprimer
  un arbre d'app : `paths.remove_tree`. Après avoir posé des fichiers dans une app (activation,
  restauration) : `paths.share_with_apps`.
- NoDock ne reçoit aucun droit root : ce qui touche au système passe par une unité root
  qui revalide ce que NoDock prépare (voir `proxy_apply`).

## Tests

Sous Linux ou WSL :

```bash
python -m pip install -c requirements.lock -e '.[dev]'
ruff check nodock tests
python -m unittest discover -s tests
```

Smoke HTTP (sans PM2) :

```bash
NODOCK_HOME=/tmp/nodock-smoke NODOCK_ADMIN_PASSWORD=admin \
  NODOCK_PM2=/nonexistent-smoke-pm2 python scripts/smoke.py
```

### Tests de bout en bout (PM2 réel)

Ils créent, déploient, mettent à jour, sauvegardent, restaurent et suppriment de vraies
apps. Utilise toujours un `PM2_HOME` et un `NODOCK_HOME` dédiés sous `/tmp`, et fournis
des runtimes déjà installés (dossiers `runtimes/python` et `runtimes/node` d'un NoDock) :

```bash
export PM2_HOME=/tmp/pm2-e2e
export NODOCK_E2E_PYTHON_RUNTIMES=/opt/nodock/runtimes/python
export NODOCK_E2E_NODE_RUNTIMES=/opt/nodock/runtimes/node
NODOCK_HOME=/tmp/nodock-e2e-py python scripts/e2e_python_app.py
NODOCK_E2E_HOME=/tmp/nodock-e2e-node python scripts/e2e_node_static.py
NODOCK_HOME=/tmp/nodock-e2e-run-modes python scripts/e2e_run_modes.py
pm2 kill
```

Les scripts e2e utilisent les ports de la plage par défaut : n'en lance pas plusieurs en
parallèle sur la même machine.

### Intégration continue

`.github/workflows/tests.yml` exécute Ruff, les tests unitaires et le smoke sur Python 3.12
et 3.14.

## Dépendances

`pyproject.toml` déclare les dépendances, `uv.lock` les verrouille et `requirements.lock`
en est l'export pour pip (utilisé par l'installateur). Après un changement :

```bash
uv lock
uv export --all-extras --no-emit-project --no-hashes --output-file requirements.lock
```

## Publier une version

1. Mettre à jour la version dans `pyproject.toml` et `nodock/__init__.py`, et la section
   correspondante de `CHANGELOG.md`.
2. Tests, smoke et e2e au vert.
3. Commit, tag `vX.Y.Z`, push. Sur les serveurs : voir « Mise à jour » dans
   [INSTALL.md](INSTALL.md).
