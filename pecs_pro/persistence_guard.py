"""Strict no-write control for PECS operations.

PECS distinguishes two read-only concepts:

* EVIDENCE_READ_ONLY — the operation does not mutate evidence, ranking or
  authority, but diagnostic persistence (forensic record, telemetry) may occur.
  This is the default ``validation_state: read_only`` behaviour.
* STRICT_NO_WRITE — the operation performs no filesystem persistence at all:
  no forensic record, no telemetry, no temporary file, no backup.

The guard is process-local and opt-in. It requires no environment variable and
does not change default behaviour.
"""
from __future__ import annotations

import functools
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator, TypeVar

_F = TypeVar("_F", bound=Callable[..., Any])

_PERSISTENCE_DISABLED: ContextVar[bool] = ContextVar(
    "pecs_persistence_disabled", default=False
)


def persistence_disabled() -> bool:
    """True while a strict no-write operation is executing."""
    return bool(_PERSISTENCE_DISABLED.get())


@contextmanager
def strict_no_write() -> Iterator[None]:
    """Suppress all PECS filesystem persistence for the enclosed operation."""
    token = _PERSISTENCE_DISABLED.set(True)
    try:
        yield
    finally:
        _PERSISTENCE_DISABLED.reset(token)


def no_write_guarded(func: _F) -> _F:
    """Wrap a callable so ``no_write=True`` runs it under :func:`strict_no_write`."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("no_write"):
            with strict_no_write():
                return func(*args, **kwargs)
        return func(*args, **kwargs)

    return wrapper  # type: ignore[return-value]
