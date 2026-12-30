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

"""Decision 1 (2026-12-30): a tenant from a request is a tenant only if it fully
matches ``[a-z0-9_]+`` after lower-casing.

- an explicit ``X-Tenant`` outside the rule: 400, never passed through and never
  swapped for the Host's tenant (a reserved name is still ignored, as before);
- a Host label outside the rule (after the ``<tenant>-<iface>`` split): no
  tenant, i.e. the configured default;
- ``?tenant=`` on the live WebSocket: refused (4400);
- a case variant is lower-cased first.
"""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from discussion.app import build_app
from discussion.config import Config
from discussion.http_auth import extract_tenant
from discussion.tenant_access import valid_tenant_name

from . import fuzz_util as fz
from .test_threads import FakePerms, _auth, _fake_auth

RULE = re.compile(r"[a-z0-9_]+")


@pytest.fixture(autouse=True)
def _no_login_override(monkeypatch):
    monkeypatch.delenv("LOGIN_SUBDOMAIN", raising=False)


@pytest.mark.parametrize("raw,want", [
    ("acme", "acme"), ("ACME", "acme"), ("Acme_1", "acme_1"), ("_", "_"), ("0", "0"),
    ("", ""), ("ac-me", ""), ("ac.me", ""), ("ac me", ""), ("acme\n", ""), ("acme\x00", ""),
    ("Kcme", ""), ("ａｃｍｅ", ""), ("acmé", ""), ("\ud800", ""), (None, ""), (7, ""),
])
def test_valid_tenant_name(raw, want):
    assert valid_tenant_name(raw) == want


@pytest.mark.parametrize("hdr,host,want", [
    ("acme", "x.example.com", "acme"),
    ("ACME", "x.example.com", "acme"),          # case variant lower-cased
    (" acme\t", "x.example.com", "acme"),       # HTTP OWS only
    ("ac-me", "beta.example.com", ""),          # refused, not swapped for beta
    ("acme\n", "beta.example.com", ""),
    ("acme.evil", "", ""),
    ("ou=x,dc=y", "", ""),
    ("login", "acme.example.com", "acme"),      # reserved: ignored, as before
    (None, "acme-drive.example.com", "acme"),
    (None, "ACME.example.com", "acme"),
    (None, "ac_me-x.example.com", "ac_me"),
    (None, "a%2eb.example.com", "default"),     # a label outside the rule: no tenant
    (None, "a b.example.com", "default"),
    (None, "Kcme.example.com", "default"),
    (None, "localhost:8094", "default"),
])
def test_extract_tenant_applies_the_rule(hdr, host, want):
    headers = {} if hdr is None else {"x-tenant": hdr}
    assert extract_tenant(headers, host, "default") == want


def test_fuzz_extract_tenant_returns_a_valid_name_or_refuses():
    salt = "tenant-rule"
    r = fz.rng(salt)
    for i in range(fz.iterations()):
        hdr = r.choice([None, "", fz.text(r, 10), r.choice(fz.NASTY_STRINGS),
                        "".join(r.choice("aZ09_-. \n") for _ in range(r.randint(1, 8)))])
        host = r.choice(["", fz.text(r, 12) + ".example.com",
                         "".join(r.choice("aZ09_-.%") for _ in range(r.randint(1, 8))) + ".x.com"])
        headers = {} if hdr is None else {"x-tenant": hdr}
        t = extract_tenant(headers, host, "default")
        msg = fz.where(salt, i, (hdr, host))
        assert t == "" or t == "default" or RULE.fullmatch(t), msg
        if t == "":
            assert hdr and hdr.strip(" \t"), msg    # only an explicit header refuses


# ------------------------------ the routes -----------------------------------

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("discussion.api.authenticate", _fake_auth)
    monkeypatch.setattr("discussion.http_auth.authenticate", _fake_auth)
    seen = []

    def spy(cfg, username, password, tenant=None):
        seen.append(tenant)
        return _fake_auth(cfg, username, password, tenant)

    monkeypatch.setattr("discussion.api.authenticate", spy)
    monkeypatch.setattr("discussion.http_auth.authenticate", spy)
    app = build_app(Config(), permissions=FakePerms(reads={"f1"}))
    return TestClient(app, raise_server_exceptions=False), seen


BAD = ["ac-me", "ac.me", "a b", "acme\x01", "*", "ou=acme", "acmé".encode("utf-8")]


@pytest.mark.parametrize("hdr", BAD)
def test_an_unusable_x_tenant_is_400_and_never_authenticated(client, hdr):
    c, seen = client
    r = c.get("/whoami", headers={**_auth("bob"), "X-Tenant": hdr})
    assert r.status_code == 400 and r.json()["detail"] == "invalid X-Tenant"
    r = c.post("/auth/token", json={"username": "bob", "password": "pw"}, headers={"X-Tenant": hdr})
    assert r.status_code == 400
    assert seen == []


def test_a_case_variant_x_tenant_is_lower_cased(client):
    c, seen = client
    r = c.get("/whoami", headers={**_auth("bob"), "X-Tenant": "AcMe"})
    assert r.status_code == 200 and r.json()["tenant"] == "acme"
    r = c.post("/auth/token", json={"username": "bob", "password": "pw"}, headers={"X-Tenant": "ACME"})
    assert r.status_code == 200
    assert seen == ["acme", "acme"]


def test_a_host_label_outside_the_rule_is_the_default(client):
    c, seen = client
    r = c.get("/whoami", headers={**_auth("bob"), "Host": "a%2eb.example.com"})
    assert r.status_code == 200 and r.json()["tenant"] == Config().tenant


@pytest.mark.parametrize("q", ["ac-me", "a.b", "ACME%0A", "%20acme"])
def test_a_live_tenant_query_outside_the_rule_is_refused(client, q):
    c, seen = client
    with c.websocket_connect(f"/files/f1/live?tenant={q}", headers=_auth("bob")) as ws:
        msg = ws.receive_json()
    assert msg == {"type": "error", "error": "invalid tenant"}
    assert seen == []


def test_a_live_tenant_query_case_variant_is_lower_cased(client):
    c, seen = client
    with c.websocket_connect("/files/f1/live?tenant=ACME", headers=_auth("bob")) as ws:
        assert ws.receive_json()["type"] == "presence"
    assert seen == ["acme"]


def test_the_mcp_door_refuses_an_unusable_x_tenant(monkeypatch):
    from discussion import mcp_server

    calls = []

    async def inner(scope, receive, send):
        calls.append(scope)

    monkeypatch.setattr("discussion.http_auth.resolve_identity",
                        lambda *a, **k: calls.append("resolve"))
    mw = mcp_server.AuthMiddleware(inner, Config(), store=None)
    sent = []

    async def send(msg):
        sent.append(msg)

    async def receive():
        return {"type": "http.request"}

    import asyncio
    scope = {"type": "http", "path": "/mcp", "headers": [(b"x-tenant", b"ac-me"),
                                                         (b"authorization", b"Basic eDp5")]}
    asyncio.run(mw(scope, receive, send))
    assert sent[0]["status"] == 400 and calls == []
