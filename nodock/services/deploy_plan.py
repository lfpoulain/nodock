"""Fetch and freeze the exact source and configuration approved for a deploy."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass, replace
from pathlib import Path

from nodock.config import Settings
from nodock.services.app_config import AppConfig, app_config_to_yaml, parse_app_config_text
from nodock.services.detection import detect_runtime, python_command_with_port
from nodock.services.file_io import atomic_write_text, run_file_operation
from nodock.services.deployed_state import valid_commit
from nodock.services import github_app
from nodock.services.git_remote import GIT_SAFE_ARGS, git_env, resolve_branch, validate_git_url
from nodock.services.jobs import run_command
from nodock.services.paths import app_root, deploy_plans_dir, ensure_inside, remove_inside

PLAN_MAX_AGE = 24 * 60 * 60
# Every recap view prepares a shallow clone: keep only the most recent unclaimed ones.
MAX_UNCLAIMED_PLANS = 3
TOKEN_RE = re.compile(r"^[a-f0-9]{32}$")
CLAIM_MARKER = "claimed"


@dataclass(frozen=True)
class DeployPlan:
    token: str
    directory: Path
    checkout: Path
    config: AppConfig
    env: dict[str, str]
    commit_hash: str
    fingerprint: str
    created_at: float
    # The prepared configuration as approved, with its "auto" choices (config holds resolved values).
    prepared_config: AppConfig | None = None


def configuration_fingerprint(config: AppConfig, env: dict[str, str], trigger: str, reset_data: bool) -> str:
    body = json.dumps(
        {"config": app_config_to_yaml(config), "env": env,
         "trigger": "manual-clean-data" if reset_data else trigger, "reset_data": reset_data},
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def resolve_plan_config(config: AppConfig, checkout: Path, branch: str) -> AppConfig:
    """Values decided at plan time; they go to the deployed state, never back to nodock.yml."""
    detected = detect_runtime(checkout, use_repo_config=False, runtime_type=config.runtime_type)
    runtime_type = config.runtime_type if config.runtime_type not in (None, "", "auto") else detected["runtime_type"] or "python"
    frozen = replace(
        config, source_branch=branch, runtime_type=runtime_type,
        package_manager=config.package_manager or detected["package_manager"],
    )
    if frozen.runtime_type == "python" and frozen.start_command:
        frozen = replace(frozen, start_command=python_command_with_port(checkout, frozen.start_command))
    return frozen


class DeployPlanService:
    def __init__(self, settings: Settings):
        self.settings = settings

    def plans_dir(self, app_name: str) -> Path:
        return deploy_plans_dir(self.settings, app_name)

    async def build(
        self, config: AppConfig, env: dict[str, str], *, trigger: str = "manual", reset_data: bool = False,
        log_path: Path | None = None,
    ) -> DeployPlan:
        source_url = validate_git_url(config.source_url or "")
        plans = self.plans_dir(config.name)
        plans.mkdir(parents=True, exist_ok=True, mode=0o700)
        legacy = app_root(self.settings, config.name) / ".nodock" / "deploy-plans"
        if legacy.is_dir():  # before NoDock 1.8, plans lived in the app folder
            await run_file_operation(remove_inside, legacy, legacy.parent)
        await run_file_operation(_prune_plans, plans, MAX_UNCLAIMED_PLANS - 1)
        token = secrets.token_hex(16)
        directory = plans / token
        directory.mkdir(mode=0o700)
        checkout = directory / "source"
        log_path = log_path or directory / "prepare.log"
        values = dict(env)
        fingerprint = configuration_fingerprint(config, values, trigger, reset_data)
        try:
            branch = await resolve_branch(source_url, config.source_branch)
            await run_command(args=["git", "init", "--quiet", "--", str(checkout)], log_path=log_path, timeout=30)
            await run_command(
                args=["git", "-C", str(checkout), "remote", "add", "--", "origin", source_url],
                log_path=log_path, timeout=30,
            )
            await run_command(
                args=[
                    "git", *GIT_SAFE_ARGS, "-C", str(checkout), "fetch", "--depth=1", "--no-tags", "--",
                    "origin", f"refs/heads/{branch}",
                ],
                log_path=log_path, env={**git_env(), **await github_app.git_auth_env(source_url)}, timeout=120,
            )
            commit = valid_commit((await run_command(
                args=["git", "-C", str(checkout), "rev-parse", "--verify", "FETCH_HEAD"],
                log_path=log_path, timeout=30, capture=True,
            )).strip())
            if not commit:
                raise ValueError("Commit Git cible invalide.")
            await run_command(
                args=["git", "-C", str(checkout), "checkout", "--detach", "--quiet", commit],
                log_path=log_path, timeout=30,
            )
            frozen = resolve_plan_config(config, checkout, branch)
            created_at = time.time()
            plan = DeployPlan(token, directory, checkout, frozen, values, commit, fingerprint, created_at, config)
            atomic_write_text(directory / "plan.json", json.dumps({
                "config": app_config_to_yaml(frozen), "env": values, "commit_hash": commit,
                "fingerprint": fingerprint, "created_at": created_at,
            }))
            return plan
        except BaseException:
            await run_file_operation(shutil.rmtree, directory, True)
            raise

    def load(
        self, config: AppConfig, env: dict[str, str], token: str, *, trigger: str, reset_data: bool,
    ) -> DeployPlan:
        if not TOKEN_RE.fullmatch(token):
            raise ValueError("Plan de deploy manquant ou invalide. Recharge le recapitulatif.")
        directory = self.plans_dir(config.name) / token
        try:
            data = json.loads((directory / "plan.json").read_text())
        except (OSError, ValueError) as exc:
            raise ValueError("Plan de deploy introuvable. Recharge le recapitulatif.") from exc
        expected = configuration_fingerprint(config, env, trigger, reset_data)
        if time.time() - data["created_at"] > PLAN_MAX_AGE or not hmac.compare_digest(data["fingerprint"], expected):
            raise ValueError("La configuration ou les variables ont change. Recharge le recapitulatif avant de deployer.")
        return DeployPlan(
            token, directory, directory / "source", parse_app_config_text(config.path, data["config"]),
            data["env"], data["commit_hash"], data["fingerprint"], data["created_at"],
            # The fingerprint proves the prepared configuration is still the approved one.
            config,
        )

    def claim(self, plan: DeployPlan) -> None:
        try:
            descriptor = os.open(plan.directory / CLAIM_MARKER, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
        except FileExistsError as exc:
            raise ValueError("Ce plan a deja ete utilise. Recharge le recapitulatif.") from exc
        except FileNotFoundError as exc:
            raise ValueError("Plan de deploy introuvable. Recharge le recapitulatif.") from exc

    async def discard(self, plan: DeployPlan) -> None:
        """Drop an unused plan; a claimed plan belongs to its deploy job."""
        if (plan.directory / CLAIM_MARKER).exists():
            return
        await self.remove(plan)

    async def remove(self, plan: DeployPlan) -> None:
        """Delete the plan directory whatever its state (end of job, or job cancelled before running)."""
        ensure_inside(plan.directory, self.plans_dir(plan.config.name))
        await run_file_operation(shutil.rmtree, plan.directory, True)

    async def verify(self, plan: DeployPlan, log_path: Path) -> None:
        ensure_inside(plan.checkout, plan.directory)
        actual = (await run_command(
            args=["git", "-C", str(plan.checkout), "rev-parse", "--verify", "HEAD"],
            log_path=log_path, timeout=30, capture=True,
        )).strip()
        if actual != plan.commit_hash:
            raise ValueError("Le checkout prepare ne correspond plus au commit valide.")


def _prune_plans(plans: Path, keep_unclaimed: int) -> None:
    """Delete expired plans and all but the `keep_unclaimed` most recent unclaimed ones."""
    cutoff = time.time() - PLAN_MAX_AGE
    unclaimed: list[tuple[float, Path]] = []
    for path in plans.iterdir():
        if not TOKEN_RE.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
            continue
        modified = path.stat().st_mtime
        if modified < cutoff:
            _remove_plan_dir(path, plans)
        elif not (path / CLAIM_MARKER).exists():
            unclaimed.append((modified, path))
    unclaimed.sort(reverse=True)
    for _, path in unclaimed[max(0, keep_unclaimed):]:
        _remove_plan_dir(path, plans)


def _remove_plan_dir(path: Path, plans: Path) -> None:
    ensure_inside(path, plans)
    shutil.rmtree(path, ignore_errors=True)
