"""Whether the rows of a model's SQL fit in the table that its dbt contract created.

dbt creates the table of a model with an enforced contract with the contract's types, and
loads the rows of the model's SQL into it. A release check builds that table with no row, so
a value that is too large would first show in a production run. The columns the SQL itself
gives, beside the columns of the table, show it before. A view, and a table with no
contract, have the SQL's own types, so nothing differs there.
"""
from collections.abc import Sequence
from typing import NamedTuple

from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    LiveColumn,
    QueryColumn,
    TypeComparison,
)
from continuo_engine_contract.sizes import (  # type: ignore[import-untyped]
    LARGEST_DIGITS,
    ColumnType,
    Fit,
    Kind,
)

_NO_SIZE = {Kind.TEXT: "text with no size", Kind.NUMBER: "a number with no size"}


class Comparison(NamedTuple):
    """One sentence for each column whose values the table does not take as they are.

    A column of *refused* is too small for a value its SQL can give, by the sizes of both.
    A column of *warnings* gets values whose size is not known, or rounds them.
    """

    refused: list[str]
    warnings: list[str]


def compare(
    adapter: TypeComparison, table: str, given: Sequence[QueryColumn], built: Sequence[LiveColumn]
) -> Comparison:
    """What to say of *table*'s columns, *built* from the contract, for the columns its SQL has *given*.

    A column is matched by its exact name, else by its name in lower case. One that only one
    side has, or whose type is not compared, is left out.
    """
    found = Comparison([], [])
    by_name = {column.name: column for column in given}
    by_lower = {column.name.lower(): column for column in given}
    for column in built:
        source = by_name.get(column.name) or by_lower.get(column.name.lower())
        value = adapter.column_type(source.data_type) if source else None
        allowed = adapter.column_type(column.data_type)
        if value is None or allowed is None:
            continue
        fit = value.fit_in(allowed)
        if fit in (Fit.FITS, Fit.NOT_COMPARED):
            continue
        gives = _NO_SIZE[value.kind] if fit is Fit.SIZE_UNKNOWN else value
        said = (
            f"{table}.{column.name}: the SQL gives {gives}, the contract allows {allowed}. "
            f"{_what_to_do(value, allowed, fit, adapter.cast_cuts_text)}"
        )
        (found.refused if fit is Fit.TOO_LARGE else found.warnings).append(said)
    return found


def _what_to_do(value: ColumnType, allowed: ColumnType, fit: Fit, cast_cuts_text: bool) -> str:
    if fit is Fit.ROUNDED:
        return (f"Each value is rounded, without an error. Make the contract {value}, "
                f"or cast the column in the SQL to {allowed}.")
    if value.kind is Kind.TEXT:
        # A char with no size holds one character, so that size cannot be removed.
        if allowed.name == "char":
            larger = "a longer varchar" if value.size is None else f"varchar({value.size})"
            advice = f"Make the contract {larger}, or varchar with no size."
        else:
            advice = f"Make the size in the contract {value.size or 'bigger'}, or remove the size."
        return advice + (" Do not cast: a cast cuts long values without an error." if cast_cuts_text else "")
    if fit is Fit.SIZE_UNKNOWN:
        decimals = allowed.decimals if value.decimals is None else value.decimals
        return f"Write decimal({LARGEST_DIGITS},{decimals}) in the contract."
    return f"Make the contract {value}."
