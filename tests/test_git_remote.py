from __future__ import annotations

import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nodock.services import git_remote
from nodock.services.git_remote import (
    GitRemoteError,
    _remote_raw_candidates,
    inspect_git_branches,
    inspect_remote_repo,
    read_remote_text_file,
    resolve_branch,
    validate_branch,
    validate_git_url,
)


class GitRemoteCandidateTests(unittest.TestCase):
    def test_gitea_raw_candidates_include_nodock_yml(self) -> None:
        candidates = _remote_raw_candidates("https://gitea.example.com/team/app.git", "main", "nodock.yml")

        self.assertIn(
            ("nodock.yml", "https://gitea.example.com/team/app/raw/branch/main/nodock.yml"),
            candidates,
        )

    def test_github_raw_candidates_use_raw_host(self) -> None:
        candidates = _remote_raw_candidates("https://github.com/acme/demo.git", "main", "nodock.yml")

        self.assertIn(
            ("nodock.yml", "https://raw.githubusercontent.com/acme/demo/main/nodock.yml"),
            candidates,
        )

    def test_ssh_urls_have_no_raw_candidates(self) -> None:
        self.assertEqual(_remote_raw_candidates("git@github.com:acme/demo.git", "main", "nodock.yml"), [])


class GitInputValidationTests(unittest.TestCase):
    def test_accepts_supported_git_urls(self) -> None:
        for url in (
            "https://github.com/acme/demo.git",
            "http://git.local/acme/demo",
            "ssh://git@host/acme/demo.git",
            "git://host/acme/demo.git",
            "git@github.com:acme/demo.git",
            "/srv/git/demo.git",
        ):
            self.assertEqual(validate_git_url(f"  {url} "), url)

    def test_rejects_option_like_and_unsupported_git_urls(self) -> None:
        for url in (
            "",
            "--upload-pack=touch /tmp/pwn",
            "-oProxyCommand=evil",
            "ext::sh -c touch% /tmp/pwn",
            "file:///etc",
            "ftp://host/repo.git",
            "https://host/repo with space.git",
            "https://host/repo\n.git",
            "git@-oProxyCommand:repo",
            "relative/path.git",
            "https://-evil/repo.git",
        ):
            with self.assertRaises(GitRemoteError, msg=url):
                validate_git_url(url)

    def test_branch_validation_rejects_options_and_bad_refs(self) -> None:
        def check(value: str | None) -> str:
            return asyncio.run(validate_branch(value))

        for good in ("main", "feature/x-1", "release_1.2"):
            self.assertEqual(check(good), good)
        for auto in ("", "auto", "HEAD", None):
            self.assertEqual(check(auto), "")
        for bad in ("--exec=touch /tmp/pwn", "-x", "a..b", "a b", "a~1", "x.lock", "/main", "main/", "@{-1}", "a\nb"):
            with self.assertRaises(GitRemoteError, msg=bad):
                check(bad)

    def test_git_calls_reject_option_like_input_before_running_git(self) -> None:
        with patch.object(git_remote, "_run_git", side_effect=AssertionError("git must not run")):
            with self.assertRaises(GitRemoteError):
                asyncio.run(inspect_git_branches("--upload-pack=touch /tmp/pwn"))
            with self.assertRaises(GitRemoteError):
                asyncio.run(resolve_branch("https://host/acme/demo.git", "--exec=touch /tmp/pwn"))
            with self.assertRaises(FileNotFoundError):
                asyncio.run(read_remote_text_file("https://host/acme/demo.git", "--exec=x", "nodock.yml"))

    def test_git_commands_use_double_dash_and_safe_protocols(self) -> None:
        calls: list[list[str]] = []

        calls_auth: list[str | None] = []

        async def fake_run(args, *, timeout, message, auth_url=None):
            calls.append(list(args))
            calls_auth.append(auth_url)
            return 0, b"ref: refs/heads/main\tHEAD\nabc\trefs/heads/main\n", b""

        with patch.object(git_remote, "_run_git", side_effect=fake_run):
            asyncio.run(inspect_git_branches("https://host/acme/demo.git"))
        self.assertEqual(calls[0][:4], ["ls-remote", "--symref", "--", "https://host/acme/demo.git"])
        self.assertEqual(calls_auth[0], "https://host/acme/demo.git")  # GitHub credentials apply per remote
        self.assertEqual(git_remote.GIT_SAFE_ARGS, ("-c", "protocol.ext.allow=never"))
        self.assertEqual(git_remote.git_env()["GIT_TERMINAL_PROMPT"], "0")


class RemoteProbeTests(unittest.TestCase):
    def test_private_or_ssh_repositories_get_an_explicit_message(self) -> None:
        async def probe():
            git_remote._probe_cache.clear()
            return await inspect_remote_repo("git@github.com:acme/private.git", "main", ("package.json",))

        repo = asyncio.run(probe())

        self.assertFalse(repo.readable)
        self.assertEqual(repo.message, git_remote.UNREADABLE_MESSAGE)
        self.assertIn("Lecture distante impossible (depot prive ou SSH)", repo.message)

    def test_local_repository_is_probed_through_git_archive_and_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            repo_dir.mkdir()
            (repo_dir / "main.py").write_text("print('hi')\n", encoding="utf-8")
            identity = ["-c", "user.name=t", "-c", "user.email=t@example.test"]
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo_dir)], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
            subprocess.run(["git", *identity, "-C", str(repo_dir), "commit", "-q", "-m", "init"], check=True)

            async def probe():
                git_remote._probe_cache.clear()
                first = await inspect_remote_repo(str(repo_dir), "", ("main.py", "package.json"))
                second = await inspect_remote_repo(str(repo_dir), "", ("main.py", "package.json"))
                return first, second

            first, second = asyncio.run(probe())

        self.assertEqual(first.source_branch, "main")
        self.assertEqual(list(first.files), ["main.py"])
        self.assertTrue(first.readable)
        self.assertIs(first, second)


if __name__ == "__main__":
    unittest.main()
