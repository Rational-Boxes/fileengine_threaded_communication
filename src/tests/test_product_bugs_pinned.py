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

"""Product bugs found by the 2026-12-30 hardening pass.

They were pinned as ``xfail(strict=True)`` and are fixed on
fix/hardening-findings; each pin is now an ordinary regression test asserting
the correct behaviour. See TESTING_REPORT.md ("Resolved").

Root cause of D1–D4: the thread/comment routes take ``body: dict`` with no
schema and called ``.strip()`` / iterated on whatever arrived, so a wrong JSON
type was an AttributeError/TypeError (HTTP 500) instead of a 422. Fixed by
``discussion.validation``.
"""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from .test_threads import FakeDirectory, _auth, make  # noqa: F401 (fixture)


@pytest.fixture
def api(make):
    c = make(reads=True, directory=FakeDirectory({"carol@x": "carol"}))
    c.client = TestClient(c.client.app, raise_server_exceptions=False)
    c.tid = c.client.post("/files/f1/threads", json={"body": "seed"},
                          headers=_auth("bob")).json()["id"]
    return c


def _post(c, path, body):
    return c.client.request("POST", path, content=json.dumps(body).encode(),
                            headers={**_auth("bob"), "Content-Type": "application/json"})


def test_the_fixture_answers_valid_and_invalid_bodies_correctly(api):
    """Control for the pins: a good body is 201, a blank one 422, here."""
    assert _post(api, "/files/f1/threads", {"body": "fine"}).status_code == 201
    assert _post(api, f"/threads/{api.tid}/comments", {"body": "  "}).status_code == 422


@pytest.mark.parametrize("value", [5, ["a"], {"a": 1}, True])
@pytest.mark.parametrize("where", ["thread", "comment"])
def test_a_non_string_body_is_422(api, value, where):
    path = "/files/f1/threads" if where == "thread" else f"/threads/{api.tid}/comments"
    assert _post(api, path, {"body": value}).status_code == 422


def test_a_non_string_edit_body_is_422(api):
    cid = _post(api, f"/threads/{api.tid}/comments", {"body": "y"}).json()["id"]
    r = api.client.patch(f"/comments/{cid}", json={"body": 5}, headers=_auth("bob"))
    assert r.status_code == 422


@pytest.mark.parametrize("field", ["title", "version"])
def test_a_non_string_title_or_version_is_422(api, field):
    assert _post(api, "/files/f1/threads", {"body": "ok", field: ["x"]}).status_code == 422


@pytest.mark.parametrize("mentions", [5, [5], [None, 3]])
def test_malformed_mentions_are_422(api, mentions):
    assert _post(api, f"/threads/{api.tid}/comments",
                 {"body": "ok", "mentions": mentions}).status_code == 422


def test_a_non_string_parent_comment_id_is_422(api):
    assert _post(api, f"/threads/{api.tid}/comments",
                 {"body": "ok", "parent_comment_id": ["x"]}).status_code == 422


def test_a_non_string_redaction_reason_is_422(api):
    cid = _post(api, f"/threads/{api.tid}/comments", {"body": "y"}).json()["id"]
    r = api.client.post(f"/comments/{cid}/redact", json={"reason": 5}, headers=_auth("admin"))
    assert r.status_code == 422


def test_a_lone_surrogate_in_a_comment_is_422(api):
    raw = b'{"body": "hi \\ud800 there"}'
    r = api.client.request("POST", f"/threads/{api.tid}/comments", content=raw,
                           headers={**_auth("bob"), "Content-Type": "application/json"})
    assert r.status_code == 422


@pytest.mark.parametrize("field", ["anchor", "markup"])
def test_nan_in_anchor_or_markup_is_422(api, field):
    r = _post(api, "/files/f1/threads", {"body": "ok", field: {"x": float("nan")}})
    assert r.status_code == 422


def test_a_deeply_nested_markup_cannot_break_the_files_thread_list(api):
    deep = "x"
    for _ in range(400):
        deep = {"k": deep}
    r = _post(api, "/files/f1/threads", {"body": "ok", "markup": deep})
    assert r.status_code in (201, 422)
    assert api.client.get("/files/f1/threads", headers=_auth("carol")).status_code == 200


def test_a_moderately_nested_markup_is_fine(api):
    """Control for BUG-D8: 100 levels round-trip."""
    deep = "x"
    for _ in range(100):
        deep = {"k": deep}
    assert _post(api, "/files/f1/threads", {"body": "ok", "markup": deep}).status_code == 201
    assert api.client.get("/files/f1/threads", headers=_auth("carol")).status_code == 200


def test_plaintext_projection_is_linear_on_unmatched_brackets():
    from discussion.config import Config
    from discussion.markdown_text import to_plaintext
    n = Config().max_comment_chars
    t0 = time.perf_counter()
    to_plaintext("[" * n)
    to_plaintext("![" * (n // 2))
    # Found while fixing D7: "^\s*" in the list-marker pattern crossed newlines,
    # so 10,000 newlines cost 1.6 s.
    to_plaintext("\n" * n)
    to_plaintext(" \n" * (n // 2))
    assert time.perf_counter() - t0 < 0.05


def test_non_utf8_event_payload_is_poison_not_a_read_failure():
    # BUG-D9; since decision 6 a poison entry is None (dead-lettered), not {}.
    from discussion.consumer import RedisEventSource
    assert RedisEventSource._parse({b"payload": b"\xff\xfe{"}) is None
