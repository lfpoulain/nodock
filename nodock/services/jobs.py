from __future__ import annotations

import asyncio
import os
import re
import secrets
import signal
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nodock.config import Settings
from nodock.models import App, Deployment, Job

JobCallable = Callable[[int, Path], Awaitable[None]]
SkipCallable = Callable[[], Awaitable[None]]
LOCK_TIMEOUT_SECONDS = 600
# Host variables a tool command may inherit. NoDock's own settings and secrets (NODOCK_*, tokens) and interpreter overrides such as PYTHONPATH/PYTHONHOME never reach app tooling.
SAFE_HOST_ENV_KEYS = frozenset({"HOME", "LANG", "LANGUAGE", "LOGNAME", "PATH", "SHELL", "TMPDIR", "TZ", "USER"})
OUTPUT_DRAIN_SECONDS = 2.0
FINISHED_JOB_STATUSES = ("success", "failed", "cancelled")


class AppBusyError(RuntimeError):
    pass


SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)(\b[\w.-]*(?:password|passwd|pwd|token|secret|api[_-]?key|access[_-]?(?:key|token)|auth)[\w.-]*\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s&]+)"
)
URL_CREDENTIALS_RE = re.compile(r"(?i)(https?://)([^/@\s]+@)")
# GitHub tokens: installation (ghs_), personal (ghp_, github_pat_), OAuth (gho_, ghu_, ghr_).
GITHUB_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
# CSI (colors, cursor moves), OSC (titles, hyperlinks) and the remaining two-byte escapes.
ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
# A bare carriage return redraws the line (progress bars): keep only the final state.
CARRIAGE_RETURN_RE = re.compile(r"[^\n]*\r(?!\n)")


