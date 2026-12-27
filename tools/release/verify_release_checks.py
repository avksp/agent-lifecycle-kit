"""Verify that every required GitHub check run succeeded on the commit a release tag resolves to."""

from __future__ import annotations

import argparse
import functools
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = "alk-release-checks-proof.v1"
API = "https://api.github.com"
TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_TAG_HOPS = 3
MAX_PAGES = 10
PER_PAGE = 100
TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
LINK_VALUE_RE = re.compile(r"<([^<>\s]+)>(.*)")
# A continuation page is followed only when its query is exactly the all-attempts listing: these three parameters,
# ``filter=all`` and ``per_page`` at their fixed values, ``page`` a positive integer without sign, padding or zero.
LISTING_PARAMETERS = frozenset({"filter", "per_page", "page"})
PAGE_RE = re.compile(r"[1-9][0-9]*")
# GitHub writes the path of a continuation with the repository's number in place of owner/name: the number is
# positive and unpadded, as GitHub writes it, and the commit is the one whose runs are listed.
NUMERIC_PATH_RE = re.compile(r"/repositories/([1-9][0-9]*)/commits/([0-9a-f]{40})/check-runs")
CHECK_RUN_FIELDS = ("id", "name", "status", "conclusion", "head_sha", "started_at", "completed_at", "html_url", "app")
MATRIX_PATH = ".github/workflows/matrix.yml"
# The Actions API may append @ref to a workflow path. A ref may be short or fully qualified.
INVALID_REF_RE = re.compile(r"\A[/-]|/\Z|\.\Z|(?:\A|/)\.|\.lock(?:/|\Z)|\.\.|//|@\{|\A@\Z|[~^:?*\[\\\x00-\x20\x7f]")
MATRIX_EVENTS = ("schedule", "workflow_dispatch")
MATRIX_RUN_ORDER = ("run_number", "run_attempt")
MATRIX_RUN_FIELDS = ("id", *MATRIX_RUN_ORDER, "workflow_id", "path", "head_sha", "event", "status", "conclusion")
MATRIX_PENDING_STATUSES = ("queued", "in_progress", "waiting", "pending", "requested")
MATRIX_CONCLUSIONS = ("action_required", "cancelled", "failure", "neutral", "skipped", "stale", "success", "timed_out")
MATRIX_LINK_RE = re.compile(
    r'<([^<>\s]+)> *; *rel *= *(?P<quote>"?)(?P<rel>first|prev|next|last)(?P=quote)', re.IGNORECASE | re.ASCII
)
# GitHub caps filtered Actions listings at 1,000 results.
MATRIX_SEARCH_CAP = 1_000
# Branch protection identifies a required check by (app id, context): the release checks are GitHub Actions
# jobs, so a run of the same name from any other app is not the check that protects the branch.
GITHUB_ACTIONS_APP_ID = 15368
GITHUB_ACTIONS_APP_SLUG = "github-actions"
_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


class ReleaseCheckError(ValueError):
    """A release check refusal: ``code`` names the cause and ``next_action`` the operator's next step."""

    default_action = "re-run the publish workflow; if GitHub keeps answering this way, investigate before publishing"
    proof: dict[str, Any] | None = None

    def __init__(self, code: str, message: str, next_action: str | None = None, status: int | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.next_action = next_action or self.default_action
        self.status = status


class ProviderUnavailable(ReleaseCheckError):
    """GitHub did not answer with a bounded, well-formed response."""


class TagResolutionError(ReleaseCheckError):
    """The tag does not resolve to the expected commit."""

    default_action = "confirm the release tag names the intended main commit and has not moved"


class CheckRunError(ReleaseCheckError):
    """A required check run is missing, stale, pending, or did not succeed."""

    default_action = "wait for or re-run the required checks on this commit before publishing again"


class MatrixRunError(ReleaseCheckError):
    """The candidate lacks successful prepublication matrix evidence."""

    default_action = "complete a successful scheduled or manually dispatched matrix.yml run on this exact commit"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib forwards every header, the credential included, to whatever a redirect points at."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _unique_json_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("duplicate JSON object member")
    return members


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"{value} is outside the JSON number grammar")


