# NoDock YAML Reference

This document is the reference for writing a valid `nodock.yml` for NoDock.

NoDock is a native single-host deploy tool. It deploys apps directly on the host
without containers. A `nodock.yml` describes how to install, build, migrate,
start, expose, and preserve an app.

## Core Rules

Reference for NoDock 1.1. Only the fields below are supported: anything else is
reported as an ignored key by the YAML editor.

- Prefer the canonical format shown below.
- Never invent secret values. Put placeholders in `.env.example`, not an `env`
  YAML section. Shared variables copied by the UI are local values, not dynamic references.
- Never create an app variable named `PORT`. NoDock owns `PORT`.
- Start commands for HTTP apps must bind to `0.0.0.0` and use `$PORT`.
- Do not use framework default ports such as `3000`, `5173`, `8000`, or `8080`
  as the app bind port. Those are internal/framework defaults. NoDock injects
  the runtime `PORT`.
- If a public NoDock port is unknown, omit `network.port`.
- Use `storage.paths` only for files or directories created at runtime that must
  survive redeploys.
- Use `tools.packages` for external CLI binaries managed by aqua. Prefer aqua's
  standard registry.
- Use `tools.system` only for binaries already installed on the target host,
  and only when the absolute path is known.
- A script that ends by itself (report, backup, import) needs `start.mode: once` or
  `cron`; otherwise PM2 restarts it in a loop and the app ends up crashed.
- If the app needs more than one long-running service, use `start.processes`.
  Never hide several services in one shell command.
- Keep paths relative. Never use `/absolute`, `..`, or `.git` in storage paths.
- Commands are stored as strings and are only executed after human validation.

## Source Of Truth

NoDock has two YAML contexts:

- Active deployment config:
  `$NODOCK_HOME/apps/<app>/nodock.yml`
  This is the source of truth used by deploys.

- Repository reference model:
  `nodock.yml`, `nodock.yaml`, `.nodock.yml`, or `.nodock.yaml` at the repo root.
  This is a versioned model. NoDock can detect it and import it manually into the
  active deployment config, but it is not the source of truth until imported.

When writing a repo-root model file, avoid deployment-instance values such as
real secrets, machine-specific paths, or a fixed public port.

Keep the DNS domain/URL template and the direct server IP in the instance config
`$NODOCK_HOME/config/instance.yml` (`app_url_template`, `app_host`). An optional
per-app DNS label belongs in `network.subdomain`; only add it to a reusable model
when you really need it. NoDock generates links and does not configure DNS or a proxy.

## Canonical Shape

```yaml
name: my-app
display_name: My App
source:
  type: git
  url: https://git.example.com/org/my-app.git
  branch: main
runtime:
  type: python
  version: 3.14.3
  package_manager: pip
install:
  command: pip install -r requirements.txt
build:
  command: npm run build
migrate:
  command: python manage.py migrate
start:
  command: uvicorn app.main:app --host 0.0.0.0 --port $PORT
  mode: service
  processes:
    - name: worker
      command: python worker.py
network:
  port: 18000
env_file: .env
settings_files:
  - data/db.sqlite3
storage:
  paths:
    - uploads
tools:
  manager: aqua
  packages:
    - name: FiloSottile/age
      version: v1.1.1
  system:
    - name: yt-dlp
      path: /home/nodock/.local/bin/yt-dlp
snapshots:
  include_venv: false
  pre_deploy_include_venv: false
```

Only include fields you can justify. Empty optional sections should be omitted.

## Supported Fields

### `name`

App slug. Use lowercase letters, numbers, and dashes.

```yaml
name: weather-api
```

For a repository model file, this can be omitted unless the app name is known.

### `display_name`

Optional UI label. Omit if it is identical to `name`.

```yaml
display_name: Weather API
```

### `source`

Git source metadata.

```yaml
source:
  type: git
  url: https://git.example.com/org/app.git
  branch: main
```

Notes:

- `type` currently should be `git`.
- `branch` may be omitted in repo model files if unknown.
- Do not include credentials in `url`.

### `runtime`

Runtime selection.

```yaml
runtime:
  type: python
  version: 3.14.3
  package_manager: pip
```

Supported `runtime.type`:

- `python`
- `node`
- `static`
- `auto`

Supported `runtime.package_manager`:

- Python: `pip`, `uv`, `poetry`
- Node: `npm`, `pnpm`, `yarn`, `bun`

Rules:

- Use `python` when the repo has `requirements.txt`, `pyproject.toml`,
  FastAPI, Flask, Django, Streamlit, or other Python entrypoints.