class JobRunner:
    def __init__(self, settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self._tasks: set[asyncio.Task[None]] = set()
        self._tasks_by_job: dict[int, asyncio.Task[None]] = {}
        self._app_locks: dict[int, asyncio.Lock] = {}
        # Called after every job that ran, whatever its outcome (e.g. rebuild the publication list).
        self.after_job: list[Callable[[], None]] = []

    async def mark_interrupted_jobs(self) -> None:
        from nodock.services.pm2 import PM2Error, aggregate_process_status, read_process_statuses

        async with self.session_factory() as db:
            result = await db.execute(select(Job).where(Job.status.in_(["queued", "running"])))
            for job in result.scalars():
                job.status = "failed"
                job.error = "Job interrompu par un redemarrage de Nodock."
                job.finished_at = datetime.now(tz=timezone.utc)
            deployments = (await db.execute(select(Deployment).where(Deployment.status.in_(["pending", "running"])))).scalars()
            for deployment in deployments:
                deployment.status = "failed"
                deployment.finished_at = datetime.now(tz=timezone.utc)
            apps = list((await db.execute(select(App).where(App.status.in_(["deploying", "deleting"])))).scalars())
            statuses = {}
            if any(app.pm2_name for app in apps):
                try:
                    statuses = await read_process_statuses(self.settings)
                except PM2Error:
                    pass
            for app in apps:
                state = aggregate_process_status(self.settings, app.pm2_name, statuses) if app.pm2_name else None
                app.status = state if state in {"running", "stopped", "crashed", "finished"} else "crashed"
            await db.commit()

    async def shutdown(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.mark_interrupted_jobs()

    async def enqueue(
        self,
        *,
        kind: str,
        title: str,
        related_app_id: int | None,
        work: JobCallable,
        on_skip: SkipCallable | None = None,
    ) -> Job:
        """Queue work; on_skip releases resources reserved for it when the work never starts."""
        log_path = self.settings.logs_dir / "jobs" / f"{datetime.now(tz=timezone.utc):%Y%m%d%H%M%S}-{kind}-{secrets.token_hex(4)}.log"
        async with self.session_factory() as db:
            job = Job(kind=kind, title=title, related_app_id=related_app_id, log_path=str(log_path))
            db.add(job)
            await db.commit()
            await db.refresh(job)
            job_id = job.id

        task = asyncio.create_task(self._run(job_id, related_app_id, log_path, work, on_skip))
        self._tasks.add(task)
        self._tasks_by_job[job_id] = task
        task.add_done_callback(lambda finished_task: self._forget_task(job_id, finished_task))
        return job

    def _forget_task(self, job_id: int, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if self._tasks_by_job.get(job_id) is task:
            self._tasks_by_job.pop(job_id, None)

    async def _run(
        self, job_id: int, related_app_id: int | None, log_path: Path, work: JobCallable,
        on_skip: SkipCallable | None = None,
    ) -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        lock = self._lock_for_app(related_app_id) if related_app_id is not None else None
        started = False
        try:
            if lock is not None:
                if lock.locked():
                    append_log(log_path, f"Attente du verrou de l'application (max {LOCK_TIMEOUT_SECONDS}s)...\n")
                try:
                    await asyncio.wait_for(lock.acquire(), timeout=LOCK_TIMEOUT_SECONDS)
                except TimeoutError:
                    append_log(log_path, f"\n[error] Verrou de l'application non libere apres {LOCK_TIMEOUT_SECONDS}s. Annulation du job.\n")
                    await self._update(job_id, status="failed", error="Timeout: verrou applicatif non libere.", finished_at=datetime.now(tz=timezone.utc))
                    return
            try:
                if not await self._claim_for_run(job_id):
                    append_log(log_path, "Job annule avant execution.\n")
                    return
                started = True
                try:
                    await self._execute(job_id, log_path, work)
                finally:
                    for hook in self.after_job:
                        try:
                            hook()
                        except Exception as exc:  # a hook must never change the job outcome
                            append_log(log_path, f"Action apres la tache impossible: {exc}\n")
            finally:
                if lock is not None:
                    lock.release()
        finally:
            if not started and on_skip is not None:
                try:
                    await on_skip()
                except Exception as exc:  # Cleanup must never hide the job outcome.
                    append_log(log_path, f"Nettoyage apres annulation impossible: {exc}\n")

    async def _execute(self, job_id: int, log_path: Path, work: JobCallable) -> None:
        try:
            await work(job_id, log_path)
        except asyncio.CancelledError:
            append_log(log_path, "\nJob interrompu pendant l'arret de NoDock.\n")
            await self._update(job_id, status="cancelled", error="Interrompu pendant l'arret de NoDock.", finished_at=datetime.now(tz=timezone.utc))
            raise
        except Exception as exc:
            error = redact_text(str(exc)) or type(exc).__name__
            append_log(log_path, f"\n[error] {error}\n")
            await self._update(
                job_id,
                status="failed",
                error=error,
                finished_at=datetime.now(tz=timezone.utc),
            )
            return
        await self._update(job_id, status="success", finished_at=datetime.now(tz=timezone.utc))

    async def _claim_for_run(self, job_id: int) -> bool:
        async with self.session_factory() as db:
            job = await db.get(Job, job_id)
            if job is None or job.status != "queued":
                return False
            job.status = "running"
            job.started_at = datetime.now(tz=timezone.utc)
            await db.commit()
            return True

    def _lock_for_app(self, app_id: int) -> asyncio.Lock:
        lock = self._app_locks.get(app_id)
        if lock is None:
            lock = asyncio.Lock()
            self._app_locks[app_id] = lock
        return lock

    @asynccontextmanager
    async def app_mutation(self, app_id: int, *, allow_queued: bool = False):
        lock = self._lock_for_app(app_id)
        if lock.locked():
            raise AppBusyError("Une operation est en cours sur cette application. Reessaie apres sa fin.")
        await lock.acquire()
        try:
            async with self.session_factory() as db:
                statuses = ["running"] if allow_queued else ["queued", "running"]
                busy = (await db.execute(
                    select(Job.id).where(Job.related_app_id == app_id, Job.status.in_(statuses)).limit(1)
                )).scalar_one_or_none()
                if busy is not None:
                    raise AppBusyError("Une operation est en attente sur cette application. Reessaie apres sa fin.")
            yield
        finally:
            lock.release()

    async def _update(self, job_id: int, **values: object) -> None:
        async with self.session_factory() as db:
            job = await db.get(Job, job_id)
            if job is None:
                return
            for key, value in values.items():
                setattr(job, key, value)
            await db.commit()

    async def cancel_queued_for_app(self, app_id: int) -> int:
        async with self.session_factory() as db:
            result = await db.execute(
                select(Job).where(
                    Job.related_app_id == app_id,
                    Job.status == "queued",
                )
            )
            jobs = list(result.scalars())
            job_ids = [job.id for job in jobs]
            for job in jobs:
                job.status = "cancelled"
                job.error = "Annule par une nouvelle action prioritaire."
                job.finished_at = datetime.now(tz=timezone.utc)
            await db.commit()
        for job_id in job_ids:
            task = self._tasks_by_job.get(job_id)
            if task is not None and not task.done():
                task.cancel()
        return len(jobs)

    async def cleanup_old_jobs(self, days: int = 7) -> int:
        from datetime import timedelta

        cutoff = datetime.now(tz=timezone.utc) - timedelta(days=days)
        async with self.session_factory() as db:
            result = await db.execute(
                select(Job).where(
                    Job.created_at < cutoff,
                    Job.status.in_(FINISHED_JOB_STATUSES),
                )
            )
            return await self._delete_jobs(db, list(result.scalars()))

    async def cleanup_finished_jobs(self) -> int:
        async with self.session_factory() as db:
            result = await db.execute(select(Job).where(Job.status.in_(FINISHED_JOB_STATUSES)))
            return await self._delete_jobs(db, list(result.scalars()))

    async def _delete_jobs(self, db: AsyncSession, jobs: list[Job]) -> int:
        deleted = 0
        for job in jobs:
            if job.log_path:
                try:
                    Path(job.log_path).unlink(missing_ok=True)
                except OSError:
                    pass
            await db.delete(job)
            deleted += 1
        await db.commit()
        return deleted


def append_log(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        handle.write(redact_text(clean_terminal_output(text)))


def clean_terminal_output(text: str) -> str:
    """Drop colors and redrawn progress lines so job logs stay readable as plain text."""
    return CARRIAGE_RETURN_RE.sub("", ANSI_ESCAPE_RE.sub("", text)).replace("\r\n", "\n")


def redact_text(text: str) -> str:
    text = GITHUB_TOKEN_RE.sub("<redacted>", text)
    text = URL_CREDENTIALS_RE.sub(r"\1<redacted>@", text)
    return SECRET_ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}<redacted>", text)


def host_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key in SAFE_HOST_ENV_KEYS or key.startswith("LC_")}


async def run_command(
    *,
    args: list[str],
    log_path: Path,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 1800,
    capture: bool = False,
) -> str:
    redacted_command = " ".join(redact_text(arg) for arg in args)
    append_log(log_path, f"$ {redacted_command}\n")
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(cwd) if cwd else None,
            env=env,
            # Nothing may wait for an interactive answer (npx prompts, credential helpers).
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        raise RuntimeError(f"Commande introuvable ou inexecutable: {redacted_command}") from exc
    captured: list[bytes] = []

    async def consume() -> None:
        assert process.stdout is not None
        buffer = b""
        dropping_line = False
        captured_size = 0
        while chunk := await process.stdout.read(8192):
            if capture:
                captured_size += len(chunk)
                if captured_size > 1_000_000:
                    raise RuntimeError("Sortie de commande trop volumineuse pour la capture.")
                captured.append(chunk)
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if not dropping_line:
                    append_log(log_path, line.decode("utf-8", errors="replace") + "\n")
                dropping_line = False
            if len(buffer) > 1_000_000:
                if not dropping_line:
                    append_log(log_path, "[ligne de log superieure a 1 Mo ignoree]\n")
                dropping_line = True
                buffer = b""
        if buffer and not dropping_line:
            append_log(log_path, buffer.decode("utf-8", errors="replace"))

    async def supervise() -> int:
        # A daemon started by the command (PM2 God daemon, a backgrounded server...) can keep
        # the output pipe open forever: the exit of the command decides, not the pipe EOF.
        reader = asyncio.ensure_future(consume())
        waiter = asyncio.ensure_future(_wait_exit(process))
        try:
            done, _ = await asyncio.wait({reader, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if reader in done:
                reader.result()
                return await waiter
            done, _ = await asyncio.wait({reader}, timeout=OUTPUT_DRAIN_SECONDS)
            if reader in done:
                reader.result()
            else:
                append_log(log_path, "[sortie detachee: un process d'arriere-plan garde la sortie ouverte]\n")
                transport = getattr(process, "_transport", None)
                if transport is not None:
                    transport.close()
            return waiter.result()
        finally:
            for task in (reader, waiter):
                task.cancel()
            await asyncio.gather(reader, waiter, return_exceptions=True)

    try:
        return_code = await asyncio.wait_for(supervise(), timeout=timeout)
    except TimeoutError:
        await _kill_process_group(process)
        # A bare TimeoutError has an empty message: the job would fail without any explanation.
        raise RuntimeError(f"Commande expiree apres {timeout:g}s: {redacted_command}") from None
    except BaseException:
        await _kill_process_group(process)
        raise
    if return_code != 0:
        raise RuntimeError(f"Commande terminee avec le code {return_code}: {redacted_command}")
    return b"".join(captured).decode("utf-8", errors="replace")


async def capture_command(
    args: list[str], *, env: dict[str, str] | None = None, timeout: float = 15.0,
) -> tuple[int, str, str]:
    """Run a short command and return (exit code, stdout, stderr).

    Output goes to temporary files, not pipes: a daemon started by the command (`pm2 jlist`
    spawning the PM2 daemon after a reboot) can keep a pipe open forever, never a file read.
    Raises OSError when the command cannot start and TimeoutError after `timeout`.
    """
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = await asyncio.create_subprocess_exec(
            *args, stdout=stdout, stderr=stderr, stdin=asyncio.subprocess.DEVNULL, env=env, start_new_session=True,
        )
        try:
            code = await asyncio.wait_for(_wait_exit(process), timeout=timeout)
        except TimeoutError:
            await _kill_process_group(process)
            raise
        stdout.seek(0)
        stderr.seek(0)
        return code, stdout.read().decode("utf-8", errors="replace"), stderr.read().decode("utf-8", errors="replace")


async def _wait_exit(process: asyncio.subprocess.Process) -> int:
    # Process.wait() can also wait for the pipes to close, which a detached daemon may hold
    # forever: poll the exit code instead.
    while process.returncode is None:
        await asyncio.sleep(0.05)
    return process.returncode


async def _kill_process_group(process: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(_wait_exit(process), timeout=2)
    except TimeoutError:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    await _wait_exit(process)