def _get(path: str, *, strict_listing: bool = False) -> tuple[Any, str | None]:
    """One authenticated GET below the fixed API base; returns the parsed JSON body and the ``Link`` header."""
    request = urllib.request.Request(
        API + path, headers={**_HEADERS, "Authorization": "Bearer " + os.environ["GH_TOKEN"]}
    )
    content_lengths: list[str] = []
    try:
        with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
            link = response.headers.get("Link")
            if strict_listing:
                if response.status != 200 or "Content-Range" in response.headers:
                    raise ProviderUnavailable(
                        "incomplete-matrix-response", f"GitHub did not return a full matrix page: {path}"
                    )
                links = response.headers.get_all("Link")
                link = ", ".join(links) if links is not None else None
                content_lengths = response.headers.get_all("Content-Length", [])
                transfer_codings = response.headers.get_all("Transfer-Encoding", [])
                if transfer_codings and (
                    content_lengths
                    or len(transfer_codings) != 1
                    or not transfer_codings[0].isascii()
                    or transfer_codings[0].lower() != "chunked"
                ):
                    raise ProviderUnavailable(
                        "incomplete-matrix-response", f"GitHub returned invalid transfer framing: {path}"
                    )
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        # Preserve the original HTTP refusal even if closing the response fails.
        with suppress(OSError, http.client.HTTPException):
            exc.close()
        raise ProviderUnavailable(f"http-{exc.code}", f"GitHub answered {exc.code}: {path}", status=exc.code) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise ProviderUnavailable("transport", f"GitHub request for {path} failed: {type(exc).__name__}") from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ProviderUnavailable("oversized", f"GitHub response for {path} exceeds {MAX_RESPONSE_BYTES} bytes")
    if content_lengths and content_lengths != [str(len(raw))]:
        raise ProviderUnavailable("incomplete-matrix-response", f"GitHub matrix page length does not match: {path}")
    try:
        decoded = raw.decode("utf-8")
        if strict_listing:
            return json.loads(
                decoded, object_pairs_hook=_unique_json_members, parse_constant=_reject_json_constant
            ), link
        return json.loads(decoded), link
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ProviderUnavailable("non-json", f"GitHub response for {path} is not JSON") from exc


def _fields(value: Any, label: str, *names: str) -> dict[str, Any]:
    if not isinstance(value, dict) or any(name not in value for name in names):
        raise ProviderUnavailable("malformed", f"GitHub {label} lacks {', '.join(names)}")
    return value


def _is_sha(value: Any) -> bool:
    return isinstance(value, str) and SHA_RE.fullmatch(value) is not None


def _is_app(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and type(value.get("id")) is int
        and value["id"] > 0
        and isinstance(value.get("slug"), str)
        and bool(value["slug"])
    )


def _resolve_tag(repository: str, tag: str) -> str:
    """Resolve ``refs/tags/<tag>`` to its commit, dereferencing annotated tags for at most MAX_TAG_HOPS."""
    try:
        ref = _fields(_get(f"/repos/{repository}/git/ref/tags/{tag}")[0], "tag ref", "ref", "object")
        if ref["ref"] != f"refs/tags/{tag}":
            raise TagResolutionError("tag-ref-mismatch", f"GitHub returned {ref['ref']!r} for {tag}")
        target = _fields(ref["object"], "tag ref object", "sha", "type")
        hops = 0
        while target["type"] != "commit":
            if hops >= MAX_TAG_HOPS:
                raise TagResolutionError("tag-chain-too-deep", f"{tag} dereferences more than {MAX_TAG_HOPS} tags")
            if not _is_sha(target["sha"]):
                raise TagResolutionError("tag-sha-invalid", f"{tag} chains a malformed object SHA")
            hops += 1
            tag_object = _fields(_get(f"/repos/{repository}/git/tags/{target['sha']}")[0], "tag object", "object")
            target = _fields(tag_object["object"], "tag object target", "sha", "type")
    except ProviderUnavailable as exc:
        if exc.status != 404:
            raise
        raise TagResolutionError("tag-missing", f"GitHub has no tag {tag} in {repository}") from exc
    if not _is_sha(target["sha"]):
        raise TagResolutionError("tag-sha-invalid", f"{tag} resolves to a malformed commit SHA")
    return target["sha"]


