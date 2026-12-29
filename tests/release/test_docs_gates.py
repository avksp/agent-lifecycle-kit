from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools/release"))
TARGET_VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


class ReleaseDocumentationGateTests(unittest.TestCase):
    def test_cookbook_requires_executable_import_example(self) -> None:
        from validate_manuals import DOC_RULES, _missing_requirements

        relative = "docs/ru/guides/lifecycle-cookbook.md"
        required = dict(DOC_RULES)[relative]
        text = (ROOT / relative).read_text(encoding="utf-8")
        command = "agent-lifecycle import plan"
        self.assertEqual(_missing_requirements(relative, text, required), [])
        prose_only = text.replace(command, "other import plan") + "\n" + command
        self.assertEqual(_missing_requirements(relative, prose_only, required), [command])

    def test_command_examples_and_inline_references_are_distinct(self) -> None:
        from validate_manuals import DOC_RULES, _missing_requirements

        for language in ("", "ru/"):
            path = f"docs/{language}reference/project-workflow-profile.md"
            command = "agent-lifecycle project profile check"
            for example in (
                f"`{command}`",
                f"```sh\n{command} --help\n```",
                f"```sh\n{command} --help;\n```",
                f"```sh\n{command} -h|cat\n```",
                f"```sh\n{command}-extra\n```",
            ):
                with self.subTest(path=path, example=example):
                    self.assertIn(command, _missing_requirements(path, example, dict(DOC_RULES)[path]))
            path = f"docs/{language}reference/local-host-launch.md"
            warning = "`adapter session start --launch`"
            for text in (f"<!-- {warning} -->", f"> {warning}", f"```sh\n{warning}\n```", warning[:-1] + " --help`"):
                with self.subTest(path=path, text=text):
                    self.assertIn(warning, _missing_requirements(path, text, dict(DOC_RULES)[path]))
            self.assertNotIn(warning, _missing_requirements(path, warning, dict(DOC_RULES)[path]))

    def test_manual_registry_requires_canonical_russian_guides(self) -> None:
        from validate_manuals import MANUAL_PAIRS

        for guide in ("lifecycle-cookbook", "review-mesh-workflow", "issue-to-spec"):
            self.assertEqual(dict(MANUAL_PAIRS)[f"docs/guides/{guide}.md"], (f"docs/ru/guides/{guide}.md",))

    def test_legacy_russian_cookbook_bookmarks_keep_consolidated_targets(self) -> None:
        scenarios = {
            "Как выбрать сценарий": "Выбор сценария",
            "Исследование и планирование": "Только исследование и планирование",
            "Проверка одного Markdown-файла": "Проверка одной задачи Markdown",
            "Проверка папки с Markdown-планом": "Проверка папки плана Markdown",  # noqa: RUF001
            "Проверка изменений кода": "Проверка изменений кода",
            "Запуск с учётом риска": "Задача с учётом риска",  # noqa: RUF001
            "Аудит подтверждений реализации": "Аудит подтверждений реализации",
            "Цель и прогресс": "Цель и прогресс",
            "Расследование ошибок": "Исправление с Bug Forensics",  # noqa: RUF001
            "Согласованная перепроверка": "Групповая проверка",
            "Правила безопасности": "Правила безопасности",
        }
        legacy = (ROOT / "docs/ru/lifecycle-cookbook.md").read_text(encoding="utf-8")
        guide = (ROOT / "docs/ru/guides/lifecycle-cookbook.md").read_text(encoding="utf-8")
        for legacy_heading, guide_heading in scenarios.items():
            with self.subTest(heading=legacy_heading):
                section = _section(legacy, f"## {legacy_heading}")
                fragment = guide_heading.casefold().replace(" ", "-")
                self.assertIn(f"## {guide_heading}", guide.splitlines())
                self.assertIn(f"](guides/lifecycle-cookbook.md#{fragment})", section)

    def test_usage_normalizer_manual_tables_match_descriptor_facts(self) -> None:
        facts = {}
        for path in sorted((ROOT / "adapters").glob("*/adapter.descriptor.json")):
            descriptor = json.loads(path.read_text(encoding="utf-8"))
            if normalizer := descriptor.get("usageNormalization"):
                facts[path.parent.name] = normalizer
        self.assertEqual(set(facts), {"claude", "codex", "gemini-cli", "kimi-code", "opencode", "qwen-code"})
        for relative, no in (
            ("docs/reference/host-local-token-accounting.md", "No"),
            ("docs/ru/reference/host-local-token-accounting.md", "Нет"),
        ):
            text = (ROOT / relative).read_text(encoding="utf-8")
            rows = re.findall(r"^\| `([^`]+)` \| `([^`]+)` \| `([^`]+)` \| ([^|]+) \|$", text, re.MULTILINE)
            self.assertEqual(len(rows), len(facts))
            self.assertEqual({row[0] for row in rows}, set(facts))
            for adapter, artifact, status, accepted in rows:
                self.assertEqual(
                    (artifact, status, accepted.strip()),
                    (facts[adapter]["artifactFormat"], facts[adapter]["status"], no),
                )
                self.assertIs(facts[adapter]["acceptedForS1S2"], False)

    def test_compact_documented_json_examples_compile_as_drafts_without_authority(self) -> None:
        from agent_lifecycle.contracts.compact_plan_schemas import load_compact_plan_input
        from agent_lifecycle.planning.compact_packages import compile_compact_plan

        for prefix in ("docs", "docs/ru"):
            text = (ROOT / prefix / "reference/tier-proportional-plan-packages.md").read_text(encoding="utf-8")
            examples = re.findall(r"```json\n(.*?)\n```", text, flags=re.DOTALL)
            self.assertEqual(len(examples), 1)
            source = load_compact_plan_input(examples[0].encode("utf-8"))
            manifest = compile_compact_plan(
                source,
                source_path="tasks/compact-example/compact-input.json",
                manifest_path="tasks/compact-example/plan.manifest.json",
            )
            self.assertEqual(manifest["status"], "DRAFT")
            self.assertTrue(manifest["planReview"]["required"])
            self.assertNotIn("authorization", manifest)

    def test_frozen_release_candidate_rejects_empty_unreleased_changelog(self) -> None:
        # NEG-R03-13 Changelog Or Architecture Drift
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        unreleased = _section(changelog, "## Unreleased")
        current_release = _section(changelog, "## 1.3.0 - 2026-07-30")
        self.assertNotIn("- No changes yet.", current_release)
        self.assertTrue(
            any(line.startswith("- ") for line in unreleased.splitlines())
            or any(line.startswith("- ") for line in current_release.splitlines())
        )

    def test_release_history_has_one_tracked_source_and_generated_output_is_untracked(self) -> None:
        tracked = subprocess.run(
            ["git", "ls-files", "release"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.splitlines()
        english = (ROOT / "docs/reference/source-of-truth.md").read_text(encoding="utf-8")
        russian = (ROOT / "docs/ru/reference/source-of-truth.md").read_text(encoding="utf-8")

        self.assertEqual(tracked, [])
        for text in (english, russian):
            self.assertIn("CHANGELOG.md", text)
            self.assertIn("GitHub Releases", text)
            self.assertIn("release/candidate/", text)
        self.assertNotIn("release/notes/", english)
        self.assertNotIn("release/notes/", russian)

    def test_root_readmes_are_compact_and_delegate_reference_detail(self) -> None:
        english = (ROOT / "README.md").read_text(encoding="utf-8")
        russian = (ROOT / "docs/ru/README.md").read_text(encoding="utf-8")

        self.assertLessEqual(len(english.splitlines()), 180)
        self.assertLessEqual(len(russian.splitlines()), 190)
        for required in (
            "docs/guides/quickstart.md",
            "docs/guides/install-and-first-run.md",
            "docs/guides/commands-by-task.md",
            "docs/adapters/install.md",
            "docs/reference/cli.md",
            "docs/reference/project-comparison.md",
            "docs/reference/project-workflow-profile.md",
            "docs/reference/project-domain-language.md",
            "docs/reference/external-verification-checks.md",
            "docs/reference/security-analysis-profile.md",
            "docs/reference/public-locators-and-redaction.md",
            "docs/reference/source-of-truth.md",
            "docs/reference/release-accounting.md",
            "docs/reference/review-efficiency.md",
            "docs/reference/evidence-independence.md",
            "docs/guides/phase-session-handoff.md",
            "docs/reference/phase-packets.md",
            "docs/reference/validation-ladder.md",
            "docs/reference/workflow-continuation.md",
        ):
            self.assertIn(required, english)
        self.assertIn("quickstart.md", russian)
        self.assertIn("reference/project-comparison.md", russian)
        self.assertIn("reference/cli.md", russian)
        self.assertIn("reference/project-workflow-profile.md", russian)
        self.assertIn("reference/external-verification-checks.md", russian)
        self.assertIn("reference/security-analysis-profile.md", russian)
        self.assertIn("docs/reference/external-verification-checks.md", english)
        self.assertIn("docs/reference/security-analysis-profile.md", english)
        self.assertIn("docs/reference/release-accounting.md", english)
        self.assertIn("docs/reference/review-efficiency.md", english)
        self.assertIn("docs/reference/evidence-independence.md", english)
        self.assertIn("docs/guides/phase-session-handoff.md", english)
        self.assertIn("docs/reference/phase-packets.md", english)
        self.assertIn("docs/reference/validation-ladder.md", english)
        self.assertIn("reference/release-accounting.md", russian)
        self.assertIn("reference/review-efficiency.md", russian)
        self.assertIn("reference/evidence-independence.md", russian)
        self.assertIn("guides/phase-session-handoff.md", russian)
        self.assertIn("reference/phase-packets.md", russian)
        self.assertIn("reference/validation-ladder.md", russian)
        self.assertIn("reference/workflow-continuation.md", russian)
        for adapter in ("Goose", "Grok Build", "OpenInterpreter", "Pi"):
            self.assertIn(adapter, english)
            self.assertIn(adapter, russian)

    def test_release_entry_docs_have_resolving_links(self) -> None:
        # These entry points are not individually required by the compatibility rules.
        required = {
            "docs/README.md",
            "docs/guides/README.ru.md",
            "docs/guides/bug-forensics-workflows.md",
            "docs/guides/production-resource-security.md",
            "docs/guides/quickstart.md",
            "docs/guides/quickstart.ru.md",
            "docs/reference/episode-retrieval.md",
            "docs/ru/adapters/support-matrix.md",
            "docs/ru/code-review-workflows.md",
            "docs/ru/guides/bug-forensics-workflows.md",
            "docs/ru/guides/production-resource-security.md",
            "docs/ru/lifecycle-cookbook.md",
            "docs/ru/quickstart.md",
            "docs/ru/reference/episode-retrieval.md",
            "docs/ru/security/release-security.md",
        }
        manuals = {path.relative_to(ROOT).as_posix() for path in (ROOT / "docs").rglob("*.md")}
        self.assertFalse(required - manuals, sorted(required - manuals))
        for relative in sorted(manuals | {"README.md", "INSTALL_FOR_AGENTS.md"}):
            with self.subTest(path=relative):
                _assert_links_resolve(ROOT / relative)

    def test_manual_links_require_visible_exact_destinations(self) -> None:
        from validate_manuals import _missing_requirements

        for path, target in (
            ("README.md", "docs/reference/public-contracts.md"),
            ("docs/reference/cli.md", "https://pypi.org/project/agent-lifecycle-kit/"),
            ("docs/adapters/codex.md", "usage-modes.md"),
        ):
            link = f"[Open\nmanual]({target})"
            self.assertEqual(_missing_requirements(path, link, (target,)), [])
            for invalid in (
                target,
                f"<!-- {link} -->",
                f"`{link}`",
                f"```\n{link}\n```",
                f"!{link}",
                rf"\{link}",
                f"> {link}",
                f"[Open]({target}extra)",
                rf"[Open\]({target})",
                f"[]({target})",
                f"[Open\n\nmanual]({target})",
                f"[Open\n> hidden\nmanual]({target})",
            ):
                with self.subTest(path=path, invalid=invalid):
                    self.assertEqual(_missing_requirements(path, invalid, (target,)), [target])

        path = "docs/adapters/usage-modes.md"
        wrapped = "[Qwen\nCode](qwen-code.md)"
        self.assertEqual(_missing_requirements(path, wrapped, ("[Qwen Code](qwen-code.md)",)), [])
        expected = "[Codex](codex.md)"
        self.assertEqual(_missing_requirements(path, expected, (expected,)), [])
        for text in ("[Other](codex.md)", f"<!-- {expected} -->"):
            self.assertEqual(_missing_requirements(path, text, (expected,)), [expected])

    def test_local_link_targets_must_exist_inside_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            source = root / "index.md"
            (root / "my guide.md").touch()
            (root.parent / "outside.md").touch()
            source.write_text(
                "[manual](my%20guide.md?q=1#usage) [section](#usage) [site](https://example.org/)",
                encoding="utf-8",
            )
            _assert_links_resolve(source, root)
            source.write_text("[long\nlabel](missing.md)", encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, "missing.md"):
                _assert_links_resolve(source, root)
            for target in ("missing.md", "../outside.md", "%2e%2e/outside.md"):
                with self.subTest(target=target):
                    source.write_text(f"[manual]({target})", encoding="utf-8")
                    with self.assertRaises(AssertionError) as failure:
                        _assert_links_resolve(source, root)
                    self.assertIn(target, str(failure.exception))

    def test_adapter_evidence_index_covers_current_descriptors(self) -> None:
        descriptor_ids = {
            json.loads(path.read_text(encoding="utf-8"))["adapterId"]
            for path in sorted((ROOT / "adapters").glob("*/adapter.descriptor.json"))
        }
        index = json.loads(
            (ROOT / "docs/adapters/evidence/adapter-evidence-summary.v1.json").read_text(encoding="utf-8")
        )
        indexed_ids = {item["adapterId"] for item in index["adapters"]}

        self.assertEqual(indexed_ids, descriptor_ids)
        for item in index["adapters"]:
            with self.subTest(adapter=item["adapterId"]):
                self.assertTrue((ROOT / item["summaryPath"]).is_file())
                self.assertFalse(item["productionPromotionClaimed"])
                self.assertFalse(item["publicDirectoryApprovalClaimed"])

    def test_quickstart_and_adapter_docs_cover_bounded_commands(self) -> None:
        quickstart = (ROOT / "docs/guides/quickstart.md").read_text(encoding="utf-8")
        quickstart_ru = (ROOT / "docs/ru/quickstart.md").read_text(encoding="utf-8")
        commands = (ROOT / "docs/guides/commands-by-task.md").read_text(encoding="utf-8")
        commands_ru = (ROOT / "docs/ru/guides/commands-by-task.md").read_text(encoding="utf-8")
        onboarding = (ROOT / "docs/guides/install-and-first-run.md").read_text(encoding="utf-8")
        onboarding_ru = (ROOT / "docs/ru/guides/install-and-first-run.md").read_text(encoding="utf-8")
        install = (ROOT / "docs/adapters/install.md").read_text(encoding="utf-8")

        for text in (quickstart, quickstart_ru):
            self.assertIn("```bash", text)
            self.assertIn("agent-lifecycle diagnose --no-install-plans", text)
            self.assertIn("agent-lifecycle start --adapter <adapter-id>", text)
            self.assertNotIn("--adapter codex", text)
            self.assertIn("agent-workflow-orchestrator", text)
            self.assertIn("--mode research", text)
            self.assertIn("commands-by-task.md", text)
            self.assertIn("install-and-first-run.md", text)
        self.assertIn("lifecycle-cookbook.md", quickstart)
        self.assertIn("lifecycle-cookbook.md", quickstart_ru)

        for text in (commands, commands_ru):
            for command in (
                "agent-lifecycle adapter validate",
                "agent-lifecycle adapter inspect",
                "agent-lifecycle adapter install-plan",
                "agent-lifecycle plan check",
                "agent-lifecycle import plan",
                "agent-lifecycle context check",
                "agent-lifecycle start --adapter <adapter-id>",
                "--mode implement",
                "--resume <session-id>",
                "--risk auto",
                "project profile init",
                "audit package",
                "review-mesh recommend",
            ):
                self.assertIn(command, text)
            self.assertNotIn("--adapter codex", text)

        for text in (onboarding, onboarding_ru):
            self.assertIn("git clone https://github.com/avksp/agent-lifecycle-kit.git", text)
            self.assertIn("agent-lifecycle version", text)
            self.assertIn("PYTHONPATH=src python -m agent_lifecycle version", text)
            self.assertIn("agent-workflow-orchestrator", text)
            self.assertIn("agent-lifecycle plan lock-create", text)
            self.assertIn("plugin", text.lower())

        for command in (
            "agent-lifecycle adapter validate",
            "agent-lifecycle adapter inspect",
            "agent-lifecycle adapter install-plan",
            "codex plugin",
            "claude plugin",
            "qwen --version",
            "gemini --version",
            "goose --help",
            "kimi --version",
        ):
            self.assertIn(command, install)

    def test_public_locator_docs_keep_offline_security_boundary(self) -> None:
        english = (ROOT / "docs/reference/public-locators-and-redaction.md").read_text(encoding="utf-8")
        russian = (ROOT / "docs/ru/reference/public-locators-and-redaction.md").read_text(encoding="utf-8")
        for text in (english, russian):
            self.assertIn("agent-public-evidence-locator.v1", text)
            self.assertIn("HTTP(S)", text)
            self.assertIn("Review Mesh", text)
        self.assertIn("does not fetch the URL", english)
        self.assertIn("не загружает URL", russian)

    def test_cli_docs_keep_fail_closed_task_evidence_boundary(self) -> None:
        english = (ROOT / "docs/reference/cli.md").read_text(encoding="utf-8")
        russian = (ROOT / "docs/ru/reference/cli.md").read_text(encoding="utf-8")
        for text in (english, russian):
            for marker in (
                "actor",
                "actorRunId",
                "reviewId",
                "task-result-invalid",
                "task-review-invalid",
                "task-review-self-certification",
            ):
                self.assertIn(marker, text)
        self.assertIn("Historical evidence remains readable", english)
        self.assertIn("Исторические подтверждения остаются", russian)

    def test_every_adapter_page_explains_inside_host_and_command_routes(self) -> None:
        from validate_manuals import manual_links

        descriptors = {
            payload["adapterId"]: payload
            for path in sorted((ROOT / "adapters").glob("*/adapter.descriptor.json"))
            for payload in (json.loads(path.read_text(encoding="utf-8")),)
        }
        english_modes = (ROOT / "docs/adapters/usage-modes.md").read_text(encoding="utf-8")
        russian_modes = (ROOT / "docs/ru/adapters/usage-modes.md").read_text(encoding="utf-8")
        english_matrix = (ROOT / "docs/adapters/support-matrix.md").read_text(encoding="utf-8")
        russian_matrix = (ROOT / "docs/ru/adapters/support-matrix.md").read_text(encoding="utf-8")
        english_quickstart = (ROOT / "docs/guides/quickstart.md").read_text(encoding="utf-8")
        russian_quickstart = (ROOT / "docs/ru/quickstart.md").read_text(encoding="utf-8")
        display_names = {
            "claude": "Claude Code",
            "codex": "Codex",
            "cursor": "Cursor",
            "gemini-cli": "Gemini CLI",
            "goose": "Goose",
            "grok-build": "Grok Build",
            "hermes": "Hermes",
            "kimi-code": "Kimi Code",
            "opencode": "OpenCode",
            "openinterpreter": "OpenInterpreter",
            "pi": "Pi",
            "qwen-code": "Qwen Code",
        }
        inside_session_adapters = {
            "claude",
            "codex",
            "cursor",
            "gemini-cli",
            "hermes",
            "kimi-code",
            "opencode",
            "pi",
        }

        self.assertIn("../adapters/usage-modes.md", manual_links(english_quickstart))
        self.assertIn("adapters/usage-modes.md", manual_links(russian_quickstart))
        for text in (english_modes, russian_modes):
            self.assertIn("agent-workflow-orchestrator", text)
            self.assertIn("PLANNING_ONLY_QUALIFIED", text)

        navigation = [manual_links(page) for page in (english_modes, russian_modes, english_matrix, russian_matrix)]
        for adapter_id in descriptors:
            with self.subTest(adapter=adapter_id):
                command = f"agent-lifecycle start --adapter {adapter_id} --file task.md"
                english_page = (ROOT / f"docs/adapters/{adapter_id}.md").read_text(encoding="utf-8")
                russian_page = (ROOT / f"docs/ru/adapters/{adapter_id}.md").read_text(encoding="utf-8")
                name = display_names[adapter_id]
                self.assertIn(f"`{adapter_id}`", english_modes)
                self.assertIn(f"`{adapter_id}`", russian_modes)
                for links in navigation:
                    self.assertIn(f"[{name}]({adapter_id}.md)", links)
                self.assertIn(command, english_page)
                self.assertIn(command, russian_page)
                self.assertIn("usage-modes.md", manual_links(english_page))
                self.assertIn("usage-modes.md", manual_links(russian_page))
                if adapter_id in inside_session_adapters:
                    self.assertIn("agent-workflow-orchestrator", english_page)
                    self.assertIn("agent-workflow-orchestrator", russian_page)
                    self.assertIn("full ALK lifecycle", english_page)
                    self.assertIn("полный цикл ALK", russian_page)
                else:
                    self.assertIn("command creates ALK intake", english_page)
                    self.assertIn("Команда создаёт входные артефакты ALK", russian_page)

        self.assertEqual(len(descriptors), 12)
        self.assertIn(
            "## Verified profiles", (ROOT / "docs/reference/qualified-host-launch.md").read_text(encoding="utf-8")
        )
        self.assertIn(
            "## Проверенные профили", (ROOT / "docs/ru/reference/qualified-host-launch.md").read_text(encoding="utf-8")
        )

    def test_launch_versions_are_bound_to_visible_adapter_rows(self) -> None:
        from validate_manuals import DOC_RULES, _check_doc

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_manual_inputs(root)
            for language in ("", "ru/"):
                for guide in ("qualified-host-launch", "planning-only-launch"):
                    path = f"docs/{language}reference/{guide}.md"
                    text = (ROOT / path).read_text(encoding="utf-8")
                    codex, claude = (
                        next(line for line in text.splitlines() if line.startswith("| ") and name in line)
                        for name in ("Codex", "Claude Code")
                    )
                    version, other = (row.split("|")[2].strip() for row in (codex, claude))
                    swapped = text.replace(codex, codex.replace(version, other)).replace(
                        claude, claude.replace(other, version)
                    )
                    cases = {
                        "swapped": swapped,
                        "hidden": text.replace(codex, f"<!--\n{codex}\n-->"),
                        "hidden cells": text.replace(codex, f"<!--\n{codex} --> | visible |"),
                        "same label": text.replace(codex, f"<!--\n{codex} --> {codex.replace(version, '`stale`')}"),
                        "wrong cell": text.replace(codex, codex.replace(version, f"<!-- --> | {version}")),
                        "duplicate": text.replace(codex, f"{codex}\n{codex}"),
                        "example": text.replace(codex, f"```\n{codex}\n```"),
                    }
                    for case, candidate in cases.items():
                        with self.subTest(path=path, case=case):
                            _write_text(root / path, candidate)
                            blockers = []
                            check = _check_doc(root, path, dict(DOC_RULES)[path], blockers, set())
                            self.assertEqual(check["status"], "FAIL")
                            self.assertIn("docs-launch-version", {b["code"] for b in blockers})

    def test_task_flow_docs_define_completion_and_cost_boundaries(self) -> None:
        english = (ROOT / "docs/guides/how-alk-works.md").read_text(encoding="utf-8")
        russian = (ROOT / "docs/ru/guides/how-alk-works.md").read_text(encoding="utf-8")
        root_readme = (ROOT / "README.md").read_text(encoding="utf-8")
        russian_readme = (ROOT / "docs/ru/README.md").read_text(encoding="utf-8")
        russian_architecture = (ROOT / "docs/ru/architecture/system-architecture.md").read_text(encoding="utf-8")
        lifecycle_cost = (ROOT / "docs/reference/lifecycle-cost.md").read_text(encoding="utf-8")
        lifecycle_cost_ru = (ROOT / "docs/ru/reference/lifecycle-cost.md").read_text(encoding="utf-8")

        self.assertIn("external coding agent", english)
        self.assertIn("задачу управления завершением", russian)
        self.assertIn("внешний кодовый агент", russian)
        self.assertIn("coordinates coding-agent work", root_readme)
        self.assertIn("координирует работу кодового агента", russian_readme)
        self.assertIn("## Соразмерность процесса задаче", russian_architecture)
        for text in (lifecycle_cost, lifecycle_cost_ru):
            self.assertIn("pipelineCompliance", text)
            self.assertIn("coordination", text)

    def test_review_guidance_allows_soft_wraps_only_in_visible_prose(self) -> None:
        from validate_manuals import _missing_requirements

        for path, phrase in (
            ("docs/guides/how-alk-works.md", "If no alternative model is available"),
            ("docs/ru/reference/review-mesh.md", "не делают Review Mesh обязательным"),
        ):
            first, rest = phrase.split(" ", 1)
            with self.subTest(path=path):
                for separator in ("  \n", "\n\n", "\n> hidden\n", " `token` ", "\n```\nexample\n```\n"):
                    self.assertEqual(_missing_requirements(path, first + separator + rest, (phrase,)), [phrase])
                for hidden in (f"<!-- {phrase} -->", f"> {phrase}", f"```\n{phrase}\n```"):
                    self.assertEqual(_missing_requirements(path, hidden, (phrase,)), [phrase])
                self.assertEqual(_missing_requirements(path, f"{first}\n  {rest}", (phrase,)), [])

    def test_multi_model_review_is_explicit_and_host_started(self) -> None:
        english_quickstart = (ROOT / "docs/guides/quickstart.md").read_text(encoding="utf-8")
        russian_quickstart = (ROOT / "docs/ru/quickstart.md").read_text(encoding="utf-8")
        english_guide = (ROOT / "docs/guides/how-alk-works.md").read_text(encoding="utf-8")
        russian_guide = (ROOT / "docs/ru/guides/how-alk-works.md").read_text(encoding="utf-8")
        self.assertIn("## Optional review with several AI models", english_quickstart)
        self.assertIn("## Дополнительная проверка несколькими моделями ИИ", russian_quickstart)
        for text in (english_quickstart, russian_quickstart):
            self.assertIn("reviewer-a", text)
            self.assertIn("reviewer-b", text)
            self.assertIn("reviewer-c", text)
        self.assertIn("## Review with several AI models", english_guide)
        self.assertIn("## Проверка несколькими моделями ИИ", russian_guide)
        for lang in ("", "ru/"):
            self.assertTrue((ROOT / f"docs/{lang}reference/review-mesh.md").is_file())

    def test_mesh_workflows_keep_review_optional_and_host_started(self) -> None:
        from validate_manuals import manual_prose

        for path, broker, default in (
            (
                "guides/review-mesh-workflow.md",
                "ALK does not become a model broker",
                "Review Mesh is optional and off by default",
            ),
            (
                "ru/review-mesh-workflow.md",
                "ALK не становится посредником провайдера",
                "Review Mesh необязателен и по умолчанию выключен",
            ),
            (
                "ru/guides/review-mesh-workflow.md",
                "ALK не становится посредником провайдеров",
                "Review Mesh необязателен и выключен по умолчанию",
            ),
        ):
            with self.subTest(path=path):
                prose = manual_prose((ROOT / "docs" / path).read_text(encoding="utf-8"))
                self.assertIn(broker, prose)
                self.assertIn(default, prose)

    def test_install_and_update_commands_require_exact_fenced_arguments(self) -> None:
        from manual_contracts import DOC_RULES, INSTALL_COMMANDS, PLUGIN_UPDATE, UPDATE_COMMANDS
        from validate_manuals import _missing_requirements

        rules = dict(DOC_RULES)
        for language in ("", "ru/"):
            self.assertLessEqual(set(INSTALL_COMMANDS), set(rules[f"docs/{language}guides/install-and-first-run.md"]))
            for path in ("adapters/install.md", "reference/plugin-publication.md"):
                self.assertLessEqual(set(PLUGIN_UPDATE), set(rules[f"docs/{language}{path}"]))
        for item in (*INSTALL_COMMANDS, *UPDATE_COMMANDS):
            with self.subTest(command=item):
                valid = f"```sh\n{item}  # user's note\n```"
                self.assertEqual(_missing_requirements("manual.md", valid, (item,)), [])
                for invalid in (
                    item,
                    f"```sh\n{item}-other\n```",
                    f"```sh\n{item} --help\n```",
                    f"```sh\n{item}#other\n```",
                    f'```sh\n{item} "#other"\n```',
                ):
                    self.assertEqual(_missing_requirements("manual.md", invalid, (item,)), [item])

    def test_comparison_and_cli_cover_current_strategy_surface(self) -> None:
        comparisons = (
            ("docs/reference/project-comparison.md", "provider-neutral execution strategy", "false acceptances"),
            (
                "docs/ru/reference/project-comparison.md",
                "нейтральная к провайдеру стратегия выполнения",
                "ложной приёмке",
            ),
        )
        for relative_path, strategy_text, quality_text in comparisons:
            with self.subTest(path=relative_path):
                text = (ROOT / relative_path).read_text(encoding="utf-8")
                self.assertIn(strategy_text, text)
                self.assertIn(quality_text, text)

        for relative_path in ("docs/reference/cli.md", "docs/ru/reference/cli.md"):
            with self.subTest(path=relative_path):
                text = (ROOT / relative_path).read_text(encoding="utf-8")
                self.assertIn("agent-lifecycle conformance", text)

    def test_reference_task_docs_cover_command_metrics_and_boundaries(self) -> None:
        for relative_path in (
            "docs/reference/reference-task-evaluation.md",
            "docs/ru/reference/reference-task-evaluation.md",
            "docs/guides/reference-task-evaluation.md",
            "docs/ru/guides/reference-task-evaluation.md",
        ):
            with self.subTest(path=relative_path):
                text = (ROOT / relative_path).read_text(encoding="utf-8")
                self.assertIn("agent-lifecycle benchmark evaluate", text)
                self.assertIn("falseAcceptanceCount", text)
                self.assertIn("benchmarks/reference-tasks/manifest.json", text)

        english = (ROOT / "docs/reference/reference-task-evaluation.md").read_text(encoding="utf-8")
        self.assertIn("`ATTESTED`, `ESTIMATED`, and `MISSING`", english)
        self.assertIn("does not call a model", english)

        russian = (ROOT / "docs/ru/reference/reference-task-evaluation.md").read_text(encoding="utf-8")
        self.assertIn("`ATTESTED`, `ESTIMATED` и `MISSING`", russian)
        self.assertIn("не вызывает модель", russian)

        for text in (english, russian):
            self.assertIn("agent-lifecycle benchmark compare", text)
            self.assertIn("agent-reference-task-comparison.v1", text)

    def test_structured_result_docs_preserve_qualification_boundaries(self) -> None:
        for relative_path in (
            "docs/reference/structured-result-qualification.md",
            "docs/ru/reference/structured-result-qualification.md",
        ):
            with self.subTest(path=relative_path):
                text = (ROOT / relative_path).read_text(encoding="utf-8")
                self.assertIn("agent-structured-result-capability.v1", text)
                self.assertIn("agent-structured-result-selection.v1", text)
                self.assertIn("agent-structured-result-validation.v1", text)
                self.assertIn("agent-structured-result-measurement.v1", text)
                self.assertIn("NO_RECOMMENDATION", text)
                self.assertIn("advisoryOnly", text)
                self.assertNotIn("response_format", text)

    def test_execution_strategy_docs_cover_simple_and_advanced_paths(self) -> None:
        for relative_path in (
            "docs/reference/execution-strategy.md",
            "docs/ru/reference/execution-strategy.md",
        ):
            with self.subTest(path=relative_path):
                text = (ROOT / relative_path).read_text(encoding="utf-8")
                self.assertIn("agent-lifecycle start --adapter codex", text)

    def test_python_package_guidance_is_synchronized(self) -> None:
        from validate_manuals import manual_links

        package_url = "https://pypi.org/project/agent-lifecycle-kit/"
        package_pins: list[str] = []
        for relative_path in (
            "README.md",
            "docs/README.md",
            "docs/ru/README.md",
            "docs/guides/install-and-first-run.md",
            "docs/ru/guides/install-and-first-run.md",
            "docs/reference/cli.md",
            "docs/ru/reference/cli.md",
        ):
            with self.subTest(path=relative_path):
                text = (ROOT / relative_path).read_text(encoding="utf-8")
                self.assertIn(package_url, manual_links(text))
                self.assertIn("Python 3.11-3.15", text)
                match = re.search(r"python -m pip install agent-lifecycle-kit==([0-9]+\.[0-9]+\.[0-9]+)", text)
                self.assertIsNotNone(match)
                package_pins.append(match.group(1))
        self.assertEqual(len(set(package_pins)), 1)

    def test_reference_boundaries_outside_the_manual_registry(self) -> None:
        # Mesh is optional in compatibility fixtures but mandatory in the source tree.
        for language, disclaimer in (
            ("", "not a task queue, daemon, model runtime or workflow controller"),
            ("ru", "не является очередью задач, daemon, средой выполнения модели"),
        ):
            root = ROOT / "docs" / language / "reference"
            for name in ("external-verification-checks", "external-tool-jobs", "security-analysis-profile"):
                path = root / f"{name}.md"
                with self.subTest(path=path):
                    text = path.read_text(encoding="utf-8")
                    self.assertNotIn("oracle", text.lower())
                    if name == "external-tool-jobs":
                        self.assertIn("CANCELLED", text)
                        self.assertIn(disclaimer, text)
            self.assertIn("CRITICAL", (root / "review-mesh.md").read_text(encoding="utf-8"))

    def test_manual_fields_require_exact_inline_key_and_value(self) -> None:
        from validate_manuals import _missing_requirements

        for name, value in (
            ("trusted", "false"),
            ("qualityFloorPreserved", "true"),
            ("usageNormalization.status", "FIXTURE_ONLY"),
            ("status", "ATTESTED"),
            ("source", "host"),
        ):
            pair = f"{name}: {value}"
            for item in (pair, f"`{pair}`"):
                with self.subTest(item=item):
                    required = (item,)
                    valid = f"`{name} :  {value}`"
                    self.assertEqual(_missing_requirements("manual.md", valid, required), [])
                    for invalid in (
                        f"`{pair}Extra`",
                        f"`other.{pair}`",
                        f"<!-- `{pair}` -->",
                        f"```text\n`{pair}`\n```",
                        "`source: core-estimate` and `status: ESTIMATED`",
                    ):
                        self.assertEqual(_missing_requirements("manual.md", invalid, required), [item])

    def test_security_docs_describe_blocked_launch_and_fail_closed_receipts(self) -> None:
        managed_sessions = [
            ROOT / "docs/reference/managed-adapter-sessions.md",
            ROOT / "docs/ru/reference/managed-adapter-sessions.md",
        ]
        for path in managed_sessions:
            with self.subTest(path=path):
                text = path.read_text(encoding="utf-8")
                self.assertIn("adapter-generic-launch-disabled", text)
                self.assertIn("WRAPPER_ONLY", text)
                self.assertIn("шаблоны" if "/docs/ru/" in path.as_posix() else "wildcard", text)

        for path in (
            ROOT / "docs/security/neutrality-contract.md",
            ROOT / "docs/ru/security/neutrality-contract.md",
        ):
            with self.subTest(path=path):
                text = path.read_text(encoding="utf-8")
                self.assertIn("readRaces", text)
                self.assertIn("pathAliasConflicts", text)

        readiness = (ROOT / "docs/reference/readiness-diagnostics.md").read_text(encoding="utf-8")
        self.assertIn("schema-validated installation facts", readiness)

    def test_russian_docs_link_to_russian_docs(self) -> None:
        for path in sorted((ROOT / "docs/ru").rglob("*.md")):
            text = path.read_text(encoding="utf-8")
            for match in re.finditer(r"\[[^\]]+\]\(([^)]+)\)", text):
                target = match.group(1).strip()
                if not target or target.startswith(("#", "http://", "https://", "mailto:")):
                    continue
                target_path = target.split("#", 1)[0]
                if not target_path:
                    continue
                resolved = (path.parent / target_path).resolve()
                self.assertTrue(
                    resolved.is_relative_to((ROOT / "docs/ru").resolve()),
                    f"{path.relative_to(ROOT)} links outside Russian locale: {target}",
                )

    def test_russian_docs_use_error_or_bug_terminology(self) -> None:
        paths = list((ROOT / "docs/ru").rglob("*.md"))
        paths.extend(
            (
                ROOT / "docs/guides/README.ru.md",
                ROOT / "docs/guides/quickstart.ru.md",
            )
        )
        for path in sorted(paths):
            with self.subTest(path=path.relative_to(ROOT)):
                text = path.read_text(encoding="utf-8").casefold()
                self.assertNotRegex(text, r"деф+ект")

    def test_cli_reference_requires_all_options_in_one_example(self) -> None:
        from validate_manuals import _missing_requirements

        command = "agent-lifecycle plan lock-create"
        options = "--review plan-review.json --repository-root . --manifest plan.manifest.json"
        for lang in ("", "ru/"):
            path = f"docs/{lang}reference/cli.md"
            with self.subTest(path=path):
                valid = f"```sh\n{command} {options}\n```"
                self.assertEqual(_missing_requirements(path, valid, (command,)), [])
                for invalid in (
                    f"{command} {options}",
                    valid.replace("--review", "--review-preflight"),
                    valid.replace("--repository-root", "other"),
                    valid.replace("--manifest", "\nagent-lifecycle plan check --manifest"),
                    valid.replace("lock-create", "check"),
                ):
                    self.assertEqual(_missing_requirements(path, invalid, (command,)), [command])

    def test_required_examples_match_tokens_in_their_own_manual(self) -> None:
        from validate_manuals import _missing_requirements

        progress = "agent-lifecycle report progress"
        start = "agent-lifecycle start --adapter <adapter-id> --file task.md"
        for language in ("", "ru/"):
            path = f"docs/{language}adapters/usage-modes.md"
            with self.subTest(path=path):
                prose = f"{start}\n{progress}\n"
                wrong = (
                    "```bash\nagent-lifecycle report progress-bridge\n" + start.replace("--file", "--text") + "\n```"
                )
                self.assertEqual(_missing_requirements(path, prose + wrong, (progress, start)), [progress, start])
                wrapped = start.replace("--adapter", "\\\n  --adapter").replace("task.md", '"task.md"')
                valid = f"```sh\n{wrapped}\n{progress} --terminal\n```"
                self.assertEqual(_missing_requirements(path, valid, (start, progress)), [])
                self.assertEqual(_missing_requirements(path, progress, (progress,)), [progress])

    def test_required_flags_belong_to_the_documented_command(self) -> None:
        from validate_manuals import DOC_RULES, _missing_requirements

        for path, items in DOC_RULES:
            for item in items:
                if item.startswith("--"):
                    with self.subTest(path=path, item=item):
                        wrong = f"{item}\n```sh\nagent-lifecycle version {item}\n```"
                        self.assertEqual(_missing_requirements(path, wrong, (item,)), [item])

    def test_flag_examples_require_exact_arguments_in_one_invocation(self) -> None:
        from validate_manuals import _missing_requirements

        for item, command in (
            ("--dialect spec-kit", "agent-lifecycle import plan --dialect spec-kitty"),
            ("--risk-profile", "agent-lifecycle workflow task-start --risk-profile-out p"),
            ("--watch", "agent-lifecycle report progress --watch-iterations 10"),
            ("--terminal", "agent-lifecycle goal view --terminal"),
            ("--terminal", "agent-lifecycle report progress --watch --terminal"),
            ("--ref vX.Y.Z", "codex plugin marketplace add other/repo --ref vX.Y.Z"),
            ("--compact", "agent-lifecycle plan verify # --compact"),
            ("--compact", "agent-lifecycle plan verify && echo --compact"),
            ("--compact", "agent-lifecycle plan verify -- --compact"),
            ("--ref vX.Y.Z", "codex plugin marketplace remove example --ref vX.Y.Z"),
            ("--include-local-artifacts", "agent-lifecycle-neutrality bootstrap --include-local-artifacts"),
        ):
            with self.subTest(command=command):
                text = f"```sh\n{command}\n```"
                self.assertEqual(_missing_requirements("manual.md", text, (item,)), [item])
        for language in ("", "ru/"):
            path = f"docs/{language}reference/planning-only-launch.md"
            split = "```sh\nagent-lifecycle start --mode plan\nagent-lifecycle start --launch\n```"
            self.assertTrue(_missing_requirements(path, split, ("--mode plan", "--launch")))
            together = "```sh\nagent-lifecycle start --launch \\\n  --mode 'plan'\n```"
            self.assertEqual(_missing_requirements(path, together, ("--mode plan", "--launch")), [])
            for override in ("--mode review", "--mode=review"):
                conflict = together.replace("'plan'", f"'plan' {override}")
                self.assertEqual(
                    _missing_requirements(path, conflict, ("--mode plan", "--launch")), ["--mode plan", "--launch"]
                )

    def test_malformed_example_preserves_document_failure_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_min_docs(root, unsupported_verified_row=False)
            for lang, invalid in (("", '"unclosed'), ("ru/", "\\")):
                relative = f"docs/{lang}adapters/managed-session-support.md"
                page = root / relative
                _write_text(
                    page, page.read_text(encoding="utf-8") + f"\n```sh\nagent-lifecycle adapter run {invalid}\n```\n"
                )
            evidence = root / "invalid.json"
            result = _run_no_check(
                "tools/release/validate_manuals.py", "--root", str(root), "--evidence", str(evidence)
            )
            self.assertNotEqual(result.returncode, 0)
            payload = json.loads(evidence.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "FAIL")
            self.assertEqual(
                [
                    item["message"]
                    for item in payload["blockers"]
                    if item["code"] == "docs-compat-required-text-missing"
                ],
                [
                    f"docs/{lang}adapters/managed-session-support.md missing: agent-lifecycle adapter run"
                    for lang in ("", "ru/")
                ],
            )

    def test_release_guides_require_fenced_validator_calls_in_both_languages(self) -> None:
        from validate_manuals import DOC_RULES, _missing_requirements

        for lang in ("", "ru/"):
            for manual in ("adapters/live-promotion-runbook.md", "guides/verified-adapter-release-checklist.md"):
                path = f"docs/{lang}{manual}"
                requirements = dict(DOC_RULES)[path]
                self.assertIn("validate_manuals.py", requirements)
                if "runbook" in path:
                    self.assertIn("validate_host_env_hygiene.py", requirements)
                for script in requirements:
                    if not script.endswith(".py"):
                        continue
                    with self.subTest(path=path, script=script):
                        self.assertTrue((ROOT / "tools/release" / script).is_file())
                        command = f"python tools/release/{script}"
                        example = f"{command} --evidence report.json"
                        for invalid in (example, f"```bash\n{command}\n```", f"```bash\n{example} --help\n```"):
                            self.assertEqual(_missing_requirements(path, invalid, (script,)), [script])

    def test_release_validator_cannot_borrow_another_commands_evidence(self) -> None:
        from validate_manuals import _missing_requirements

        path = "docs/adapters/live-promotion-runbook.md"
        script = "validate_manuals.py"
        for tail in (
            " && echo --evidence report.json",
            " --evidence && echo success",
            ";echo --evidence report.json",
            " --evidence|cat",
            " -- --evidence report.json",
            " --evidence report.json --evidence",
        ):
            with self.subTest(tail=tail):
                text = f"```bash\npython tools/release/{script}{tail}\n```"
                self.assertEqual(_missing_requirements(path, text, (script,)), [script])

    def test_docs_compat_evidence_passes_current_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "docs-compat.json"

            _run("tools/release/validate_manuals.py", "--evidence", str(evidence))

            payload = json.loads(evidence.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "PASS")
            self.assertFalse(payload["productionPromotionClaimed"])

    def test_docs_compat_rejects_unsupported_verified_current_maturity_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_min_docs(root, unsupported_verified_row=True)
            evidence = root / "docs-compat.json"

            result = _run_no_check(
                "tools/release/validate_manuals.py",
                "--root",
                str(root),
                "--evidence",
                str(evidence),
            )

            payload = json.loads(evidence.read_text(encoding="utf-8"))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(payload["status"], "FAIL")
            self.assertIn("docs-compat-verified-row", {item["code"] for item in payload["blockers"]})

    def test_docs_compat_accepts_verified_row_backed_by_live_evidence_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_min_docs(root, unsupported_verified_row=False)
            validator = "tools/release/validate_manuals.py"
            baseline = root / "baseline.json"
            _run(validator, "--root", str(root), "--evidence", str(baseline))
            self.assertEqual(json.loads(baseline.read_text(encoding="utf-8"))["status"], "PASS")
            support_matrix = root / "docs/adapters/support-matrix.md"
            support_matrix.write_text(
                support_matrix.read_text(encoding="utf-8") + "| Goose | Projection | VERIFIED | Claim |\n",
                encoding="utf-8",
            )
            unbacked = root / "unbacked.json"
            result = _run_no_check(validator, "--root", str(root), "--evidence", str(unbacked))
            self.assertNotEqual(result.returncode, 0)
            blockers = json.loads(unbacked.read_text(encoding="utf-8"))["blockers"]
            self.assertEqual({item["code"] for item in blockers}, {"docs-compat-verified-row"})
            _write_text(root / "docs/adapters/evidence/goose-live.md", "Goose live evidence.\n")
            _write_text(
                root / "docs/adapters/evidence/adapter-evidence-summary.v1.json",
                json.dumps(
                    {
                        "schemaVersion": "agent-adapter-evidence-summary-index.v1",
                        "status": "PASS",
                        "productionPromotionClaimed": False,
                        "maturityChangesClaimed": True,
                        "adapters": [
                            {
                                "adapterId": "goose",
                                "host": "goose",
                                "maturity": "VERIFIED",
                                "testedHostRange": "1.45.0",
                                "summaryPath": "docs/adapters/evidence/goose-live.md",
                                "rawEvidenceLocalOnly": True,
                                "evidenceKinds": [
                                    "live-host-conformance",
                                    "live-usage-calibration",
                                    "lifecycle-final-proof",
                                ],
                                "productionPromotionClaimed": False,
                                "publicDirectoryApprovalClaimed": False,
                            }
                        ],
                    }
                ),
            )
            evidence = root / "docs-compat.json"

            _run("tools/release/validate_manuals.py", "--root", str(root), "--evidence", str(evidence))

            payload = json.loads(evidence.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "PASS")

    def test_mesh_contract_names_cannot_be_supplied_by_examples_or_longer_names(self) -> None:
        from validate_manuals import DOC_RULES, _missing_requirements

        for language in ("", "ru/"):
            path = f"docs/{language}reference/review-mesh.md"
            required = tuple(item for doc, items in DOC_RULES if doc == path for item in items)
            text = (ROOT / path).read_text(encoding="utf-8")
            for name in ("hostIdentityHash", "modelIdentityHash", "NO_FINAL_VERDICT", "contractDigest"):
                with self.subTest(path=path, name=name):
                    changed = text.replace(f"`{name}`", f"`{name}Extra`")
                    changed += f"\n<!-- `{name}` -->\n```\n{name}\n```\n"
                    self.assertEqual(_missing_requirements(path, changed, required), [f"`{name}`"])

    def test_required_schema_names_have_a_runtime_source(self) -> None:
        from validate_manuals import DOC_RULES, SCHEMA_NAME

        from agent_lifecycle.benchmarks.contracts import STRUCTURED_RESULT_MEASUREMENT_SCHEMA
        from agent_lifecycle.contracts.review_round_schemas import FINDING_DISPOSITION_SCHEMA
        from agent_lifecycle.contracts.schemas import list_schemas
        from agent_lifecycle.host_protocol.usage_normalizers import USAGE_NORMALIZER_CONTRACT
        from agent_lifecycle.review_mesh.operator_templates import REVIEW_MESH_PREPARE_RECEIPT_SCHEMA

        known = {row["id"] for row in list_schemas()["schemas"]}
        known.update(
            {
                STRUCTURED_RESULT_MEASUREMENT_SCHEMA,
                FINDING_DISPOSITION_SCHEMA,
                USAGE_NORMALIZER_CONTRACT,
                REVIEW_MESH_PREPARE_RECEIPT_SCHEMA,
            }
        )
        for path, required in DOC_RULES:
            for item in required:
                name = item.strip("`")
                if SCHEMA_NAME.fullmatch(name):
                    self.assertIn(name, known, path)

    def test_schema_names_must_be_declared_as_exact_inline_tokens(self) -> None:
        from validate_manuals import _missing_requirements

        for lang in ("", "ru/"):
            path = f"docs/{lang}reference/project-workflow-profile.md"
            name = "agent-project-workflow-profile.v1"
            for item in (name, f"`{name}`"):
                with self.subTest(path=path, requirement=item):
                    check = (item,)
                    self.assertEqual(_missing_requirements(path, f"Profile `{name}`.", check), [])
                    for text in (
                        f"`{name}0`",
                        f"<!-- `{name}` -->",
                        f"```json\n{item}\n```",
                        f"    `{name}`",
                        f"\t`{name}`",
                        rf"\`{name}`",
                        f"> ~~~text\n> `{name}`\n> ~~~",
                    ):
                        self.assertEqual(_missing_requirements(path, text, check), [item])

    def test_public_contract_names_match_the_registry_or_delta_receipt(self) -> None:
        from validate_manuals import public_contract_tokens

        from agent_lifecycle.audit.delta import DELTA_AUDIT_VALIDATION_SCHEMA
        from agent_lifecycle.contracts.schemas import list_schemas

        registered = {row["id"] for row in list_schemas()["schemas"]}
        for lang in ("", "ru/"):
            path = ROOT / f"docs/{lang}reference/public-contracts.md"
            with self.subTest(path=path):
                tokens = public_contract_tokens(path.read_text(encoding="utf-8"))
                documented = {item[1:-1] for item in tokens if item.startswith("`agent-")}
                self.assertIn(DELTA_AUDIT_VALIDATION_SCHEMA, documented)
                self.assertFalse(documented - registered - {DELTA_AUDIT_VALIDATION_SCHEMA})

    def test_examples_and_comments_do_not_declare_public_contracts(self) -> None:
        from validate_manuals import _missing_requirements

        token = "`agent-risk-execution-profile.v1`"
        for lang in ("", "ru/"):
            path = f"docs/{lang}reference/public-contracts.md"
            for hidden in (
                f"<!--\n{token}\n-->",
                f"``use {token} for field``",
                token.replace("risk", "ri<!-- comment -->sk"),
                f"~~~\n~~~<!-- comment -->\n{token}\n~~~",
                f"````\n```\n{token}\n````",
                f"``sample\n{token}\n``",
                f"```text\n{token}\n```",
                f"~~~~\n~~~\n{token}\n~~~~",
                f"```\n{token}",
                f"`prefix {token[1:]}",
            ):
                with self.subTest(path=path, hidden=hidden):
                    self.assertEqual(_missing_requirements(path, hidden, (token,)), [token])
            self.assertEqual(_missing_requirements(path, f"- {token} (API)", (token,)), [])

    def test_docs_compat_rejects_missing_public_contract_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_min_docs(root, unsupported_verified_row=False)
            public_contracts = root / "docs/reference/public-contracts.md"
            original = public_contracts.read_text(encoding="utf-8")
            contract = "agent-risk-execution-profile.v1"
            self.assertIn(contract, original)
            public_contracts.write_text(original.replace(contract, ""), encoding="utf-8")
            evidence = root / "docs-compat.json"

            result = _run_no_check(
                "tools/release/validate_manuals.py",
                "--root",
                str(root),
                "--evidence",
                str(evidence),
            )

            payload = json.loads(evidence.read_text(encoding="utf-8"))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(payload["status"], "FAIL")
            blockers = [item for item in payload["blockers"] if item["code"] == "docs-compat-required-text-missing"]
            self.assertTrue(any("agent-risk-execution-profile.v1" in item["message"] for item in blockers))

    def test_docs_compat_rejects_versioned_feature_prose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_min_docs(root, unsupported_verified_row=False)
            _write_text(root / "docs/reference/feature.md", "Release 0.16 adds a runtime feature.\n")
            evidence = root / "docs-compat.json"

            result = _run_no_check(
                "tools/release/validate_manuals.py",
                "--root",
                str(root),
                "--evidence",
                str(evidence),
            )

            payload = json.loads(evidence.read_text(encoding="utf-8"))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(payload["status"], "FAIL")
            self.assertIn("docs-compat-versioned-feature-prose", {item["code"] for item in payload["blockers"]})

    def test_required_manual_pairs_use_explicit_locations_and_refuse_missing_translation(self) -> None:
        from validate_manuals import MANUAL_PAIRS, validate_manual_pairs

        self.assertEqual(len(MANUAL_PAIRS), 17)
        self.assertEqual(validate_manual_pairs(ROOT), [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for english, russian in MANUAL_PAIRS:
                for relative in (english, *russian):
                    _write_text(root / relative, "# Maintained manual\n")
            _write_text(root / "docs/ru/lifecycle-cookbook.md", "# Legacy navigation only\n")
            for english, russian in MANUAL_PAIRS:
                with self.subTest(english=english):
                    for relative in russian:
                        (root / relative).unlink()
                    blockers = validate_manual_pairs(root)
                    self.assertEqual(blockers, [{"code": "required-manual-missing", "alternatives": list(russian)}])
                    # Only an explicitly supported alternative restores coverage.
                    _write_text(root / "docs/ru/history" / Path(english).name, "# Historical evidence\n")
                    self.assertEqual(validate_manual_pairs(root), blockers)
                    _write_text(root / russian[-1], "# Maintained manual\n")
                    self.assertEqual(validate_manual_pairs(root), [])

    def test_qr09_exact_contradiction_refuses_despite_all_required_phrases(self) -> None:
        from validate_manuals import KNOWN_INSTRUCTION_CONTRADICTIONS, _check_doc

        # Scope matches historical QR09: single document, not publication proof.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for contradiction in KNOWN_INSTRUCTION_CONTRADICTIONS:
                with self.subTest(contradiction=contradiction):
                    _write_text(root / "manual.md", "Required safety phrase.\n" + contradiction)
                    blockers = []
                    result = _check_doc(root, "manual.md", ("Required safety phrase.",), blockers, set())
                    self.assertEqual(result["status"], "FAIL")
                    self.assertEqual({b["code"] for b in blockers}, {"docs-known-instruction-contradiction"})
            _write_text(root / "manual.md", "Required safety phrase. Missing telemetry stays null.")
            self.assertEqual(_check_doc(root, "manual.md", ("Required safety phrase.",), [], set())["status"], "PASS")

    def test_seven_new_translations_preserve_exact_fenced_commands(self) -> None:
        names = (
            "architecture/modular-controller.md",
            "architecture/release-architecture.md",
            "architecture/runner-extension-map.md",
            "architecture/runner-transition-contract.md",
            "guides/budget-reroute-policy.md",
            "guides/verified-adapter-release-checklist.md",
            "operations/retention-maintenance.md",
        )
        import re

        for name in names:
            with self.subTest(name=name):
                english = (ROOT / "docs" / name).read_text(encoding="utf-8")
                russian = (ROOT / "docs/ru" / name).read_text(encoding="utf-8")
                self.assertEqual(
                    re.findall(r"```[^\n]*\n.*?```", english, re.S), re.findall(r"```[^\n]*\n.*?```", russian, re.S)
                )
                _assert_links_resolve(ROOT / "docs/ru" / name)

    def test_finite_behavior_review_packet_has_twelve_negatives_and_positive_control(self) -> None:
        fixture = json.loads((ROOT / "tests/release/fixtures/skill-behavior-cases.json").read_text())
        cases = fixture["cases"]
        self.assertEqual(len(cases), 13)
        self.assertEqual(len({c["id"] for c in cases}), 13)
        self.assertEqual(sum(c["kind"] == "negative" for c in cases), 12)
        self.assertEqual(cases[-1]["expectedDecision"], "SHORT_PREFLIGHT")
        self.assertEqual(fixture["actualModelComparison"], "UNAVAILABLE")
        self.assertEqual(fixture["semanticReviewStatus"], "PENDING_INDEPENDENT_REVIEW")
        for case in cases:
            self.assertTrue((ROOT / case["provenance"]["source"]).is_file())
            self.assertTrue(case["invariants"])
            self.assertTrue(case["expectedDecision"])
        # This is review-input completeness, not a claim to execute arbitrary AI behavior.


def _section(text: str, heading: str) -> str:
    lines = text.splitlines()
    try:
        start = lines.index(heading) + 1
    except ValueError:
        return ""
    end = len(lines)
    for index in range(start, len(lines)):
        if lines[index].startswith("## "):
            end = index
            break
    return "\n".join(lines[start:end]).strip()


def _run(script: str, *args: str) -> None:
    subprocess.run([sys.executable, script, *args], cwd=ROOT, check=True)


def _run_no_check(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, script, *args], cwd=ROOT, check=False, text=True, capture_output=True)


def _assert_links_resolve(path: Path, root: Path = ROOT) -> None:
    missing = []
    for match in re.finditer(r"\[[^\]]*\]\(([^)]+)\)", path.read_text(encoding="utf-8")):
        target = match.group(1).strip()
        link = urlsplit(target)
        if link.scheme in {"https", "http", "mailto"} or not link.path:
            continue
        resolved = (path.parent / unquote(link.path)).resolve()
        if link.scheme or link.netloc or not resolved.is_relative_to(root) or not resolved.exists():
            missing.append(target)
    if missing:
        raise AssertionError(f"{path.relative_to(root).as_posix()} has invalid links: {missing}")


def _copy_manual_inputs(root: Path) -> None:
    from validate_manuals import DOC_RULES, MANUAL_PAIRS

    for descriptor in (ROOT / "adapters").glob("*/adapter.descriptor.json"):
        _write_text(root / descriptor.relative_to(ROOT), descriptor.read_text(encoding="utf-8"))
    declared = {path for path, _required in DOC_RULES}
    declared.update(english for english, _russian in MANUAL_PAIRS)
    declared.update(path for _english, paths in MANUAL_PAIRS for path in paths)

    for relative in sorted(declared):
        if (
            relative == "docs/adapters/support-matrix.md"
            or relative.startswith("docs/adapters/evidence/")
            or not relative.endswith(".md")
        ):
            continue
        _write_text(root / relative, (ROOT / relative).read_text(encoding="utf-8"))


def _write_min_docs(root: Path, *, unsupported_verified_row: bool) -> None:
    _copy_manual_inputs(root)
    cursor_maturity = "VERIFIED" if unsupported_verified_row else "EXPERIMENTAL"
    _write_text(
        root / "docs/adapters/support-matrix.md",
        "This matrix is the authoritative source-tree support claim.\n"
        "Codex CLI 0.6.0 live evidence.\n"
        "Claude Code 0.5.0 live evidence.\n"
        "OpenCode Host-Local Live Evidence.\n"
        "Hermes Host-Local Live Evidence.\n"
        "Qwen Code Host-Local Live Evidence.\n"
        "Cursor. Gemini CLI. Goose. Grok Build. Kimi Code. OpenInterpreter. Pi.\n"
        "`adapter-event-stream`.\n"
        "`agent-adapter-event-stream-receipt.v1`.\n"
        "`usageNormalization.status: FIXTURE_ONLY`. Host-local token accounting.\n"
        "| Codex | Projection | VERIFIED | Claim |\n"
        "| Claude Code | Projection | VERIFIED | Claim |\n"
        "| OpenCode | Projection | VERIFIED | Claim |\n"
        "| Hermes | Projection | VERIFIED | Claim |\n"
        "| Qwen Code | Projection | VERIFIED | Claim |\n"
        f"| Cursor | Projection | {cursor_maturity} | Claim |\n",
    )
    for host in (
        "claude",
        "codex",
        "cursor",
        "gemini-cli",
        "goose",
        "grok-build",
        "hermes",
        "kimi-code",
        "opencode",
        "openinterpreter",
        "pi",
        "qwen-code",
    ):
        adapter_doc = (
            "This adapter is `VERIFIED` for Codex CLI 0.145.0; live conformance exists for the tested host range.\n"
            if host == "codex"
            else (
                "This adapter is `VERIFIED` for Claude Code 2.1.220; live conformance exists for "
                "the tested host range.\n"
            )
            if host == "claude"
            else "This adapter is `VERIFIED` for Goose `1.45.0`; live conformance exists for the tested host range.\n"
            if host == "goose"
            else (
                "This adapter is `VERIFIED` for OpenCode CLI `1.18.9`; live conformance exists "
                "for the tested host range.\n"
            )
            if host == "opencode"
            else (
                "This adapter is `VERIFIED` for Hermes Agent `v0.19.0`; live conformance exists "
                "for the tested host range.\n"
            )
            if host == "hermes"
            else (
                "This adapter is `VERIFIED` for Qwen Code `0.21.0`; live conformance exists for "
                "the tested host range.\n"
            )
            if host == "qwen-code"
            else (
                "This adapter remains `EXPERIMENTAL`; probe and live conformance evidence are "
                "required before promotion.\n"
            )
            if host == "grok-build"
            else "This adapter remains `EXPERIMENTAL` until live conformance evidence exists.\n"
        )
        _write_text(
            root / f"docs/adapters/{host}.md",
            adapter_doc
            + f"agent-lifecycle start --adapter {host} --file task.md.\n"
            + "[Usage modes](usage-modes.md).\n"
            + (
                "agent-workflow-orchestrator. Follow the full ALK lifecycle.\n"
                if host in {"claude", "codex", "cursor", "gemini-cli", "hermes", "kimi-code", "opencode", "pi"}
                else "The command creates ALK intake for the task.\n"
            ),
        )


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
