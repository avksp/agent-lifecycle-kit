from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
# PR-0.2b: publish.yml reads GitHub check runs directly instead of the PR qualification graph.
VERIFY_TOOL = "tools/release/verify_release_checks.py"
REQUIRED_CHECKS = "lint-and-types,unit-and-security-fast,wheel-build-smoke,macos-latest / smoke,CodeQL / Python"
MAIN_PROOF = (
    f'{VERIFY_TOOL} --tag "$RELEASE_TAG" --repository "$GITHUB_REPOSITORY" --required "{REQUIRED_CHECKS}"'
    ' --source-sha "$GITHUB_SHA" --out work/ci/publisher-main-proof.json'
)
RECHECK = f'{VERIFY_TOOL} --tag "$RELEASE_TAG" --repository "$GITHUB_REPOSITORY" --required "{REQUIRED_CHECKS}" --source-sha "$VERIFIED_SHA"'


class AgentPluginPublicationTests(unittest.TestCase):
    def test_release_candidate_builds_version_bound_package(self) -> None:
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")

        self.assertIn("tools/release/build_agent_plugin.py", workflow)
        self.assertIn("tools/release/validate_agent_plugin.py", workflow)
        self.assertIn('print(tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"])', workflow)
        self.assertIn("release/candidate/agent-lifecycle-kit-agent-plugin-v${VERSION}.zip", workflow)
        self.assertIn('"$EVIDENCE_DIR"/agent-plugin.json', workflow)

    def test_published_workflow_uses_immutable_tag_and_separate_permissions(self) -> None:
        workflow = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
        publish_job = _job_block(workflow, "publish")
        plugin_job = _job_block(workflow, "agent-plugin")

        proof_job = _job_block(workflow, "main-proof")
        self.assertNotIn("qualify_pr_evidence", workflow)
        # The first proof is bound to the commit the release event named, so a re-pointed tag is refused before any build.
        self.assertIn(MAIN_PROOF, _one_line(proof_job))
        self.assertIn('--source-sha "$GITHUB_SHA"', proof_job)
        self.assertNotIn("VERIFIED_SHA", proof_job)
        self.assertIn("id: verify\n", proof_job)
        self.assertIn("ref: refs/heads/main", proof_job)
        for publisher, rechecks in ((publish_job, 2), (plugin_job, 2)):
            self.assertIn("needs: main-proof", publisher)
            self.assertIn("ref: ${{ needs.main-proof.outputs.verified_sha }}", publisher)
            self.assertNotIn("ref: ${{ github.event.release.tag_name }}", publisher)
            self.assertEqual(_one_line(publisher).count(RECHECK), rechecks)
            self.assertNotIn("verify-release", publisher)
        # Only the recheck steps see the token; the smoke test hands its environment to third-party builds.
        self.assertEqual(publish_job.count("GH_TOKEN: ${{ github.token }}"), 2)
        smoke = publish_job.split("- name: Build and smoke-test distribution\n", 1)[1].split("\n      - name:", 1)[0]
        self.assertNotIn("GH_TOKEN", smoke)
        self.assertIn("validate_publication_adoption.py", publish_job)
        self.assertNotIn("contents: write", publish_job)
        self.assertIn("contents: write", plugin_job)
        self.assertIn("GH_TOKEN: ${{ github.token }}", plugin_job)
        self.assertIn("github.event.release.tag_name", plugin_job)
        self.assertIn("gh release upload \"$RELEASE_TAG\" \"$ARCHIVE\"", plugin_job)
        self.assertIn('re.fullmatch(r"v[0-9]+\\.[0-9]+\\.[0-9]+", tag)', plugin_job)
        self.assertNotIn("id-token: write", plugin_job)

    def test_release_inventory_tracks_pinned_agent_plugins_schema(self) -> None:
        release_common = (ROOT / "tools/release/release_common.py").read_text(encoding="utf-8")

        self.assertIn('"schemas/agent-plugins"', release_common)


def _job_block(workflow: str, job_id: str) -> str:
    match = re.search(rf"^  {re.escape(job_id)}:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)", workflow, re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError(f"workflow job not found: {job_id}")
    return match.group(0)


def _one_line(block: str) -> str:
    """Collapse a job block so a folded ``run: >-`` command compares like a single line."""

    return " ".join(block.split())


if __name__ == "__main__":
    unittest.main()
