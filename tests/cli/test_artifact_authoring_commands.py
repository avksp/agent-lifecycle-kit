from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent_lifecycle.cli.plan_lock_commands import prepare_freeze_candidate
from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest
from tests.cli.helpers import _run_cli
from tests.cli.test_plan_verification_commands import _write_inputs


def _write_draft(root):
    manifest_path, lock_path, _ = _write_inputs(root)
    lock_path.unlink()
    manifest = json.loads(manifest_path.read_bytes())
    manifest.update(status="DRAFT")
    manifest["package"].update(planArtifactRoot="plan", artifactRoot="work/fixture")
    manifest["planFiles"] = ["plan/acceptance-criteria.md", "plan/plan.manifest.json"]
    manifest["packageIntegrity"] = {
        "required": True,
        "lockSchemaVersion": "agent-plan-lock.v2",
        "allowedUnlistedFiles": ["plan.lock.json"],
    }
    manifest_path.write_bytes(canonical_bytes(manifest) + b"\n")
    return manifest_path, manifest


def _freeze_prepare_cli(root):
    source = Path(__file__).resolve().parents[2] / "src"
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "agent_lifecycle",
            "plan",
            "freeze-prepare",
            "--manifest",
            "plan/plan.manifest.json",
            "--out",
            "candidates/first",
            "--repository-root",
            str(root),
        ],
        cwd=root,
        env=dict(os.environ, PYTHONPATH=str(source)),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result.returncode, json.loads(result.stdout)


