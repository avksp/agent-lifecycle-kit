"""Strict environment allowlist for child processes that run external commands.

Only the two external-command launch sites use this (CLI ``external-job`` and
``adapter_sessions.external_check``). Host adapters (codex, claude, ...) deliberately keep
their full environment because they authenticate through it.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

# Exact, case-sensitive names an external-command child may inherit.
EXTERNAL_COMMAND_ENV_NAMES: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "TMPDIR",
        "TMP",
        "TEMP",
        "LANG",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
    }
)
# Both HTTP_PROXY and http_proxy are conventional, so proxy names match in any case.
EXTERNAL_COMMAND_PROXY_NAMES: frozenset[str] = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"})
# Locale and XDG names are listed one by one instead of by prefix: a prefix would also pass
# arbitrary operator or profile supplied names such as LC_PROBE or XDG_SECRET.
EXTERNAL_COMMAND_LOCALE_NAMES: frozenset[str] = frozenset(
    {
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "LC_NUMERIC",
        "LC_TIME",
        "LC_COLLATE",
        "LC_MONETARY",
        "LC_MESSAGES",
        "LC_PAPER",
        "LC_NAME",
        "LC_ADDRESS",
        "LC_TELEPHONE",
        "LC_MEASUREMENT",
        "LC_IDENTIFICATION",
    }
)
EXTERNAL_COMMAND_XDG_NAMES: frozenset[str] = frozenset(
    {
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_SESSION_TYPE",
        "XDG_CURRENT_DESKTOP",
        "XDG_SESSION_CLASS",
        "XDG_SEAT",
        "XDG_VTNR",
    }
)


def _ascii_upper(name: str) -> str:
    """Uppercase ASCII letters only; str.upper() would also fold non-ASCII letters (U+017F to S)."""

    return "".join(chr(ord(char) - 32) if "a" <= char <= "z" else char for char in name)


def is_external_command_env_allowed(name: str) -> bool:
    """Return whether one environment variable name may reach an external-command child."""

    if not name or "=" in name or "\x00" in name or not name.isascii():
        return False
    return (
        name in EXTERNAL_COMMAND_ENV_NAMES
        or name in EXTERNAL_COMMAND_LOCALE_NAMES
        or name in EXTERNAL_COMMAND_XDG_NAMES
        or _ascii_upper(name) in EXTERNAL_COMMAND_PROXY_NAMES
    )


def external_command_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return only the allowlisted subset of ``source`` (defaults to ``os.environ``)."""

    env = os.environ if source is None else source
    return {name: value for name, value in env.items() if is_external_command_env_allowed(name)}


__all__ = [
    "EXTERNAL_COMMAND_ENV_NAMES",
    "EXTERNAL_COMMAND_LOCALE_NAMES",
    "EXTERNAL_COMMAND_PROXY_NAMES",
    "EXTERNAL_COMMAND_XDG_NAMES",
    "external_command_env",
    "is_external_command_env_allowed",
]