def _split_outside(text: str, separator: str) -> list[str]:
    """Split ``text`` on ``separator`` wherever it lies outside ``<>`` or a quoted string, as RFC 8288 requires."""
    parts, start, angle, quoted, escaped = [], 0, False, False, False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
        elif quoted:
            escaped, quoted = char == "\\", char != '"'
        elif char == '"':
            quoted = True
        elif char == "<":
            angle = True
        elif char == ">":
            angle = False
        elif char == separator and not angle:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def _next_targets(link: str | None) -> list[str]:
    """Return every ``rel=next`` target in a Link header, whatever the parameter order, quoting or letter case."""
    targets = []
    for value in _split_outside(link or "", ","):
        match = LINK_VALUE_RE.fullmatch(value.strip())
        if match is None:
            continue
        for parameter in _split_outside(match[2], ";"):
            name, _, content = parameter.strip().partition("=")
            content = content.strip()
            if len(content) > 1 and content.startswith('"') and content.endswith('"'):
                content = content[1:-1]
            if name.strip().lower() == "rel" and "next" in content.lower().split():
                targets.append(match[1])
    return targets


def _next_path(link: str | None, base: str, sha: str, repository_number: Callable[[], str]) -> str | None:
    """Return the single ``rel=next`` page, refusing any link that leaves the fixed API host, the listing path or the
    all-attempts listing: a continuation must carry exactly ``filter=all``, ``per_page`` and a positive ``page``, so
    no page can quietly narrow the listing (``filter=latest``, ``check_name``, ...) and hide attempts. Order and
    encoding of the parameters do not matter; the page asked for is rebuilt in the canonical form.

    The path of a continuation is ``base``, which needs nothing else, or the same listing with the repository's
    number in place of owner/name, which GitHub writes too. The latter is the listing only when it names this commit
    and the number GitHub assigns to the repository, which ``repository_number()`` asks GitHub for. That request is
    made last, and only for a path of exactly that shape: any other path is refused on sight, so a continuation on
    ``base`` never depends on it. Either way the page is asked for on ``base``: the numeric path is compared, never
    requested."""
    targets = _next_targets(link)
    if not targets:
        return None
    url = urllib.parse.urlsplit(targets[0])
    if len(targets) > 1 or url.scheme != "https" or url.netloc != "api.github.com":
        raise ProviderUnavailable("unexpected-next-page", "pagination Link header leaves the check run listing")
    # keep_blank_values: a narrowing parameter with an empty value still is a parameter GitHub may act on.
    query = urllib.parse.parse_qsl(url.query, keep_blank_values=True)
    parameters = dict(query)
    page = parameters.get("page", "")
    if (
        len(query) != len(LISTING_PARAMETERS)
        or set(parameters) != LISTING_PARAMETERS
        or parameters["filter"] != "all"
        or parameters["per_page"] != str(PER_PAGE)
        or PAGE_RE.fullmatch(page) is None
    ):
        raise ProviderUnavailable(
            "unexpected-next-page", f"pagination Link header does not continue the all-attempts listing: {url.query!r}"
        )
    if url.path != base:
        numeric = NUMERIC_PATH_RE.fullmatch(url.path)
        # or short-circuits: the number is asked for only once the shape and the commit have matched.
        if numeric is None or numeric[2] != sha or numeric[1] != repository_number():
            raise ProviderUnavailable("unexpected-next-page", "pagination Link header leaves the check run listing")
    return f"{base}?per_page={PER_PAGE}&filter=all&page={page}"