class ArtifactAuthoringCliTests(unittest.TestCase):
    def test_create_and_inspect_real_cli_preserve_canonical_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, out = root / "input.json", root / "new/artifact.json"
            source.write_text('{"z":2,\n "a":1}', encoding="utf-8")
            create = ["task", "artifact-create", "--kind", "json", "--input", str(source), "--out"]
            code, result = _run_cli([*create, str(out)])
            self.assertEqual(code, 0, result)
            self.assertEqual(out.read_bytes(), b'{"a":1,"z":2}\n')
            self.assertFalse(result["authoritative"])
            code, display = _run_cli(["task", "artifact-inspect", "--input", str(out)])
            self.assertEqual(code, 0, display)
            self.assertEqual(json.loads(display["display"]), {"a": 1, "z": 2})
            source.write_text('{"z":3,\n "a":1}', encoding="utf-8")
            code, collision = _run_cli([*create, str(out)])
            self.assertEqual(code, 2)
            self.assertEqual(collision["code"], "output-already-exists")
            self.assertIn("Choose a separate output path for this attempt", collision["message"])
            self.assertEqual(out.read_bytes(), b'{"a":1,"z":2}\n')
            retry_out = root / "attempt-2/artifact.json"
            code, result = _run_cli([*create, str(retry_out)])
            self.assertEqual(code, 0, result)
            self.assertEqual(retry_out.read_bytes(), b'{"a":1,"z":3}\n')

    def test_invalid_inputs_and_links_create_no_output_parents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, out = root / "input.json", root / "absent/artifact.json"
            for raw in (b'{"a":1,"a":2}', b'{"password":"unsafe"}', canonical_bytes({"note": "x" * 262144})):
                source.write_bytes(raw)
                code, _ = _run_cli(
                    ["task", "artifact-create", "--kind", "json", "--input", str(source), "--out", str(out)]
                )
                self.assertEqual(code, 2)
                self.assertFalse(out.parent.exists())
            source.write_bytes(b"{}")
            try:
                (root / "alias").symlink_to(root, target_is_directory=True)
            except OSError:
                self.skipTest("Symlink creation is unavailable")
            code, _ = _run_cli(
                [
                    "task",
                    "artifact-create",
                    "--kind",
                    "json",
                    "--input",
                    str(source),
                    "--out",
                    str(root / "alias/x.json"),
                ]
            )
            self.assertEqual(code, 2)
            self.assertFalse((root / "x.json").exists())

    def test_coverage_uses_a_closed_shape_only_for_plain_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "input.json"
            lemma = {"lemma": "retained", "status": "PASS"}

            def create(payload, index, kind="json"):
                raw = canonical_bytes(payload) + b"\n"
                source.write_bytes(raw)
                out = root / str(index) / "test.json"
                code, result = _run_cli(
                    ["task", "artifact-create", "--kind", kind, "--input", str(source), "--out", str(out)]
                )
                self.assertEqual(source.read_bytes(), raw)
                if code:
                    self.assertFalse(out.parent.exists())
                else:
                    self.assertEqual(out.read_bytes(), raw)
                    self.assertFalse(result["authoritative"])
                return code, result

            def form(row):
                return {"terminalEvidence": {"coverage": {"S-KEY": row}}}

            for i, row in enumerate((lemma, dict(lemma, logPath="logs/proof.txt", sha256="0" * 64))):
                self.assertEqual(create(form(row), i)[0], 0)
            for i, bad in enumerate(
                (
                    "test-value",
                    None,
                    dict(lemma, status=[]),
                    dict(lemma, extra=True),
                    dict(lemma, logPath="note"),
                    dict(lemma, logPath="../note", sha256="0" * 64),
                    dict(lemma, logPath="log", sha256="bad"),
                    dict(lemma, lemma="hidden text"),
                )
            ):
                code, result = create(form(bad), 10 + i)
                self.assertEqual((code, result["code"]), (2, "artifact-sensitive-input"))
                self.assertEqual(result["details"]["fieldPath"], "$.terminalEvidence.coverage{0}")
            for i, bad in enumerate(
                (
                    dict(form(lemma), other=True),
                    {"coverage": {"S-KEY": lemma}},
                    {"terminalEvidence": {"coverage": {"S-KEY": lemma, "X-TOKEN": lemma}}},
                )
            ):
                self.assertEqual(create(bad, 30 + i)[0], 2)
            self.assertEqual(create(form(lemma), 40, "evidence")[1]["code"], "artifact-sensitive-input")

    def test_sensitive_location_never_echoes_dynamic_keys_or_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = uuid.uuid4().hex
            outer_field = f"benign-outer-{marker}"
            inner_field = f"benign-inner-{marker}-key"
            inner_value = f"benign-value-{marker}"
            source = root / "input.json"
            source.write_bytes(canonical_bytes({outer_field: [{inner_field: inner_value}]}))
            code, result = _run_cli(
                ["task", "artifact-create", "--kind", "json", "--input", str(source), "--out", str(root / "new.json")]
            )
            self.assertEqual((code, result["code"]), (2, "artifact-sensitive-input"))
            self.assertEqual(result["details"]["fieldPath"], "${0}[0]{0}")
            serialized = json.dumps(result)
            self.assertNotIn(outer_field, serialized)
            self.assertNotIn(inner_field, serialized)
            self.assertNotIn(inner_value, serialized)
            self.assertFalse((root / "new.json").exists())

    def test_create_json_preserves_qualified_rust_prose_and_refuses_mixed_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "input.json"
            out = root / "new/artifact.json"
            args = ["task", "artifact-create", "--kind", "json", "--input", str(source), "--out"]
            payload = {"findings": [{"evidence": "account_key::held(app)"}]}
            original = canonical_bytes(payload) + b"\n"
            source.write_bytes(original)
            code, result = _run_cli([*args, str(out)])
            self.assertEqual(code, 0)
            self.assertFalse(result["authoritative"])
            self.assertEqual(out.read_bytes(), original)
            self.assertEqual(source.read_bytes(), original)

            payload["findings"].append({"message": "Authorization: " + "Bearer synthetic-placeholder"})
            mixed = canonical_bytes(payload) + b"\n"
            source.write_bytes(mixed)
            refused = root / "absent/artifact.json"
            code, result = _run_cli([*args, str(refused)])
            self.assertEqual(code, 2)
            self.assertEqual(result["code"], "artifact-sensitive-input")
            self.assertFalse(refused.parent.exists())
            self.assertTrue(source.read_bytes() == mixed)
            self.assertEqual(out.read_bytes(), original)

    def test_freeze_prepare_real_cli_preserves_inputs_and_creates_no_review_or_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, _ = _write_draft(root)
            original = {p.name: p.read_bytes() for p in path.parent.iterdir()}
            code, result = _run_cli(
                [
                    "plan",
                    "freeze-prepare",
                    "--manifest",
                    "plan/plan.manifest.json",
                    "--out",
                    "candidates/first",
                    "--repository-root",
                    str(root),
                ]
            )
            self.assertEqual(code, 0, result)
            receipt = json.loads((root / result["artifact"]["path"]).read_bytes())
            candidate = json.loads((root / result["candidateManifest"]).read_bytes())
            self.assertEqual(candidate["status"], "FROZEN")
            self.assertEqual(receipt["candidateDigest"], canonical_digest(candidate))
            self.assertFalse((root / receipt["pendingReviewPath"]).exists())
            self.assertFalse((root / "candidates/first/plan.lock.json").exists())
            self.assertFalse(receipt["authorityClaimed"])
            self.assertEqual(original, {p.name: p.read_bytes() for p in path.parent.iterdir()})
            for item in receipt["candidateFiles"]:
                self.assertEqual((root / item["path"]).stat().st_size, item["bytes"])

    def test_freeze_prepare_negatives_write_nothing(self):
        mutations = (
            lambda m: m["planFiles"].append(m["planFiles"][0]),
            lambda m: m["planFiles"].append("plan/missing.md"),
            lambda m: m["planFiles"].append("plan/../escape.md"),
            lambda m: m["package"].update(artifactRoot="plan"),
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path, manifest = _write_draft(root)
                mutation(manifest)
                path.write_bytes(canonical_bytes(manifest) + b"\n")
                code, _ = _run_cli(
                    [
                        "plan",
                        "freeze-prepare",
                        "--manifest",
                        "plan/plan.manifest.json",
                        "--out",
                        "absent/candidate",
                        "--repository-root",
                        str(root),
                    ]
                )
                self.assertEqual(code, 2)
                self.assertFalse((root / "absent").exists())

    def test_freeze_prepare_preserves_opaque_json_and_pins_exact_bytes(self):
        fixtures = {
            "first.json": b'{\n  "z" : "\\r\\n",\r  "a": 1\n}\n',
            "second.json": b'{\n  "z": [2, 1],\n  "a": true\n}  ',
        }
        for ending in (b"\n", b"\r\n"):
            with self.subTest(ending=ending), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path, manifest = _write_draft(root)
                raw_fixtures = {name: raw.replace(b"\n", ending) for name, raw in fixtures.items()}
                pins = {name: hashlib.sha256(raw).hexdigest() for name, raw in raw_fixtures.items()}
                inputs = (
                    '{\n  "second.json" : "' + pins["second.json"] + '",\n'
                    '  "first.json" : "' + pins["first.json"] + '"\n}\n'
                ).encode()
                copied = {**fixtures, "inputs.json": inputs, "notes.txt": b"first\r\nsecond\r\n"}
                draft = {**raw_fixtures, "inputs.json": inputs.replace(b"\n", ending), "notes.txt": copied["notes.txt"]}
                for name, raw in draft.items():
                    (path.parent / name).write_bytes(raw)
                    manifest["planFiles"].append(f"plan/{name}")
                path.write_bytes(json.dumps(manifest, indent=2).encode())
                original = {file.name: file.read_bytes() for file in path.parent.iterdir()}

                code, result = _freeze_prepare_cli(root)
                self.assertEqual(code, 0, result)
                receipt_raw = (root / result["artifact"]["path"]).read_bytes()
                receipt = json.loads(receipt_raw)
                self.assertEqual(receipt_raw, canonical_bytes(receipt) + b"\n")
                self.assertEqual(result["artifact"]["digest"], canonical_digest(receipt))
                candidate_dir = root / "candidates/first"
                candidate_raw = (root / result["candidateManifest"]).read_bytes()
                candidate = json.loads(candidate_raw)
                review = "candidates/first/independent-plan-review.json"
                self.assertEqual(
                    candidate,
                    {
                        **manifest,
                        "status": "FROZEN",
                        "package": {**manifest["package"], "planArtifactRoot": "candidates/first"},
                        "specification": {**manifest["specification"], "status": "FROZEN"},
                        "planFiles": sorted(
                            [review, *(name.replace("plan/", "candidates/first/") for name in manifest["planFiles"])]
                        ),
                        "planReview": {
                            "required": True,
                            "report": review,
                            "reviewedRevision": manifest["planRevision"],
                            "verdict": "READY_TO_FREEZE",
                        },
                    },
                )
                self.assertEqual(candidate_raw, canonical_bytes(candidate) + b"\n")
                self.assertEqual(receipt["candidateDigest"], canonical_digest(candidate))
                self.assertEqual(receipt["draftDigest"], canonical_digest(manifest))
                self.assertEqual(original, {file.name: file.read_bytes() for file in path.parent.iterdir()})
                actual = {file.name: file.read_bytes() for file in candidate_dir.iterdir()}
                self.assertEqual(
                    actual,
                    {
                        **copied,
                        "plan.manifest.json": candidate_raw,
                        "acceptance-criteria.md": original["acceptance-criteria.md"],
                    },
                )
                for key, prefix, files in (
                    ("inputs", "plan", original),
                    ("candidateFiles", "candidates/first", actual),
                ):
                    self.assertEqual(
                        receipt[key],
                        [
                            {"path": f"{prefix}/{name}", "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                            for name, raw in sorted(files.items())
                        ],
                    )
                candidate_pins = json.loads(actual["inputs.json"])
                self.assertEqual(candidate_pins, pins)
                for name, expected_pin in candidate_pins.items():
                    candidate_pin = hashlib.sha256(actual[name]).hexdigest()
                    self.assertEqual(candidate_pin == expected_pin, ending == b"\n")

    def test_freeze_prepare_names_array_input_and_accepts_examples_in_an_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, manifest = _write_draft(root)
            examples = path.parent / "examples.json"
            (path.parent / "valid.json").write_bytes(b"{}")
            examples.write_bytes(b'[{"id":"sample-value"}]')
            manifest["planFiles"].extend(["plan/valid.json", "plan/examples.json"])
            path.write_bytes(canonical_bytes(manifest) + b"\n")
            before = {file: file.read_bytes() for file in path.parent.iterdir()}

            code, result = _freeze_prepare_cli(root)
            self.assertEqual(code, 2, result)
            self.assertEqual(result["code"], "invalid-json-object")
            self.assertEqual(result["message"], "plan/examples.json: expected object")
            self.assertEqual(result["details"], {})
            self.assertEqual(set(result), {"schemaVersion", "code", "message", "details"})
            self.assertEqual(result["schemaVersion"], "agent-lifecycle-error.v1")
            self.assertFalse((root / "candidates").exists())
            self.assertEqual(before, {file: file.read_bytes() for file in path.parent.iterdir()})

            wrapped = b'{"cases":[{"id":"sample-value"}]}'
            examples.write_bytes(wrapped)
            code, result = _freeze_prepare_cli(root)
            self.assertEqual(code, 0, result)
            self.assertEqual((root / "candidates/first/examples.json").read_bytes(), wrapped)

    def test_freeze_prepare_rejects_invalid_json_before_creating_outputs(self):
        invalid = (
            (b'{"z":\r\n}', "invalid-json"),
            (b'{"z":{"a":1,"a":2}}', "invalid-json"),
            (b'{"z":1e999}', "invalid-json"),
            (b'{"z":"\xff"}', "invalid-json"),
            (b'{"z":"\\ud800"}', "json-output-invalid"),
            (b"[]", "invalid-json-object"),
            (b"{}" + b"\r\n" * 524288, "json-input-too-large"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, manifest = _write_draft(root)
            manifest["planFiles"].append("plan/invalid.json")
            path.write_bytes(canonical_bytes(manifest) + b"\n")
            for raw, error in invalid:
                with self.subTest(error=error, sample=raw[:24]):
                    (path.parent / "invalid.json").write_bytes(raw)
                    code, result = _freeze_prepare_cli(root)
                    self.assertEqual(code, 2, result)
                    self.assertEqual(result["code"], error)
                    self.assertFalse((root / "candidates").exists())

    def test_freeze_candidate_collision_and_concurrent_creators(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_draft(root)
            with self.assertRaises(LifecycleError):
                prepare_freeze_candidate(
                    manifest_path="plan/plan.manifest.json", output_path="plan/new", repository_root=root
                )
            self.assertFalse((root / "plan/new").exists())

            def prepare(_):
                try:
                    prepare_freeze_candidate(
                        manifest_path="plan/plan.manifest.json", output_path="candidate", repository_root=root
                    )
                    return True
                except (FileExistsError, LifecycleError):
                    return False

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(prepare, range(2)))
            self.assertEqual(sum(results), 1)
            self.assertTrue((root / "candidate/plan.manifest.json").is_file())

    def test_freeze_rejects_locked_old_review_oversize_and_forbidden_paths(self):
        for kind in ("locked", "old-review", "oversize", "forbidden"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path, manifest = _write_draft(root)
                output = "absent/candidate"
                if kind == "locked":
                    (path.parent / "plan.lock.json").write_text("{}", encoding="utf-8")
                elif kind == "old-review":
                    manifest["planReview"] = {"report": "plan/review.json"}
                    manifest["planFiles"].append("plan/review.json")
                    (path.parent / "review.json").write_text("{}", encoding="utf-8")
                elif kind == "oversize":
                    manifest["planFiles"].append("plan/large.md")
                    (path.parent / "large.md").write_bytes(b"x" * 8_388_609)
                else:
                    manifest["forbiddenWrites"] = ["private"]
                    output = "private/candidate"
                path.write_bytes(canonical_bytes(manifest) + b"\n")
                code, _ = _run_cli(
                    [
                        "plan",
                        "freeze-prepare",
                        "--manifest",
                        "plan/plan.manifest.json",
                        "--out",
                        output,
                        "--repository-root",
                        str(root),
                    ]
                )
                self.assertEqual(code, 2)
                self.assertFalse((root / output.split("/")[0]).exists())

    def test_freeze_rejects_symlinked_input_or_destination(self):
        for linked in ("input", "output"):
            with self.subTest(linked=linked), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path, manifest = _write_draft(root)
                outside = root / "original.md"
                outside.write_text("unchanged", encoding="utf-8")
                try:
                    if linked == "input":
                        (path.parent / "alias.md").symlink_to(outside)
                        manifest["planFiles"].append("plan/alias.md")
                    else:
                        (root / "alias").symlink_to(root, target_is_directory=True)
                except OSError:
                    self.skipTest("Symlink creation is unavailable")
                path.write_bytes(canonical_bytes(manifest) + b"\n")
                output = "alias/candidate" if linked == "output" else "absent/candidate"
                code, _ = _run_cli(
                    [
                        "plan",
                        "freeze-prepare",
                        "--manifest",
                        "plan/plan.manifest.json",
                        "--out",
                        output,
                        "--repository-root",
                        str(root),
                    ]
                )
                self.assertEqual(code, 2)
                self.assertFalse((root / "candidate").exists())
                self.assertFalse((root / "absent").exists())
                self.assertEqual(outside.read_text(encoding="utf-8"), "unchanged")

    def test_compact_verify_requires_full_receipt_and_is_smaller(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, _ = _write_draft(root)
            common = ["plan", "verify", "--manifest", str(path), "--repository-root", str(root)]
            code, _ = _run_cli([*common, "--compact"])
            self.assertEqual(code, 2)
            code, full = _run_cli(common)
            self.assertEqual(code, 0, full)
            out = root / "receipt.json"
            code, compact = _run_cli([*common, "--compact", "--out", str(out)])
            self.assertEqual(code, 0, compact)
            self.assertEqual(json.loads(out.read_bytes()), full)
            self.assertEqual(compact["artifact"]["digest"], canonical_digest(full))
            self.assertLess(len(canonical_bytes(compact)), len(canonical_bytes(full)))
