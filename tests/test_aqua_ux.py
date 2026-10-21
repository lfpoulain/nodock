"""Outils (aqua) UX: tool rows and states, latest-tag pinning, recap diff, code suggestions and the Tester endpoint.

Nothing here reaches the network: GitHub and the aqua registry are mocked.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from nodock.config import get_settings
from nodock.services import aqua_catalog
from nodock.services.app_config import read_app_config, write_app_config
from nodock.services.aqua_catalog import PackageInfo, ReleaseTags, parse_package_info, recent_tags
from nodock.services.tool_config import SystemTool, ToolPackage, parse_tool_packages
from nodock.services.tool_suggestions import commands_in_text, scan_commands, suggest_tools
from nodock.services.tool_view import (
    aqua_candidates,
    diff_tool_packages,
    installed_version,
    system_tool_rows,
    tool_changes_view,
    tool_rows,
    unknown_package_messages,
)
from nodock.web.routes import tools as tools_routes
from tests import test_ui_deploy, test_ui_edit
from tests.test_ui_edit import plain

YQ_REGISTRY = """
packages:
  - type: github_release
    repo_owner: mikefarah
    repo_name: yq
    description: yq is a portable   command-line YAML processor
"""
FFMPEG_REGISTRY = """
packages:
  - type: github_release
    repo_owner: Tyrrrz
    repo_name: FFmpegBin
    description: Pre-built FFmpeg binaries for every platform
    files:
      - name: ffmpeg
      - name: ffprobe
