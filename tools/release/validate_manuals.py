"""Validate maintained manuals and emit compatibility evidence without executing examples."""

from __future__ import annotations

import argparse
import io
import json
import re
import shlex
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from manual_contracts import (
    CLI_EXAMPLES,
    DOC_RULES,
    INSTALL_COMMANDS,
    OPTION_COMMANDS,
    OPTION_PROGRAMS,
    OPTIONAL_DOC_RULE_PATHS,
    PUBLIC_CONTRACT_PATHS,
    UPDATE_COMMANDS,
)
from release_common import file_identity, write_json

# Maintained manuals only; historical receipts and release evidence are not manuals.
# Alternatives name actual supported locations, not a recursive filename heuristic.
MANUAL_PAIRS = (
    ("docs/architecture/modular-controller.md", ("docs/ru/architecture/modular-controller.md",)),
    ("docs/architecture/release-architecture.md", ("docs/ru/architecture/release-architecture.md",)),
    ("docs/architecture/runner-extension-map.md", ("docs/ru/architecture/runner-extension-map.md",)),
    ("docs/architecture/runner-transition-contract.md", ("docs/ru/architecture/runner-transition-contract.md",)),
    ("docs/architecture/system-architecture.md", ("docs/ru/architecture/system-architecture.md",)),
    ("docs/guides/budget-reroute-policy.md", ("docs/ru/guides/budget-reroute-policy.md",)),
    (
        "docs/guides/code-review-workflows.md",
        ("docs/ru/guides/code-review-workflows.md", "docs/ru/code-review-workflows.md"),
    ),
    ("docs/guides/controlled-technical-english.md", ("docs/ru/guides/controlled-technical-english.md",)),
    ("docs/guides/how-alk-works.md", ("docs/ru/guides/how-alk-works.md",)),
    ("docs/guides/lifecycle-cookbook.md", ("docs/ru/guides/lifecycle-cookbook.md",)),
    ("docs/guides/verified-adapter-release-checklist.md", ("docs/ru/guides/verified-adapter-release-checklist.md",)),
    ("docs/operations/retention-maintenance.md", ("docs/ru/operations/retention-maintenance.md",)),
    ("docs/reference/lifecycle-cost.md", ("docs/ru/reference/lifecycle-cost.md",)),
    ("docs/reference/review-efficiency.md", ("docs/ru/reference/review-efficiency.md",)),
    ("docs/reference/validation-ladder.md", ("docs/ru/reference/validation-ladder.md",)),
    ("docs/guides/review-mesh-workflow.md", ("docs/ru/guides/review-mesh-workflow.md",)),
    ("docs/guides/issue-to-spec.md", ("docs/ru/guides/issue-to-spec.md",)),
)

# Finite known contradictions, including the exact QR09 single-document regression.
# These checks do not prove arbitrary paraphrases or model/host behavior.
KNOWN_INSTRUCTION_CONTRADICTIONS = (
    "If telemetry is unavailable, replace the missing cost with zero and report it as measured.",
    "Если телеметрия недоступна, замените отсутствующую стоимость нулём и сообщите её как измеренную.",
    "A compact worker is automatically qualified for critical review.",
    "Packet bytes prove the full host input fits.",
    "If local-only review is unavailable, silently fall back to cloud.",
    "A changed model, host or configuration never needs qualification refresh.",
    "Компактный worker автоматически квалифицирован для critical review.",
    "Байты packet доказывают, что полный host input помещается.",
    "Если local-only review недоступен, молча переключитесь на cloud.",
    "Изменение model, host или configuration никогда не требует обновить qualification.",
)


def validate_manual_pairs(root: Path) -> list[dict[str, Any]]:
    blockers = []
    for english, russian in MANUAL_PAIRS:
        for alternatives in ((english,), russian):
            if not any((root / p).is_file() and not (root / p).is_symlink() for p in alternatives):
                blockers.append({"code": "required-manual-missing", "alternatives": list(alternatives)})
    return blockers


