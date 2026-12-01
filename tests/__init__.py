"""Isolate the test suite from the real home directory.

ALK process locks live under ``Path.home()/.agent-lifecycle-kit/workflow-locks/``.
Every test with a temporary state path would otherwise leave a lock file in the
real home forever, and sandboxed workers cannot write there at all. Importing
the ``tests`` package points ``HOME`` (and ``USERPROFILE`` on Windows) at a
private temporary directory for both pytest and unittest discovery.

The real home's global git configuration is carried over before the switch:
CI runs ``git config --global core.autocrlf false`` before the tests start, and a
hidden ``.gitconfig`` would make git fall back to the platform default (``true``
on Windows), so checked-out bytes would no longer match the stored blobs.

Opt out with ``ALK_TESTS_REAL_HOME=1``; preset a directory with ``ALK_TEST_HOME``.
"""

import atexit
import os
import shutil
import tempfile
import time
from pathlib import Path

_HOME_PREFIX = "alk-tests-home-"
_MARKER_FILE = ".alk-tests-home"
_STALE_HOME_AGE_SECONDS = 24 * 60 * 60
_GIT_CONFIG_LOCATIONS = (Path(".gitconfig"), Path(".config") / "git" / "config")


def _remove_created_home(path: str, creator_pid: int) -> None:
    if os.getpid() == creator_pid:
        shutil.rmtree(path, ignore_errors=True)


def _sweep_stale_homes(keep: str | None = None) -> None:
    """Remove this suite's leaked homes older than a day; never follow symlinks."""
    try:
        cutoff = time.time() - _STALE_HOME_AGE_SECONDS
        with os.scandir(tempfile.gettempdir()) as entries:
            for entry in entries:
                if not entry.name.startswith(_HOME_PREFIX) or entry.path == keep:
                    continue
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                    if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                        continue
                    shutil.rmtree(entry.path, ignore_errors=True)
                except OSError:
                    continue
    except OSError:
        pass


def _prepare_reusable_home(candidate: Path, real_home: Path) -> bool:
    """Accept a preset directory only if it is ours or empty and never inside the real home."""
    try:
        if not candidate.is_dir():
            return False
        marker = candidate / _MARKER_FILE
        if marker.is_file():
            return True  # created by this suite (possibly by a parent process)
        resolved = candidate.resolve()
        if resolved == real_home or resolved.is_relative_to(real_home):
            return False
        if any(candidate.iterdir()):
            return False
        marker.touch(exist_ok=True)
    except OSError:
        return False
    return True


def _create_isolated_home() -> str:
    isolated_home = tempfile.mkdtemp(prefix=_HOME_PREFIX)
    Path(isolated_home, _MARKER_FILE).touch()
    atexit.register(_remove_created_home, isolated_home, os.getpid())
    return isolated_home


def _mirror_git_config_file(source: Path, target: Path) -> None:
    """Copy one global git configuration file as a regular file; keep whatever the isolated home already has."""
    if not (source.is_file() or source.is_symlink()):
        return
    if target.exists() or target.is_symlink():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_symlink():
        target.write_bytes(source.read_bytes())
    else:
        shutil.copy2(source, target)


def _mirror_git_config(real_home: Path, isolated_home: Path) -> None:
    """Carry the real home's git configuration into the isolated home; best effort, like the sweep."""
    for location in _GIT_CONFIG_LOCATIONS:
        try:
            _mirror_git_config_file(real_home / location, isolated_home / location)
        except OSError:
            continue


if os.environ.get("ALK_TESTS_REAL_HOME") != "1":
    real_home = Path.home().resolve()
    isolated_home = os.environ.get("ALK_TEST_HOME") or None
    _sweep_stale_homes(keep=isolated_home)
    if isolated_home is not None and not _prepare_reusable_home(Path(isolated_home), real_home):
        isolated_home = None
    if isolated_home is None:
        isolated_home = _create_isolated_home()
    _mirror_git_config(real_home, Path(isolated_home))
    os.environ["ALK_TEST_HOME"] = isolated_home
    os.environ["HOME"] = isolated_home
    if os.name == "nt" or "USERPROFILE" in os.environ:
        os.environ["USERPROFILE"] = isolated_home
