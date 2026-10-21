"""Real-PM2 end-to-end run of the `once` and `cron` run modes with a script that exits by itself.

Needs PM2 and a standalone Python runtime (same seeding as scripts/e2e_python_app.py):
  NODOCK_HOME=/tmp/nodock-e2e-run-modes NODOCK_E2E_PYTHON_RUNTIMES=<runtimes/python> python scripts/e2e_run_modes.py
Takes about three minutes: it waits for real cron ticks.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

E2E_HOME = Path(os.environ.get("NODOCK_HOME", "/tmp/nodock-e2e-run-modes")).resolve()
if os.name != "nt" and not str(E2E_HOME).startswith("/tmp/"):
    raise RuntimeError("NODOCK_HOME doit rester sous /tmp pour ce test e2e.")
os.environ["NODOCK_HOME"] = str(E2E_HOME)
os.environ.setdefault("NODOCK_ADMIN_PASSWORD", "admin")

APP_NAME = "e2e-run-mode"
PM2_NAME = "nodock-e2e-run-mode"
PM2 = os.getenv("NODOCK_PM2", "pm2")


def pm2_cleanup() -> None:
    subprocess.run([PM2, "delete", PM2_NAME], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    subprocess.run([PM2, "save"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def seed_python_runtimes(home: Path) -> None:
    source = Path(
        os.environ.get("NODOCK_E2E_PYTHON_RUNTIMES", str(Path.home() / ".nodock" / "runtimes" / "python"))
    ).expanduser()
    target = home / "runtimes" / "python"
    target.mkdir(parents=True, exist_ok=True)
    versions = [path for path in sorted(source.iterdir()) if path.is_dir()] if source.exists() else []
    if not versions:
        raise RuntimeError(f"Aucun runtime Python standalone dans {source} (NODOCK_E2E_PYTHON_RUNTIMES).")
    for version_dir in versions:
        link = target / version_dir.name
        if not link.exists():
            try:
                link.symlink_to(version_dir, target_is_directory=True)
            except OSError:
                shutil.copytree(version_dir, link, symlinks=True)


pm2_cleanup()
if E2E_HOME.exists():
    shutil.rmtree(E2E_HOME)
seed_python_runtimes(E2E_HOME)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import desc, select  # noqa: E402

from nodock.models import Job  # noqa: E402
from nodock.web.application import create_app as create_web_app  # noqa: E402

app = create_web_app()
settings = app.state.settings
SCRIPT_OK = 'import sys\nprint("run-ok", flush=True)\nsys.exit(0)\n'
SCRIPT_FAIL = 'import sys\nprint("run-bad", flush=True)\nsys.exit(3)\n'
SCRIPT_LATE_FAIL = 'import sys, time\nprint("run-late", flush=True)\ntime.sleep(7)\nsys.exit(4)\n'


def main() -> None:
    repo = create_fixture_repo()
    try:
        with TestClient(app) as client:
            assert client.post("/login", data={"username": "admin", "password": "admin"}, follow_redirects=False).status_code == 303
            csrf = extract_csrf(client.get("/apps/new").text)
            created = client.post(
                "/apps",
                data={
                    "csrf_token": csrf, "name": APP_NAME, "source_url": str(repo), "source_branch": "", "runtime_type": "python",
                    "run_mode": "once", "start_command": "python main.py", "port": "",
                },
                follow_redirects=False,
            )
            assert created.status_code == 303, created.text
            print("create_once", created.headers["location"])

            # 1. once: the first run exits 0 -> the deploy succeeds and the app is "termine", not crashed.
            deploy(client, csrf)
            state = wait_for_display(client, "finished")
            ecosystem = json.loads((settings.apps_dir / APP_NAME / ".nodock/ecosystem.config.json").read_text())["apps"][0]
            assert ecosystem["autorestart"] is False and "cron_restart" not in ecosystem, ecosystem
            process = pm2_process()
            assert process["pm2_env"]["status"] == "stopped" and process["pm2_env"]["exit_code"] == 0, process["pm2_env"]
            assert process["pm2_env"]["restart_time"] == 0, "the script must not have been restarted by PM2"
            assert run_count() == 1, run_count()
            page = client.get(f"/apps/{APP_NAME}").text
            assert ">termine</span>" in page and ">plante</span>" not in page, "badge"
            assert "code 0 (succes)" in page and "Dernier lancement" in page, "apercu"
            print("once_finished", state["display_status"], "exit_code", process["pm2_env"]["exit_code"], "runs", run_count())

            # 2. Redemarrer runs it again, still never marked crashed.
            post_action(client, "restart")
            wait_for_job(latest_job_id("pm2-restart"))
            wait_for_runs(2)
            wait_for_display(client, "finished")
            print("once_restart_runs", run_count())

            # 3. cron: the schedule re-runs the script; between runs the app is "planifie (prochaine execution ...)".
            response = client.post(
                f"/apps/{APP_NAME}/settings",
                data={"csrf_token": csrf, "config_form": "1", "source_url": str(repo), "run_mode": "cron", "cron": "* * * * *",
                      "start_command": "python main.py", "install_command": "", "package_manager": "pip"},
                follow_redirects=False,
            )
            assert response.status_code == 303, response.text[-500:]
            deploy(client, csrf)
            state = wait_for_display(client, "scheduled")
            assert state["next_run_label"], state
            eco = json.loads((settings.apps_dir / APP_NAME / ".nodock/ecosystem.config.json").read_text())["apps"][0]
            assert eco["cron_restart"] == "* * * * *" and eco["autorestart"] is False, eco
            assert pm2_process()["pm2_env"]["cron_restart"] == "* * * * *"
            page = client.get(f"/apps/{APP_NAME}").text
            assert re.search(r"planifie \(prochaine execution \d\d/\d\d \d\d:\d\d\)", page), "badge cron"
            before = run_count()
            print("cron_scheduled", state["next_run_label"], "runs", before)
            wait_for_runs(before + 1, timeout=90)
            wait_for_display(client, "scheduled")
            print("cron_fired", run_count())

            # 4. Arreter removes the schedule for good (pm2 stop alone would leave the cron armed).
            post_action(client, "stop")
            wait_for_job(latest_job_id("pm2-stop"))
            wait_for_display(client, "stopped")
            assert pm2_process() is None, "stopped cron process must be deleted from PM2"
            runs_at_stop = run_count()
            wait_past_next_minute()
            assert run_count() == runs_at_stop, (runs_at_stop, run_count())
            print("cron_stopped_stays_stopped", runs_at_stop)

            # 5. Demarrer brings the schedule back and runs the script right away.
            post_action(client, "start")
            wait_for_job(latest_job_id("pm2-start"))
            wait_for_display(client, "scheduled")
            wait_for_runs(runs_at_stop + 1)
            print("cron_started_again", run_count())

            # 6. A new commit whose first run exits with 3 fails the deploy and the previous version comes back.
            (repo / "main.py").write_text(SCRIPT_FAIL, encoding="utf-8")
            git(["commit", "-am", "failing script"], repo)
            job_id = deploy(client, csrf, expect="failed")
            job = asyncio.run(read_job(job_id))
            assert "code de sortie 3" in (job.error or "") + job_log(job), job_log(job)[-1500:]
            assert "version precedente restauree" in (job.error or "") + job_log(job)
            state = wait_for_display(client, "scheduled")
            assert "run-bad" in (settings.apps_dir / APP_NAME / "logs/stdout.log").read_text()
            assert (settings.apps_dir / APP_NAME / "current/main.py").read_text() == SCRIPT_OK
            assert pm2_process()["pm2_env"]["cron_restart"] == "* * * * *", "the previous schedule must be restored"
            print("failed_first_run_rolled_back", state["display_status"])

            # 7. A run still alive after the stability window passes the deploy, then fails later: "plante" + exit code.
            (repo / "main.py").write_text(SCRIPT_LATE_FAIL, encoding="utf-8")
            git(["commit", "-am", "late failure"], repo)
            write_mode(client, csrf, repo, "once", "")
            deploy(client, csrf)
            state = wait_for_display(client, "crashed", timeout=40, allow=("crashed",))
            page = client.get(f"/apps/{APP_NAME}").text
            assert ">plante</span>" in page and "code 4 (echec)" in page, "crashed once script"
            assert pm2_process()["pm2_env"]["restart_time"] == 0
            print("once_late_failure", state["display_status"])

            deleted = client.post(f"/apps/{APP_NAME}/delete", data={"csrf_token": csrf, "confirm_name": APP_NAME}, follow_redirects=False)
            assert deleted.status_code == 303, deleted.text
            wait_until(lambda: asyncio.run(app_missing()), 60, "suppression")
            assert pm2_process() is None
            print("deleted", APP_NAME)
    finally:
        pm2_cleanup()
    print("E2E RUN MODES OK")


def write_mode(client: TestClient, csrf: str, repo: Path, mode: str, cron: str) -> None:
    response = client.post(
        f"/apps/{APP_NAME}/settings",
        data={"csrf_token": csrf, "config_form": "1", "source_url": str(repo), "run_mode": mode, "cron": cron,
              "start_command": "python main.py", "install_command": "", "package_manager": "pip"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[-500:]


def wait_for_display(client: TestClient, wanted: str, timeout: float = 60, allow: tuple[str, ...] = ()) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = next(item for item in client.get("/api/v1/apps").json() if item["name"] == APP_NAME)
        if last["display_status"] == wanted or last["display_status"] in allow:
            return last
        if last["display_status"] == "crashed" and wanted != "crashed":
            raise AssertionError(f"App marked crashed while waiting for {wanted}: {last}")
        time.sleep(1.0)
    raise TimeoutError(f"display_status {wanted} not reached: {last}")


def deploy(client: TestClient, csrf: str, expect: str = "success") -> int:
    recap = client.get(f"/apps/{APP_NAME}/deploy")
    assert recap.status_code == 200, recap.text[-500:]
    response = client.post(
        f"/apps/{APP_NAME}/deploy",
        data={"csrf_token": csrf, "plan_token": hidden(recap.text, "plan_token"), "prepared_hash": hidden(recap.text, "prepared_hash")},
        follow_redirects=False,
    )
    assert response.status_code == 303 and response.headers["location"].startswith("/jobs/"), response.text[-500:]
    job_id = int(response.headers["location"].rstrip("/").split("/")[-1])
    wait_for_job(job_id, expect)
    return job_id


def wait_for_job(job_id: int | None, status: str = "success", timeout: float = 180) -> None:
    assert job_id is not None
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = asyncio.run(read_job(job_id))
        if job and job.status == status:
            return
        if job and job.status in {"success", "failed", "cancelled"}:
            raise AssertionError(f"Job {job_id} ended as {job.status} (wanted {status}): {job.error}\n{job_log(job)[-2500:]}")
        time.sleep(0.5)
    raise TimeoutError(f"Job {job_id} did not reach {status}")


def post_action(client: TestClient, action: str) -> None:
    csrf = extract_csrf(client.get(f"/apps/{APP_NAME}").text)
    response = client.post(f"/apps/{APP_NAME}/{action}", data={"csrf_token": csrf}, follow_redirects=False)
    assert response.status_code == 303, response.text[-400:]


def latest_job_id(kind: str) -> int | None:
    async def read():
        async with app.state.session_factory() as db:
            job = (await db.execute(select(Job).where(Job.kind == kind).order_by(desc(Job.id)).limit(1))).scalar_one_or_none()
            return job.id if job else None

    return asyncio.run(read())


async def read_job(job_id: int) -> Job | None:
    async with app.state.session_factory() as db:
        return await db.get(Job, job_id)


async def app_missing() -> bool:
    from nodock.models import App

    async with app.state.session_factory() as db:
        return (await db.execute(select(App).where(App.name == APP_NAME))).scalar_one_or_none() is None


def job_log(job: Job | None) -> str:
    if job is None or not job.log_path:
        return ""
    try:
        return Path(job.log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def pm2_process() -> dict | None:
    result = subprocess.run([PM2, "jlist"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
    start = result.stdout.find("[")
    rows = json.loads(result.stdout[start:] if start >= 0 else "[]")
    return next((row for row in rows if row.get("name") == PM2_NAME), None)


def run_count() -> int:
    log = settings.apps_dir / APP_NAME / "logs/stdout.log"
    return len([line for line in log.read_text().splitlines() if line.startswith("run-")]) if log.exists() else 0


def wait_for_runs(count: int, timeout: float = 30) -> None:
    wait_until(lambda: run_count() >= count, timeout, f"{count} lancements (vus: {run_count()})")


def wait_past_next_minute() -> None:
    delay = 65 - (time.time() % 60)
    print("waiting", round(delay), "s for a cron tick that must not happen")
    time.sleep(delay)


def wait_until(check, timeout: float, what: str) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return
        time.sleep(0.5)
    raise TimeoutError(f"Timeout: {what}")


def hidden(html: str, name: str) -> str:
    match = re.search(rf'name="{name}"[^>]*value="([^"]+)"', html) or re.search(rf'value="([^"]+)"[^>]*name="{name}"', html)
    if match is None:
        raise AssertionError(f"Champ cache {name} introuvable.")
    return match.group(1)


def extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    if match is None:
        raise AssertionError("CSRF token not found.")
    return match.group(1)


def git(args: list[str], cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def create_fixture_repo() -> Path:
    repo = E2E_HOME / "e2e-fixtures" / "script"
    repo.mkdir(parents=True)
    (repo / "requirements.txt").write_text("", encoding="utf-8")
    (repo / "main.py").write_text(SCRIPT_OK, encoding="utf-8")
    git(["init", "-b", "main"], repo)
    git(["config", "user.name", "Nodock E2E"], repo)
    git(["config", "user.email", "e2e@nodock.local"], repo)
    git(["add", "."], repo)
    git(["commit", "-m", "One-shot script"], repo)
    return repo


if __name__ == "__main__":
    main()