- Use `node` when the repo has `package.json` and a server/dev/start script.
- Use `static` when the app is plain static files or a built static output.
- Use `auto` only when there is not enough evidence.
- `version` selects a Python standalone or official packaged Node runtime installed
  by NoDock. Omit it for Auto, which uses the instance default for that runtime.
- Explicit versions must be installed; neither Python nor Node silently falls back
  to a host binary. Static's built-in HTTP server uses managed Python as well.
- Node versions must be numeric: a major (`"24"`), minor (`"24.1"`) or full version
  (`"24.1.0"`). Do not copy semver ranges such as `>=22` or `^24` into this field.
- Node/npm launchers, npm cache and global package prefix are app-local under
  `apps/<app>/node/`. npm is included in the official runtime; other package
  managers must be available through tools or an install command.
- If `install.command` is present, `package_manager` is mostly informational and
  is ignored by NoDock for auto-install decisions.

### `install`

Command executed before build and migrate.

```yaml
install:
  command: pip install -r requirements.txt
```

Common values:

```yaml
install:
  command: pip install -r requirements.txt
```

```yaml
install:
  command: python -m pip install -r requirements.txt
```

```yaml
install:
  command: npm install
```

```yaml
install:
  command: pnpm install --frozen-lockfile
```

Omit `install` if the default package-manager install is sufficient and the
runtime is obvious.

Current defaults: Node uses `npm ci` when a package lock is present, otherwise
`npm install`, or the selected Node package manager. Python automatically runs
`pip install -r requirements.txt` when that file exists. Selecting `uv` or `poetry`
does not install or execute that tool. For a project using only `pyproject.toml`,
specify the installation command suitable for the repository and provide its tools.

### `build`

Optional command executed after install and before migrate/start.

```yaml
build:
  command: npm run build
```

Use it for frontend builds, asset compilation, or generated static output. Omit
if there is no build step.

### `migrate`

Optional command executed after build and before start.

```yaml
migrate:
  command: python manage.py migrate
```

Use only when the repo clearly needs migrations. Do not invent destructive
commands.

### `start`

Required for deploy. `start.command` is the main/public command launched by
PM2. `start.processes` is optional and declares additional PM2 processes.

```yaml
start:
  command: uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

Rules:

- HTTP servers must use `$PORT`.
- Bind host must be `0.0.0.0`, not `127.0.0.1` or `localhost`.
- If the command already uses `${PORT}`, NoDock accepts it, but `$PORT` is the
  preferred form.
- For Node dev servers, include a port flag if the framework requires it.
- Put exactly one long-running service in each PM2 process.
- Do not combine multiple services with `concurrently`, background jobs,
  `wait`, `trap`, or a custom shell supervisor.
- Use `start.processes` for internal backends, workers, queues, schedulers, or
  any other additional long-running command.

Additional process example:

```yaml
start:
  command: npm --prefix client run dev -- --host 0.0.0.0 --port $PORT
  processes:
    - name: server
      command: PORT=6174 npm --prefix server run dev
    - name: worker
      command: npm --prefix worker run start
```

### `start.mode` and `start.cron`

`start.mode` says how long the start command is expected to live:

- `service` (default): a long-running process. PM2 restarts it when it crashes;
  a process that keeps crashing is marked crashed and the deploy fails.
- `once`: a script that runs, then exits (a report, a backup, a data import).
  PM2 never restarts it. It runs at every deploy and every start/restart.
- `cron`: like `once`, plus a new run at every tick of `start.cron`.

`start.cron` is required with `mode: cron` and ignored otherwise. It has the
five classic fields `minute hour day-of-month month day-of-week`, evaluated in
the server's local time. Quote it: a bare `*` starts a YAML alias.

```yaml
start:
  command: python backup.py
  mode: cron
  cron: "0 3 * * *"   # every day at 03:00
```

```yaml
start:
  command: python import_data.py
  mode: once
```

Rules:

- A deploy of a `once` or `cron` app succeeds when the first run exits with
  code 0, or is still running after a few seconds. A first run that exits with
  a non-zero code fails the deploy (and the previous version is restored).
- After a clean exit the app shows `termine` (or `planifie` with its next run
  for `cron`), never `plante`. A non-zero exit code shows `plante` with the
  exit code on the Apercu tab.
- The mode applies to the main command and to every `start.processes` entry.
- A web server (it listens on `$PORT`) must stay a `service`: a `once` server
  would not be restarted when it crashes. `static` apps are always services.
- `Arreter` removes the schedule of a `cron` app until the next `Demarrer`.
- Use `mode: once` only for scripts that end by themselves. A bot, a polling
  loop or a worker that never returns is a `service`.
- PM2 requires the day of the month and the day of the week to both match when
  both are restricted (`0 0 21 * thu` runs on a Thursday 21st only).

Common Python start commands:

```yaml
start:
  command: uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

