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

"""``Permissions.check`` / ``can_read`` against a fake core client.

Every API test replaces Permissions wholesale (FakePerms), and the cache test
replaces ``check`` with an always-True stub as the only user, so nothing tested
the real decision: fail-closed on errors, the ``entity_exists`` pairing that
compensates for the core's CheckPermission answering TRUE for a missing uid,
and a cache keyed per (tenant, user, file) — a cache keyed by file alone would
hand one user's READ to another and no test would notice.
"""
from __future__ import annotations

import pytest

from discussion.config import Config
from discussion.ldap_auth import Identity
from discussion.permissions import Permissions

from . import fuzz_util as fz


class _MF:
    def __init__(self, grants, exists, boom=None):
        self.grants, self.exists, self.boom, self.closed = grants, exists, boom, False
        self.asked = []

    def check_permission(self, file_uid, perm, tenant=None):
        self.asked.append((file_uid, perm, tenant))
        if self.boom:
            raise self.boom
        return (self.user, file_uid, perm) in self.grants

    def entity_exists(self, file_uid):
        return file_uid in self.exists

    def close(self):
        self.closed = True


@pytest.fixture
def core(monkeypatch):
    state = {"grants": set(), "exists": set(), "boom": None, "build_fails": False, "made": []}

    def client_for(identity, config):
        if state["build_fails"]:
            raise RuntimeError("core unreachable")
        mf = _MF(state["grants"], state["exists"], state["boom"])
        mf.user = identity.user
        state["made"].append(mf)
        return mf
    monkeypatch.setattr("discussion.core_client.client_for", client_for)
    return state


BOB = Identity(user="bob", tenant="acme")
CAROL = Identity(user="carol", tenant="acme")


def test_granted_and_existing_is_allowed_and_the_client_is_closed(core):
    core["grants"].add(("bob", "f1", "r"))
    core["exists"].add("f1")
    assert Permissions(Config()).check(BOB, "f1", "r") is True
    assert core["made"][-1].closed and core["made"][-1].asked == [("f1", "r", "acme")]


def test_a_grant_on_a_missing_uid_is_denied(core):
    """The core's CheckPermission is TRUE for a non-existent uid; the existence
    check is what turns that into a denial."""
    core["grants"].add(("bob", "ghost", "r"))
    assert Permissions(Config()).check(BOB, "ghost", "r") is False


def test_no_grant_is_denied_even_if_the_file_exists(core):
    core["exists"].add("f1")
    assert Permissions(Config()).check(BOB, "f1", "r") is False


@pytest.mark.parametrize("fault", ["build", "rpc"])
def test_errors_fail_closed(core, fault):
    core["grants"].add(("bob", "f1", "r"))
    core["exists"].add("f1")
    if fault == "build":
        core["build_fails"] = True
    else:
        core["boom"] = RuntimeError("deadline exceeded")
    assert Permissions(Config()).check(BOB, "f1", "r") is False


@pytest.mark.parametrize("uid", ["", None])
def test_an_empty_uid_is_denied_without_asking(core, uid):
    assert Permissions(Config()).check(BOB, uid, "r") is False
    assert core["made"] == []


def test_the_read_cache_is_per_user(core):
    core["grants"].add(("bob", "f1", "r"))
    core["exists"].add("f1")
    p = Permissions(Config())
    assert p.can_read(BOB, "f1") is True
    assert p.can_read(CAROL, "f1") is False, "bob's cached READ answered for carol"
    assert p.can_read(Identity(user="bob", tenant="other"), "f1") is True   # asks again
    assert len(core["made"]) == 3


def test_a_cached_denial_is_also_per_user(core):
    core["exists"].add("f1")
    p = Permissions(Config())
    assert p.can_read(CAROL, "f1") is False
    core["grants"].add(("bob", "f1", "r"))
    assert p.can_read(BOB, "f1") is True


def test_invalidation_is_scoped_to_its_tenant_and_file(core):
    core["grants"].update({("bob", "f1", "r"), ("bob", "f2", "r")})
    core["exists"].update({"f1", "f2"})
    p = Permissions(Config())
    p.can_read(BOB, "f1"), p.can_read(BOB, "f2")
    n = len(core["made"])
    p.invalidate_resource("other", "f1")          # another tenant: no effect
    p.invalidate_resource("acme", "f2")
    p.can_read(BOB, "f1"), p.can_read(BOB, "f2")
    assert len(core["made"]) == n + 1             # only f2 was re-checked


def test_write_is_checked_with_the_w_bit(core):
    core["grants"].add(("bob", "f1", "r"))
    core["exists"].add("f1")
    assert Permissions(Config()).can_write(BOB, "f1") is False
    core["grants"].add(("bob", "f1", "w"))
    assert Permissions(Config()).can_write(BOB, "f1") is True


def test_fuzz_cached_reads_always_match_the_uncached_decision(core):
    """Random grant tables, users, tenants and uids (incl. hostile ones), asked
    in random order through ONE cache: every answer equals a fresh check."""
    salt = "perm-cache"
    r = fz.rng(salt)
    users = ["bob", "carol", "", "BOB", "bоb"]
    tenants = ["acme", "beta", ""]
    uids = ["f1", "f2", "", "../f1", "f1\x00", "x" * 1000]
    for i in range(max(1, fz.iterations() // 4)):
        core["grants"].clear()
        core["exists"].clear()
        core["grants"].update((u, f, "r") for u in users for f in uids if r.random() < 0.3)
        core["exists"].update(f for f in uids if r.random() < 0.7)
        p = Permissions(Config())
        for _ in range(20):
            ident = Identity(user=r.choice(users), tenant=r.choice(tenants))
            uid = r.choice(uids)
            want = bool(uid) and (ident.user, uid, "r") in core["grants"] and uid in core["exists"]
            assert p.can_read(ident, uid) is want, fz.where(salt, i, (ident, uid))
