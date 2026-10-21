from __future__ import annotations

# NoDock imports must follow isolation of HOME, ports and runtime fixtures.
# ruff: noqa: E402

import asyncio
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

APP_NAMES = ("e2e-node-simple", "e2e-node-multi", "e2e-node-vite-api", "e2e-static")
PM2_NAMES = (
    "nodock-e2e-node-simple",
    "nodock-e2e-node-multi",
    "nodock-e2e-node-multi_worker",
    "nodock-e2e-node-vite-api",
    "nodock-e2e-node-vite-api_api",
    "nodock-e2e-static",
)
E2E_HOME = Path(os.environ.get("NODOCK_E2E_HOME", "/tmp/nodock-e2e-node-static")).resolve()
if os.name != "nt" and not str(E2E_HOME).startswith("/tmp/"):
    raise RuntimeError("NODOCK_E2E_HOME doit rester sous /tmp pour eviter de toucher un NODOCK_HOME reel.")
os.environ["NODOCK_HOME"] = str(E2E_HOME)
os.environ.setdefault("NODOCK_ADMIN_PASSWORD", "admin")
os.environ.setdefault("NODOCK_SNAPSHOT_PREDEPLOY_RETENTION", "2")


def next_free_port_range(start: int = 19000, end: int = 19900, size: int = 40) -> int:
    for port in range(start, end - size):
        if all(is_port_free(candidate) for candidate in range(port, port + size)):
            return port
    raise RuntimeError("Aucune plage de ports libre trouvee pour l'e2e Node/static.")


def is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def next_free_port(start: int = 20000, end: int = 20900) -> int:
    for port in range(start, end):
        if is_port_free(port):
            return port
    raise RuntimeError("Aucun port libre trouve pour le backend e2e.")


