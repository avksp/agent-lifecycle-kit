from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERIFY_TOOL = "tools/release/verify_release_checks.py"
REQUIRED_CHECKS = "lint-and-types,unit-and-security-fast,wheel-build-smoke,macos-latest / smoke,CodeQL / Python"
MAIN_PROOF = (
    f'{VERIFY_TOOL} --tag "$RELEASE_TAG" --repository "$GITHUB_REPOSITORY" --required "{REQUIRED_CHECKS}"'
    ' --source-sha "$GITHUB_SHA" --require-matrix --out work/ci/publisher-main-proof.json'
)
RECHECK = (
    f'{VERIFY_TOOL} --tag "$RELEASE_TAG" --repository "$GITHUB_REPOSITORY" --required "{REQUIRED_CHECKS}"'
    ' --source-sha "$VERIFIED_SHA" --require-matrix'
)


class AgentPluginPublicationTests(unittest.TestCase):
    def test_release_candidate_builds_version_bound_package(self) -> None:
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")

        self.assertIn("tools/release/build_agent_plugin.py", workflow)
        self.assertIn("tools/release/validate_agent_plugin.py", workflow)
        self.assertIn(
            'print(tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"])', workflow
        )
        self.assertIn("release/candidate/agent-lifecycle-kit-agent-plugin-v${VERSION}.zip", workflow)
        self.assertIn('"$EVIDENCE_DIR"/agent-plugin.json', workflow)

    def test_both_plugin_builds_compare_the_same_package_and_archive_before_delivery(self) -> None:
        for name, package, archive, evidence in (
            (
                "release",
                "release/candidate/agent-plugin",
                '"release/candidate/agent-lifecycle-kit-agent-plugin-v${VERSION}.zip"',
                '"$EVIDENCE_DIR"/skill-parity.json',
            ),
            ("publish", "/tmp/agent-lifecycle-kit-agent-plugin", '"$ARCHIVE"', "/tmp/agent-plugin-skill-parity.json"),
        ):
            with self.subTest(workflow=name):
                workflow = (ROOT / f".github/workflows/{name}.yml").read_text(encoding="utf-8")
                block = _job_block(workflow, "agent-plugin") if name == "publish" else workflow
                commands = [" ".join(line.split()) for line in block.replace("\\\n", " ").splitlines()]
                inputs = f"--root . --package {package} --archive {archive}"
                prefix = "env -u GH_TOKEN " if name == "publish" else ""
                validation = f"{prefix}python tools/release/validate_skills.py {inputs} --evidence {evidence}"
                index = commands.index(validation)
                self.assertTrue(
                    commands[index - 1].startswith(
                        f'python tools/release/validate_agent_plugin.py {inputs} --version "$VERSION" --evidence '
                    )
                )
                if name == "publish":
                    self.assertEqual(commands[index + 1], "python " + RECHECK)
                    self.assertEqual(commands[index + 2], 'gh release upload "$RELEASE_TAG" "$ARCHIVE"')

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
        self.assertIn("path: work/ci/publisher-main-proof.json", proof_job)
        self.assertEqual(proof_job.count(VERIFY_TOOL), 1)
        for publisher, rechecks in ((publish_job, 2), (plugin_job, 2)):
            self.assertIn("needs: main-proof", publisher)
            self.assertIn("ref: ${{ needs.main-proof.outputs.verified_sha }}", publisher)
            self.assertNotIn("ref: ${{ github.event.release.tag_name }}", publisher)
            self.assertEqual(_one_line(publisher).count(RECHECK), rechecks)
            self.assertEqual(publisher.count(VERIFY_TOOL), rechecks)
            self.assertNotIn("verify-release", publisher)
        self.assertRegex(proof_job, r"permissions:\n      contents: read\n      actions: read\n    outputs:")
        self.assertRegex(
            publish_job, r"permissions:\n      contents: read\n      actions: read\n      id-token: write\n    steps:"
        )
        self.assertRegex(plugin_job, r"permissions:\n      contents: write\n      actions: read\n    steps:")
        # Only the recheck steps see the token; the smoke test hands its environment to third-party builds.
        self.assertEqual(publish_job.count("GH_TOKEN: ${{ github.token }}"), 2)
        smoke = publish_job.split("- name: Build and smoke-test distribution\n", 1)[1].split("\n      - name:", 1)[0]
        self.assertNotIn("GH_TOKEN", smoke)
        self.assertIn("validate_publication_adoption.py", publish_job)
        self.assertNotIn("contents: write", publish_job)
        self.assertIn("contents: write", plugin_job)
        self.assertIn("GH_TOKEN: ${{ github.token }}", plugin_job)
        self.assertIn("github.event.release.tag_name", plugin_job)
        self.assertIn('gh release upload "$RELEASE_TAG" "$ARCHIVE"', plugin_job)
        self.assertIn('re.fullmatch(r"v[0-9]+\\.[0-9]+\\.[0-9]+", tag)', plugin_job)
        self.assertNotIn("id-token: write", plugin_job)

    def test_agent_plugin_validates_publication_metadata_before_archive_build(self) -> None:
        workflow = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
        plugin_job = _job_block(workflow, "agent-plugin")
        ancestry = plugin_job.index("- name: Validate release tag ancestry")
        metadata = plugin_job.index("- name: Validate plugin publication metadata")
        build = plugin_job.index("- name: Build, validate and upload portable archive")
        upload = plugin_job.index('gh release upload "$RELEASE_TAG" "$ARCHIVE"')

        self.assertEqual(plugin_job.count("- name: Validate plugin publication metadata"), 1)
        self.assertLess(ancestry, metadata)
        self.assertLess(metadata, build)
        self.assertLess(build, upload)
        # Compare the entire step so a condition, ignored failure or token cannot slip in.
        expected = """- name: Validate plugin publication metadata
        env:
          RELEASE_TAG: ${{ github.event.release.tag_name }}
        run: |
          python tools/release/validate_publication_versions.py \\
            --target-version "${RELEASE_TAG#v}" \\
            --target-ref "${RELEASE_TAG}" \\
            --evidence /tmp/publication-versions-agent-plugin.json
          python tools/release/validate_publication_adoption.py \\
            --target-version "${RELEASE_TAG#v}" \\
            --evidence /tmp/publication-adoption-agent-plugin.json"""
        self.assertEqual(plugin_job[metadata:build].strip(), expected)

    def test_release_inventory_tracks_pinned_agent_plugins_schema(self) -> None:
        release_common = (ROOT / "tools/release/release_common.py").read_text(encoding="utf-8")

        self.assertIn('"schemas/agent-plugins"', release_common)


def _job_block(workflow: str, job_id: str) -> str:
    match = re.search(
        rf"^  {re.escape(job_id)}:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)", workflow, re.MULTILINE | re.DOTALL
    )
    if match is None:
        raise AssertionError(f"workflow job not found: {job_id}")
    return match.group(0)


def _one_line(block: str) -> str:
    """Collapse a job block so a folded ``run: >-`` command compares like a single line."""

    return " ".join(block.split())


if __name__ == "__main__":
    unittest.main()