```yaml
start:
  command: gunicorn app:app --bind 0.0.0.0:$PORT
```

```yaml
start:
  command: streamlit run app.py --server.address 0.0.0.0 --server.port $PORT
```

Common Node start commands:

```yaml
start:
  command: npm run start
```

```yaml
start:
  command: npm run dev -- --host 0.0.0.0 --port $PORT
```

```yaml
start:
  command: vite --host 0.0.0.0 --port $PORT
```

Static app command:

```yaml
runtime:
  type: static
start:
  command: python -m http.server $PORT --bind 0.0.0.0 --directory .
```

### `network`

Public NoDock app port.

```yaml
network:
  port: 18000
  subdomain: my-app
```

Rules:

- This is the public NoDock port, not the framework's default internal port.
- Automatic ports use the configured NoDock app range. A manual port may be any
  free port from 1 to 65535, subject to host permissions and conflicts.
- Prefer omitting `network.port` in a reusable model. `auto` is also accepted.
- Do not add `PORT` to `env_file`. NoDock generates it.
- `network.subdomain` is optional: one DNS label, 1-63 ASCII letters/digits/hyphens,
  with no leading/trailing hyphen. NoDock lowercases it and requires a unique alias
  within the instance. Omit it to use the app name. It changes the UI link immediately;
  an independent IP:port link stays available. It does not create DNS records.

### `env_file`

Application environment file referenced by NoDock.

```yaml
env_file: .env
```

Rules:

- Store actual values in `$NODOCK_HOME/apps/<app>/.env`, not in YAML.
- Use `.env.example` to describe expected keys.
- Never put secrets in a repo-root `nodock.yml`.
- Never add `PORT` to the env file; NoDock generates it from `network.port`.
- Use a relative filename outside NoDock's reserved directories (`current`, `data`,
  `venv`, `aqua`, `logs`, `snapshots`, `.nodock`) and never `nodock.yml` itself.
- Changing this filename preserves existing local values if the new file is absent.

Repo-root model files should not store secret or environment values. Use
`env_file: .env` to declare the app-local env file, and rely on `.env.example`
to describe expected keys.

```yaml
env_file: .env
```

NoDock stores app-local environment values outside the repository at
`$NODOCK_HOME/apps/<app>/.env`, writes the active/current env file into
`current/` during deploy, and also injects the same values into PM2.

Saving configuration does not deploy it. NoDock records the last successful
deployment separately so snapshots can use the configuration and environment
associated with the code being captured, instead of pending edits.

Do not generate `network.expose`, `healthcheck`, automatic Git webhooks, encrypted
secret-store mappings or lifecycle hook sections from the old spec: these are not
implemented. Use only the documented install/build/migrate/start commands.

### Runtime Environment Provided By NoDock

NoDock injects these at deploy/start time. Do not define them in the app `.env`.

```text
PORT
NODOCK_APP_NAME
NODOCK_APP_ROOT
NODOCK_APP_CURRENT
NODOCK_APP_DATA
NODOCK_APP_LOGS
NODOCK_RUNTIME_TYPE
NODOCK_RUNTIME_VERSION
```

Use `NODOCK_APP_DATA` in application code for durable runtime data when possible.

### `settings_files`

Use `settings_files` for app-owned configuration or small save files that must
survive redeploys.

```yaml
settings_files:
  - config.json
  - settings.yaml
```

These paths are persisted through the same `data/` mechanism as storage paths.

### `storage`

Files or directories to keep across redeploys.

```yaml
storage:
  paths:
    - uploads
    - outputs
    - config.json
    - data/db.sqlite3
```

Rules:

- Paths are relative to `current/`.
- No absolute paths.
- No `..`.
- No `.git`.
- Use it for runtime-generated data, not source files.
- Do not include both a parent and child path. Prefer the parent:
  `uploads`, not both `uploads` and `uploads/thumbs`.
- Missing paths without an extension, such as `uploads`, are initialized as
  directories in `data/`.
- Missing paths with an extension, such as `history.json`, are treated as file
  links.

### `tools`

