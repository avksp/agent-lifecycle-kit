from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from email.message import Message
from itertools import pairwise
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tools.release import verify_release_checks as vrc

TAG = "v1.2.3"
REPOSITORY = "octo-org/octo-repo"
SHA = "1" * 40
OTHER_SHA = "b" * 40
OUTER_TAG = "c" * 40
INNER_TAG = "d" * 40
REQUIRED = ["lint-and-types", "unit-and-security-fast", "wheel-build-smoke", "macos-latest / smoke", "CodeQL / Python"]
REF = f"/repos/{REPOSITORY}/git/ref/tags/{TAG}"
OUTER = f"/repos/{REPOSITORY}/git/tags/{OUTER_TAG}"
INNER = f"/repos/{REPOSITORY}/git/tags/{INNER_TAG}"
CHECKS = f"/repos/{REPOSITORY}/commits/{SHA}/check-runs"
# filter=all: the proof keeps every attempt, the older ones the default ``latest`` filter hides.
FIRST_PAGE = f"{CHECKS}?per_page=100&filter=all"
SECOND_PAGE = f"{CHECKS}?per_page=100&filter=all&page=2"
MATRIX = f"/repos/{REPOSITORY}/actions/workflows/matrix.yml/runs?head_sha={SHA}"
SCHEDULED = f"{MATRIX}&event=schedule&per_page=100&page=1"
DISPATCHED = f"{MATRIX}&event=workflow_dispatch&per_page=100&page=1"
# A continuation names the repository by number, not by owner/name; the number is what GitHub reports for it.
REPOSITORY_INFO = f"/repos/{REPOSITORY}"
REPOSITORY_ID = 65600975
NUMERIC_CHECKS = f"/repositories/{REPOSITORY_ID}/commits/{SHA}/check-runs"
NUMERIC_SECOND_PAGE = f"{NUMERIC_CHECKS}?per_page=100&filter=all&page=2"
# Branch protection names a required check by (app id, context); the release checks are GitHub Actions jobs.
GITHUB_ACTIONS = {"id": 15368, "slug": "github-actions"}
OTHER_APP = {"id": 4242, "slug": "someone-else"}


class Router:
    """Stand-in for the module opener: ``open`` answers each request from a canned route, as urlopen would."""

    def __init__(self, routes: dict[str, Any], links: Mapping[str, str | list[str]] | None = None) -> None:
        self.routes = routes
        self.links = links or {}
        self.requests: list[tuple[str, dict[str, str], int]] = []

    def open(self, request: urllib.request.Request, timeout: int) -> _Response:
        path = request.full_url.removeprefix(vrc.API)
        self.requests.append((path, dict(request.header_items()), timeout))
        route = self.routes[path]
        if isinstance(route, Exception):
            raise route
        if isinstance(route, _Response):
            return route
        headers = Message()
        links = self.links.get(path, [])
        for value in [links] if isinstance(links, str) else links:
            headers["Link"] = value
        raw = route if isinstance(route, bytes) else json.dumps(route).encode("utf-8")
        return _Response(raw, headers)

    @property
    def paths(self) -> list[str]:
        return [path for path, _headers, _timeout in self.requests]


class _Response:
    def __init__(self, raw: bytes, headers: Message, status: int = 200) -> None:
        self.raw = raw
        self.headers = headers
        self.status = status

    def read(self, size: int = -1) -> bytes:
        return self.raw[:size]

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def _run(
    name: str,
    identifier: int,
    sha: str = SHA,
    status: str = "completed",
    conclusion: str | None = "success",
    app: Any = GITHUB_ACTIONS,
) -> dict[str, Any]:
    return {
        "id": identifier,
        "name": name,
        "head_sha": sha,
        "status": status,
        "conclusion": conclusion,
        "started_at": "2026-12-01T10:00:00Z",
        "completed_at": "2026-12-01T10:05:00Z" if status == "completed" else None,
        "html_url": f"https://github.com/{REPOSITORY}/runs/{identifier}",
        "app": dict(app) if isinstance(app, dict) else app,
        "check_suite": {"id": 7},
    }


def _page(*runs: dict[str, Any], total: int | None = None) -> dict[str, Any]:
    return {"total_count": len(runs) if total is None else total, "check_runs": list(runs)}


def _matrix_run(number: int, event: str = "schedule", **fields: Any) -> dict[str, Any]:
    return {
        "id": 1000 + number,
        "run_number": number,
        "run_attempt": 1,
        "workflow_id": 123,
        "path": ".github/workflows/matrix.yml",
        "head_sha": SHA,
        "event": event,
        "status": "completed",
        "conclusion": "success",
        "repository": _repository(),
        "head_repository": _repository(),
        **fields,
    }


def _matrix_page(*runs: dict[str, Any], total: int | None = None) -> dict[str, Any]:
    return {"total_count": len(runs) if total is None else total, "workflow_runs": list(runs)}


def _matrix_evidence(run: dict[str, Any]) -> dict[str, Any]:
    return {
        **{field: value for field, value in run.items() if field not in ("repository", "head_repository")},
        "repository_id": REPOSITORY_ID,
    }


def _ref(sha: str = SHA, kind: str = "commit") -> dict[str, Any]:
    return {"ref": f"refs/tags/{TAG}", "object": {"sha": sha, "type": kind}}


def _tag_object(sha: str, kind: str) -> dict[str, Any]:
    return {"tag": TAG, "object": {"sha": sha, "type": kind}}


def _repository(identifier: Any = REPOSITORY_ID) -> dict[str, Any]:
    return {"id": identifier, "name": "octo-repo", "full_name": REPOSITORY, "private": False}


def _passing(first: dict[str, Any] | None = None) -> dict[str, Any]:
    """Routes for a lightweight tag whose commit carries every required check, optionally overriding the first."""
    runs = [first or _run(REQUIRED[0], 1), *[_run(name, number) for number, name in enumerate(REQUIRED[1:], 2)]]
    return {REF: _ref(), FIRST_PAGE: _page(*runs)}