def _check_run(row: Any, sha: str) -> dict[str, Any]:
    """Project one provider row onto the evidence fields, refusing a run that targets another commit."""
    row = _fields(row, "check run", *CHECK_RUN_FIELDS)
    identifier, name = row["id"], row["name"]
    if row["head_sha"] != sha:
        raise CheckRunError("stale-check-run", f"check run {identifier!r} targets {row['head_sha']!r}, not {sha}")
    valid = type(identifier) is int and identifier > 0 and isinstance(name, str) and isinstance(row["status"], str)
    if not valid:
        raise ProviderUnavailable("malformed", f"check run {identifier!r} on {sha} is malformed")
    if not _is_app(row["app"]):
        raise ProviderUnavailable("malformed", f"check run {identifier!r} on {sha} lacks a well-formed app")
    # The proof keeps the pair branch protection matches on, nothing else about the app.
    return {
        **{field: row[field] for field in CHECK_RUN_FIELDS},
        "app": {"id": row["app"]["id"], "slug": row["app"]["slug"]},
    }


def _repository_id(repository: str) -> int:
    """Return the number GitHub assigns to ``repository``, which is how the path of a continuation names it."""
    identifier = _fields(_get(f"/repos/{repository}")[0], "repository", "id")["id"]
    if type(identifier) is not int or identifier <= 0:
        raise ProviderUnavailable("malformed", f"GitHub repository {repository} has a malformed id")
    return identifier


def _check_runs(repository: str, sha: str) -> list[dict[str, Any]]:
    """List every check run on ``sha``: ``filter=all`` keeps every attempt, the older ones the default ``latest`` hides."""
    base = f"/repos/{repository}/commits/{sha}/check-runs"

    # A continuation may name the repository by number: the number is asked for once, and only for such a link.
    @functools.cache
    def repository_number() -> str:
        return str(_repository_id(repository))

    path, total = f"{base}?per_page={PER_PAGE}&filter=all", None
    runs: dict[int, dict[str, Any]] = {}
    for _ in range(MAX_PAGES):
        payload, link = _get(path)
        payload = _fields(payload, "check run page", "total_count", "check_runs")
        rows, count = payload["check_runs"], payload["total_count"]
        if not isinstance(rows, list) or len(rows) > PER_PAGE or type(count) is not int or count < 0:
            raise ProviderUnavailable("malformed", "check run listing is malformed")
        if total is not None and total != count:
            raise ProviderUnavailable("malformed", "check run total changed while paging")
        total = count
        for row in rows:
            run = _check_run(row, sha)
            # A run repeated across pages is one run; a second, different row for its id is a lying listing.
            if runs.setdefault(run["id"], run) != run:
                raise ProviderUnavailable("malformed", f"check run {run['id']} changed between pages")
        following = _next_path(link, base, sha, repository_number)
        if following is None:
            break
        path = following
    else:
        raise ProviderUnavailable("too-many-pages", f"check runs for {sha} exceed {MAX_PAGES} pages")
    if total is None or len(runs) != total:
        raise ProviderUnavailable("inconsistent-listing", f"listed {len(runs)} unique of {total} check runs for {sha}")
    return list(runs.values())


def _is_github_actions(app: dict[str, Any]) -> bool:
    return app["id"] == GITHUB_ACTIONS_APP_ID and app["slug"] == GITHUB_ACTIONS_APP_SLUG


