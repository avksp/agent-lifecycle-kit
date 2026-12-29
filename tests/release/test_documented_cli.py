"""Parse documented commands without dispatching them or reading the user's profile."""

from __future__ import annotations

import argparse
import io
import sys
import tempfile
import unittest
from contextlib import chdir, nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path

from agent_lifecycle.cli.parsers import build_parser

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools/release"))
from validate_manuals import documented_commands  # noqa: E402

VALUES = {
    ("--expected-revision", "<n>"): "1",
    ("--expected-revision", "REV"): "1",
    ("--expected-revision", "$REV"): "1",
    ("--attempt", "<n>"): "1",
    ("--now", "<unix-seconds>"): "1700000000",
    ("--support-level", "<AUTO|WATCH|MANUAL|UNSUPPORTED>"): "WATCH",
    ("--hook-point", "<hook-point>"): "after-workflow-run",
}


class DocumentedCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser = build_parser()
        cls.help_paths = set()

        def visit(parser, path):
            parser.allow_abbrev = False
            cls.help_paths.add(path)
            for action in parser._actions:
                if isinstance(action, argparse._SubParsersAction):
                    for name, child in action.choices.items():
                        visit(child, (*path, name))

        visit(cls.parser, ())

    def _check(self, args):
        argv = [VALUES.get((args[i - 1], arg), arg) if i else arg for i, arg in enumerate(args)]
        stream = io.StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            try:
                parsed = self.parser.parse_args(argv)
                if argv[:2] == ["workflow", "continue"] and not parsed.until_blocked:
                    self.assertTrue(parsed.operation_id, "One-step continuation requires --operation-id")
            except SystemExit as exc:
                # argparse exits at --help even when it has already seen unknown options.
                if exc.code or argv[-1:] != ["--help"] or tuple(argv[:-1]) not in self.help_paths:
                    self.fail(stream.getvalue())

    def test_documented_commands_parse(self):
        manuals = [
            ROOT / "AGENTS.md",
            ROOT / "README.md",
            ROOT / "INSTALL_FOR_AGENTS.md",
            *sorted((ROOT / "docs").rglob("*.md")),
        ]
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            project = Path(tmp) / "project"
            (project / ".alk").mkdir(parents=True)
            # Only the documented implicit-profile examples depend on profile presence.
            (project / ".alk/project-profile.json").touch()
            seen = set()
            for path in manuals:
                relative = path.relative_to(ROOT).as_posix()
                for line, args in documented_commands(path.read_text(encoding="utf-8")):
                    seen.add(relative)
                    implicit = (
                        relative
                        in {
                            "docs/reference/project-workflow-profile.md",
                            "docs/ru/reference/project-workflow-profile.md",
                        }
                        and len(args) == 3
                        and args[:2] in (["start", "--file"], ["start", "--text"])
                    )
                    with self.subTest(path=relative, line=line), chdir(project) if implicit else nullcontext():
                        self._check(args)
            self.assertIn("AGENTS.md", seen)
            for language in ("", "ru/"):
                self.assertIn(f"docs/{language}guides/commands-by-task.md", seen)

    def test_neutrality_scan_examples_parse_without_running(self):
        from agent_lifecycle.neutrality.cli import _build_parser

        parser = _build_parser()
        for language in ("", "ru/"):
            path = ROOT / f"docs/{language}reference/neutrality.md"
            text = path.read_text(encoding="utf-8")
            for line, args in documented_commands(text, "agent-lifecycle-neutrality"):
                with self.subTest(path=path, line=line):
                    self.assertEqual(parser.parse_args(args).command, "scan")

    def test_only_visible_fenced_examples_count(self):
        from validate_manuals import _missing_requirements

        relative = "docs/reference/cli.md"
        required = ("agent-lifecycle tier resolve",)
        example = "```sh\nagent-lifecycle tier resolve --request request.json\n```\n"
        hidden = f"<!--\n{example}-->\n"
        self.assertEqual(_missing_requirements(relative, hidden, required), list(required))
        self.assertEqual(_missing_requirements(relative, hidden + example, required), [])
        self.assertEqual(
            list(documented_commands(hidden + example)), [(7, ["tier", "resolve", "--request", "request.json"])]
        )
        literal = "Use `<!--` and ``<!--`` as text.\n```sh\necho '<!--'\n```\n"
        self.assertEqual(_missing_requirements(relative, literal + example, required), [])

    def test_manual_prose_and_commands_resume_after_html_comments(self):
        from validate_manuals import public_contract_tokens

        example = "```sh\nagent-lifecycle version\n```\n"
        for closing in ("-->", "--!>"):
            with self.subTest(closing=closing):
                text = f"<!-- `note`\n{closing}\n`field`\n{example}"
                self.assertEqual(public_contract_tokens(text), {"`field`"})
                self.assertEqual(list(documented_commands(text)), [(5, ["version"])])

    def test_incomplete_examples_are_rejected(self):
        sample = "   ```bash\n   agent-lifecycle adapter run \\\n     --adapter codex\n   ```\n"
        self.assertEqual(list(documented_commands(sample)), [(2, ["adapter", "run", "--adapter", "codex"])])
        for args in (
            ["adapter", "run", "--adapter", "codex"],
            [
                "workflow",
                "continue",
                "--state",
                "state",
                "--manifest",
                "plan",
                "--expected-revision",
                "1",
                "--source-revision",
                "sha",
                "--reason",
                "inspect",
            ],
            ["version", "--unknown-option"],
            ["tier", "resolve", "--req", "request.json"],
            ["version", "--unknown-option", "--help"],
        ):
            with self.subTest(args=args), self.assertRaises(AssertionError):
                self._check(args)
