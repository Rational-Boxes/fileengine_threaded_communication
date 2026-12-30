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

"""ThreadStore anchor/markup reads against the dev Postgres (BUG-D8 read side).

Writes go through a throwaway tenant (its own schema, dropped afterwards), so
nothing another suite relies on is touched. Skips when no database is reachable.
"""
from __future__ import annotations

import os
import uuid

import pytest

from discussion import store as store_mod
from discussion.config import Config, load_dotenv
from discussion.db import connect_for_tenant
from discussion.schema import schema_name
from discussion.store import ThreadStore


@pytest.fixture
def ts():
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))
    cfg = Config()
    tenant = f"fixverify{uuid.uuid4().hex[:10]}"
    try:
        connect_for_tenant(cfg, tenant, provision=True).close()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"no discussion database: {e}")
    s = ThreadStore(cfg)
    s.tenant = tenant
    yield s
    with connect_for_tenant(cfg, tenant) as conn, conn.cursor() as cur:
        cur.execute(f'DROP SCHEMA IF EXISTS "{schema_name(tenant)}" CASCADE')
        conn.commit()


def test_an_over_deep_stored_anchor_and_markup_are_served_as_null(ts):
    anchor = {"kind": "model-viewpoint", "viewpoint": {"camera": [1.5, 2, 3]}}
    t = ts.create_thread(ts.tenant, file_uid="f-" + uuid.uuid4().hex, version="v1", title="t",
                         body="b", body_text="b", opened_by="bob", anchor=anchor,
                         markup={"m": 1})
    assert t["anchor"] == anchor                      # ordinary anchors round-trip
    depth = store_mod._STORED_JSON_MAX_DEPTH + 50
    deep = '{"k":' * depth + '"x"' + "}" * depth
    with connect_for_tenant(ts.config, ts.tenant) as conn, conn.cursor() as cur:
        # As a row written before the bound existed would be.
        cur.execute("UPDATE threads SET anchor = %s::jsonb WHERE id = %s", (deep, t["id"]))
        cur.execute("UPDATE comments SET markup = %s::jsonb WHERE thread_id = %s",
                    (deep, t["id"]))
        conn.commit()
    listed = ts.list_threads(ts.tenant, t["file_uid"])
    assert [x["anchor"] for x in listed] == [None]
    got = ts.get_thread(ts.tenant, t["id"])
    assert got["anchor"] is None and got["comments"][0]["markup"] is None
