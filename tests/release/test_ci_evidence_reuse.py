"""The PR qualification graph was removed from ci.yml by PR-0.2a.
tests/release/fixtures/ci-qualification-graph-2.53.yml preserves that historical graph byte-exactly,
so tools/ci/qualify_pr_evidence.py stays fully tested until PR-0.2b deletes it.
"""

from __future__ import annotations

import copy
import http.client
import io
import itertools
import os
import re
import shutil
import stat
import tempfile
import unittest
import urllib.error
import urllib.parse
import warnings
import zipfile
from datetime import UTC, datetime, timedelta
from email.message import Message
from email.utils import format_datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest import mock

from tests.package import run_packaging_smoke as packaging_smoke
from tools.ci import qualify_pr_evidence as ci

ROOT = Path(__file__).resolve().parents[2]
# Byte-exact `git show 6d73bd5b:.github/workflows/ci.yml`: the last workflow that still declared the graph.
FROZEN_WORKFLOW = "tests/release/fixtures/ci-qualification-graph-2.53.yml"
FROZEN_WORKFLOW_SHA256 = "b1856264df39bb716b6142d5b1a827d40509a423c3fb10b25e8b315e5e824ce8"
_READ_TEXT = Path.read_text
NOW = datetime(2026, 10, 12, 12, tzinfo=UTC)
STARTED = "2026-10-12T11:00:00Z"
UPLOADED = "2026-10-12T11:01:00Z"
COMPLETED = "2026-10-12T11:02:00Z"
MAIN = {"run": 400, "attempt": 2, "repository": 80, "sha": "1" * 40}
BASE, HEAD, SYNTHETIC, TREE = ("2" * 40, "3" * 40, "4" * 40, "5" * 40)
SOURCE = {
    "sha": MAIN["sha"],
    "tree": TREE,
    "parents": [BASE],
    "inputs": {name: ci.sha256(name.encode()) for name in ci.COMMON_INPUTS},
}
CHECKOUT = {**SOURCE, "sha": SYNTHETIC, "parents": [BASE, HEAD]}
REPO = {"id": MAIN["repository"], "full_name": ci.REPOSITORY, "default_branch": "main", "fork": False}
ACTOR = {"id": 14, "login": "ci-author", "type": "User"}
PR = {"run": 201, "attempt": 2, "workflow": 120, "head": HEAD, "number": 9}
PULL = {
    "number": PR["number"],
    "base": BASE,
    "head": HEAD,
    "baseRepo": REPO["id"],
    "headRepo": REPO["id"],
    "author": ACTOR["id"],
    "actor": ACTOR["login"],
    "triggeringActor": ACTOR["login"],
}
ENV = {
    "image": {"ImageOS": "image", "ImageVersion": "version", "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64"},
    "architecture": "x86_64",
    "system": "Linux",
    "python": "Python 3.14.1",
    "implementation": "CPython",
    "interpreterSha256": "a" * 64,
    "dependencies": {"coverage": "7.17.2"},
    "dependencyInventorySha256": ci.sha256(ci.json_bytes([("coverage", "7.17.2")])),
    "tools": {"git": "git version", "uv": "uv 0.13.1"},
    "permissions": {"contents": "read"},
}
OBSERVED = {"status": "OBSERVED", "inputs": ENV, "sha256": ci.sha256(ci.json_bytes(ENV))}
UNAVAILABLE = {"status": "UNAVAILABLE", "reason": "runner image differs"}


def zipped(members: list[tuple[str | zipfile.ZipInfo, bytes]]) -> bytes:
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members:
            archive.writestr(name, content)
    return target.getvalue()


def _frozen_workflow_text(path: Path, *args, **kwargs) -> str:
    """Serve the frozen PR qualification graph wherever the live ci.yml is read."""

    # ci.WORKFLOW stays untouched: the script also uses it as the provider identity of the
    # workflow (run path, workflow ref), so only the checkout read is redirected to the fixture.
    if path == ROOT / ci.WORKFLOW:
        path = ROOT / FROZEN_WORKFLOW
    return _READ_TEXT(path, *args, **kwargs)


def provider_step(name: str, number: int) -> dict:
    return {
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "number": number,
        "started_at": STARTED,
        "completed_at": COMPLETED,
    }


def provider_job(name: str, identifier: int, steps: list[str], run: dict, head: str) -> dict:
    return {
        "name": name,
        "id": identifier,
        "run_id": run["run"],
        "run_attempt": run["attempt"],
        "head_sha": head,
        "status": "completed",
        "conclusion": "success",
        "check_run_url": f"https://api.github.com/repos/{ci.REPOSITORY}/check-runs/{identifier}",
        "steps": [provider_step(step, number) for number, step in enumerate(steps, 1)],
    }


def provider_artifact(name: str, identifier: int, raw: bytes, run: dict, head: str, _job: int) -> dict:
    return {
        "name": name,
        "id": identifier,
        "expired": False,
        "size_in_bytes": len(raw),
        "created_at": UPLOADED,
        "expires_at": "2026-10-13T11:00:00Z",
        "digest": "sha256:" + ci.sha256(raw),
        "archive_download_url": f"https://api.github.com/repos/{ci.REPOSITORY}/actions/artifacts/{identifier}/zip",
        "workflow_run": {
            "id": run["run"],
            "repository_id": REPO["id"],
            "head_repository_id": REPO["id"],
            "head_sha": head,
        },
    }


def bind_artifact_origin(job: dict, upload: str, artifact: dict) -> None:
    steps = job["steps"]
    selected = next(index for index, step in enumerate(steps) if step["name"] == upload)
    name = f"{ci.ORIGIN_PREFIX} {artifact['id']} {artifact['digest'][7:]}"
    existing = [step for step in steps if step["name"].startswith(ci.ORIGIN_PREFIX)]
    if existing:
        assert len(existing) == 1
        existing[0]["name"] = name
    else:
        steps.insert(selected + 1, provider_step(name, selected + 2))
    for number, step in enumerate(steps, 1):
        step["number"] = number


def provider_json_response(raw: bytes, dates=()):
    body = io.BytesIO(raw)
    body.headers = Message()
    for value in dates:
        body.headers["Date"] = value
    return body


class ProviderFixture:
    """Serve the same bounded REST route without contacting a provider."""

    def __init__(self) -> None:
        self.api = ci.GitHub(ci.REPOSITORY, "unit-token", now=NOW, clock=lambda: NOW)
        self.api.opener = self
        self.response_dates = [format_datetime(NOW, usegmt=True)]
        self.requests: list[tuple[str, str | None]] = []
        self.artifacts: list[dict] = []
        self.jobs: list[dict] = []
        self.archives: dict[str, bytes] = {}
        self.run = {
            "id": PR["run"],
            "run_attempt": PR["attempt"],
            "workflow_id": PR["workflow"],
            "head_sha": HEAD,
            "event": "pull_request",
            "path": ci.WORKFLOW,
            "status": "completed",
            "conclusion": "success",
            "updated_at": COMPLETED,
            "repository": REPO,
            "head_repository": REPO,
            "actor": ACTOR,
            "triggering_actor": ACTOR,
            "pull_requests": [],
        }
        self.pull = {
            "number": PR["number"],
            "state": "closed",
            "merged": True,
            "merged_at": COMPLETED,
            "merge_commit_sha": MAIN["sha"],
            "author_association": "OWNER",
            "user": ACTOR,
            "base": {"sha": BASE, "ref": "main", "repo": REPO},
            "head": {"sha": HEAD, "ref": "candidate", "repo": REPO},
        }
        self.job_listing = {"total_count": len(ci.CELLS), "jobs": self.jobs}
        self.artifact_listing = {"total_count": len(ci.CELLS), "artifacts": self.artifacts}
        self.routes = {
            "": REPO,
            f"/commits/{MAIN['sha']}/pulls?per_page=100": [self.pull],
            f"/pulls/{PR['number']}": self.pull,
            f"/collaborators/{ACTOR['login']}/permission": {"permission": "write", "user": ACTOR},
            "/actions/workflows/ci.yml": {"id": PR["workflow"], "path": ci.WORKFLOW, "name": "ci", "state": "active"},
            f"/actions/workflows/{PR['workflow']}/runs?event=pull_request&head_sha={HEAD}&per_page=100": {
                "total_count": 1,
                "workflow_runs": [self.run],
            },
            f"/actions/runs/{PR['run']}/attempts/{PR['attempt']}": self.run,
            f"/actions/runs/{PR['run']}/attempts/{PR['attempt']}/jobs?per_page=100": self.job_listing,
            f"/actions/runs/{PR['run']}/artifacts?per_page=100": self.artifact_listing,
            f"/actions/runs/{PR['run']}": self.run,
            f"/git/commits/{SYNTHETIC}": {
                "sha": SYNTHETIC,
                "tree": {"sha": TREE},
                "parents": [{"sha": BASE}, {"sha": HEAD}],
            },
        }
        for number, (key, (role, cell, name)) in enumerate(ci.CELLS.items(), 1):
            self._cell(number, key, role, cell, name)

    def _cell(self, number: int, key: str, role: str, cell: str, name: str) -> None:
        steps = [ci.PREPARE, "Restore versioned release test fixture", *ci.SUITE_STEPS[role], ci.RECORD, ci.CELL_UPLOAD]
        if ci.is_windows315(role, cell):
            steps.extend((ci.BACKEND, ci.BACKEND_AFTER))
        job = provider_job(name, 1000 + number, steps, PR, HEAD)
        self.jobs.append(job)
        tests = {
            "schemaVersion": "alk-ci-suite-inventory.v1",
            "status": "PASS",
            "discovery": {"start": "tests", "top": ".", "pattern": ci.PATTERNS[role]},
            "inventory": ["example.Test.test_case", "example.Test.test_skipped"],
            "testsRun": 1,
            "fixtureSkipped": ["example.Test.test_skipped"],
            "skips": 1,
            "startedAt": STARTED,
            "wallSeconds": 12.25,
            "timingSha256": "d" * 64,
        }
        members = {"tests.json": ci.json_bytes(tests)}
        quality = None
        if role == "quality":
            members["coverage.json"] = ci.json_bytes({"totals": {"percent_covered": 95}, "fixture": cell})
            quality = {"runSha256": "e" * 64, "validationSha256": "f" * 64}
        receipt = {
            "schemaVersion": "alk-ci-cell-evidence.v1",
            "status": "PASS",
            "role": role,
            "cell": cell,
            "job": ci.JOB_IDS[role],
            "invocation": {"run": PR["run"], "attempt": PR["attempt"], "repository": REPO["id"], "sha": SYNTHETIC},
            "event": "pull_request",
            "pr": PULL,
            "source": CHECKOUT,
            "workflowRef": f"{ci.REPOSITORY}/{ci.WORKFLOW}@refs/pull/{PR['number']}/merge",
            "workflowSha": SYNTHETIC,
            "environment": OBSERVED,
            "members": {member: ci.sha256(raw) for member, raw in members.items()},
            "quality": quality,
        }
        members["cell-evidence.json"] = ci.json_bytes(receipt)
        raw = zipped(list(members.items()))
        identifier = 2000 + number
        artifact = provider_artifact(
            ci.artifact_name("pr-ci", PR["run"], PR["attempt"], key),
            identifier,
            raw,
            PR,
            HEAD,
            job["id"],
        )
        bind_artifact_origin(job, ci.CELL_UPLOAD, artifact)
        self.artifacts.append(artifact)
        self.archives[str(identifier)] = raw

    def open(self, request, *, timeout):
        assert 0 < timeout <= 10
        self.requests.append((request.full_url, request.get_header("Authorization")))
        url = request.full_url
        if url.startswith(self.api.base):
            path = url[len(self.api.base) :]
            if path.endswith("/zip"):
                identifier = path.split("/")[-2]
                headers = {"Location": f"https://productionresultssa1.blob.core.windows.net/results/{identifier}"}
                raise urllib.error.HTTPError(url, 302, "redirect", headers, io.BytesIO())
            return provider_json_response(ci.json_bytes(self.routes[path]), self.response_dates)
        return io.BytesIO(self.archives[url.rsplit("/", 1)[1]])


