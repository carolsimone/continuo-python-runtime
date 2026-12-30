"""What the modules of a load need of the adapter's cursor, and which of its errors another session causes."""
from __future__ import annotations

from typing import Any, Protocol

from psycopg2 import errors as pg_errors  # type: ignore[import-untyped]


class Cursor(Protocol):
    """A cursor inside an open transaction, whose queries are reported (``adapter._TimedCursor``)."""

    def execute(self, query: Any, *params: Any) -> None:
        """Send one statement."""

    def ask(self, query: Any, *params: Any) -> list[tuple[Any, ...]]:
        """The rows of a question to the engine itself, such as its catalog."""


def held_by_another(exc: BaseException) -> bool:
    """Whether *exc* says that another session holds or has just changed what a statement needs.

    The same statement can succeed later. Postgres has no error code of its own
    for a catalog row that another session changed, only the text.
    """
    return isinstance(exc, (pg_errors.LockNotAvailable, pg_errors.DeadlockDetected)) or (
        isinstance(exc, pg_errors.InternalError_) and "concurrently" in str(exc)
    )
