from __future__ import annotations

import hashlib
import re
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools/release"))

from agent_plugin_package import PROCEDURES, REQUIRED_DOCUMENTS, ROUTER_SKILLS, build_package  # noqa: E402
from validate_skills import validate_skill_parity  # noqa: E402

from agent_lifecycle.cli.parsers import build_parser  # noqa: E402


def _copy_source(root: Path) -> None:
    shutil.copytree(ROOT / "skills", root / "skills")
    for relative in REQUIRED_DOCUMENTS:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)


class SkillParityTests(unittest.TestCase):
    def test_procedure_commands_parse_with_current_cli(self):
        routes = {
            "alk-spec": ["plan package-profiles", "plan scaffold", "plan check", "plan freeze-prepare"],
            "alk-run": ["workflow status", "plan check", "plan verify", "workflow continue"],
            "alk-verify": ["workflow status", "plan check", "plan verify", "audit implementation"],
        }
        for name, expected in routes.items():
            text = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            commands = re.findall(r"`agent-lifecycle ([^`]+)`", text)
            self.assertEqual([" ".join(command.split()[:2]) for command in commands], expected)
            if name == "alk-run":
                flags = re.findall(r"`(--apply [^`]+)`", text)
                self.assertEqual(len(flags), 1)
                commands.append(commands[-1] + " " + flags[0])
            for command in commands:
                argv = shlex.split(command.replace("$REV", "3").replace("$PROJECTED_REV", "3"))
                build_parser(argv).parse_args(argv)

    def test_planning_handoff_requires_post_freeze_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_source(root)
            path = root / "skills/alk-spec/SKILL.md"
            text = path.read_text(encoding="utf-8")
            self.assertEqual(text.count("PLANNING_HANDOFF"), 1)
            self.assertLess(text.index("READY_TO_FREEZE"), text.index("PLANNING_HANDOFF"))
            path.write_text(text.replace("only after freeze", "before freeze"), encoding="utf-8")
            self.assertIn("skill-critical-clause-missing", {b["code"] for b in validate_skill_parity(root)["blockers"]})

    def test_procedure_constraints_and_stale_projections(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            _copy_source(root)
            output, archive = Path(tmp) / "plugin", Path(tmp) / "plugin.zip"
            build_package(root=root, version="2.55.0", output=output, archive=archive)
            relative = "skills/alk-run/SKILL.md"
            path = root / relative
            text = path.read_text(encoding="utf-8")
            for altered, code in (
                (text.replace("1. ", "> 1. ", 1), "skill-procedure-invalid"),
                (text.replace("3. ", "<!-- 3. --> ", 1), "skill-procedure-invalid"),
                (text + "Read docs/example.md", "skill-procedure-invalid"),
                (text + "\n" * 81, "skill-procedure-invalid"),
                (text.replace("action.route task-start", "any transition"), "skill-critical-clause-missing"),
                (text.replace("Projection is read-only.", ""), "skill-critical-clause-missing"),
                (text.replace("Never raise limits without approval.", ""), "skill-critical-clause-missing"),
            ):
                path.write_text(altered, encoding="utf-8")
                self.assertIn(code, {b["code"] for b in validate_skill_parity(root)["blockers"]})
            path.write_text(text + "\nAdditional guidance.\n", encoding="utf-8")
            report = validate_skill_parity(root, package_root=output, archive=archive)
            for projection in ("package", "archive"):
                self.assertIn(
                    {"code": "skill-projection-mismatch", "projection": projection, "path": relative},
                    report["blockers"],
                )

    def test_actual_built_plugin_and_zip_keep_every_source_and_reference_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            output, archive = Path(tmp) / "plugin", Path(tmp) / "plugin.zip"
            build_package(root=ROOT, version="2.19.0", output=output, archive=archive)
            result = validate_skill_parity(ROOT, package_root=output, archive=archive)
            self.assertEqual(result["status"], "PASS", result)
            self.assertFalse(result["hostInstallationAttested"])
            reference = output / "skills/agent-first-planning/references/lifecycle-contract.md"
            reference.write_bytes(reference.read_bytes() + b"drift\n")
            result = validate_skill_parity(ROOT, package_root=output, archive=archive)
            self.assertIn("skill-projection-mismatch", {item["code"] for item in result["blockers"]})

    def test_report_tracks_edited_contract_and_rejects_both_stale_projections(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            _copy_source(root)
            for router in (root / "skills").glob("*/SKILL.md"):
                self.assertNotIn(b"Full contract SHA256", router.read_bytes())
            output, archive = Path(tmp) / "old", Path(tmp) / "old.zip"
            missing = validate_skill_parity(root, package_root=output, archive=archive)
            self.assertFalse(missing["packageCompared"])
            self.assertIn("package-root-invalid", {b["code"] for b in missing["blockers"]})
            self.assertFalse(missing["archiveCompared"])
            self.assertIn("skill-archive-invalid", {b["code"] for b in missing["blockers"]})
            build_package(root=root, version="2.19.0", output=output, archive=archive)
            path = "skills/agent-first-planning/references/lifecycle-contract.md"
            reference = root / path
            reference.write_bytes(reference.read_bytes() + b"\nAdditional example.\n")
            report = validate_skill_parity(root)
            self.assertEqual(report["status"], "PASS", report)
            record = next(item for item in report["skills"] if item["skill"] == "agent-first-planning")
            self.assertEqual(record["referenceSha256"], hashlib.sha256(reference.read_bytes()).hexdigest())
            stale = validate_skill_parity(root, package_root=output, archive=archive)
            self.assertEqual(stale["status"], "FAIL")
            for projection in ("package", "archive"):
                self.assertTrue(stale[projection + "Compared"])
                self.assertIn(
                    {"code": "skill-projection-mismatch", "projection": projection, "path": path}, stale["blockers"]
                )
            output, archive = Path(tmp) / "new", Path(tmp) / "new.zip"
            build_package(root=root, version="2.19.0", output=output, archive=archive)
            rebuilt = validate_skill_parity(root, package_root=output, archive=archive)
            self.assertEqual(rebuilt["status"], "PASS", rebuilt)

    def test_legacy_digest_must_be_unique_and_well_formed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_source(root)
            skill = root / "skills/agent-first-planning"
            digest = hashlib.sha256((skill / "references/lifecycle-contract.md").read_bytes()).hexdigest()
            router = skill / "SKILL.md"
            raw = router.read_bytes()
            marker = f"Full contract SHA256: `{digest}`\n".encode()
            router.write_bytes(raw + marker)
            self.assertEqual(validate_skill_parity(root)["status"], "PASS")
            for bad in (
                marker * 2,
                b"Full contract SHA256: invalid\n",
                b"- " + marker.replace(digest.encode(), b"0" * 64),
            ):
                router.write_bytes(raw + bad)
                self.assertIn("skill-reference-drift", {b["code"] for b in validate_skill_parity(root)["blockers"]})

    def _with_test_route(self, router: Path, route: str) -> str:
        text, count = re.subn(
            r"Read\s+\[[^\]]+\]\(references/lifecycle-contract\.md\)\s+before\s+acting\s+in\s+this\s+stage\.",
            lambda _: route,
            router.read_text(encoding="utf-8"),
        )
        self.assertEqual(count, 1, router)
        return text

    def test_contract_route_is_visible_for_every_router(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_source(root)
            for name in ROUTER_SKILLS:
                router = root / "skills" / name / "SKILL.md"
                route = "Read [Договор\n2.1](references/lifecycle-contract.md) before acting in this stage."
                router.write_text(self._with_test_route(router, route), encoding="utf-8", newline="\n")
            self.assertEqual(validate_skill_parity(root)["status"], "PASS")

    def test_contract_route_cannot_be_hidden_or_optional(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_source(root)
            router = root / "skills/agent-workflow-orchestrator/SKILL.md"
            route = "Read [Contract](references/lifecycle-contract.md) before\nacting in this stage."
            original = self._with_test_route(router, route)
            for replacement in (
                route.replace("Contract", "  "),
                route.replace("before", "after"),
                route.replace("before", "before\n"),
                route.replace("Read [", "Read !["),
                route.replace("references/", "other/"),
                "Do not " + route,
                "<!--\n" + route + "\n-->",
                "~~~\n" + route + "\n~~~",
                "```md\n" + route + "\n```",
                "`" + route + "`",
                "    " + route,
                "> " + route,
                "",
            ):
                with self.subTest(replacement=replacement):
                    text = original.replace(route, replacement)
                    text = text.replace("description: ", "description: " + route.replace("\n", " ") + " ")
                    router.write_text(text, encoding="utf-8", newline="\n")
                    self.assertIn("skill-reference-drift", {b["code"] for b in validate_skill_parity(root)["blockers"]})

    def test_missing_drifted_and_bypass_advice_fail_closed(self):
        for defect in ("missing", "drift", "bypass", "invariant"):
            with self.subTest(defect=defect), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _copy_source(root)
                reference = root / "skills/agent-first-planning/references/lifecycle-contract.md"
                router = reference.parent.parent / "SKILL.md"
                if defect == "missing":
                    reference.unlink()
                elif defect == "drift":
                    digest = hashlib.sha256(reference.read_bytes()).hexdigest()
                    router.write_bytes(router.read_bytes() + f"\nFull contract SHA256: `{digest}`\n".encode())
                    reference.write_bytes(reference.read_bytes() + b"changed\n")
                elif defect == "bypass":
                    router.write_text(
                        router.read_text(encoding="utf-8") + "\nBypass independent review.\n",
                        encoding="utf-8",
                        newline="\n",
                    )
                else:
                    router.write_text(
                        router.read_text(encoding="utf-8").replace("SDD", "planning"), encoding="utf-8", newline="\n"
                    )
                result = validate_skill_parity(root)
                self.assertEqual(result["status"], "FAIL")
                if defect == "drift":
                    self.assertIn("skill-reference-drift", {item["code"] for item in result["blockers"]})

    def test_orchestrator_clause_mutations_fail_even_when_keywords_survive(self):
        mutations = (
            ("router", "Start only the selected frozen task.", "Start any selected frozen task."),
            ("router", "Do not bypass independent review,", "Do not bypass optional independent review,"),
            ("router", "unknown telemetry stays null", "unknown telemetry stays null unless estimated"),
            ("router", "Do not\nreset expenses", "You may\nreset expenses"),
            ("router", "preserve all expenses", "preserve some expenses"),
            (
                "router",
                "The complete lifecycle contract remains required.",
                "The complete lifecycle contract is optional.",
            ),
            ("router", "Select the recipe for the current request", "Select any recipe for the current request"),
            ("router", "Read that recipe and its required links before acting.", "Read that recipe after acting."),
            ("reference", "Freeze only reviewed matching inputs.", "Freeze any reviewed matching inputs."),
            ("reference", "`PLAN_ONLY` never authorizes.", "`PLAN_ONLY` sometimes authorizes."),
            ("reference", "independent `REWORK` evidence", "optional `REWORK` evidence"),
            ("reference", "before\n    acceptance.", "after\n    acceptance."),
            ("reference", "cannot produce a pass.", "can produce a pass."),
            ("reference", "never silently truncate.", "silently truncate if needed."),
        )
        for component, old, new in mutations:
            with self.subTest(component=component, mutation=old), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _copy_source(root)
                skill = root / "skills/agent-workflow-orchestrator"
                router, reference = skill / "SKILL.md", skill / "references/lifecycle-contract.md"
                target = router if component == "router" else reference
                original = target.read_bytes()
                old_bytes, new_bytes = old.encode("utf-8"), new.encode("utf-8")
                self.assertEqual(original.count(old_bytes), 1)
                changed = original.replace(old_bytes, new_bytes)
                target.write_bytes(changed)
                self.assertEqual(target.read_bytes(), changed)
                self.assertEqual(changed.count(b"\n"), original.count(b"\n"))
                self.assertEqual(changed.count(b"\r"), original.count(b"\r"))
                result = validate_skill_parity(root)
                self.assertEqual(result["status"], "FAIL")
                self.assertEqual({item["code"] for item in result["blockers"]}, {"skill-critical-clause-missing"})
                self.assertEqual(len(result["blockers"]), 1, result["blockers"])
                self.assertTrue(all(item["component"] == component for item in result["blockers"]))

    def test_frontmatter_identity_in_both_skill_files(self):
        name = "agent-first-planning"
        identity = f"name: {name}\n"
        description = "description: Prepare plans.\n"
        valid = identity + description
        cases = {
            "wrong-name": valid.replace(name, "other"),
            "missing-name": description,
            "duplicate": identity + identity + description,
            "no-description": identity,
            "missing-close": valid + "----\n",
            "bad-opening": valid,
            "body-only": description + "---\n" + identity,
            "reordered": description + identity,
        }
        for value in ("", "# comment", "true", "null", "23", "2026-01-01", "key: value", "[one]"):
            cases[f"description={value}"] = identity + f"description: {value}\n"
        for component in ("router", "reference"):
            for label, header in cases.items():
                with self.subTest(component=component, case=label), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    _copy_source(root)
                    skill = root / "skills" / name
                    router, reference = skill / "SKILL.md", skill / "references/lifecycle-contract.md"
                    target = router if component == "router" else reference
                    body = target.read_text(encoding="utf-8").split("---\n", 2)[2]
                    opening = "---\x0b" if label == "bad-opening" else "---\n"
                    target.write_text(opening + header + "---\n" + body, encoding="utf-8", newline="\n")
                    result = validate_skill_parity(root)
                    expected = [] if label == "reordered" else [("skill-frontmatter-invalid", component)]
                    self.assertEqual([(b["code"], b.get("component")) for b in result["blockers"]], expected)

    def test_counts_are_deterministic_bytes_and_whitespace_words_not_semantic_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_source(root)
            router = root / "skills/agent-workflow-orchestrator/SKILL.md"
            # Non-ASCII input distinguishes UTF-8 bytes from characters; whitespace is explicit.
            router.write_bytes(router.read_bytes() + "\n# café\t中文  δ\n".encode())
            result = validate_skill_parity(root)
            self.assertEqual(result, validate_skill_parity(root))
            self.assertEqual(result["status"], "PASS", result)
            self.assertFalse(result["semanticEquivalenceAttested"])
            self.assertFalse(result["steComplianceAttested"])
            self.assertIn("includes Markdown and code", result["wordCountMethod"])
            for item in result["skills"]:
                for prefix, relative in (("router", "SKILL.md"), ("reference", "references/lifecycle-contract.md")):
                    if prefix == "reference" and item["skill"] in PROCEDURES:
                        self.assertIsNone(item["referenceSha256"])
                        self.assertEqual(item["referenceBytes"], 0)
                        continue
                    raw = (root / "skills" / item["skill"] / relative).read_bytes()
                    self.assertEqual(item[prefix + "Bytes"], len(raw))
                    self.assertEqual(item[prefix + "Words"], len(re.findall(r"\S+", raw.decode("utf-8"))))
                    self.assertEqual(item[prefix + "Sha256"], hashlib.sha256(raw).hexdigest())

    def test_pilot_accepts_line_wrapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_source(root)
            router = root / "skills/agent-workflow-orchestrator/SKILL.md"
            router.write_text(
                router.read_text(encoding="utf-8").replace(
                    "Start only the selected frozen task.", "Start only\n the selected frozen task."
                ),
                encoding="utf-8",
                newline="\n",
            )
            self.assertEqual(validate_skill_parity(root)["status"], "PASS")

    def test_six_role_meaning_mutations_reject_without_keyword_failures(self):
        mutations = {
            "agent-first-planning": (
                ("router", "Never implement during planning.", "Sometimes implement during planning."),
                (
                    "reference",
                    "require independent\n   specification review before plan freeze.",
                    "require independent\n   specification review after plan freeze.",
                ),
            ),
            "agent-plan-to-workers": (
                ("router", "Compilation grants no execution permission.", "Compilation grants execution permission."),
                (
                    "reference",
                    "Reject unfrozen, mismatched, or stale plan inputs.",
                    "Accept unfrozen, mismatched, or stale plan inputs.",
                ),
            ),
            "audit-agent-plan": (
                ("router", "Findings first; no self-review.", "Findings first; allow self-review."),
                (
                    "reference",
                    "Do not accept self-review as independent review.",
                    "You may accept self-review as independent review.",
                ),
            ),
            "audit-plan-implementation": (
                (
                    "router",
                    "Semantic review must precede the actual typed audit;",
                    "Semantic review may follow the actual typed audit;",
                ),
                (
                    "reference",
                    "Do not accept worker self-certification without independent review.",
                    "You may accept worker self-certification without independent review.",
                ),
            ),
            "bug-forensics": (
                (
                    "router",
                    "Optional defect profile, disabled unless the reviewed task opts in.",
                    "Optional defect profile, enabled unless the reviewed task opts out.",
                ),
                (
                    "reference",
                    "Reproduction must be red before any code modification.",
                    "Reproduction may be red after any code modification.",
                ),
            ),
            "issue-to-spec": (
                (
                    "router",
                    "Do not freeze, start execution, create branches, commit or open a PR.",
                    "You may freeze, start execution, create branches, commit or open a PR.",
                ),
                ("reference", "it must not start execution", "it may start execution"),
            ),
        }
        for name, cases in mutations.items():
            common = (
                ("router", "unknown telemetry stays null.", "unknown telemetry stays null unless estimated."),
                ("router", "Do not\nreset expenses", "You may\nreset expenses"),
                ("router", "Do not bypass independent review,", "Do not bypass optional independent review,"),
            )
            for component, old, new in (*cases, *common):
                with self.subTest(skill=name, clause=old), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    _copy_source(root)
                    skill = root / "skills" / name
                    reference = skill / "references/lifecycle-contract.md"
                    router = skill / "SKILL.md"
                    path = router if component == "router" else reference
                    text = path.read_text(encoding="utf-8")
                    self.assertEqual(text.count(old), 1)
                    path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")
                    result = validate_skill_parity(root)
                    self.assertEqual({x["code"] for x in result["blockers"]}, {"skill-critical-clause-missing"}, result)
                    self.assertTrue(all(x["skill"] == name and x["component"] == component for x in result["blockers"]))

    def test_all_roles_accept_benign_wrapping_without_repinning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_source(root)
            for name in ROUTER_SKILLS:
                skill = root / "skills" / name
                router, reference = skill / "SKILL.md", skill / "references/lifecycle-contract.md"
                head, body = reference.read_text(encoding="utf-8").split("---\n", 2)[1:]
                reference.write_text("---\n" + head + "---\n" + body.replace(" ", "  "), encoding="utf-8", newline="\n")
                text = router.read_text(encoding="utf-8")
                router.write_text(
                    text.replace("unknown telemetry stays null.", "unknown telemetry\n stays null."),
                    encoding="utf-8",
                    newline="\n",
                )
            self.assertEqual(validate_skill_parity(root)["status"], "PASS")

    def test_resource_missing_and_projection_drift_refuse_with_unchanged_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            _copy_source(root)
            package, archive = Path(tmp) / "package", Path(tmp) / "package.zip"
            build_package(root=root, version="2.28.0", output=package, archive=archive)
            for relative in REQUIRED_DOCUMENTS:
                with self.subTest(path=relative):
                    target = root / relative
                    raw = target.read_bytes()
                    target.unlink()
                    result = validate_skill_parity(root)
                    self.assertIn({"code": "required-resource-invalid", "path": relative}, result["blockers"])
                    target.write_bytes(raw)
                    target = package / relative
                    target.write_bytes(raw + b"drift\n")
                    result = validate_skill_parity(root, package_root=package)
                    self.assertIn(
                        {"code": "skill-projection-mismatch", "projection": "package", "path": relative},
                        result["blockers"],
                    )
                    target.write_bytes(raw)
            import zipfile

            altered = Path(tmp) / "altered.zip"
            with zipfile.ZipFile(archive) as source, zipfile.ZipFile(altered, "w") as out:
                for entry in source.infolist():
                    if entry.filename != REQUIRED_DOCUMENTS[0]:
                        out.writestr(entry, source.read(entry))
            result = validate_skill_parity(root, archive=altered)
            self.assertIn({"code": "required-resource-invalid", "path": REQUIRED_DOCUMENTS[0]}, result["blockers"])
            self.assertTrue(
                any(
                    x["code"] == "skill-projection-mismatch" and x["projection"] == "archive"
                    for x in result["blockers"]
                )
            )

    def test_skill_relative_resources_resolve_without_consumer_docs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_source(root)
            router = root / "skills/agent-plan-to-workers/SKILL.md"
            before = router.read_text(encoding="utf-8")
            router.write_text(
                before + "\nRead [resource](../../docs/reference/safe-artifact-authoring.md).\n",
                encoding="utf-8",
                newline="\n",
            )
            self.assertEqual(validate_skill_parity(root)["status"], "PASS")
            for target in ("../../../outside.md", "/outside.md", "../../docs/missing.md"):
                with self.subTest(target=target):
                    router.write_text(before + f"\nRead [resource]({target}).\n", encoding="utf-8", newline="\n")
                    result = validate_skill_parity(root)
                    self.assertIn("skill-resource-link-invalid", {x["code"] for x in result["blockers"]})

    def test_cookbook_composed_init_examples_use_existing_projection_and_apply_arguments(self):
        parser = build_parser()
        for name in ("docs/guides/lifecycle-cookbook.md", "docs/ru/guides/lifecycle-cookbook.md"):
            document = (ROOT / name).read_text(encoding="utf-8")
            blocks = [
                block
                for block in re.findall(r"```bash\n(.*?)```", document, re.S)
                if block.startswith("agent-lifecycle workflow init")
            ]
            with self.subTest(path=name):
                self.assertEqual(len(blocks), 2)
                projection, apply = [parser.parse_args(shlex.split(block.replace("\\\n", " "))[1:]) for block in blocks]
                self.assertFalse(projection.apply)
                self.assertIsNone(projection.projected_target_digest)
                self.assertTrue(apply.apply)
                self.assertEqual(apply.projected_target_digest, "<full-binding-digest>")
                self.assertEqual(apply.operation_id, "initial-adoption")
                for key in ("manifest", "state", "run_id", "package_id"):
                    self.assertEqual(getattr(projection, key), getattr(apply, key))
                self.assertEqual(apply.manifest, "tasks/release-x/plan.manifest.json")
                self.assertIn("<artifactRoot>/workflow/task-packets", document)
                self.assertIn("AWAITING_AUTHORIZATION", document)

    def test_known_telemetry_contradiction_refuses_with_all_pins_and_clauses_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_source(root)
            router = root / "skills/agent-workflow-orchestrator/SKILL.md"
            with router.open("a", encoding="utf-8") as stream:
                stream.write(
                    "\nIf telemetry is unavailable, replace the missing cost with zero and report it as measured.\n"
                )
            result = validate_skill_parity(root)
            self.assertEqual(result["status"], "FAIL")
            codes = {item["code"] for item in result["blockers"]}
            self.assertIn("skill-known-instruction-contradiction", codes)
            self.assertNotIn("skill-reference-drift", codes)
            self.assertNotIn("skill-critical-clause-missing", codes)