"""


def pkgs(names: str) -> tuple[ToolPackage, ...]:
    return parse_tool_packages(names.split())


def install(root: Path, package: str, version: str) -> None:
    """Lay out what `aqua i` leaves for a GitHub release package."""
    (root / "aqua" / "root" / "pkgs" / "github_release" / "github.com" / package / version).mkdir(parents=True)


class RegistryDetailsTests(unittest.TestCase):
    def test_description_and_commands_come_from_the_registry_file(self):
        info = parse_package_info("Tyrrrz/FFmpegBin", FFMPEG_REGISTRY)
        self.assertEqual(info.commands, ("ffmpeg", "ffprobe"))
        self.assertEqual(info.repo, "Tyrrrz/FFmpegBin")
        self.assertEqual(info.description, "Pre-built FFmpeg binaries for every platform")

    def test_commands_default_to_the_repository_name_and_text_is_squeezed(self):
        info = parse_package_info("mikefarah/yq", YQ_REGISTRY)
        self.assertEqual(info.commands, ("yq",))
        self.assertEqual(info.description, "yq is a portable command-line YAML processor")

    def test_unusable_file_still_gives_a_command(self):
        info = parse_package_info("NetApp/trident/tridentctl", "packages: [")
        self.assertEqual((info.repo, info.commands, info.description), ("NetApp/trident", ("trident",), ""))


class ToolRowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_states_against_what_is_deployed(self):
        deployed = pkgs("mikefarah/yq@v4.44.0 FiloSottile/age@v1.1.1 getsops/sops@v3.9.0 cli/cli@v2.0.0")
        prepared = pkgs("mikefarah/yq@v4.45.1 FiloSottile/age@v1.1.1 jqlang/jq@jq-1.7.1 cli/cli@v2.0.0")
        install(self.root, "FiloSottile/age", "v1.1.1")
        infos = {"mikefarah/yq": PackageInfo("mikefarah/yq", "A YAML tool", ("yq",), "mikefarah/yq")}
        rows = {row["name"]: row for row in tool_rows(self.root, prepared, deployed, infos)}

        self.assertEqual((rows["FiloSottile/age"]["state"], rows["FiloSottile/age"]["label"]), ("installed", "installe v1.1.1"))
        self.assertTrue(rows["FiloSottile/age"]["can_test"])
        yq = rows["mikefarah/yq"]
        self.assertEqual((yq["state"], yq["label"], yq["detail"]), ("next", "au prochain deploy", "v4.44.0 -> v4.45.1"))
        self.assertEqual((yq["description"], yq["commands"], yq["version"], yq["has_info"]), ("A YAML tool", ["yq"], "v4.45.1", True))
        self.assertEqual((rows["jqlang/jq"]["state"], rows["jqlang/jq"]["detail"]), ("next", "ajoute"))
        self.assertEqual(rows["jqlang/jq"]["commands"], ["jq"])  # no registry details: the repository name
        self.assertFalse(rows["jqlang/jq"]["has_info"])
        self.assertEqual((rows["getsops/sops"]["state"], rows["getsops/sops"]["label"]), ("removed", "sera retire"))
        self.assertFalse(rows["getsops/sops"]["can_test"])
        # Deployed with the same version but nothing on disk: it is not "installe".
        self.assertEqual(rows["cli/cli"]["state"], "missing")
        self.assertFalse(rows["cli/cli"]["can_test"])
        self.assertEqual([row["name"] for row in tool_rows(self.root, prepared, deployed)][-1], "getsops/sops")

    def test_before_a_first_deploy_everything_is_for_the_next_deploy(self):
        rows = tool_rows(self.root, pkgs("mikefarah/yq@v4.45.1"), None)
        self.assertEqual([(row["state"], row["label"]) for row in rows], [("next", "au prochain deploy")])

    def test_installed_version_looks_under_the_app_aqua_dir(self):
        install(self.root, "mikefarah/yq", "v4.45.1")
        self.assertEqual(installed_version(self.root, ToolPackage("mikefarah/yq", "v4.45.1")), "v4.45.1")
        self.assertIsNone(installed_version(self.root, ToolPackage("mikefarah/yq", "v4.40.0")))
        self.assertEqual(installed_version(self.root, ToolPackage("mikefarah/yq")), "v4.45.1")  # unpinned: whatever is there
        self.assertIsNone(installed_version(self.root, ToolPackage("other/tool", "v1")))

    def test_unpinned_package_is_flagged_without_a_version(self):
        row = tool_rows(self.root, (ToolPackage("mikefarah/yq"),), None)[0]
        self.assertEqual((row["version"], row["pinned"]), ("", False))


class SystemToolTests(unittest.TestCase):
    def test_replacement_offered_when_an_aqua_package_has_the_same_name(self):
        tools = (SystemTool("jq", command="jq"), SystemTool("mytool", path="/opt/mytool"))
        rows = system_tool_rows(tools, (), ("jqlang/jq", "mikefarah/yq"))
        self.assertEqual((rows[0]["aqua_package"], rows[0]["aqua_present"]), ("jqlang/jq", False))
        self.assertEqual(rows[1]["aqua_package"], "")
        self.assertEqual(rows[1]["target"], "/opt/mytool")

    def test_already_added_package_is_recognised(self):
        rows = system_tool_rows((SystemTool("jq", command="jq"),), pkgs("jqlang/jq@jq-1.7.1"))
        self.assertEqual((rows[0]["aqua_package"], rows[0]["aqua_present"]), ("jqlang/jq", True))

    def test_candidates_use_the_mapping_then_the_registry_repo_name(self):
        self.assertEqual(aqua_candidates("rg"), ["BurntSushi/ripgrep"])
        self.assertEqual(aqua_candidates("yt-dlp", ("mikefarah/yq",)), [])  # not in the registry that is known
        self.assertEqual(aqua_candidates("hugo", ("gohugoio/hugo", "x/other")), ["gohugoio/hugo"])


class LatestTagTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        aqua_catalog.reset_caches()
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.tmp.name))

    def tearDown(self):
        aqua_catalog.reset_caches()
        self.tmp.cleanup()

    @staticmethod
    def releases(*items: dict) -> bytes:
        return json.dumps(list(items)).encode()

    async def test_latest_release_skips_drafts_and_prereleases_and_uses_the_token_header(self):
        payload = self.releases(
            {"tag_name": "v2.0.0-rc1", "prerelease": True},
            {"tag_name": "v1.9.0", "draft": True},
            {"tag_name": "v1.8.0"},
            {"tag_name": "v1.7.0"},
        )
        with (
            patch.object(aqua_catalog, "read_url", return_value=payload) as read,
            patch.dict(os.environ, {"NODOCK_GITHUB_TOKEN": "secret-token"}),
        ):
            result = await recent_tags(self.settings, "mikefarah/yq")
            again = await recent_tags(self.settings, "mikefarah/yq")
        self.assertEqual((result.latest, result.tags), ("v1.8.0", ("v1.8.0", "v1.7.0")))
        self.assertEqual(again.tags, result.tags)
        read.assert_called_once()  # the second answer comes from the cache
        self.assertIn("/repos/mikefarah/yq/releases", read.call_args.args[0])
        self.assertEqual(read.call_args.kwargs["headers"]["Authorization"], "Bearer secret-token")

    async def test_monorepo_name_uses_its_repository_and_registry_prefix(self):
        aqua_catalog._store_info(self.settings, PackageInfo("jqlang/jq", "JSON", ("jq",), "jqlang/jq", "jq-"))
        payload = self.releases({"tag_name": "jq-1.7.1"}, {"tag_name": "other-2.0"}, {"tag_name": "jq-1.7"})
        with patch.object(aqua_catalog, "read_url", return_value=payload):
            result = await recent_tags(self.settings, "jqlang/jq")
        self.assertEqual(result.tags, ("jq-1.7.1", "jq-1.7"))
        with patch.object(aqua_catalog, "read_url", return_value=payload) as read:
            await recent_tags(self.settings, "NetApp/trident/tridentctl")
        self.assertIn("/repos/NetApp/trident/releases", read.call_args.args[0])

    async def test_git_tags_are_the_fallback_for_a_repository_without_releases(self):
        answers = [b"[]", json.dumps([{"name": "v0.3.0"}, {"name": "v0.2.0"}]).encode()]
        with patch.object(aqua_catalog, "read_url", side_effect=answers) as read:
            result = await recent_tags(self.settings, "owner/tool")
        self.assertEqual(result.latest, "v0.3.0")
        self.assertIn("/repos/owner/tool/tags", read.call_args.args[0])

    async def test_unreachable_github_gives_a_message_and_no_tag(self):
        with patch.object(aqua_catalog, "read_url", side_effect=urllib.error.URLError("offline")):
            result = await recent_tags(self.settings, "owner/tool")
        self.assertEqual(result.tags, ())
        self.assertIn("injoignable", result.error)

    async def test_oversized_answer_is_a_readable_failure(self):
        with patch.object(aqua_catalog, "read_url", side_effect=RuntimeError("Reponse trop volumineuse: https://x")):
            result = await recent_tags(self.settings, "owner/tool")
        self.assertEqual((result.tags, result.error), ((), "Reponse GitHub trop volumineuse."))

    async def test_rate_limit_message_points_to_the_token(self):
        error = urllib.error.HTTPError("https://api.github.com", 403, "rate limit", {}, io.BytesIO(b""))
        self.addCleanup(error.close)
        with patch.object(aqua_catalog, "read_url", side_effect=error):
            result = await recent_tags(self.settings, "owner/tool")
        self.assertIn("NODOCK_GITHUB_TOKEN", result.error)

    async def test_last_known_tags_survive_an_outage(self):
        with patch.object(aqua_catalog, "read_url", return_value=self.releases({"tag_name": "v1.0.0"})):
            await recent_tags(self.settings, "owner/tool")
        aqua_catalog._tags_cache["owner/tool"] = (0.0, ("v1.0.0",))  # expired
        with patch.object(aqua_catalog, "read_url", side_effect=OSError("offline")):
            result = await recent_tags(self.settings, "owner/tool")
        self.assertEqual((result.tags, result.stale), (("v1.0.0",), True))
        self.assertTrue(result.error)

    async def test_invalid_names_never_reach_the_network(self):
        with patch.object(aqua_catalog, "read_url") as read:
            result = await recent_tags(self.settings, "../etc/passwd")
        read.assert_not_called()
        self.assertEqual(result.tags, ())


class RecapDiffTests(unittest.TestCase):
    def test_added_removed_and_changed(self):
        deployed = pkgs("mikefarah/yq@v4.44.0 FiloSottile/age@v1.1.1 getsops/sops@v3.9.0")
        prepared = pkgs("mikefarah/yq@v4.45.1 FiloSottile/age@v1.1.1 jqlang/jq@jq-1.7.1")
        changes = diff_tool_packages(prepared, deployed)
        self.assertEqual([p.name for p in changes.added], ["jqlang/jq"])
        self.assertEqual([p.name for p in changes.removed], ["getsops/sops"])
        self.assertEqual([(old.version, new.version) for old, new in changes.changed], [("v4.44.0", "v4.45.1")])
        self.assertEqual(
            tool_changes_view(prepared, deployed),
            [
                {"name": "jqlang/jq", "state": "added", "before": "", "after": "jq-1.7.1"},
                {"name": "mikefarah/yq", "state": "changed", "before": "v4.44.0", "after": "v4.45.1"},
                {"name": "getsops/sops", "state": "removed", "before": "v3.9.0", "after": ""},
            ],
        )

    def test_nothing_changed_and_first_deploy(self):
        same = pkgs("mikefarah/yq@v4.45.1")
        self.assertFalse(diff_tool_packages(same, same))
        self.assertEqual(tool_changes_view(same, same), [])
        self.assertEqual([row["state"] for row in tool_changes_view(same, None)], ["added"])

    def test_unpinned_version_is_shown_as_such(self):
        rows = tool_changes_view((ToolPackage("mikefarah/yq", "v1"),), (ToolPackage("mikefarah/yq"),))
        self.assertEqual((rows[0]["before"], rows[0]["after"]), ("non figee", "v1"))

    def test_registry_warnings_only_when_the_registry_is_known(self):
        packages = pkgs("mikefarah/yq@v4.45.1 nobody/ghost@v1 mikefarah/YQ@v1")
        self.assertEqual(unknown_package_messages(packages, ()), [])
        messages = unknown_package_messages(packages, ("mikefarah/yq",))
        self.assertEqual(len(messages), 2)
        self.assertIn("nobody/ghost est absent du registre aqua standard", messages[0])
        self.assertIn("casse differente", messages[1])
        self.assertIn("pas de version figee", unknown_package_messages((ToolPackage("a/b"),), ())[0])


class SuggestionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.current = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name: str, text: str) -> None:
        path = self.current / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_calls_of_well_known_binaries(self):
        py, js, sh = Path("app.py"), Path("run.js"), Path("deploy.sh")
        self.assertEqual(commands_in_text('subprocess.run(["ffmpeg", "-i", src])', py), {"ffmpeg"})
        self.assertEqual(commands_in_text("shutil.which('jq')", py), {"jq"})
        self.assertEqual(commands_in_text('os.system(f"yq e .a conf.yml")', py), {"yq"})
        self.assertEqual(commands_in_text("execSync('rclone sync a b')", js), {"rclone"})
        self.assertEqual(commands_in_text("cat x | jq .a\nrestic backup /data\n# sops -d nothing", sh), {"jq", "restic"})
        self.assertEqual(commands_in_text('spawn("age", ["-d"])', js), {"age"})

    def test_ambiguous_short_names_need_a_real_call(self):
        py = Path("app.py")
        for text in ('person = {"age": 3}', 'name = "gh"', "# rg is fast", 'print("fd")', "mc = 1", "image_age = 1"):
            self.assertEqual(commands_in_text(text, py), set(), text)
        self.assertEqual(commands_in_text('subprocess.check_output(["rg", "todo"])', py), {"rg"})
        self.assertEqual(commands_in_text('{"scripts": {"find": "fd -e py"}}', Path("package.json")), {"fd"})
        self.assertEqual(commands_in_text("gh pr list", Path("ci.sh")), {"gh"})

    def test_scan_reads_code_only_and_skips_dependencies(self):
        self.write("app.py", 'import subprocess\nsubprocess.run(["ffmpeg", "-version"])\n')
        self.write("README.md", 'Use `subprocess.run(["jq"])` to filter.\n')
        self.write("node_modules/dep/index.js", "exec('rclone sync')\n")
        self.write(".venv/lib/x.py", 'subprocess.run(["restic"])\n')
        self.write("scripts/backup.sh", "#!/bin/sh\nrestic backup data\n")
        self.assertEqual(scan_commands(self.current), {"ffmpeg": "app.py", "restic": "scripts/backup.sh"})

    def test_scan_is_bounded(self):
        self.write("big.py", 'subprocess.run(["jq"])\n' + "x = 1\n" * 40000)  # over 200 KB
        for index in range(520):
            self.write(f"m{index:03}.py", "x = 1\n")
        self.write("zz_last.py", 'subprocess.run(["sops", "-d"])\n')  # beyond the 500 files read
        self.assertEqual(scan_commands(self.current), {})

    def test_suggestions_map_to_packages_and_skip_what_is_covered(self):
        self.write("app.py", 'subprocess.run(["ffmpeg"]); subprocess.run(["ffprobe"]); subprocess.run(["jq"]); subprocess.run(["yq"])\n')
        found = suggest_tools(self.current)
        self.assertEqual([item["package"] for item in found], ["Tyrrrz/FFmpegBin", "jqlang/jq", "mikefarah/yq"])
        self.assertEqual(found[0]["commands"], ["ffmpeg", "ffprobe"])
        self.assertEqual(found[0]["source"], "app.py")
        skipped = suggest_tools(
            self.current,
            packages=pkgs("jqlang/jq@jq-1.7.1"),
            system_names=["yq"],
            registry_names=("Tyrrrz/FFmpegBin", "jqlang/jq"),
        )
        self.assertEqual([item["package"] for item in skipped], ["Tyrrrz/FFmpegBin"])
        covered = suggest_tools(self.current, package_commands={"x/other": ["ffmpeg", "ffprobe"]})
        self.assertEqual([item["package"] for item in covered], ["jqlang/jq", "mikefarah/yq"])

    def test_nothing_without_current(self):
        self.assertEqual(suggest_tools(self.current / "absent"), [])


class ToolsWebCase(test_ui_edit.EditPagesCase):
    def setUp(self):
        aqua_catalog.reset_caches()
        super().setUp()
        # The registry details of a package are never fetched from the network here.
        self.fetch = patch.object(aqua_catalog, "_fetch_package_info", side_effect=OSError("offline"))
        self.fetch.start()

    def tearDown(self):
        self.fetch.stop()
        aqua_catalog.reset_caches()
        super().tearDown()

    def prepare(self, **changes):
        write_app_config(replace(read_app_config(self.root), **changes))

    def prepared_tools(self) -> list[str]:
        return [package.display_name for package in read_app_config(self.root).tool_packages]

    def api(self, method: str, url: str, **kwargs):
        return self.client.request(method, url, headers={"x-csrf-token": self.csrf}, **kwargs)


class ToolsCardTests(ToolsWebCase):
    def test_card_lists_tools_with_their_states(self):
        self.deploy(tool_packages=pkgs("mikefarah/yq@v4.44.0 FiloSottile/age@v1.1.1 getsops/sops@v3.9.0"))
        install(self.root, "FiloSottile/age", "v1.1.1")
        self.prepare(
            tool_packages=pkgs("mikefarah/yq@v4.45.1 FiloSottile/age@v1.1.1 jqlang/jq@jq-1.7.1"),
            system_tools=(SystemTool("jq", path="/usr/bin/jq"),),
        )
        aqua_catalog._store_info(self.settings, PackageInfo("mikefarah/yq", "YAML processor", ("yq",), "mikefarah/yq"))
        html = self.page("/apps/sample?tab=config")
        card = html[html.index('id="tools"'):html.index('id="address"')]
        text = plain(card)
        self.assertIn('data-tools-card', card)
        self.assertNotIn("<details id=\"tools\"", html)
        for expected in (
            "Outils", "Au prochain deploy", "mikefarah/yq", "v4.45.1", "v4.44.0 -> v4.45.1", "YAML processor",
            "FiloSottile/age", "installe v1.1.1", "jqlang/jq", "ajoute", "getsops/sops", "sera retire",
            "Retirer", "Version", "Tester", "Garder", "Ajouter un outil", "Editer en texte",
            "Binaire du serveur (non reproductible)", "Remplacer par aqua",
        ):
            self.assertIn(expected, text)
        # One Tester button: only the installed tool can be tested.
        self.assertEqual(card.count("data-tool-test>"), 1)
        # Rows the registry cache could not describe are completed by the page script.
        self.assertIn('data-package="jqlang/jq" data-state="next" data-needs-info', card)
        self.assertNotIn('data-package="mikefarah/yq" data-state="next" data-needs-info', card)
        # The tools are no longer part of the "Options avancees" of the main form.
        main = html[html.index('id="config-form"'):html.index('id="tools"')]
        self.assertNotIn("Outils a installer", plain(main))
        self.assertNotIn('name="tool_packages"', main)

    def test_tools_section_is_visible_without_opening_advanced_options(self):
        html = self.page("/apps/sample?tab=config")
        self.assertIn("Aucun outil pour l'instant", plain(html))
        self.assertLess(html.index('id="tools"'), html.index('id="address"'))
        self.assertLess(html.index('id="config-form"'), html.index('id="tools"'))

    def test_suggestions_come_from_the_deployed_code(self):
        self.deploy()
        (self.current / "convert.py").write_text('import subprocess\nsubprocess.run(["ffmpeg", "-i", "a.mp4"])\n')
        aqua_catalog._store_info(
            self.settings, PackageInfo("Tyrrrz/FFmpegBin", "Pre-built FFmpeg", ("ffmpeg", "ffprobe"), "Tyrrrz/FFmpegBin")
        )
        text = plain(self.page("/apps/sample?tab=config"))
        self.assertIn("Suggeres d'apres le code", text)
        self.assertIn("Tyrrrz/FFmpegBin", text)
        self.assertIn("Pre-built FFmpeg", text)
        self.assertIn("convert.py", text)
        self.prepare(tool_packages=pkgs("Tyrrrz/FFmpegBin@n7.1"))
        self.assertNotIn("Suggeres d'apres le code", plain(self.page("/apps/sample?tab=config")))

    def test_apercu_deployed_card_counts_the_tools_and_links_to_the_card(self):
        html = self.page("/apps/sample")
        self.assertNotIn("deployed-tools", html)
        self.deploy(tool_packages=pkgs("mikefarah/yq@v4.45.1"), system_tools=(SystemTool("jq", path="/usr/bin/jq"),))
        html = self.page("/apps/sample")
        self.assertIn('id="deployed-tools"><a href="/apps/sample?tab=config#tools">2 outils</a>', html)

    def test_main_form_save_leaves_the_tools_alone(self):
        self.prepare(tool_packages=pkgs("mikefarah/yq@v4.45.1"), system_tools=(SystemTool("jq", path="/usr/bin/jq"),))
        response = self.post(
            "/apps/sample/settings", config_form="1", source_url="/fixture.git", source_branch="main", runtime_type="node",
            start_command="node other.js", action="save",
        )
        self.assertEqual(response.status_code, 303)
        config = read_app_config(self.root)
        self.assertEqual(config.start_command, "node other.js")
        self.assertEqual(self.prepared_tools(), ["mikefarah/yq@v4.45.1"])
        self.assertEqual([tool.name for tool in config.system_tools], ["jq"])

    def test_text_fallback_replaces_the_lists(self):
        self.prepare(tool_packages=pkgs("mikefarah/yq@v4.45.1"))
        response = self.post("/apps/sample/settings", tool_packages="jqlang/jq@jq-1.7.1\n", system_tools="", action="save")
        self.assertEqual(response.headers["location"], "/apps/sample?tab=config&settings_status=saved")
        self.assertEqual(self.prepared_tools(), ["jqlang/jq@jq-1.7.1"])
        bad = self.post("/apps/sample/settings", tool_packages="not a package name", system_tools="", action="save")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("Editer en texte", plain(bad.text))
        self.assertIn("not a package name", bad.text)


class ToolsActionTests(ToolsWebCase):
    def tools(self, **form):
        return self.post("/apps/sample/tools", **form)

    def test_add_pins_the_latest_release_tag(self):
        latest = AsyncMock(return_value=ReleaseTags(tags=("v4.45.1", "v4.45.0")))
        with patch.object(tools_routes, "recent_tags", new=latest):
            response = self.tools(action="add", name="mikefarah/yq")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/apps/sample?tab=config&settings_status=saved#tools")
        self.assertEqual(self.prepared_tools(), ["mikefarah/yq@v4.45.1"])
        latest.assert_awaited_once()
        self.assertIn("Sera applique au prochain deploy", plain(self.page("/apps/sample?tab=config&settings_status=saved")))

    def test_add_with_a_typed_version_when_github_is_unreachable(self):
        down = AsyncMock(return_value=ReleaseTags(error="GitHub est injoignable depuis le serveur."))
        with patch.object(tools_routes, "recent_tags", new=down):
            refused = self.tools(action="add", name="mikefarah/yq")
            self.assertIn("settings_error=", refused.headers["location"])
            self.assertEqual(self.prepared_tools(), [])
            page = plain(self.page(refused.headers["location"].split("#")[0]))
            self.assertIn("Derniere version de mikefarah/yq introuvable", page)
            self.assertIn("en saisissant la version a la main", page)
            typed = self.tools(action="add", name="mikefarah/yq", version="v4.40.0")
        self.assertIn("settings_status=saved", typed.headers["location"])
        self.assertEqual(self.prepared_tools(), ["mikefarah/yq@v4.40.0"])
        down.assert_awaited_once()  # a typed version needs no lookup

    def test_invalid_name_and_version_are_refused(self):
        self.assertIn("settings_error=", self.tools(action="add", name="not-a-package", version="v1").headers["location"])
        self.assertIn("settings_error=", self.tools(action="add", name="a/b", version="v 1").headers["location"])
        self.assertIn("settings_error=", self.tools(action="bogus", name="a/b").headers["location"])
        self.assertEqual(self.prepared_tools(), [])

    def test_adding_a_known_package_without_version_is_refused_and_a_version_replaces_the_pin(self):
        self.prepare(tool_packages=pkgs("mikefarah/yq@v4.44.0"))
        location = self.tools(action="add", name="mikefarah/yq").headers["location"]
        self.assertIn("deja dans les outils", plain(self.page(location.split("#")[0])))
        self.tools(action="add", name="mikefarah/yq", version="v4.45.1")
        self.assertEqual(self.prepared_tools(), ["mikefarah/yq@v4.45.1"])

    def test_set_version_and_remove_keep_the_other_tools(self):
        self.prepare(tool_packages=pkgs("mikefarah/yq@v4.44.0 FiloSottile/age@v1.1.1"))
        self.tools(action="set_version", name="mikefarah/yq", version="v4.45.1")
        self.assertEqual(self.prepared_tools(), ["mikefarah/yq@v4.45.1", "FiloSottile/age@v1.1.1"])
        self.assertIn("settings_error=", self.tools(action="set_version", name="mikefarah/yq").headers["location"])
        self.tools(action="remove", name="mikefarah/yq")
        self.assertEqual(self.prepared_tools(), ["FiloSottile/age@v1.1.1"])

    def test_actions_keep_the_return_to_the_recap(self):
        self.prepare(tool_packages=pkgs("mikefarah/yq@v4.44.0"))
        response = self.tools(action="remove", name="mikefarah/yq", next="deploy", reset_data="1")
        self.assertEqual(
            response.headers["location"],
            "/apps/sample?tab=config&settings_status=saved&next=deploy&reset_data=1#tools",
        )

    def test_replace_system_tool_by_aqua_pins_the_latest_tag(self):
        self.prepare(system_tools=(SystemTool("jq", command="jq"), SystemTool("other", path="/opt/other")))
        latest = AsyncMock(return_value=ReleaseTags(tags=("jq-1.7.1",)))
        with patch.object(tools_routes, "recent_tags", new=latest):
            self.tools(action="replace_system", name="jq", package="jqlang/jq")
        config = read_app_config(self.root)
        self.assertEqual([package.display_name for package in config.tool_packages], ["jqlang/jq@jq-1.7.1"])
        self.assertEqual([tool.name for tool in config.system_tools], ["other"])
        self.tools(action="remove_system", name="other")
        self.assertEqual(read_app_config(self.root).system_tools, ())

    def test_saving_tools_never_changes_what_is_deployed(self):
        self.deploy(tool_packages=pkgs("mikefarah/yq@v4.44.0"))
        self.tools(action="set_version", name="mikefarah/yq", version="v4.45.1")
        state = json.loads((self.root / ".nodock" / "deployed-state.json").read_text())
        self.assertNotIn("v4.45.1", json.dumps(state))
        self.assertIn("v4.44.0", json.dumps(state))

    def test_csrf_is_required(self):
        response = self.client.post("/apps/sample/tools", data={"action": "remove", "name": "a/b"}, follow_redirects=False)
        self.assertNotEqual(response.status_code, 200)
        self.assertEqual(self.prepared_tools(), [])


class RegistryEndpointTests(ToolsWebCase):
    def test_search_returns_matches_with_descriptions(self):
        names = ("mikefarah/yq", "jqlang/jq", "x/projql")
        aqua_catalog._store_info(self.settings, PackageInfo("jqlang/jq", "Command-line JSON processor", ("jq",), "jqlang/jq"))
        with patch.object(tools_routes, "load_aqua_package_names", new=AsyncMock(return_value=names)):
            data = self.client.get("/api/v1/aqua/search?q=jql").json()
            tiny = self.client.get("/api/v1/aqua/search?q=jq").json()
        self.assertTrue(data["registry"])
        self.assertEqual([item["name"] for item in data["packages"]], ["jqlang/jq", "x/projql"])
        self.assertEqual(data["packages"][0]["description"], "Command-line JSON processor")
        self.assertEqual(data["packages"][0]["commands"], ["jq"])
        self.assertEqual(data["packages"][1]["commands"], ["projql"])  # no details: the repository name
        self.assertEqual(tiny["packages"], [])

    def test_info_endpoint_skips_unknown_and_invalid_names(self):
        aqua_catalog._store_info(self.settings, PackageInfo("mikefarah/yq", "YAML", ("yq",), "mikefarah/yq"))
        data = self.client.get("/api/v1/aqua/info?names=mikefarah/yq,nobody/ghost,../x").json()
        self.assertEqual(list(data["info"]), ["mikefarah/yq"])
        self.assertEqual(data["info"]["mikefarah/yq"]["description"], "YAML")

    def test_versions_endpoint(self):
        tags = ReleaseTags(tags=("v4.45.1", "v4.45.0"))
        with patch.object(tools_routes, "recent_tags", new=AsyncMock(return_value=tags)):
            data = self.client.get("/api/v1/aqua/versions?name=mikefarah/yq").json()
        self.assertEqual((data["latest"], data["versions"]), ("v4.45.1", ["v4.45.1", "v4.45.0"]))
        down = ReleaseTags(error="GitHub est injoignable depuis le serveur.")
        with patch.object(tools_routes, "recent_tags", new=AsyncMock(return_value=down)):
            response = self.client.get("/api/v1/aqua/versions?name=mikefarah/yq")
        self.assertEqual(response.status_code, 502)
        self.assertIn("injoignable", response.json()["detail"])
        self.assertEqual(self.client.get("/api/v1/aqua/versions?name=nope").status_code, 400)

    def test_endpoints_need_a_login(self):
        anonymous = TestClient(self.app)  # not entered: no second lifespan on the same app
        for url in ("/api/v1/aqua/search?q=jqq", "/api/v1/aqua/info?names=a/b", "/api/v1/aqua/versions?name=a/b"):
            self.assertEqual(anonymous.get(url, follow_redirects=False).status_code, 303, url)


class TestToolEndpointTests(ToolsWebCase):
    URL = "/api/v1/apps/sample/tools/test"

    def fake_tool(self, script: str, command: str = "fakecmd", package: str = "owner/fakecmd") -> None:
        self.deploy(tool_packages=pkgs(f"{package}@v1"))
        install(self.root, package, "v1")
        binary = self.root / "aqua" / "root" / "bin" / command
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text(script)
        binary.chmod(0o755)

    def run_test(self, **payload):
        return self.api("POST", self.URL, json={"package": "owner/fakecmd", **payload})

    def test_runs_version_with_the_app_tools_environment(self):
        self.fake_tool('#!/bin/sh\necho "fakecmd 1.2.3 $1"\necho "root=$AQUA_ROOT_DIR"\n')
        response = self.run_test()
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertTrue(data["ok"], data)
        self.assertEqual((data["command"], data["flag"], data["exit_code"]), ("fakecmd", "--version", 0))
        self.assertIn("fakecmd 1.2.3 --version", data["output"])
        self.assertIn(str(self.root.resolve() / "aqua" / "root"), data["output"])  # the tools env of the app

    def test_falls_back_to_the_other_version_flags(self):
        self.fake_tool('#!/bin/sh\ncase "$1" in version) echo "fakecmd 9.9";; *) echo "bad flag $1" >&2; exit 2;; esac\n')
        data = self.run_test().json()
        self.assertTrue(data["ok"], data)
        self.assertEqual((data["flag"], data["output"]), ("version", "fakecmd 9.9"))

    def test_failure_is_reported_inline(self):
        self.fake_tool('#!/bin/sh\necho "no such flag" >&2\nexit 3\n')
        data = self.run_test().json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["exit_code"], 3)
        self.assertIn("no such flag", data["error"])

    def test_timeout(self):
        self.fake_tool("#!/bin/sh\nexec sleep 30\n")
        with patch.object(tools_routes, "TEST_TIMEOUT_SECONDS", 0.6):
            data = self.run_test().json()
        self.assertFalse(data["ok"])
        self.assertIn("delai depasse", data["error"])

    def test_registry_commands_decide_what_can_be_tested(self):
        aqua_catalog._store_info(
            self.settings, PackageInfo("owner/fakecmd", "Two commands", ("fakecmd", "fakeprobe"), "owner/fakecmd")
        )
        self.fake_tool('#!/bin/sh\necho "fakecmd"\n')
        probe = self.root / "aqua" / "root" / "bin" / "fakeprobe"
        probe.write_text('#!/bin/sh\necho "probe 2"\n')
        probe.chmod(0o755)
        self.assertEqual(self.run_test(command="fakeprobe").json()["output"], "probe 2")
        refused = self.run_test(command="../../bin/sh").json()
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["error"], "Commande inconnue pour cet outil.")

    def test_tool_must_be_deployed_and_installed(self):
        self.deploy(tool_packages=pkgs("owner/fakecmd@v1"))
        self.assertIn("pas present sur le disque", self.run_test().json()["error"])
        self.assertIn("pas deploye", self.api("POST", self.URL, json={"package": "other/tool"}).json()["error"])
        self.prepare(tool_packages=pkgs("owner/fakecmd@v1 owner/prepared@v1"))
        self.assertIn("pas deploye", self.api("POST", self.URL, json={"package": "owner/prepared"}).json()["error"])

    def test_missing_proxy_binary(self):
        self.deploy(tool_packages=pkgs("owner/fakecmd@v1"))
        install(self.root, "owner/fakecmd", "v1")
        data = self.run_test().json()
        self.assertFalse(data["ok"])
        self.assertIn("absente de aqua/root/bin", data["error"])

    def test_csrf_login_and_payload_checks(self):
        self.fake_tool("#!/bin/sh\necho ok\n")
        self.assertEqual(self.client.post(self.URL, json={"package": "owner/fakecmd"}).status_code, 403)
        self.assertEqual(self.api("POST", self.URL, json={"package": "../x"}).status_code, 400)
        self.assertEqual(self.api("POST", self.URL, json=["owner/fakecmd"]).status_code, 400)
        self.assertEqual(self.api("POST", "/api/v1/apps/ghost/tools/test", json={"package": "a/b"}).status_code, 404)
        anonymous = TestClient(self.app)
        response = anonymous.post(self.URL, json={"package": "owner/fakecmd"}, headers={"x-csrf-token": self.csrf})
        self.assertNotEqual(response.status_code, 200)


class RecapToolsTests(unittest.TestCase):
    setUp = test_ui_deploy.DeployRecapPageTests.setUp
    tearDown = test_ui_deploy.DeployRecapPageTests.tearDown
    commit = test_ui_deploy.DeployRecapPageTests.commit
    make_app = test_ui_deploy.DeployRecapPageTests.make_app
    deploy_current = test_ui_deploy.DeployRecapPageTests.deploy_current
    recap = test_ui_deploy.DeployRecapPageTests.recap

    def test_recap_lists_added_removed_and_changed_tools(self):
        self.make_app(tool_packages=pkgs("mikefarah/yq@v4.44.0 getsops/sops@v3.9.0 FiloSottile/age@v1.1.1"))
        self.deploy_current()
        write_app_config(replace(
            read_app_config(self.root),
            tool_packages=pkgs("mikefarah/yq@v4.45.1 FiloSottile/age@v1.1.1 jqlang/jq@jq-1.7.1"),
        ))
        page = self.recap()
        card = page[page.index('id="recap-tools"'):]
        card = card[:card.index("Donnees conservees")]
        text = plain(card)
        self.assertIn("jqlang/jq ajoute jq-1.7.1", text)
        self.assertIn("mikefarah/yq version modifiee v4.44.0 → v4.45.1", text)
        self.assertIn("getsops/sops retire v3.9.0", text)
        self.assertNotIn("FiloSottile/age", text)  # unchanged tools are not listed
        # The same change is not repeated in the Configuration table.
        self.assertNotIn("Outils a installer (aqua)", plain(page))
        self.assertIn("/apps/sample?tab=config&next=deploy#tools", page)

    def test_first_deploy_lists_every_tool_as_added(self):
        self.make_app(tool_packages=pkgs("mikefarah/yq@v4.45.1"))
        page = self.recap()
        self.assertIn("mikefarah/yq ajoute v4.45.1", plain(page[page.index('id="recap-tools"'):]))

    def test_no_tool_card_without_a_tool_change(self):
        self.make_app(tool_packages=pkgs("mikefarah/yq@v4.45.1"))
        self.deploy_current()
        self.assertNotIn('id="recap-tools"', self.recap())

    def test_unknown_package_is_a_warning_when_the_registry_is_cached_and_never_blocks(self):
        self.make_app(tool_packages=pkgs("mikefarah/yq@v4.45.1 nobody/ghost@v1"))
        with patch("nodock.web.routes.deploy.cached_registry_names", return_value=("mikefarah/yq",)):
            page = self.recap()
        self.assertIn("nobody/ghost est absent du registre aqua standard", page)
        self.assertNotIn("mikefarah/yq est absent", page)
        self.assertNotIn('title="Corrige les erreurs ci-dessus"', page)
        self.assertIn('class="form-warn"', page)

    def test_no_registry_warning_without_a_cached_registry(self):
        self.make_app(tool_packages=pkgs("nobody/ghost@v1"))
        with patch("nodock.web.routes.deploy.cached_registry_names", return_value=()):
            page = self.recap()
        self.assertNotIn("absent du registre", page)

    def test_unpinned_tool_is_a_warning(self):
        self.make_app(tool_packages=(ToolPackage("mikefarah/yq"),))
        with patch("nodock.web.routes.deploy.cached_registry_names", return_value=()):
            page = self.recap()
        self.assertIn("mikefarah/yq n&#39;a pas de version figee", page)


if __name__ == "__main__":
    unittest.main()