External CLI binaries required by the app. NoDock supports aqua's standard
registry for reproducible app-local installs, plus explicit system tools for
binaries already installed on the host. It does not implement tool-specific
download logic.

```yaml
tools:
  manager: aqua
  packages:
    - name: FiloSottile/age
      version: v1.1.1
    - name: mikefarah/yq
      version: v4.45.1
```

Rules:

- `manager` must be `aqua`.
- Each standard package name is usually `owner/repo`.
- `version` is optional but recommended for reproducible deploys.
- Standard aqua packages require a version for install.
- Do not declare tools that require custom install scripts. Put those steps in
  `install.command` or `build.command`.
- NoDock writes the generated aqua config in the app-local `aqua/aqua.yaml`
  file, installs these packages before `install`, `build`, `migrate`, and
  `start`, then prepends `aqua/root/bin` and the NoDock aqua binary directory
  to `PATH`.

System tool example:

```yaml
tools:
  manager: aqua
  packages: []
  system:
    - name: yt-dlp
      path: /home/nodock/.local/bin/yt-dlp
```

Rules:

- Use `tools.system` only for binaries that the server already provides.
- Prefer an absolute `path`; NoDock validates that the target exists and is
  executable.
- NoDock creates an app-local link in `tools/bin` and prepends that directory
  to `PATH`, so app code can call the short command name, such as `yt-dlp`.
- Do not invent host paths. If the path is unknown, leave `tools.system` out
  instead of writing a fake entry.

### `snapshots`

Snapshot behavior.

```yaml
snapshots:
  include_venv: false
  pre_deploy_include_venv: false
```

Rules:

- `include_venv: true` creates a heavier copy including the Python venv.
- `pre_deploy_include_venv: true` makes automatic pre-deploy snapshots heavier.
- Default recommendation is `false` unless the user explicitly wants a carbon
  copy that can restart with the exact venv.

## Repo Model Compatibility

At repo root, NoDock detects these filenames:

```text
nodock.yml
nodock.yaml
.nodock.yml
.nodock.yaml
```

The repo model and the active deployment config are read by the same parser:
same fields, same compatibility forms, same validation.

When a repo model is imported (at app creation, or with the "import" button of
an existing app), NoDock applies every field the model sets:

- `display_name`
- `runtime.type` (unless `auto`; changing the type clears a version that is not
  set by the model)
- `runtime.version`
- `runtime.package_manager`
- `source.branch`
- `install.command`, `build.command`, `migrate.command`, `start.command`
- `start.processes` (replaces the list)
- `start.mode` and `start.cron` (set together: a model that declares a mode also
  replaces the schedule)
- `network.port` and `network.subdomain` (the alias must be unique)
- `env_file`
- `settings_files` and `storage.paths` (merged with the paths already kept on
  the server, never removed by an import)
- `tools.packages` and `tools.system` (each replaces its list)
- `snapshots.include_venv`, `snapshots.pre_deploy_include_venv`

`name` and `source.url` are never imported: they identify the app on the
server. Environment values stay in the app-local `.env` file referenced by
`env_file`; do not generate an `env:` block. An import, like every edit, only
changes the next deploy.

## Validation And Warnings

- Unknown keys (for example `storage.path` instead of `storage.paths`) and
  unsupported sections (`healthcheck`, `hooks`, `secrets`, ...) are reported as
  warnings in the YAML editor and are dropped when NoDock saves the file.
- A section with the wrong shape is an error, for example `storage: [uploads]`,
  `start.processes` written as a mapping, or `tools: some-string`.
- Process names in `start.processes` must stay unique once lowercased.
- A `start.mode` that is not `service`, `once` or `cron`, a `cron` without
  `start.cron`, or an invalid cron expression is a warning: the value is
  dropped. A `cron` app without a valid schedule is refused at deploy time.
- Versions are read as written: `version: 3.10` stays `3.10`. Quoting versions
  (`"3.10"`) is still recommended.
- `tools` may be a short list, which means aqua packages only:
  `tools: [mikefarah/yq@v4.45.1]`.

## Compatibility Forms

The canonical nested form is the only form to write. NoDock may
read some older flat keys while local dev data is still being reset often, but
new files must not rely on them:

```yaml
runtime: python
runtime_version: 3.14.3
package_manager: pip
install_command: pip install -r requirements.txt
build_command: npm run build
migrate_command: python manage.py migrate
start_command: uvicorn app.main:app --host 0.0.0.0 --port $PORT
start_processes:
  - name: worker
    command: python worker.py
port: 18000
branch: main            # or git.branch
persistent_paths:       # or persistence.paths
  - uploads
snapshots:
  copy_venv: false               # snapshots.include_venv
  predeploy_include_venv: false  # snapshots.pre_deploy_include_venv
```

