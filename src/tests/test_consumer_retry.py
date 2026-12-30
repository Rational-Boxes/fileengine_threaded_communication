# Copyright (C) 2026 James Hickman
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Decision 6 (2026-12-30): the event consumer retries, and never drops.

Before: a failed handle() was logged and the entry ACKED anyway, and the
consumer read only '>' so an entry in flight when it died was never re-read.
Now an entry is acked only after it was handled; the consumer re-reads its own
pending list at start and after a failed cycle, claims idle entries, and after
DISC_MAX_HANDLE_ATTEMPTS diverts a poison entry, raw, to the dead-letter stream
with a CRITICAL log. An outage (the database does not answer) counts nothing.

These run offline against an in-memory model of a stream + consumer group; the
last test runs the same path against real Redis on a throwaway stream and group
(deleted afterwards), and skips without Redis.
"""
from __future__ import annotations

import json
import logging
import os
import uuid

import pytest

from discussion import config as config_mod
from discussion.consumer import EventConsumer, RedisEventSource

from .fuzz_util import iterations, rng, where


class FakeStream:
    """A stream + one consumer group, enough of XREADGROUP/XACK/XAUTOCLAIM."""

    def __init__(self):
        self.entries = []          # [(id, fields)]
        self.delivered = 0         # index of the group's last-delivered entry
        self.pel = {}              # id -> fields (None once trimmed)
        self.acked = []
        self.dead = []             # (id, reason, attempts, payload)
        self.claimable = []        # ids another consumer left idle
        self.dead_letter_stream = "s:dead:g"
        self._raw = {}
        self.fail_dead_letter = False
        self.reads = self.pending_reads = 0

    def add(self, event=None, raw=None, trimmed=False):
        mid = f"{len(self.entries) + 1}-0"
        fields = None if trimmed else {b"payload": raw if raw is not None else json.dumps(event).encode()}
        self.entries.append((mid, fields))
        return mid

    def _collect(self, pairs):
        self._raw = dict(pairs)
        return [(m, RedisEventSource._parse(f)) for m, f in pairs]

    def ensure_group(self):
        pass

    def read(self, count=64, block_ms=0):
        self.reads += 1
        new = self.entries[self.delivered:self.delivered + count]
        self.delivered += len(new)
        for m, f in new:
            self.pel[m] = f
        return self._collect(new)

    def read_pending(self, count=64):
        self.pending_reads += 1
        return self._collect(list(self.pel.items())[:count])

    def claim_stale(self, min_idle_ms, count=64):
        got = [(m, dict(self.entries)[m]) for m in self.claimable[:count]]
        for m, f in got:
            self.pel[m] = f
        self.claimable = self.claimable[count:]
        return self._collect(got)

    def is_trimmed(self, mid):
        return mid in self._raw and not self._raw[mid]

    def ack(self, ids):
        for m in ids:
            if m in self.pel:
                del self.pel[m]
                self.acked.append(m)

    def dead_letter(self, mid, reason, attempts):
        if self.fail_dead_letter:
            raise ConnectionError("redis down")
        f = self._raw.get(mid) or {}
        self.dead.append((mid, reason, attempts, f.get(b"payload", b"")))
        self.ack([mid])

    def reset(self):
        pass


class Handler:
    """handle() that fails for chosen file uids (forever or N times)."""

    def __init__(self, fail=None, outage=None):
        self.fail = dict(fail or {})   # file_uid -> remaining failures (-1 = forever)
        self.done = []
        self.outage = outage           # {"on": bool}: everything fails, nothing is consumed

    def __call__(self, event):
        if self.outage and self.outage["on"]:
            raise ConnectionError("database down")
        uid = event.get("file_uid")
        left = self.fail.get(uid, 0)
        if left:
            if left > 0:
                self.fail[uid] = left - 1
            raise RuntimeError(f"cannot handle {uid}")
        self.done.append(uid)


def _consumer(handler, *, attempts=3, healthy=True):
    c = EventConsumer.__new__(EventConsumer)
    c.config = type("C", (), {"max_handle_attempts": attempts, "claim_interval_s": 60,
                              "claim_min_idle_ms": 1000, "events_read_count": 64})()
    c.handle = handler
    c.db_probe = healthy if callable(healthy) else (lambda: healthy)
    return c


def _ev(uid):
    return {"type": "file.created", "tenant": "t", "file_uid": uid}


def _cycles(c, src, n=20):
    for _ in range(n):
        c.process(src)


# ------------------------------ ack only after handling ----------------------

def test_a_handled_entry_is_acked_and_a_failed_one_is_not():
    src = FakeStream()
    a, b = src.add(_ev("ok")), src.add(_ev("bad"))
    c = _consumer(Handler({"bad": -1}))
    c.process(src)                     # start: empty PEL, then claim, then '>'
    assert a in src.acked and b not in src.acked
    assert b in src.pel


def test_a_failed_entry_is_re_read_from_the_pending_list_and_then_acked():
    src = FakeStream()
    b = src.add(_ev("flaky"))
    h = Handler({"flaky": 2})
    c = _consumer(h, attempts=5)
    _cycles(c, src, 6)
    assert h.done == ["flaky"] and src.acked == [b] and src.dead == []
    assert src.pending_reads >= 3      # replayed after each failed cycle


def test_the_pending_list_is_re_read_at_start():
    """An entry delivered to this consumer before a restart is handled."""
    src = FakeStream()
    m = src.add(_ev("in-flight"))
    src.read()                         # delivered to the previous incarnation, never acked
    src.reads = 0
    h = Handler()
    c = _consumer(h)
    c.process(src)
    assert h.done == ["in-flight"] and src.acked == [m]
    assert src.reads == 0              # the PEL came first


def test_idle_entries_of_another_consumer_are_claimed():
    src = FakeStream()
    m = src.add(_ev("orphan"))
    src.delivered = 1                  # delivered to a consumer that died
    src.claimable = [m]
    h = Handler()
    c = _consumer(h)
    _cycles(c, src, 2)
    assert h.done == ["orphan"] and src.acked == [m]


# ------------------------------ the dead-letter stream -----------------------

def test_a_poison_entry_is_dead_lettered_after_n_attempts_with_a_critical_log(caplog):
    src = FakeStream()
    good, bad = src.add(_ev("good")), src.add(_ev("poison"))
    c = _consumer(Handler({"poison": -1}), attempts=3)
    with caplog.at_level(logging.CRITICAL, logger="discussion.consumer"):
        _cycles(c, src, 10)
    assert [d[:3] for d in src.dead] == [(bad, "handling failed 3 times: RuntimeError('cannot handle poison')", 3)]
    assert json.loads(src.dead[0][3]) == _ev("poison")     # the raw payload, verbatim
    assert set(src.acked) == {good, bad} and src.pel == {}
    assert any("DISCUSSION EVENT NOT HANDLED" in r.getMessage() and bad in r.getMessage()
               for r in caplog.records if r.levelno == logging.CRITICAL)


@pytest.mark.parametrize("raw", [b"\xff\xfe{", b"[1, 2]", b"5", b"not json", b""])
def test_an_unparseable_payload_is_dead_lettered_at_once_never_acked_unseen(raw):
    src = FakeStream()
    m = src.add(raw=raw)
    h = Handler()
    c = _consumer(h)
    _cycles(c, src, 2)
    assert h.done == [] and [d[0] for d in src.dead] == [m] and src.dead[0][2] == 1
    assert src.dead[0][3] == raw


def test_a_trimmed_entry_is_dead_lettered_naming_the_loss():
    src = FakeStream()
    m = src.add(trimmed=True)
    c = _consumer(Handler())
    _cycles(c, src, 2)
    assert src.dead and src.dead[0][0] == m and "payload lost" in src.dead[0][1]


def test_an_outage_counts_no_attempts():
    """While the database does not answer, good events must not be dead-lettered."""
    src = FakeStream()
    m = src.add(_ev("x"))
    h = Handler({"x": 50})
    c = _consumer(h, attempts=2, healthy=False)
    _cycles(c, src, 30)
    assert src.dead == [] and m in src.pel and c._attempts == {}
    h.fail = {}
    c.db_probe = lambda: True
    _cycles(c, src, 2)
    assert h.done == ["x"] and src.acked == [m]


def test_an_outage_stops_the_batch_and_leaves_the_rest_pending():
    src = FakeStream()
    a, b = src.add(_ev("a")), src.add(_ev("b"))
    h = Handler({"a": -1})
    c = _consumer(h, healthy=False)
    _cycles(c, src, 2)
    assert h.done == [] and set(src.pel) == {a, b}


def test_a_failed_dead_letter_leaves_the_entry_pending():
    src = FakeStream()
    m = src.add(raw=b"\xff")
    src.fail_dead_letter = True
    c = _consumer(Handler())
    _cycles(c, src, 3)
    assert m in src.pel and src.acked == []
    src.fail_dead_letter = False
    _cycles(c, src, 1)
    assert src.dead and src.acked == [m]


def test_a_failed_share_notification_is_retried_not_acked():
    from .test_consumer import FakeActivity, FakePerms, FakeStore

    class FlakyNotes:
        def __init__(self):
            self.n = 0
            self.rows = []

        def add(self, tenant, **kw):
            self.n += 1
            if self.n == 1:
                raise RuntimeError("db hiccup")
            self.rows.append(kw)

    notes = FlakyNotes()
    c = EventConsumer(None, activity=FakeActivity(), store=FakeStore(), permissions=FakePerms(),
                      notifications=notes)
    c.db_probe = lambda: True
    src = FakeStream()
    m = src.add({"type": "share.first_redemption", "tenant": "t", "creator": "bob", "actor": "x@y",
                 "file_uid": "f", "link_uid": "L"})
    _cycles(c, src, 3)
    assert len(notes.rows) == 1 and src.acked == [m]


# ------------------------------ fuzz ------------------------------------------

def test_fuzz_every_entry_is_handled_or_dead_lettered_never_dropped():
    """Random failure patterns, outages and poison payloads: when the stream
    settles, each entry is acked EXACTLY when it was handled once successfully
    or dead-lettered; a dead-lettered handleable entry failed exactly N times
    while the database answered; nothing is pending or lost."""
    r = rng("consumer_retry")
    for i in range(max(1, iterations() // 4)):
        attempts = r.randint(1, 5)
        src = FakeStream()
        fail, poison_raw = {}, set()
        for j in range(r.randint(1, 25)):
            kind = r.random()
            if kind < 0.1:
                poison_raw.add(src.add(raw=r.choice([b"\xff", b"[]", b"7", b"{", b""])))
            elif kind < 0.13:
                poison_raw.add(src.add(trimmed=True))
            else:
                uid = f"f{j}"
                fail[uid] = r.choice([0, 0, 1, 2, 4, -1])
                src.add(_ev(uid))
        plan = dict(fail)
        outage = {"on": False}
        h = Handler(fail, outage)

        def probe():
            return not outage["on"]

        c = _consumer(h, attempts=attempts, healthy=probe)
        for _ in range(400):
            outage["on"] = r.random() < 0.15
            c.process(src)
            if not src.pel and src.delivered == len(src.entries):
                break
        outage["on"] = False
        for _ in range(50):
            if not src.pel and src.delivered == len(src.entries):
                break
            c.process(src)
        ctx = where("consumer_retry", i, (attempts, plan))
        assert src.pel == {} and src.delivered == len(src.entries), ctx
        ids = [m for m, _f in src.entries]
        assert sorted(src.acked) == sorted(ids) and len(set(src.acked)) == len(ids), ctx
        dead = {d[0]: d for d in src.dead}
        for m, f in src.entries:
            uid = json.loads(f[b"payload"]).get("file_uid") if (f and m not in poison_raw) else None
            if m in poison_raw:
                assert m in dead and dead[m][2] == 1, ctx
            elif plan[uid] == -1 or plan[uid] >= attempts:
                assert m in dead and dead[m][2] == attempts, ctx
                assert uid not in h.done, ctx
            else:
                assert m not in dead and h.done.count(uid) == 1, ctx


@pytest.mark.parametrize("key,attr,default", [
    ("DISC_MAX_HANDLE_ATTEMPTS", "max_handle_attempts", 5),
    ("DISC_CLAIM_MIN_IDLE_MS", "claim_min_idle_ms", 300000),
    ("DISC_CLAIM_INTERVAL_S", "claim_interval_s", 60),
    ("DISC_EVENTS_READ_COUNT", "events_read_count", 64),
])
def test_fuzz_out_of_range_retry_config_refuses_startup(monkeypatch, caplog, key, attr, default):
    """Follow-up to decision 6: an out-of-range or non-numeric value REFUSES
    startup (ConfigError, logged CRITICAL naming key and value); it never falls
    back to the default. Unset or empty means the default."""
    r = rng("retry_cfg_" + attr)
    for i in range(min(80, iterations())):
        raw = r.choice(["0", "-1", "-0", str(-(2 ** 63)), "1", "2", "7", "abc", "", " ", "1e3",
                        "0x10", "1.5", "٣", "9" * 5000, " 12 ",
                        str(r.randint(-10 ** 6, 10 ** 6))])
        monkeypatch.setenv(key, raw)
        caplog.clear()
        ctx = where("retry_cfg_" + attr, i, raw)
        try:
            n = int(raw) if raw.strip() else default
        except ValueError:
            n = None
        with caplog.at_level(logging.CRITICAL, logger="discussion.config"):
            if n is not None and n >= 1:
                assert getattr(config_mod.Config(), attr) == n, ctx
                continue
            with pytest.raises(config_mod.ConfigError) as ei:
                config_mod.Config()
        assert key in str(ei.value) and repr(raw) in str(ei.value), ctx
        assert any(key in rec.getMessage() and repr(raw) in rec.getMessage()
                   for rec in caplog.records if rec.levelno == logging.CRITICAL), ctx


def _own_int_keys():
    import inspect
    src = inspect.getsource(config_mod.Config)
    return sorted(set(__import__("re").findall(r'_(?:int|positive)\("((?:DISC_|DISCUSSION_)[A-Z0-9_]+)"', src)))


def test_every_own_numeric_key_is_found():
    keys = _own_int_keys()
    assert "DISC_MAX_RESULTS" in keys and "DISCUSSION_ERASURE_SWEEP_INTERVAL_S" in keys
    assert len(keys) >= 25


@pytest.mark.parametrize("key", _own_int_keys())
def test_a_non_numeric_disc_key_refuses_startup(monkeypatch, caplog, key):
    r = rng("own_int_" + key)
    for raw in ["abc", "1.5", "0x10", "٣", "5k", r.choice(["NaN", "inf", "1_0_", "- 1"])]:
        try:
            int(raw)
            continue            # e.g. "1_0_" is not, "٣" is: skip what int() accepts
        except ValueError:
            pass
        monkeypatch.setenv(key, raw)
        caplog.clear()
        with caplog.at_level(logging.CRITICAL, logger="discussion.config"):
            with pytest.raises(config_mod.ConfigError) as ei:
                config_mod.Config()
        assert f"{key}={raw!r}" in str(ei.value)
        assert any(key in rec.getMessage() for rec in caplog.records)
    monkeypatch.setenv(key, "")
    config_mod.Config()          # empty = unset = the default


def test_shared_fileengine_keys_keep_their_parse(monkeypatch):
    monkeypatch.setenv("FILEENGINE_REDIS_PORT", "abc")
    assert config_mod.Config().redis_port == 6379


def test_the_dead_letter_stream_defaults_per_group(monkeypatch):
    monkeypatch.delenv("DISC_DEAD_LETTER_STREAM", raising=False)
    monkeypatch.setenv("DISC_EVENTS_GROUP", "discussion")
    assert config_mod.Config().dead_letter_stream == "fileengine:events:dead:discussion"


# ------------------------------ against real Redis ---------------------------

def _live_source():
    config_mod.load_dotenv(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))
    cfg = config_mod.Config()
    try:
        import redis
        r = redis.Redis(host=cfg.redis_host, port=cfg.redis_port,
                        password=cfg.redis_password or None, db=cfg.redis_db,
                        socket_connect_timeout=2)
        r.ping()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"no Redis at {cfg.redis_host}:{cfg.redis_port}: {type(e).__name__}")
    tag = uuid.uuid4().hex[:10]
    cfg.events_stream = f"fixverify:disc:{tag}"
    cfg.events_group = f"fixverify-{tag}"
    cfg.dead_letter_stream = f"fixverify:disc:{tag}:dead"
    cfg.max_handle_attempts = 2
    cfg.claim_min_idle_ms = 1
    return cfg, r


def test_live_retry_and_dead_letter_against_redis():
    cfg, r = _live_source()
    try:
        src = RedisEventSource(cfg, consumer_name="c1")
        _read = src.read
        src.read = lambda count=64, block_ms=10: _read(count, block_ms=10)   # keep the test fast
        src.ensure_group()
        good = r.xadd(cfg.events_stream, {"payload": json.dumps(_ev("good"))}).decode()
        bad = r.xadd(cfg.events_stream, {"payload": json.dumps(_ev("poison"))}).decode()
        junk = r.xadd(cfg.events_stream, {"payload": b"\xff\xfe"}).decode()
        h = Handler({"poison": -1})
        c = _consumer(h, attempts=2)
        c.config = cfg
        c.db_probe = lambda: True
        # first incarnation reads everything and "dies" before acking
        assert len(src.read(64, block_ms=10)) == 3
        for _ in range(8):
            c.process(src)
        assert h.done == ["good"]
        assert r.xpending(cfg.events_stream, cfg.events_group)["pending"] == 0
        dead = r.xrange(cfg.dead_letter_stream)
        got = {f[b"source_id"].decode(): f for _id, f in dead}
        assert set(got) == {bad, junk}
        assert got[bad][b"attempts"] == b"2" and json.loads(got[bad][b"payload"]) == _ev("poison")
        assert got[junk][b"payload"] == b"\xff\xfe" and got[junk][b"attempts"] == b"1"
        assert good not in got

        # an entry another consumer left idle is claimed
        orphan = r.xadd(cfg.events_stream, {"payload": json.dumps(_ev("orphan"))}).decode()
        other = RedisEventSource(cfg, consumer_name="c2")
        assert [m for m, _e in other.read(64, block_ms=10)] == [orphan]
        import time
        time.sleep(0.05)               # idle longer than claim_min_idle_ms
        c._next_claim = 0.0
        c.process(src)
        assert "orphan" in h.done
        assert r.xpending(cfg.events_stream, cfg.events_group)["pending"] == 0
    finally:
        r.delete(cfg.events_stream, cfg.dead_letter_stream)
        assert not r.exists(cfg.events_stream) and not r.exists(cfg.dead_letter_stream)