def _require(runs: list[dict[str, Any]], required: list[str], sha: str) -> None:
    """Judge every required check by its latest GitHub Actions attempt; another app carrying the name is refused."""
    for name in required:
        attempts = [run for run in runs if run["name"] == name]
        foreign = [run for run in attempts if not _is_github_actions(run["app"])]
        if foreign:
            newest = max(foreign, key=lambda run: run["id"])
            app = newest["app"]
            raise CheckRunError(
                "untrusted-check-app",
                f"{name} has a check run from app {app['slug']!r} (id {app['id']}) on {sha}, not "
                f"{GITHUB_ACTIONS_APP_SLUG!r} (id {GITHUB_ACTIONS_APP_ID})",
                next_action=(
                    "do not publish: find out which app created this check run and why; required checks count "
                    f"only from {GITHUB_ACTIONS_APP_SLUG} (app id {GITHUB_ACTIONS_APP_ID})"
                ),
            )
        trusted = [run for run in attempts if _is_github_actions(run["app"])]
        if not trusted:
            raise CheckRunError("missing-check", f"{name} has no check run on {sha}")
        # Re-runs repeat a name: the greatest id is the latest attempt and the only one that decides.
        latest = max(trusted, key=lambda run: run["id"])
        if latest["status"] != "completed":
            raise CheckRunError("pending-check", f"{name} is {latest['status']} on {sha}")
        if latest["conclusion"] != "success":
            raise CheckRunError("failed-check", f"{name} concluded {latest['conclusion']} on {sha}")


def _matrix_run(row: Any, repository: str, sha: str, event: str) -> dict[str, Any]:
    run = _fields(row, "matrix workflow run", *MATRIX_RUN_FIELDS, "repository", "head_repository")
    path, separator, ref = run["path"].partition("@") if isinstance(run["path"], str) else ("", "", "")
    if (
        run["head_sha"] != sha
        or run["event"] != event
        or path != MATRIX_PATH
        or (separator and (not ref or INVALID_REF_RE.search(ref)))
    ):
        raise ProviderUnavailable("matrix-run-mismatch", f"GitHub returned a run outside matrix.yml/{event} on {sha}")
    if any(type(run[field]) is not int or run[field] <= 0 for field in ("id", "workflow_id", *MATRIX_RUN_ORDER)):
        raise ProviderUnavailable(
            "malformed", "GitHub matrix run has an invalid id, workflow id, run number or attempt"
        )
    repo = _fields(run["repository"], "matrix run repository", "id", "full_name")
    head_repo = _fields(run["head_repository"], "matrix run head repository", "id", "full_name")
    for identity in (repo, head_repo):
        if (
            type(identity["id"]) is not int
            or identity["id"] <= 0
            or not isinstance(identity["full_name"], str)
            or REPOSITORY_RE.fullmatch(identity["full_name"]) is None
            or identity["full_name"].lower() != repository.lower()
            or identity["id"] != repo["id"]
        ):
            raise ProviderUnavailable("matrix-run-mismatch", f"GitHub returned a matrix run outside {repository}")
    status, conclusion = run["status"], run["conclusion"]
    if status == "completed":
        valid = conclusion in MATRIX_CONCLUSIONS
    else:
        valid = status in MATRIX_PENDING_STATUSES and conclusion is None
    if not valid:
        raise ProviderUnavailable("malformed", "GitHub matrix run has an invalid status or conclusion")
    return {**{field: run[field] for field in MATRIX_RUN_FIELDS}, "repository_id": repo["id"]}


def _matrix_page_links(link: str | None) -> dict[str, str]:
    """Parse GitHub's pagination relations, including every Link field merged by _get."""
    links: dict[str, str] = {}
    if link is None:
        return links
    if any(not 0x20 <= ord(character) <= 0x7E for character in link):
        raise ProviderUnavailable("inconsistent-matrix-listing", "GitHub matrix run Link header is malformed")
    for value in _split_outside(link, ","):
        match = MATRIX_LINK_RE.fullmatch(value.strip(" "))
        if match is None or match["rel"].lower() in links:
            raise ProviderUnavailable("inconsistent-matrix-listing", "GitHub matrix run Link header is malformed")
        links[match["rel"].lower()] = match[1]
    return links


