# Agent Plugins client qualification

[Русская версия](../ru/reference/agent-plugin-qualification.md)

Profiles without `package.skillSet` require exactly the seven original skills.
Profiles with `procedures-v1` require all ten skills. Client qualification answers a narrower question: whether a
selected client can discover the package that the operator installed.

## What is checked

The qualification receipt is bound to:

- the exact package version and package digest;
- the selected client profile and its digest;
- the observed client version;
- the `plugin.json` projection and the exact skill set in the profile; and
- the result of two read-only client commands, when a live probe is run.

The client owns installation, trust prompts, permissions, updates and local
caches. ALK does not install a plugin or change client configuration.

## Offline verification

Run these commands in Bash from a clean checkout of the selected tag with Python 3.11 or later. Keep the same shell and `ALK_QUALIFICATION_DIR` for the following checks. Each build creates a fresh directory.

```bash
qualify_alk_package() {
  local VERSION
  unset ALK_QUALIFICATION_DIR
  VERSION=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])') || return 1
  mkdir -p work && ALK_QUALIFICATION_DIR=$(mktemp -d work/qualification.XXXXXXXX) || return 1
  mkdir "$ALK_QUALIFICATION_DIR/evidence" || return 1
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 tools/release/build_agent_plugin.py \
    --root . \
    --version "$VERSION" \
    --out "$ALK_QUALIFICATION_DIR/agent-plugin" \
    --archive "$ALK_QUALIFICATION_DIR/agent-lifecycle-kit-agent-plugin-v${VERSION}.zip" || return 1

  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 \
    tools/release/validate_agent_plugin_qualification.py \
    --package "$ALK_QUALIFICATION_DIR/agent-plugin" \
    --profile adapters/codex/agent_plugin_profile.json \
    --version "$VERSION" \
    --evidence "${ALK_QUALIFICATION_DIR:?}/evidence/offline.json"
}
qualify_alk_package
```

This mode starts zero host processes and makes zero model or network calls.
The result is `OFFLINE_VALIDATED` when the package and profile match.

## Qualification after installation

Install the package through the selected client's own procedure. Then run the
ALK probe with the profile for that client:

```bash
agent-lifecycle adapter plugin-qualify \
  --adapter codex \
  --profile adapters/codex/agent_plugin_profile.json \
  --package "$ALK_QUALIFICATION_DIR/agent-plugin" \
  --project-root . \
  --out "${ALK_QUALIFICATION_DIR:?}/evidence/codex-qualification.json"
```

The probe executes only the profile's version and help commands, with
`shell=False`, an exact environment allowlist, a ten-second command limit and a
bounded output limit. The receipt stores hashes, counts, versions and statuses;
it does not store prompts, raw host output, secrets or absolute paths.

The result is one of:

- `QUALIFIED` — the package and client projection were found and both
  read-only commands passed;
- `OFFLINE_VALIDATED` — only the package was checked;
- `BLOCKED` — package, projection or version evidence did not satisfy the
  profile; or
- `UNAVAILABLE` — the selected client executable was not available.

A qualification receipt is evidence for the named client and profile only. It
does not prove ALK lifecycle execution, a reviewed plan, managed native launch
or adapter promotion. Those claims still require the corresponding ALK
artifacts and gates.

## Profiles

The release ships data-only profiles for:

- [Codex](../../adapters/codex/agent_plugin_profile.json)
- [Claude Code](../../adapters/claude/agent_plugin_profile.json)
- [Cursor](../../adapters/cursor/agent_plugin_profile.json)

Validate all profiles before use:

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 \
  tools/release/validate_agent_plugin_profiles.py \
  --profiles adapters/codex/agent_plugin_profile.json \
             adapters/claude/agent_plugin_profile.json \
             adapters/cursor/agent_plugin_profile.json \
  --evidence "${ALK_QUALIFICATION_DIR:?}/evidence/profiles.json"
```

The profiles cannot change adapter maturity or `managedLaunch.status`.
Each profile also declares a host-version policy. The shipped profiles use
`mode: reported` with `accepted: any-version`: the observed client version is
recorded in the receipt, while the profile does not turn that observation into
an open-ended support or lifecycle claim.

The qualification profile and receipt are versioned local contracts validated
by the qualification commands. They are intentionally kept separate from the
global lifecycle schema catalogue.
The shipped profiles retain their observation-only policy. Explicit policies
are enforced during the read-only probe: `exact` accepts one stable version
(e.g. `2.0.32`); `range` accepts an inclusive `2.0.30..2.0.32` range
within one major. Reversed and cross-major ranges, ambiguous discovery and
prerelease/build suffixes fail closed. `QUALIFIED` describes package/client
qualification, never full-host `VERIFIED` status or lifecycle coverage.
