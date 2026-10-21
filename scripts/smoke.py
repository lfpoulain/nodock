from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import desc, select

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nodock.web.application import create_app as create_web_app

from nodock.models import App, Job
from nodock.services.detection import detect_runtime, python_command_with_port
from nodock.services.app_env import read_local_env_values
from nodock.services.app_config import read_app_config
from nodock.services.jobs import redact_text
from nodock.services.paths import app_root
from nodock.services.pm2 import app_env, app_status_from_pm2, parse_pm2_jlist

app = create_web_app()
settings = app.state.settings


def main() -> None:
    git_fixture = _try_create_git_remote_fixture()

    with TestClient(app) as client:
        health = client.get("/health")
        print("health", health.status_code, health.text)

        login_page = client.get("/login")
        print("login_page", login_page.status_code)

        login = client.post(
            "/login",
            data={"username": "admin", "password": "admin"},
            follow_redirects=False,
        )
        print("login", login.status_code, login.headers.get("location"))

        dashboard = client.get("/")
        print("dashboard", dashboard.status_code)

        runtimes = client.get("/settings/runtimes")
        print("runtimes", runtimes.status_code)

        new_app = client.get("/apps/new")
        print("new_app", new_app.status_code)
        assert "Port" in new_app.text

        hardening_status = _exercise_hardening_helpers()
        print("hardening", hardening_status)

        asyncio.run(_create_delete_fixture())
        app_logs = client.get("/apps/delete-smoke/logs/raw")
        print("app_logs", app_logs.status_code)

        app_detail_api = client.get("/api/v1/apps/delete-smoke")
        print("api_app_detail", app_detail_api.status_code, app_detail_api.json())

        env_status = _exercise_env_editor(client)
        print("env_editor", env_status)

        delete_status = _exercise_delete_app(client)
        print("delete_app", delete_status)

        job_api_status = _exercise_job_api(client)
        print("api_job", job_api_status)

        apps = client.get("/api/v1/apps")
        print("api_apps", apps.status_code, apps.json())

        if git_fixture:
            source_url, default_branch = git_fixture
            branches = client.get(
                "/api/v1/git/branches",
                params={"source_url": source_url},
                headers={"x-csrf-token": _extract_csrf(new_app.text)},
            )
            print("git_branches", branches.status_code, branches.json())
        else:
            branches = None
            default_branch = None
            print("git_branches skipped")

        assert health.status_code == 200
        assert health.text == "ok"
        assert login_page.status_code == 200
        assert login.status_code == 303
        assert dashboard.status_code == 200
        assert runtimes.status_code == 200
        assert new_app.status_code == 200
        assert hardening_status == "ok"
        assert app_logs.status_code == 200
        assert "stdout smoke" in app_logs.text
        assert "stderr smoke" in app_logs.text
        assert app_detail_api.status_code == 200
        assert app_detail_api.json()["name"] == "delete-smoke"
        assert env_status == "ok"
        assert delete_status in ("ok", "skipped")
        assert job_api_status == "ok"
        assert apps.status_code == 200
        if branches is not None:
            assert branches.status_code == 200
            assert branches.json()["default_branch"] == default_branch
            assert default_branch in branches.json()["branches"]


def _try_create_git_remote_fixture() -> tuple[str, str] | None:
    try:
        return _create_git_remote_fixture()
    except (subprocess.CalledProcessError, PermissionError) as exc:
        print(f"git_fixture skipped: {exc}")
        return None


def _exercise_delete_app(client: TestClient) -> str:
    try:
        asyncio.run(_create_delete_fixture())
        detail = client.get("/apps/delete-smoke")
        token_match = re.search(r'name="csrf_token" value="([^"]+)"', detail.text)
        if token_match is None:
            raise AssertionError("CSRF token introuvable sur la page app.")

        response = client.post(
            "/apps/delete-smoke/delete",
            data={"csrf_token": token_match.group(1), "confirm_name": "delete-smoke"},
            follow_redirects=False,
        )
        if response.status_code != 303:
            raise AssertionError(f"Suppression app status inattendu: {response.status_code}")

        root = app_root(settings, "delete-smoke")
        for _ in range(30):
            if not asyncio.run(_app_exists("delete-smoke")) and not root.exists():
                return "ok"
            time.sleep(0.1)
        raise AssertionError("L'app delete-smoke existe encore apres le job de suppression.")
    except PermissionError as exc:
        print(f"delete_app skipped: {exc}")
        return "skipped"