def _matrix_page_link_matches(
    target: str, base: str, repository_id: int, parameters: dict[str, str], page: int
) -> bool:
    # urlsplit silently removes some raw controls before parsing.
    if any(not 0x21 <= ord(character) <= 0x7E for character in target):
        return False
    try:
        url = urllib.parse.urlsplit(target)
    except ValueError:
        return False
    numeric = f"/repositories/{repository_id}/actions/workflows/matrix.yml/runs"
    expected = {**parameters, "page": str(page)}
    return (
        url.scheme == "https"
        and url.netloc == "api.github.com"
        and not url.fragment
        and url.path in (base, numeric)
        and sorted(urllib.parse.parse_qsl(url.query, keep_blank_values=True)) == sorted(expected.items())
    )


def _matrix_event_runs(repository: str, sha: str, event: str) -> list[dict[str, Any]]:
    base = f"/repos/{repository}/actions/workflows/matrix.yml/runs"
    parameters = {"head_sha": sha, "event": event, "per_page": str(PER_PAGE)}
    query = urllib.parse.urlencode(parameters)
    total = None
    runs = []
    for page in range(1, MAX_PAGES + 1):
        # Construct consecutive requests from the original filters. Link URLs never become request targets.
        payload, link = _get(f"{base}?{query}&page={page}", strict_listing=True)
        payload = _fields(payload, "matrix run page", "total_count", "workflow_runs")
        count, rows = payload["total_count"], payload["workflow_runs"]
        if type(count) is not int or count < 0 or not isinstance(rows, list):
            raise ProviderUnavailable("malformed", "GitHub matrix run listing is malformed")
        if count >= MATRIX_SEARCH_CAP or count > MAX_PAGES * PER_PAGE:
            raise ProviderUnavailable(
                "too-many-matrix-runs", f"matrix.yml/{event} listing on {sha} exceeds the search bound"
            )
        if total is not None and total != count:
            raise ProviderUnavailable("inconsistent-matrix-listing", "GitHub matrix run total changed while paging")
        total = count
        remaining = count - len(runs)
        has_more = remaining > PER_PAGE
        links = _matrix_page_links(link)
        if len(rows) != min(remaining, PER_PAGE) or ("next" in links) != has_more:
            raise ProviderUnavailable("inconsistent-matrix-listing", "GitHub matrix run pagination is inconsistent")
        runs.extend(_matrix_run(row, repository, sha, event) for row in rows)
        last_page = (count + PER_PAGE - 1) // PER_PAGE
        relation_pages = {"first": 1, "prev": page - 1, "next": page + 1, "last": last_page}
        for relation, target in links.items():
            linked_page = relation_pages[relation]
            if not 1 <= linked_page <= last_page or not _matrix_page_link_matches(
                target, base, runs[0]["repository_id"], parameters, linked_page
            ):
                raise ProviderUnavailable(
                    "inconsistent-matrix-listing", "GitHub matrix run pagination changes the listing"
                )
        if not has_more:
            return runs
    raise ProviderUnavailable("too-many-matrix-runs", f"matrix.yml/{event} listing on {sha} exceeds the page bound")


def _latest_matrix_run(repository: str, sha: str) -> dict[str, Any]:
    runs = [run for event in MATRIX_EVENTS for run in _matrix_event_runs(repository, sha, event)]
    if not runs:
        raise MatrixRunError("missing-matrix-run", f"matrix.yml has no scheduled or manually dispatched run on {sha}")
    if len({(run["repository_id"], run["workflow_id"]) for run in runs}) != 1:
        raise ProviderUnavailable(
            "inconsistent-matrix-listing", "GitHub matrix run listing changes repository or workflow"
        )
    # GitHub lists one current attempt per run. A repeated id or run number makes the listing ambiguous.
    for field in ("id", "run_number"):
        if len({run[field] for run in runs}) != len(runs):
            raise ProviderUnavailable("inconsistent-matrix-listing", f"GitHub matrix run listing repeats {field}")
    return max(runs, key=lambda run: (run["run_number"], run["run_attempt"]))


