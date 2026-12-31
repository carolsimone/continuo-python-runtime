"""The inputs of a node's SQL that the runner and the ops around a team's own dbt run share.

Each reader takes the environment it reads and raises ``ValueError`` naming the
variable, so a missing or malformed input reads as bad config, never as a
failure of the node.
"""
import json
from collections.abc import Mapping


def read_local_file(env: Mapping[str, str], name: str) -> str:
    """The UTF-8 text of the local file the env var *name* names, its line ends as they are.

    Raises ValueError, naming *name*, when it is unset or empty or the file cannot
    be read: the Job always stages the file, so a missing one is bad config.
    """
    path = env.get(name, "")
    if not path:
        raise ValueError(f"{name} is unset or empty")
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return f.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{name} {path!r} cannot be read: {exc}") from exc


def candidate_tables(env: Mapping[str, str]) -> list[tuple[str, str]]:
    """The upstreams to read from the candidate schema, from ``CANDIDATE_TABLES``.

    Raises ValueError, naming the env var, when it is unset or is not a JSON
    array of ``[schema, table]`` pairs of strings.
    """
    raw = env.get("CANDIDATE_TABLES")
    if raw is None:
        raise ValueError("CANDIDATE_TABLES is unset")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"CANDIDATE_TABLES is not JSON: {exc}") from exc
    if not isinstance(value, list) or not all(
        isinstance(pair, list) and len(pair) == 2 and all(isinstance(name, str) for name in pair)
        for pair in value
    ):
        raise ValueError("CANDIDATE_TABLES must be a JSON array of [schema, table] pairs of strings")
    return [(schema, table) for schema, table in value]
