"""Session cleanup must remove test abuse records even after a pool is closed."""

from contextlib import contextmanager

from catix.db import pg
from tests.conftest import clean_abuse_rows


def test_abuse_cleanup_reopens_a_pool_closed_by_a_test(monkeypatch):
    """Regression from review: closing a used pool must not skip session cleanup."""
    records = {"abuse_log": {"max:999001234"}, "abuse_state": {"max:999001234"}}
    pools = []

    class Pool:
        def __init__(self):
            self.closed = False
            pools.append(self)

        @contextmanager
        def connection(self):
            yield self

        def execute(self, query):
            table = query.split()[2]
            records[table].discard("max:999001234")

        def close(self):
            self.closed = True

    def pool():
        if pg._pool is None:
            monkeypatch.setattr(pg, "_pool", Pool())
        return pg._pool

    monkeypatch.setattr(pg, "_pool", None)
    monkeypatch.setattr(pg, "pool", pool)
    fixture = getattr(clean_abuse_rows, "__wrapped__")()
    next(fixture)
    with pg.connection():
        pass
    pg.close()
    next(fixture, None)

    assert records == {"abuse_log": set(), "abuse_state": set()}
    assert len(pools) == 2 and all(pool.closed for pool in pools)
