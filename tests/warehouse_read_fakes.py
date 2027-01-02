"""A fake warehouse adapter and a runner for the warehouse ops' unit tests.

The ops ``warehouse_check``, ``tables_exist``, ``check_seed``,
``write_empty_sql``, ``copy_if_exists``, ``read_columns``, ``script_types``, ``dependents_check``,
``probe_views`` and ``drop_dependents`` each take an ``env`` and a ``discover``
callable, print one result block and return an exit code; :func:`run_op` drives
one of them against :func:`adapter_class` and returns what it printed.
"""
import contextlib
import io
import json
from types import SimpleNamespace

from continuo_engine_contract import result
from continuo_engine_contract.port import DependentsIntrospection, DependentsRemoval

UNSET = object()


def adapter_class(drop_semantics, *, listing=None, capability=True, connect_error=None,
                   listing_error=None, broken_views=(), required_env=(), removal=False,
                   drop_errors=None, fetch_error=None):
    """A stand-in for the discovered adapter class; ``cls.state`` records what ran.

    ``drop_semantics=UNSET`` declares none. Without ``capability`` the class does
    not subclass ``DependentsIntrospection``. With ``removal`` it subclasses
    ``DependentsRemoval``, so ``drop_dependents`` is the contract's own; each drop
    is recorded in ``state.dropped`` as ``"<schema>.<name>"``, and a name in
    *drop_errors* raises the exception it maps to. Every ``fetch`` raises
    *fetch_error* when it is set.
    """
    state = SimpleNamespace(from_env_calls=0, listing_calls=[], fetched=[], closed=0, dropped=[])
    bases = (DependentsRemoval,) if removal else (DependentsIntrospection,) if capability else ()

    class _Adapter(*bases):
        @classmethod
        def required_env(cls):
            return list(required_env)

        @classmethod
        def from_env(cls):
            state.from_env_calls += 1
            if connect_error is not None:
                raise connect_error
            return cls()

        def dependents(self, schema, table):
            state.listing_calls.append((schema, table))
            if listing_error is not None:
                raise listing_error
            return listing

        def fetch(self, sql):
            state.fetched.append(sql)
            if fetch_error is not None:
                raise fetch_error
            for view in broken_views:
                if f'."{view}" ' in sql:
                    raise RuntimeError(f"relation {view} does not exist")
            return None

        def _drop_dependent(self, dependent):
            state.dropped.append(f"{dependent.schema}.{dependent.name}")
            if dependent.name in (drop_errors or {}):
                raise drop_errors[dependent.name]

        def close(self):
            state.closed += 1

    if drop_semantics is not UNSET:
        _Adapter.drop_semantics = drop_semantics
    _Adapter.state = state
    return _Adapter


def run_op(run, env, cls=None, *, discover=None):
    """Run the op function *run* with *env* and a discovery of *cls*; return ``(exit_code, block)``.

    *discover*, when given, replaces the discovery of *cls* (for a discovery that
    fails). Asserts stdout holds the block and nothing else, and that its body
    parses as JSON.
    """
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = run(dict(env), discover=discover or (lambda: ("fake", cls)))
    lines = out.getvalue().splitlines()
    assert len(lines) == 3, f"stdout holds more than the one block: {out.getvalue()!r}"
    assert lines[0] == result.SENTINEL_BEGIN and lines[2] == result.SENTINEL_END
    return code, json.loads(lines[1])


def with_env(env, **changes):
    """*env* with *changes* applied; a change to ``None`` removes the variable."""
    merged = {**env, **changes}
    return {k: v for k, v in merged.items() if v is not None}