def _exercise_env_editor(client: TestClient) -> str:
    asyncio.run(_create_env_fixture())
    try:
        detail = client.get("/apps/env-smoke")
        assert detail.status_code == 200
        assert "Variables" in detail.text
        token = _extract_csrf(detail.text)
        edit_page = client.get("/apps/env-smoke/env/edit")
        assert edit_page.status_code == 200
        assert "Variables du prochain deploy" in edit_page.text
        assert "Coller un fichier .env" in edit_page.text
        assert ".env.example" in edit_page.text
        assert "Binaires et outils" not in edit_page.text

        save = client.post(
            "/apps/env-smoke/env/edit",
            data={"csrf_token": token, "env_key": ["FOO", "QUOTED"], "env_value": ["bar", "hello world"]},
            follow_redirects=False,
        )
        assert save.status_code == 303, save.text
        assert save.headers.get("location", "").startswith("/apps/env-smoke?tab=variables"), save.headers.get("location")

        deploy_save = client.post(
            "/apps/env-smoke/env/edit",
            data={
                "csrf_token": token, "env_key": ["FOO", "QUOTED"], "env_value": ["bar", "hello world"], "action": "deploy",
            },
            follow_redirects=False,
        )
        assert deploy_save.status_code == 303, deploy_save.text
        assert deploy_save.headers.get("location", "").startswith("/apps/env-smoke/deploy"), deploy_save.headers.get("location")

        settings_save = client.post(
            "/apps/env-smoke/settings",
            data={"csrf_token": token, "tool_packages": "", "system_tools": ""},
            follow_redirects=False,
        )
        assert settings_save.status_code == 303, settings_save.text
        assert "settings_status=saved" in settings_save.headers.get("location", ""), settings_save.headers.get("location")

        values = asyncio.run(_read_env_values("env-smoke"))
        assert values["FOO"] == "bar"
        assert values["QUOTED"] == "hello world"
        env_file = app_root(settings, "env-smoke") / ".env"
        assert "PORT=" not in env_file.read_text(encoding="utf-8")
        assert not (app_root(settings, "env-smoke") / "current" / ".env").exists()
        assert "FOO=bar" in env_file.read_text(encoding="utf-8")
        if os.name != "nt":
            assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

        suggestion = client.get("/apps/env-smoke/env/edit?add=EXAMPLE_ONLY")
        assert suggestion.status_code == 200, suggestion.text
        assert "EXAMPLE_ONLY" in suggestion.text
        imported = client.post(
            "/apps/env-smoke/env/edit",
            data={
                "csrf_token": token,
                "env_key": ["FOO", "QUOTED", "EXAMPLE_ONLY"],
                "env_value": ["bar", "hello world", "from-example"],
            },
            follow_redirects=False,
        )
        assert imported.status_code == 303, imported.text

        values = asyncio.run(_read_env_values("env-smoke"))
        assert values["FOO"] == "bar"
        assert values["EXAMPLE_ONLY"] == "from-example"
        assert "PORT" not in values
        assert "EXAMPLE_ONLY=from-example" in env_file.read_text(encoding="utf-8")

        refreshed = client.get("/apps/env-smoke?tab=variables")
        assert "FOO" in refreshed.text
        assert "bar" in refreshed.text
        assert "EXAMPLE_ONLY" in refreshed.text
        assert "from-example" in refreshed.text
        config_status = _exercise_config_editor(client, token)
        assert config_status == "ok"
        return "ok"
    finally:
        asyncio.run(_cleanup_fixture_app("env-smoke"))


