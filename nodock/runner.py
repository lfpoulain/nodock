"""Run commands as the apps user, for NoDock (step 1 of the app isolation).

NoDock (user `nodock`) keeps the database and the secrets: session key, 2FA, GitHub key, shared
variables. Everything that executes code of an app runs as `nodock-apps` instead: the PM2 daemon
and its apps, and the commands NoDock starts for an app (install, build, migrations, `pip freeze`,
aqua, tool tests, pm2 itself). NoDock cannot switch user (no root, no sudo): it asks this small
service, which systemd runs as `nodock-apps`, over a Unix socket that only that group can open.

Protocol: one JSON line per connection, {"args": [...], "cwd": str|null, "env": {...}|null,
"mode": "stream"|"capture"}, then JSON lines back: {"out": "<base64>"} chunks (stream mode),
then {"exit": code} (stream) or {"exit": code, "stdout": "<b64>", "stderr": "<b64>"} (capture),
or {"error": "..."} when the command cannot start. When NoDock disconnects (timeout, shutdown) the
command's process group is stopped.

Run: python -m nodock.runner /run/nodock-runner/runner.sock (see scripts/install.sh).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import sys
import tempfile

MAX_REQUEST_BYTES = 4 * 1024 * 1024
OUTPUT_DRAIN_SECONDS = 2.0
CAPTURE_LIMIT = 4 * 1024 * 1024


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _command_env(requested: dict | None) -> dict[str, str]:
    """The requested environment, with the identity of this service (HOME, USER) forced."""
    env = {str(key): str(value) for key, value in (requested or {}).items()}
    for key in ("HOME", "USER", "LOGNAME"):
        if key in os.environ:
            env[key] = os.environ[key]
        else:
            env.pop(key, None)
    return env


async def _stop_group(process: asyncio.subprocess.Process) -> None:
    for sig, wait in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
        if process.returncode is not None:
            return
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(_wait_exit(process), timeout=wait)
        except TimeoutError:
            continue


async def _wait_exit(process: asyncio.subprocess.Process) -> int:
    # A daemon started by the command (PM2) can hold the pipes: poll the exit code instead.
    while process.returncode is None:
        await asyncio.sleep(0.05)
    return process.returncode


async def _send(writer: asyncio.StreamWriter, message: dict) -> None:
    writer.write(json.dumps(message).encode() + b"\n")
    await writer.drain()


async def _client_gone(reader: asyncio.StreamReader) -> None:
    """Completes when NoDock closes the connection (it never sends anything after the request)."""
    while await reader.read(1024):
        pass


async def _run_stream(request: dict, reader, writer) -> None:
    process = await asyncio.create_subprocess_exec(
        *request["args"], cwd=request.get("cwd"), env=_command_env(request.get("env")),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )

    async def pump() -> None:
        assert process.stdout is not None
        while chunk := await process.stdout.read(65536):
            await _send(writer, {"out": _b64(chunk)})

    pumping = asyncio.ensure_future(pump())
    exiting = asyncio.ensure_future(_wait_exit(process))
    gone = asyncio.ensure_future(_client_gone(reader))
    try:
        done, _ = await asyncio.wait({exiting, gone}, return_when=asyncio.FIRST_COMPLETED)
        if gone in done:
            await _stop_group(process)
            return
        await asyncio.wait({pumping}, timeout=OUTPUT_DRAIN_SECONDS)
        await _send(writer, {"exit": exiting.result()})
    finally:
        for task in (pumping, exiting, gone):
            task.cancel()
        await asyncio.gather(pumping, exiting, gone, return_exceptions=True)


async def _run_capture(request: dict, reader, writer) -> None:
    # Files, not pipes: `pm2 jlist` may start the PM2 daemon, which would keep a pipe open.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = await asyncio.create_subprocess_exec(
            *request["args"], cwd=request.get("cwd"), env=_command_env(request.get("env")),
            stdin=asyncio.subprocess.DEVNULL, stdout=stdout, stderr=stderr, start_new_session=True,
        )
        exiting = asyncio.ensure_future(_wait_exit(process))
        gone = asyncio.ensure_future(_client_gone(reader))
        try:
            done, _ = await asyncio.wait({exiting, gone}, return_when=asyncio.FIRST_COMPLETED)
            if gone in done:
                await _stop_group(process)
                return
            stdout.seek(0)
            stderr.seek(0)
            await _send(writer, {
                "exit": exiting.result(),
                "stdout": _b64(stdout.read(CAPTURE_LIMIT)),
                "stderr": _b64(stderr.read(CAPTURE_LIMIT)),
            })
        finally:
            for task in (exiting, gone):
                task.cancel()
            await asyncio.gather(exiting, gone, return_exceptions=True)


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        line = await reader.readline()
        try:
            request = json.loads(line[:MAX_REQUEST_BYTES])
            args = request["args"]
            if not isinstance(args, list) or not args or not all(isinstance(item, str) for item in args):
                raise ValueError
            if request.get("cwd") is not None and not isinstance(request["cwd"], str):
                raise ValueError
            if request.get("env") is not None and not isinstance(request["env"], dict):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            await _send(writer, {"error": "requete invalide"})
            return
        try:
            if request.get("mode") == "capture":
                await _run_capture(request, reader, writer)
            else:
                await _run_stream(request, reader, writer)
        except OSError as exc:
            await _send(writer, {"error": f"lancement impossible: {exc.strerror or exc}"})
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError):
            pass


async def serve(path: str) -> None:
    if os.path.exists(path):
        os.unlink(path)
    # Group nodock-apps (which NoDock belongs to) may connect; nobody else.
    previous = os.umask(0o007)
    try:
        server = await asyncio.start_unix_server(handle, path=path)
    finally:
        os.umask(previous)
    async with server:
        await server.serve_forever()


def main() -> None:
    if len(sys.argv) != 2:
        print("usage: python -m nodock.runner /run/nodock-runner/runner.sock", file=sys.stderr)
        raise SystemExit(2)
    asyncio.run(serve(sys.argv[1]))


if __name__ == "__main__":
    main()
