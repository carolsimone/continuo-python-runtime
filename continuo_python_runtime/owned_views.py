"""The owned views, the ones the caller of a run manages, from the local file ``OWNED_VIEWS_PATH``.

A ``replace`` node's table is built again on every run. The views below it show
its new columns only when they are created again too, and an engine that cascades
(postgres) deletes them with the old table. The caller knows which of them it
owns and the SQL each is made from; it stages that list as a local file, and the
harness hands it to the adapter's ``load``.

The file holds a JSON array with one object per view, in any order::

    [{"schema": "analytics", "name": "daily_totals", "sql": "select ..."}]

``schema`` and ``name`` are spelled as the warehouse spells them and ``sql`` is
the view's query. A key the runtime does not know is ignored, so a newer caller
can run an older image.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from continuo_engine_contract.views import ViewDefinition  # type: ignore[import-untyped]

from continuo_python_runtime.errors import ContractError

OWNED_VIEWS_PATH = "OWNED_VIEWS_PATH"
_KEYS = ("schema", "name", "sql")


def load_owned_views(env: Mapping[str, str]) -> tuple[ViewDefinition, ...]:
    """The views of the file ``env`` names; none when the variable is unset or empty.

    Raises:
        ContractError: If the file cannot be read or does not hold the array
            described above. The caller stages the file it names, so a bad one
            is never taken for "no views": on postgres that would delete them.
    """
    path = env.get(OWNED_VIEWS_PATH)
    if not path:
        return ()
    try:
        with open(path, encoding="utf-8") as file:
            entries = json.load(file)
    except json.JSONDecodeError as exc:
        raise ContractError(f"{OWNED_VIEWS_PATH} {path!r} is not JSON: {exc}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ContractError(f"{OWNED_VIEWS_PATH} {path!r} cannot be read: {exc}") from exc
    if not isinstance(entries, list):
        raise ContractError(f"{OWNED_VIEWS_PATH} {path!r} must hold a JSON array of views")
    return tuple(_view(entry, f"{OWNED_VIEWS_PATH} {path!r} entry {n}") for n, entry in enumerate(entries, 1))


def _view(entry: Any, where: str) -> ViewDefinition:
    values = [entry.get(key) for key in _KEYS] if isinstance(entry, dict) else []
    if not values or not all(isinstance(value, str) and value for value in values):
        raise ContractError(f"{where} must be an object with the non-empty strings {', '.join(_KEYS)}")
    return ViewDefinition(*values)
