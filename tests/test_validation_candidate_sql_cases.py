"""The rewrite writes, byte for byte, the SQL of continuo's candidate-SQL cases.

fixtures/continuo_candidate_sql_cases.json is a copy of continuo's
release-controller/domain/release/testdata/candidate_sql_cases.json. For every dbt node of
topology-controller's test releases, and every read of a release's Python nodes, it holds the
node's compiled SQL or the read, the table list a validation pod is given for it, and that SQL
with the schema of those tables replaced by the candidate schema.
"""
import json
import re
from pathlib import Path

import pytest

from continuo_python_runtime.validation.candidate_sql import move_to_candidate_schema

_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "continuo_candidate_sql_cases.json").read_text(encoding="utf-8")
)["cases"]
_IDS = [f'{c["release"]}:{c["unique_id"]}' for c in _CASES]


@pytest.mark.parametrize("case", _CASES, ids=_IDS)
def test_the_rewrite_writes_the_sql_of_the_case(case: dict) -> None:
    tables = [(schema, table) for schema, table in case["tables"]]
    out = move_to_candidate_schema(
        case["compiled_sql"], tables, case["candidate_schema"], engine=case["engine"]
    )
    assert out == case["rewritten_sql"]


@pytest.mark.parametrize("case", _CASES, ids=_IDS)
def test_every_character_outside_the_replaced_names_is_the_compiled_sqls(case: dict) -> None:
    tables = [(schema, table) for schema, table in case["tables"]]
    out = move_to_candidate_schema(
        case["compiled_sql"], tables, case["candidate_schema"], engine=case["engine"]
    )
    kept = out.split(f'"{case["candidate_schema"]}"')
    schema = "|".join(f'"{re.escape(schema)}"|{re.escape(schema)}' for schema, _ in tables)
    assert re.fullmatch(f"(?i:{schema})".join(re.escape(text) for text in kept), case["compiled_sql"])
