"""shape_diff: the live table against the declared output columns."""
from continuo_engine_contract.port import LiveColumn

from continuo_python_runtime.contract.model import Column
from continuo_python_runtime.shape import NullabilityDiff, ShapeDiff, shape_diff

DECLARED = (
    Column("rate_date", "DATE", nullable=False),
    Column("base", "VARCHAR(3)", nullable=False),
    Column("rate", "DECIMAL(12,6)"),
)


def test_a_matching_table_has_no_difference():
    diff = shape_diff(
        DECLARED, [LiveColumn("rate_date", False, "date"), LiveColumn("base", False, "varchar"), LiveColumn("rate", True, "double")]
    )
    assert not diff
    assert diff == ShapeDiff()


def test_column_order_is_ignored():
    live = [LiveColumn("rate", True, "double"), LiveColumn("base", False, "varchar"), LiveColumn("rate_date", False, "date")]
    assert not shape_diff(DECLARED, live)


def test_names_compare_case_insensitively():
    live = [LiveColumn("RATE_DATE", False, "date"), LiveColumn("Base", False, "varchar"), LiveColumn("rate", True, "double")]
    assert not shape_diff(DECLARED, live)


def test_missing_unexpected_and_nullability_are_all_reported():
    diff = shape_diff(
        DECLARED,
        [LiveColumn("rate_date", True, "date"), LiveColumn("base", False, "varchar"), LiveColumn("old_rate", True, "double")],
    )
    assert diff.missing == ("rate",)
    assert diff.unexpected == ("old_rate",)
    assert diff.nullability == (NullabilityDiff("rate_date", declared=False, live=True),)
    assert diff


def test_the_exact_spelling_is_paired_first():
    declared = (Column("Rate", "BIGINT", nullable=False), Column("rate", "BIGINT"))
    assert not shape_diff(declared, [LiveColumn("rate", True, "double"), LiveColumn("Rate", False, "double")])


def test_the_message_names_every_difference_and_the_remedy():
    diff = ShapeDiff(
        missing=("rate",),
        unexpected=("old_rate",),
        nullability=(NullabilityDiff("rate_date", declared=False, live=True),),
    )
    assert diff.message("fx.fx_rates") == (
        "table fx.fx_rates does not match the contract's output_columns: "
        "missing column(s) ['rate']; unexpected column(s) ['old_rate']; "
        "column rate_date is nullable: true in the table but nullable: false in the contract. "
        "An append or upsert table keeps its columns with its rows, and no run changes them: "
        "change the table to match the contract, or write to a new table under a new contract"
    )