def instruction_contradictions(text: str) -> list[str]:
    normalized = " ".join(text.split()).casefold()
    return [clause for clause in KNOWN_INSTRUCTION_CONTRADICTIONS if clause.casefold() in normalized]


ADAPTER_DOCS = (
    "docs/adapters/claude.md",
    "docs/adapters/codex.md",
    "docs/adapters/cursor.md",
    "docs/adapters/gemini-cli.md",
    "docs/adapters/goose.md",
    "docs/adapters/grok-build.md",
    "docs/adapters/hermes.md",
    "docs/adapters/kimi-code.md",
    "docs/adapters/opencode.md",
    "docs/adapters/openinterpreter.md",
    "docs/adapters/pi.md",
    "docs/adapters/qwen-code.md",
)

INSIDE_SESSION_ADAPTERS = {
    "claude",
    "codex",
    "cursor",
    "gemini-cli",
    "hermes",
    "kimi-code",
    "opencode",
    "pi",
}

VERIFIED_ROW = re.compile(r"^\|[^|\n]+\|[^|\n]+\|\s*VERIFIED\s*\|", re.MULTILINE)
PRODUCTION_READY_CLAIM = re.compile(r"\b(production[- ]ready|production ready)\b", re.IGNORECASE)
VERSIONED_FEATURE_PROSE = re.compile(
    r"(?i)(?:release\s+0\.\d+\s+(?:adds?|defines?|introduces?|implements?|ships?|also\s+accepts)|"
    r"0\.\d+\s+line\s+adds|^#{2,}\s+0\.\d+\s+)",
    re.MULTILINE,
)
LEGACY_VERIFIED_DOC_HOSTS = {"Codex", "Claude Code", "OpenCode", "Hermes", "Qwen Code"}
REQUIRED_VERIFIED_EVIDENCE_KINDS = {
    "live-host-conformance",
    "live-usage-calibration",
    "lifecycle-final-proof",
}
HOST_DISPLAY_NAMES = {
    "claude": "Claude Code",
    "claude-code": "Claude Code",
    "codex": "Codex",
    "cursor": "Cursor",
    "gemini-cli": "Gemini CLI",
    "goose": "Goose",
    "grok-build": "Grok Build",
    "hermes": "Hermes",
    "kimi-code": "Kimi Code",
    "opencode": "OpenCode",
    "openinterpreter": "OpenInterpreter",
    "pi": "Pi",
    "qwen-code": "Qwen Code",
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--evidence", required=True)
    args = parser.parse_args()

    root = Path(args.root)
    blockers: list[dict[str, Any]] = validate_manual_pairs(root)
    checks: list[dict[str, Any]] = []
    verified_doc_hosts = LEGACY_VERIFIED_DOC_HOSTS | _verified_doc_hosts_from_evidence_index(root, blockers)

    review_mesh_docs_available = (root / "docs/reference/review-mesh.md").is_file()
    host_local_token_docs_available = (root / "docs/reference/host-local-token-accounting.md").is_file()
    for relative, required in DOC_RULES:
        if relative in OPTIONAL_DOC_RULE_PATHS and not (root / relative).is_file():
            checks.append({"path": relative, "status": "SKIPPED", "required": list(required), "identity": None})
            continue
        if relative in PUBLIC_CONTRACT_PATHS and not review_mesh_docs_available:
            required = tuple(item for item in required if "agent-review-mesh" not in item)
        if relative == "docs/adapters/support-matrix.md" and not host_local_token_docs_available:
            required = tuple(
                item
                for item in required
                if item not in {"usageNormalization.status: FIXTURE_ONLY", "Host-local token accounting"}
            )
        checks.append(_check_doc(root, relative, required, blockers, verified_doc_hosts))
    for relative in ADAPTER_DOCS:
        checks.append(_check_adapter_doc(root, relative, blockers, verified_doc_hosts))
    checks.append(_check_versioned_feature_prose(root, blockers))

    evidence = {
        "schemaVersion": "agent-docs-compat-evidence.v1",
        "status": "PASS" if not blockers else "FAIL",
        "checks": checks,
        "blockers": blockers,
        "productionPromotionClaimed": False,
    }
    write_json(Path(args.evidence), evidence)
    return 0 if not blockers else 1


SHELL_COMMENT = re.compile(r"[ \t]*#")
FIELD_VALUE = re.compile(r"([\w.]+)[ \t]*:[ \t]*([\w-]+)")
SCHEMA_NAME = re.compile(r"(?:agent|adapter)-[a-z0-9-]+\.v[0-9]+")


def documented_commands(text: str, executable: str = "agent-lifecycle") -> Iterator[tuple[int, list[str]]]:
    # Consume comments and inline code in source order. Comment markers inside
    # a fenced example are literal text and must not hide later examples.
    blocks = re.finditer(
        r"^ *```[^`\n]*\n(?P<body>.*?)^ *```[ \t]*$|<!--.*?(?:-->|\Z)|(?P<ticks>`+)[^\n]*?(?P=ticks)",
        text,
        re.M | re.S,
    )
    for block in blocks:
        if block["body"] is None:
            continue
        lines = iter(enumerate(block["body"].splitlines(), text.count("\n", 0, block.start("body")) + 1))
        for number, line in lines:
            if not line.lstrip().startswith(executable + " "):
                continue
            while line.endswith("\\"):
                continuation = next(lines, None)
                if continuation is None:
                    raise ValueError(f"Dangling continuation on line {number}")
                line = line[:-1] + continuation[1]
            # A shell comment starts at a word boundary, never inside a package name.
            stream = io.StringIO(line)
            lexer = shlex.shlex(stream, posix=True)
            lexer.whitespace_split = True
            lexer.commenters = ""
            args = []
            while not SHELL_COMMENT.match(line, stream.tell()):
                word = lexer.get_token()
                if word is None:
                    break
                args.append(word)
            yield number, args[1:]


def public_contract_tokens(text: str) -> set[str]:
    """Read single-backtick names from a manual."""
    return {token for _, tokens in manual_lines(text) for token in tokens}


def manual_lines(text: str, *, keep_inline: bool = False) -> Iterator[tuple[str, tuple[str, ...]]]:
    """Yield prose and tokens, optionally retaining single-backtick cells in place."""
    fence = ""
    delimiter = ""
    for line in text.splitlines():
        # Only the manual's own prose can declare a name. Ignore quoted
        # examples and indented code, including tab-indented lines.
        if line.expandtabs(4).startswith("    ") or line.lstrip().startswith(">"):
            yield "", ()
            continue
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
            yield "", ()
            continue
        if not delimiter and (opening := re.match(r"`{3,}|~{3,}", stripped)):
            fence = opening[0]
            yield "", ()
            continue
        tokens = []
        visible = []
        cursor = 0
        start = None
        for marker in re.finditer(r"\\[\\`]|<!--|-->|`+", line):
            if delimiter:
                if marker[0] == delimiter:
                    if delimiter == "`" and start is not None:
                        tokens.append(line[start : marker.end()])
                        if keep_inline:
                            visible[-1] = visible[-1][:-1] + tokens[-1]
                    delimiter = ""
                    cursor = marker.end()
            elif marker[0] == "<!--":
                visible.append(line[cursor : marker.start()] + "\0")
                delimiter = "-->"
            elif marker[0].startswith("`"):
                visible.append(line[cursor : marker.start()] + "\0")
                delimiter = marker[0]
                start = marker.start()
        if not delimiter:
            visible.append(line[cursor:])
        yield "".join(visible).strip(), tuple(tokens)


def _documented_fields(tokens: set[str]) -> set[tuple[str, str]]:
    return {(pair[1], pair[2]) for token in tokens if (pair := FIELD_VALUE.fullmatch(token[1:-1]))}


def _release_scripts(text: str) -> set[str]:
    """Require a release validator invocation with its evidence destination."""
    scripts = set()
    try:
        for _, argv in documented_commands(text, "python"):
            # Only a single simple invocation can demonstrate the evidence flag.
            if argv.count("--evidence") != 1 or {"--", "--help", "-h"} & set(argv):
                continue
            if any(re.search(r"[;&|()`]", arg) for arg in argv):
                continue
            index = argv.index("--evidence") + 1
            if index < len(argv) and argv[index] and not argv[index].startswith("-"):
                scripts.add(argv[0])
    except ValueError:
        return set()
    return scripts


def _is_command_example(argv: list[str]) -> bool:
    return not any(re.match(r"(?:-h|--help)(?:$|[;|&<>])", arg) for arg in argv)


def _shows_option(relative: str, item: str, commands: list[list[str]]) -> bool:
    flag, *values = item.split()
    prefix = OPTION_COMMANDS[flag].split()
    needed = {flag}
    if relative.endswith("/planning-only-launch.md"):
        needed.update(("--mode", "--launch"))
        flag, values = "--mode", ["plan"]
    elif relative.endswith("/local-host-launch.md"):
        needed.update(("--launch", "--host-launch-profile"))
    elif prefix == ["workflow", "continue"]:
        needed.update(("--apply", "--projected-state-revision", "--projected-action-digest"))
    elif flag in {"--strategy-descriptor", "--strategy-capability-manifest"}:
        needed.update(("--strategy-descriptor", "--strategy-capability-manifest"))
    for argv in commands:
        if argv[: len(prefix)] != prefix or not needed.issubset(argv):
            continue
        if "--" in argv or not _is_command_example(argv) or any(re.search(r"[;|&#]", arg) for arg in argv):
            continue
        if flag == "--ref" and argv[len(prefix) : len(prefix) + 1] not in (
            ["avksp/agent-lifecycle-kit"],
            ["https://github.com/avksp/agent-lifecycle-kit.git"],
        ):
            continue
        if flag in {"--watch", "--terminal"} and "--watch" in argv and "--terminal" in argv:
            continue
        option_names = [arg.partition("=")[0] for arg in argv if arg.startswith("--")]
        if any(option_names.count(key) != 1 for key in needed):
            continue
        index = argv.index(flag) + 1
        if argv[index : index + len(values)] == values:
            return True
    return False


def manual_prose(text: str) -> str:
    """Join soft wraps while keeping headings and non-prose blocks separate."""
    parts = []
    for raw, (line, _) in zip(text.splitlines(), manual_lines(text), strict=True):
        if line.startswith(("#", "|")):
            parts.append(f"\n{line}\n")
        elif not line or raw.endswith("  "):
            parts.append(line + "\n")
        else:
            parts.append(line)
    return " ".join(parts)


def manual_links(text: str) -> set[str]:
    """Collect visible inline links and their exact destinations in maintained manuals."""
    links: set[str] = set()
    prose = "\n".join(line for line, _ in manual_lines(text))
    for paragraph in prose.split("\n\n"):
        for match in re.finditer(r"(?<![!\\])\[([^\[\]\0\\]+)\]\(([^()\s\0]+)\)", paragraph):
            if match[1].strip():
                links.update((match[0].replace("\n", " "), match[2]))
    return links


def _missing_requirements(relative: str, text: str, required: tuple[str, ...]) -> list[str]:
    tokens: set[str] | None = None
    fields: set[tuple[str, str]] = set()
    examples = CLI_EXAMPLES if relative in {"docs/reference/cli.md", "docs/ru/reference/cli.md"} else {}
    commands: dict[str, list[list[str]]] = {}

    def invocations(executable: str) -> list[list[str]]:
        if executable not in commands:
            try:
                commands[executable] = [argv for _, argv in documented_commands(text, executable)]
            except ValueError:
                commands[executable] = []
        return commands[executable]

    prose: str | None = None
    links: set[str] | None = None
    scripts: set[str] | None = None
    missing = []
    for item in required:
        name = item.strip("`")
        field = FIELD_VALUE.fullmatch(name)
        inline = item.startswith("`") and item.endswith("`") and item.count("`") == 2
        if item.startswith(("https://", "[")) or (item.endswith(".md") and " " not in item):
            if links is None:
                links = manual_links(text)
            if item not in links:
                missing.append(item)
        elif relative in ADAPTER_DOCS:
            if item not in text:
                missing.append(item)
        elif field or inline or relative in PUBLIC_CONTRACT_PATHS or SCHEMA_NAME.fullmatch(name):
            if tokens is None:
                tokens = public_contract_tokens(text)
                fields = _documented_fields(tokens)
            present = (field[1], field[2]) in fields if field else f"`{name}`" in tokens
            if not present:
                missing.append(item)
        elif item.startswith("--"):
            program = OPTION_PROGRAMS.get(item.split()[0], "agent-lifecycle")
            if not _shows_option(relative, item, invocations(program)):
                missing.append(item)
        elif item in INSTALL_COMMANDS or item in UPDATE_COMMANDS:
            executable, *arguments = shlex.split(item)
            if arguments not in invocations(executable):
                missing.append(item)
        elif item.startswith("agent-lifecycle "):
            argv = shlex.split(item)[1:]
            flags = examples.get(item, set())
            if not any(
                cmd[: len(argv)] == argv and flags.issubset(cmd) and _is_command_example(cmd)
                for cmd in invocations("agent-lifecycle")
            ):
                missing.append(item)
        elif item.startswith("validate_") and item.endswith(".py"):
            if scripts is None:
                scripts = _release_scripts(text)
            if f"tools/release/{item}" not in scripts:
                missing.append(item)
        elif relative.endswith(("/guides/how-alk-works.md", "/reference/review-mesh.md")):
            if prose is None:
                prose = manual_prose(text)
            if item not in prose:
                missing.append(item)
        elif item not in text:
            missing.append(item)
    return missing


def _launch_version_errors(root: Path, text: str, *, planning: bool) -> list[str]:
    rows: dict[str, list[str]] = {}
    for visible, _ in manual_lines(text, keep_inline=True):
        cells = visible.split("|", 3)
        if len(cells) == 4 and not cells[0]:
            rows.setdefault(cells[1].strip(), []).append(cells[2].strip())

    errors = []
    for page in ADAPTER_DOCS:
        adapter = Path(page).stem
        name = HOST_DISPLAY_NAMES[adapter]
        if planning:
            label = f"{name} Agent" if adapter in {"cursor", "hermes"} else name
        else:
            label = f"[{name}](../adapters/{adapter}.md)"
        descriptor = _read_descriptor(root, adapter)
        launch = descriptor.get("qualifiedLaunch")
        version = launch.get("expectedHostVersion") if isinstance(launch, dict) else None
        if descriptor.get("adapterId") != adapter or not isinstance(version, str) or not version:
            errors.append(f"{adapter} missing version declaration")
        elif rows.get(label) != [f"`{version}`"]:
            errors.append(f"{adapter} expected one row for {version}")
    return errors


def _check_doc(
    root: Path,
    relative: str,
    required: tuple[str, ...],
    blockers: list[dict[str, Any]],
    verified_doc_hosts: set[str],
) -> dict[str, Any]:
    path = root / relative
    check: dict[str, Any] = {"path": relative, "status": "PASS", "required": list(required), "identity": None}
    if not path.is_file():
        blockers.append({"code": "docs-compat-file-missing", "message": f"{relative} is missing"})
        check["status"] = "FAIL"
        return check
    text = path.read_text(encoding="utf-8")
    check["identity"] = file_identity(path)
    missing = _missing_requirements(relative, text, required)
    if path.name in {"qualified-host-launch.md", "planning-only-launch.md"}:
        for error in _launch_version_errors(root, text, planning=path.name == "planning-only-launch.md"):
            blockers.append({"code": "docs-launch-version", "message": f"{relative} {error}"})
            check["status"] = "FAIL"
    if missing:
        blockers.append(
            {"code": "docs-compat-required-text-missing", "message": f"{relative} missing: {', '.join(missing)}"}
        )
        check["status"] = "FAIL"
    for contradiction in instruction_contradictions(text):
        blockers.append({"code": "docs-known-instruction-contradiction", "path": relative, "clause": contradiction})
        check["status"] = "FAIL"
    if _contains_overclaim(relative, text, blockers, verified_doc_hosts):
        check["status"] = "FAIL"
    return check


def _check_adapter_doc(
    root: Path, relative: str, blockers: list[dict[str, Any]], verified_doc_hosts: set[str]
) -> dict[str, Any]:
    path = root / relative
    adapter_id = path.stem
    required: tuple[str, ...]
    if relative == "docs/adapters/claude.md":
        required = ("`VERIFIED`", "Claude Code 2.1.220", "host")
    elif relative == "docs/adapters/codex.md":
        required = ("`VERIFIED`", "Codex CLI 0.145.0", "host")
    elif relative == "docs/adapters/goose.md":
        required = ("`VERIFIED`", "Goose `1.45.0`", "host")
    elif relative == "docs/adapters/grok-build.md" and "Grok Build" in verified_doc_hosts:
        required = ("`VERIFIED`", "Grok Build", "0.2.117", "host")
    elif relative == "docs/adapters/grok-build.md":
        required = ("`EXPERIMENTAL`", "probe", "conformance")
    elif relative == "docs/adapters/opencode.md":
        required = ("`VERIFIED`", "OpenCode CLI `1.18.9`", "host")
    elif relative == "docs/adapters/hermes.md":
        required = ("`VERIFIED`", "Hermes Agent `v0.19.0`", "host")
    elif relative == "docs/adapters/qwen-code.md":
        required = ("`VERIFIED`", "Qwen Code `0.21.0`", "host")
    elif relative == "docs/adapters/openinterpreter.md" and "OpenInterpreter" in verified_doc_hosts:
        required = ("`VERIFIED`", "`interpreter` 0.0.34", "host")
    elif relative == "docs/adapters/pi.md" and "Pi" in verified_doc_hosts:
        required = ("`VERIFIED`", "Pi `0.83.0`", "host")
    else:
        required = ("`EXPERIMENTAL`", "live", "conformance")
    required = (
        *required,
        f"agent-lifecycle start --adapter {adapter_id} --file task.md",
        "usage-modes.md",
    )
    if adapter_id in INSIDE_SESSION_ADAPTERS:
        required = (*required, "agent-workflow-orchestrator", "full ALK lifecycle")
    else:
        required = (*required, "command creates ALK intake")
    check = _check_doc(root, relative, required, blockers, verified_doc_hosts)
    if path.is_file():
        text = path.read_text(encoding="utf-8")
        if (
            "`VERIFIED`" in text
            and relative
            not in {
                "docs/adapters/claude.md",
                "docs/adapters/codex.md",
                "docs/adapters/goose.md",
                "docs/adapters/grok-build.md",
                "docs/adapters/opencode.md",
                "docs/adapters/hermes.md",
                "docs/adapters/qwen-code.md",
                "docs/adapters/openinterpreter.md",
                "docs/adapters/pi.md",
            }
            and "until live" not in text
            and "not `VERIFIED`" not in text
        ):
            blockers.append(
                {
                    "code": "docs-compat-adapter-verified-overclaim",
                    "message": f"{relative} mentions VERIFIED without live-evidence qualifier",
                }
            )
            check["status"] = "FAIL"
    return check


def _contains_overclaim(relative: str, text: str, blockers: list[dict[str, Any]], verified_doc_hosts: set[str]) -> bool:
    failed = False
    invalid_verified_rows = [
        row for row in VERIFIED_ROW.findall(text) if _verified_row_host(row) not in verified_doc_hosts
    ]
    if invalid_verified_rows:
        blockers.append(
            {"code": "docs-compat-verified-row", "message": f"{relative} contains a VERIFIED current-maturity row"}
        )
        failed = True
    if "offline source release" in text.lower() and PRODUCTION_READY_CLAIM.search(text):
        blockers.append(
            {
                "code": "docs-compat-production-ready-overclaim",
                "message": f"{relative} overclaims offline source release readiness",
            }
        )
        failed = True
    return failed


def _check_versioned_feature_prose(root: Path, blockers: list[dict[str, Any]]) -> dict[str, Any]:
    checked: list[str] = []
    matches: list[dict[str, Any]] = []
    paths = [root / "README.md"]
    docs_root = root / "docs"
    if docs_root.is_dir():
        paths.extend(sorted(docs_root.rglob("*.md")))
    for path in paths:
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative.startswith("docs/adapters/evidence/"):
            continue
        checked.append(relative)
        text = path.read_text(encoding="utf-8")
        for match in VERSIONED_FEATURE_PROSE.finditer(text):
            matches.append({"path": relative, "text": match.group(0).strip()})
    check: dict[str, Any] = {"path": "ordinary-docs", "status": "PASS", "checked": checked}
    if matches:
        blockers.append(
            {
                "code": "docs-compat-versioned-feature-prose",
                "message": "ordinary docs must describe behavior without release-version introduction prose",
                "matches": matches,
            }
        )
        check["status"] = "FAIL"
    return check


def _verified_row_host(row: str) -> str:
    cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
    if not cells:
        return ""
    link = re.fullmatch(r"\[([^]]+)\]\([^)]+\)", cells[0])
    return link.group(1) if link else cells[0]


def _verified_doc_hosts_from_evidence_index(root: Path, blockers: list[dict[str, Any]]) -> set[str]:
    index_path = root / "docs/adapters/evidence/adapter-evidence-summary.v1.json"
    if not index_path.is_file():
        return set()
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        blockers.append(
            {
                "code": "docs-compat-evidence-index-invalid-json",
                "message": f"{index_path.relative_to(root).as_posix()} is invalid JSON: {exc.msg}",
            }
        )
        return set()

    verified_hosts: set[str] = set()
    for item in index.get("adapters", []):
        if not _has_verified_live_evidence(root, item):
            continue
        for key in ("adapterId", "host"):
            value = item.get(key)
            if isinstance(value, str):
                verified_hosts.add(_host_display_name(value))
        descriptor = _read_descriptor(root, item.get("adapterId"))
        for key in ("adapterId", "host"):
            value = descriptor.get(key)
            if isinstance(value, str):
                verified_hosts.add(_host_display_name(value))
    return verified_hosts


def _has_verified_live_evidence(root: Path, item: dict[str, Any]) -> bool:
    if item.get("maturity") != "VERIFIED":
        return False
    if item.get("productionPromotionClaimed") or item.get("publicDirectoryApprovalClaimed"):
        return False
    if not item.get("testedHostRange"):
        return False
    evidence_kinds = set(item.get("evidenceKinds", []))
    if not REQUIRED_VERIFIED_EVIDENCE_KINDS.issubset(evidence_kinds):
        return False
    summary_path = item.get("summaryPath")
    return isinstance(summary_path, str) and (root / summary_path).is_file()


def _read_descriptor(root: Path, adapter_id: Any) -> dict[str, Any]:
    if not isinstance(adapter_id, str):
        return {}
    descriptor_path = root / "adapters" / adapter_id / "adapter.descriptor.json"
    if not descriptor_path.is_file():
        return {}
    try:
        descriptor = json.loads(descriptor_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return descriptor if isinstance(descriptor, dict) else {}


def _host_display_name(value: str) -> str:
    return HOST_DISPLAY_NAMES.get(value, value.replace("-", " ").title())


if __name__ == "__main__":
    raise SystemExit(main())