def _exercise_hardening_helpers() -> str:
    env = app_env({"CUSTOM_VALUE": "from-app"}, 18000, None)
    assert env["CUSTOM_VALUE"] == "from-app"
    assert env["PORT"] == "18000"
    assert "PATH" in env
    assert "NODOCK_ADMIN_PASSWORD" not in env

    redacted = redact_text(
        "git clone https://user:secret@example.local/repo.git NODOCK_ADMIN_PASSWORD=admin token=abc123"
    )
    assert "secret" not in redacted
    assert "admin" not in redacted
    assert "abc123" not in redacted
    assert "<redacted>" in redacted

    statuses = parse_pm2_jlist(
        '[{"name":"nodock-ok","pm2_env":{"status":"online"}},'
        '{"name":"nodock-bad","pm2_env":{"status":"errored"}}]'
    )
    assert statuses["nodock-ok"] == "running"
    assert statuses["nodock-bad"] == "crashed"
    assert app_status_from_pm2("stopped") == "stopped"

    with tempfile.TemporaryDirectory() as temp_dir:
        project = Path(temp_dir)
        (project / "app").mkdir()
        (project / "app" / "__init__.py").write_text("", encoding="utf-8")
        (project / "app" / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
        (project / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
        detected = detect_runtime(project, use_repo_config=False)
        assert detected["start_command"] == "uvicorn app.main:app --host 0.0.0.0 --port $PORT"
        fixed = python_command_with_port(project, "python -m uvicorn main:app --host 127.0.0.1 --port 8000")
        assert fixed == "python -m uvicorn app.main:app --host 0.0.0.0 --port $PORT"
    return "ok"


def _exercise_config_editor(client: TestClient, token: str) -> str:
    page = client.get("/apps/env-smoke/config/edit")
    assert page.status_code == 200, page.text
    assert 'name="nodock_config_text"' in page.text

    config_text = """name: env-smoke
runtime:
  type: python
start:
  command: python main.py
network:
  port: 18042
env_file: .env
"""
    validation = client.post(
        "/api/v1/apps/env-smoke/config/validate",
        json={"nodock_config_text": config_text},
        headers={"x-csrf-token": token},
    )
    assert validation.status_code == 200, validation.text
    payload = validation.json()
    assert payload["ok"] is True
    assert "normalized_yaml" in payload

    invalid = client.post(
        "/api/v1/apps/env-smoke/config/validate",
        json={"nodock_config_text": "storage:\n  paths:\n    - /tmp/bad\n"},
        headers={"x-csrf-token": token},
    )
    assert invalid.status_code == 200, invalid.text
    assert invalid.json()["ok"] is False

    save = client.post(
        "/apps/env-smoke/config/edit",
        data={"csrf_token": token, "nodock_config_text": config_text, "action": "save"},
        follow_redirects=False,
    )
    assert save.status_code == 303, save.text
    saved = asyncio.run(_read_app_config("env-smoke"))
    assert saved.start_command == "python main.py"
    assert saved.port == 18042
    return "ok"


def _exercise_job_api(client: TestClient) -> str:
    job_id = asyncio.run(_latest_job_id())
    if job_id is None:
        raise AssertionError("Aucun job trouve pour tester l'API job.")
    response = client.get(f"/api/v1/jobs/{job_id}")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["id"] == job_id
    assert payload["status"] in {"queued", "running", "success", "failed"}
    assert "has_log" in payload
    return "ok"


def _extract_csrf(html: str) -> str:
    token_match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    if token_match is None:
        raise AssertionError("CSRF token introuvable.")
    return token_match.group(1)


async def _create_delete_fixture() -> None:
    root = app_root(settings, "delete-smoke")
    root.mkdir(parents=True, exist_ok=True)
    (root / "marker.txt").write_text("delete me\n", encoding="utf-8")
    logs = root / "logs"
    logs.mkdir(exist_ok=True)
    (logs / "stdout.log").write_text("stdout smoke\n", encoding="utf-8")
    (logs / "stderr.log").write_text("stderr smoke\n", encoding="utf-8")

    async with app.state.session_factory() as db:
        existing = (await db.execute(select(App).where(App.name == "delete-smoke"))).scalar_one_or_none()
        if existing is not None:
            await db.delete(existing)
            await db.commit()
        db.add(
            App(
                name="delete-smoke",
                display_name="delete-smoke",
                runtime_type="python",
                source_type="git",
                source_branch="main",
                status="stopped",
            )
        )
        await db.commit()


async def _create_env_fixture() -> None:
    await _cleanup_fixture_app("env-smoke")
    root = app_root(settings, "env-smoke")
    current = root / "current"
    current.mkdir(parents=True, exist_ok=True)
    (current / ".env.example").write_text(
        "FOO=from-example\nEXAMPLE_ONLY=from-example\nPORT=9999\n",
        encoding="utf-8",
    )

    async with app.state.session_factory() as db:
        db.add(
            App(
                name="env-smoke",
                display_name="env-smoke",
                runtime_type="python",
                source_type="git",
                source_branch="main",
                status="stopped",
                port=18042,
            )
        )
        await db.commit()


async def _read_env_values(name: str) -> dict[str, str]:
    async with app.state.session_factory() as db:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one()
        root = app_root(settings, name)
        return read_local_env_values(root, read_app_config(root, app_row))


async def _read_app_config(name: str):
    async with app.state.session_factory() as db:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one()
        root = app_root(settings, name)
        return read_app_config(root, app_row)


async def _cleanup_fixture_app(name: str) -> None:
    root = app_root(settings, name)
    async with app.state.session_factory() as db:
        existing = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if existing is not None:
            await db.delete(existing)
            await db.commit()
    if root.exists():
        shutil.rmtree(root)


async def _app_exists(name: str) -> bool:
    async with app.state.session_factory() as db:
        return (await db.execute(select(App).where(App.name == name))).scalar_one_or_none() is not None


async def _latest_job_id() -> int | None:
    async with app.state.session_factory() as db:
        job = (await db.execute(select(Job).order_by(desc(Job.created_at)).limit(1))).scalar_one_or_none()
        return job.id if job else None


def _create_git_remote_fixture() -> tuple[str, str]:
    temp_parent = Path(os.getenv("NODOCK_HOME", str(ROOT / ".nodock-smoke"))) / "tmp"
    temp_parent.mkdir(parents=True, exist_ok=True)
    repo = Path(tempfile.mkdtemp(prefix="nodock-git-remote-", dir=str(temp_parent)))
    _run_git(["init", "-b", "main"], cwd=repo)
    _run_git(["-C", str(repo), "config", "user.name", "Nodock Smoke"])
    _run_git(["-C", str(repo), "config", "user.email", "smoke@nodock.local"])
    (repo / "README.md").write_text("# Smoke\n", encoding="utf-8")
    _run_git(["-C", str(repo), "add", "README.md"])
    _run_git(["-C", str(repo), "commit", "-m", "Initial"])
    _run_git(["-C", str(repo), "branch", "develop"])
    return str(repo).replace("\\", "/"), "main"


def _run_git(args: list[str], cwd: Path | None = None) -> None:
    subprocess.run(
        ["git", *args],
        check=True,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


if __name__ == "__main__":
    main()