class CurrentFixture(ProviderFixture):
    def __init__(self, status="CANDIDATE", *, mixed=False) -> None:
        super().__init__()
        self.blocked = set()
        self.interrupted = set()
        evidence, _ = ci.find_candidate(self.api, MAIN, SOURCE)
        self.index = fixture_index(evidence, mixed=mixed)
        if status == "UNAVAILABLE":
            self.index = {
                "schemaVersion": ci.INDEX_V2 if mixed else ci.INDEX_V1,
                "main": MAIN,
                "source": SOURCE,
                "status": "UNAVAILABLE",
                "reason": "no exact PR association",
            }
        self.digest = ci.sha256(ci.json_bytes(self.index))
        self.api = ci.GitHub(ci.REPOSITORY, "unit-token", now=NOW, clock=lambda: NOW)
        self.api.opener = self
        self.requests = []
        self.blocked = set()
        self.interrupted = set()
        self.current_jobs = []
        self.current_artifacts = []
        self.reports = {}
        self.routes[f"/actions/runs/{MAIN['run']}/attempts/{MAIN['attempt']}/jobs?per_page=100"] = {
            "total_count": 0,
            "jobs": self.current_jobs,
        }
        self.routes[f"/actions/runs/{MAIN['run']}/artifacts?per_page=100"] = {
            "total_count": 0,
            "artifacts": self.current_artifacts,
        }
        candidate_job = provider_job(
            ci.CANDIDATE_JOB,
            7000,
            [ci.CANDIDATE_GENERATION, ci.CANDIDATE_UPLOAD, ci.UPLOAD_LOG + "success"],
            MAIN,
            MAIN["sha"],
        )
        self.current_jobs.append(candidate_job)
        self.add_artifact(None, 8000, {"reuse-candidate.json": self.index}, candidate_job)
        if status == "CANDIDATE":
            for number, key in enumerate(ci.CELLS, 1):
                quality = None
                if key.startswith("quality/"):
                    quality = {
                        "status": "PASS",
                        "changedAfterChecks": False,
                        "commands": [
                            {"id": name, "returncode": 0, "argv": argv}
                            for name, argv in ci.quality_commands(
                                "/runner/.venv/bin/python",
                                ci.CANDIDATE_PATH,
                                self.digest,
                                ci.CELLS[key][1],
                                MAIN["sha"],
                            ).items()
                        ],
                        "receipts": {
                            "runner": "d" * 64,
                            "validator": "e" * 64,
                            "binding": quality_binding(self.index, self.digest, key),
                        },
                    }
                report = {
                    "schemaVersion": "alk-ci-probe.v1",
                    "status": "MATCH",
                    "main": MAIN,
                    "cell": key,
                    "indexSha256": self.digest,
                    "environment": OBSERVED,
                    "producer": self.index["cells"][key],
                    "quality": quality,
                }
                self.reports[key] = report
                job = provider_job(
                    ci.probe_name(key),
                    7100 + number,
                    [ci.PROBE, ci.PROBE_UPLOAD, ci.UPLOAD_LOG + "success"],
                    MAIN,
                    MAIN["sha"],
                )
                self.current_jobs.append(job)
                self.add_artifact(key, 8100 + number, {"probe.json": report}, job)
        self.sync_counts()

    def reset_api(self):
        self.api = ci.GitHub(ci.REPOSITORY, "unit-token", now=NOW)
        self.api.opener = self
        self.requests = []

    def sync_counts(self):
        self.routes[f"/actions/runs/{MAIN['run']}/attempts/{MAIN['attempt']}/jobs?per_page=100"]["total_count"] = len(
            self.current_jobs
        )
        self.routes[f"/actions/runs/{MAIN['run']}/artifacts?per_page=100"]["total_count"] = len(self.current_artifacts)

    def name(self, key):
        return ci.artifact_name("main-candidate" if key is None else "main-probe", MAIN["run"], MAIN["attempt"], key)

    def artifact(self, key):
        return next(row for row in self.current_artifacts if row["name"] == self.name(key))

    def job(self, key):
        return next(
            row for row in self.current_jobs if row["name"] == (ci.CANDIDATE_JOB if key is None else ci.probe_name(key))
        )

    def add_artifact(self, key, identifier, members, job):
        raw = zipped([(name, ci.json_bytes(body)) for name, body in members.items()])
        self.archives[str(identifier)] = raw
        artifact = provider_artifact(self.name(key), identifier, raw, MAIN, MAIN["sha"], job["id"])
        bind_artifact_origin(job, ci.CANDIDATE_UPLOAD if key is None else ci.PROBE_UPLOAD, artifact)
        self.current_artifacts.append(artifact)
        self.routes[f"/actions/artifacts/{identifier}"] = artifact

    def remove(self, key):
        artifact = self.artifact(key)
        self.current_artifacts.remove(artifact)
        route = f"/actions/artifacts/{artifact['id']}"
        del self.routes[route]
        self.blocked.add(self.api.base + route)
        self.sync_counts()

    def update_report(self, key):
        row = self.artifact(key)
        raw = zipped([("probe.json", ci.json_bytes(self.reports[key]))])
        row.update(digest="sha256:" + ci.sha256(raw), size_in_bytes=len(raw))
        self.archives[str(row["id"])] = raw
        bind_artifact_origin(self.job(key), ci.PROBE_UPLOAD, row)

    def open(self, request, *, timeout):
        if request.full_url in self.blocked:
            raise urllib.error.URLError("unit transport unavailable")
        if request.full_url.rsplit("/", 1)[-1] in self.interrupted and not request.full_url.startswith(self.api.base):
            raise http.client.IncompleteRead(b"partial archive")
        return super().open(request, timeout=timeout)

    def add_main_full(self, selected=None):
        for number, (key, (role, cell, name)) in enumerate(ci.CELLS.items(), 1):
            if selected is not None and key not in selected:
                continue
            steps = [
                ci.PREPARE,
                "Restore versioned release test fixture",
                *ci.SUITE_STEPS[role],
                ci.RECORD,
                ci.CELL_UPLOAD,
            ]
            if ci.is_windows315(role, cell):
                steps.extend((ci.BACKEND, ci.BACKEND_AFTER))
            job = provider_job(name, 9000 + number, steps, MAIN, MAIN["sha"])
            if key == ci.FRESH_MAIN_CELL:
                job["labels"] = ["macos-26-intel"]
            self.current_jobs.append(job)
            raw = zipped([("fresh.json", b"{}")])
            artifact = provider_artifact(
                ci.artifact_name("main-full", MAIN["run"], MAIN["attempt"], key),
                10000 + number,
                raw,
                MAIN,
                MAIN["sha"],
                job["id"],
            )
            bind_artifact_origin(job, ci.CELL_UPLOAD, artifact)
            self.current_artifacts.append(artifact)
        for name, identifier, steps in (
            (ci.DECISION_JOB, 12000, [ci.DECISION_STEP]),
            (
                ci.MAIN_CHECKS_JOB,
                12001,
                [
                    *ci.MAIN_GATES,
                    "Validate CI security and test discovery",
                    "Validate skill parity",
                    "Build exact main distributions",
                    "Smoke-test those distributions",
                    ci.MAIN_CHECKS_UPLOAD,
                ],
            ),
        ):
            self.current_jobs.append(provider_job(name, identifier, steps, MAIN, MAIN["sha"]))
        raw = zipped([("main-package-build.json", b"{}"), ("main-packaging-smoke.json", b"{}")])
        artifact = provider_artifact(
            ci.artifact_name("main-checks", MAIN["run"], MAIN["attempt"]), 12002, raw, MAIN, MAIN["sha"], 12001
        )
        checks = next(job for job in self.current_jobs if job["name"] == ci.MAIN_CHECKS_JOB)
        bind_artifact_origin(checks, ci.MAIN_CHECKS_UPLOAD, artifact)
        self.current_artifacts.append(artifact)
        self.archives[str(artifact["id"])] = raw
        self.sync_counts()


def fixture_index(evidence: dict, *, mixed: bool = False) -> dict:
    cells = evidence["cells"]
    if not mixed:
        cells = {key: {k: v for k, v in row.items() if k != "producerAttempt"} for key, row in cells.items()}
    return {
        **evidence,
        "schemaVersion": ci.INDEX_V2 if mixed else ci.INDEX_V1,
        "main": MAIN,
        "source": SOURCE,
        "cells": cells,
    }


def valid_index() -> tuple[dict, dict[str, bytes]]:
    fixture = ProviderFixture()
    evidence, coverage = ci.find_candidate(fixture.api, MAIN, SOURCE)
    return fixture_index(evidence), coverage


def quality_binding(index: dict, digest: str, key: str) -> dict:
    row = index["cells"][key]
    return {
        "indexSha256": digest,
        "cell": key,
        "coverageSha256": row["coverageSha256"],
        "environmentSha256": row["environmentSha256"],
        "main": MAIN,
        "sourceTree": TREE,
        "policySha256": SOURCE["inputs"][ci.POLICY],
        "producer": {
            **index["pr"],
            "attempt": row.get("producerAttempt", index["pr"]["attempt"]),
            "job": row["job"],
            "artifact": row["artifact"],
        },
    }


class CiEvidenceReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        frozen = (ROOT / FROZEN_WORKFLOW).read_bytes()
        self.assertEqual(ci.sha256(frozen), FROZEN_WORKFLOW_SHA256)
        patcher = mock.patch.object(Path, "read_text", _frozen_workflow_text)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pr_execution_outcome_pairs(self):
        for conclusion in (
            "success",
            "action_required",
            "cancelled",
            "failure",
            "neutral",
            "skipped",
            "stale",
            "startup_failure",
            "timed_out",
        ):
            with self.subTest(conclusion=conclusion):
                self.assertEqual(
                    ci.pr_outcome_passes({"status": "completed", "conclusion": conclusion}),
                    conclusion == "success",
                )
        for status in ("queued", "in_progress", "waiting", "pending", "requested"):
            with self.subTest(status=status):
                self.assertFalse(ci.pr_outcome_passes({"status": status, "conclusion": None}))
        for invalid in (
            {"status": "completed", "conclusion": None},
            {"status": "completed", "conclusion": "unknown"},
            {"status": "completed", "conclusion": []},
            {"status": "in_progress", "conclusion": "success"},
            {"status": "requested"},
            {"status": [], "conclusion": None},
            {"conclusion": None},
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ci.ProofError, "invalid PR execution"):
                ci.pr_outcome_passes(invalid)

    def test_malformed_pr_outcome_does_not_emit_fallback_candidate(self):
        for target, pair in itertools.product(("run", "job"), ((None, "failure"), ("failure", None))):
            with self.subTest(target=target, pair=pair), tempfile.TemporaryDirectory() as folder:
                fixture = ProviderFixture()
                if target == "run":
                    endpoint = f"/actions/runs/{PR['run']}/attempts/{PR['attempt']}"
                    fixture.routes[endpoint] = {**fixture.run, "conclusion": pair[1]}
                    fixture.run["conclusion"] = pair[0]
                else:
                    for job, conclusion in zip(fixture.jobs[:2], pair, strict=True):
                        job.update(status="completed", conclusion=conclusion)
                out = Path(folder) / "candidate.json"
                with (
                    mock.patch.object(ci, "main_context", return_value=(MAIN, SOURCE)),
                    mock.patch.object(ci, "GitHub", return_value=fixture.api),
                    mock.patch.object(ci, "native_output"),
                    self.assertRaisesRegex(ci.ProofError, "invalid PR execution status/conclusion pair"),
                ):
                    ci.candidate(Path(folder), ci.REPOSITORY, MAIN["sha"], out)
                self.assertFalse(out.exists())

    def test_malformed_observed_outcome_precedes_provider_fallback(self):
        prefix = f"/actions/runs/{PR['run']}/attempts/"
        prior_jobs = f"{prefix}{PR['attempt'] - 1}/jobs?per_page=100"
        for target, valid in itertools.product(("listed-run", "selected-job"), (True, False)):
            with self.subTest(target=target, valid=valid), tempfile.TemporaryDirectory() as folder:
                fixture = ProviderFixture()
                row = fixture.run if target == "listed-run" else fixture.jobs[0]
                row["conclusion"] = "success" if valid else None
                next_read = f"{prefix}{PR['attempt']}" if target == "listed-run" else prior_jobs
                if target == "selected-job":
                    fixture.job_listing.update(total_count=1, jobs=[row])
                    for attempt in range(PR["attempt"] - 1, 0, -1):
                        fixture.routes[f"{prefix}{attempt}/jobs?per_page=100"] = {"total_count": 0, "jobs": []}
                interrupted = next_read if target == "listed-run" else None

                def provider_json(endpoint, read=fixture.api.json, blocked=interrupted):
                    if endpoint == blocked:
                        raise ci.ProviderUnavailable("fixture exact-attempt read interrupted")
                    return read(endpoint)

                out = Path(folder) / "candidate.json"
                with (
                    mock.patch.object(fixture.api, "json", side_effect=provider_json) as request,
                    mock.patch.object(ci, "main_context", return_value=(MAIN, SOURCE)),
                    mock.patch.object(ci, "GitHub", return_value=fixture.api),
                    mock.patch.object(ci, "native_output"),
                ):
                    if valid:
                        ci.candidate(Path(folder), ci.REPOSITORY, MAIN["sha"], out)
                        receipt = ci.read_object(out)
                        self.assertEqual(receipt["status"], "UNAVAILABLE")
                        reason = "interrupted" if target == "listed-run" else "bounded attempt history"
                        self.assertIn(reason, receipt["reason"])
                        self.assertIn(mock.call(next_read), request.call_args_list)
                    else:
                        with self.assertRaisesRegex(ci.ProofError, "invalid PR execution status/conclusion pair"):
                            ci.candidate(Path(folder), ci.REPOSITORY, MAIN["sha"], out)
                        self.assertFalse(out.exists())
                        self.assertNotIn(mock.call(next_read), request.call_args_list)
                if valid:
                    with tempfile.TemporaryDirectory() as decision_folder:
                        decision = self.decide_fixture(CurrentFixture("UNAVAILABLE", mixed=True), Path(decision_folder))
                    self.assertEqual(decision["mode"], "FULL")
                    self.assertEqual(ci.fresh_keys(decision), set(ci.CELLS))

    def selective_pr_fixture(self, *, carried: bool = False) -> tuple[ProviderFixture, list[str]]:
        fixture = ProviderFixture()
        old_attempt = PR["attempt"] - 1
        old_route = f"/actions/runs/{PR['run']}/attempts/{old_attempt}/jobs?per_page=100"
        keys = list(ci.CELLS)
        for key, job, artifact in zip(keys[1:], fixture.jobs[1:], fixture.artifacts[1:], strict=True):
            job["run_attempt"] = old_attempt
            with zipfile.ZipFile(io.BytesIO(fixture.archives[str(artifact["id"])])) as archive:
                members = {name: archive.read(name) for name in archive.namelist()}
            receipt = ci.strict_json(members["cell-evidence.json"])
            receipt["invocation"]["attempt"] = old_attempt
            members["cell-evidence.json"] = ci.json_bytes(receipt)
            raw = zipped(list(members.items()))
            artifact.update(
                name=ci.artifact_name("pr-ci", PR["run"], old_attempt, key),
                size_in_bytes=len(raw),
                digest="sha256:" + ci.sha256(raw),
            )
            fixture.archives[str(artifact["id"])] = raw
            bind_artifact_origin(job, ci.CELL_UPLOAD, artifact)
        current_job = fixture.jobs[0]
        prior_same_cell = {
            **current_job,
            "id": 990,
            "run_attempt": old_attempt,
            "check_run_url": f"{fixture.api.base}/check-runs/990",
        }
        historical_job = provider_job(
            "historical auxiliary job",
            991,
            [],
            {**PR, "attempt": old_attempt},
            HEAD,
        )
        current_rows = [current_job]
        if carried:
            for job in fixture.jobs[1:]:
                job.update(started_at=STARTED, completed_at=COMPLETED, runner_id=100)
                copy_id = job["id"] + 10_000
                carried_row = copy.deepcopy(job)
                carried_row.update(
                    id=copy_id,
                    run_attempt=PR["attempt"],
                    check_run_url=f"{fixture.api.base}/check-runs/{copy_id}",
                )
                current_rows.append(carried_row)
        fixture.job_listing.update(total_count=len(current_rows), jobs=current_rows)
        fixture.routes[old_route] = {"total_count": 26, "jobs": [prior_same_cell, historical_job, *fixture.jobs[1:]]}
        return fixture, keys

    def test_selective_pr_attempt_binds_untouched_archives_and_masks_unsuccessful_jobs(self):
        fixture, keys = self.selective_pr_fixture()
        old_attempt = PR["attempt"] - 1
        current_job = fixture.jobs[0]
        proof, _ = ci.find_candidate(fixture.api, MAIN, SOURCE)
        self.assertEqual(proof["cells"][keys[0]]["producerAttempt"], PR["attempt"])
        self.assertTrue(all(proof["cells"][key]["producerAttempt"] == old_attempt for key in keys[1:]))
        self.assertEqual(proof["provider"], {"authenticated": 37, "total": 62})
        for status, conclusion in (("completed", "failure"), ("completed", "cancelled"), ("in_progress", None)):
            with self.subTest(status=status, conclusion=conclusion):
                current_job.update(status=status, conclusion=conclusion)
                fixture.api = ci.GitHub(ci.REPOSITORY, "unit-token", now=NOW)
                fixture.api.opener = fixture
                with self.assertRaisesRegex(ci.ApplicabilityChanged, "newest PR suite did not pass"):
                    ci.find_candidate(fixture.api, MAIN, SOURCE)
        fixture.api = ci.GitHub(ci.REPOSITORY, "unit-token", now=NOW)
        fixture.api.opener = fixture
        with (
            tempfile.TemporaryDirectory() as folder,
            mock.patch.object(ci, "main_context", return_value=(MAIN, SOURCE)),
            mock.patch.object(ci, "GitHub", return_value=fixture.api),
            mock.patch.object(ci, "native_output"),
        ):
            target = Path(folder) / "candidate.json"
            ci.candidate(Path(folder), ci.REPOSITORY, MAIN["sha"], target)
            unavailable = ci.read_object(target)
            self.assertEqual(unavailable["schemaVersion"], ci.INDEX_V2)
            self.assertEqual(unavailable["status"], "UNAVAILABLE")
            self.assertIn("newest PR suite did not pass", unavailable["reason"])
        with tempfile.TemporaryDirectory() as folder:
            decision = self.decide_fixture(CurrentFixture("UNAVAILABLE", mixed=True), Path(folder))
        self.assertEqual(decision["mode"], "FULL")
        self.assertEqual(ci.fresh_keys(decision), set(ci.CELLS))

    def test_carried_attempt_rows_resolve_and_rebind_actual_producers(self) -> None:
        fixture, keys = self.selective_pr_fixture(carried=True)
        proof, _ = ci.find_candidate(fixture.api, MAIN, SOURCE)
        self.assertEqual(proof["cells"][keys[0]]["producerAttempt"], PR["attempt"])
        for key, original, copied in zip(
            keys[1:],
            fixture.jobs[1:],
            fixture.job_listing["jobs"][1:],
            strict=True,
        ):
            self.assertNotEqual(original["id"], copied["id"])
            self.assertEqual(proof["cells"][key]["job"], original["id"])
            self.assertEqual(proof["cells"][key]["producerAttempt"], PR["attempt"] - 1)
        self.assertEqual(proof["provider"], {"authenticated": 37, "total": 62})
        api = ci.GitHub(ci.REPOSITORY, "unit-token", now=NOW)
        api.opener = fixture
        fixture.requests.clear()
        ci.rebind_pr_cells(api, MAIN, proof, set(keys))
        history = [url for url, _ in fixture.requests if f"/actions/runs/{PR['run']}/attempts/" in url]
        self.assertEqual(len([url for url in history if "/jobs?" in url]), 2)
        self.assertFalse(any(url.endswith("/zip") for url, _ in fixture.requests))

    def test_carried_attempt_rows_refuse_bad_outcomes_and_origins(self) -> None:
        cases = {
            "failed": (ci.ApplicabilityChanged, "newest PR suite did not pass"),
            "malformed": (ci.ProofError, "invalid PR execution status/conclusion pair"),
            "runner": (ci.ProofError, "carried PR job execution differs"),
            "timestamp": (ci.ProofError, "carried PR job execution differs"),
            "digest": (ci.ProofError, "carried PR artifact origin differs"),
            "foreign": (ci.ProofError, "carried PR artifact origin differs"),
            "missing": (ci.ProviderUnavailable, "selected PR artifact absent or expired"),
            "expired": (ci.ProviderUnavailable, "outside bounded attempt history"),
        }
        for case, (error, message) in cases.items():
            with self.subTest(case=case):
                fixture, _ = self.selective_pr_fixture(carried=True)
                job = fixture.job_listing["jobs"][1]
                artifact = fixture.artifacts[1]
                if case in {"failed", "malformed"}:
                    job["conclusion"] = "failure" if case == "failed" else None
                elif case == "runner":
                    job["runner_id"] += 1
                elif case == "timestamp":
                    job["started_at"] = "2026-10-12T11:00:01Z"
                elif case == "digest":
                    bind_artifact_origin(job, ci.CELL_UPLOAD, {**artifact, "digest": f"sha256:{'f' * 64}"})
                elif case == "foreign":
                    bind_artifact_origin(job, ci.CELL_UPLOAD, fixture.artifacts[2])
                elif case == "missing":
                    fixture.artifacts.remove(artifact)
                    fixture.artifact_listing["total_count"] -= 1
                else:
                    artifact["expired"] = True
                with self.assertRaisesRegex(error, message):
                    ci.find_candidate(fixture.api, MAIN, SOURCE)

    def test_carried_origin_outside_history_is_unavailable_without_fetch(self) -> None:
        fixture, keys = self.selective_pr_fixture(carried=True)
        attempt = PR["attempt"] - 1 + ci.PR_ATTEMPT_WINDOW
        job = {**fixture.job_listing["jobs"][1], "run_attempt": attempt}
        artifacts = {row["name"]: row for row in fixture.artifacts}
        with self.assertRaisesRegex(ci.ProviderUnavailable, "outside bounded attempt history"):
            ci.carried_pr_job(fixture.api, {**PR, "attempt": attempt}, job, artifacts, keys[1], {})
        self.assertEqual(fixture.requests, [])

    def test_mixed_main_records_only_fresh_suites_and_rebinds_producers(self):
        fixture = CurrentFixture(mixed=True)
        extra_fresh = "ci/ubuntu-latest-py3.11"
        probe_archive = fixture.artifact(extra_fresh)
        fixture.blocked.add(probe_archive["archive_download_url"])
        with tempfile.TemporaryDirectory() as folder:
            decision = self.decide_fixture(fixture, Path(folder))
        self.assertEqual(decision["mode"], "PARTIAL_REUSE")
        fresh = {ci.FRESH_MAIN_CELL, extra_fresh}
        self.assertEqual(ci.fresh_keys(decision), fresh)
        self.assertEqual(
            ci.family_outcomes(decision), {"test": "success", "foundation": "skipped", "quality": "skipped"}
        )
        self.assertEqual(
            ci.fresh_matrix("ci", fresh),
            {"include": [{"python": "3.11", "os": "ubuntu-latest"}, {"python": "3.11", "os": "macos-latest"}]},
        )
        self.assertEqual(ci.fresh_matrix("quality", fresh), {"include": []})
        self.assertLessEqual(fixture.api.total_requests, 80)
        fixture.add_main_full(fresh)
        jobs = {job["name"]: job for job in fixture.current_jobs}
        artifacts = {row["name"]: row for row in fixture.current_artifacts}
        fixture.reset_api()
        graph = ci.main_job_graph(fixture.api, MAIN, decision, jobs, artifacts)
        self.assertEqual(set(graph["freshSuites"]), fresh)
        self.assertLessEqual(fixture.api.auth_requests, 48)
        self.assertLessEqual(fixture.api.total_requests, 80)
        self.assertFalse(
            any(
                f"/artifacts/{row['artifact']}/zip" in url
                for url, _ in fixture.requests
                for row in fixture.index["cells"].values()
            )
        )
        changed = copy.deepcopy(decision)
        changed["schemaVersion"] = ci.DECISION_V1
        with self.assertRaises(ci.ProofError):
            ci.decision_proof(changed, MAIN, SOURCE)
        changed = copy.deepcopy(decision)
        del changed["cells"][extra_fresh]
        with self.assertRaises(ci.ProofError):
            ci.decision_proof(changed, MAIN, SOURCE)
        changed = copy.deepcopy(decision)
        changed["cells"][ci.FRESH_MAIN_CELL] = copy.deepcopy(changed["cells"]["ci/ubuntu-latest-py3.12"])
        with self.assertRaises(ci.ProofError):
            ci.decision_proof(changed, MAIN, SOURCE)
        unstable_name = ci.CELLS[ci.FRESH_MAIN_CELL][2]
        removed = jobs.pop(unstable_name)
        fixture.reset_api()
        with self.assertRaises(ci.ProofError):
            ci.main_job_graph(fixture.api, MAIN, decision, jobs, artifacts)
        jobs[unstable_name] = removed
        removed["labels"] = ["macos-latest"]
        fixture.reset_api()
        with self.assertRaisesRegex(ci.ProofError, "unstable suite runner differs"):
            ci.main_job_graph(fixture.api, MAIN, decision, jobs, artifacts)
        removed["labels"] = ["macos-26-intel"]
        reused = fixture.index["cells"]["ci/ubuntu-latest-py3.12"]
        reused_artifact = next(row for row in fixture.artifacts if row["id"] == reused["artifact"])
        reused_artifact["expired"] = True
        fixture.reset_api()
        with self.assertRaises(ci.ProofError):
            ci.main_job_graph(fixture.api, MAIN, decision, jobs, artifacts)

    def test_native_origin_accepts_creation_outside_upload_interval_without_job_id(self):
        for created in ("2026-10-12T11:02:23Z", "2026-10-12T10:59:37Z"):
            with self.subTest(created=created):
                fixture = ProviderFixture()
                artifact = fixture.artifacts[0]
                self.assertNotIn("job_id", artifact)
                self.assertNotIn("job_id", artifact["workflow_run"])
                artifact["created_at"] = created
                evidence, _ = ci.find_candidate(fixture.api, MAIN, SOURCE)
                self.assertEqual(evidence["status"], "CANDIDATE")
                self.assertEqual(evidence["provider"], {"authenticated": 36, "total": 61})

    def test_native_origin_rejects_replacement_and_invalid_provider_markers(self):
        cases = (
            "replacement-id",
            "wrong-digest",
            "other-job-id",
            "wrong-job",
            "wrong-attempt",
            "wrong-cell",
            "missing",
            "duplicate",
            "malformed",
            "empty-id",
            "zero-id",
            "negative-id",
            "bad-hash",
            "failed",
            "skipped",
            "running",
            "before-upload",
            "before-upload-in-list",
            "upload-name-collision",
        )
        for case in cases:
            with self.subTest(case=case):
                fixture = ProviderFixture()
                artifact, job = fixture.artifacts[0], fixture.jobs[0]
                marker = next(step for step in job["steps"] if step["name"].startswith(ci.ORIGIN_PREFIX))
                if case == "replacement-id":
                    artifact["id"] += 100000
                elif case == "wrong-digest":
                    artifact["digest"] = "sha256:" + "0" * 64
                elif case == "other-job-id":
                    marker["name"] = f"{ci.ORIGIN_PREFIX} {fixture.artifacts[1]['id']} {artifact['digest'][7:]}"
                elif case == "wrong-job":
                    artifact["workflow_run"]["job_id"] = fixture.jobs[1]["id"]
                elif case == "wrong-attempt":
                    job["run_attempt"] = 1
                elif case == "wrong-cell":
                    artifact["name"] = fixture.artifacts[1]["name"]
                elif case == "missing":
                    job["steps"].remove(marker)
                elif case == "duplicate":
                    job["steps"].append(dict(marker))
                elif case in {"malformed", "empty-id", "zero-id", "negative-id", "bad-hash"}:
                    identifier = (
                        ""
                        if case == "empty-id"
                        else "0"
                        if case == "zero-id"
                        else "-1"
                        if case == "negative-id"
                        else str(artifact["id"])
                    )
                    digest = "invalid" if case == "bad-hash" else artifact["digest"][7:]
                    marker["name"] = (
                        "malformed " + ci.ORIGIN_PREFIX
                        if case == "malformed"
                        else f"{ci.ORIGIN_PREFIX} {identifier} {digest}"
                    )
                elif case in {"failed", "skipped"}:
                    marker["conclusion"] = "failure" if case == "failed" else "skipped"
                elif case == "running":
                    marker["status"] = "in_progress"
                elif case == "before-upload":
                    marker["number"] = 1
                elif case == "before-upload-in-list":
                    job["steps"].remove(marker)
                    job["steps"].insert(0, marker)
                elif case == "upload-name-collision":
                    next(step for step in job["steps"] if step["name"] == ci.CELL_UPLOAD)["conclusion"] = "failure"
                with self.assertRaises(ci.ProofError):
                    ci.find_candidate(fixture.api, MAIN, SOURCE)

    def test_native_origin_preserves_creation_and_expiry_policy(self):
        changes = (
            {"created_at": "2026-10-11T10:00:00Z"},
            {"created_at": "2026-10-12T12:00:01Z"},
            {"created_at": "invalid"},
            {"expired": True},
            {"expires_at": "2026-10-12T12:00:00Z"},
        )
        for change in changes:
            with self.subTest(change=change):
                fixture = ProviderFixture()
                fixture.artifacts[0].update(change)
                with self.assertRaises(ci.ProofError):
                    ci.find_candidate(fixture.api, MAIN, SOURCE)

    def test_origin_optional_eligibility_cannot_bypass_required_or_raw_success(self):
        fixture = ProviderFixture()
        artifact, job = fixture.artifacts[0], fixture.jobs[0]
        with self.assertRaises(ci.ProofError):
            ci.joined_artifact(
                {artifact["name"]: artifact},
                artifact["name"],
                job,
                ci.CELL_UPLOAD,
                run=PR["run"],
                repository=REPO["id"],
                head=HEAD,
                now=NOW,
                optional_sender=False,
            )
        fixture = CurrentFixture()
        with self.assertRaises(ci.ProofError):
            ci.joined_artifact(
                {row["name"]: row for row in fixture.current_artifacts},
                fixture.name(None),
                fixture.job(None),
                ci.CANDIDATE_UPLOAD,
                run=MAIN["run"],
                repository=REPO["id"],
                head=MAIN["sha"],
                now=NOW,
                optional_sender=False,
            )

    def test_optional_failed_sender_without_origin_still_inspects_available_corruption(self):
        for key in (None, next(iter(ci.CELLS))):
            for corrupt in ("none", "archive", "body"):
                with self.subTest(key=key, corrupt=corrupt), tempfile.TemporaryDirectory() as folder:
                    fixture = CurrentFixture()
                    job = fixture.job(key)
                    job["steps"][-1]["name"] = ci.UPLOAD_LOG + "failure"
                    job["steps"] = [step for step in job["steps"] if not step["name"].startswith(ci.ORIGIN_PREFIX)]
                    if corrupt == "archive":
                        fixture.artifact(key)["digest"] = "sha256:" + "0" * 64
                    elif corrupt == "body":
                        invalid = copy.deepcopy(fixture.index if key is None else fixture.reports[key])
                        if key is None:
                            invalid["source"]["sha"] = "0" * 40
                        else:
                            invalid["main"]["sha"] = "0" * 40
                        raw = zipped(
                            [("reuse-candidate.json" if key is None else "probe.json", ci.json_bytes(invalid))]
                        )
                        row = fixture.artifact(key)
                        row.update(digest="sha256:" + ci.sha256(raw), size_in_bytes=len(raw))
                        fixture.archives[str(row["id"])] = raw
                    if corrupt == "none":
                        self.assertEqual(self.decide_fixture(fixture, Path(folder))["mode"], "FULL")
                    else:
                        with self.assertRaises(ci.ProofError):
                            self.decide_fixture(fixture, Path(folder))

    def test_main_graph_and_publication_receiver_require_native_origin(self):
        for mixed in (False, True):
            with self.subTest(mixed=mixed):
                self.check_main_graph_and_publication(mixed)

    def check_main_graph_and_publication(self, mixed):
        fixture = CurrentFixture(mixed=mixed)
        with tempfile.TemporaryDirectory() as folder:
            decision = self.decide_fixture(fixture, Path(folder))
        fresh = ci.fresh_keys(decision)
        fixture.add_main_full(fresh)
        jobs = {job["name"]: job for job in fixture.current_jobs}
        artifacts = {row["name"]: row for row in fixture.current_artifacts}
        fixture.reset_api()
        graph = ci.main_job_graph(fixture.api, MAIN, decision, jobs, artifacts)
        self.assertEqual(set(graph["freshSuites"]), fresh)
        checks_job = jobs[ci.MAIN_CHECKS_JOB]
        checks_marker = next(step for step in checks_job["steps"] if step["name"].startswith(ci.ORIGIN_PREFIX))
        saved = checks_marker["name"]
        checks_marker["name"] = ci.ORIGIN_PREFIX + " 1 " + "0" * 64
        fixture.reset_api()
        with self.assertRaises(ci.ProofError):
            ci.main_job_graph(fixture.api, MAIN, decision, jobs, artifacts)
        checks_marker["name"] = saved
        proof = {
            "schemaVersion": ci.TERMINAL_V2 if mixed else ci.TERMINAL_V1,
            "status": "PASS",
            "main": MAIN,
            "source": SOURCE,
            "decision": decision,
            "decisionSha256": ci.sha256(ci.json_bytes(decision)),
            "outcomes": {
                "candidate": "success",
                "decide": "success",
                "main-checks": "success",
                **ci.family_outcomes(decision),
            },
            "graph": graph,
            "checks": {"unit": "package proof separately validated"},
            "completeSuitesRun": len(fresh),
        }
        terminal = provider_job(ci.TERMINAL_JOB, 14000, [ci.TERMINAL_STEP, ci.TERMINAL_UPLOAD], MAIN, MAIN["sha"])
        raw = zipped([("qualification.json", ci.json_bytes(proof))])
        artifact = provider_artifact(
            ci.artifact_name("main-qualification", MAIN["run"], MAIN["attempt"]),
            14001,
            raw,
            MAIN,
            MAIN["sha"],
            terminal["id"],
        )
        bind_artifact_origin(terminal, ci.TERMINAL_UPLOAD, artifact)
        jobs[ci.TERMINAL_JOB] = terminal
        artifacts[artifact["name"]] = artifact
        fixture.archives[str(artifact["id"])] = raw
        codeql_run = {"run": 16000, "attempt": 1}
        codeql_job = provider_job(
            "CodeQL / Python",
            16001,
            ["Run github/codeql-action/analyze@1fc58d04a4d4374f921bdac573c3811c240f9c26"],
            codeql_run,
            MAIN["sha"],
        )
        for run_id, attempt, workflow in ((MAIN["run"], MAIN["attempt"], 120), (16000, 1, 121)):
            fixture.routes[f"/actions/runs/{run_id}"] = {
                **fixture.run,
                "id": run_id,
                "run_attempt": attempt,
                "workflow_id": workflow,
                "event": "push",
                "head_sha": MAIN["sha"],
                "head_branch": "main",
                "path": ci.WORKFLOW if workflow == 120 else ".github/workflows/codeql.yml",
            }
        terminal_marker = next(step for step in terminal["steps"] if step["name"].startswith(ci.ORIGIN_PREFIX))
        provider_jobs = ci.provider_jobs
        artifact_rows = ci.artifact_rows

        def jobs_for(api, run, attempt):
            if run == MAIN["run"]:
                return jobs
            if run == codeql_run["run"]:
                return {"CodeQL / Python": codeql_job}
            return provider_jobs(api, run, attempt)

        def archives_for(api, run):
            return artifacts if run == MAIN["run"] else artifact_rows(api, run)

        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt):
                fixture.reset_api()
                if corrupt:
                    terminal_marker["name"] = ci.ORIGIN_PREFIX + " 1 " + artifact["digest"][7:]
                with (
                    mock.patch.object(ci, "repository_identity"),
                    mock.patch.object(ci, "workflow_id", side_effect=[120, 121] if not corrupt else [120]),
                    mock.patch.object(
                        ci,
                        "verified_push_run",
                        side_effect=[(MAIN["run"], MAIN["attempt"]), (16000, 1)]
                        if not corrupt
                        else [(MAIN["run"], MAIN["attempt"])],
                    ),
                    mock.patch.object(ci, "provider_jobs", side_effect=jobs_for),
                    mock.patch.object(ci, "artifact_rows", side_effect=archives_for),
                    mock.patch.object(ci, "main_checks_evidence", return_value=proof["checks"]),
                ):
                    if corrupt:
                        with self.assertRaises(ci.ProofError):
                            ci.verified_main(fixture.api, SOURCE, REPO["id"])
                    else:
                        self.assertEqual(ci.verified_main(fixture.api, SOURCE, REPO["id"])["verifiedSha"], MAIN["sha"])

    def test_all_nine_producers_bind_exact_upload_outputs(self):
        workflow = (ROOT / ci.WORKFLOW).read_text(encoding="utf-8")
        jobs = dict(re.findall(r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow.split("jobs:\n", 1)[1]))
        producers = {
            "test": (ci.CELL_UPLOAD, "suite-evidence-upload", False),
            "foundation": (ci.CELL_UPLOAD, "suite-evidence-upload", False),
            "quality": (ci.CELL_UPLOAD, "suite-evidence-upload", False),
            "candidate": (ci.CANDIDATE_UPLOAD, "evidence-upload", True),
            **{f"probe-{role}": (ci.PROBE_UPLOAD, "evidence-upload", True) for role in ci.ROLES},
            "main-checks": (ci.MAIN_CHECKS_UPLOAD, "main-checks-upload", False),
            "main-qualification": (ci.TERMINAL_UPLOAD, "main-qualification-upload", False),
        }
        for job, (upload, identifier, optional) in producers.items():
            with self.subTest(job=job):
                steps = re.findall(r"(?ms)^      - name: .*?(?=^      - name:|\Z)", jobs[job])
                position = next(
                    index for index, step in enumerate(steps) if step.startswith("      - name: " + upload + "\n")
                )
                uploader, marker = steps[position], steps[position + 1]
                self.assertIn("        id: " + identifier + "\n", uploader)
                self.assertIn("actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9", uploader)
                expected = (
                    "      - name: Record artifact origin ${{ steps."
                    + identifier
                    + ".outputs.artifact-id }} ${{ steps."
                    + identifier
                    + ".outputs.artifact-digest }}\n"
                )
                self.assertTrue(marker.startswith(expected))
                self.assertIn("        run: 'true'", marker)
                if optional:
                    self.assertIn("        if: steps." + identifier + ".outcome == 'success'", marker)
                    self.assertTrue(steps[position + 2].startswith("      - name: Record optional upload "))
                    self.assertIn("        if: always()", steps[position + 2])
                else:
                    self.assertNotIn("        if:", marker)
        self.assertEqual(workflow.count("      - name: Record artifact origin "), 9)
        self.assertNotIn("Record artifact origin", jobs["decide"])
        self.assertEqual(jobs["candidate"].count("retention-days: 2"), 1)

    def test_prepare_publishes_console_scripts_for_later_step_lookup(self):
        real_run = ci.subprocess.run
        for role in ("ci", "foundation", "quality", "main"):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                venv = ci.cell_python(root)
                console = venv.parent / ("agent-lifecycle.exe" if ci.os.name == "nt" else "agent-lifecycle")
                env_file, path_file = root / "github-env", root / "github-path"
                env_file.write_text("PRIOR=yes\n", encoding="utf-8")
                path_file.write_text("prior-registered\n", encoding="utf-8")
                calls = []

                def install(argv, **kwargs):
                    calls.append(argv)
                    self.assertEqual(env_file.read_text(encoding="utf-8"), "PRIOR=yes\n")
                    self.assertEqual(path_file.read_text(encoding="utf-8"), "prior-registered\n")
                    if argv[:2] == ["uv", "sync"]:
                        venv.parent.mkdir(parents=True)
                        venv.write_text("prepared interpreter", encoding="utf-8")
                    if "-e" in argv:
                        console.write_text("prepared console script", encoding="utf-8")
                        console.chmod(0o700)

                expected_uv = "0.12.5" if role == "quality" else "0.13.1"
                with (
                    mock.patch.dict(os.environ, {"GITHUB_ENV": str(env_file), "GITHUB_PATH": str(path_file)}),
                    mock.patch.object(ci, "command_output", return_value="uv " + expected_uv),
                    mock.patch.object(ci.subprocess, "run", side_effect=install),
                ):
                    ci.prepare(root, ci.sys.executable, role)
                self.assertEqual(
                    calls[-1],
                    ["uv", "pip", "install", "--python", str(venv), "--no-deps", "--no-build-isolation", "-e", "."],
                )
                self.assertEqual(path_file.read_text(encoding="utf-8"), "prior-registered\n" + str(venv.parent) + "\n")
                self.assertEqual(
                    env_file.read_text(encoding="utf-8"), "PRIOR=yes\nCELL_VENV_PYTHON=" + str(venv) + "\n"
                )
                child_env = dict(os.environ)
                child_env.pop("ALK_EXTERNAL_CONSUMER_EXECUTABLE", None)
                child_env.pop("PYTHONPATH", None)
                child_env["PATH"] = str(venv.parent) + os.pathsep + child_env.get("PATH", "")
                checked = real_run(
                    [ci.sys.executable, "-I", "-c", "import shutil; print(shutil.which('agent-lifecycle') or '')"],
                    cwd=root,
                    env=child_env,
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=10,
                )
                self.assertEqual(Path(checked.stdout.strip()).resolve(), console.resolve())
                self.assertEqual(
                    Path(shutil.which("agent-lifecycle", path=child_env["PATH"])).resolve(), console.resolve()
                )

    def test_prepare_rejects_missing_cli_and_failed_install_before_native_exports(self):
        for defect in ("missing-cli", "editable-failure"):
            with self.subTest(defect=defect), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                venv = ci.cell_python(root)
                env_file, path_file = root / "github-env", root / "github-path"
                env_file.write_text("PRIOR=yes\n", encoding="utf-8")
                path_file.write_text("prior-registered\n", encoding="utf-8")

                def install(argv, **kwargs):
                    if argv[:2] == ["uv", "sync"]:
                        venv.parent.mkdir(parents=True)
                        venv.write_text("prepared interpreter", encoding="utf-8")
                    if "-e" in argv and defect == "editable-failure":
                        raise ci.subprocess.CalledProcessError(1, argv)

                expected = ci.subprocess.CalledProcessError if defect == "editable-failure" else ci.ProofError
                with (
                    mock.patch.dict(os.environ, {"GITHUB_ENV": str(env_file), "GITHUB_PATH": str(path_file)}),
                    mock.patch.object(ci, "command_output", return_value="uv 0.13.1"),
                    mock.patch.object(ci.subprocess, "run", side_effect=install),
                    self.assertRaises(expected),
                ):
                    ci.prepare(root, ci.sys.executable, "ci")
                self.assertEqual(env_file.read_text(encoding="utf-8"), "PRIOR=yes\n")
                self.assertEqual(path_file.read_text(encoding="utf-8"), "prior-registered\n")

    def test_prepare_requires_both_command_files_before_install_or_exports(self):
        for missing in ("GITHUB_ENV", "GITHUB_PATH"):
            for value in (None, ""):
                with self.subTest(missing=missing, value=value), tempfile.TemporaryDirectory() as folder:
                    root = Path(folder).resolve()
                    venv = ci.cell_python(root)
                    console = venv.parent / ("agent-lifecycle.exe" if ci.os.name == "nt" else "agent-lifecycle")
                    env_file, path_file = root / "github-env", root / "github-path"
                    env_file.write_text("PRIOR=yes\n", encoding="utf-8")
                    path_file.write_text("prior-registered\n", encoding="utf-8")

                    def install(argv, *, venv=venv, console=console, **kwargs):
                        if argv[:2] == ["uv", "sync"]:
                            venv.parent.mkdir(parents=True)
                            venv.write_text("prepared interpreter", encoding="utf-8")
                        if "-e" in argv:
                            console.write_text("prepared console script", encoding="utf-8")

                    with (
                        mock.patch.dict(os.environ, {"GITHUB_ENV": str(env_file), "GITHUB_PATH": str(path_file)}),
                        mock.patch.object(ci, "command_output", return_value="uv 0.13.1"),
                        mock.patch.object(ci.subprocess, "run", side_effect=install) as commands,
                    ):
                        if value is None:
                            os.environ.pop(missing, None)
                        else:
                            os.environ[missing] = value
                        with self.assertRaisesRegex(ci.ProofError, "GitHub command files"):
                            ci.prepare(root, ci.sys.executable, "ci")
                    commands.assert_not_called()
                    self.assertFalse((root / ".venv").exists())
                    self.assertEqual(env_file.read_text(encoding="utf-8"), "PRIOR=yes\n")
                    self.assertEqual(path_file.read_text(encoding="utf-8"), "prior-registered\n")

    def test_prepare_rejects_reported_line_breaks_before_native_exports(self):
        for separator in ("\n", "\r"):
            with self.subTest(separator=repr(separator)), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                actual_venv = ci.cell_python(root)
                env_file, path_file = root / "github-env", root / "github-path"
                env_file.write_text("PRIOR=yes\n", encoding="utf-8")
                path_file.write_text("prior-registered\n", encoding="utf-8")
                reported_scripts = mock.MagicMock(spec=Path)
                reported_scripts.is_absolute.return_value = True
                reported_scripts.__str__.return_value = str(actual_venv.parent) + separator + "reported"
                reported_venv = mock.MagicMock(spec=Path)
                reported_venv.parent = reported_scripts
                reported_venv.is_file.return_value = True
                reported_venv.__str__.return_value = str(actual_venv) + separator + "reported"
                with (
                    mock.patch.dict(os.environ, {"GITHUB_ENV": str(env_file), "GITHUB_PATH": str(path_file)}),
                    mock.patch.object(ci, "cell_python", return_value=reported_venv),
                    mock.patch.object(ci, "command_output", return_value="uv 0.13.1"),
                    mock.patch.object(ci.subprocess, "run", return_value=mock.Mock(returncode=0)),
                    self.assertRaisesRegex(ci.ProofError, "invalid sealed cell script directory"),
                ):
                    ci.prepare(root, ci.sys.executable, "ci")
                self.assertEqual(env_file.read_text(encoding="utf-8"), "PRIOR=yes\n")
                self.assertEqual(path_file.read_text(encoding="utf-8"), "prior-registered\n")
                reported_scripts.__truediv__.assert_not_called()
                self.assertFalse((root / ".venv").exists())

    def test_positive_exact_attempt_squash_empty_run_association_and_budget(self) -> None:
        fixture = ProviderFixture()
        evidence, coverages = ci.find_candidate(fixture.api, MAIN, SOURCE)
        self.assertEqual(evidence["status"], "CANDIDATE")
        self.assertEqual(evidence["tested"], CHECKOUT)
        self.assertEqual(evidence["pr"], PR)
        self.assertEqual(set(evidence["cells"]), set(ci.CELLS))
        self.assertEqual(set(coverages), {key for key in ci.CELLS if key.startswith("quality/")})
        self.assertEqual(evidence["provider"], {"authenticated": 36, "total": 61})
        self.assertTrue(
            all(
                (authorization == "Bearer " + "unit-token") == url.startswith(fixture.api.base)
                for url, authorization in fixture.requests
            )
        )
        self.assertEqual(sum(url.endswith("/zip") for url, _ in fixture.requests), 25)
        self.assertFalse(any(re.search(r"/artifacts/\d+$", url) for url, _ in fixture.requests))

    def test_normal_merge_uses_the_same_tested_tree(self) -> None:
        fixture = ProviderFixture()
        evidence, _ = ci.find_candidate(fixture.api, MAIN, {**SOURCE, "parents": [BASE, HEAD]})
        self.assertEqual(evidence["tested"], CHECKOUT)

    def test_untrusted_stale_partial_mismatched_or_corrupt_evidence_is_refused(self) -> None:
        for case in (
            "fork",
            "permission",
            "trigger",
            "stale",
            "missing",
            "cross-attempt",
            "wrong-tree",
            "ambiguous",
            "wrong-job",
            "duplicate",
            "digest",
            "origin-id",
            "cancelled",
        ):
            with self.subTest(case=case):
                fixture = ProviderFixture()
                if case == "fork":
                    fixture.pull["head"] = {"sha": HEAD, "repo": {**REPO, "fork": True}}
                elif case == "permission":
                    fixture.routes[f"/collaborators/{ACTOR['login']}/permission"]["permission"] = "read"
                elif case == "trigger":
                    fixture.run["triggering_actor"] = {**ACTOR, "id": 66}
                elif case == "stale":
                    fixture.run["updated_at"] = "2026-10-01T11:00:00Z"
                elif case == "missing":
                    fixture.artifacts.pop()
                elif case == "cross-attempt":
                    fixture.jobs[0]["run_attempt"] = 1
                elif case == "wrong-tree":
                    fixture.routes[f"/git/commits/{SYNTHETIC}"]["tree"]["sha"] = "0" * 40
                elif case == "ambiguous":
                    fixture.routes[f"/commits/{MAIN['sha']}/pulls?per_page=100"].append(fixture.pull)
                elif case == "wrong-job":
                    fixture.artifacts[0]["job_id"] = fixture.jobs[1]["id"]
                elif case == "duplicate":
                    fixture.artifacts[1]["name"] = fixture.artifacts[0]["name"]
                elif case == "digest":
                    fixture.artifacts[0]["digest"] = "sha256:" + "0" * 64
                elif case == "origin-id":
                    marker = next(
                        step for step in fixture.jobs[0]["steps"] if step["name"].startswith(ci.ORIGIN_PREFIX)
                    )
                    marker["name"] = ci.ORIGIN_PREFIX + " 999999 " + fixture.artifacts[0]["digest"][7:]
                elif case == "cancelled":
                    fixture.run["conclusion"] = "cancelled"
                with self.assertRaises(ci.ProofError):
                    ci.find_candidate(fixture.api, MAIN, SOURCE)

    def test_archive_and_json_are_closed_and_bounded(self) -> None:
        good = b'{"a":1}'
        link = zipfile.ZipInfo("proof.json")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        cases = (
            [("../proof.json", good)],
            [("proof.json", b'{"x":1,"x":2}')],
            [("proof.json", b'{"x":1e999}')],
            [("proof.json", good), ("proof.json", good)],
            [("proof.json", good), ("extra.json", good)],
            [(link, good)],
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            for index, members in enumerate(cases):
                with self.subTest(index=index), self.assertRaises(ci.ProofError):
                    ci.archive_members(zipped(members), {"proof.json"}, 1024)
        with self.assertRaises(ci.ProofError):
            ci.archive_members(zipped([("proof.json", good)]), {"proof.json"}, 4)
        self.assertEqual(ci.archive_members(zipped([("proof.json", good)]), {"proof.json"}, 1024), {"proof.json": good})

    def test_provider_budget_counts_metadata_archive_and_members_together(self) -> None:
        payload = b'{"result":"verified"}'
        raw = zipped([("proof.json", payload)])
        api = ci.GitHub(ci.REPOSITORY, "unit-token", now=NOW)
        self.assertEqual(api._read(io.BytesIO(b"{}"), ci.MAX_FILE), b"{}")
        artifact = {
            "id": 9,
            "archive_download_url": f"{api.base}/actions/artifacts/9/zip",
            "size_in_bytes": len(raw),
            "digest": "sha256:" + ci.sha256(raw),
        }
        with mock.patch.object(
            api, "_download_archive", side_effect=lambda _url: api._read(io.BytesIO(raw), ci.MAX_FILE)
        ):
            self.assertEqual(api.archive(artifact, {"proof.json"}), {"proof.json": payload})
        self.assertEqual(api.input_bytes, 2 + len(raw) + len(payload))
        with (
            mock.patch.object(ci, "MAX_TOTAL", api.input_bytes + 1),
            self.assertRaisesRegex(ci.ProofError, "byte budget"),
        ):
            api._read(io.BytesIO(b"{}"), ci.MAX_FILE)

    def test_directory_count_verified_before_zip_member_allocation(self) -> None:
        raw = zipped([("proof.json", b"{}"), ("extra.json", b"{}")])
        unpack = ci.struct.unpack_from

        def reported_single_entry(fmt, buffer, offset):
            fields = unpack(fmt, buffer, offset)
            if fmt == "<4s4H2LH":
                return (*fields[:3], 1, 1, *fields[5:])
            return fields

        with (
            mock.patch.object(ci.struct, "unpack_from", side_effect=reported_single_entry),
            mock.patch.object(ci.zipfile, "ZipFile") as open_zip,
            self.assertRaisesRegex(ci.ProofError, "directory count"),
        ):
            ci.archive_members(raw, {"proof.json"}, 1024)
        open_zip.assert_not_called()

    def test_storage_origins_never_receive_authorization(self) -> None:
        for url in (
            "http://productionresultssa1.blob.core.windows.net/results/x",
            "https://productionresultssa1.blob.core.windows.net.example.test/x",
            urllib.parse.urlunsplit(("https", "@productionresultssa1.blob.core.windows.net", "/results/x", "", "")),
            "https://outside.test/x",
        ):
            with self.subTest(url=url), self.assertRaises(ci.ProofError):
                ci.storage_url(url)

    def test_qualified_consumers_bind_index_cell_attempt_policy_and_raw_coverage(self) -> None:
        index, coverage = valid_index()
        key = "quality/ubuntu-latest-py3.14"
        cell = ci.CELLS[key][1]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            raw_index = root / "index.json"
            raw_coverage = root / "coverage.json"
            digest = ci.write_object(raw_index, index)
            raw_coverage.write_bytes(coverage[key])
            args = ci.QualityInputs(raw_index, digest, cell, raw_coverage)
            event = {
                "GITHUB_ACTIONS": "true",
                "GITHUB_JOB": "probe-quality",
                "CI_CELL": cell,
                "QUALIFIED_INDEX_SHA256": digest,
            }
            with (
                mock.patch.dict(os.environ, event, clear=True),
                mock.patch.object(ci, "main_context", return_value=(MAIN, SOURCE)),
                mock.patch.object(ci, "observed_environment", return_value=OBSERVED),
            ):
                raw, binding = ci.qualification_binding(root, root / ci.POLICY, args)
                self.assertEqual(raw, coverage[key])
                self.assertEqual(binding, quality_binding(index, digest, key))
                with self.assertRaises(ci.ProofError):
                    ci.qualification_binding(root, root / "wrong-policy.json", args)
                for change in (("digest", "0" * 64), ("cell", "ubuntu-latest-py3.11")):
                    altered = copy.copy(args)
                    setattr(altered, *change)
                    with self.assertRaises(ci.ProofError):
                        ci.qualification_binding(root, root / ci.POLICY, altered)
                raw_coverage.write_bytes(coverage["quality/ubuntu-latest-py3.11"])
                with self.assertRaisesRegex(ci.ProofError, "coverage JSON digest"):
                    ci.qualification_binding(root, root / ci.POLICY, args)
                raw_coverage.write_bytes(coverage[key])
                with (
                    mock.patch.object(ci, "main_context", return_value=({**MAIN, "attempt": 3}, SOURCE)),
                    self.assertRaises(ci.ProofError),
                ):
                    ci.qualification_binding(root, root / ci.POLICY, args)
                with (
                    mock.patch.object(ci, "observed_environment", return_value=UNAVAILABLE),
                    self.assertRaises(ci.EnvironmentMismatch),
                ):
                    ci.qualification_binding(root, root / ci.POLICY, args)

    def decide_fixture(self, fixture, root, name="decision.json", needs=None):
        if needs is None:
            result = "success" if fixture.index["status"] == "CANDIDATE" else "skipped"
            needs = {"candidate": {"result": "success"}, **{f"probe-{role}": {"result": result} for role in ci.ROLES}}
        with (
            mock.patch.dict(
                os.environ,
                {
                    "GH_TOKEN": fixture.api.token,
                    "QUALIFIED_INDEX_SHA256": fixture.digest,
                    "CANDIDATE_STATUS": fixture.index["status"],
                    "CANDIDATE_GENERATION_OUTCOME": "success",
                },
            ),
            mock.patch.object(ci, "main_context", return_value=(MAIN, SOURCE)),
            mock.patch.object(ci, "native_output"),
            mock.patch.object(ci, "GitHub", return_value=fixture.api),
        ):
            ci.decide(
                root,
                root / "missing-index.json",
                root / "missing-probes",
                root / name,
                needs,
                mixed=fixture.index["schemaVersion"] == ci.INDEX_V2,
            )
        return ci.decision_proof(ci.read_object(root / name), MAIN, SOURCE)

    def test_candidate_unavailable_requires_deliberate_probe_skip_and_full(self):
        fixture = CurrentFixture("UNAVAILABLE")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(self.decide_fixture(fixture, root)["mode"], "FULL")
            needs = {
                "candidate": {"result": "success"},
                **{f"probe-{role}": {"result": "skipped"} for role in ci.ROLES},
            }
            needs["probe-ci"]["result"] = "success"
            with self.assertRaises(ci.ProofError):
                self.decide_fixture(fixture, root, "bad.json", needs)

    def test_remote_quality_interpreter_uses_posix_semantics_on_both_hosts(self):
        fixture = CurrentFixture()
        key = "quality/ubuntu-latest-py3.14"
        report = fixture.reports[key]
        invalid = ("runner/.venv/bin/python", "C:/runner/.venv/bin/python", r"C:\runner\.venv\bin\python")
        for native_path in (PurePosixPath, PureWindowsPath):
            with self.subTest(host_path_parser=native_path.__name__), mock.patch.object(ci, "Path", native_path):
                self.assertTrue(ci.probe_result(report, key, fixture.index, fixture.digest))
                ci.validate_probe_without_index(report, key, MAIN, SOURCE, fixture.digest)
                for python in invalid:
                    with self.subTest(interpreter=python):
                        altered = copy.deepcopy(report)
                        for command in altered["quality"]["commands"]:
                            command["argv"][0] = python
                        with self.assertRaisesRegex(ci.ProofError, "quality interpreter"):
                            ci.probe_result(altered, key, fixture.index, fixture.digest)
                        with self.assertRaisesRegex(ci.ProofError, "quality interpreter"):
                            ci.validate_probe_without_index(altered, key, MAIN, SOURCE, fixture.digest)

    def test_complete_probes_choose_reuse_and_one_late_mismatch_selects_global_full(self):
        fixture = CurrentFixture()
        key = "quality/ubuntu-latest-py3.14"
        fixture.reports[key]["status"] = "MISMATCH"
        fixture.reports[key]["quality"].update(status="MISMATCH", receipts=None)
        fixture.reports[key]["quality"]["commands"][-1]["returncode"] = 3
        fixture.update_report(key)
        with tempfile.TemporaryDirectory() as directory:
            decision = self.decide_fixture(fixture, Path(directory))
            self.assertEqual(decision["mode"], "FULL")
            self.assertFalse(decision["probes"][key]["matched"])

    def test_decide_candidate_archive_unavailable_selects_full_without_local_inputs(self):
        for failure in ("absent", "outage"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                fixture = CurrentFixture()
                if failure == "absent":
                    fixture.remove(None)
                else:
                    fixture.blocked.add(fixture.artifact(None)["archive_download_url"])
                root = Path(directory)
                decision = self.decide_fixture(fixture, root)
                self.assertEqual(decision["mode"], "FULL")
                self.assertFalse(decision["transport"]["indexVerified"])
                self.assertIsNone(decision["pr"])
                self.assertTrue(all(row["matched"] is None for row in decision["probes"].values()))
                self.assertFalse((root / "missing-index.json").exists())

    def test_decide_probe_archive_unavailable_selects_global_full(self):
        fixture = CurrentFixture()
        key = next(iter(ci.CELLS))
        fixture.blocked.add(fixture.artifact(key)["archive_download_url"])
        with tempfile.TemporaryDirectory() as directory:
            decision = self.decide_fixture(fixture, Path(directory))
        self.assertEqual(decision["mode"], "FULL")
        self.assertEqual(decision["transport"]["missingCells"], [key])
        self.assertNotIn(key, decision["probes"])
        self.assertEqual(len(decision["probes"]), 24)

    def test_partial_probe_transport_preserves_only_verified_rows(self):
        fixture = CurrentFixture()
        missing = list(ci.CELLS)[::3]
        for key in missing:
            fixture.remove(key)
        with tempfile.TemporaryDirectory() as directory:
            decision = self.decide_fixture(fixture, Path(directory))
        self.assertEqual(set(decision["transport"]["missingCells"]), set(missing))
        self.assertEqual(set(decision["probes"]), set(ci.CELLS) - set(missing))
        self.assertTrue(
            all(ci.positive_id(row["job"]) and ci.positive_id(row["artifact"]) for row in decision["probes"].values())
        )

    def test_partial_http_download_never_becomes_verified_json(self):
        fixture = CurrentFixture()
        fixture.interrupted.add(str(fixture.artifact(None)["id"]))
        with tempfile.TemporaryDirectory() as directory:
            decision = self.decide_fixture(fixture, Path(directory))
        self.assertFalse(decision["transport"]["indexVerified"])
        self.assertIn("IncompleteRead", decision["transport"]["failures"][0]["reason"])

    def test_probe_input_transport_unavailable_emits_source_bound_unavailable(self):
        key = "quality/ubuntu-latest-py3.14"
        for failed_input in ("candidate", "coverage"):
            with self.subTest(failed_input=failed_input), tempfile.TemporaryDirectory() as directory:
                fixture = CurrentFixture()
                if failed_input == "candidate":
                    fixture.remove(None)
                else:
                    fixture.blocked.add(f"{fixture.api.base}/actions/runs/{PR['run']}/artifacts?per_page=100")
                root = Path(directory)
                with (
                    mock.patch.dict(
                        os.environ,
                        {
                            "GH_TOKEN": fixture.api.token,
                            "GITHUB_JOB": "probe-quality",
                            "CANDIDATE_STATUS": "CANDIDATE",
                            "QUALIFIED_INDEX_SHA256": fixture.digest,
                            "CANDIDATE_GENERATION_OUTCOME": "success",
                        },
                    ),
                    mock.patch.object(ci, "main_context", return_value=(MAIN, SOURCE)),
                    mock.patch.object(ci, "GitHub", return_value=fixture.api),
                    mock.patch.object(ci, "probe_quality") as static,
                ):
                    ci.probe(root, "quality", ci.CELLS[key][1], root / "index.json", root / "probe.json")
                report = ci.read_object(root / "probe.json")
                self.assertTrue(ci.unavailable_probe(report, key, MAIN, SOURCE, fixture.digest))
                self.assertIsNone(report["quality"])
                static.assert_not_called()

    def test_probe_qualifies_candidate_by_origin_during_an_unstable_listing(self):
        key = "ci/macos-latest-py3.11"
        outcomes = (
            "MATCH",
            "UNAVAILABLE",
            "future artifact",
            "bad digest",
            "wrong run",
            "wrong ID",
            "wrong source",
            "expired",
            "other attempt",
            "malformed row",
            "wrong archive URL",
            "invalid response",
            "duplicate response",
            "backdated response",
            "future response",
            "wall clock jump",
            "missing date after wall clock jump",
            "backdated wrong ID",
            "backdated wrong archive URL",
            "backdated wrong digest",
            "backdated inverted timestamps",
            "backdated wrong uploader",
        )
        for outcome in outcomes:
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory:
                fixture = CurrentFixture()
                listing = f"/actions/runs/{MAIN['run']}/artifacts?per_page=100"
                fixture.routes[listing]["total_count"] -= 1
                artifact = fixture.artifact(None)
                metadata = f"/actions/artifacts/{artifact['id']}"
                sent = NOW + timedelta(seconds=1)
                received = NOW + timedelta(seconds=3)
                fixture.api._clock = mock.Mock(side_effect=(sent, received))
                date = format_datetime(NOW + timedelta(seconds=2), usegmt=True)
                fixture.response_dates = [date]
                if outcome in {"MATCH", "future artifact"}:
                    created = NOW + timedelta(seconds=2 if outcome == "MATCH" else 3)
                    artifact["created_at"] = created.isoformat()
                if outcome in {
                    "UNAVAILABLE",
                    "bad digest",
                    "wrong run",
                    "wrong ID",
                    "malformed row",
                    "wrong archive URL",
                    "missing date after wall clock jump",
                }:
                    fixture.response_dates = []
                if outcome == "malformed row":
                    fixture.routes[metadata] = []
                elif outcome in {"bad digest", "backdated wrong digest"}:
                    artifact["digest"] = "sha256:" + "0" * 64
                elif outcome == "wrong run":
                    artifact["workflow_run"]["id"] = MAIN["run"] + 1
                elif outcome in {"wrong ID", "backdated wrong ID"}:
                    artifact["id"] += 1
                elif outcome in {"wrong archive URL", "backdated wrong archive URL"}:
                    artifact["archive_download_url"] = f"{fixture.api.base}/actions/artifacts/{artifact['id'] + 1}/zip"
                elif outcome == "backdated inverted timestamps":
                    artifact["expires_at"] = STARTED
                elif outcome == "backdated wrong uploader":
                    artifact["job_id"] = 1
                elif outcome == "wrong source":
                    artifact["workflow_run"]["head_sha"] = BASE
                elif outcome == "expired":
                    artifact["expires_at"] = NOW.isoformat()
                elif outcome == "other attempt":
                    artifact["name"] = ci.artifact_name("main-candidate", MAIN["run"], 1)
                elif outcome == "invalid response":
                    fixture.response_dates = ["unknown"]
                elif outcome == "duplicate response":
                    fixture.response_dates = [date, date]
                elif outcome == "backdated response":
                    fixture.response_dates = [format_datetime(sent - timedelta(seconds=3), usegmt=True)]
                elif outcome == "future response":
                    fixture.response_dates = [format_datetime(received + timedelta(seconds=3), usegmt=True)]
                elif outcome == "wall clock jump":
                    fixture.api._clock = mock.Mock(side_effect=(sent, sent + timedelta(seconds=601)))
                    fixture.response_dates = [format_datetime(sent + timedelta(seconds=300), usegmt=True)]
                elif outcome == "missing date after wall clock jump":
                    fixture.api._clock = mock.Mock(side_effect=(sent, sent + timedelta(seconds=601)))
                if outcome.startswith("backdated"):
                    fixture.response_dates = [format_datetime(sent - timedelta(seconds=3), usegmt=True)]
                root = Path(directory)
                with (
                    mock.patch.dict(
                        os.environ,
                        {
                            "GH_TOKEN": fixture.api.token,
                            "GITHUB_JOB": "probe-ci",
                            "CANDIDATE_STATUS": "CANDIDATE",
                            "QUALIFIED_INDEX_SHA256": fixture.digest,
                            "CANDIDATE_GENERATION_OUTCOME": "success",
                        },
                    ),
                    mock.patch.object(ci, "main_context", return_value=(MAIN, SOURCE)),
                    mock.patch.object(ci, "GitHub", return_value=fixture.api),
                    mock.patch.object(ci, "observed_environment", return_value=OBSERVED),
                ):
                    if outcome in {"MATCH", "UNAVAILABLE", "backdated response", "future response"}:
                        ci.probe(root, "ci", ci.CELLS[key][1], root / "index.json", root / "probe.json")
                        report = ci.read_object(root / "probe.json")
                        self.assertEqual(report["status"], "MATCH" if outcome == "MATCH" else "UNAVAILABLE")
                        if outcome.endswith(" response"):
                            self.assertEqual(report["reason"], ci.ARTIFACT_DATE_UNAVAILABLE)
                            self.assertFalse((root / "index.json").exists())
                        elif outcome == "UNAVAILABLE":
                            self.assertEqual(report["reason"], "artifact response time unavailable")
                    else:
                        with self.assertRaises(ci.ProofError):
                            ci.probe(root, "ci", ci.CELLS[key][1], root / "index.json", root / "probe.json")
                        self.assertFalse((root / "probe.json").exists())
                requested = [url for url, _ in fixture.requests]
                self.assertEqual(requested.count(fixture.api.base + metadata), 1)
                self.assertNotIn(fixture.api.base + listing, requested)
                archive_url = fixture.api.base + metadata + "/zip"
                self.assertEqual(requested.count(archive_url), int(outcome == "MATCH"))

    def test_candidate_metadata_refuses_response_at_provider_deadline(self):
        fixture = CurrentFixture()
        with (
            mock.patch.object(fixture.api, "_json_response", return_value=(fixture.artifact(None), [])),
            mock.patch.object(ci.time, "monotonic", return_value=fixture.api.deadline),
            self.assertRaisesRegex(ci.ProofError, "provider read deadline exceeded"),
        ):
            fixture.api.artifact_metadata(fixture.artifact(None)["id"])

    def test_candidate_metadata_limits_response_date_by_elapsed_time(self):
        cases = (
            (5, 5, 4, "accepted"),
            (1, 3, 3, "accepted"),
            (1, 3, 4, "unavailable"),
            (1, 4, 3, "refused"),
            (1, 61, 30, "refused"),
            (1, 601, 300, "refused"),
        )
        for elapsed, wall_elapsed, date_offset, outcome in cases:
            with self.subTest(elapsed=elapsed, wall_elapsed=wall_elapsed, date_offset=date_offset):
                fixture = CurrentFixture()
                artifact = fixture.artifact(None)
                date = NOW + timedelta(seconds=date_offset)
                fixture.api._clock = mock.Mock(side_effect=(NOW, NOW + timedelta(seconds=wall_elapsed)))
                start = fixture.api.deadline - 20
                with (
                    mock.patch.object(
                        fixture.api, "_json_response", return_value=(artifact, [format_datetime(date, usegmt=True)])
                    ) as response,
                    mock.patch.object(ci.time, "monotonic", side_effect=(start, start + elapsed)),
                ):
                    if outcome == "refused":
                        with self.assertRaisesRegex(ci.ProofError, "wall and elapsed clocks disagree"):
                            fixture.api.artifact_metadata(artifact["id"])
                    else:
                        observation = (date, None) if outcome == "accepted" else (None, ci.ARTIFACT_DATE_UNAVAILABLE)
                        self.assertEqual(fixture.api.artifact_metadata(artifact["id"]), (artifact, *observation))
                    response.assert_called_once_with(f"/actions/artifacts/{artifact['id']}")

    def timing_probe_fixture(self, root, *, out_of_window):
        fixture = CurrentFixture(mixed=True)
        key = "ci/macos-latest-py3.15"
        fixture.response_dates = [format_datetime(NOW - timedelta(seconds=3), usegmt=True)] if out_of_window else []
        github_output = root / "github-output.txt"
        env = {
            "GH_TOKEN": fixture.api.token,
            "GITHUB_JOB": "probe-ci",
            "GITHUB_OUTPUT": str(github_output),
            "CANDIDATE_STATUS": "CANDIDATE",
            "QUALIFIED_INDEX_SHA256": fixture.digest,
            "CANDIDATE_GENERATION_OUTCOME": "success",
        }
        decision_path = root / "decision.json"
        probe_path = root / "probe.json"
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(ci, "main_context", return_value=(MAIN, SOURCE)),
            mock.patch.object(ci, "GitHub", return_value=fixture.api),
        ):
            ci.probe(root, "ci", ci.CELLS[key][1], root / "index.json", probe_path)
            self.assertFalse((root / "index.json").exists())
            fixture.reports[key] = ci.read_object(probe_path)
            self.assertTrue(ci.unavailable_probe(fixture.reports[key], key, MAIN, SOURCE, fixture.digest))
            fixture.update_report(key)
            fixture.reset_api()
            ci.decide(
                root,
                root / "index.json",
                root / "probes",
                decision_path,
                {"candidate": {"result": "success"}, **{f"probe-{role}": {"result": "success"} for role in ci.ROLES}},
                mixed=True,
            )
        return (
            fixture,
            key,
            ci.read_object(decision_path),
            dict(line.split("=", 1) for line in github_output.read_text().splitlines()),
        )

    def timing_smoke_commands(self, root, kind, artifact):
        venv = root / f"{kind}-venv"
        outside = root / f"{kind}-outside"
        python = str(packaging_smoke._venv_python(venv))
        lifecycle = str(packaging_smoke._venv_script(venv, "agent-lifecycle"))
        neutrality = str(packaging_smoke._venv_script(venv, "agent-lifecycle-neutrality"))
        commands = [[str(root / "python"), "-m", "venv", str(venv)]]
        install = [python, "-m", "pip", "install", "--force-reinstall"]
        if kind == "sdist":
            commands.append(
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    python,
                    "--no-deps",
                    "--require-hashes",
                    "--only-binary=:all:",
                    "-r",
                    str(ROOT / "tools/ci/build-requirements.txt"),
                ]
            )
            install.extend(("--no-deps", "--no-build-isolation"))
        commands.extend(
            (
                [*install, str(artifact)],
                [lifecycle, "version"],
                [neutrality, "--help"],
                [lifecycle, "model", "route", "--request", str(outside / "model-route-request.json")],
                [lifecycle, "project", "preset", "list"],
                [python, "-c", "py.typed probe"],
            )
        )
        return [packaging_smoke._portable_argv(argv) for argv in commands]

    def assert_timing_smoke_inventory(self, smoke, expected):
        commands = smoke["commands"]
        self.assertEqual([check["kind"] for check in smoke["artifactChecks"]], ["wheel", "sdist"])
        start = 0
        for check in smoke["artifactChecks"]:
            required = expected[check["kind"]]
            end = start + len(required)
            self.assertEqual(check["commandRange"], {"start": start, "end": end})
            self.assertEqual(
                commands[start:end],
                [{"argv": argv, "returncode": 0} for argv in required],
                f"{check['kind']} smoke command inventory differs",
            )
            start = end
        self.assertEqual(len(commands), start)

    def timing_package_fixture(self, root):
        commands = []
        checks = []
        expected = {}

        def record_command(argv, command_records, _blockers, **_kwargs):
            command_records.append({"argv": packaging_smoke._portable_argv(argv), "returncode": 0})
            return 0

        for kind, name in (("wheel", "package-1.0-py3-none-any.whl"), ("sdist", "package-1.0.tar.gz")):
            artifact = root / name
            artifact.write_bytes(f"{kind} receipt fixture".encode())
            expected[kind] = self.timing_smoke_commands(root, kind, artifact)
            with (
                mock.patch.object(packaging_smoke, "_run_command", side_effect=record_command),
                mock.patch.object(packaging_smoke, "_probe_type_marker", return_value=True),
            ):
                check = packaging_smoke._check_artifact(
                    kind,
                    artifact,
                    str(root / "python"),
                    root / f"{kind}-venv",
                    commands,
                    [],
                    prebuilt=True,
                )
            self.assertEqual(check["status"], "PASS")
            checks.append({**check, "runtimeInventory": {"status": "PASS"}})
        self.assertEqual([len(expected[kind]) for kind in ("wheel", "sdist")], [7, 8])
        artifacts = {check["kind"]: check["artifactIdentity"] for check in checks}
        build = {
            "schemaVersion": "alk-ci-main-build.v1",
            "status": "PASS",
            "source": SOURCE,
            "environment": ENV,
            "argv": ci.package_argv(str(ROOT / ".venv/bin/python")),
            "returncode": 0,
            "artifacts": artifacts,
        }
        smoke = {
            "schemaVersion": "agent-packaging-smoke-evidence.v1",
            "status": "PASS",
            "blockers": [],
            "prebuilt": {
                "receiptSha256": ci.sha256(ci.json_bytes(build)),
                "sourceSha": SOURCE["sha"],
                "sourceTree": SOURCE["tree"],
                "artifacts": artifacts,
            },
            "artifactChecks": checks,
            "commands": commands,
        }
        self.assert_timing_smoke_inventory(smoke, expected)
        return build, smoke, expected

    def test_timing_smoke_inventory_refuses_duplicate_command_with_equal_count(self):
        with tempfile.TemporaryDirectory() as directory:
            _, valid, expected = self.timing_package_fixture(Path(directory))
            for check in valid["artifactChecks"]:
                kind = check["kind"]
                with self.subTest(kind=kind):
                    duplicate = copy.deepcopy(valid)
                    start = check["commandRange"]["start"]
                    self.assertNotEqual(duplicate["commands"][start], duplicate["commands"][start + 1])
                    duplicate["commands"][start + 1] = duplicate["commands"][start]
                    self.assertEqual(len(duplicate["commands"]), 15)
                    self.assertTrue(all(row["returncode"] == 0 for row in duplicate["commands"]))
                    with self.assertRaisesRegex(AssertionError, f"{kind} smoke command inventory differs"):
                        self.assert_timing_smoke_inventory(duplicate, expected)

    def run_timing_fixture_terminal(self, root, fixture, decision, *, package_checks=None):
        checks_dir = root / "checks"
        checks_dir.mkdir(exist_ok=True)
        build, smoke = self.timing_package_fixture(root)[:2] if package_checks is None else package_checks
        (checks_dir / "main-package-build.json").write_bytes(ci.json_bytes(build))
        (checks_dir / "main-packaging-smoke.json").write_bytes(ci.json_bytes(smoke))
        decision_path = root / "decision.json"
        decision_path.write_bytes(ci.json_bytes(decision))
        env = {
            "GH_TOKEN": fixture.api.token,
            "MAIN_MODE": decision["mode"],
            "MAIN_DECISION_SHA256": ci.sha256(decision_path.read_bytes()),
            "CANDIDATE_STATUS": "CANDIDATE",
            "QUALIFIED_INDEX_SHA256": fixture.digest,
            "CANDIDATE_GENERATION_OUTCOME": "success",
        }
        needs = {
            name: {"result": result}
            for name, result in (
                {"candidate": "success", "decide": "success", "main-checks": "success", **ci.family_outcomes(decision)}
            ).items()
        }
        fixture.reset_api()
        result = root / "qualification.json"
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(ci, "main_context", return_value=(MAIN, SOURCE)),
            mock.patch.object(ci, "GitHub", return_value=fixture.api) as github,
        ):
            ci.terminal(root, decision_path, checks_dir, result, needs)
            github.assert_called_once_with(ci.REPOSITORY, fixture.api.token, retry_json_timeout=True)
        return ci.read_object(result)

    def test_timing_fallback_refuses_invalid_package_checks_on_full_terminal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture, _, decision, _ = self.timing_probe_fixture(root, out_of_window=True)
            fixture.add_main_full()
            build, smoke, _ = self.timing_package_fixture(root)
            proof = self.run_timing_fixture_terminal(root, fixture, decision, package_checks=(build, smoke))
            self.assertEqual(proof["checks"]["build"], smoke["prebuilt"])
            self.assertEqual(proof["checks"]["smokeSha256"], ci.sha256(ci.json_bytes(smoke)))
            output = root / "qualification.json"
            output.unlink()

            bad_build = copy.deepcopy(build)
            bad_build["argv"][1] = "sync"
            bound_smoke = copy.deepcopy(smoke)
            bound_smoke["prebuilt"]["receiptSha256"] = ci.sha256(ci.json_bytes(bad_build))
            with self.assertRaisesRegex(ci.ProofError, "main build receipt does not identify"):
                self.run_timing_fixture_terminal(root, fixture, decision, package_checks=(bad_build, bound_smoke))
            self.assertFalse(output.exists())

            bad_smoke = copy.deepcopy(smoke)
            bad_smoke["artifactChecks"][1]["runtimeInventory"]["status"] = "FAIL"
            with self.assertRaisesRegex(ci.ProofError, "main smoke did not consume the built artifact"):
                self.run_timing_fixture_terminal(root, fixture, decision, package_checks=(build, bad_smoke))
            self.assertFalse(output.exists())

    def test_unusable_date_requires_all_fresh_matrices_and_current_terminal_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture, key, decision, outputs = self.timing_probe_fixture(root, out_of_window=True)
            self.assertEqual(fixture.reports[key]["reason"], ci.ARTIFACT_DATE_UNAVAILABLE)
            self.assertEqual((decision["mode"], outputs["mode"]), ("FULL", "FULL"))
            self.assertEqual(outputs["sha256"], ci.sha256(ci.json_bytes(decision)))
            self.assertEqual(ci.fresh_keys(decision), set(ci.CELLS))
            emitted = []
            for role in ci.ROLES:
                self.assertEqual(outputs[f"{role}_has_fresh"], "true")
                matrix = ci.strict_json(outputs[f"{role}_matrix"].encode())
                for row in matrix["include"]:
                    os_name = row["os"] if role == "ci" else "ubuntu-latest"
                    version = row["python-version"] if role == "foundation" else row["python"]
                    emitted.append(f"{role}/{os_name}-py{version}")
            self.assertCountEqual(emitted, ci.CELLS)
            fixture.add_main_full()
            proof = self.run_timing_fixture_terminal(root, fixture, decision)
            self.assertEqual(proof["decisionSha256"], outputs["sha256"])
            self.assertEqual(proof["completeSuitesRun"], len(ci.CELLS))
            self.assertEqual(set(proof["graph"]["freshSuites"]), set(ci.CELLS))
            (root / "qualification.json").unlink()
            fresh_name = ci.artifact_name("main-full", MAIN["run"], MAIN["attempt"], key)
            fresh_artifact = next(row for row in fixture.current_artifacts if row["name"] == fresh_name)
            producer_name = ci.CELLS[key][2]
            producer_index = next(i for i, row in enumerate(fixture.current_jobs) if row["name"] == producer_name)
            producer = fixture.current_jobs[producer_index]
            expected_artifact = ci.json_bytes(fresh_artifact)
            for replacement, error in (
                ([], "invalid job object"),
                ([{**producer, "run_attempt": MAIN["attempt"] - 1}], "cross-attempt job"),
            ):
                with self.subTest(producer=error):
                    fixture.current_jobs[producer_index : producer_index + 1] = replacement
                    fixture.sync_counts()
                    try:
                        with self.assertRaisesRegex(ci.ProofError, error):
                            self.run_timing_fixture_terminal(root, fixture, decision)
                        self.assertFalse((root / "qualification.json").exists())
                        self.assertEqual(ci.json_bytes(fresh_artifact), expected_artifact)
                        self.assertIn(fresh_artifact, fixture.current_artifacts)
                        self.assertEqual(ci.sha256((root / "decision.json").read_bytes()), outputs["sha256"])
                    finally:
                        fixture.current_jobs[producer_index : producer_index + len(replacement)] = [producer]
                        fixture.sync_counts()
            fixture.current_artifacts.remove(fresh_artifact)
            fixture.sync_counts()
            with self.assertRaises(ci.ProofError):
                self.run_timing_fixture_terminal(root, fixture, decision)
            fixture.current_artifacts.append(
                {
                    **fresh_artifact,
                    "name": ci.artifact_name("main-full", MAIN["run"], MAIN["attempt"] - 1, key),
                }
            )
            fixture.sync_counts()
            with self.assertRaises(ci.ProofError):
                self.run_timing_fixture_terminal(root, fixture, decision)
            self.assertFalse((root / "qualification.json").exists())

    def test_terminal_and_publisher_reject_partial_reuse_with_unusable_date(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture, key, decision, _ = self.timing_probe_fixture(root, out_of_window=False)
            self.assertEqual(decision["mode"], "PARTIAL_REUSE")
            self.assertEqual(decision["cells"][key]["disposition"], "FRESH")
            self.assertTrue(any(row["disposition"] == "REUSE" for row in decision["cells"].values()))
            fixture.add_main_full(ci.fresh_keys(decision))
            proof = self.run_timing_fixture_terminal(root, fixture, decision)
            (root / "qualification.json").unlink()

            # Retain otherwise eligible peers and a valid partial inventory,
            # but give the actual source-bound probe the reserved timing reason.
            fixture.reports[key]["reason"] = ci.ARTIFACT_DATE_UNAVAILABLE
            fixture.update_report(key)
            decision["probes"][key]["sha256"] = ci.sha256(ci.json_bytes(fixture.reports[key]))
            with self.assertRaisesRegex(ci.ProofError, "requires full fresh proof"):
                self.run_timing_fixture_terminal(root, fixture, decision)
            self.assertFalse((root / "qualification.json").exists())

            proof["decision"] = decision
            proof["decisionSha256"] = ci.sha256(ci.json_bytes(decision))
            job = provider_job(ci.TERMINAL_JOB, 14000, [ci.TERMINAL_STEP, ci.TERMINAL_UPLOAD], MAIN, MAIN["sha"])
            fixture.current_jobs.append(job)
            raw = zipped([("qualification.json", ci.json_bytes(proof))])
            artifact = provider_artifact(
                ci.artifact_name("main-qualification", MAIN["run"], MAIN["attempt"]),
                14001,
                raw,
                MAIN,
                MAIN["sha"],
                job["id"],
            )
            bind_artifact_origin(job, ci.TERMINAL_UPLOAD, artifact)
            fixture.current_artifacts.append(artifact)
            fixture.archives[str(artifact["id"])] = raw
            fixture.sync_counts()
            fixture.reset_api()
            with (
                mock.patch.object(ci, "workflow_id", return_value=120),
                mock.patch.object(ci, "verified_push_run", return_value=(MAIN["run"], MAIN["attempt"])),
                self.assertRaisesRegex(ci.ProofError, "requires full fresh proof"),
            ):
                ci.verified_main(fixture.api, SOURCE, REPO["id"])

    def test_terminal_json_timeout_retry_charges_partial_read_and_shares_one_seat(self):
        class PartialResponse(io.BytesIO):
            def read1(self, count):
                data = super().read1(count)
                if not data:
                    raise TimeoutError("response body timeout")
                return data

        api = ci.GitHub(ci.REPOSITORY, "unit-token", retry_json_timeout=True)
        api.opener = mock.Mock()
        valid = b'{"accepted":true}'
        api.opener.open.side_effect = [
            PartialResponse(b"{"),
            provider_json_response(valid),
            TimeoutError("next path timeout"),
        ]
        self.assertEqual(api.json("/original"), {"accepted": True})
        self.assertEqual(api.input_bytes, 1 + len(valid))
        with self.assertRaisesRegex(ci.ProviderUnavailable, "TimeoutError"):
            api.json("/different")
        self.assertEqual((api.total_requests, api.auth_requests), (3, 3))
        self.assertEqual(
            [call.args[0].full_url for call in api.opener.open.call_args_list],
            [api.base + "/original", api.base + "/original", api.base + "/different"],
        )

    def test_terminal_json_retry_preserves_failure_and_provider_budgets(self):
        for scenario in (
            "disabled",
            "non-timeout",
            "request",
            "authenticated",
            "bytes",
            "time",
            "last-slot",
            "second-timeout",
            "invalid-second",
            "successful-first",
        ):
            with self.subTest(scenario=scenario):
                api = ci.GitHub(ci.REPOSITORY, "unit-token", retry_json_timeout=scenario != "disabled")
                api.opener = mock.Mock()
                opens = 0

                def open_request(*_args, **_kwargs):
                    nonlocal opens
                    opens += 1
                    if scenario == "successful-first" or (scenario == "last-slot" and opens == 2):
                        return provider_json_response(b"{}")
                    if scenario == "invalid-second" and opens == 2:
                        return provider_json_response(b"{")
                    if scenario == "non-timeout":
                        raise urllib.error.URLError("unavailable")
                    if scenario == "time":
                        api.deadline = 0
                    raise TimeoutError("test transport")

                api.opener.open.side_effect = open_request
                if scenario == "request":
                    api.total_requests = ci.MAX_PROVIDER_REQUESTS - 1
                elif scenario == "authenticated":
                    api.auth_requests = ci.MAX_PROVIDER_AUTH_REQUESTS - 1
                elif scenario == "bytes":
                    api.input_bytes = ci.MAX_TOTAL
                elif scenario == "last-slot":
                    api.total_requests = ci.MAX_PROVIDER_REQUESTS - 2
                    api.auth_requests = ci.MAX_PROVIDER_AUTH_REQUESTS - 2
                if scenario in {"last-slot", "successful-first"}:
                    self.assertEqual(api.json("/same"), {})
                else:
                    with self.assertRaises(ci.ProofError):
                        api.json("/same")
                self.assertEqual(opens, 2 if scenario in {"last-slot", "second-timeout", "invalid-second"} else 1)

    def test_optional_sender_upload_failure_preserves_outcome_and_full_route(self):
        for key in (None, next(iter(ci.CELLS))):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as directory:
                fixture = CurrentFixture()
                marker = fixture.job(key)["steps"][-1]
                marker["name"] = ci.UPLOAD_LOG + "failure"
                # REST conclusion remains success. The reviewed marker captures raw steps.outcome.
                self.assertEqual(marker["conclusion"], "success")
                decision = self.decide_fixture(fixture, Path(directory))
                self.assertEqual(decision["mode"], "FULL")
                self.assertTrue(
                    any(row["phase"] == "sender" and row["cell"] == key for row in decision["transport"]["failures"])
                )

    def test_available_corrupt_candidate_or_probe_still_fails(self):
        first, last = list(ci.CELLS)[0], list(ci.CELLS)[-1]
        for case in (
            "missing-probe-corrupt-index",
            "missing-probe-corrupt-probe",
            "missing-index-corrupt-probe",
            "missing-probe-static-failure",
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                fixture = CurrentFixture()
                if case.startswith("missing-index"):
                    fixture.remove(None)
                else:
                    fixture.remove(first)
                if case.endswith("corrupt-index"):
                    fixture.artifact(None)["digest"] = "sha256:" + "0" * 64
                elif case.endswith("static-failure"):
                    fixture.reports[last]["quality"]["commands"][-1]["returncode"] = 1
                    fixture.update_report(last)
                else:
                    fixture.artifact(last)["digest"] = "sha256:" + "0" * 64
                with self.assertRaises(ci.ProofError):
                    self.decide_fixture(fixture, Path(directory))

    def test_actual_static_failure_and_setup_failure_never_become_full_success(self):
        for result in ("failure", "cancelled", "skipped"):
            with self.subTest(result=result), tempfile.TemporaryDirectory() as directory:
                fixture = CurrentFixture()
                fixture.blocked.add(f"{fixture.api.base}/actions/runs/{MAIN['run']}/artifacts?per_page=100")
                needs = {
                    "candidate": {"result": "success"},
                    **{f"probe-{role}": {"result": "success"} for role in ci.ROLES},
                }
                needs["probe-quality"]["result"] = result
                with self.assertRaises(ci.ProofError):
                    self.decide_fixture(fixture, Path(directory), needs=needs)
        with mock.patch.dict(os.environ, {"CANDIDATE_GENERATION_OUTCOME": "failure"}):
            with self.assertRaises(ci.ProofError):
                ci.native_candidate()

    def test_full_transport_terminal_joins_fresh_suites_without_optional_reuse_artifacts(self):
        fixture = CurrentFixture()
        fixture.remove(None)
        missing = next(iter(ci.CELLS))
        fixture.remove(missing)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            decision = self.decide_fixture(fixture, root)
            fixture.add_main_full()
            fixture.reset_api()
            jobs = {row["name"]: row for row in fixture.current_jobs}
            artifacts = {row["name"]: row for row in fixture.current_artifacts}
            graph = ci.main_job_graph(fixture.api, MAIN, decision, jobs, artifacts)
            self.assertEqual(set(graph["freshSuites"]), set(ci.CELLS))
            main_checks = root / "checks"
            main_checks.mkdir()
            for name in ("main-package-build.json", "main-packaging-smoke.json"):
                (main_checks / name).write_bytes(b"{}")
            needs = {
                name: {"result": "success"} for name in ("candidate", "decide", "main-checks", *ci.JOB_IDS.values())
            }
            fixture.reset_api()
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "GH_TOKEN": fixture.api.token,
                        "MAIN_MODE": "FULL",
                        "MAIN_DECISION_SHA256": ci.sha256((root / "decision.json").read_bytes()),
                        "QUALIFIED_INDEX_SHA256": fixture.digest,
                        "CANDIDATE_STATUS": "CANDIDATE",
                        "CANDIDATE_GENERATION_OUTCOME": "success",
                    },
                ),
                mock.patch.object(ci, "main_context", return_value=(MAIN, SOURCE)),
                mock.patch.object(ci, "GitHub", return_value=fixture.api),
                mock.patch.object(ci, "main_checks_evidence", return_value={"fixture": "validated separately"}),
            ):
                ci.terminal(root, root / "decision.json", main_checks, root / "terminal.json", needs)
            self.assertEqual(ci.read_object(root / "terminal.json")["completeSuitesRun"], 25)
            jobs[ci.CELLS[missing][2]]["conclusion"] = "failure"
            with self.assertRaises(ci.ProofError):
                ci.main_job_graph(fixture.api, MAIN, decision, jobs, artifacts)

    def test_missing_probe_does_not_hide_corrupt_provider_recheck(self):
        for change, ordinary in (
            ({"head_sha": "0" * 40}, False),
            ({"updated_at": "invalid-time"}, False),
            ({"run_attempt": 3}, True),
            ({"conclusion": "cancelled"}, True),
        ):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                fixture = CurrentFixture()
                fixture.remove(next(iter(ci.CELLS)))
                fixture.routes[f"/actions/runs/{PR['run']}"] = {**fixture.run, **change}
                if ordinary:
                    self.assertEqual(self.decide_fixture(fixture, Path(directory))["mode"], "FULL")
                else:
                    with self.assertRaises(ci.ProofError):
                        self.decide_fixture(fixture, Path(directory))

    def test_transport_full_cannot_be_promoted_to_qualified_reuse(self):
        fixture = CurrentFixture()
        fixture.remove(next(iter(ci.CELLS)))
        with tempfile.TemporaryDirectory() as directory:
            decision = self.decide_fixture(fixture, Path(directory))
        with self.assertRaises(ci.ProofError):
            ci.decision_proof({**decision, "mode": "QUALIFIED_REUSE"}, MAIN, SOURCE)

    def test_complete_transport_positive_keeps_exact_all_25_reuse_bindings(self):
        fixture = CurrentFixture()
        with tempfile.TemporaryDirectory() as directory:
            decision = self.decide_fixture(fixture, Path(directory))
        self.assertEqual(decision["mode"], "QUALIFIED_REUSE")
        legacy = {key: value for key, value in decision.items() if key != "transport"}
        self.assertEqual(ci.decision_proof(legacy, MAIN, SOURCE)["mode"], "QUALIFIED_REUSE")
        self.assertEqual(set(decision["probes"]), set(ci.CELLS))
        self.assertTrue(
            all(
                row["matched"] is True and ci.positive_id(row["job"]) and ci.positive_id(row["artifact"])
                for row in decision["probes"].values()
            )
        )
        self.assertEqual((fixture.api.auth_requests, fixture.api.total_requests), (29, 55))

    def test_current_transport_route_remains_inside_provider_budget(self):
        fixture = CurrentFixture()
        key = "quality/ubuntu-latest-py3.14"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "GH_TOKEN": fixture.api.token,
                        "GITHUB_JOB": "probe-quality",
                        "CANDIDATE_STATUS": "CANDIDATE",
                        "QUALIFIED_INDEX_SHA256": fixture.digest,
                        "CANDIDATE_GENERATION_OUTCOME": "success",
                    },
                ),
                mock.patch.object(ci, "main_context", return_value=(MAIN, SOURCE)),
                mock.patch.object(ci, "GitHub", return_value=fixture.api),
                mock.patch.object(ci, "observed_environment", return_value=OBSERVED),
                mock.patch.object(ci, "probe_quality", return_value={"status": "PASS"}),
            ):
                ci.probe(root, "quality", ci.CELLS[key][1], root / "index.json", root / "probe.json")
            original = ProviderFixture()
            expected = original.archives[str(fixture.index["cells"][key]["artifact"])]
            expected = ci.archive_members(
                expected, {"cell-evidence.json", "tests.json", "coverage.json"}, ci.MAX_TOTAL
            )["coverage.json"]
            self.assertEqual(ci.coverage_input(root / "index.json", ci.CELLS[key][1]).read_bytes(), expected)
        self.assertEqual((fixture.api.auth_requests, fixture.api.total_requests), (5, 7))
        self.assertTrue(
            all(
                (authorization == "Bearer " + "unit-token") == url.startswith(fixture.api.base)
                for url, authorization in fixture.requests
            )
        )

    def _assert_optional_upload_tolerance(self, workflow):
        jobs = dict(re.findall(r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow.split("jobs:\n", 1)[1]))
        allowed = {"candidate": ci.CANDIDATE_UPLOAD, **{f"probe-{role}": ci.PROBE_UPLOAD for role in ci.ROLES}}
        for name, block in jobs.items():
            steps = re.split(r"(?m)^      - ", block)[1:]
            tolerated = [step for step in steps if "continue-on-error:" in step]
            self.assertEqual(block.count("continue-on-error:"), len(tolerated), name)
            self.assertEqual(len(tolerated), 1 if name in allowed else 0, name)
            for step in tolerated:
                self.assertTrue(step.startswith("name: " + allowed[name] + "\n"), name)
                self.assertEqual(step.count("        id: evidence-upload\n"), 1)
                self.assertEqual(step.count("        continue-on-error: true\n"), 1)
                self.assertRegex(
                    step,
                    r"(?m)^        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9(?:[ \t]+#[^\n]*)?\n",
                )
            if name in allowed:
                self.assertIn("steps.evidence-upload.outcome", block)
                self.assertIn("EVIDENCE_UPLOAD_OUTCOME:", block)
            if name.startswith("probe-") or name == "decide":
                self.assertNotIn("actions/download-artifact@", block)
        self.assertIn("generation_outcome: ${{ steps.candidate.outcome }}", jobs["candidate"])

    def test_workflow_optional_tolerance_is_an_exact_sender_allowlist(self):
        self._assert_optional_upload_tolerance((ROOT / ci.WORKFLOW).read_text(encoding="utf-8"))

    def test_workflow_tolerance_rejects_mutated_enclosing_step_or_job(self):
        workflow = (ROOT / ci.WORKFLOW).read_text(encoding="utf-8")
        pattern = r"(?ms)^      - name: " + re.escape(ci.CANDIDATE_UPLOAD) + r"\n.*?(?=^      - |\Z)"
        upload = re.search(pattern, workflow).group()
        fields = "        id: evidence-upload\n        continue-on-error: true\n"
        self.assertIn(fields, upload)
        required = upload.replace(fields, "")
        mutations = {
            "preparation": required
            + "      - name: Prepare unrelated inputs\n"
            + fields
            + "        run: echo prepare\n",
            "static": re.sub(
                r"(?m)^        uses: actions/upload-artifact@[^\n]+\n", "        run: echo static\n", upload
            ),
            "added-required-upload": required + upload.replace(ci.CANDIDATE_UPLOAD, "Upload required evidence"),
            "job-level": required,
        }
        for case, replacement in mutations.items():
            with self.subTest(case=case), self.assertRaises(AssertionError):
                changed = workflow.replace(upload, replacement, 1)
                if case == "job-level":
                    changed = changed.replace("  candidate:\n", "  candidate:\n    continue-on-error: true\n", 1)
                self._assert_optional_upload_tolerance(changed)

    def test_publication_refuses_control_and_wrong_attempt_even_for_exact_source(self) -> None:
        fixture = ProviderFixture()
        push = {**fixture.run, "event": "push", "head_sha": MAIN["sha"], "head_branch": "main"}
        endpoint = (
            f"/actions/workflows/{PR['workflow']}/runs?event=push&branch=main&head_sha={MAIN['sha']}&per_page=100"
        )
        fixture.routes[endpoint] = {"total_count": 1, "workflow_runs": [push]}
        attempt = f"/actions/runs/{PR['run']}/attempts/{PR['attempt']}"
        fixture.routes[attempt] = push.copy()
        self.assertEqual(
            ci.verified_push_run(fixture.api, PR["workflow"], ci.WORKFLOW, MAIN["sha"], REPO["id"]),
            (PR["run"], PR["attempt"]),
        )
        for changes in (
            {"event": "workflow_dispatch"},
            {"event": "pull_request"},
            {"run_attempt": 1},
            {"head_branch": "other"},
            {"conclusion": "failure"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ci.ProofError):
                fixture.routes[attempt] = {**push, **changes}
                ci.verified_push_run(fixture.api, PR["workflow"], ci.WORKFLOW, MAIN["sha"], REPO["id"])

    def test_workflow_routes_preserve_pr_full_and_gate_push_families_on_one_decision(self) -> None:
        workflow = (ROOT / ci.WORKFLOW).read_text(encoding="utf-8")
        jobs = dict(re.findall(r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow.split("jobs:\n", 1)[1]))
        for name in ci.JOB_IDS.values():
            job = jobs[name]
            self.assertIn("needs: [decide, control]", job)
            self.assertIn("github.event_name == 'pull_request'", job)
            self.assertIn("github.event_name == 'push' && needs.decide.result == 'success'", job)
            self.assertIn("needs.decide.outputs.mode == 'FULL'", job)
            self.assertIn("github.event_name == 'workflow_dispatch' && needs.control.result == 'success'", job)
        for name in ("candidate", "probe-ci", "probe-foundation", "probe-quality", "decide", "main-qualification"):
            self.assertIn("github.event_name == 'push'", jobs[name])
        self.assertIn("needs: [candidate, probe-ci, probe-foundation, probe-quality]", jobs["decide"])
        self.assertIn("needs: [candidate, decide, main-checks, test, foundation, quality]", jobs["main-qualification"])
        self.assertIn("if: always()", jobs["main-qualification"])
        self.assertNotIn("pull_request_target", workflow)
        self.assertNotIn("contents: write", workflow)
        self.assertEqual(len(ci.CELLS), 25)


if __name__ == "__main__":
    unittest.main()
