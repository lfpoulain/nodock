from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

E2E_HOME = Path(os.environ.get("NODOCK_HOME", "/tmp/nodock-e2e-python")).resolve()
if os.name != "nt" and not str(E2E_HOME).startswith("/tmp/"):
    raise RuntimeError("NODOCK_HOME doit rester sous /tmp pour ce test e2e.")
os.environ["NODOCK_HOME"] = str(E2E_HOME)
os.environ.setdefault("NODOCK_ADMIN_PASSWORD", "admin")

APP_NAME = "e2e-python"
PM2_NAME = "nodock-e2e-python"


def cleanup_pm2_processes() -> None:
    pm2 = os.getenv("NODOCK_PM2", "pm2")
    subprocess.run([pm2, "delete", PM2_NAME], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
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


cleanup_pm2_processes()
if E2E_HOME.exists():
    shutil.rmtree(E2E_HOME)
seed_python_runtimes(E2E_HOME)

from fastapi.testclient import TestClient
from sqlalchemy import desc, select

from nodock.web.application import create_app as create_web_app

from nodock.models import App, Job, Snapshot

app = create_web_app()
settings = app.state.settings


def main() -> None:
    source_repo = create_python_fixture_repo()
    print("fixture_repo", source_repo)

    try:
        with TestClient(app) as client:
            login = client.post(
                "/login",
                data={"username": "admin", "password": "admin"},
                follow_redirects=False,
            )
            assert login.status_code == 303, login.text

            create_page = client.get("/apps/new")
            token = extract_csrf(create_page.text)
            response = client.post(
                "/apps",
                data={
                    "csrf_token": token,
                    "name": APP_NAME,
                    "source_url": str(source_repo),
                    "source_branch": "",
                    "runtime_type": "python",
                    "runtime_version": "",
                    "port": "",
                    "start_command": "python main.py",
                },
                follow_redirects=False,
            )
            print("create_app", response.status_code, response.headers.get("location"))
            assert response.status_code == 303, response.text
            assert response.headers.get("location", "").startswith(f"/apps/{APP_NAME}/deploy")

            deploy_via_ui(client, token, env_text="CUSTOM_MESSAGE=from-env-example\n")

            app_row = wait_for_app_status(APP_NAME, "running", timeout=120)
            assert app_row.port is not None
            print("app_running", app_row.name, app_row.port)

            body = fetch_url(f"http://127.0.0.1:{app_row.port}/")
            print("app_http", body.strip())
            assert "nodock-e2e-ok" in body
            assert f"port={app_row.port}" in body
            assert "custom=from-env-example" in body

            logs = client.get(f"/apps/{APP_NAME}/logs/raw")
            print("app_logs", logs.status_code)
            assert logs.status_code == 200

            detail = client.get(f"/apps/{APP_NAME}")
            action_token = extract_csrf(detail.text)

            post_app_action(client, "stop", action_token)
            wait_for_job_status(APP_NAME, "pm2-stop", "success", timeout=60)
            app_row = wait_for_app_status(APP_NAME, "stopped", timeout=30)
            print("app_stopped", app_row.name)

            post_app_action(client, "start", action_token)
            wait_for_job_status(APP_NAME, "pm2-start", "success", timeout=60)
            app_row = wait_for_app_status(APP_NAME, "running", timeout=30)
            print("app_restarted_from_stop", app_row.name, app_row.port)
            body = fetch_url(f"http://127.0.0.1:{app_row.port}/")
            assert "nodock-e2e-ok" in body

            post_app_action(client, "restart", action_token)
            wait_for_job_status(APP_NAME, "pm2-restart", "success", timeout=60)
            app_row = wait_for_app_status(APP_NAME, "running", timeout=30)
            print("app_pm2_restart", app_row.name, app_row.port)
            body = fetch_url(f"http://127.0.0.1:{app_row.port}/")
            assert "nodock-e2e-ok" in body

            exercise_snapshot_restore(client, action_token, app_row.port)

            delete_response = client.post(
                f"/apps/{APP_NAME}/delete",
                data={"csrf_token": action_token, "confirm_name": APP_NAME},
                follow_redirects=False,
            )
            print("delete_app", delete_response.status_code)
            assert delete_response.status_code == 303

            wait_for_app_deleted(APP_NAME, timeout=60)
            print("app_deleted", APP_NAME)
    finally:
        cleanup_pm2_processes()


def exercise_snapshot_restore(client: TestClient, csrf: str, port: int) -> None:
    from dataclasses import replace
    from nodock.services.app_config import read_app_config, write_app_config

    root = settings.apps_dir / APP_NAME
    config = read_app_config(root)
    write_app_config(replace(config, storage_paths=("state.txt",)))
    (root / "current" / "state.txt").write_text("snapshot-data")
    deploy_via_ui(client, csrf, env_text="CUSTOM_MESSAGE=from-env-example\n")
    original = (root / "current" / "main.py").read_text()
    for carbon in (False, True):
        previous_job = asyncio.run(read_latest_job_id(APP_NAME, "snapshot-create"))
        response = client.post(f"/apps/{APP_NAME}/snapshots", data={
            "csrf_token": csrf, "snapshot_name": f"e2e-carbon-{carbon}",
            "include_venv": "1" if carbon else "",
        }, follow_redirects=False)
        assert response.status_code == 303, response.text
        assert "tab=backups" in response.headers.get("location", ""), response.headers.get("location")
        wait_for_new_job(APP_NAME, "snapshot-create", previous_job, 120)

        async def latest_snapshot():
            async with app.state.session_factory() as db:
                return (await db.execute(select(Snapshot).where(Snapshot.trigger == "manual").order_by(Snapshot.id.desc()).limit(1))).scalar_one()

        snapshot = asyncio.run(latest_snapshot())
        assert Path(snapshot.archive_path).stat().st_mode & 0o777 == 0o600
        (root / "current" / "main.py").write_text("raise RuntimeError('changed code')")
        (root / "data" / "state.txt").write_text("changed-data")
        response = client.post(f"/apps/{APP_NAME}/snapshots/{snapshot.id}/restore", data={"csrf_token": csrf}, follow_redirects=False)
        assert response.status_code == 303, response.text
        wait_for_job_id_status(int(response.headers["location"].rsplit("/", 1)[-1]), "success", 120)
        assert "nodock-e2e-ok" in fetch_url(f"http://127.0.0.1:{port}/")
        assert (root / "current" / "main.py").read_text() == original
        assert (root / "data" / "state.txt").read_text() == "snapshot-data"
        assert not list(root.glob(".restore-backup-*"))
        print("snapshot_restore_http_ok", "carbon" if carbon else "normal")


def env_form(csrf: str, env_text: str) -> dict[str, object]:
    """Fields of the Variables editor post: one env_key / env_value pair per KEY=value line."""
    pairs = [line.split("=", 1) for line in env_text.splitlines() if "=" in line]
    return {"csrf_token": csrf, "env_key": [key for key, _ in pairs], "env_value": [value for _, value in pairs]}


def deploy_via_ui(client: TestClient, csrf: str, env_text: str | None = None, reset_data: bool = False) -> None:
    """Save the prepared variables and commands, then confirm the deploy recap (the only deploy door)."""
    if env_text is not None:
        response = client.post(
            f"/apps/{APP_NAME}/env/edit",
            data=env_form(csrf, env_text),
            follow_redirects=False,
        )
        print("env_submit", response.status_code, response.headers.get("location"))
        assert response.status_code == 303, response.text
        assert response.headers.get("location", "").startswith(f"/apps/{APP_NAME}?tab=variables")

    response = client.post(
        f"/apps/{APP_NAME}/settings",
        data={
            "csrf_token": csrf,
            "package_manager": "pip",
            "install_command": "pip install -r requirements.txt",
            "build_command": "",
            "migrate_command": "",
            "start_command": "python main.py",
        },
        follow_redirects=False,
    )
    print("settings_submit", response.status_code, response.headers.get("location"))
    assert response.status_code == 303, response.text
    assert "settings_status=saved" in response.headers.get("location", ""), response.headers.get("location")

    recap = client.get(f"/apps/{APP_NAME}/deploy" + ("?reset_data=1" if reset_data else ""))
    assert recap.status_code == 200, recap.text
    form = {
        "csrf_token": csrf,
        "plan_token": extract_hidden(recap.text, "plan_token"),
        "prepared_hash": extract_hidden(recap.text, "prepared_hash"),
    }
    if reset_data:
        form["reset_data"] = "1"
    response = client.post(f"/apps/{APP_NAME}/deploy", data=form, follow_redirects=False)
    print("deploy_confirm", response.status_code, response.headers.get("location"))
    assert response.status_code == 303, response.text
    assert response.headers["location"].startswith("/jobs/"), response.headers["location"]
    job_id = int(response.headers["location"].rstrip("/").split("/")[-1])
    wait_for_job_id_status(job_id, "success", timeout=120)


def extract_hidden(html: str, name: str) -> str:
    match = re.search(rf'name="{name}"[^>]*value="([^"]+)"', html) or re.search(rf'value="([^"]+)"[^>]*name="{name}"', html)
    if match is None:
        raise AssertionError(f"Champ cache {name} introuvable dans le recap.")
    return match.group(1)


def create_python_fixture_repo() -> Path:
    root = Path(os.environ["NODOCK_HOME"]) / "e2e-fixtures"
    repo = root / "python-http"
    if repo.exists():
        shutil.rmtree(repo)
    repo.mkdir(parents=True)

    (repo / "requirements.txt").write_text("", encoding="utf-8")
    (repo / ".env.example").write_text("CUSTOM_MESSAGE=from-env-example\nPORT=9999\n", encoding="utf-8")
    (repo / "main.py").write_text(
        """
from __future__ import annotations

import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        port = os.environ.get("PORT", "missing")
        custom = os.environ.get("CUSTOM_MESSAGE", "missing")
        body = f"nodock-e2e-ok port={port} custom={custom}\\n".encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


if __name__ == "__main__":
    port = int(os.environ["PORT"])
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
""".lstrip(),
        encoding="utf-8",
    )

    run_git(["init", "-b", "main"], cwd=repo)
    run_git(["config", "user.name", "Nodock E2E"], cwd=repo)
    run_git(["config", "user.email", "e2e@nodock.local"], cwd=repo)
    run_git(["add", "."], cwd=repo)
    run_git(["commit", "-m", "Initial Python HTTP app"], cwd=repo)
    return repo


def extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    if match is None:
        raise AssertionError("CSRF token not found.")
    return match.group(1)


def wait_for_app_status(name: str, status: str, timeout: float) -> App:
    deadline = time.time() + timeout
    last_job_status = "unknown"
    while time.time() < deadline:
        app_row, last_job_status = asyncio.run(read_app_and_last_job(name))
        if app_row and app_row.status == status:
            return app_row
        if app_row and app_row.status == "crashed":
            raise AssertionError(f"App crashed. Last job status: {last_job_status}")
        time.sleep(0.5)
    raise TimeoutError(f"App {name} did not reach status {status}. Last job status: {last_job_status}")


def wait_for_app_deleted(name: str, timeout: float) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        app_row, _ = asyncio.run(read_app_and_last_job(name))
        if app_row is None:
            return
        time.sleep(0.5)
    raise TimeoutError(f"App {name} was not deleted.")


def wait_for_job_status(name: str, kind: str, status: str, timeout: float) -> None:
    deadline = time.time() + timeout
    last_status = "none"
    while time.time() < deadline:
        last_status = asyncio.run(read_latest_job_status(name, kind)) or "none"
        if last_status == status:
            return
        if last_status in {"failed", "cancelled"}:
            raise AssertionError(f"Job {kind} ended as {last_status}.")
        time.sleep(0.5)
    raise TimeoutError(f"Job {kind} did not reach {status}. Last status: {last_status}")


def wait_for_job_id_status(job_id: int, status: str, timeout: float) -> None:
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


def post_app_action(client: TestClient, action: str, csrf_token: str) -> None:
    response = client.post(
        f"/apps/{APP_NAME}/{action}",
        data={"csrf_token": csrf_token},
        follow_redirects=False,
    )
    print(f"{action}_app", response.status_code, response.headers.get("location"))
    assert response.status_code == 303, response.text


async def read_app_and_last_job(name: str) -> tuple[App | None, str]:
    async with app.state.session_factory() as db:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        job = (
            await db.execute(
                select(Job).where(Job.title.like(f"%{name}%")).order_by(desc(Job.created_at)).limit(1)
            )
        ).scalar_one_or_none()
        return app_row, job.status if job else "none"


async def read_latest_job_status(name: str, kind: str) -> str | None:
    async with app.state.session_factory() as db:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            return None
        job = (
            await db.execute(
                select(Job)
                .where(Job.related_app_id == app_row.id, Job.kind == kind)
                .order_by(desc(Job.created_at))
                .limit(1)
            )
        ).scalar_one_or_none()
        return job.status if job else None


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
            wait_for_job_id_status(job_id, "success", timeout)
            return
        time.sleep(0.3)
    raise TimeoutError(f"Aucun nouveau job {kind} pour {name}.")


async def read_job(job_id: int) -> Job | None:
    async with app.state.session_factory() as db:
        return await db.get(Job, job_id)


def job_log_tail(job: Job | None, max_chars: int = 4000) -> str:
    if job is None or not job.log_path:
        return ""
    try:
        text = Path(job.log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-max_chars:]


def fetch_url(url: str) -> str:
    deadline = time.time() + 30
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return response.read().decode("utf-8", errors="replace")
        except Exception as exc:
            last_error = exc
            time.sleep(0.5)
    raise AssertionError(f"Unable to fetch {url}: {last_error}")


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
