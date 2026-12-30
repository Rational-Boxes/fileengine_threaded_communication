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

"""Seeded, bounded fuzzing of the discussion service's input boundaries.

Targets: thread / comment / edit JSON bodies (incl. anchor + markup), the
Markdown -> plaintext projection, pagination limits (attention, reviews,
search), the LDAP filter escaper, mention-target validation, tenant
extraction, Basic-auth decoding and the schema-name mapping. Every target mixes
in deliberately out-of-range input (see fuzz_util). FUZZ_ITERATIONS bounds each
loop (HTTP targets run a quarter of it), FUZZ_SEED seeds it; failures print both.

The classes the hardening pass found answered with a 500 (BUG-D1..D6, D8) are
fixed on fix/hardening-findings, so no 500 is tolerated any more: ``_refusal``
is an independent oracle for exactly which bodies must be refused (422).
"""
from __future__ import annotations

import base64
import json
import re
import time

import pytest
from fastapi.testclient import TestClient

from discussion.config import Config
from discussion.http_auth import decode_basic, extract_tenant
from discussion.markdown_text import to_plaintext
from discussion.schema import schema_name
from discussion.targets import validate_targets
from discussion.tenant_access import escape_filter_value

from . import fuzz_util as fz
from .test_threads import FakeDirectory, FakePerms, _auth, make  # noqa: F401 (fixture)

MAX = Config().max_comment_chars


