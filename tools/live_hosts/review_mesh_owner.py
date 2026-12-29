"""Single-assignment custody in a trusted private host scope, outside reviewer access.

The host supplies a stable, exclusive root and current access checks. It must
never recreate a lost scope as a new run. Native jobs retain stdout/process
evidence and the journal retains charges. Only adapter pins and the raw export
are captured here. Uncertain starts are never reissued.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from tools.live_hosts.review_mesh_runner import Key, Observation, Saved, Start

from agent_lifecycle.contracts import LifecycleError, canonical_bytes
from agent_lifecycle.contracts.authority_io import (
    create_authority_bytes,
    create_authority_directory,
    read_authority_bytes,
)
from agent_lifecycle.contracts.canonical import (
    MAX_JSON_INPUT_BYTES,
    load_json_object,
    prepare_json_object,
    require_private_file,
)


class Capture(NamedTuple):
    pins: bytes
    export: bytes


def _require(ok: bool) -> None:
    if not ok:
        raise LifecycleError("review-custody-unavailable", "Missing or conflicting review custody")


@dataclass
class FileOwner:
    """Bind one approved assignment. Dispatch must recheck native admission;
    restore validates the captured bytes against the original job and journal.
    """

    root: Path
    key: Key
    wire: bytes
    access: Callable[[], bool]
    admit: Callable[[], bool]
    dispatch: Callable[[bytes], Capture]
    restore: Callable[[Capture], Observation]

    def _scope(self, key: Key) -> Path:
        _require(
            key == self.key
            and self.access() is True
            and self.root.is_absolute()
            and re.fullmatch("[0-9a-f]{64}", key.assignment) is not None
        )
        return self.root / key.assignment

    def _read(self, path: Path) -> bytes:
        data = read_authority_bytes(path, root=self.root, max_bytes=MAX_JSON_INPUT_BYTES)
        require_private_file(path)
        return data

    def _binding(self) -> bytes:
        return canonical_bytes(self.key._asdict())

    def _existing(self, scope: Path) -> Saved:
        try:
            _require(self._read(scope / "claim") == self._binding())
            capture = Capture(self._read(scope / "capture/pins"), self._read(scope / "capture/export"))
            _require(self._read(scope / "started") == self._binding())
        except FileNotFoundError:
            raise LifecycleError("review-start-uncertain", "Original capture unavailable") from None
        observation = self.restore(capture)
        try:
            result = self._read(scope / "import/result")
        except FileNotFoundError:
            result = None
        if result is not None:
            _require(prepare_json_object(load_json_object(result)) == result)
        return Saved(self.key, observation, result)

    def acquire(self, key: Key) -> Start | Saved:
        scope = self._scope(key)
        try:
            self._read(scope / "claim")
        except FileNotFoundError:
            _require(self.admit() is True)
            try:
                create_authority_directory(scope, {"claim": self._binding()}, root=self.root)
                return Start(key, self._invoke)
            except LifecycleError as exc:
                if exc.code != "authority-directory-exists":
                    raise
        return self._existing(scope)

    def _invoke(self, wire: bytes) -> Observation:
        scope = self._scope(self.key)
        _require(wire == self.wire and self._read(scope / "claim") == self._binding() and self.admit() is True)
        try:
            create_authority_bytes(scope / "started", self._binding(), root=self.root, private=True)
        except FileExistsError:
            raise LifecycleError("review-start-uncertain", "Start already consumed") from None
        capture = self.dispatch(wire)
        _require(
            type(capture) is Capture and all(type(x) is bytes and 0 < len(x) <= MAX_JSON_INPUT_BYTES for x in capture)
        )
        create_authority_directory(scope / "capture", capture._asdict(), root=self.root)
        self._scope(self.key)
        return self.restore(capture)

    def publish(self, key: Key, observation: Observation, result: bytes) -> None:
        scope = self._scope(key)
        _require(prepare_json_object(load_json_object(result)) == result)
        _require(self._existing(scope).observation == observation)
        try:
            create_authority_directory(scope / "import", {"result": result}, root=self.root)
        except LifecycleError as exc:
            if exc.code != "authority-directory-exists":
                raise
            _require(self._read(scope / "import/result") == result)
