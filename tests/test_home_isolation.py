from __future__ import annotations

import multiprocessing
import ntpath
import os
import subprocess
import sys
import tempfile
import unittest.mock
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_GITCONFIG = b"[core]\n\tautocrlf = false\n"


def _spawn_child_home(result_queue) -> None:
    import tests  # noqa: F401

    result_queue.put(os.environ["ALK_TEST_HOME"])


def _run_python_subprocess(code: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    subprocess_env = env.copy()
    subprocess_env["PYTHONPATH"] = str(PROJECT_ROOT)
    return subprocess.run(
        [sys.executable, "-B", "-P", "-c", code],
        check=False,
        capture_output=True,
        cwd=tempfile.gettempdir(),
        env=subprocess_env,
        text=True,
        timeout=30,
    )


def _child_env(real_home: str, **extra: str) -> dict[str, str]:
    """Environment for a child whose real home is ``real_home``; git must only look under HOME."""
    env = os.environ.copy()
    for key in ("ALK_TESTS_REAL_HOME", "ALK_TEST_HOME", "XDG_CONFIG_HOME"):
        env.pop(key, None)
    for key in [key for key in env if key.startswith("GIT_CONFIG")]:
        del env[key]
    env["HOME"] = real_home
    env["USERPROFILE"] = real_home
    env.update(extra)
    return env


class HomeIsolationTests(unittest.TestCase):
    @unittest.skipIf(
        os.environ.get("ALK_TESTS_REAL_HOME") == "1",
        "tests are using the real home directory",
    )
    def test_path_home_resolves_inside_isolated_home(self) -> None:
        isolated_home = Path(os.environ["ALK_TEST_HOME"])

        self.assertEqual(Path.home().resolve(), isolated_home.resolve())
        self.assertTrue(isolated_home.is_dir())

    def test_subprocess_inherits_isolated_home(self) -> None:
        result = _run_python_subprocess(
            "from pathlib import Path; print(Path.home())",
            os.environ.copy(),
        )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(result.stdout.strip(), str(Path.home()))

    def test_preset_home_is_reused_when_importing_tests_in_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as isolated_home:
            env = os.environ.copy()
            env["ALK_TEST_HOME"] = isolated_home
            env.pop("ALK_TESTS_REAL_HOME", None)
            result = _run_python_subprocess(
                "import os; import tests; print(os.environ['ALK_TEST_HOME']); print(os.environ['HOME'])",
                env,
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(result.stdout.splitlines(), [isolated_home, isolated_home])

    def test_preset_home_equal_to_real_home_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as real_home:
            env = os.environ.copy()
            env["ALK_TEST_HOME"] = real_home
            env["HOME"] = real_home
            env["USERPROFILE"] = real_home
            env.pop("ALK_TESTS_REAL_HOME", None)
            result = _run_python_subprocess(
                "import os; import tests; "
                "from pathlib import Path; "
                "print(os.environ['ALK_TEST_HOME']); "
                "print(os.environ['HOME']); "
                "print(Path(os.environ['HOME'], '.alk-tests-home').is_file())",
                env,
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            lines = result.stdout.splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0], lines[1])
            self.assertNotEqual(Path(lines[0]).resolve(), Path(real_home).resolve())
            self.assertEqual(lines[2], "True")

    def test_real_gitconfig_is_mirrored_and_seen_by_git(self) -> None:
        with tempfile.TemporaryDirectory() as real_home:
            Path(real_home, ".gitconfig").write_bytes(_GITCONFIG)
            result = _run_python_subprocess(
                "import os\n"
                "import subprocess\n"
                "import tests\n"
                "from pathlib import Path\n"
                "print(repr(Path(os.environ['ALK_TEST_HOME'], '.gitconfig').read_bytes()))\n"
                "print(subprocess.run(['git', 'config', '--global', 'core.autocrlf'], "
                "capture_output=True, text=True).stdout.strip())\n",
                _child_env(real_home),
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(result.stdout.splitlines(), [repr(_GITCONFIG), "false"])

    def test_real_xdg_git_config_is_mirrored(self) -> None:
        with tempfile.TemporaryDirectory() as real_home:
            xdg_config = Path(real_home, ".config", "git", "config")
            xdg_config.parent.mkdir(parents=True)
            xdg_config.write_bytes(_GITCONFIG)
            result = _run_python_subprocess(
                "import os\n"
                "import tests\n"
                "from pathlib import Path\n"
                "print(repr(Path(os.environ['ALK_TEST_HOME'], '.config', 'git', 'config').read_bytes()))\n",
                _child_env(real_home),
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(result.stdout.splitlines(), [repr(_GITCONFIG)])

    def test_preset_home_keeps_its_own_gitconfig(self) -> None:
        with tempfile.TemporaryDirectory() as real_home, tempfile.TemporaryDirectory() as preset_home:
            existing = b"[core]\n\tautocrlf = true\n"
            Path(real_home, ".gitconfig").write_bytes(_GITCONFIG)
            Path(preset_home, ".alk-tests-home").touch()
            Path(preset_home, ".gitconfig").write_bytes(existing)
            result = _run_python_subprocess(
                "import os\n"
                "import tests\n"
                "from pathlib import Path\n"
                "print(os.environ['ALK_TEST_HOME'])\n"
                "print(repr(Path(os.environ['HOME'], '.gitconfig').read_bytes()))\n",
                _child_env(real_home, ALK_TEST_HOME=preset_home),
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(result.stdout.splitlines(), [preset_home, repr(existing)])

    def test_no_real_gitconfig_creates_none(self) -> None:
        with tempfile.TemporaryDirectory() as real_home:
            result = _run_python_subprocess(
                "import os\n"
                "import tests\n"
                "from pathlib import Path\n"
                "home = Path(os.environ['ALK_TEST_HOME'])\n"
                "print(home.joinpath('.gitconfig').exists())\n"
                "print(home.joinpath('.config', 'git', 'config').exists())\n",
                _child_env(real_home),
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["False", "False"])

    @unittest.skipIf(
        os.environ.get("ALK_TESTS_REAL_HOME") == "1",
        "tests are using the real home directory",
    )
    def test_spawn_child_reuses_marked_parent_home(self) -> None:
        if "spawn" not in multiprocessing.get_all_start_methods():
            self.skipTest("spawn start method is unavailable")

        context = multiprocessing.get_context("spawn")
        result_queue = context.Queue()
        process = context.Process(target=_spawn_child_home, args=(result_queue,))
        process.start()
        process.join(timeout=20)
        try:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
                self.fail("spawned child did not finish")
            self.assertEqual(process.exitcode, 0)
            self.assertEqual(result_queue.get(timeout=5), os.environ["ALK_TEST_HOME"])
        finally:
            result_queue.close()

    def test_preset_inside_real_home_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as real_home:
            preset_home = Path(real_home, "tmp-sub-alk")
            preset_home.mkdir()
            env = os.environ.copy()
            env["ALK_TEST_HOME"] = str(preset_home)
            env["HOME"] = real_home
            env["USERPROFILE"] = real_home
            env.pop("ALK_TESTS_REAL_HOME", None)
            result = _run_python_subprocess(
                "import os\n"
                "import tests\n"
                "from pathlib import Path\n"
                "print(os.environ['ALK_TEST_HOME'])\n"
                "print(Path(os.environ['ALK_TEST_HOME'], '.alk-tests-home').is_file())\n",
                env,
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            lines = result.stdout.splitlines()
            self.assertEqual(len(lines), 2)
            self.assertNotEqual(Path(lines[0]).resolve(), preset_home.resolve())
            self.assertTrue(Path(lines[0]).name.startswith("alk-tests-home-"))
            self.assertEqual(lines[1], "True")
            self.assertFalse((preset_home / ".alk-tests-home").exists())

    def test_empty_preset_is_treated_as_unset(self) -> None:
        env = os.environ.copy()
        env["ALK_TEST_HOME"] = ""
        env.pop("ALK_TESTS_REAL_HOME", None)
        result = _run_python_subprocess(
            "import os\n"
            "import tests\n"
            "from pathlib import Path\n"
            "print(os.environ['ALK_TEST_HOME'])\n"
            "print(os.environ['HOME'])\n"
            "print(Path(os.environ['ALK_TEST_HOME'], '.alk-tests-home').is_file())\n",
            env,
        )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 3)
        child_home = Path(lines[0])
        self.assertEqual(lines[0], lines[1])
        self.assertNotEqual(lines[0], "")
        self.assertTrue(child_home.name.startswith("alk-tests-home-"))
        self.assertNotEqual(child_home.resolve(), Path(tempfile.gettempdir()).resolve())
        self.assertEqual(lines[2], "True")

    def test_windows_expanduser_uses_isolated_userprofile(self) -> None:
        isolated_home = os.environ.get("ALK_TEST_HOME", str(Path.home()))

        with unittest.mock.patch.dict(
            os.environ,
            {"USERPROFILE": isolated_home, "HOME": "/elsewhere"},
            clear=True,
        ):
            self.assertEqual(ntpath.expanduser("~"), isolated_home)

    @unittest.skipIf(
        os.environ.get("ALK_TESTS_REAL_HOME") == "1",
        "tests are using the real home directory",
    )
    def test_marker_file_exists_in_isolated_home(self) -> None:
        self.assertTrue(Path(os.environ["ALK_TEST_HOME"], ".alk-tests-home").is_file())

    @unittest.skipIf(
        os.environ.get("ALK_TESTS_REAL_HOME") == "1",
        "tests are using the real home directory",
    )
    @unittest.skipIf(os.name == "nt", "os.fork() is unavailable on Windows")
    def test_fork_child_exit_keeps_isolated_home(self) -> None:
        result = _run_python_subprocess(
            "import os\n"
            "import sys\n"
            "import tests\n"
            "pid = os.fork()\n"
            "if pid == 0:\n"
            "    sys.exit(0)\n"
            "_, status = os.waitpid(pid, 0)\n"
            "print(os.waitstatus_to_exitcode(status))\n"
            "print(os.path.isdir(os.environ['ALK_TEST_HOME']))\n",
            os.environ.copy(),
        )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["0", "True"])


if __name__ == "__main__":
    unittest.main()
