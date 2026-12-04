"""The rewrite writes the SQL continuo's topology-controller wrote for validation, byte for byte.

Until the rewrite moved into this runtime, continuo's topology-controller pointed each node's
compiled SQL at the candidate schema and stored the result for the validation Job.
fixtures/continuo_candidate_sql_cases.json holds, for every dbt node of continuo's
topology-controller test releases, the node's compiled SQL, the table list a validation pod is
given for it and the SQL topology-controller wrote (continuo's
topology-controller/tests/fixtures/candidate_sql_cases.json). Given the same SQL and list, the
rewrite in the pod must write that same SQL.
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
