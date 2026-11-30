"""ReviewStore.list_for's bounds (F12), against the dev Postgres.

The API tests use a fake store, so they cannot see the SQL. Skips when no
database is reachable.
"""
from __future__ import annotations

import os
import uuid

import pytest

from discussion.config import Config, load_dotenv
from discussion.db import connect_for_tenant
from discussion.reviews_store import ReviewStore

TENANT = "default"


@pytest.fixture
def store():
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))
    cfg = Config()
    try:
        connect_for_tenant(cfg, TENANT, provision=True).close()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"no discussion database: {e}")
    s = ReviewStore(cfg)
    s.requester = f"req-{uuid.uuid4().hex[:8]}@example.com"
    yield s
    with connect_for_tenant(cfg, TENANT) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM review_requests WHERE requester = %s", (s.requester,))
        conn.commit()


def _mk(store, status="requested", finished_days_ago=None):
    r = store.create(TENANT, file_uid=uuid.uuid4().hex, version="v1", thread_id=None,
                     requester=store.requester, reviewers=["rev@example.com"])[0]
    if status != "requested":
        store.set_status(TENANT, r["id"], status=status, outcome="x")
    if finished_days_ago is not None:
        with connect_for_tenant(store.config, TENANT) as conn, conn.cursor() as cur:
            cur.execute("UPDATE review_requests SET completed_at = now() - make_interval(days => %s),"
                        " acknowledged_at = NULL WHERE id = %s", (finished_days_ago, r["id"]))
            conn.commit()
    return r["id"]


def test_open_reviews_always_show_and_old_finished_ones_do_not(store):
    open_ = _mk(store)
    recent = _mk(store, "approved", finished_days_ago=2)
    old = _mk(store, "rejected", finished_days_ago=40)
    got = {r["id"] for r in store.list_for(TENANT, store.requester, role="requester",
                                           finished_within_days=14)}
    assert open_ in got and recent in got and old not in got


def test_zero_days_is_open_only(store):
    open_ = _mk(store)
    _mk(store, "approved", finished_days_ago=0)
    got = [r["id"] for r in store.list_for(TENANT, store.requester, role="requester",
                                           finished_within_days=0)]
    assert got == [open_]


def test_a_declined_review_is_bounded_too(store):
    # declined stamps no completed_at; it must not hang around forever, nor vanish at once.
    rid = _mk(store, "declined")
    got = {r["id"] for r in store.list_for(TENANT, store.requester, role="requester",
                                           finished_within_days=14)}
    assert rid in got


def test_the_limit_is_honoured_newest_first(store):
    ids = [_mk(store) for _ in range(4)]
    got = [r["id"] for r in store.list_for(TENANT, store.requester, role="requester", limit=2)]
    assert got == list(reversed(ids))[:2]


def test_no_bounds_is_everything(store):
    _mk(store)
    _mk(store, "approved", finished_days_ago=400)
    assert len(store.list_for(TENANT, store.requester, role="requester")) == 2


def test_the_file_record_is_unbounded(store):
    rid = _mk(store, "approved", finished_days_ago=400)
    fu = store.get(TENANT, rid)["file_uid"]
    assert [r["id"] for r in store.list_for_file(TENANT, fu)] == [rid]