Do not write this form. Convert it to the canonical nested form when writing
a fresh `nodock.yml`. NoDock reports each old form as a warning and saves it
under its canonical name; when both forms are present, the canonical one wins.

## Detection Heuristics

How to pick values for a repository, by stack.

### Python FastAPI

Signals:

- `requirements.txt`, `pyproject.toml`
- imports `fastapi`
- files like `main.py`, `app/main.py`, `src/main.py`
- ASGI variable named `app`

Example:

```yaml
runtime:
  type: python
  package_manager: pip
install:
  command: pip install -r requirements.txt
start:
  command: uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

If the entrypoint is `main.py` at repo root, use `main:app`.

### Python Flask

Signals:

- imports `flask`
- `app = Flask(...)`

Example:

```yaml
runtime:
  type: python
  package_manager: pip
install:
  command: pip install -r requirements.txt
start:
  command: gunicorn app:app --bind 0.0.0.0:$PORT
```

If `gunicorn` is absent from dependencies, use a safer explicit Python command
only if the project already supports it.

### Django

Signals:

- `manage.py`
- `settings.py`

Example:

```yaml
runtime:
  type: python
  package_manager: pip
install:
  command: pip install -r requirements.txt
migrate:
  command: python manage.py migrate
start:
  command: gunicorn project.wsgi:application --bind 0.0.0.0:$PORT
```

Replace `project` with the real Django module. Do not invent it if unknown.

### Node Vite/Dev Server

Signals:

- `package.json`
- scripts with `vite`, `dev`, `start`

Example:

```yaml
runtime:
  type: node
  package_manager: npm
install:
  command: npm install
start:
  command: npm run dev -- --host 0.0.0.0 --port $PORT
```

Choose `pnpm`, `yarn`, or `bun` when the matching lockfile exists.

### Node Front + Backend

Use explicit start processes. Do not write a shell supervisor or one long
command that backgrounds multiple services.

```yaml
runtime:
  type: node
  package_manager: npm
install:
  command: npm install
start:
  command: npm --prefix client run dev -- --host 0.0.0.0 --port $PORT
  processes:
    - name: server
      command: PORT=6174 npm --prefix server run dev
```

`start.command` is the main/public process. `start.processes` is for internal
backends, workers, queues, schedulers, or any other extra long-running command.

### Node Production Server

Signals:

- `package.json` has `start`
- app serves HTTP itself

Example:

```yaml
runtime:
  type: node
  package_manager: npm
install:
  command: npm install
build:
  command: npm run build
start:
  command: npm run start
```

If the `start` script does not read `PORT`, add a warning instead of inventing
code changes.

### Static Site

Signals:

- only HTML/CSS/JS assets
- no backend runtime

Example:

```yaml
runtime:
  type: static
start:
  command: python -m http.server $PORT --bind 0.0.0.0 --directory .
```

If a build step creates `dist/`, serve that directory:

```yaml
runtime:
  type: static
build:
  command: npm run build
start:
  command: python -m http.server $PORT --bind 0.0.0.0 --directory dist
```

## Good Complete Examples

### FastAPI With Uploads

```yaml
name: image-api
source:
  type: git
  url: https://git.example.com/acme/image-api.git
  branch: main
runtime:
  type: python
  package_manager: pip
install:
  command: pip install -r requirements.txt
start:
  command: uvicorn app.main:app --host 0.0.0.0 --port $PORT
env_file: .env
settings_files:
  - history.json
storage:
  paths:
    - uploads
    - outputs
tools:
  manager: aqua
  packages:
    - name: FiloSottile/age
      version: v1.1.1
snapshots:
  include_venv: false
  pre_deploy_include_venv: false
```

### Node Vite Dev App

```yaml
name: frontend-tool
source:
  type: git
  url: https://git.example.com/acme/frontend-tool.git
  branch: main
runtime:
  type: node
  package_manager: pnpm
install:
  command: pnpm install --frozen-lockfile
start:
  command: pnpm run dev -- --host 0.0.0.0 --port $PORT
storage:
  paths:
    - config.json
```

### Static App

```yaml
name: docs-site
source:
  type: git
  url: https://git.example.com/acme/docs-site.git
  branch: main
runtime:
  type: static
start:
  command: python -m http.server $PORT --bind 0.0.0.0 --directory .
```