def cleanup_pm2_processes() -> None:
    pm2 = os.getenv("NODOCK_PM2", "pm2")
    for name in PM2_NAMES:
        subprocess.run([pm2, "delete", name], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    subprocess.run([pm2, "save"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def seed_python_runtimes(home: Path) -> None:
    source = Path(
        os.environ.get(
            "NODOCK_E2E_PYTHON_RUNTIMES",
            str(Path.home() / ".nodock" / "runtimes" / "python"),
        )
    ).expanduser()
    target = home / "runtimes" / "python"
    target.mkdir(parents=True, exist_ok=True)
    if not source.exists():
        raise RuntimeError(
            f"Aucun runtime Python standalone source trouve dans {source}. "
            "Renseigne NODOCK_E2E_PYTHON_RUNTIMES vers un dossier runtimes/python Nodock."
        )
    versions = [path for path in sorted(source.iterdir()) if path.is_dir()]
    if not versions:
        raise RuntimeError(f"Aucun runtime Python standalone disponible dans {source}.")
    for version_dir in versions:
        link = target / version_dir.name
        if link.exists():
            continue
        try:
            link.symlink_to(version_dir, target_is_directory=True)
        except OSError:
            shutil.copytree(version_dir, link, symlinks=True)


def seed_node_runtimes(home: Path) -> None:
    source = Path(os.environ.get("NODOCK_E2E_NODE_RUNTIMES", str(Path.home() / ".nodock/runtimes/node"))).expanduser()
    target = home / "runtimes/node"
    target.mkdir(parents=True, exist_ok=True)
    versions = [path for path in source.iterdir() if re.fullmatch(r"\d+\.\d+\.\d+", path.name) and (path / "bin/node").is_file()] if source.exists() else []
    if not versions:
        raise RuntimeError(f"Aucun runtime Node package trouve dans {source}. Renseigne NODOCK_E2E_NODE_RUNTIMES vers un dossier runtimes/node NoDock.")
    # Node's pool must contain actual managed directories, never external links.
    for version in versions:
        shutil.copytree(version, target / version.name, symlinks=True)


if "NODOCK_APP_PORT_MIN" not in os.environ and "NODOCK_APP_PORT_MAX" not in os.environ:
    port_min = next_free_port_range()
    os.environ["NODOCK_APP_PORT_MIN"] = str(port_min)
    os.environ["NODOCK_APP_PORT_MAX"] = str(port_min + 39)

cleanup_pm2_processes()
if E2E_HOME.exists():
    shutil.rmtree(E2E_HOME)
seed_python_runtimes(E2E_HOME)
seed_node_runtimes(E2E_HOME)

from fastapi.testclient import TestClient
from sqlalchemy import desc, select

from nodock.web.application import create_app as create_web_app

from nodock.models import App, Job, Snapshot
from nodock.services.app_config import read_app_config

app = create_web_app()
settings = app.state.settings


def main() -> None:
    fixtures = create_fixture_repos()
    print("fixture_root", fixtures["root"])
    print("port_range", settings.port_min, settings.port_max)

    try:
        with TestClient(app) as client:
            csrf = login(client)
            run_node_simple(client, csrf, fixtures["node_simple"])
            run_node_multi_with_data(client, csrf, fixtures["node_multi"])
            run_node_vite_api(client, csrf, fixtures["node_vite_api"])
            run_static(client, csrf, fixtures["static"])
            delete_apps(client, csrf)
    finally:
        cleanup_pm2_processes()

    print("e2e_node_static_ok")


def run_node_simple(client: TestClient, csrf: str, repo: Path) -> None:
    create_app(
        client,
        csrf,
        name="e2e-node-simple",
        source_url=str(repo),
        runtime_type="node",
        runtime_version=os.environ.get("NODOCK_E2E_NODE_VERSION", ""),
        package_manager="npm",
        start_command="npm run start",
    )
    deploy_via_ui(
        client,
        csrf,
        "e2e-node-simple",
        env_text="CUSTOM_MESSAGE=from-env-editor\n",
        package_manager="npm",
        install_command="npm install",
        start_command="npm run start",
    )
    app_row = wait_for_app_status("e2e-node-simple", "running", timeout=90)
    assert app_row.port is not None
    body = fetch_until_contains(
        f"http://127.0.0.1:{app_row.port}/",
        ("nodock-e2e-node-simple", f"port={app_row.port}", "custom=from-env-editor"),
    )
    root = settings.apps_dir / "e2e-node-simple"
    expected_binary = (root / "node/bin/node").resolve()
    assert expected_binary.is_relative_to(settings.runtimes_dir / "node"), body
    assert f"node={expected_binary}" in body, body
    assert f"cache={root / 'node/cache'}" in body, body
    assert f"prefix={root / 'node/global'}" in body, body
    response = client.post("/settings/instance", data={"csrf_token": csrf, "app_url_template": "https://{subdomain}.example.test", "app_host": "127.0.0.1"}, follow_redirects=False)
    assert response.status_code == 303, response.text
    response = client.post("/apps/e2e-node-simple/address", data={"csrf_token": csrf, "subdomain": "simple"}, follow_redirects=False)
    assert response.status_code == 303, response.text
    page = client.get("/apps/e2e-node-simple?tab=config")
    assert 'href="https://simple.example.test"' in page.text
    assert f'href="http://127.0.0.1:{app_row.port}"' in page.text
    print("node_simple_http", body.strip())
    exercise_node_version_restore(client, csrf, app_row, body)


def exercise_node_version_restore(client: TestClient, csrf: str, app_row: App, original_body: str) -> None:
    name = app_row.name
    root = settings.apps_dir / name
    previous_job = asyncio.run(read_latest_job_id(name, "snapshot-create"))
    response = client.post(f"/apps/{name}/snapshots", data={"csrf_token": csrf, "snapshot_name": "node-runtime"}, follow_redirects=False)
    assert response.status_code == 303, response.text
    assert "tab=backups" in response.headers.get("location", ""), response.headers.get("location")
    wait_for_new_job(name, "snapshot-create", previous_job, 120)

    async def latest_snapshot():
        async with app.state.session_factory() as db:
            return (await db.execute(select(Snapshot).where(Snapshot.app_id == app_row.id, Snapshot.trigger == "manual").order_by(desc(Snapshot.id)).limit(1))).scalar_one()

    snapshot = asyncio.run(latest_snapshot())
    original_version = subprocess.check_output([str(root / "node/bin/node"), "--version"], text=True).strip().removeprefix("v")
    assert snapshot.runtime_version == original_version, (snapshot.runtime_version, original_version)
    switch_version = os.environ.get("NODOCK_E2E_NODE_SWITCH_VERSION", "")
    if switch_version:
        response = client.post(f"/apps/{name}/settings", data={
            "csrf_token": csrf, "runtime_version": switch_version, "port": str(app_row.port),
            "install_command": "npm install", "start_command": "npm run start",
        }, follow_redirects=False)
        assert response.status_code == 303, response.text
        deploy_via_ui(client, csrf, name, env_text="CUSTOM_MESSAGE=from-env-editor\n", package_manager="npm", install_command="npm install", start_command="npm run start")
        wait_for_app_status(name, "running", timeout=90)
        changed_body = fetch_until_contains(f"http://127.0.0.1:{app_row.port}/", (f"version=v{switch_version}",))
        print("node_runtime_switched", changed_body.strip())
    (root / "current/server.js").write_text("throw new Error('changed code');")
    response = client.post(f"/apps/{name}/snapshots/{snapshot.id}/restore", data={"csrf_token": csrf}, follow_redirects=False)
    assert response.status_code == 303, response.text
    wait_for_job_status(int(response.headers["location"].rsplit("/", 1)[-1]), "success", 120)
    restored = fetch_until_contains(f"http://127.0.0.1:{app_row.port}/", (f"version=v{original_version}", "custom=from-env-editor"))
    assert restored == original_body, (restored, original_body)
    assert read_app_config(root).runtime_version == original_version
    assert read_app_config(root).subdomain == "simple"
    print("node_snapshot_restore_http_ok", original_version)


def run_node_multi_with_data(client: TestClient, csrf: str, repo: Path) -> None:
    create_app(
        client,
        csrf,
        name="e2e-node-multi",
        source_url=str(repo),
        runtime_type="node",
        package_manager="npm",
        start_command="npm run start",
    )
    save_expert_config(
        client,
        csrf,
        "e2e-node-multi",
        nodock_config_text=multi_config_text(repo),
        env_text="CUSTOM_MESSAGE=multi-env\n",
    )
    deploy_via_ui(
        client,
        csrf,
        "e2e-node-multi",
        env_text="CUSTOM_MESSAGE=multi-env\n",
        package_manager="npm",
        install_command="npm install",
        start_command="npm run start",
        start_processes=(("worker", "node worker.js"),),
    )
    app_row = wait_for_app_status("e2e-node-multi", "running", timeout=90)
    assert app_row.port is not None
    body = fetch_until_contains(
        f"http://127.0.0.1:{app_row.port}/",
        ("nodock-e2e-node-multi", "code=v1", "state=repo-v1", "upload=repo-v1", "worker=worker-ok"),
    )
    print("node_multi_first", body.strip())

    data_dir = settings.apps_dir / "e2e-node-multi" / "data"
    (data_dir / "state.json").write_text("user-v1\n", encoding="utf-8")
    (data_dir / "uploads").mkdir(parents=True, exist_ok=True)
    (data_dir / "uploads" / "saved.txt").write_text("user-v1\n", encoding="utf-8")
    update_node_multi_fixture(repo)

    deploy_via_ui(
        client,
        csrf,
        "e2e-node-multi",
        env_text="CUSTOM_MESSAGE=multi-env\n",
        package_manager="npm",
        install_command="npm install",
        start_command="npm run start",
        start_processes=(("worker", "node worker.js"),),
    )
    app_row = wait_for_app_status("e2e-node-multi", "running", timeout=90)
    body = fetch_until_contains(
        f"http://127.0.0.1:{app_row.port}/",
        ("code=v2", "state=user-v1", "upload=user-v1", "worker=worker-ok"),
    )
    print("node_multi_redeploy_keep_data", body.strip())

    deploy_via_ui(
        client,
        csrf,
        "e2e-node-multi",
        env_text="CUSTOM_MESSAGE=multi-env\n",
        package_manager="npm",
        install_command="npm install",
        start_command="npm run start",
        start_processes=(("worker", "node worker.js"),),
        reset_data=True,
    )
    app_row = wait_for_app_status("e2e-node-multi", "running", timeout=90)
    body = fetch_until_contains(
        f"http://127.0.0.1:{app_row.port}/",
        ("code=v2", "state=repo-v2", "upload=repo-v2", "worker=worker-ok"),
    )
    print("node_multi_redeploy_without_data", body.strip())


def run_node_vite_api(client: TestClient, csrf: str, repo: Path) -> None:
    api_port = next_free_port()
    create_app(
        client,
        csrf,
        name="e2e-node-vite-api",
        source_url=str(repo),
        runtime_type="node",
        package_manager="npm",
        start_command="npm --prefix client run dev -- --host 0.0.0.0 --port $PORT",
    )
    save_expert_config(
        client,
        csrf,
        "e2e-node-vite-api",
        nodock_config_text=vite_api_config_text(repo),
        env_text=f"API_PORT={api_port}\nCUSTOM_MESSAGE=vite-env\n",
    )
    deploy_via_ui(
        client,
        csrf,
        "e2e-node-vite-api",
        env_text=f"API_PORT={api_port}\nCUSTOM_MESSAGE=vite-env\n",
        package_manager="npm",
        install_command="npm install",
        start_command="npm --prefix client run dev -- --host 0.0.0.0 --port $PORT",
        start_processes=(("api", "npm --prefix server run start"),),
    )
    app_row = wait_for_app_status("e2e-node-vite-api", "running", timeout=90)
    assert app_row.port is not None
    body = fetch_until_contains(
        f"http://127.0.0.1:{app_row.port}/",
        (
            "nodock-e2e-node-vite-api",
            f"frontPort={app_row.port}",
            f"apiPort={api_port}",
            "custom=vite-env",
            "api=api-ok",
            "state=repo-v1",
            "cache=repo-v1",
        ),
    )
    print("node_vite_api_http", body.strip())


def run_static(client: TestClient, csrf: str, repo: Path) -> None:
    create_app(
        client,
        csrf,
        name="e2e-static",
        source_url=str(repo),
        runtime_type="static",
        package_manager="",
        start_command="",
    )
    deploy_via_ui(
        client,
        csrf,
        "e2e-static",
        env_text="",
        package_manager="",
        install_command="",
        start_command="",
    )
    app_row = wait_for_app_status("e2e-static", "running", timeout=90)
    assert app_row.port is not None
    body = fetch_until_contains(f"http://127.0.0.1:{app_row.port}/", ("nodock-e2e-static-ok",))
    print("static_http", body.strip())
    for private_path in ("/.env", "/.git/config", "/nodock.yml"):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{app_row.port}{private_path}", timeout=10)
        except urllib.error.HTTPError as exc:
            assert exc.code == 404, (private_path, exc.code)
        else:
            raise AssertionError(f"Fichier prive expose: {private_path}")
    print("static_private_files", "blocked")


def create_app(
    client: TestClient,
    csrf: str,
    *,
    name: str,
    source_url: str,
    runtime_type: str,
    package_manager: str,
    start_command: str,
    runtime_version: str = "",
) -> None:
    response = client.post(
        "/apps",
        data={
            "csrf_token": csrf,
            "name": name,
            "source_url": source_url,
            "source_branch": "",
            "runtime_type": runtime_type,
            "runtime_version": runtime_version,
            "package_manager": package_manager,
            "port": "",
            "install_command": "",
            "build_command": "",
            "migrate_command": "",
            "start_command": start_command,
        },
        follow_redirects=False,
    )
    print("create_app", name, response.status_code, response.headers.get("location"))
    assert response.status_code == 303, response.text
    assert response.headers.get("location", "").startswith(f"/apps/{name}/deploy")


def env_form(csrf: str, env_text: str) -> dict[str, object]:
    """Fields of the Variables editor post: one env_key / env_value pair per KEY=value line."""
    pairs = [line.split("=", 1) for line in env_text.splitlines() if "=" in line]
    return {"csrf_token": csrf, "env_key": [key for key, _ in pairs], "env_value": [value for _, value in pairs]}


def deploy_via_ui(
    client: TestClient,
    csrf: str,
    name: str,
    *,
    env_text: str,
    package_manager: str,
    install_command: str,
    start_command: str,
    start_processes: tuple[tuple[str, str], ...] = (),
    reset_data: bool = False,
) -> None:
    """Save the prepared variables and commands, then confirm the deploy recap (the only deploy door)."""
    response = client.post(
        f"/apps/{name}/env/edit",
        data=env_form(csrf, env_text),
        follow_redirects=False,
    )
    print("env_submit", name, response.status_code, response.headers.get("location"))
    assert response.status_code == 303, response.text
    assert response.headers.get("location", "").startswith(f"/apps/{name}?tab=variables")

    response = client.post(
        f"/apps/{name}/settings",
        data={
            "csrf_token": csrf,
            "package_manager": package_manager,
            "install_command": install_command,
            "build_command": "",
            "migrate_command": "",
            "start_command": start_command,
            "start_process_name": [process_name for process_name, _ in start_processes],
            "start_process_command": [process_command for _, process_command in start_processes],
        },
        follow_redirects=False,
    )
    print("settings_submit", name, response.status_code, response.headers.get("location"))
    assert response.status_code == 303, response.text
    assert "settings_status=saved" in response.headers.get("location", ""), response.headers.get("location")

    recap = client.get(f"/apps/{name}/deploy" + ("?reset_data=1" if reset_data else ""))
    assert recap.status_code == 200, recap.text
    form = {
        "csrf_token": csrf,
        "plan_token": extract_hidden(recap.text, "plan_token"),
        "prepared_hash": extract_hidden(recap.text, "prepared_hash"),
    }
    if reset_data:
        form["reset_data"] = "1"
    response = client.post(f"/apps/{name}/deploy", data=form, follow_redirects=False)
    print("deploy_confirm", name, response.status_code, response.headers.get("location"))
    assert response.status_code == 303, response.text
    assert response.headers["location"].startswith("/jobs/"), response.headers["location"]
    job_id = int(response.headers["location"].rstrip("/").split("/")[-1])
    wait_for_job_status(job_id, "success", timeout=120)


def extract_hidden(html: str, name: str) -> str:
    match = re.search(rf'name="{name}"[^>]*value="([^"]+)"', html) or re.search(rf'value="([^"]+)"[^>]*name="{name}"', html)
    if match is None:
        raise AssertionError(f"Champ cache {name} introuvable dans le recap.")
    return match.group(1)


def save_expert_config(
    client: TestClient,
    csrf: str,
    name: str,
    *,
    nodock_config_text: str,
    env_text: str,
) -> None:
    """YAML editor then variables editor (the old expert page is gone); both only save."""
    response = client.post(
        f"/apps/{name}/config/edit",
        data={"csrf_token": csrf, "nodock_config_text": nodock_config_text, "action": "save"},
        follow_redirects=False,
    )
    print("config_submit", name, response.status_code, response.headers.get("location"))
    assert response.status_code == 303, response.text
    response = client.post(
        f"/apps/{name}/env/edit",
        data=env_form(csrf, env_text),
        follow_redirects=False,
    )
    print("env_submit", name, response.status_code, response.headers.get("location"))
    assert response.status_code == 303, response.text


def multi_config_text(repo: Path) -> str:
    return f"""name: e2e-node-multi
source:
  type: git
  url: {repo.as_posix()}
  branch: main
runtime:
  type: node
  package_manager: npm
install:
  command: npm install
start:
  command: npm run start
  processes:
    - name: worker
      command: node worker.js
env_file: .env
settings_files:
  - state.json
storage:
  paths:
    - uploads
snapshots:
  include_venv: false
  pre_deploy_include_venv: false
"""


def vite_api_config_text(repo: Path) -> str:
    return f"""name: e2e-node-vite-api
source:
  type: git
  url: {repo.as_posix()}
  branch: main
runtime:
  type: node
  package_manager: npm
install:
  command: npm install
start:
  command: npm --prefix client run dev -- --host 0.0.0.0 --port $PORT
  processes:
    - name: api
      command: npm --prefix server run start
env_file: .env
settings_files:
  - server-state.json
storage:
  paths:
    - cache
snapshots:
  include_venv: false
  pre_deploy_include_venv: false
"""


def login(client: TestClient) -> str:
    login_page = client.get("/login")
    assert login_page.status_code == 200, login_page.text
    response = client.post(
        "/login",
        data={"username": "admin", "password": "admin"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    create_page = client.get("/apps/new")
    assert create_page.status_code == 200, create_page.text
    return extract_csrf(create_page.text)


def delete_apps(client: TestClient, csrf: str) -> None:
    for name in APP_NAMES:
        if asyncio.run(read_app(name)) is None:
            continue
        response = client.post(
            f"/apps/{name}/delete",
            data={"csrf_token": csrf, "confirm_name": name},
            follow_redirects=False,
        )
        print("delete_app", name, response.status_code)
        assert response.status_code == 303, response.text
        wait_for_app_deleted(name, timeout=90)


def create_fixture_repos() -> dict[str, Path]:
    root = settings.home / "e2e-fixtures"
    root.mkdir(parents=True, exist_ok=True)
    return {
        "root": root,
        "node_simple": create_node_simple_repo(root / "node-simple"),
        "node_multi": create_node_multi_repo(root / "node-multi"),
        "node_vite_api": create_node_vite_api_repo(root / "node-vite-api"),
        "static": create_static_repo(root / "static-html"),
    }


def create_node_simple_repo(repo: Path) -> Path:
    reset_repo_dir(repo)
    (repo / "package.json").write_text(
        """{
  "name": "nodock-e2e-node-simple",
  "version": "1.0.0",
  "scripts": {
    "start": "node server.js"
  },
  "engines": {
    "node": ">=18"
  }
}
""",
        encoding="utf-8",
    )
    (repo / ".env.example").write_text("CUSTOM_MESSAGE=from-env-example\nPORT=9999\n", encoding="utf-8")
    (repo / "server.js").write_text(
        """
const http = require('node:http');

const server = http.createServer((req, res) => {
  const body = `nodock-e2e-node-simple port=${process.env.PORT} custom=${process.env.CUSTOM_MESSAGE || 'missing'} node=${process.execPath} version=${process.version} cache=${process.env.NPM_CONFIG_CACHE} prefix=${process.env.NPM_CONFIG_PREFIX}\\n`;
  res.writeHead(200, {'content-type': 'text/plain; charset=utf-8'});
  res.end(body);
});

server.listen(Number(process.env.PORT), '0.0.0.0');
""".lstrip(),
        encoding="utf-8",
    )
    commit_repo(repo, "Initial Node simple app")
    return repo


def create_node_multi_repo(repo: Path) -> Path:
    reset_repo_dir(repo)
    write_node_multi_files(repo, code_version="v1", state_value="repo-v1")
    commit_repo(repo, "Initial Node multi app")
    return repo


def update_node_multi_fixture(repo: Path) -> None:
    write_node_multi_files(repo, code_version="v2", state_value="repo-v2")
    run_git(["add", "."], cwd=repo)
    run_git(["commit", "-m", "Update multi app defaults"], cwd=repo)


def write_node_multi_files(repo: Path, *, code_version: str, state_value: str) -> None:
    (repo / "uploads").mkdir(parents=True, exist_ok=True)
    (repo / "package.json").write_text(
        """{
  "name": "nodock-e2e-node-multi",
  "version": "1.0.0",
  "scripts": {
    "start": "node server.js"
  },
  "engines": {
    "node": ">=18"
  }
}
""",
        encoding="utf-8",
    )
    (repo / "state.json").write_text(f"{state_value}\n", encoding="utf-8")
    (repo / "uploads" / "saved.txt").write_text(f"{state_value}\n", encoding="utf-8")
    (repo / "server.js").write_text(
        f"""
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const codeVersion = '{code_version}';

function readText(filePath) {{
  try {{
    return fs.readFileSync(filePath, 'utf8').trim();
  }} catch (error) {{
    return 'missing';
  }}
}}

const server = http.createServer((req, res) => {{
  const dataDir = process.env.NODOCK_APP_DATA || '.';
  const body = [
    'nodock-e2e-node-multi',
    `code=${{codeVersion}}`,
    `port=${{process.env.PORT}}`,
    `custom=${{process.env.CUSTOM_MESSAGE || 'missing'}}`,
    `state=${{readText(path.join(process.cwd(), 'state.json'))}}`,
    `upload=${{readText(path.join(process.cwd(), 'uploads', 'saved.txt'))}}`,
    `worker=${{readText(path.join(dataDir, 'worker.txt'))}}`,
  ].join(' ') + '\\n';
  res.writeHead(200, {{'content-type': 'text/plain; charset=utf-8'}});
  res.end(body);
}});

server.listen(Number(process.env.PORT), '0.0.0.0');
""".lstrip(),
        encoding="utf-8",
    )
    (repo / "worker.js").write_text(
        """
const fs = require('node:fs');
const path = require('node:path');

const dataDir = process.env.NODOCK_APP_DATA || '.';
fs.mkdirSync(dataDir, {recursive: true});
fs.writeFileSync(path.join(dataDir, 'worker.txt'), 'worker-ok\\n');
setInterval(() => {}, 1000);
""".lstrip(),
        encoding="utf-8",
    )


def create_node_vite_api_repo(repo: Path) -> Path:
    reset_repo_dir(repo)
    (repo / "client").mkdir(parents=True)
    (repo / "server").mkdir(parents=True)
    (repo / "tools" / "fake-vite" / "bin").mkdir(parents=True)
    (repo / "cache").mkdir(parents=True)
    (repo / "package.json").write_text(
        """{
  "name": "nodock-e2e-node-vite-api-root",
  "version": "1.0.0",
  "private": true,
  "workspaces": [
    "client",
    "server"
  ],
  "engines": {
    "node": ">=18"
  }
}
""",
        encoding="utf-8",
    )
    (repo / "client" / "package.json").write_text(
        """{
  "name": "nodock-e2e-node-vite-api-client",
  "version": "1.0.0",
  "private": true,
  "scripts": {
    "dev": "vite"
  },
  "devDependencies": {
    "vite": "file:../tools/fake-vite"
  }
}
""",
        encoding="utf-8",
    )
    (repo / "client" / "index.html").write_text(
        "<!doctype html><html><body><div id=\"app\">nodock-e2e-vite-fixture</div></body></html>\n",
        encoding="utf-8",
    )
    (repo / "server" / "package.json").write_text(
        """{
  "name": "nodock-e2e-node-vite-api-server",
  "version": "1.0.0",
  "private": true,
  "scripts": {
    "start": "node api.js"
  }
}
""",
        encoding="utf-8",
    )
    (repo / "server-state.json").write_text("repo-v1\n", encoding="utf-8")
    (repo / "cache" / "value.txt").write_text("repo-v1\n", encoding="utf-8")
    (repo / "server" / "api.js").write_text(
        """
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');

function readText(filePath) {
  try {
    return fs.readFileSync(filePath, 'utf8').trim();
  } catch (error) {
    return 'missing';
  }
}

const current = process.env.NODOCK_APP_CURRENT || process.cwd();
const server = http.createServer((req, res) => {
  const body = [
    'api=api-ok',
    `apiPort=${process.env.API_PORT}`,
    `custom=${process.env.CUSTOM_MESSAGE || 'missing'}`,
    `state=${readText(path.join(current, 'server-state.json'))}`,
    `cache=${readText(path.join(current, 'cache', 'value.txt'))}`,
  ].join(' ') + '\\n';
  res.writeHead(200, {'content-type': 'text/plain; charset=utf-8'});
  res.end(body);
});

server.listen(Number(process.env.API_PORT), '127.0.0.1');
""".lstrip(),
        encoding="utf-8",
    )
    (repo / "tools" / "fake-vite" / "package.json").write_text(
        """{
  "name": "vite",
  "version": "0.0.0-nodock-e2e",
  "private": true,
  "bin": {
    "vite": "bin/vite.js"
  }
}
""",
        encoding="utf-8",
    )
    (repo / "tools" / "fake-vite" / "bin" / "vite.js").write_text(
        """#!/usr/bin/env node
const http = require('node:http');

function argValue(name, fallback) {
  const index = process.argv.indexOf(name);
  if (index >= 0 && process.argv[index + 1]) return process.argv[index + 1];
  const inline = process.argv.find((value) => value.startsWith(`${name}=`));
  return inline ? inline.slice(name.length + 1) : fallback;
}

function fetchApi(callback) {
  const apiPort = process.env.API_PORT;
  if (!apiPort) {
    callback('api=missing apiPort=missing');
    return;
  }
  const request = http.get({host: '127.0.0.1', port: Number(apiPort), path: '/', timeout: 1000}, (response) => {
    let body = '';
    response.setEncoding('utf8');
    response.on('data', (chunk) => { body += chunk; });
    response.on('end', () => callback(body.trim()));
  });
  request.on('error', () => callback(`api=unreachable apiPort=${apiPort}`));
  request.on('timeout', () => {
    request.destroy();
    callback(`api=timeout apiPort=${apiPort}`);
  });
}

const host = argValue('--host', '127.0.0.1');
const port = Number(argValue('--port', process.env.PORT || '5173'));
const server = http.createServer((req, res) => {
  fetchApi((apiBody) => {
    const body = [
      'nodock-e2e-node-vite-api',
      `frontPort=${process.env.PORT}`,
      `host=${host}`,
      `custom=${process.env.CUSTOM_MESSAGE || 'missing'}`,
      apiBody,
    ].join(' ') + '\\n';
    res.writeHead(200, {'content-type': 'text/plain; charset=utf-8'});
    res.end(body);
  });
});

server.listen(port, host);
""",
        encoding="utf-8",
    )
    commit_repo(repo, "Initial Node Vite API app")
    return repo


def create_static_repo(repo: Path) -> Path:
    reset_repo_dir(repo)
    (repo / "index.html").write_text(
        "<!doctype html><html><body><h1>nodock-e2e-static-ok</h1></body></html>\n",
        encoding="utf-8",
    )
    commit_repo(repo, "Initial static app")
    return repo


def reset_repo_dir(repo: Path) -> None:
    if repo.exists():
        shutil.rmtree(repo)
    repo.mkdir(parents=True)
    run_git(["init", "-b", "main"], cwd=repo)
    run_git(["config", "user.name", "Nodock E2E"], cwd=repo)
    run_git(["config", "user.email", "e2e@nodock.local"], cwd=repo)


def commit_repo(repo: Path, message: str) -> None:
    run_git(["add", "."], cwd=repo)
    run_git(["commit", "-m", message], cwd=repo)


def extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    if match is None:
        raise AssertionError("CSRF token not found.")
    return match.group(1)


def wait_for_app_status(name: str, status: str, timeout: float) -> App:
    deadline = time.time() + timeout
    last_status = "unknown"
    while time.time() < deadline:
        app_row = asyncio.run(read_app(name))
        if app_row and app_row.status == status:
            return app_row
        if app_row and app_row.status == "crashed":
            raise AssertionError(f"App {name} crashed.\n{latest_job_debug(name)}")
        if app_row:
            last_status = app_row.status
        time.sleep(0.5)
    raise TimeoutError(f"App {name} did not reach {status}. Last status: {last_status}\n{latest_job_debug(name)}")


def wait_for_app_deleted(name: str, timeout: float) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if asyncio.run(read_app(name)) is None:
            return
        time.sleep(0.5)
    raise TimeoutError(f"App {name} was not deleted.\n{latest_job_debug(name)}")


def wait_for_job_status(job_id: int, status: str, timeout: float) -> None:
    deadline = time.time() + timeout
    last_status = "none"
    while time.time() < deadline:
        job = asyncio.run(read_job(job_id))
        if job:
            last_status = job.status
            if job.status == status:
                return
            if job.status in {"failed", "cancelled"}:
                raise AssertionError(f"Job {job_id} ended as {job.status}: {job.error}\n{job_log_tail(job)}")
        time.sleep(0.5)
    job = asyncio.run(read_job(job_id))
    raise TimeoutError(f"Job {job_id} did not reach {status}. Last status: {last_status}\n{job_log_tail(job) if job else ''}")


async def read_app(name: str) -> App | None:
    async with app.state.session_factory() as db:
        return (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()


async def read_latest_job_id(name: str, kind: str) -> int | None:
    async with app.state.session_factory() as db:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            return None
        job = (
            await db.execute(
                select(Job).where(Job.related_app_id == app_row.id, Job.kind == kind).order_by(desc(Job.id)).limit(1)
            )
        ).scalar_one_or_none()
        return job.id if job else None


def wait_for_new_job(name: str, kind: str, previous_id: int | None, timeout: float) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job_id = asyncio.run(read_latest_job_id(name, kind))
        if job_id is not None and job_id != previous_id:
            wait_for_job_status(job_id, "success", timeout)
            return
        time.sleep(0.3)
    raise TimeoutError(f"Aucun nouveau job {kind} pour {name}.")


async def read_job(job_id: int) -> Job | None:
    async with app.state.session_factory() as db:
        return await db.get(Job, job_id)


async def read_latest_job(name: str) -> Job | None:
    async with app.state.session_factory() as db:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            return None
        return (
            await db.execute(
                select(Job)
                .where(Job.related_app_id == app_row.id)
                .order_by(desc(Job.created_at))
                .limit(1)
            )
        ).scalar_one_or_none()


def latest_job_debug(name: str) -> str:
    job = asyncio.run(read_latest_job(name))
    if job is None:
        return "No job found."
    return f"Latest job {job.id} {job.status}: {job.error}\n{job_log_tail(job)}"


def job_log_tail(job: Job | None, max_chars: int = 4000) -> str:
    if job is None or not job.log_path:
        return ""
    try:
        text = Path(job.log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-max_chars:]


def fetch_until_contains(url: str, needles: tuple[str, ...], timeout: float = 30.0) -> str:
    deadline = time.time() + timeout
    last_body = ""
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                last_body = response.read().decode("utf-8", errors="replace")
            if all(needle in last_body for needle in needles):
                return last_body
        except Exception as exc:
            last_error = exc
        time.sleep(0.5)
    raise AssertionError(f"Unable to fetch expected body from {url}. Last error={last_error!r}, body={last_body!r}")


def run_git(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


if __name__ == "__main__":
    main()
