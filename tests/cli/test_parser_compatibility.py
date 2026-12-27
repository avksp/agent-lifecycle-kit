from __future__ import annotations

import argparse
import contextlib
import io
import unittest

from agent_lifecycle.cli.parsers import build_parser


class ParserCompatibilityTests(unittest.TestCase):
    def test_split_parser_modules_preserve_public_command_shapes(self) -> None:
        parser = build_parser()
        for argv, command in (
            (["version"], "version"),
            (["report", "status-view"], "report"),
            (["workflow", "status", "--state", "state.json"], "workflow"),
            (["plan", "check", "--manifest", "plan.json"], "plan"),
            (["task", "compile", "--manifest", "plan.json"], "task"),
            (
                [
                    "audit",
                    "delta",
                    "--manifest",
                    "plan.json",
                    "--lock",
                    "lock.json",
                    "--state",
                    "state.json",
                    "--task",
                    "WS-01",
                    "--dependency-report",
                    "dependencies.json",
                    "--validation-selection",
                    "selection.json",
                ],
                "audit",
            ),
        ):
            with self.subTest(argv=argv):
                parsed, remainder = parser.parse_known_args(argv)
                self.assertEqual(parsed.command, command)
                self.assertEqual(remainder, [])
                self.assertEqual(build_parser(argv).parse_known_args(argv), (parsed, remainder))

    def test_selected_family_preserves_help_and_nested_choices(self) -> None:
        def choices(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
            return next(
                (action.choices for action in parser._actions if isinstance(action, argparse._SubParsersAction)),
                {},
            )

        def check_help(full: argparse.ArgumentParser, selected: argparse.ArgumentParser) -> None:
            self.assertEqual(selected.format_help(), full.format_help())
            self.assertEqual(list(choices(selected)), list(choices(full)))
            for name, child in choices(full).items():
                check_help(child, choices(selected)[name])

        full = build_parser()
        for name, child in choices(full).items():
            with self.subTest(command=name):
                selected = choices(build_parser([name, "--help"]))
                self.assertEqual(list(selected), [name])
                check_help(child, selected[name])

    def test_root_help_and_error_usage_keep_the_full_inventory(self) -> None:
        full = build_parser()
        self.assertEqual(build_parser(["--help"]).format_help(), full.format_help())
        for argv in (
            [],
            ["missing-command"],
            ["--", "missing-command"],
            ["start", "--no-project-profile", "--text", "task"],
        ):
            with self.subTest(argv=argv):
                messages = []
                for parser in (full, build_parser(argv)):
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                        parser.parse_known_args(argv)
                    self.assertEqual(raised.exception.code, 2)
                    messages.append(stderr.getvalue())
                self.assertEqual(*messages)

    def test_delta_parser_preserves_repeated_finding_inputs(self) -> None:
        parsed = build_parser().parse_args(
            [
                "audit",
                "delta",
                "--manifest",
                "plan.json",
                "--lock",
                "lock.json",
                "--state",
                "state.json",
                "--task",
                "WS-01",
                "--dependency-report",
                "dependencies.json",
                "--validation-selection",
                "selection.json",
                "--finding-check-binding",
                "binding-1.json",
                "--finding-check-binding",
                "binding-2.json",
                "--finding-check-evidence",
                "evidence.json",
            ]
        )
        self.assertEqual(parsed.audit_command, "delta")
        self.assertEqual(parsed.finding_check_binding, ["binding-1.json", "binding-2.json"])
        self.assertEqual(parsed.finding_check_evidence, ["evidence.json"])


if __name__ == "__main__":
    unittest.main()
