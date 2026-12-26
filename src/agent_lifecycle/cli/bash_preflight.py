"""Syntax-only checks for literal Bash validation commands at local CLI gates."""

from __future__ import annotations

import os
import re
import subprocess
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.paths import read_stable_repository_file

_DIRECT = re.compile(r"(?:/bin/)?bash(?=\s|\x00|$)")
_MAX_BYTES = 128 * 1024
_MAX_COMMANDS = 16
cli_deadline: ContextVar[float | None] = ContextVar("bash_cli_deadline", default=None)


def _remaining(deadline: float, index: int) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LifecycleError("plan-bash-timeout", "Bash preflight deadline expired", {"index": index})
    return remaining


def _syntax(data: bytes, index: int, deadline: float) -> None:
    if b"\0" in data:
        raise LifecycleError("plan-bash-invalid", "Invalid Bash input", {"index": index})
    try:
        result = subprocess.run(
            ["/bin/bash", "--noprofile", "--norc", "-n", "-s"],
            input=data,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"LC_ALL": "C"},
            cwd="/",
            shell=False,
            timeout=_remaining(deadline, index),
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise LifecycleError("plan-bash-timeout", "Bash preflight deadline expired", {"index": index}) from None
    except OSError:
        raise LifecycleError("plan-bash-unavailable", "System Bash unavailable", {"index": index}) from None
    _remaining(deadline, index)
    if result.returncode:
        raise LifecycleError("plan-bash-invalid", "Bash syntax check failed", {"index": index})


def _source(args: str, root: Path, remaining: int, scripts: dict[str, bytes]) -> bytes:
    if re.match(r"-c[ \t]", args):
        return _literal(args[2:].lstrip(" \t")).encode()
    if explicit := re.match(r"--[ \t]", args):
        args = args[2:].lstrip(" \t")
    path = _literal(args)
    if not explicit and path.startswith(("-", "+")):
        raise ValueError
    path = path.removeprefix("./")
    if any(part.startswith(".") for part in path.split("/")) or "\\" in path or ":" in path:
        raise ValueError
    if path not in scripts:
        scripts[path] = read_stable_repository_file(root, path, max_bytes=remaining)
    return scripts[path]


def check_bash(root: Path, manifest: dict[str, Any], deadline: float | None = None) -> dict[str, bytes]:
    """Return the script bytes that must be bound during preparation and review."""
    if deadline is None:
        deadline = cli_deadline.get()
    # Reserve 150 ms for process cleanup and CLI error handling.
    deadline = time.monotonic() + 0.75 if deadline is None else deadline - 0.15
    remaining = _MAX_BYTES
    scripts: dict[str, bytes] = {}
    count = 0
    for index, command in enumerate(manifest.get("validation", {}).get("commands", [])):
        line = command.strip(" \t")
        match = _DIRECT.match(line)
        if not match:
            continue
        if os.name != "posix":
            raise LifecycleError("plan-bash-unavailable", "System Bash unavailable", {"index": index})
        _remaining(deadline, index)
        count += 1
        if count > _MAX_COMMANDS or not remaining:
            raise LifecycleError("plan-bash-limit", "Bash preflight limit exceeded", {"index": index})
        try:
            data = _source(line[match.end() :].lstrip(" \t"), root, remaining, scripts)
        except (ValueError, OSError, LifecycleError):
            raise LifecycleError(
                "plan-bash-input", "Expected a literal Bash input or local script", {"index": index}
            ) from None
        remaining -= len(data)
        if remaining < 0:
            raise LifecycleError("plan-bash-limit", "Bash preflight limit exceeded", {"index": index})
        _syntax(data, index, deadline)
    return scripts


def _literal(word: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./+-]+", word):
        return word
    if len(word) > 2 and "\x00" not in word:
        value = word[1:-1]
        if word[0] == word[-1] == "'" and "'" not in value:
            return value
        if word[0] == word[-1] == '"' and not any(char in value for char in '"\\$`'):
            return value
    raise ValueError
