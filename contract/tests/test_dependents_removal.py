"""``DependentsRemoval.drop_dependents``: the rule every late-binding adapter's drop follows.

The template method lists the table's dependents once, drops each requested
object the listing holds (deepest first) through the engine's
``_drop_dependent``, and skips every other entry. The adapter below scripts the
listing and records each drop, so the rule is checked without an engine; the
conformance suite checks the same rule against each real one.
"""
import pytest

from continuo_engine_contract.port import Dependent, Dependents, DependentsRemoval


class _ScriptedRemoval(DependentsRemoval):
    """Lists *listed* for every table; records each drop and raises for the names in *fail*."""

    def __init__(self, listed, fail=()):
        self.listed = tuple(listed)
        self.fail = set(fail)
        self.listing_calls = []
        self.drops = []

    def dependents(self, schema, table):
        self.listing_calls.append((schema, table))
        return Dependents(self.listed, "best_effort")

    def _drop_dependent(self, dependent):
        self.drops.append(f"{dependent.schema}.{dependent.name}")
        if dependent.name in self.fail:
            raise RuntimeError(f"cannot drop {dependent.name}")


def view(schema, name, depth):
    return Dependent(schema, name, "view", "", depth)


def names(dependents):
    return [f"{d.schema}.{d.name}" for d in dependents]


def test_drops_the_requested_objects_deepest_first():
    adapter = _ScriptedRemoval([view("s", "v1", 1), view("s", "v2", 2), view("r", "v3", 3)])
    result = adapter.drop_dependents("s", "seed", ["s.v1", "r.v3", "s.v2"])
    assert adapter.listing_calls == [("s", "seed")]
    assert adapter.drops == ["r.v3", "s.v2", "s.v1"]
    assert names(result.dropped) == ["r.v3", "s.v2", "s.v1"]
    assert result.failed == ()
    assert result.skipped == ()


def test_skips_an_entry_the_listing_does_not_hold_and_never_drops_it():
    adapter = _ScriptedRemoval([view("s", "v1", 1)])
    result = adapter.drop_dependents("s", "seed", ["s.unrelated", "s.v1", "other.v1"])
    assert adapter.drops == ["s.v1"]
    assert names(result.dropped) == ["s.v1"]
    assert result.skipped == ("s.unrelated", "other.v1")


def test_a_failed_drop_is_reported_and_every_other_object_is_still_dropped():
    adapter = _ScriptedRemoval(
        [view("s", "v1", 1), view("s", "v2", 2), view("s", "v3", 3)], fail={"v2"}
    )
    result = adapter.drop_dependents("s", "seed", ["s.v1", "s.v2", "s.v3"])
    assert adapter.drops == ["s.v3", "s.v2", "s.v1"]
    assert names(result.dropped) == ["s.v3", "s.v1"]
    assert [(f.dependent.name, str(f.error)) for f in result.failed] == [("v2", "cannot drop v2")]


def test_entries_match_trimmed_and_in_any_case_and_a_repeated_entry_counts_once():
    adapter = _ScriptedRemoval([view("Sales", "Big_View", 1)])
    result = adapter.drop_dependents(
        "sales", "seed", [" sales.big_view ", "SALES.BIG_VIEW", "s.gone", "S.GONE"]
    )
    assert adapter.drops == ["Sales.Big_View"]
    assert result.skipped == ("s.gone",)


def test_no_entries_lists_and_drops_nothing():
    adapter = _ScriptedRemoval([view("s", "v1", 1)])
    result = adapter.drop_dependents("s", "seed", [])
    assert adapter.listing_calls == []
    assert (result.dropped, result.failed, result.skipped) == ((), (), ())


def test_a_listing_that_raises_propagates_and_nothing_is_dropped():
    class _BrokenListing(_ScriptedRemoval):
        def dependents(self, schema, table):
            raise RuntimeError("catalog unavailable")

    adapter = _BrokenListing([view("s", "v1", 1)])
    with pytest.raises(RuntimeError, match="catalog unavailable"):
        adapter.drop_dependents("s", "seed", ["s.v1"])
    assert adapter.drops == []


def test_an_adapter_without_its_engine_drop_cannot_be_instantiated():
    class _NoDrop(DependentsRemoval):
        def dependents(self, schema, table):
            return Dependents((), "best_effort")

    with pytest.raises(TypeError, match="_drop_dependent"):
        _NoDrop()