def _http_error(path: str, code: int, message: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(f"{vrc.API}{path}", code, message, Message(), None)


class VerifyReleaseChecksTests(unittest.TestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, {"GH_TOKEN": "g" * 24})
        environment.start()
        self.addCleanup(environment.stop)

    def _verify(
        self, routes: dict[str, Any], links: Mapping[str, str | list[str]] | None = None, **overrides: Any
    ) -> dict[str, Any]:
        self.router = Router(routes, links)
        with patch.object(vrc, "_OPENER", self.router):
            return vrc.verify(tag=TAG, repository=REPOSITORY, required=REQUIRED, **overrides)

    def _refused(
        self,
        routes: dict[str, Any],
        error: type[vrc.ReleaseCheckError],
        code: str,
        links: Mapping[str, str | list[str]] | None = None,
        **overrides: Any,
    ) -> vrc.ReleaseCheckError:
        self.router = Router(routes, links)
        with patch.object(vrc, "_OPENER", self.router), self.assertRaises(error) as caught:
            vrc.verify(tag=TAG, repository=REPOSITORY, required=REQUIRED, **overrides)
        refusal = caught.exception
        self.assertEqual(refusal.code, code)
        self.assertTrue(refusal.next_action)
        return refusal

    def _main(self, directory: Path, routes: dict[str, Any], *extra: str, required: list[str] | None = None) -> int:
        output = directory / "github-output"
        argv = ["verify_release_checks.py", "--tag", TAG, "--repository", REPOSITORY]
        for value in [",".join(REQUIRED)] if required is None else required:
            argv += ["--required", value]
        argv += extra
        with (
            patch.object(sys, "argv", argv),
            patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}),
            patch.object(vrc, "_OPENER", Router(routes)),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            code = vrc.main()
        self.step_output = output.read_text(encoding="utf-8") if output.exists() else ""
        return code

    def _assert_private_evidence(self, path: Path) -> None:
        if os.name == "nt":
            from agent_lifecycle.contracts.private_storage import private_fingerprint

            self.assertTrue(private_fingerprint(path))
        else:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_every_required_check_succeeded(self) -> None:
        proof = self._verify(_passing())

        self.assertIs(proof["verified"], True)
        self.assertEqual(proof["schemaVersion"], "alk-release-checks-proof.v1")
        self.assertEqual(
            (proof["tag"], proof["repository"], proof["sha"], proof["required"]), (TAG, REPOSITORY, SHA, REQUIRED)
        )
        self.assertEqual([run["name"] for run in proof["checkRuns"]], REQUIRED)
        self.assertEqual(set(proof["checkRuns"][0]), set(vrc.CHECK_RUN_FIELDS))
        self.assertIn("app", vrc.CHECK_RUN_FIELDS)
        # The proof keeps the (app id, slug) pair branch protection matches on, nothing else about the app.
        self.assertEqual([run["app"] for run in proof["checkRuns"]], [GITHUB_ACTIONS] * len(REQUIRED))
        self.assertEqual(datetime.fromisoformat(proof["generatedAt"]).utcoffset(), timedelta(0))
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE])
        self.assertNotIn("matrixRun", proof)
        self.assertEqual(self.router.requests[0][1]["Authorization"], "Bearer " + "g" * 24)
        self.assertEqual(self.router.requests[0][1]["Accept"], "application/vnd.github+json")
        self.assertEqual(self.router.requests[0][2], vrc.TIMEOUT_SECONDS)

    def test_provider_bounds_are_pinned(self) -> None:
        self.assertEqual(vrc.API, "https://api.github.com")
        self.assertEqual((vrc.MAX_TAG_HOPS, vrc.MAX_PAGES, vrc.PER_PAGE), (3, 10, 100))
        self.assertEqual(vrc.MAX_RESPONSE_BYTES, 2 * 1024 * 1024)
        self.assertEqual((vrc.GITHUB_ACTIONS_APP_ID, vrc.GITHUB_ACTIONS_APP_SLUG), (15368, "github-actions"))
        self.assertGreater(vrc.TIMEOUT_SECONDS, 0)
        # The API base is fixed: the CLI offers no override.
        with (
            patch.object(sys, "argv", ["verify_release_checks.py", "--help"]),
            redirect_stdout(io.StringIO()) as help_text,
            self.assertRaises(SystemExit) as stopped,
        ):
            vrc.main()
        self.assertEqual(stopped.exception.code, 0)
        self.assertNotIn("base", help_text.getvalue())
        for option in ("--tag", "--repository", "--required", "--source-sha", "--require-matrix", "--out"):
            self.assertIn(option, help_text.getvalue())

    def test_matrix_requires_an_eligible_run(self) -> None:
        routes = _passing() | {SCHEDULED: _matrix_page(), DISPATCHED: _matrix_page()}
        refusal = self._refused(routes, vrc.MatrixRunError, "missing-matrix-run", require_matrix=True)

        self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SCHEDULED, DISPATCHED])
        self.assertIsNone(refusal.proof["matrixRun"])

    def test_matrix_selects_newest_run_across_events_and_keeps_compact_evidence(self) -> None:
        scheduled = _matrix_run(14, run_attempt=9, id=9000)
        dispatched = _matrix_run(17, "workflow_dispatch", run_attempt=2, path=".github/workflows/matrix.yml@main")
        routes = _passing() | {
            SCHEDULED: _matrix_page(scheduled),
            DISPATCHED: _matrix_page(
                _matrix_run(15, "workflow_dispatch", conclusion="failure"), dispatched | {"extra": 1}
            ),
            f"{MATRIX}&event=push&per_page=100&page=1": _matrix_page(_matrix_run(18, "push", conclusion="failure")),
        }

        proof = self._verify(routes, source_sha=SHA, require_matrix=True)

        self.assertIs(proof["verified"], True)
        self.assertEqual(proof["matrixRun"], _matrix_evidence(dispatched))
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SCHEDULED, DISPATCHED])
        for _, headers, timeout in self.router.requests[-2:]:
            self.assertEqual(headers["Authorization"], "Bearer " + "g" * 24)
            self.assertEqual(timeout, vrc.TIMEOUT_SECONDS)

    def test_newest_matrix_run_blocks_older_success(self) -> None:
        scheduled = _matrix_run(2)
        for status, conclusion, code in (
            ("queued", None, "pending-matrix-run"),
            ("in_progress", None, "pending-matrix-run"),
            ("completed", "failure", "failed-matrix-run"),
            ("completed", "cancelled", "failed-matrix-run"),
        ):
            with self.subTest(status=status, conclusion=conclusion):
                newest = _matrix_run(3, "workflow_dispatch", run_attempt=2, status=status, conclusion=conclusion)
                routes = _passing() | {SCHEDULED: _matrix_page(scheduled), DISPATCHED: _matrix_page(newest)}
                refusal = self._refused(routes, vrc.MatrixRunError, code, require_matrix=True)
                self.assertEqual(refusal.proof["matrixRun"], _matrix_evidence(newest))

    def test_matrix_refuses_mismatched_and_malformed_rows_even_before_latest(self) -> None:
        for fields, code in (
            ({"head_sha": OTHER_SHA}, "matrix-run-mismatch"),
            ({"path": ".github/workflows/other.yml"}, "matrix-run-mismatch"),
            ({"path": ".github/workflows/matrix.yml@"}, "matrix-run-mismatch"),
            ({"path": ".github/workflows/matrix.yml@refs/heads/../main"}, "matrix-run-mismatch"),
            ({"event": "push"}, "matrix-run-mismatch"),
            ({"event": "workflow_dispatch"}, "matrix-run-mismatch"),
            ({"id": 0}, "malformed"),
            ({"run_number": True}, "malformed"),
            ({"run_attempt": "2"}, "malformed"),
            ({"workflow_id": None}, "malformed"),
            ({"repository": _repository() | {"full_name": "other/repo"}}, "matrix-run-mismatch"),
            ({"head_repository": _repository(REPOSITORY_ID + 1)}, "matrix-run-mismatch"),
            ({"status": "unrecognized"}, "malformed"),
            ({"conclusion": None}, "malformed"),
            ({"status": "queued", "conclusion": "success"}, "malformed"),
        ):
            with self.subTest(fields=fields):
                row = _matrix_run(1) | fields
                routes = _passing() | {SCHEDULED: _matrix_page(row, _matrix_run(2)), DISPATCHED: _matrix_page()}
                self._refused(routes, vrc.ProviderUnavailable, code, require_matrix=True)

    def test_matrix_repository_names_are_validated_before_case_folding(self) -> None:
        repository = "octo-org/octo-kit"
        identity = _repository() | {"full_name": repository.upper()}
        row = _matrix_run(1, repository=identity, head_repository=identity)
        self.assertEqual(vrc._matrix_run(row, repository, SHA, "schedule")["repository_id"], REPOSITORY_ID)
        for field in ("repository", "head_repository"):
            with self.subTest(field=field), self.assertRaisesRegex(vrc.ProviderUnavailable, "matrix-run-mismatch"):
                malformed = row | {field: identity | {"full_name": "octo-org/octo-\u212ait"}}
                vrc._matrix_run(malformed, repository, SHA, "schedule")

    def test_matrix_checks_every_page_and_refuses_inconsistent_or_capped_listings(self) -> None:
        first = [_matrix_run(number) for number in range(1, 101)]
        latest = _matrix_run(101)
        second = SCHEDULED.removesuffix("1") + "2"
        links = {SCHEDULED: f'<{vrc.API}{second}>; rel="next"'}
        routes = _passing() | {
            SCHEDULED: _matrix_page(*first, total=101),
            second: _matrix_page(latest, total=101),
            DISPATCHED: _matrix_page(),
        }

        numeric = second.replace(f"/repos/{REPOSITORY}/", f"/repositories/{REPOSITORY_ID}/")
        for continuation in (second, numeric):
            valid_links = {
                SCHEDULED: [f'<{vrc.API}{continuation}>; rel="next"', f'<{vrc.API}{continuation}>; rel="last"'],
                second: f'<{vrc.API}{SCHEDULED}>; rel="prev", <{vrc.API}{SCHEDULED}>; rel="first"',
            }
            proof = self._verify(routes, valid_links, require_matrix=True)
            self.assertEqual(proof["matrixRun"], _matrix_evidence(latest))
            self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SCHEDULED, second, DISPATCHED])
        for target in (
            f"{vrc.API}{second.removesuffix('2')}3",
            f"{vrc.API}{second.replace(SHA, OTHER_SHA)}",
            f"{vrc.API}{second.replace('schedule', 'workflow_dispatch')}",
            f"{vrc.API}{numeric.replace(str(REPOSITORY_ID), '1')}",
            f"{vrc.API}{second}&status=success",
            f"https://example.net{second}",
            f"https://api.git\thub.com{second}",
            f"\x00{vrc.API}{second}",
        ):
            with self.subTest(target=target):
                invalid_links = {SCHEDULED: f'<{target}>; rel="next"'}
                self._refused(
                    routes, vrc.ProviderUnavailable, "inconsistent-matrix-listing", invalid_links, require_matrix=True
                )
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SCHEDULED])
        for incomplete, continuation in (
            (routes, {}),
            (routes | {second: _matrix_page(total=101)}, links),
            (routes | {second: _matrix_page(latest, total=102)}, links),
            (routes | {second: _matrix_page(first[0] | {"run_attempt": 2}, total=101)}, links),
            (routes | {DISPATCHED: _matrix_page(_matrix_run(101, "workflow_dispatch", id=500))}, links),
            (routes | {DISPATCHED: _matrix_page(_matrix_run(102, "workflow_dispatch", workflow_id=124))}, links),
            (routes, links | {second: f'<{vrc.API}{second}>; rel="next"'}),
        ):
            self._refused(
                incomplete, vrc.ProviderUnavailable, "inconsistent-matrix-listing", continuation, require_matrix=True
            )
        capped = _passing() | {SCHEDULED: _matrix_page(*first, total=1000)}
        self._refused(capped, vrc.ProviderUnavailable, "too-many-matrix-runs", links, require_matrix=True)
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SCHEDULED])

    def test_matrix_rejects_malformed_or_hidden_links_on_an_apparently_final_page(self) -> None:
        routes = _passing() | {SCHEDULED: _matrix_page(_matrix_run(1)), DISPATCHED: _matrix_page()}
        second = SCHEDULED.removesuffix("1") + "2"
        for link in (
            f'<{vrc.API}{second}>; rel="next',
            f'<{vrc.API}{second} >; rel="next"',
            f'<{vrc.API}{second}>; rel="last"',
            [f'<{vrc.API}{SCHEDULED}>; rel="first"', f'<{vrc.API}{second}>; rel="next"'],
        ):
            with self.subTest(link=link):
                self._refused(
                    routes,
                    vrc.ProviderUnavailable,
                    "inconsistent-matrix-listing",
                    {SCHEDULED: link},
                    require_matrix=True,
                )
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SCHEDULED])

    def test_matrix_rejects_duplicate_json_members_and_non_json_numbers(self) -> None:
        page = json.dumps(_matrix_page(_matrix_run(1)))
        for wire_body in (
            page.replace('"total_count": 1', '"total_count": 2, "total_count": 1'),
            page.replace(f'"head_sha": "{SHA}"', f'"head_sha": "{OTHER_SHA}", "head_sha": "{SHA}"'),
            page.replace('"total_count": 1', '"ignored": NaN, "total_count": 1'),
        ):
            with self.subTest(wire_body=wire_body):
                routes = _passing() | {SCHEDULED: wire_body.encode()}
                self._refused(routes, vrc.ProviderUnavailable, "non-json", require_matrix=True)
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SCHEDULED])

    def test_matrix_requires_full_http_responses(self) -> None:
        body = json.dumps(_matrix_page(_matrix_run(1))).encode()
        length = str(len(body))
        for status, headers in (
            (206, []),
            (200, [("Content-Range", "bytes 0-19/120")]),
            (200, [("Content-Length", str(len(body) + 1))]),
            (200, [("Content-Length", length), ("Content-Length", length)]),
            (200, [("Content-Length", length), ("Transfer-Encoding", "chunked")]),
            (200, [("Transfer-Encoding", "chunked"), ("Transfer-Encoding", "chunked")]),
            (200, [("Transfer-Encoding", "chunked, chunked")]),
            (200, [("Transfer-Encoding", "invalid")]),
        ):
            with self.subTest(status=status, headers=headers):
                response_headers = Message()
                for name, value in headers:
                    response_headers[name] = value
                routes = _passing() | {SCHEDULED: _Response(body, response_headers, status)}
                self._refused(routes, vrc.ProviderUnavailable, "incomplete-matrix-response", require_matrix=True)
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SCHEDULED])
        for field, value in (("Content-Length", length), ("Transfer-Encoding", "Chunked")):
            with self.subTest(field=field):
                response_headers = Message()
                response_headers[field] = value
                routes = _passing() | {
                    SCHEDULED: _Response(body, response_headers),
                    DISPATCHED: _matrix_page(),
                }
                self.assertIs(self._verify(routes, require_matrix=True)["verified"], True)

    def test_matrix_cli_writes_private_evidence_and_existing_step_output(self) -> None:
        run = _matrix_run(1)
        routes = _passing() | {SCHEDULED: _matrix_page(run), DISPATCHED: _matrix_page()}
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            evidence = directory / "matrix.json"
            self.assertEqual(
                self._main(directory, routes, "--source-sha", SHA, "--require-matrix", "--out", str(evidence)), 0
            )
            self.assertEqual(json.loads(evidence.read_text(encoding="utf-8"))["matrixRun"], _matrix_evidence(run))
            self.assertEqual(self.step_output, f"verified_sha={SHA}\n")
            self._assert_private_evidence(evidence)

    def test_matrix_opt_in_preserves_existing_source_and_required_check_gates(self) -> None:
        self._refused(_passing(), vrc.TagResolutionError, "source-mismatch", source_sha=OTHER_SHA, require_matrix=True)
        self.assertEqual(self.router.paths, [REF])
        self._refused(
            _passing(_run(REQUIRED[0], 1, conclusion="failure")),
            vrc.CheckRunError,
            "failed-check",
            require_matrix=True,
        )
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE])

    def test_opener_refuses_to_build_redirect_requests(self) -> None:
        # urllib would forward every header, the credential included, to whatever a 3xx points at.
        handlers = [
            handler for handler in vrc._OPENER.handlers if isinstance(handler, urllib.request.HTTPRedirectHandler)
        ]
        self.assertEqual([type(handler) for handler in handlers], [vrc._NoRedirect])
        request = urllib.request.Request(f"{vrc.API}{REF}")
        self.assertIsNone(handlers[0].redirect_request(request, None, 302, "Found", {}, "https://evil.example/steal"))

    def test_missing_check_is_refused(self) -> None:
        routes = _passing()
        routes[FIRST_PAGE] = _page(*[_run(name, number) for number, name in enumerate(REQUIRED[:-1], 1)])

        refusal = self._refused(routes, vrc.CheckRunError, "missing-check")

        self.assertIn("CodeQL / Python", str(refusal))
        self.assertEqual(
            (refusal.proof["verified"], refusal.proof["sha"], len(refusal.proof["checkRuns"])), (False, SHA, 4)
        )

    def test_unsuccessful_check_is_refused(self) -> None:
        for conclusion in ("failure", "cancelled", "neutral", "skipped", "timed_out", "action_required"):
            with self.subTest(conclusion=conclusion):
                self._refused(_passing(_run(REQUIRED[0], 1, conclusion=conclusion)), vrc.CheckRunError, "failed-check")
        for status in ("queued", "in_progress", "waiting", "pending", "requested"):
            with self.subTest(status=status):
                routes = _passing(_run(REQUIRED[0], 1, status=status, conclusion=None))
                self._refused(routes, vrc.CheckRunError, "pending-check")

    def test_duplicate_check_runs_pass_when_the_latest_attempt_succeeded(self) -> None:
        runs = [_run(name, number) for number, name in enumerate(REQUIRED, 2)]

        # A newer successful repeat passes and every attempt stays in the proof.
        proof = self._verify(_passing() | {FIRST_PAGE: _page(*runs, _run(REQUIRED[0], 9))})
        self.assertEqual(len(proof["checkRuns"]), len(REQUIRED) + 1)
        # A newer failed repeat is the latest attempt, so it decides.
        self._refused(
            _passing() | {FIRST_PAGE: _page(*runs, _run(REQUIRED[0], 9, conclusion="failure"))},
            vrc.CheckRunError,
            "failed-check",
        )

    def test_newer_successful_rerun_supersedes_an_older_failed_attempt(self) -> None:
        # filter=all keeps the older attempt in the proof as evidence; the greatest id, the latest attempt, decides.
        older, newer = _run(REQUIRED[0], 1, conclusion="failure"), _run(REQUIRED[0], 9)
        rest = [_run(name, number) for number, name in enumerate(REQUIRED[1:], 100)]
        for attempts in ((older, newer), (newer, older)):
            with self.subTest(attempts=[run["id"] for run in attempts]):
                proof = self._verify(_passing() | {FIRST_PAGE: _page(*attempts, *rest)})
                self.assertIs(proof["verified"], True)
                self.assertEqual(sorted(run["id"] for run in proof["checkRuns"] if run["name"] == REQUIRED[0]), [1, 9])
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE])
        # An older pending attempt is superseded the same way, whichever page lists it.
        older_queued = _run(REQUIRED[0], 1, status="queued", conclusion=None)
        first = _passing() | {FIRST_PAGE: _page(older_queued, newer, *rest)}
        self.assertIs(self._verify(first)["verified"], True)
        pages = {
            REF: _ref(),
            FIRST_PAGE: _page(newer, *rest[:2], total=len(rest) + 2),
            SECOND_PAGE: _page(older_queued, *rest[2:], total=len(rest) + 2),
        }
        links = {FIRST_PAGE: f'<{vrc.API}{SECOND_PAGE}>; rel="next"'}
        self.assertIs(self._verify(pages, links)["verified"], True)
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SECOND_PAGE])

    def test_newest_attempt_failed_or_pending_is_refused(self) -> None:
        older_success = _run(REQUIRED[0], 1)
        rest = [_run(name, number) for number, name in enumerate(REQUIRED[1:], 100)]
        for newer, code in (
            (_run(REQUIRED[0], 9, conclusion="failure"), "failed-check"),
            (_run(REQUIRED[0], 9, status="in_progress", conclusion=None), "pending-check"),
        ):
            with self.subTest(code=code):
                refusal = self._refused(
                    _passing() | {FIRST_PAGE: _page(newer, older_success, *rest)}, vrc.CheckRunError, code
                )
                self.assertEqual(len(refusal.proof["checkRuns"]), len(REQUIRED) + 1)

    def test_required_check_from_another_app_is_refused(self) -> None:
        rest = [_run(name, number) for number, name in enumerate(REQUIRED[1:], 100)]
        trusted, foreign = _run(REQUIRED[0], 1), _run(REQUIRED[0], 9, app=OTHER_APP)
        older_foreign, newer_trusted = _run(REQUIRED[0], 1, app=OTHER_APP), _run(REQUIRED[0], 9)
        # Alone, newer than a trusted success and older than one, in either response order: any run of a required
        # name from another app is refused, whichever attempt carries the greatest id.
        for attempts in (
            (foreign,),
            (trusted, foreign),
            (foreign, trusted),
            (older_foreign, newer_trusted),
            (newer_trusted, older_foreign),
        ):
            with self.subTest(attempts=[(run["id"], run["app"]["slug"]) for run in attempts]):
                refusal = self._refused(
                    _passing() | {FIRST_PAGE: _page(*attempts, *rest)},
                    vrc.CheckRunError,
                    "untrusted-check-app",
                )
                self.assertIn(REQUIRED[0], str(refusal))
                self.assertIn("someone-else", str(refusal))
                self.assertNotEqual(refusal.next_action, vrc.CheckRunError.default_action)
                self.assertIn("do not publish", refusal.next_action)
                self.assertIn(f"app id {vrc.GITHUB_ACTIONS_APP_ID}", refusal.next_action)
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE])
        # Both halves of the pair must match: the familiar slug under another app id is still not the protected check.
        for app in ({"id": vrc.GITHUB_ACTIONS_APP_ID, "slug": "someone-else"}, {**OTHER_APP, "slug": "github-actions"}):
            with self.subTest(app=app):
                self._refused(
                    _passing() | {FIRST_PAGE: _page(trusted, _run(REQUIRED[0], 9, app=app), *rest)},
                    vrc.CheckRunError,
                    "untrusted-check-app",
                )
        # A foreign run under a name that is not required is evidence, not a refusal.
        routes = _passing()
        routes[FIRST_PAGE]["check_runs"].append(_run("deploy / docs", 99, app=OTHER_APP))
        routes[FIRST_PAGE]["total_count"] = len(REQUIRED) + 1
        proof = self._verify(routes)
        self.assertIs(proof["verified"], True)
        self.assertEqual(proof["checkRuns"][-1]["app"], OTHER_APP)

    def test_missing_or_malformed_app_is_refused(self) -> None:
        without_app = {key: value for key, value in _run(REQUIRED[0], 1).items() if key != "app"}
        cases = (
            ("missing", without_app),
            ("null", _run(REQUIRED[0], 1, app=None)),
            ("empty", _run(REQUIRED[0], 1, app={})),
            ("no id", _run(REQUIRED[0], 1, app={"slug": "github-actions"})),
            ("no slug", _run(REQUIRED[0], 1, app={"id": 15368})),
            ("string id", _run(REQUIRED[0], 1, app={"id": "15368", "slug": "github-actions"})),
            ("float id", _run(REQUIRED[0], 1, app={"id": 15368.0, "slug": "github-actions"})),
            ("bool id", _run(REQUIRED[0], 1, app={"id": True, "slug": "github-actions"})),
            ("zero id", _run(REQUIRED[0], 1, app={"id": 0, "slug": "github-actions"})),
            ("numeric slug", _run(REQUIRED[0], 1, app={"id": 15368, "slug": 7})),
            ("empty slug", _run(REQUIRED[0], 1, app={"id": 15368, "slug": ""})),
            ("not an object", _run(REQUIRED[0], 1, app="github-actions")),
            ("a list", _run(REQUIRED[0], 1, app=[])),
        )
        for label, run in cases:
            with self.subTest(app=label):
                self._refused(_passing(run), vrc.ProviderUnavailable, "malformed")
        # The whole listing is refused, whichever run carries the malformed app.
        routes = _passing()
        routes[FIRST_PAGE]["check_runs"].append(_run("deploy / docs", 99, app=None))
        routes[FIRST_PAGE]["total_count"] = len(REQUIRED) + 1
        self._refused(routes, vrc.ProviderUnavailable, "malformed")

    def test_check_run_for_another_commit_is_refused(self) -> None:
        refusal = self._refused(_passing(_run(REQUIRED[0], 1, sha=OTHER_SHA)), vrc.CheckRunError, "stale-check-run")

        self.assertIn(OTHER_SHA, str(refusal))

    def test_annotated_tag_is_dereferenced_to_its_commit(self) -> None:
        chain = {
            REF: _ref(OUTER_TAG, "tag"),
            OUTER: _tag_object(INNER_TAG, "tag"),
            INNER: _tag_object(SHA, "commit"),
            FIRST_PAGE: _passing()[FIRST_PAGE],
        }

        self.assertEqual(self._verify(chain)["sha"], SHA)

        self.assertEqual(self.router.paths, [REF, OUTER, INNER, FIRST_PAGE])
        deepest = "e" * 40
        three_hops = {
            REF: _ref(OUTER_TAG, "tag"),
            OUTER: _tag_object(INNER_TAG, "tag"),
            INNER: _tag_object(deepest, "tag"),
            f"/repos/{REPOSITORY}/git/tags/{deepest}": _tag_object(SHA, "commit"),
            FIRST_PAGE: _passing()[FIRST_PAGE],
        }
        self.assertEqual(self._verify(three_hops)["verified"], True)
        self.assertEqual(len(self.router.paths), 5)

    def test_annotated_tag_chain_longer_than_three_hops_is_refused(self) -> None:
        loop = {
            REF: _ref(OUTER_TAG, "tag"),
            OUTER: _tag_object(INNER_TAG, "tag"),
            INNER: _tag_object(OUTER_TAG, "tag"),
            FIRST_PAGE: _passing()[FIRST_PAGE],
        }

        refusal = self._refused(loop, vrc.TagResolutionError, "tag-chain-too-deep")

        self.assertIsNone(refusal.proof["sha"])
        # The loop is cut after exactly three dereferences; the listing is never requested.
        self.assertEqual(self.router.paths, [REF, OUTER, INNER, OUTER])
        fourth = f"/repos/{REPOSITORY}/git/tags/{'e' * 40}"
        fifth = f"/repos/{REPOSITORY}/git/tags/{'f' * 40}"
        four_hops = {
            REF: _ref(OUTER_TAG, "tag"),
            OUTER: _tag_object(INNER_TAG, "tag"),
            INNER: _tag_object("e" * 40, "tag"),
            fourth: _tag_object("f" * 40, "tag"),
            fifth: _tag_object(SHA, "commit"),
            FIRST_PAGE: _passing()[FIRST_PAGE],
        }
        self._refused(four_hops, vrc.TagResolutionError, "tag-chain-too-deep")
        self.assertEqual(self.router.paths, [REF, OUTER, INNER, fourth])

    def test_source_sha_mismatch_is_refused_before_listing_checks(self) -> None:
        refusal = self._refused(_passing(), vrc.TagResolutionError, "source-mismatch", source_sha=OTHER_SHA)

        self.assertIn(OTHER_SHA, str(refusal))
        self.assertEqual(self.router.paths, [REF])
        self.assertIs(self._verify(_passing(), source_sha=SHA)["verified"], True)

    def test_pagination_follows_next_links_within_the_listing(self) -> None:
        runs = [_run(name, number) for number, name in enumerate(REQUIRED, 1)]
        routes = {
            REF: _ref(),
            FIRST_PAGE: _page(*runs[:2], total=len(runs)),
            SECOND_PAGE: _page(*runs[2:], total=len(runs)),
        }
        links = {FIRST_PAGE: f'<{vrc.API}{SECOND_PAGE}>; rel="next", <{vrc.API}{SECOND_PAGE}>; rel="last"'}

        proof = self._verify(routes, links)

        self.assertEqual(len(proof["checkRuns"]), len(REQUIRED))
        # A continuation on the original path is followed without asking GitHub for anything else.
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SECOND_PAGE])
        self._refused(
            routes,
            vrc.ProviderUnavailable,
            "unexpected-next-page",
            {FIRST_PAGE: f'<https://evil.example{SECOND_PAGE}>; rel="next"'},
        )
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE])
        self._refused(routes, vrc.ProviderUnavailable, "inconsistent-listing")
        # An endless listing (the last page links back to the second) stops after exactly ten pages, asked for on
        # the original path only: no route exists for the repository, so a request for it fails with a KeyError.
        pages = [FIRST_PAGE, *[f"{CHECKS}?per_page=100&filter=all&page={number}" for number in range(2, 13)]]
        endless = {REF: _ref(), **{path: _page(total=0) for path in pages}}
        links = {path: f'<{vrc.API}{following}>; rel="next"' for path, following in pairwise([*pages, pages[1]])}
        self._refused(endless, vrc.ProviderUnavailable, "too-many-pages", links)
        self.assertEqual(self.router.paths, [REF, *pages[:10]])

    def test_listing_must_report_exactly_as_many_unique_runs_as_its_total(self) -> None:
        runs = [_run(name, number) for number, name in enumerate(REQUIRED, 1)]
        links = {FIRST_PAGE: f'<{vrc.API}{SECOND_PAGE}>; rel="next"'}
        # total_count 4 with 5 rows, and each direction of disagreement, contradict the listing.
        for page in (
            _page(*runs[:4], _run("deploy / docs", 99), total=4),
            _page(*runs, total=4),
            _page(*runs, total=6),
        ):
            with self.subTest(total=page["total_count"], rows=len(page["check_runs"])):
                self._refused(_passing() | {FIRST_PAGE: page}, vrc.ProviderUnavailable, "inconsistent-listing")
        # A repeated id pads the row count but collapses to one run, so the total no longer matches.
        padded = {REF: _ref(), FIRST_PAGE: _page(*runs[:3], total=6), SECOND_PAGE: _page(*runs[3:], runs[4], total=6)}
        self._refused(padded, vrc.ProviderUnavailable, "inconsistent-listing", links)
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SECOND_PAGE])
        # The same run on two pages is one run when the unique count still matches...
        repeated = {
            REF: _ref(),
            FIRST_PAGE: _page(*runs[:3], total=len(runs)),
            SECOND_PAGE: _page(runs[2], *runs[3:], total=len(runs)),
        }
        self.assertEqual([run["id"] for run in self._verify(repeated, links)["checkRuns"]], [run["id"] for run in runs])
        # ...unless the repeated id comes back as a different run.
        changed = {
            **repeated,
            SECOND_PAGE: _page(_run(REQUIRED[2], 3, conclusion="failure"), *runs[3:], total=len(runs)),
        }
        self._refused(changed, vrc.ProviderUnavailable, "malformed", links)

    def test_next_link_is_found_whatever_the_parameter_order_or_quoting(self) -> None:
        runs = [_run(name, number) for number, name in enumerate(REQUIRED, 1)]
        routes = {
            REF: _ref(),
            FIRST_PAGE: _page(*runs[:2], total=len(runs)),
            SECOND_PAGE: _page(*runs[2:], total=len(runs)),
        }
        page, last = f"{vrc.API}{SECOND_PAGE}", f"{vrc.API}{CHECKS}?per_page=100&filter=all&page=6"
        for link in (
            f'<{page}>; rel="next"',  # the form GitHub sends
            f"<{page}>; rel=next",
            f"<{page}>;rel=next;",
            f'<{page}>; results_per_page="100"; rel="next"',
            f'<{page}>; rel=next; title="a, b; c"',
            f'<{last}>; rel="last", <{page}>; rel=next',
            f'<{page}>; REL="Next"',
        ):
            with self.subTest(link=link):
                self.assertEqual(len(self._verify(routes, {FIRST_PAGE: link})["checkRuns"]), len(REQUIRED))
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SECOND_PAGE])
        for link, code in (
            (f"<{page}>; rel=next, <{page}>; rel=next", "unexpected-next-page"),
            (f"<https://evil.example{SECOND_PAGE}>; rel=next", "unexpected-next-page"),
            (f'<{last}>; rel="last"', "inconsistent-listing"),  # no next page: the count then falls short
        ):
            with self.subTest(link=link):
                self._refused(routes, vrc.ProviderUnavailable, code, {FIRST_PAGE: link})

    def test_next_link_must_continue_the_all_attempts_listing(self) -> None:
        runs = [_run(name, number) for number, name in enumerate(REQUIRED, 1)]
        routes = {
            REF: _ref(),
            FIRST_PAGE: _page(*runs[:2], total=len(runs)),
            SECOND_PAGE: _page(*runs[2:], total=len(runs)),
        }

        def next_link(query: str | None) -> dict[str, str]:
            # No route exists for any other query: a wrongly followed link fails the test with a KeyError.
            return {FIRST_PAGE: f'<{vrc.API}{CHECKS}{"" if query is None else "?" + query}>; rel="next"'}

        # The form GitHub sends is followed, whatever the parameter order or encoding, and asked for canonically.
        for query in (
            "per_page=100&filter=all&page=2",
            "filter=all&page=2&per_page=100",
            "page=2&per_page=100&filter=all",
            "filter=%61ll&per_page=100&page=2",
        ):
            with self.subTest(query=query):
                self.assertEqual(len(self._verify(routes, next_link(query))["checkRuns"]), len(REQUIRED))
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SECOND_PAGE])
        # A continuation that drops filter=all, narrows the listing or pads the page is refused before any request.
        for query in (
            None,  # no query at all
            "per_page=100&page=2",  # filter omitted: GitHub then answers the default filter=latest, older attempts hidden
            "per_page=100&filter=latest&page=2",
            "per_page=100&filter=all&page=2&check_name=lint-and-types",
            "per_page=100&filter=all&page=2&status=success",
            "per_page=100&filter=all&page=2&app_id=15368",
            "per_page=100&filter=all&page=2&check_suite_id=7",
            "per_page=100&filter=all&page=2&created_after=2026-12-01",
            "per_page=100&filter=all&page=2&check_name=",  # an empty value still is a parameter
            "per_page=50&filter=all&page=2",
            "per_page=100&filter=all",  # page omitted
            "per_page=100&filter=all&page=two",
            "per_page=100&filter=all&page=1.5",
            "per_page=100&filter=all&page=-1",
            "per_page=100&filter=all&page=+2",
            "per_page=100&filter=all&page=02",
            "per_page=100&filter=all&page=0",
            "per_page=100&filter=all&filter=all&page=2",  # a repeated parameter
        ):
            with self.subTest(query=query):
                refusal = self._refused(routes, vrc.ProviderUnavailable, "unexpected-next-page", next_link(query))
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE])
                self.assertIs(refusal.proof["verified"], False)

    def test_next_link_naming_the_repository_by_number_is_followed_on_the_original_path(self) -> None:
        # GitHub's rel="next" for a check run listing names the repository by number, not by owner/name.
        runs = [_run(name, number) for number, name in enumerate(REQUIRED, 1)]
        routes = {
            REF: _ref(),
            FIRST_PAGE: _page(*runs[:2], total=len(runs)),
            SECOND_PAGE: _page(*runs[2:], total=len(runs)),
            REPOSITORY_INFO: _repository(),
        }
        # No route exists for the numeric path: a request for it fails the test with a KeyError.
        link = f'<{vrc.API}{NUMERIC_SECOND_PAGE}>; rel="next", <{vrc.API}{NUMERIC_SECOND_PAGE}>; rel="last"'

        proof = self._verify(routes, {FIRST_PAGE: link})

        self.assertIs(proof["verified"], True)
        self.assertEqual(len(proof["checkRuns"]), len(REQUIRED))
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE, REPOSITORY_INFO, SECOND_PAGE])
        # Its query is read exactly as strictly as on the original path: followed whatever the order or encoding...
        for query in ("filter=all&page=2&per_page=100", "page=2&filter=%61ll&per_page=100"):
            with self.subTest(query=query):
                links = {FIRST_PAGE: f'<{vrc.API}{NUMERIC_CHECKS}?{query}>; rel="next"'}
                self.assertEqual(len(self._verify(routes, links)["checkRuns"]), len(REQUIRED))
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE, REPOSITORY_INFO, SECOND_PAGE])
        # ...and refused when it narrows the listing, before the repository's number is asked for.
        for query in (
            "per_page=100&page=2",
            "per_page=100&filter=latest&page=2",
            "per_page=100&filter=all&page=2&check_name=lint-and-types",
        ):
            with self.subTest(query=query):
                links = {FIRST_PAGE: f'<{vrc.API}{NUMERIC_CHECKS}?{query}>; rel="next"'}
                self._refused(routes, vrc.ProviderUnavailable, "unexpected-next-page", links)
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE])

    def test_next_link_naming_another_repository_by_number_is_refused(self) -> None:
        # A path of the right shape is the listing only with the repository's own number, which is asked for to tell.
        runs = [_run(name, number) for number, name in enumerate(REQUIRED, 1)]
        routes = {REF: _ref(), FIRST_PAGE: _page(*runs[:2], total=len(runs)), REPOSITORY_INFO: _repository()}
        path = f"/repositories/{REPOSITORY_ID + 1}/commits/{SHA}/check-runs"
        links = {FIRST_PAGE: f'<{vrc.API}{path}?per_page=100&filter=all&page=2>; rel="next"'}

        refusal = self._refused(routes, vrc.ProviderUnavailable, "unexpected-next-page", links)

        self.assertEqual(self.router.paths, [REF, FIRST_PAGE, REPOSITORY_INFO])
        self.assertIs(refusal.proof["verified"], False)

    def test_next_link_of_a_path_no_form_of_the_listing_takes_is_refused_without_the_lookup(self) -> None:
        # Only a path shaped like the numeric listing of this commit is worth asking for the number: anything else
        # is refused on sight. No route answers a request for the repository: one would fail the test with a KeyError.
        runs = [_run(name, number) for number, name in enumerate(REQUIRED, 1)]
        routes = {REF: _ref(), FIRST_PAGE: _page(*runs[:2], total=len(runs))}
        for path in (
            f"/repositories/{REPOSITORY_ID}/commits/{OTHER_SHA}/check-runs",  # numeric-looking, another commit's
            f"/repositories/0/commits/{SHA}/check-runs",  # zero
            f"/repositories/abc/commits/{SHA}/check-runs",  # not a number
            f"/repositories/{REPOSITORY}/commits/{SHA}/check-runs",  # owner/name in the number's place
            f"/repositories/0{REPOSITORY_ID}/commits/{SHA}/check-runs",  # padded: not how GitHub writes a number
            f"/repositories/+{REPOSITORY_ID}/commits/{SHA}/check-runs",  # signed
            f"/repositories/{REPOSITORY_ID}/issues",  # not the listing
            f"/repos/someone-else/octo-repo/commits/{SHA}/check-runs",  # another repository by name
        ):
            with self.subTest(path=path):
                links = {FIRST_PAGE: f'<{vrc.API}{path}?per_page=100&filter=all&page=2>; rel="next"'}
                refusal = self._refused(routes, vrc.ProviderUnavailable, "unexpected-next-page", links)
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE])
                self.assertIs(refusal.proof["verified"], False)

    def test_next_link_on_the_original_path_never_asks_for_the_repository_number(self) -> None:
        # Only a continuation written with the repository's number needs that number: one on the original path is
        # followed whatever GitHub would answer about the repository, here a refusal.
        runs = [_run(name, number) for number, name in enumerate(REQUIRED, 1)]
        unused = _http_error(REPOSITORY_INFO, 403, "Forbidden")
        self.addCleanup(unused.close)
        routes = {
            REF: _ref(),
            FIRST_PAGE: _page(*runs[:2], total=len(runs)),
            SECOND_PAGE: _page(*runs[2:], total=len(runs)),
            REPOSITORY_INFO: unused,
        }
        links = {FIRST_PAGE: f'<{vrc.API}{SECOND_PAGE}>; rel="next", <{vrc.API}{SECOND_PAGE}>; rel="last"'}

        proof = self._verify(routes, links)

        self.assertIs(proof["verified"], True)
        self.assertEqual(len(proof["checkRuns"]), len(REQUIRED))
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE, SECOND_PAGE])

    def test_repository_number_must_be_a_positive_integer(self) -> None:
        runs = [_run(name, number) for number, name in enumerate(REQUIRED, 1)]
        links = {FIRST_PAGE: f'<{vrc.API}{NUMERIC_SECOND_PAGE}>; rel="next"'}
        for label, body in (
            ("string", _repository("65600975")),
            ("float", _repository(65600975.0)),
            ("bool", _repository(True)),
            ("zero", _repository(0)),
            ("negative", _repository(-1)),
            ("missing", {"name": "octo-repo"}),
            ("not an object", [REPOSITORY_ID]),
            ("null", None),
        ):
            with self.subTest(id=label):
                routes = {REF: _ref(), FIRST_PAGE: _page(*runs[:2], total=len(runs)), REPOSITORY_INFO: body}
                self._refused(routes, vrc.ProviderUnavailable, "malformed", links)
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE, REPOSITORY_INFO])
        # GitHub refusing to tell is a provider failure of its own.
        routes = {
            REF: _ref(),
            FIRST_PAGE: _page(*runs[:2], total=len(runs)),
            REPOSITORY_INFO: _http_error(REPOSITORY_INFO, 403, "Forbidden"),
        }
        self._refused(routes, vrc.ProviderUnavailable, "http-403", links)
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE, REPOSITORY_INFO])

    def test_repository_number_is_looked_up_lazily_once_per_verify(self) -> None:
        # A listing that ends on its first page never asks for the number, whatever Link header GitHub sends...
        for links in (
            None,
            {FIRST_PAGE: f'<{vrc.API}{FIRST_PAGE}>; rel="first", <{vrc.API}{FIRST_PAGE}>; rel="last"'},
        ):
            with self.subTest(links=links):
                self.assertIs(self._verify(_passing(), links)["verified"], True)
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE])
        # ...nor does a continuation refused on sight, on its host or its query, before its path is examined.
        for link in (
            f'<https://evil.example{NUMERIC_SECOND_PAGE}>; rel="next"',
            f'<{vrc.API}{NUMERIC_CHECKS}?per_page=100&page=2>; rel="next"',
        ):
            with self.subTest(link=link):
                self._refused(_passing(), vrc.ProviderUnavailable, "unexpected-next-page", {FIRST_PAGE: link})
                self.assertEqual(self.router.paths, [REF, FIRST_PAGE])
        # Three pages consult the number once; every page is asked for on the original path.
        runs = [_run(name, number) for number, name in enumerate(REQUIRED, 1)]
        third = f"{CHECKS}?per_page=100&filter=all&page=3"
        routes = {
            REF: _ref(),
            REPOSITORY_INFO: _repository(),
            FIRST_PAGE: _page(*runs[:2], total=len(runs)),
            SECOND_PAGE: _page(*runs[2:4], total=len(runs)),
            third: _page(*runs[4:], total=len(runs)),
        }
        links = {
            FIRST_PAGE: f'<{vrc.API}{NUMERIC_SECOND_PAGE}>; rel="next"',
            SECOND_PAGE: f'<{vrc.API}{NUMERIC_CHECKS}?per_page=100&filter=all&page=3>; rel="next"',
        }
        self.assertEqual(len(self._verify(routes, links)["checkRuns"]), len(REQUIRED))
        self.assertEqual(self.router.paths, [REF, FIRST_PAGE, REPOSITORY_INFO, SECOND_PAGE, third])

    def test_non_json_and_oversized_responses_are_refused(self) -> None:
        for body, code in (
            (b"<html>not json</html>", "non-json"),
            (b" " * (2 * 1024 * 1024 + 1), "oversized"),
            ({"total_count": "5", "check_runs": []}, "malformed"),
            ({"total_count": 1, "check_runs": [{"id": 1, "name": "lint-and-types"}]}, "malformed"),
        ):
            with self.subTest(code=code):
                self._refused(_passing() | {FIRST_PAGE: body}, vrc.ProviderUnavailable, code)

    def test_missing_tag_and_http_errors_are_refused(self) -> None:
        missing = _http_error(REF, 404, "Not Found")
        self._refused({REF: missing}, vrc.TagResolutionError, "tag-missing")
        self.assertTrue(missing.closed)
        forbidden = _http_error(REF, 403, "Forbidden")
        self._refused({REF: forbidden}, vrc.ProviderUnavailable, "http-403")
        self.assertTrue(forbidden.closed)
        interrupted = _http_error(REF, 403, "Forbidden")
        try:
            with patch.object(interrupted, "close", side_effect=OSError("close failed")) as close:
                self._refused({REF: interrupted}, vrc.ProviderUnavailable, "http-403")
                close.assert_called_once_with()
        finally:
            interrupted.close()
        self._refused({REF: OSError("connection reset")}, vrc.ProviderUnavailable, "transport")
        self._refused(
            {REF: _ref(OUTER_TAG, "tag"), OUTER: _http_error(OUTER, 404, "Not Found")},
            vrc.TagResolutionError,
            "tag-missing",
        )

    def test_invalid_inputs_and_missing_credential_make_no_request(self) -> None:
        router = Router(_passing())
        with patch.object(vrc, "_OPENER", router):
            for tag, repository, required in (
                ("1.2.3", REPOSITORY, REQUIRED),
                (TAG, "octo-org", REQUIRED),
                (TAG, REPOSITORY, ["a", "a"]),
                (TAG, REPOSITORY, []),
            ):
                with (
                    self.subTest(tag=tag, repository=repository, required=required),
                    self.assertRaises(vrc.ReleaseCheckError) as caught,
                ):
                    vrc.verify(tag=tag, repository=repository, required=required)
                self.assertEqual(caught.exception.code, "invalid-input")
                self.assertIsNone(caught.exception.proof)
            with patch.dict(os.environ):
                os.environ.pop("GH_TOKEN", None)
                with self.assertRaises(vrc.ReleaseCheckError) as caught:
                    vrc.verify(tag=TAG, repository=REPOSITORY, required=REQUIRED)
        self.assertEqual(caught.exception.code, "credential-missing")
        self.assertEqual(router.requests, [])

    def test_cli_writes_private_evidence_and_the_step_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "work" / "proof.json"
            self.assertEqual(self._main(Path(tmp), _passing(), "--out", str(evidence), "--source-sha", SHA), 0)
            self._assert_private_evidence(evidence)
            proof = json.loads(evidence.read_text(encoding="utf-8"))
            with self.assertRaises(FileExistsError), redirect_stderr(io.StringIO()):
                self._main(Path(tmp), _passing(), "--out", str(evidence))
        self.assertIs(proof["verified"], True)
        self.assertEqual(proof["sha"], SHA)
        self.assertEqual(len(proof["checkRuns"]), len(REQUIRED))
        self.assertEqual(self.step_output, f"verified_sha={SHA}\n")

    def test_cli_refuses_a_tag_that_moved_off_the_release_commit_before_listing_checks(self) -> None:
        # main-proof passes the release event's GITHUB_SHA, so a re-pointed tag is never proven.
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "proof.json"
            code = self._main(Path(tmp), _passing(), "--source-sha", OTHER_SHA, "--out", str(evidence))
            proof = json.loads(evidence.read_text(encoding="utf-8"))
        self.assertEqual(code, 1)
        self.assertEqual((proof["verified"], proof["sha"], proof["checkRuns"]), (False, SHA, []))
        self.assertEqual(proof["error"]["code"], "source-mismatch")
        self.assertEqual(self.step_output, "")

    def test_cli_takes_repeated_required_options_so_a_name_may_contain_a_comma(self) -> None:
        comma_name = "build (linux, macos)"
        routes = {REF: _ref(), FIRST_PAGE: _page(_run(REQUIRED[0], 1), _run(comma_name, 2))}
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            evidence, lone = directory / "repeated.json", directory / "lone.json"
            # Repeated options each name one check as written.
            self.assertEqual(
                self._main(directory, routes, "--out", str(evidence), required=[REQUIRED[0], comma_name]), 0
            )
            self.assertEqual(json.loads(evidence.read_text(encoding="utf-8"))["required"], [REQUIRED[0], comma_name])
            self.assertEqual(self.step_output, f"verified_sha={SHA}\n")
            # A lone value keeps the comma-separated form, so it cannot carry that name.
            self.assertEqual(
                self._main(directory, routes, "--out", str(lone), required=[f"{REQUIRED[0]},{comma_name}"]), 1
            )
            self.assertEqual(json.loads(lone.read_text(encoding="utf-8"))["error"]["code"], "missing-check")

    def test_cli_refusal_writes_unverified_evidence_and_no_step_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "proof.json"
            failing = _passing(_run(REQUIRED[0], 1, conclusion="failure"))
            self.assertEqual(self._main(Path(tmp), failing, "--out", str(evidence)), 1)
            self._assert_private_evidence(evidence)
            proof = json.loads(evidence.read_text(encoding="utf-8"))
            # A lone empty value is an empty list: refused before any request, so no evidence is written.
            self.assertEqual(self._main(Path(tmp), failing, "--out", str(Path(tmp) / "never.json"), required=[""]), 1)
            self.assertFalse((Path(tmp) / "never.json").exists())
        self.assertIs(proof["verified"], False)
        self.assertEqual((proof["error"]["code"], proof["sha"]), ("failed-check", SHA))
        self.assertTrue(proof["error"]["nextAction"])
        self.assertEqual(self.step_output, "")

    def test_cli_untrusted_app_refusal_writes_evidence_and_no_step_output(self) -> None:
        routes = _passing(_run(REQUIRED[0], 1, app=OTHER_APP))
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "proof.json"
            self.assertEqual(self._main(Path(tmp), routes, "--out", str(evidence)), 1)
            proof = json.loads(evidence.read_text(encoding="utf-8"))
        self.assertEqual((proof["verified"], proof["error"]["code"]), (False, "untrusted-check-app"))
        self.assertIn("do not publish", proof["error"]["nextAction"])
        self.assertEqual(
            [run["app"] for run in proof["checkRuns"]], [OTHER_APP, *[GITHUB_ACTIONS] * (len(REQUIRED) - 1)]
        )
        self.assertEqual(self.step_output, "")

    def test_cli_recheck_without_evidence_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.assertEqual(self._main(directory, _passing(), "--source-sha", SHA), 0)
            self.assertEqual(sorted(path.name for path in directory.iterdir()), ["github-output"])


if __name__ == "__main__":
    unittest.main()