def _http_iterations():
    return max(1, fz.iterations() // 4)


def _walk(v):
    stack = [v]
    while stack:
        x = stack.pop()
        yield x
        if isinstance(x, dict):
            stack.extend(x.keys())
            stack.extend(x.values())
        elif isinstance(x, (list, tuple)):
            stack.extend(x)


def _has_nonfinite(v) -> bool:
    return any(isinstance(x, float) and (x != x or x in (float("inf"), float("-inf")))
               for x in _walk(v))


CFG = Config()
_BAD_CHARS = re.compile("[\x00\ud800-\udfff]")


def _container_depth(v) -> int:
    """Nesting levels of dicts/lists, the top container counting as 1."""
    best, stack = 0, [(v, 1)]
    while stack:
        x, d = stack.pop()
        if isinstance(x, dict):
            best = max(best, d)
            stack.extend((y, d + 1) for y in x.values())
        elif isinstance(x, (list, tuple)):
            best = max(best, d)
            stack.extend((y, d + 1) for y in x)
    return best


def _bad_text(v) -> bool:
    return isinstance(v, str) and bool(_BAD_CHARS.search(v))


def _bad_opaque(v) -> bool:
    if not v:
        return False
    if _container_depth(v) > CFG.max_json_depth:
        return True
    if _has_nonfinite(v):
        return True
    if any(_bad_text(x) for x in _walk(v)):
        return True
    return len(json.dumps(v, ensure_ascii=False).encode("utf-8", "surrogatepass")) \
        > CFG.max_anchor_bytes


def _refusal(path: str, body) -> str | None:
    """Why this POST must be a 422, or None when it must be a 201."""
    if not isinstance(body, dict):
        return "not an object"
    threads = path.endswith("/threads")
    b = body.get("body")
    if b and not isinstance(b, str):
        return "non-string body"
    if not isinstance(b, str) or not b.strip() or len(b.strip()) > MAX:
        return "blank or over-long body"
    if _bad_text(b):
        return "NUL / surrogate in body"
    keys = ("title", "version") if threads else ("parent_comment_id", "viewpoint_ref")
    for k in keys:
        v = body.get(k)
        if v and (not isinstance(v, str) or _bad_text(v)):
            return f"bad {k}"
    if not threads and body.get("parent_comment_id"):
        return "parent not in this thread"
    m = body.get("mentions")
    if m:
        return "mentions (malformed, or none resolvable here)"
    for k in (("anchor", "markup") if threads else ("markup",)):
        if _bad_opaque(body.get(k)):
            return f"bad {k}"
    return None


def _random_body(r):
    body = {}
    roll = r.random()
    body["body"] = (fz.text(r, 60) if roll < 0.45 else
                    "x" * r.choice([MAX - 1, MAX, MAX + 1, 100_000]) if roll < 0.6 else
                    fz.nasty_value(r))
    for key in ("title", "version", "anchor", "markup", "mentions", "parent_comment_id",
                "viewpoint_ref"):
        if r.random() < 0.35:
            body[key] = r.choice([fz.nasty_value(r), fz.deep(r), {"kind": "pdf-region", "page": -1},
                                  {"kind": "model-viewpoint", "camera": [float("1e308")] * 3},
                                  [], {}, None, "plain"])
    return body


def _raw(client, method, path, body):
    """Send the body as raw JSON text (Python's encoder emits NaN/Infinity and
    lone surrogates as escapes, both of which a hostile client can send)."""
    data = json.dumps(body)
    return client.request(method, path, content=data.encode(),
                          headers={**_auth("bob"), "Content-Type": "application/json"})


def test_fuzz_thread_and_comment_bodies_never_500_and_respect_the_limit(make):
    salt = "thread-bodies"
    r = fz.rng(salt)
    c = make(reads=True, directory=FakeDirectory({"carol@x": "carol"}))
    c.client = TestClient(c.client.app, raise_server_exceptions=False)
    tid = c.client.post("/files/f1/threads", json={"body": "seed"}, headers=_auth("bob")).json()["id"]
    statuses = {}
    for i in range(_http_iterations()):
        body = _random_body(r) if r.random() < 0.9 else fz.wrong_type(r)
        path = r.choice(["/files/f1/threads", f"/threads/{tid}/comments"])
        try:
            json.dumps(body)
        except (TypeError, ValueError):
            continue                    # not sendable as JSON (bytes)
        msg = fz.where(salt, i, (path, body))
        resp = _raw(c.client, "POST", path, body)
        statuses[resp.status_code] = statuses.get(resp.status_code, 0) + 1
        why = _refusal(path, body)
        assert resp.status_code == (422 if why else 201), f"{resp.status_code} ({why}) {msg}"
        resp.json()                     # the 422 itself must be well-formed JSON
        text = body.get("body") if isinstance(body, dict) else None
        if resp.status_code == 201:
            got = resp.json()
            comment = got["comments"][0] if "comments" in got else got
            assert isinstance(text, str) and comment["body"] == text.strip(), msg
            assert 0 < len(comment["body"]) <= MAX, msg
            if path.endswith("/threads"):
                # The anchor is opaque but must round-trip exactly (falsy = none).
                assert got["anchor"] == (body.get("anchor") or None), msg
    assert statuses.get(201) and statuses.get(422), statuses


def test_fuzz_edit_bodies_never_500(make):
    salt = "edit-bodies"
    r = fz.rng(salt)
    c = make(reads=True)
    c.client = TestClient(c.client.app, raise_server_exceptions=False)
    tid = c.client.post("/files/f1/threads", json={"body": "x"}, headers=_auth("bob")).json()["id"]
    cid = c.client.post(f"/threads/{tid}/comments", json={"body": "orig"},
                        headers=_auth("bob")).json()["id"]
    for i in range(_http_iterations()):
        body = {"body": r.choice([fz.text(r, 30), "", "   ", "x" * (MAX + 1), "x" * MAX,
                                  fz.long_string(r), "a\x00b"])}
        msg = fz.where(salt, i, body)
        resp = _raw(c.client, "PATCH", f"/comments/{cid}", body)
        s = body["body"].strip()
        if not s or len(s) > MAX or _bad_text(s):
            assert resp.status_code == 422, msg
        else:
            assert resp.status_code == 200 and resp.json()["body"] == s, msg


# ── Markdown projection ────────────────────────────────────────────────────

def test_fuzz_plaintext_projection_is_bounded_and_strips_markers():
    salt = "markdown"
    r = fz.rng(salt)
    tokens = ["**", "__", "*", "_", "~~", "`", "```", "[", "]", "(", ")", "![", "#", "> ",
              "- ", "1. ", "\n", "\n\n\n", " ", "\t", "word", "\x00", "\ud800", "é"]
    for i in range(fz.iterations()):
        k = r.random()
        if k < 0.7:
            md = "".join(r.choice(tokens) for _ in range(r.randint(0, 80)))
        elif k < 0.85:
            # Adversarial shapes, at 10x the API's own bound: the projection is
            # linear since BUG-D7 (and the newline case found fixing it).
            md = r.choice(["[" * 10 * MAX, "![" * (5 * MAX), "`" * 100_001, "```" * 20_000,
                           "[a](" * (MAX * 10 // 4), "*_" * 50_000, "#" * 100_000,
                           "\n" * 10 * MAX, " \n" * 5 * MAX, "\n-" * 5 * MAX])
        else:
            md = fz.nasty_value(r) if r.random() < 0.5 else fz.long_string(r)
            if not isinstance(md, str):
                md = ""
        msg = fz.where(salt, i, md)
        t0 = time.monotonic()
        out = to_plaintext(md)
        assert time.monotonic() - t0 < 0.5, f"slow projection {msg}"
        assert isinstance(out, str) and len(out) <= len(md), msg
        assert "*" not in out and "_" not in out and "~~" not in out, msg
        assert out == out.strip(), msg
        assert "\n\n\n" not in out, msg


@pytest.mark.parametrize("md,expected", [
    ("**bold** and _it_", "bold and it"),
    ("[label](http://x/a_b)", "label"),
    ("![img](x.png) after", "after"),
    ("```\ncode_block\n```\ntext", "text"),
    ("# Title\n> quoted\n- item", "Title\nquoted\nitem"),
    ("`inline_code`", "inlinecode"),
])
def test_plaintext_examples(md, expected):
    assert to_plaintext(md) == expected


# ── pagination ─────────────────────────────────────────────────────────────

BAD_LIMITS = ["0", "-1", "abc", "", "1.5", "1e3", "NaN", "Infinity", str(2 ** 63),
              str(2 ** 64), "-" + str(2 ** 63), "\x00", "%00", "1 OR 1=1", "+-1"]


class _Reviews:
    def __init__(self, n):
        self.rows = [{"id": f"r{k}", "status": "requested", "requester": "bob", "reviewer": "carol",
                      "file_uid": "f1"} for k in range(n)]
        self.calls = []

    def list_for(self, tenant, user, *, role="both", status=None, limit=None,
                 finished_within_days=None):
        self.calls.append(limit)
        return [dict(x) for x in self.rows][:limit]


def _reviews_client(monkeypatch, n):
    from discussion.app import build_app
    from .test_threads import _fake_auth
    monkeypatch.setattr("discussion.api.authenticate", _fake_auth)
    monkeypatch.setattr("discussion.http_auth.authenticate", _fake_auth)
    reviews = _Reviews(n)
    app = build_app(Config(), store=object(), permissions=FakePerms(), directory=FakeDirectory(),
                    reviews=reviews)
    return TestClient(app, raise_server_exceptions=False), reviews


def test_fuzz_reviews_pagination(monkeypatch):
    salt = "reviews-page"
    r = fz.rng(salt)
    for i in range(_http_iterations()):
        n = r.choice([0, 1, 49, 50, 51, 499, 500, 501])
        client, store = _reviews_client(monkeypatch, n)
        if r.random() < 0.4:
            limit = r.choice(BAD_LIMITS + ["501", "100000"])
            msg = fz.where(salt, i, (n, limit))
            resp = client.get("/reviews", params={"limit": limit}, headers=_auth("bob"))
            assert resp.status_code == 422, msg
            assert store.calls == [], f"an invalid limit reached the store {msg}"
            continue
        limit = r.choice([1, 2, 49, 50, 51, 499, 500, r.randint(1, 500)])
        days = r.choice([0, 14, 3650])
        msg = fz.where(salt, i, (n, limit, days))
        resp = client.get("/reviews", params={"limit": limit, "finished_within_days": days},
                          headers=_auth("bob"))
        assert resp.status_code == 200, msg
        got = resp.json()
        assert len(got["reviews"]) == min(n, limit), msg
        assert got["truncated"] is (n > limit), msg
        assert store.calls == [limit + 1], msg


@pytest.mark.parametrize("days", ["-1", "3651", str(2 ** 63), "x"])
def test_reviews_window_out_of_range_is_422(monkeypatch, days):
    client, store = _reviews_client(monkeypatch, 3)
    assert client.get("/reviews", params={"finished_within_days": days},
                      headers=_auth("bob")).status_code == 422
    assert store.calls == []


def test_fuzz_attention_and_search_limits(monkeypatch):
    from discussion.app import build_app
    from .test_dashboard import FakeActivity, FakeNotes, FakeReviewsD, FakeStoreD
    from .test_threads import _fake_auth
    monkeypatch.setattr("discussion.api.authenticate", _fake_auth)
    monkeypatch.setattr("discussion.http_auth.authenticate", _fake_auth)
    salt = "attention-search"
    r = fz.rng(salt)
    rows = [{"id": k, "user_id": "bob", "kind": "mention", "file_uid": "f1", "thread_id": "t",
             "review_id": None, "actor": "carol", "created_at": "t", "read_at": None}
            for k in range(250)]
    seen = []

    class _Searcher:
        def search(self, identity, query, *, limit):
            seen.append(limit)
            return [{"comment_id": f"c{k}", "file_uid": "f1", "thread_id": "t", "text": "x",
                     "score": 1.0} for k in range(limit)]

    cfg = Config()
    app = build_app(cfg, permissions=FakePerms(), notifications=FakeNotes(rows),
                    activity=FakeActivity([]), store=FakeStoreD(), reviews=FakeReviewsD(),
                    searcher=_Searcher())
    client = TestClient(app, raise_server_exceptions=False)
    for i in range(_http_iterations()):
        good = r.random() < 0.6
        lim = (str(r.choice([1, 2, 50, 100, 199, 200, r.randint(1, 200)])) if good
               else r.choice(BAD_LIMITS + ["201"]))
        msg = fz.where(salt, i, lim)
        resp = client.get("/dashboard/attention", params={"limit": lim}, headers=_auth("bob"))
        if good:
            assert resp.status_code == 200 and len(resp.json()["items"]) == int(lim), msg
        else:
            assert resp.status_code == 422, msg

        slim = (str(r.choice([1, 20, 99, 100, r.randint(1, 100)])) if good
                else r.choice(BAD_LIMITS + ["101"]))
        q = r.choice(["hello", "é", "a" * 5000, "%", "*)(uid=*", "../.."])
        before = len(seen)
        resp = client.get("/search", params={"q": q, "limit": slim}, headers=_auth("bob"))
        if good:
            assert resp.status_code == 200, msg
            cap = min(int(slim), cfg.max_results)
            assert seen[-1] == cap and len(resp.json()["results"]) <= cap, msg
        else:
            assert resp.status_code == 422 and len(seen) == before, msg


# ── LDAP filter escaping, mention targets, tenant + auth parsing ───────────

_SPECIAL = set("\\*()\x00")


def _unescape(s: str) -> str:
    return re.sub(r"\\([0-9a-f]{2})", lambda m: chr(int(m.group(1), 16)), s)


def test_fuzz_escape_filter_value_leaves_no_filter_syntax():
    salt = "ldap-escape"
    r = fz.rng(salt)
    for i in range(fz.iterations()):
        v = r.choice([fz.text(r, 30), r.choice(fz.NASTY_STRINGS), fz.long_string(r),
                      "".join(r.choice("\\*()\x00a=,") for _ in range(r.randint(0, 40)))])
        msg = fz.where(salt, i, v)
        out = escape_filter_value(v)
        # No raw special survives: strip every escape and nothing special is left.
        assert not (_SPECIAL & set(re.sub(r"\\[0-9a-f]{2}", "", out))), msg
        assert _unescape(out) == v, msg


def test_fuzz_validate_targets_dedupes_and_never_admits_the_unknown():
    salt = "targets"
    r = fz.rng(salt)
    known = {"carol@x": "carol", "dave@x": "dave"}
    for i in range(fz.iterations()):
        ids = [r.choice(list(known) + ["", "  ", " carol@x ", "CAROL@X", "c\u0430rol@x",
                                       "carol@x\x00", "*", "../carol", fz.text(r, 10), None])
               for _ in range(r.randint(0, 8))]
        deny = set(r.sample(["carol", "dave"], r.randint(0, 2)))
        msg = fz.where(salt, i, (ids, deny))
        valid, invalid = validate_targets(FakeDirectory(dict(known)), FakePerms(deny_users=deny),
                                          "f1", ids, "acme")
        keys = [k for k, _ in valid] + invalid
        assert len(keys) == len(set(keys)), f"duplicate target {msg}"
        for k, principal in valid:
            assert k in known and principal.user == known[k] and principal.user not in deny, msg
            assert principal.tenant == "acme", msg
        for k in invalid:
            assert k not in known or known[k] in deny, msg
        assert "" not in keys, msg


def test_fuzz_extract_tenant_never_returns_a_reserved_label(monkeypatch):
    monkeypatch.delenv("LOGIN_SUBDOMAIN", raising=False)
    salt = "tenant-label"
    r = fz.rng(salt)
    reserved = {"www", "api", "localhost", "login"}
    for i in range(fz.iterations()):
        hdr = r.choice([None, "", " ", "acme", " acme ", "LOGIN", "Login ", "www", "api",
                        fz.text(r, 12), r.choice(fz.NASTY_STRINGS)])
        host = r.choice(["", "localhost", "localhost:8094", "acme.example.com",
                         "acme-webdav.example.com", "login.example.com", "LOGIN.example.com",
                         "www.example.com", "-x.example.com", "a.b", ".." * 3,
                         fz.text(r, 30) + ".example.com:99999"])
        headers = {} if hdr is None else {"x-tenant": hdr}
        msg = fz.where(salt, i, (hdr, host))
        t = extract_tenant(headers, host, "default")
        assert t == "default" or t.strip().lower() not in reserved, msg
        explicit = (hdr or "").strip(" \t")
        if explicit and explicit.lower() not in reserved:
            # Decision 1: an explicit name is the tenant-name rule's answer --
            # lower-cased when it fully matches [a-z0-9_]+, else "" (a 400).
            want = explicit.lower() if (explicit.isascii()
                                        and re.fullmatch(r"[a-z0-9_]+", explicit.lower())) else ""
            assert t == want, msg
        elif t != "default":
            # A Host label is the default or a valid tenant name, never anything else.
            assert re.fullmatch(r"[a-z0-9_]+", t), msg


def test_fuzz_decode_basic_never_raises():
    salt = "basic-auth"
    r = fz.rng(salt)
    for i in range(fz.iterations()):
        k = r.random()
        if k < 0.4:
            raw = r.choice(["u:p", "u", ":", "u:p:q", "\x00:\x00", "é:é", ""]).encode()
            hv = "Basic " + base64.b64encode(raw + bytes([r.getrandbits(8)]) * r.randint(0, 2)).decode()
        elif k < 0.7:
            hv = "Basic " + fz.text(r, 40)
        else:
            hv = r.choice(["", "Bearer x", "basic dTpw", "Basic", "Basic ", fz.long_string(r)])
        msg = fz.where(salt, i, hv)
        out = decode_basic(hv)
        if out is not None:
            user, pw = out
            assert hv.startswith("Basic ") and isinstance(user, str) and ":" not in user, msg


def test_fuzz_schema_name_is_a_safe_identifier():
    salt = "schema-name"
    r = fz.rng(salt)
    for i in range(fz.iterations()):
        t = r.choice([fz.text(r, 40), r.choice(fz.NASTY_STRINGS), None, "default",
                      'x"; DROP SCHEMA public; --', "a" * 100])
        msg = fz.where(salt, i, t)
        s = schema_name(t)
        assert re.fullmatch(r"tenant_[A-Za-z0-9_]+", s), msg
        if not (t or "").strip():
            assert s == "tenant_default", msg
