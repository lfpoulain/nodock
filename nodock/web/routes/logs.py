from __future__ import annotations
from pathlib import Path
from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from nodock.config import Settings
from nodock.models import App
from nodock.security import (
    require_login,
)
from nodock.services.file_io import run_file_operation
from nodock.services.jobs import redact_text
from nodock.services.logs import app_log_path, combined_app_logs, safe_tail, tail_text
from nodock.services.paths import app_root
from nodock.services.pm2 import (
    PM2Error,
    nodock_pm2_process_name,
    read_process_log_paths,
)

from nodock.web.context import WebContext, get_db

SYSTEM_LOG_STREAMS = {"combined", "stdout", "stderr"}
SYSTEM_LOG_MAX_BYTES = 80_000
# Files appended by the systemd unit written by scripts/install.sh.
NODOCK_LOG_FILES = {"stdout": "nodock.out.log", "stderr": "nodock.err.log"}


class LogRoutes(WebContext):
    async def app_logs_page(
        self,
        request: Request,
        name: str,
        stream: str = "",
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ):
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        settings = request.app.state.settings
        await self.sync_pm2_apps(settings, db, [app_row])
        state = await self.app_state(request, db, app_row)
        # A crashed or restarting app opens on its errors; otherwise both streams are shown.
        stream = stream or ("stderr" if state["display_status"] in {"crashed", "starting"} else "combined")
        root = app_root(settings, app_row.name)
        log_text = await run_file_operation(self._read_app_log_text, root, stream)
        return self.templates.TemplateResponse(
            request,
            "app_logs.html",
            self.page_context(request, app=app_row, state=state, stream=stream, log_text=log_text),
        )

    async def app_logs_raw(
        self,
        request: Request,
        name: str,
        stream: str = "combined",
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ) -> str:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        root = app_root(request.app.state.settings, app_row.name)
        return self._read_app_log_text(root, stream) or "Aucun log pour le moment."

    def _read_app_log_text(self, root: Path, stream: str) -> str:
        if stream == "combined":
            return combined_app_logs(root)
        try:
            return safe_tail(app_log_path(root, stream), root)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _system_log_stream(self, stream: str) -> str:
        clean = (stream or "combined").strip().lower()
        if clean not in SYSTEM_LOG_STREAMS:
            raise ValueError("Stream log invalide.")
        return clean

    async def _nodock_log_paths(self, action_settings: Settings) -> tuple[dict[str, Path], str]:
        """Log files of the NoDock server: PM2 ones when NoDock runs under PM2, else the
        files the systemd unit appends to (scripts/install.sh)."""
        process_name = nodock_pm2_process_name()
        if process_name:
            log_paths = await read_process_log_paths(action_settings, process_name)
            if not log_paths:
                raise PM2Error(f"Aucun chemin de log PM2 pour {process_name}.")
            return log_paths, f"PM2 {process_name}"
        log_paths = {stream: action_settings.logs_dir / name for stream, name in NODOCK_LOG_FILES.items()}
        if not any(path.exists() for path in log_paths.values()):
            raise ValueError(
                f"Aucun fichier de log NoDock dans {action_settings.logs_dir}. Relance scripts/install.sh "
                "pour que le service y ecrive ses logs, ou consulte journalctl -u nodock."
            )
        return log_paths, str(action_settings.logs_dir)

    async def _read_nodock_process_logs(
        self, action_settings: Settings, stream: str
    ) -> tuple[str, dict[str, Path], str]:
        clean_stream = self._system_log_stream(stream)
        log_paths, source = await self._nodock_log_paths(action_settings)

        if clean_stream == "combined":
            stdout = tail_text(log_paths["stdout"], max_bytes=SYSTEM_LOG_MAX_BYTES) if "stdout" in log_paths else ""
            stderr = tail_text(log_paths["stderr"], max_bytes=SYSTEM_LOG_MAX_BYTES) if "stderr" in log_paths else ""
            parts: list[str] = []
            if stdout:
                parts.append(self._system_log_block("stdout", "sortie standard NoDock", stdout))
            if stderr:
                parts.append(self._system_log_block("stderr", "erreurs NoDock", stderr))
            return "\n\n".join(parts), log_paths, source

        if clean_stream not in log_paths:
            return "", log_paths, source
        return tail_text(log_paths[clean_stream], max_bytes=SYSTEM_LOG_MAX_BYTES), log_paths, source

    def _system_log_block(self, stream: str, label: str, text: str) -> str:
        return f"===== {stream} | {label} | ancien en haut, recent en bas =====\n{text}"

    async def system_logs_page(
        self,
        request: Request,
        stream: str = "combined",
        _: object = Depends(require_login),
    ):
        log_text = ""
        log_paths: dict[str, Path] = {}
        log_error = ""
        process_name = nodock_pm2_process_name() or "nodock"
        try:
            clean_stream = self._system_log_stream(stream)
            log_text, log_paths, process_name = await self._read_nodock_process_logs(
                request.app.state.settings, clean_stream
            )
        except (PM2Error, ValueError) as exc:
            clean_stream = "combined"
            log_error = redact_text(str(exc))
        return self.templates.TemplateResponse(
            request,
            "system_logs.html",
            self.page_context(
                request,
                stream=clean_stream,
                log_text=log_text,
                log_error=log_error,
                process_name=process_name,
            ),
        )

    async def system_logs_raw(
        self,
        request: Request,
        stream: str = "combined",
        _: object = Depends(require_login),
    ) -> str:
        try:
            log_text, _, _ = await self._read_nodock_process_logs(request.app.state.settings, stream)
        except (PM2Error, ValueError) as exc:
            raise HTTPException(status_code=400, detail=redact_text(str(exc))) from exc
        return log_text or "Aucun log NoDock pour le moment."


ROUTES = (
    ('/apps/{name}/logs', 'app_logs_page', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/apps/{name}/logs/raw', 'app_logs_raw', {'methods': ['GET'], 'response_class': PlainTextResponse}),
    ('/settings/logs', 'system_logs_page', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/settings/logs/raw', 'system_logs_raw', {'methods': ['GET'], 'response_class': PlainTextResponse}),
)
