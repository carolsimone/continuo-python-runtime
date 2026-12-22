"""How an adapter reports the queries it sends: ``timed_query`` and the listener that hears them."""
import threading
import time

import pytest

from continuo_engine_contract.queries import (
    TimedQuery,
    listening_to_queries,
    query_kind,
    timed_query,
)


def test_a_listener_hears_one_query_from_sent_to_last_row_back():
    heard: list[TimedQuery] = []
    before = time.time_ns()
    with listening_to_queries(heard.append):
        with timed_query("INSERT", system="postgresql", table="analytics.orders") as answer:
            time.sleep(0.02)
            answer.rows = 3
    (query,) = heard
    assert (query.system, query.kind, query.table, query.rows, query.failed) == (
        "postgresql", "INSERT", "analytics.orders", 3, False,
    )
    assert before <= query.sent_at <= time.time_ns()
    assert query.answered_at - query.sent_at >= 20_000_000


def test_the_table_and_the_rows_are_none_when_the_adapter_does_not_know_them():
    heard: list[TimedQuery] = []
    with listening_to_queries(heard.append), timed_query("BEGIN", system="postgresql"):
        pass
    assert (heard[0].table, heard[0].rows) == (None, None)


def test_a_query_that_raises_is_heard_as_failed_and_its_error_reaches_the_caller():
    heard: list[TimedQuery] = []
    with listening_to_queries(heard.append):
        with pytest.raises(RuntimeError, match="syntax error"):
            with timed_query("SELECT", system="trino"):
                raise RuntimeError("syntax error")
    assert [(q.kind, q.failed, q.rows) for q in heard] == [("SELECT", True, None)]


def test_a_kind_outside_the_closed_list_is_heard_as_other():
    """The kind can never carry a piece of a statement, whatever an adapter passes."""
    heard: list[TimedQuery] = []
    with listening_to_queries(heard.append):
        with timed_query("SELECT name FROM customers WHERE ssn = '123'", system="trino"):
            pass
    assert heard[0].kind == "OTHER"


@pytest.mark.parametrize("statement,kind", [
    ("INSERT INTO t VALUES (1)", "INSERT"),
    ("\n  create table t (id int)", "CREATE"),
    ("COMMIT", "COMMIT"),
    ("TRUNCATE t", "TRUNCATE"),
    ("-- a comment\nSELECT 1", "OTHER"),
    ("customer_names", "OTHER"),
    ("SELECTED", "OTHER"),
    ("", "OTHER"),
])
def test_query_kind_is_the_statements_first_word_when_the_closed_list_holds_it(statement, kind):
    assert query_kind(statement) == kind


def test_with_no_listener_a_query_runs_unheard():
    with timed_query("SELECT", system="trino") as answer:
        answer.rows = 1


def test_a_listener_hears_nothing_once_it_stopped_listening():
    heard: list[TimedQuery] = []
    with listening_to_queries(heard.append):
        query = timed_query("SELECT", system="trino")
        query.__enter__()
    query.__exit__(None, None, None)
    with timed_query("SELECT", system="trino"):
        pass
    assert heard == []


def test_a_query_sent_under_one_listener_is_never_heard_by_the_next():
    """A thread's query may outlive the run that sent it; the next run's telemetry must not hold it."""
    first: list[TimedQuery] = []
    second: list[TimedQuery] = []
    with listening_to_queries(first.append):
        query = timed_query("SELECT", system="trino")
        query.__enter__()
    with listening_to_queries(second.append):
        query.__exit__(None, None, None)
    assert (first, second) == ([], [])


def test_a_query_is_heard_by_the_listener_it_was_sent_under_when_another_joined_since():
    outer: list[TimedQuery] = []
    inner: list[TimedQuery] = []
    with listening_to_queries(outer.append):
        query = timed_query("SELECT", system="trino")
        query.__enter__()
        with listening_to_queries(inner.append):
            query.__exit__(None, None, None)
    assert ([q.kind for q in outer], inner) == (["SELECT"], [])


def test_the_outer_listener_hears_again_once_the_inner_one_stopped():
    outer: list[TimedQuery] = []
    inner: list[TimedQuery] = []
    with listening_to_queries(outer.append):
        with listening_to_queries(inner.append), timed_query("INSERT", system="trino"):
            pass
        with timed_query("SELECT", system="trino"):
            pass
    assert ([q.kind for q in outer], [q.kind for q in inner]) == (["SELECT"], ["INSERT"])


def test_listeners_that_stop_in_the_order_they_started_neither_silence_nor_revive_each_other():
    """Two threads may each listen for a while, and the first to start may be the first to stop."""
    first: list[TimedQuery] = []
    second: list[TimedQuery] = []
    first_listens = listening_to_queries(first.append)
    second_listens = listening_to_queries(second.append)
    first_listens.__enter__()
    second_listens.__enter__()
    first_listens.__exit__(None, None, None)
    with timed_query("INSERT", system="trino"):
        pass
    second_listens.__exit__(None, None, None)
    with timed_query("SELECT", system="trino"):
        pass
    assert (first, [q.kind for q in second]) == ([], ["INSERT"])


def test_one_function_that_listens_twice_is_two_listeners():
    heard: list[TimedQuery] = []
    first_listens = listening_to_queries(heard.append)
    second_listens = listening_to_queries(heard.append)
    first_listens.__enter__()
    query = timed_query("SELECT", system="trino")
    query.__enter__()
    second_listens.__enter__()
    first_listens.__exit__(None, None, None)
    query.__exit__(None, None, None)
    assert heard == []
    second_listens.__exit__(None, None, None)


def test_a_listener_hears_the_queries_of_every_thread():
    """A node's script may read from threads of its own."""
    heard: list[TimedQuery] = []

    def read():
        with timed_query("SELECT", system="trino"):
            pass

    with listening_to_queries(heard.append):
        threads = [threading.Thread(target=read) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert [q.kind for q in heard] == ["SELECT"] * 4


def test_a_listener_that_raises_changes_nothing_for_the_query(caplog):
    def broken(query: TimedQuery) -> None:
        raise OSError("no space left on device")

    with listening_to_queries(broken):
        with timed_query("SELECT", system="trino") as answer:
            answer.rows = 1
    assert "no space left on device" in caplog.text
