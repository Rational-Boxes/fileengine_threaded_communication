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

"""Request-field checks for the thread/comment routes, and a JSON-safe 422.

The routes take ``body: dict`` with no schema. Every field used to be read with
``.strip()`` or iterated as it arrived, so a wrong JSON type was an
AttributeError/TypeError, i.e. HTTP 500 (BUG-D1..D4). These helpers turn each
bad field into the 422 the route already uses for a blank body, with the same
``{"detail": ...}`` envelope.

What PostgreSQL cannot store is refused here too, rather than failing the
INSERT: NUL in TEXT or as ``\\u0000`` in JSONB, a lone UTF-16 surrogate (no UTF-8
encoding, BUG-D5), and NaN/Infinity in JSONB (BUG-D6). ``anchor``/``markup`` are
opaque to the service but are served back to every reader, so their depth and
size are bounded on write (BUG-D8). A row stored before that bound existed is
masked on read by ``readable_json`` instead of 500ing the file's thread list.
"""
from __future__ import annotations

import json
import logging
import math
import re

from fastapi import HTTPException

log = logging.getLogger("discussion.validation")

_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


def _storable(value: str, field: str) -> str:
    if _UNSTORABLE.search(value):
        raise _bad(f"{field} contains a NUL character or an unpaired surrogate")
    return value


def text(value, field: str, *, max_chars: int | None = None) -> str:
    """An optional string field, stripped. Absent or falsy (``None``, ``0``,
    ``[]``…) is ``""``, as the routes' ``(x or "")`` always treated it; only the
    values that used to crash are refused."""
    if not value:
        return ""
    if not isinstance(value, str):
        raise _bad(f"{field} must be a string")
    value = _storable(value, field).strip()
    if max_chars is not None and len(value) > max_chars:
        raise _bad(f"{field} exceeds {max_chars} characters")
    return value


def string_list(value, field: str) -> list:
    """An optional list of strings. ``None``/absent is ``[]``.

    A plain string used to be iterated per character, so ``"carol"`` came back
    as five invalid one-letter mentions (BUG-D3)."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _bad(f"{field} must be a list of strings")
    for v in value:
        _storable(v, field)
    return value


def _depth_exceeds(obj, limit: int) -> bool:
    """Iterative, so a hostile depth cannot exhaust the stack measuring itself."""
    stack = [(obj, 1)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, dict):
            children = node.values()
        elif isinstance(node, list):
            children = node
        else:
            continue
        if depth > limit:
            return True
        stack.extend((c, depth + 1) for c in children)
    return False


def _unstorable_scalar(obj):
    """The first value JSONB cannot hold, or None. Depth is already bounded."""
    stack = [obj]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(k, str) and _UNSTORABLE.search(k):
                    return "a NUL character or an unpaired surrogate"
                stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, float) and not math.isfinite(node):
            return "a non-finite number (NaN/Infinity)"
        elif isinstance(node, str) and _UNSTORABLE.search(node):
            return "a NUL character or an unpaired surrogate"
    return None


def opaque_json(value, field: str, *, max_depth: int, max_bytes: int):
    """An optional opaque JSON value (``anchor``/``markup``), bounded."""
    if value is None:
        return None
    if _depth_exceeds(value, max_depth):
        raise _bad(f"{field} is nested deeper than {max_depth} levels")
    bad = _unstorable_scalar(value)
    if bad:
        raise _bad(f"{field} contains {bad}")
    size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if size > max_bytes:
        raise _bad(f"{field} exceeds {max_bytes} bytes")
    return value


def readable_json(value, field: str, *, max_depth: int):
    """A stored ``anchor``/``markup`` as it is safe to serve.

    A value deeper than the write bound can only be a row stored before the
    bound existed. Serialising one hit the recursion limit and every listing of
    the file's threads answered 500, so one comment broke the discussion panel
    for everyone (BUG-D8). It is served as ``None`` (the "no anchor" shape the
    viewers already handle) and logged; the stored row is left untouched."""
    if value is not None and _depth_exceeds(value, max_depth):
        log.warning("serving %s as null: stored value is nested deeper than %d levels",
                    field, max_depth)
        return None
    return value


# ── a 422 that can always be serialised ────────────────────────────────────

_ECHO_MAX = 200


def _json_safe(v, depth: int = 0):
    """``v`` reduced to something json.dumps can always emit, strictly."""
    if v is None or isinstance(v, (bool, int)):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else repr(v)
    if isinstance(v, str):
        return _UNSTORABLE.sub("�", v[:_ECHO_MAX])
    if depth < 4 and isinstance(v, (list, tuple)):
        return [_json_safe(x, depth + 1) for x in list(v)[:20]]
    if depth < 4 and isinstance(v, dict):
        return {_UNSTORABLE.sub("\ufffd", str(k)[:_ECHO_MAX]): _json_safe(x, depth + 1)
                for k, x in list(v.items())[:20]}
    return _UNSTORABLE.sub("�", repr(v)[:_ECHO_MAX])


def install_validation_handler(app) -> None:
    """FastAPI's default 422 echoes the offending input, so NaN, Infinity, a
    lone surrogate or a deep structure in the request turned the 422 into a
    500 while being reported. Same ``{"detail": [...]}`` envelope, with the
    echoed ``input``/``ctx`` made JSON-safe."""
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request, exc):  # noqa: ARG001
        errors = []
        for err in exc.errors():
            e = {k: v for k, v in dict(err).items() if k not in ("input", "ctx", "url")}
            if "input" in err:
                e["input"] = _json_safe(err["input"])
            if err.get("ctx"):
                e["ctx"] = _json_safe(err["ctx"])
            e["loc"] = _json_safe(list(err.get("loc", ())))
            if "msg" in e:
                e["msg"] = _json_safe(e["msg"])
            errors.append(e)
        return JSONResponse(status_code=422, content={"detail": errors})
