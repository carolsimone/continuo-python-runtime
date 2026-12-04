"""The rewrite writes, byte for byte, the SQL of continuo's candidate-SQL cases.

fixtures/continuo_candidate_sql_cases.json is a copy of continuo's
topology-controller/tests/fixtures/candidate_sql_cases.json. For every dbt node of
topology-controller's test releases, and every read of a release's Python nodes, it holds the
node's compiled SQL or the read, the table list a validation pod is given for it, and the SQL
that points those tables at the candidate schema, as topology-controller's own rewrite printed
it. Given the same SQL and list, the rewrite in
the pod must print that same SQL.
"""
import json
from pathlib import Path

import pytest

from continuo_python_runtime.validation.candidate_sql import move_to_candidate_schema

_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "continuo_candidate_sql_cases.json").read_text(encoding="utf-8")
)["cases"]


@pytest.mark.parametrize("case", _CASES, ids=[f'{c["release"]}:{c["unique_id"]}' for c in _CASES])
def test_the_rewrite_writes_the_sql_topology_controller_wrote(case: dict) -> None:
    tables = [(schema, table) for schema, table in case["tables"]]
    out = move_to_candidate_schema(
        case["compiled_sql"], tables, case["candidate_schema"], engine=case["engine"]
    )
    assert out == case["rewritten_sql"]