def verify(
    *, tag: str, repository: str, required: list[str], source_sha: str | None = None, require_matrix: bool = False
) -> dict[str, Any]:
    """Return the release checks proof for ``tag`` or raise a typed error that carries the unverified proof."""
    if (
        not TAG_RE.fullmatch(tag)
        or not REPOSITORY_RE.fullmatch(repository)
        or not required
        or len(set(required)) != len(required)
    ):
        raise ReleaseCheckError("invalid-input", "expected a semver tag, owner/name, and distinct required check names")
    if not os.environ.get("GH_TOKEN", "").strip():
        raise ReleaseCheckError(
            "credential-missing", "GH_TOKEN is empty", "provide the workflow github.token as GH_TOKEN"
        )
    proof: dict[str, Any] = {
        "schemaVersion": SCHEMA,
        "tag": tag,
        "repository": repository,
        "required": required,
        "sha": None,
        "checkRuns": [],
        "generatedAt": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if require_matrix:
        proof["matrixRun"] = None
    try:
        proof["sha"] = _resolve_tag(repository, tag)
        if source_sha is not None and source_sha != proof["sha"]:
            raise TagResolutionError("source-mismatch", f"{tag} now resolves to {proof['sha']}, not {source_sha}")
        proof["checkRuns"] = _check_runs(repository, proof["sha"])
        _require(proof["checkRuns"], required, proof["sha"])
        if require_matrix:
            run = _latest_matrix_run(repository, proof["sha"])
            proof["matrixRun"] = run
            description = f"matrix.yml run {run['id']} attempt {run['run_attempt']} on {proof['sha']}"
            if run["status"] != "completed":
                raise MatrixRunError("pending-matrix-run", f"{description} is {run['status']}")
            if run["conclusion"] != "success":
                raise MatrixRunError("failed-matrix-run", f"{description} concluded {run['conclusion']}")
    except ReleaseCheckError as exc:
        error = {"code": exc.code, "message": str(exc), "nextAction": exc.next_action}
        exc.proof = {**proof, "verified": False, "error": error}
        raise
    return {**proof, "verified": True}


def _write(path: Path, body: dict[str, Any]) -> None:
    """Create the proof exclusively with a private ACL on Windows or mode 0600 on POSIX."""
    raw = (json.dumps(body, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if os.name == "nt":
        src = str(Path(__file__).resolve().parents[2] / "src")
        if src not in sys.path:
            sys.path.insert(0, src)
        from agent_lifecycle.contracts.authority_io import create_authority_bytes

        create_authority_bytes(path, raw, private=True)
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(raw)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--repository", required=True, help="owner/name")
    parser.add_argument(
        "--required",
        action="append",
        required=True,
        metavar="NAME",
        help="check run name that must have succeeded; repeat the option per name (names may then contain commas), "
        "or pass one comma-separated list",
    )
    parser.add_argument("--source-sha", help="refuse unless the tag resolves to this commit")
    parser.add_argument(
        "--require-matrix", action="store_true", help="require the latest scheduled or manual matrix.yml run to succeed"
    )
    parser.add_argument("--out", type=Path, help="write the proof here (mode 0600)")
    args = parser.parse_args()
    # A lone value keeps the comma-separated form; repeated options each name one check as written.
    names = args.required[0].split(",") if len(args.required) == 1 else args.required
    required = [name.strip() for name in names if name.strip()]
    try:
        proof = verify(
            tag=args.tag,
            repository=args.repository,
            required=required,
            source_sha=args.source_sha,
            require_matrix=args.require_matrix,
        )
    except ReleaseCheckError as exc:
        if args.out is not None and exc.proof is not None:
            _write(args.out, exc.proof)
        print(f"release checks refused: {exc}; next action: {exc.next_action}", file=sys.stderr)
        return 1
    if args.out is not None:
        _write(args.out, proof)
    if "GITHUB_OUTPUT" in os.environ:
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
            stream.write(f"verified_sha={proof['sha']}\n")
    print(f"verified {proof['tag']} at {proof['sha']}: {', '.join(required)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
