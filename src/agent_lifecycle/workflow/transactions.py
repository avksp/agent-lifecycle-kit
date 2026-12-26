"""One reentrant transaction boundary for workflow API and CLI mutations."""

from __future__ import annotations

import hashlib
import os
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import ParamSpec, TypeVar

from agent_lifecycle.contracts.errors import LifecycleError
from agent_lifecycle.contracts.process_lock import (
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    exclusive_process_lock,
    workflow_directory_lock,
)
from agent_lifecycle.contracts.workflow_state_authority import workflow_authority_operation

_P = ParamSpec("_P")
_R = TypeVar("_R")


@dataclass(slots=True)
class _Ownership:
    pid: int
    thread: int
    target: str
    held: bool = True


_ACTIVE: ContextVar[_Ownership | None] = ContextVar("alk_workflow_transactions", default=None)


def workflow_transaction(operation: Callable[_P, _R]) -> Callable[_P, _R]:
    """Lock before any state load and retain the lock through all nested work."""

    @wraps(operation)
    def serialized(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        state_path = kwargs.get("state_path", args[0] if args else None)
        with workflow_transaction_context(state_path):
            return operation(*args, **kwargs)

    return serialized


@contextmanager
def workflow_transaction_context(state_path: object, *, creation_root: Path | None = None) -> Iterator[None]:
    """Share the same lock after pure initialization input validation."""
    if not isinstance(state_path, Path):
        raise LifecycleError("workflow-state-path-invalid", "workflow mutation requires a Path")
    canonical = state_path.resolve()
    # Case/Unicode aliases share one lock even on insensitive filesystems.
    # On sensitive filesystems this only conservatively serializes more paths.
    identity = unicodedata.normalize("NFC", canonical.as_posix()).casefold()
    owner = _Ownership(os.getpid(), threading.get_ident(), canonical.as_posix())
    active = _ACTIVE.get()
    if active is not None and active.held and active.pid == owner.pid and active.thread == owner.thread:
        if active.target != owner.target:
            raise LifecycleError("workflow-storage-invalid", "Nested transaction requires the same state path")
        yield
        return
    name_digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    lock_path = Path.home().resolve() / ".agent-lifecycle-kit" / "workflow-locks" / f"{name_digest}.lock"
    deadline = time.monotonic() + DEFAULT_LOCK_TIMEOUT_SECONDS
    if os.name == "nt":
        from agent_lifecycle.contracts.windows_workflow_mutex import windows_workflow_mutex

        shared = windows_workflow_mutex(name_digest, deadline)
    elif os.name == "posix":
        shared = workflow_directory_lock(canonical.parent, deadline)
    else:
        raise LifecycleError("process-lock-unsupported", "workflow locking is unsupported")
    # Keep the profile lock for older clients sharing this home.
    with shared, exclusive_process_lock(lock_path, timeout_seconds=max(0.0, deadline - time.monotonic())):
        token = _ACTIVE.set(owner)
        try:
            with workflow_authority_operation(state_path, allow_missing=True, creation_root=creation_root):
                yield
        finally:
            # A copied context retains this object after the original token is reset.
            owner.held = False
            _ACTIVE.reset(token)
