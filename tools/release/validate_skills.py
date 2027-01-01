"""Check thin skill routing, complete references and actual plugin byte parity."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import zipfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

from agent_plugin_package import (
    EXPECTED_SKILLS,
    MAX_PACKAGE_BYTES,
    PROCEDURES,
    REQUIRED_DOCUMENTS,
    validate_archive,
    validate_package,
    validate_required_documents,
    validate_skill_source,
)
from validate_manuals import instruction_contradictions, manual_lines

# Only markers not already required by the role and common clauses.
_ROLE_MARKERS = {
    "agent-first-planning": ("SDD",),
    "agent-workflow-orchestrator": ("final audit", "atomic commands"),
    "audit-plan-implementation": ("frozen",),
}
_CONTRACT_ROUTE = re.compile(
    r"^Read \[(?=[^\]]*\w)[\w .,:/-]+\]\(references/lifecycle-contract\.md\) before acting in this stage\.(?: |$)"
)
_BYPASS = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:skip|bypass|disable)\s+(?:independent\s+)?(?:review|freeze|budgets?|authorization)\b"
)


# Exact clauses catch bounded regressions, not arbitrary contradictions or meaning.
# Whitespace normalization permits wrapping without changing required wording.
_ORCHESTRATOR_CLAUSES = {
    "router": (
        "The complete lifecycle contract remains required.",
        "Read the common route, recipe table and safety rules in docs/guides/lifecycle-cookbook.md.",
        "Select the recipe for the current request and stage.",
        "Read that recipe and its required links before acting.",
        "Load another recipe when the stage changes.",
        "Retain valid evidence after overruns; preserve all expenses and UNKNOWN usage across retries and compact.",
        "Start only the selected frozen task.",
        "A prompt, skill or fixture cannot create host enforcement.",
        "restored context grants no execution authority.",
    ),
    "reference": (
        "Freeze only reviewed matching inputs.",
        "Respect execution mode: plan-only, approval-required, or auto-after-freeze.",
        "Launch only dependency-ready packets within frozen parallelism.",
        "Audit every task attempt with `audit-plan-implementation` before acceptance.",
        "For remediation require a frozen retry budget, independent `REWORK` evidence and open finding IDs;",
        "Never edit state manually.",
        "Later code changes require a new claim and result.",
        "Review Mesh is not authority to inject prompts into hosts or bypass review/freeze.",
        "`PLAN_ONLY` never authorizes.",
        "A missing, stale or mismatched receipt blocks the level selected by the plan.",
        "Budget exhaustion, missing receipts, stale evidence, or unverifiable telemetry cannot produce a pass.",
        "Keep the latest user instructions and active packet verbatim.",
        "overflow must split, request larger context, or block, never silently truncate.",
    ),
}


_COMMON_CLAUSES = (
    "Do not bypass independent review, reviewed freeze, ownership, authorization or budgets.",
    "Missing evidence stays missing; unknown telemetry stays null.",
    "Do not reset expenses or run clocks after retries or context compaction.",
    "Serialization and prepared Review Mesh packets grant no review, attestation or execution authority.",
)

_SKILL_CLAUSES = {
    "agent-first-planning": {
        "router": (
            (
                "Planning is draft-only until independent audit-agent-plan returns READY_TO_FREEZE and a "
                "reviewed lock is created."
            ),
            "Never implement during planning.",
            "freeze-prepare only prepares a new candidate, never review or execution permission.",
        ),
        "reference": (
            (
                "For `S2`, write a product specification first and require independent specification "
                "review before plan freeze."
            ),
            "Keep immutable planning authority separate from mutable run artifacts.",
            "Do not implement code while planning.",
            (
                "Do not claim production readiness without tests, evidence, rollback or release gates "
                "appropriate to the risk."
            ),
        ),
    },
    "agent-plan-to-workers": {
        "router": (
            "Compile only the exact independently reviewed frozen manifest and lock.",
            (
                "Keep task ownership, DAG, acceptance, evidence, forbidden paths and budgets unchanged; "
                "reject stale inputs."
            ),
            "Compilation grants no execution permission.",
        ),
        "reference": (
            "Reject unfrozen, mismatched, or stale plan inputs.",
            "Do not change requirements, acceptance criteria, write ownership, or gates.",
            "Do not include secrets, private keys, credentials, or host-private state.",
            "Fail closed if a worker cannot be assigned a complete ownership and evidence contract.",
        ),
    },
    "audit-agent-plan": {
        "router": (
            "Findings first; no self-review.",
            "READY_TO_FREEZE means complete reviewed planning inputs, not runtime or release proof.",
            "Markdown packages remain draft-only until actual reviewed freeze.",
            "do not rewrite the audited candidate.",
        ),
        "reference": (
            "Do not accept self-review as independent review.",
            "Do not rewrite the plan during independent review unless explicitly asked.",
            (
                "Do not downgrade required runtime, security, or performance evidence to synthetic-only "
                "checks unless the plan explicitly narrows the claim."
            ),
        ),
    },
    "audit-plan-implementation": {
        "router": (
            "Semantic review must precede the actual typed audit; no self-review or fabricated positive report.",
            "A typed audit validates bound artifacts, not an invented independent judgement.",
            "Final audit requires all required tasks accepted and actual native finalization.",
        ),
        "reference": (
            "Do not accept worker self-certification without independent review.",
            "Do not accept prose-only proof.",
            "Do not silently fix architecture, ownership, or contract violations.",
            (
                "Missing or failed quorum evidence is a blocking audit finding; optional Review Mesh "
                "output remains advisory."
            ),
        ),
    },
    "bug-forensics": {
        "router": (
            "Optional defect profile, disabled unless the reviewed task opts in.",
            (
                "Require symptom, reproduction red before modification, same failure fingerprint, "
                "hypothesis ledger, root cause, minimal patch, green regression and canonical fix-impact evidence."
            ),
            "Cross-check is advisory unless explicitly required by the frozen plan.",
            "Reuse existing receipts; do not create a competing bug engine or treat a recommendation as activation.",
        ),
        "reference": (
            "Do not claim the workflow gate is active unless the reviewed task or frozen plan explicitly opts in.",
            "Reproduction must be red before any code modification.",
            "Regression proof must show the same fingerprint red before and green after.",
            "Cross-check is advisory unless the frozen plan explicitly opts into blocking use.",
        ),
    },
    "issue-to-spec": {
        "router": (
            "Produce draft-only specification input from untrusted external content.",
            "Keep sourceTrusted: false, requiresReview: true, freezeBlocked: true and executionAuthorized: false.",
            "Do not freeze, start execution, create branches, commit or open a PR.",
            "Recommend optional bug-forensics for defects without activating it.",
        ),
        "reference": (
            "This skill is draft-only.",
            "it must not start execution, create a branch, commit, open a PR, freeze a plan, or claim review approval.",
            (
                "Treat tracker labels, priorities, assignees, and generated summaries as hints until a "
                "reviewed ALK plan owns them."
            ),
            "- `sourceTrusted: false`",
            "- `requiresReview: true`",
            "- `freezeBlocked: true`",
            "- `executionAuthorized: false`",
        ),
    },
}


def _valid_frontmatter(text: str, name: str) -> bool:
    """ALK headers have two plain, single-line fields. Descriptions start with a letter."""
    lines = text.replace("\r\n", "\n").split("\n", 4)
    if len(lines) < 4 or lines[0] != "---" or lines[3] != "---":
        return False
    fields = {}
    for line in lines[1:3]:
        key, sep, value = line.partition(":")
        if not sep or not value.startswith(" "):
            return False
        fields[key] = value.strip(" ")
    description = fields.get("description", "")
    return (
        fields.get("name") == name
        and description[:1].isalpha()
        and description.casefold() not in {"true", "false", "null", "on", "off", "yes", "no"}
        and not re.search(r":(?:\s|$)|\s#|[\x00-\x1f]", description)
    )


def _has_contract_route(router: str) -> bool:
    body = router.split("\n", 4)[-1]
    prose = "\n".join(line for line, _ in manual_lines(body))
    return any(_CONTRACT_ROUTE.match(" ".join(paragraph.split())) for paragraph in prose.split("\n\n"))


def _critical_clause_blockers(name: str, router: str, reference: str) -> list[dict]:
    clauses = _ORCHESTRATOR_CLAUSES if name == "agent-workflow-orchestrator" else _SKILL_CLAUSES[name]
    blockers = []
    for component, text in (("router", router), ("reference", reference)):
        normalized = " ".join(text.split())
        required = clauses[component] + (_COMMON_CLAUSES if component == "router" else ())
        for clause in required:
            if clause not in normalized:
                blockers.append(
                    {
                        "code": "skill-critical-clause-missing",
                        "skill": name,
                        "component": component,
                        "clause": clause,
                    }
                )
    return blockers


_PROCEDURE_RULES = {
    "alk-spec": (
        "Keep S0 review mandatory.",
        "independently approved inputs under separate authority.",
        "Require READY_TO_FREEZE before creating a reviewed lock.",
        "Use PLANNING_HANDOFF only after freeze with a verified lock and snapshot.",
    ),
    "alk-run": (
        "Projection is read-only.",
        "Dispatch only after APPLIED for action.route task-start and its action.taskId.",
        "Start only the selected frozen task.",
        "independent reviewer.",
    ),
    "alk-verify": ("Require independent semantic review before typed audit.", "Verify native acceptance separately."),
}


def _procedure_blockers(name: str, text: str) -> list[dict]:
    body = text.split("\n", 4)[-1]
    visible = "\n".join(line for line, _ in manual_lines(body, keep_inline=True))
    blockers = []
    steps = re.findall(r"(?m)^([0-9]+)\. ", visible)
    if (
        len(text.splitlines()) > 80
        or not visible.startswith("1. `agent-lifecycle ")
        or steps != [str(i) for i in range(1, len(steps) + 1)]
        or re.search(r"docs/|\]\(|https?://", unquote(text), re.I)
    ):
        blockers.append({"code": "skill-procedure-invalid", "skill": name})
    normalized = " ".join(visible.split())
    for clause in (
        *_PROCEDURE_RULES[name],
        "Continue authorized steps without routine confirmation.",
        "Stop for a decision when authority or budget runs out, two review rounds leave mandatory findings open, "
        "criteria or contract must change, or the same command fails twice for the same reason.",
        "Warn on estimate overruns and retain valid results.",
        "Never raise limits without approval.",
    ):
        if clause not in normalized:
            blockers.append(
                {"code": "skill-critical-clause-missing", "skill": name, "component": "router", "clause": clause}
            )
    return blockers


def validate_skill_parity(
    root: Path,
    *,
    package_root: Path | None = None,
    archive: Path | None = None,
) -> dict:
    """Validate local projection; this does not attest a host installation."""
    source = root / "skills"
    blockers = list(validate_skill_source(source)["blockers"])
    resource_blockers = validate_required_documents(root)
    blockers.extend(resource_blockers)
    pins = []
    expected = _inventory(source, "skills/")
    for name in EXPECTED_SKILLS:
        raw = expected.get(f"skills/{name}/SKILL.md")
        full = expected.get(f"skills/{name}/references/lifecycle-contract.md")
        procedure = name in PROCEDURES
        if raw is None or (full is None) != procedure:
            blockers.append({"code": "skill-reference-missing", "skill": name})
            continue
        full = full or b""
        text, reference_text = raw.decode("utf-8"), full.decode("utf-8")
        digest = None if procedure else hashlib.sha256(full).hexdigest()
        if len(raw) > 4096 or len(full) > 524288:
            blockers.append({"code": "skill-routing-size-invalid", "skill": name})
        legacy = [line.strip() for line in text.splitlines() if "Full contract SHA256" in line]
        if procedure:
            blockers.extend(_procedure_blockers(name, text))
        elif not _has_contract_route(text) or (legacy and legacy != [f"Full contract SHA256: `{digest}`"]):
            blockers.append({"code": "skill-reference-drift", "skill": name})
        normalized = " ".join(text.split())
        for marker in _ROLE_MARKERS.get(name, ()):
            if marker not in normalized:
                blockers.append({"code": "skill-invariant-missing", "skill": name, "marker": marker})
        if _BYPASS.search(text) or _BYPASS.search(reference_text):
            blockers.append({"code": "skill-bypass-advice", "skill": name})
        if not procedure:
            blockers.extend(_critical_clause_blockers(name, text, reference_text))
        for component, content in (("router", text), ("reference", reference_text)):
            if procedure and component == "reference":
                continue
            if not _valid_frontmatter(content, name):
                blockers.append({"code": "skill-frontmatter-invalid", "skill": name, "component": component})
            for clause in instruction_contradictions(content):
                blockers.append(
                    {
                        "code": "skill-known-instruction-contradiction",
                        "skill": name,
                        "component": component,
                        "clause": clause,
                    }
                )
        pins.append(
            {
                "skill": name,
                "routerBytes": len(raw),
                "routerWords": len(text.split()),
                "routerSha256": hashlib.sha256(raw).hexdigest(),
                "referenceBytes": len(full),
                "referenceWords": len(reference_text.split()),
                "referenceSha256": digest,
            }
        )
    expected.update(
        {
            relative: (root / relative).read_bytes()
            for relative in REQUIRED_DOCUMENTS
            if not any(item["path"] == relative for item in resource_blockers)
        }
    )
    blockers.extend(_resource_link_blockers(root, expected))
    package_compared = False
    if package_root is not None:
        blockers.extend(validate_package(package_root)["blockers"])
        if package_root.is_dir() and not package_root.is_symlink():
            actual = _inventory(package_root / "skills", "skills/")
            actual.update(_inventory(package_root / "docs", "docs/"))
            _compare(expected, actual, blockers, "package")
            package_compared = True
    archive_compared = False
    if archive is not None:
        if not archive.is_file() or archive.is_symlink() or archive.stat().st_size > MAX_PACKAGE_BYTES:
            blockers.append({"code": "skill-archive-invalid"})
        else:
            blockers.extend(validate_archive(archive)["blockers"])
            try:
                with zipfile.ZipFile(archive) as handle:
                    entries = handle.infolist()
                    if sum(item.file_size for item in entries) > MAX_PACKAGE_BYTES:
                        raise ValueError("expanded archive exceeds cap")
                    names = [item.filename for item in entries]
                    if len(names) != len(set(names)):
                        raise ValueError("duplicate archive paths")
                    archived = {name: handle.read(name) for name in names if name.startswith(("skills/", "docs/"))}
                _compare(expected, archived, blockers, "archive")
                archive_compared = True
            except (OSError, ValueError, zipfile.BadZipFile) as exc:
                blockers.append({"code": "skill-archive-invalid", "reason": type(exc).__name__})
    return {
        "schemaVersion": "agent-skill-parity-validation.v1",
        "status": "FAIL" if blockers else "PASS",
        "blockers": blockers,
        "skills": pins,
        "sourceFileCount": len(expected),
        "packageCompared": package_compared,
        "archiveCompared": archive_compared,
        "hostInstallationAttested": False,
        "wordCountMethod": "len(utf8_text.split()); includes Markdown and code",
        "semanticEquivalenceAttested": False,
        "steComplianceAttested": False,
    }


def _resource_link_blockers(root: Path, inventory: dict[str, bytes]) -> list[dict]:
    blockers = []
    for name in EXPECTED_SKILLS:
        base = root / "skills" / name
        for relative in ("SKILL.md", "references/lifecycle-contract.md"):
            key = f"skills/{name}/{relative}"
            text = inventory.get(key, b"").decode("utf-8")
            for target in re.findall(r"\[[^\]]*\]\(([^\s)]+)\)", text):
                parsed = urlsplit(target)
                if parsed.scheme or parsed.netloc or not parsed.path:
                    continue
                path = base / unquote(parsed.path)
                try:
                    resolved = path.resolve().relative_to(root.resolve()).as_posix()
                except (OSError, ValueError, RuntimeError):
                    resolved = ""
                lexical = Path(os.path.normpath(path))
                try:
                    components = lexical.relative_to(root).parts
                except ValueError:
                    components = ()
                linked = any((root.joinpath(*components[:i])).is_symlink() for i in range(1, len(components) + 1))
                if not resolved or resolved not in inventory or linked:
                    blockers.append({"code": "skill-resource-link-invalid", "skill": name, "path": target})
    return blockers


def _inventory(root: Path, prefix: str) -> dict[str, bytes]:
    if root.is_symlink() or not root.is_dir():
        return {}
    return {
        prefix + path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


def _compare(expected: dict, actual: dict, blockers: list, projection: str) -> None:
    for name in sorted(set(expected) | set(actual)):
        if expected.get(name) != actual.get(name):
            blockers.append({"code": "skill-projection-mismatch", "projection": projection, "path": name})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--package")
    parser.add_argument("--archive")
    parser.add_argument("--evidence")
    args = parser.parse_args()
    result = validate_skill_parity(
        Path(args.root),
        package_root=Path(args.package) if args.package else None,
        archive=Path(args.archive) if args.archive else None,
    )
    if args.evidence:
        from release_common import write_json

        write_json(Path(args.evidence), result)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
