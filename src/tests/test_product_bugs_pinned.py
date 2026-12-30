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

"""Product bugs found by the 2026-12-30 hardening pass, pinned STRICTLY.

Each test states the correct behaviour and is ``xfail(strict=True)``: it fails
today and the suite stays green; once the product is fixed it XPASSes, which
strict mode reports as a failure — the cue to remove the marker. Nothing was
fixed here (tests-only pass). See TESTING_REPORT.md.

Root cause of D1–D4: the thread/comment routes take ``body: dict`` with no
schema and call ``.strip()`` / iterate on whatever arrived, so a wrong JSON type
is an AttributeError/TypeError (HTTP 500) instead of a 422.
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


@pytest.mark.xfail(strict=True, reason="BUG-D1: a non-string comment body is a 500 "
                   "(AttributeError on .strip()), not a 422")
@pytest.mark.parametrize("value", [5, ["a"], {"a": 1}, True])
@pytest.mark.parametrize("where", ["thread", "comment"])
def test_a_non_string_body_is_422(api, value, where):
    path = "/files/f1/threads" if where == "thread" else f"/threads/{api.tid}/comments"
    assert _post(api, path, {"body": value}).status_code == 422


@pytest.mark.xfail(strict=True, reason="BUG-D1: editing with a non-string body is a 500")
def test_a_non_string_edit_body_is_422(api):
    cid = _post(api, f"/threads/{api.tid}/comments", {"body": "y"}).json()["id"]
    r = api.client.patch(f"/comments/{cid}", json={"body": 5}, headers=_auth("bob"))
    assert r.status_code == 422


@pytest.mark.xfail(strict=True, reason="BUG-D2: a non-string thread title/version is a 500")
@pytest.mark.parametrize("field", ["title", "version"])
def test_a_non_string_title_or_version_is_422(api, field):
    assert _post(api, "/files/f1/threads", {"body": "ok", field: ["x"]}).status_code == 422


@pytest.mark.xfail(strict=True, reason="BUG-D3: mentions that are not a list of strings "
                   "are a 500 (TypeError / AttributeError in validate_targets)")
@pytest.mark.parametrize("mentions", [5, [5], [None, 3]])
def test_malformed_mentions_are_422(api, mentions):
    assert _post(api, f"/threads/{api.tid}/comments",
                 {"body": "ok", "mentions": mentions}).status_code == 422


@pytest.mark.xfail(strict=True, reason="BUG-D4: a non-string parent_comment_id is a 500 "
                   "(unhashable lookup), not a 422")
def test_a_non_string_parent_comment_id_is_422(api):
    assert _post(api, f"/threads/{api.tid}/comments",
                 {"body": "ok", "parent_comment_id": ["x"]}).status_code == 422


@pytest.mark.xfail(strict=True, reason="BUG-D1 (redact): a non-string redaction reason is a 500")
def test_a_non_string_redaction_reason_is_422(api):
    cid = _post(api, f"/threads/{api.tid}/comments", {"body": "y"}).json()["id"]
    r = api.client.post(f"/comments/{cid}/redact", json={"reason": 5}, headers=_auth("admin"))
    assert r.status_code == 422


@pytest.mark.xfail(strict=True, reason="BUG-D5: a lone surrogate (JSON \\udXXX escape) in a "
                   "comment is accepted and then cannot be encoded as UTF-8: 500 (in production "
                   "the Postgres write fails the same way)")
def test_a_lone_surrogate_in_a_comment_is_422(api):
    raw = b'{"body": "hi \\ud800 there"}'
    r = api.client.request("POST", f"/threads/{api.tid}/comments", content=raw,
                           headers={**_auth("bob"), "Content-Type": "application/json"})
    assert r.status_code == 422


@pytest.mark.xfail(strict=True, reason="BUG-D6: NaN/Infinity in an anchor or markup is accepted "
                   "(201 here: the fake store keeps it and the response renders it as null); in "
                   "production psycopg sends the non-JSON token NaN and the JSONB insert fails "
                   "(500, unverified here: no database). A bare NaN request body is a 500 even here")
@pytest.mark.parametrize("field", ["anchor", "markup"])
def test_nan_in_anchor_or_markup_is_422(api, field):
    r = _post(api, "/files/f1/threads", {"body": "ok", field: {"x": float("nan")}})
    assert r.status_code == 422


@pytest.mark.xfail(strict=True, reason="BUG-D8: a ~300-deep anchor/markup is STORED, then the "
                   "response cannot be serialised (500) — and every later listing of that file's "
                   "threads 500s too, so one comment breaks the discussion panel for everyone")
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


@pytest.mark.xfail(strict=True, reason="BUG-D7: to_plaintext is quadratic on unmatched '[' "
                   "(the link/image regexes rescan); a max-size 10,000-char comment of '[' costs "
                   "~0.4 s of CPU, run synchronously on the event loop by open/add/edit")
def test_plaintext_projection_is_linear_on_unmatched_brackets():
    from discussion.config import Config
    from discussion.markdown_text import to_plaintext
    n = Config().max_comment_chars
    t0 = time.perf_counter()
    to_plaintext("[" * n)
    to_plaintext("![" * (n // 2))
    assert time.perf_counter() - t0 < 0.05


@pytest.mark.xfail(strict=True, reason="BUG-D9: a non-UTF-8 event payload raises "
                   "UnicodeDecodeError inside read(), failing the whole read batch (up to 64 "
                   "events left un-acked and never re-read) instead of dropping one message")
def test_non_utf8_event_payload_is_dropped_not_a_read_failure():
    from discussion.consumer import RedisEventSource
    assert RedisEventSource._parse({b"payload": b"\xff\xfe{"}) == {}
