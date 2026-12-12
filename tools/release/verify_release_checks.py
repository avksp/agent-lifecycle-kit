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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib forwards every header, the credential included, to whatever a redirect points at."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _get(path: str) -> tuple[Any, str | None]:
    """One authenticated GET below the fixed API base; returns the parsed JSON body and the ``Link`` header."""
    request = urllib.request.Request(
        API + path, headers={**_HEADERS, "Authorization": "Bearer " + os.environ["GH_TOKEN"]}
    )
    try:
        with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
            raw, link = response.read(MAX_RESPONSE_BYTES + 1), response.headers.get("Link")
    except urllib.error.HTTPError as exc:
        raise ProviderUnavailable(f"http-{exc.code}", f"GitHub answered {exc.code}: {path}", status=exc.code) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise ProviderUnavailable("transport", f"GitHub request for {path} failed: {type(exc).__name__}") from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ProviderUnavailable("oversized", f"GitHub response for {path} exceeds {MAX_RESPONSE_BYTES} bytes")
    try:
        return json.loads(raw.decode("utf-8")), link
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


def verify(*, tag: str, repository: str, required: list[str], source_sha: str | None = None) -> dict[str, Any]:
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
    try:
        proof["sha"] = _resolve_tag(repository, tag)
        if source_sha is not None and source_sha != proof["sha"]:
            raise TagResolutionError("source-mismatch", f"{tag} now resolves to {proof['sha']}, not {source_sha}")
        proof["checkRuns"] = _check_runs(repository, proof["sha"])
        _require(proof["checkRuns"], required, proof["sha"])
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
    parser.add_argument("--out", type=Path, help="write the proof here (mode 0600)")
    args = parser.parse_args()
    # A lone value keeps the comma-separated form; repeated options each name one check as written.
    names = args.required[0].split(",") if len(args.required) == 1 else args.required
    required = [name.strip() for name in names if name.strip()]
    try:
        proof = verify(tag=args.tag, repository=args.repository, required=required, source_sha=args.source_sha)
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
