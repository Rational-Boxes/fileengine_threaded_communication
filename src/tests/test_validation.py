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

"""Request validation on the thread/comment routes (fix/hardening-findings).

The gaps the hardening pass recorded but did not pin: NUL in a body, unbounded
anchor/markup size, unbounded redaction reason; plus the JSON-safe 422 handler
and the read-side guard for over-deep rows stored before the write bound.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from discussion import store as store_mod
from discussion.config import Config
from discussion.consumer import RedisEventSource

from .test_threads import FakeDirectory, _auth, make  # noqa: F401 (fixture)

CFG = Config()


@pytest.fixture
def api(make):
    c = make(reads=True, directory=FakeDirectory({"carol@x": "carol"}))
    c.client = TestClient(c.client.app, raise_server_exceptions=False)
    c.tid = c.client.post("/files/f1/threads", json={"body": "seed"},
                          headers=_auth("bob")).json()["id"]
    return c


def _raw(c, method, path, data: bytes, user="bob"):
    return c.client.request(method, path, content=data,
                            headers={**_auth(user), "Content-Type": "application/json"})


@pytest.mark.parametrize("where", ["thread", "comment", "edit"])
def test_a_nul_byte_in_a_body_is_422(api, where):
    if where == "edit":
        cid = api.client.post(f"/threads/{api.tid}/comments", json={"body": "y"},
                              headers=_auth("bob")).json()["id"]
        r = _raw(api, "PATCH", f"/comments/{cid}", b'{"body": "a\\u0000b"}')
    else:
        path = "/files/f1/threads" if where == "thread" else f"/threads/{api.tid}/comments"
        r = _raw(api, "POST", path, b'{"body": "a\\u0000b"}')
    assert r.status_code == 422 and "NUL" in r.json()["detail"]


def test_an_oversized_anchor_is_422_and_one_at_the_limit_is_stored(make, monkeypatch):
    c = make(reads=True)
    c.client.app.state.config.max_anchor_bytes = 1000
    pad = 1000 - len(json.dumps({"kind": "v", "p": ""}, separators=(",", ":")))
    at = {"kind": "v", "p": "x" * pad}
    over = {"kind": "v", "p": "x" * (pad + 1)}
    ok = c.client.post("/files/f1/threads", json={"body": "a", "anchor": at}, headers=_auth("bob"))
    assert ok.status_code == 201 and ok.json()["anchor"] == at
    for field in ("anchor", "markup"):
        r = c.client.post("/files/f1/threads", json={"body": "a", field: over},
                          headers=_auth("bob"))
        assert r.status_code == 422 and "exceeds 1000 bytes" in r.json()["detail"], field


def test_depth_bound_is_exact(api):
    def nest(n):
        x = "leaf"
        for _ in range(n):
            x = {"k": x}
        return x
    limit = CFG.max_json_depth
    assert api.client.post("/files/f1/threads", json={"body": "a", "markup": nest(limit)},
                           headers=_auth("bob")).status_code == 201
    r = api.client.post("/files/f1/threads", json={"body": "a", "markup": nest(limit + 1)},
                        headers=_auth("bob"))
    assert r.status_code == 422 and "nested deeper" in r.json()["detail"]


def test_nul_inside_an_anchor_key_or_value_is_422(api):
    for raw in (b'{"body": "a", "anchor": {"k\\u0000": 1}}',
                b'{"body": "a", "anchor": {"k": ["\\u0000"]}}',
                b'{"body": "a", "anchor": {"k": "\\ud800"}}'):
        assert _raw(api, "POST", "/files/f1/threads", raw).status_code == 422, raw


def test_redaction_reason_is_bounded(api):
    cid = api.client.post(f"/threads/{api.tid}/comments", json={"body": "y"},
                          headers=_auth("bob")).json()["id"]
    limit = CFG.max_redaction_reason_chars
    r = api.client.post(f"/comments/{cid}/redact", json={"reason": "r" * (limit + 1)},
                        headers=_auth("admin"))
    assert r.status_code == 422
    r = api.client.post(f"/comments/{cid}/redact", json={"reason": "r" * limit},
                        headers=_auth("admin"))
    assert r.status_code == 200


def test_a_mention_given_as_a_string_is_422_not_split_into_letters(api):
    r = api.client.post(f"/threads/{api.tid}/comments", json={"body": "ok", "mentions": "carol"},
                        headers=_auth("bob"))
    assert r.status_code == 422 and r.json()["detail"] == "mentions must be a list of strings"


@pytest.mark.parametrize("raw", [b"NaN", b"Infinity", b"[NaN]", b'"\\ud800"',
                                 b"[" * 5000 + b"]" * 5000])
def test_an_unserialisable_or_deep_request_body_is_a_client_error(api, raw):
    r = _raw(api, "POST", "/files/f1/threads", raw)
    assert r.status_code in (400, 422), r.status_code
    r.json()   # and the error itself is valid JSON


def test_falsy_non_strings_are_still_treated_as_absent(api):
    """Only the values that used to crash are refused: `title: 0` stays ''."""
    r = api.client.post("/files/f1/threads", json={"body": "ok", "title": 0, "version": []},
                        headers=_auth("bob"))
    assert r.status_code == 201 and r.json()["title"] == ""


def test_a_stored_over_deep_anchor_is_served_as_null_not_a_500():
    """BUG-D8 read side: rows stored before the bound must not break reads."""
    deep = "x"
    for _ in range(store_mod._STORED_JSON_MAX_DEPTH + 1):
        deep = {"k": deep}
    assert store_mod._col("anchor", deep) is None
    assert store_mod._col("markup", deep) is None
    ok = {"kind": "model-viewpoint", "viewpoint": {"camera": [1, 2, 3]}}
    assert store_mod._col("anchor", ok) == ok
    assert store_mod._col("body", deep) is deep    # only the opaque columns


@pytest.mark.parametrize("fields", [{b"payload": b"\xff\xfe{"}, None, {},
                                    {b"payload": b"[1, 2]"}, {b"payload": b"5"},
                                    {b"payload": b"[" * 100_000}])
def test_a_bad_event_payload_is_one_poison_entry(fields):
    """BUG-D9 and its neighbours: never raise inside read(). Since decision 6 a
    poison entry is None, which the consumer dead-letters (never drops)."""
    assert RedisEventSource._parse(fields) is None


def test_a_bad_event_does_not_take_its_read_batch_with_it():
    class _R:
        def xreadgroup(self, *a, **k):
            return [(b"s", [(b"1-0", {b"payload": b"\xff"}),
                            (b"2-0", {b"payload": json.dumps({"type": "file.created"}).encode()}),
                            (b"3-0", None)])]
    src = RedisEventSource(CFG)
    src._redis = _R()
    got = src.read()
    assert [m for m, _e in got] == ["1-0", "2-0", "3-0"]
    assert got[1][1] == {"type": "file.created"} and got[0][1] is None and got[2][1] is None
    assert src.is_trimmed("3-0") and not src.is_trimmed("1-0")
