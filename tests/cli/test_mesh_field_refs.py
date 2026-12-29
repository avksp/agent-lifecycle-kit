from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import canonical_bytes, canonical_digest
from agent_lifecycle.review_mesh import validate_review_mesh_result
from tests.cli.helpers import _run_cli
from tests.review_mesh.test_result_import import _profile_and_assignment, _raw_output


class FieldReferenceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        profile, assignment = _profile_and_assignment()
        self.argv = ["review-mesh", "import-result"]
        self.raw = _raw_output()
        self.refs = {
            "schemaVersion": "agent-review-mesh-result.v1",
            "fields": [["budgetUsage", "invocations"], ["roundParticipation", "eligible"]],
        }
        self.raw["findings"][0]["verificationFieldRefs"] = self.refs
        self.raw["findings"][0]["verification"] = "Compare the two fields."
        for key, value in (("profile", profile), ("assignment", assignment), ("reviewer-output", self.raw)):
            path = root / (key + ".json")
            path.write_bytes(canonical_bytes(value))
            self.argv.extend(["--" + key, str(path)])

    def test_check_only_and_import(self) -> None:
        before = list(Path(self.argv[-1]).parent.iterdir())
        self.assertEqual(_run_cli([*self.argv, "--check-only"]), (0, {"projectionValid": True}))
        self.assertCountEqual(before, Path(self.argv[-1]).parent.iterdir())
        code, result = _run_cli(self.argv)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["findings"][0]["verificationFieldRefs"], self.refs)
        self.assertFalse(result["roundParticipation"]["eligible"])
        result["findings"][0]["verificationFieldRefs"]["fields"] = [["unknown", "eligible"]]
        result.pop("resultDigest")
        result["resultDigest"] = canonical_digest(result)
        blockers = validate_review_mesh_result(result)["blockers"]
        self.assertIn("review-mesh-field-reference-invalid", [b["code"] for b in blockers])

    def test_check_and_import_reject_identically(self) -> None:
        for key, value in (
            ("verification", "compare /budgetUsage/invocations"),
            ("verification", "/roundParticipation/eligible"),
            ("verification", "/tmp/example.txt"),
            ("verificationFieldRefs", {**self.refs, "schemaVersion": "unknown"}),
            ("verificationFieldRefs", {**self.refs, "fields": [["budgetUsage", "eligible"]]}),
            ("verificationFieldRefs", {**self.refs, "fields": [["tmp", "example.txt"]]}),
            ("verificationFieldRefs", {**self.refs, "fields": [[{}, []]]}),
            ("verificationFieldRefs", {**self.refs, "extra": True}),
        ):
            with self.subTest(key=key, value=value):
                self.raw["findings"][0]["verification"] = "Compare fields."
                self.raw["findings"][0][key] = value
                Path(self.argv[-1]).write_bytes(canonical_bytes(self.raw))
                code, error = _run_cli(self.argv)
                self.assertEqual(code, 2, error)
                self.assertEqual(_run_cli([*self.argv, "--check-only"]), (code, error))
                self.assertNotIn("example.txt", str(error))
