from __future__ import annotations

import json
import runpy
import sys
import tomllib
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
PLUGIN_NAME = "agent-lifecycle-kit"
TOOLS_RELEASE = ROOT / "tools" / "release"
if str(TOOLS_RELEASE) not in sys.path:
    sys.path.insert(0, str(TOOLS_RELEASE))

from publication_contract import PUBLICATION_ENTRIES  # noqa: E402

SKILL_NAMES = {
    "agent-first-planning",
    "audit-agent-plan",
    "agent-plan-to-workers",
    "agent-workflow-orchestrator",
    "alk-run",
    "alk-spec",
    "alk-verify",
    "audit-plan-implementation",
    "bug-forensics",
    "issue-to-spec",
}


def load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise AssertionError(f"{path} must contain a JSON object")
    return value


class PublicationManifestTests(unittest.TestCase):
    def test_root_plugin_manifests_use_shared_skills_and_release_license(self) -> None:
        manifest_paths = (
            ROOT / ".codex-plugin" / "plugin.json",
            ROOT / ".claude-plugin" / "plugin.json",
            ROOT / ".cursor-plugin" / "plugin.json",
        )
        for path in manifest_paths:
            manifest = load_json(path)
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertEqual(manifest["name"], PLUGIN_NAME)
                self.assertEqual(manifest["version"], VERSION)
                self.assertEqual(manifest["license"], "Apache-2.0")
                self.assertEqual(manifest["skills"], "./skills")
                self.assertTrue((ROOT / "skills").is_dir())
                self.assertEqual(manifest["interface"]["displayName"], "Agent Lifecycle Kit")

    def test_codex_publication_manifest_is_marketplace_ready(self) -> None:
        manifest = load_json(ROOT / ".codex-plugin" / "plugin.json")
        interface = manifest["interface"]
        for field in (
            "displayName",
            "shortDescription",
            "longDescription",
            "developerName",
            "category",
            "capabilities",
            "defaultPrompt",
        ):
            self.assertIn(field, interface)
        prompts = interface["defaultPrompt"]
        self.assertEqual(len(prompts), 3)
        self.assertEqual(len(set(prompts)), len(prompts))
        self.assertTrue(all(isinstance(prompt, str) and prompt.strip() and len(prompt) <= 128 for prompt in prompts))
        self.assertTrue(any("read-only" in prompt.lower() for prompt in prompts))

        marketplace = load_json(ROOT / ".agents" / "plugins" / "marketplace.json")
        self.assertEqual(marketplace["name"], PLUGIN_NAME)
        [entry] = marketplace["plugins"]
        self.assertEqual(entry["name"], PLUGIN_NAME)
        self.assertEqual(entry["source"]["source"], "url")
        self.assertEqual(entry["source"]["url"], "https://github.com/avksp/agent-lifecycle-kit.git")
        self.assertEqual(entry["source"]["ref"], f"v{VERSION}")
        self.assertEqual(entry["policy"]["installation"], "AVAILABLE")
        self.assertEqual(entry["policy"]["authentication"], "ON_INSTALL")
        self.assertEqual(entry["category"], "Productivity")

    def test_claude_marketplace_points_to_tagged_github_source(self) -> None:
        marketplace = load_json(ROOT / ".claude-plugin" / "marketplace.json")
        self.assertEqual(marketplace["name"], PLUGIN_NAME)
        [entry] = marketplace["plugins"]
        self.assertEqual(entry["name"], PLUGIN_NAME)
        self.assertEqual(entry["source"]["source"], "github")
        self.assertEqual(entry["source"]["repo"], "avksp/agent-lifecycle-kit")
        self.assertEqual(entry["source"]["ref"], f"v{VERSION}")
        self.assertEqual(entry["license"], "Apache-2.0")

    def test_cursor_marketplace_can_resolve_root_plugin(self) -> None:
        marketplace = load_json(ROOT / ".cursor-plugin" / "marketplace.json")
        self.assertEqual(marketplace["name"], PLUGIN_NAME)
        [entry] = marketplace["plugins"]
        self.assertEqual(entry["name"], PLUGIN_NAME)
        self.assertEqual(entry["source"], ".")
        self.assertTrue((ROOT / ".cursor-plugin" / "plugin.json").is_file())
        self.assertEqual(entry["license"], "Apache-2.0")

    def test_hermes_skills_index_covers_all_lifecycle_skills(self) -> None:
        index = load_json(ROOT / "skills.sh.json")
        listed = {skill for grouping in index["groupings"] for skill in grouping.get("skills", [])}
        self.assertEqual(listed, SKILL_NAMES)
        self.assertEqual({path.name for path in (ROOT / "skills").iterdir() if path.is_dir()}, SKILL_NAMES)

    def test_opencode_root_config_points_to_existing_adapter(self) -> None:
        manifest = load_json(ROOT / "opencode.json")
        self.assertEqual(manifest["plugin"], ["./adapters/opencode/plugins/agent-lifecycle-kit.js"])
        for raw_path in manifest["plugin"]:
            self.assertTrue((ROOT / raw_path).is_file())

    def test_adapter_local_projection_semantics_match_root_authority(self) -> None:
        # NEG-R03-11 Projection Drift
        pairs = (
            (ROOT / ".codex-plugin/plugin.json", ROOT / "adapters/codex/.codex-plugin/plugin.json"),
            (ROOT / ".claude-plugin/plugin.json", ROOT / "adapters/claude/.claude-plugin/plugin.json"),
            (ROOT / ".cursor-plugin/plugin.json", ROOT / "adapters/cursor/.cursor-plugin/plugin.json"),
        )
        for root_path, adapter_path in pairs:
            with self.subTest(path=adapter_path.relative_to(ROOT).as_posix()):
                root_manifest = load_json(root_path)
                adapter_manifest = load_json(adapter_path)
                self.assertEqual(adapter_manifest["name"], root_manifest["name"])
                self.assertEqual(adapter_manifest["version"], root_manifest["version"])
                self.assertEqual(adapter_manifest["license"], root_manifest["license"])
                self.assertEqual(adapter_manifest["skills"], root_manifest["skills"])
                self.assertEqual(
                    adapter_manifest["interface"]["displayName"], root_manifest["interface"]["displayName"]
                )
                self.assertEqual(
                    adapter_manifest["interface"]["developerName"], root_manifest["interface"]["developerName"]
                )
                self.assertEqual(adapter_manifest["interface"]["category"], root_manifest["interface"]["category"])
                for optional_field in ("capabilities", "defaultPrompt", "brandColor"):
                    if optional_field in root_manifest["interface"] or optional_field in adapter_manifest["interface"]:
                        self.assertEqual(
                            adapter_manifest["interface"].get(optional_field),
                            root_manifest["interface"].get(optional_field),
                        )

    def test_release_payload_roots_include_publication_artifacts(self) -> None:
        release_common = runpy.run_path(str(ROOT / "tools" / "release" / "release_common.py"))
        payload_roots = set(release_common["PAYLOAD_ROOTS"])
        self.assertTrue(
            {
                ".agents/plugins",
                ".claude-plugin",
                ".codex-plugin",
                ".cursor-plugin",
                "opencode.json",
                "skills.sh.json",
            }.issubset(payload_roots)
        )

    def test_publication_contract_covers_current_projection_paths(self) -> None:
        paths = {entry["path"] for entry in PUBLICATION_ENTRIES}
        self.assertTrue(
            {
                ".codex-plugin/plugin.json",
                ".agents/plugins/marketplace.json",
                ".claude-plugin/plugin.json",
                ".claude-plugin/marketplace.json",
                ".cursor-plugin/plugin.json",
                ".cursor-plugin/marketplace.json",
                "adapters/claude/.claude-plugin/plugin.json",
                "adapters/codex/.codex-plugin/plugin.json",
                "adapters/cursor/.cursor-plugin/plugin.json",
                "docs/guides/install-and-first-run.md",
                "docs/ru/guides/install-and-first-run.md",
            }.issubset(paths)
        )


if __name__ == "__main__":
    unittest.main()
