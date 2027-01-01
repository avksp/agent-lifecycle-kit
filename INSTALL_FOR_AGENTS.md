# Install ALK for agents

Start in a clean, trusted release checkout at its tagged commit. For Windows or PyPI see [setup instructions](docs/guides/install-and-first-run.md). In Bash, verify the printed commit against the release tag before installing. Stop on errors.

```bash
KIT="$PWD" && KIT_REV=$(git rev-parse --verify HEAD) && echo "$KIT_REV"
python -m venv .venv && . .venv/bin/activate && python -m pip install -e . && agent-lifecycle version
agent-lifecycle adapter install-plan --descriptor adapters/opencode/adapter.descriptor.json
```

For Codex, Claude Code or Cursor, follow [host installation](docs/adapters/install.md). Check [tested versions](docs/adapters/support-matrix.md) before live use.
For OpenCode the copy preview covers only skills. In the same shell, change to the target project root. Keep the new `.opencode/` local and untracked.

```bash
(
  set -euo pipefail
  test ! . -ef "${KIT:?}" || exit 1
  test "$(git -C "$KIT" rev-parse HEAD)" = "${KIT_REV:?}"
  mkdir .opencode
  git -C "$KIT" archive "$KIT_REV" skills docs adapters/opencode/adapter.descriptor.json adapters/opencode/plugins/agent-lifecycle-kit.js | tar -xf - -C .opencode
  mv .opencode/adapters/opencode/{adapter.descriptor.json,plugins} .opencode/
)
```
Before execution, use the [actual plan](docs/guides/lifecycle-cookbook.md) and [CLI](docs/reference/cli.md) for `adapter validate`, `adapter event-check`, `plan check` with its lock, `plan acceptance-check`, `task compile` and `audit ownership` with `--fail-on-unowned --fail-on-forbidden`.
Pause human decisions until an external-action receipt resumes the workflow. Require independent review, final audit, an evidenced `agent-completion-signal.v1` (`PASS` or approved `WAIVED`) and any configured [completion check](docs/reference/completion-check.md).
