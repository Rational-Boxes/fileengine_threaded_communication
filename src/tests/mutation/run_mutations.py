#!/usr/bin/env python3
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

"""Curated mutation harness: does the suite FAIL when the logic is wrong?

Each case names a source file, an exact snippet that must occur exactly once,
its mutant, and the test selector expected to kill it. One mutant at a time is
written into the working tree, only the selected tests run, and the original
bytes are ALWAYS restored (try/finally + SIGINT/SIGTERM). The harness refuses to
start if any target file has uncommitted changes, so it can never clobber work.

    python3 src/tests/mutation/run_mutations.py            # all cases
    python3 src/tests/mutation/run_mutations.py D03 D08    # some cases
    python3 src/tests/mutation/run_mutations.py --list

Exit status: 0 when every mutant is killed, 1 when any survived or errored.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SRC = "src/discussion/"
T = "src/tests/"


@dataclass
class Case:
    id: str
    file: str
    find: str
    replace: str
    tests: list
    what: str


CASES = [
    Case("D01", SRC + "threads_api.py", "    if len(body) > limit:", "    if len(body) >= limit:",
         [T + "test_threads.py", T + "test_fuzz_inputs.py"], "comment length limit off by one"),
    Case("D02", SRC + "threads_api.py",
         '    await _require(request, ident, file_uid, "r")\n    text = _clean_body(request, (body or {}).get("body"))\n    version =',
         '    text = _clean_body(request, (body or {}).get("body"))\n    version =',
         [T + "test_threads.py"], "open a thread on a file without READ"),
    Case("D03", SRC + "threads_api.py", "        if parent_thread != thread_id:",
         "        if parent_thread is None:", [T + "test_threads.py"],
         "reply may name a parent comment from ANOTHER thread"),
    Case("D04", SRC + "threads_api.py",
         '    if comment["author"] != ident.user:\n        raise HTTPException(status_code=403, detail="only the author may edit a comment")',
         '    if False:\n        raise HTTPException(status_code=403, detail="only the author may edit a comment")',
         [T + "test_threads.py"], "anyone may edit anyone's comment"),
    Case("D05", SRC + "threads_api.py", '    allowed = meta["opened_by"] == ident.user',
         "    allowed = True", [T + "test_threads.py"], "anyone may resolve any thread"),
    Case("D06", SRC + "targets.py",
         "if principal is None or not permissions.can_read(principal, file_uid):",
         "if principal is None:", [T + "test_threads.py", T + "test_fuzz_inputs.py"],
         "mention someone who cannot READ the file"),
    Case("D07", SRC + "targets.py", "        if not key or key in seen:", "        if not key:",
         [T + "test_fuzz_inputs.py", T + "test_threads.py"], "duplicate mention targets kept"),
    Case("D08", SRC + "permissions.py", "        key = (identity.tenant, identity.user, file_uid)",
         '        key = (identity.tenant, "", file_uid)',
         [T + "test_permissions_cache.py", T + "test_permissions_unit.py"],
         "READ cache shared across users (cross-user grant)"),
    Case("D09", SRC + "permissions.py", "            return bool(mf.entity_exists(file_uid))\n        except Exception:\n            log.warning(\"permission check failed",
         "            return True\n        except Exception:\n            log.warning(\"permission check failed",
         [T + "test_permissions_unit.py"], "a grant on a missing uid allowed (core fails open)"),
    Case("D10", SRC + "permissions.py",
         '            log.warning("permission check failed for %s on %s", perm, file_uid, exc_info=True)\n            return False',
         '            log.warning("permission check failed for %s on %s", perm, file_uid, exc_info=True)\n            return True',
         [T + "test_permissions_unit.py"], "permission check fails OPEN on a core error"),
    Case("D11", SRC + "tenant_access.py", 'if ch in "\\\\*()\\x00" else ch',
         'if ch in "*()\\x00" else ch', [T + "test_ldap_filter_escaping.py", T + "test_fuzz_inputs.py"],
         "backslash no longer escaped in LDAP filters"),
    Case("D12", SRC + "http_auth.py", "    if explicit and explicit.lower() not in reserved:",
         "    if explicit:", [T + "test_reserved_tenant_labels.py", T + "test_fuzz_inputs.py"],
         "X-Tenant may name a reserved label (login)"),
    Case("D13", SRC + "reviews_api.py", "        limit=limit + 1, finished_within_days",
         "        limit=limit, finished_within_days", [T + "test_reviews.py", T + "test_fuzz_inputs.py"],
         "reviews pagination never reports truncated"),
    Case("D14", SRC + "markdown_text.py", '_EMPHASIS = re.compile(r"(\\*\\*|__|\\*|_|~~)")',
         '_EMPHASIS = re.compile(r"(\\*\\*|__|\\*|~~)")', [T + "test_markdown.py", T + "test_fuzz_inputs.py"],
         "underscore emphasis left in the search projection"),
    Case("D15", SRC + "consumer.py", '            if etype == "file.updated" and uid:',
         '            if etype == "file.created" and uid:', [T + "test_consumer.py"],
         "new versions no longer mark prior-version anchors stale"),
    Case("D16", SRC + "schema.py", '_UNSAFE = re.compile(r"[^A-Za-z0-9_]")',
         '_UNSAFE = re.compile(r"[^A-Za-z0-9_\\-\\"]")', [T + "test_schema.py", T + "test_fuzz_inputs.py"],
         "schema name may carry a quote (identifier injection)"),
    Case("D17", SRC + "dashboard_api.py",
         '        if await _readable(request, ident, r["file_uid"]) and await _live(request, ident, r["file_uid"]):\n            out.append(r)\n    # Which document',
         '        out.append(r)\n    # Which document', [T + "test_dashboard.py"],
         "attention feed no longer READ-filtered"),
    # ── fix/hardening-findings regressions ──
    Case("D18", SRC + "validation.py", "    if not isinstance(value, str):\n        raise _bad(f\"{field} must be a string\")",
         "    if False:\n        raise _bad(f\"{field} must be a string\")",
         [T + "test_product_bugs_pinned.py"], "BUG-D1/D2/D4: non-string field is a 500 again"),
    Case("D19", SRC + "validation.py",
         "    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):",
         "    if False:", [T + "test_product_bugs_pinned.py", T + "test_validation.py"],
         "BUG-D3: mentions not a list of strings"),
    Case("D20", SRC + "validation.py", "        if depth > limit:", "        if depth > limit + 1:",
         [T + "test_validation.py"], "anchor/markup depth bound off by one"),
    Case("D21", SRC + "validation.py", "    if size > max_bytes:", "    if size > max_bytes + 1:",
         [T + "test_validation.py"], "anchor/markup size bound off by one"),
    Case("D22", SRC + "validation.py", '        elif isinstance(node, float) and not math.isfinite(node):\n            return "a non-finite number (NaN/Infinity)"',
         "        elif False:\n            pass",
         [T + "test_product_bugs_pinned.py"], "BUG-D6: NaN in anchor/markup accepted"),
    Case("D23", SRC + "validation.py", '_UNSTORABLE = re.compile("[\\x00\\ud800-\\udfff]")',
         '_UNSTORABLE = re.compile("[\\ud800-\\udfff]")', [T + "test_validation.py"],
         "NUL in a body accepted (Postgres TEXT rejects it)"),
    Case("D24", SRC + "validation.py", "    if value is not None and _depth_exceeds(value, max_depth):",
         "    if False:", [T + "test_validation.py"],
         "BUG-D8 read side: a stored over-deep row 500s the listing"),
    Case("D25", SRC + "store.py", "    if k in _OPAQUE_JSON:", "    if False:",
         [T + "test_validation.py"], "BUG-D8 read side: store does not mask over-deep rows"),
    Case("D26", SRC + "markdown_text.py", r'_LINK = re.compile(r"\[([^\[\]]*)\]\([^)\[]*\)")',
         r'_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")', [T + "test_product_bugs_pinned.py"],
         "BUG-D7: link projection quadratic again"),
    Case("D27", SRC + "markdown_text.py", r'_LIST_MARKER = re.compile(r"^[ \t]*(?:[-*+]|\d+\.)[ \t]+", re.MULTILINE)',
         r'_LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+", re.MULTILINE)',
         [T + "test_product_bugs_pinned.py"], "list-marker projection quadratic on newlines"),
    Case("D28", SRC + "threads_api.py",
         "                             max_chars=request.app.state.config.max_redaction_reason_chars)",
         "                             max_chars=None)", [T + "test_validation.py"],
         "redaction reason unbounded"),
    Case("D29", SRC + "consumer.py", "        except (ValueError, TypeError, RecursionError):\n            log.warning(\"an event payload is not UTF-8 JSON; it will be dead-lettered\")",
         "        except TypeError:\n            log.warning(\"an event payload is not UTF-8 JSON; it will be dead-lettered\")",
         [T + "test_product_bugs_pinned.py", T + "test_validation.py"],
         "BUG-D9: a bad payload fails the whole read batch"),
    Case("D30", SRC + "app.py", "    install_validation_handler(app)\n", "    pass\n",
         [T + "test_validation.py"], "BUG-D6: the 422 echoes NaN and becomes a 500"),
    # --- decision 6 (2026-12-30): consumer retry + dead-letter -----------------
    Case("D31", SRC + "consumer.py", "            source.ack([msg_id])\n            self._attempts.pop(msg_id, None)\n            self.handled += 1",
         "            self._attempts.pop(msg_id, None)\n            self.handled += 1",
         [T + "test_consumer_retry.py"], "a handled entry is never acked (re-delivered forever)"),
    Case("D32", SRC + "consumer.py", "            except Exception as e:  # noqa: BLE001 - counted, retried, then diverted\n",
         "            except Exception as e:  # noqa: BLE001 - counted, retried, then diverted\n                source.ack([msg_id]); continue\n",
         [T + "test_consumer_retry.py"], "a failed entry is acked anyway (the old lost-message behaviour)"),
    Case("D33", SRC + "consumer.py", "        if self._replay:\n            pending = source.read_pending(count)",
         "        if False:\n            pending = source.read_pending(count)",
         [T + "test_consumer_retry.py"], "the pending list is never re-read"),
    Case("D34", SRC + "consumer.py", "                if n >= limit:\n                    acked += self._divert(",
         "                if n > limit:\n                    acked += self._divert(",
         [T + "test_consumer_retry.py"], "dead-letter after N+1 attempts, not N"),
    Case("D35", SRC + "consumer.py", "                if not self._db_healthy():\n                    log.exception(",
         "                if False:\n                    log.exception(",
         [T + "test_consumer_retry.py"], "an outage counts attempts (good events dead-lettered)"),
    Case("D36", SRC + "consumer.py", "            if event is None:\n                # Poison",
         "            if event is None:\n                source.ack([msg_id]); continue\n                # Poison",
         [T + "test_consumer_retry.py"], "an unparseable payload is acked unseen instead of dead-lettered"),
    Case("D37", SRC + "consumer.py", "            if claimed:\n                log.warning(",
         "            if False:\n                log.warning(",
         [T + "test_consumer_retry.py"], "idle entries of another consumer are never claimed"),
    Case("D38", SRC + "consumer.py", "            log.exception(\"failed recording share notification %s\", etype)\n            raise\n",
         "            log.exception(\"failed recording share notification %s\", etype)\n",
         [T + "test_consumer_retry.py"], "a failed share notification is swallowed and acked"),
    Case("D39", "src/discussion/config.py", "    if v < 1:\n", "    if v < 0:\n",
         [T + "test_consumer_retry.py"], "retry config 0 accepted (0 attempts / busy claim loop)"),
    Case("D48", "src/discussion/config.py", '            _refuse(f"{key}={raw!r} is not an integer")\n',
         "            pass\n", [T + "test_consumer_retry.py"],
         "a non-numeric DISC_* value silently falls back to the default"),
    Case("D49", "src/discussion/config.py",
         '        _refuse(f"{key}={os.environ.get(key)!r} is out of range (must be >= 1)")\n',
         "        return default\n", [T + "test_consumer_retry.py"],
         "an out-of-range retry value silently falls back to the default"),
    # --- decision 1 (2026-12-30): tenant name rule -----------------------------
    Case("D40", SRC + "http_auth.py", "        return valid_tenant_name(explicit)\n", "        return explicit\n",
         [T + "test_tenant_name_rule.py"], "an unusable X-Tenant is passed through"),
    Case("D41", SRC + "http_auth.py", "            return valid_tenant_name(raw) or default", "            return first",
         [T + "test_tenant_name_rule.py"], "a Host label outside the rule is used as the tenant"),
    Case("D42", SRC + "tenant_access.py", "return name if TENANT_NAME.fullmatch(name) else \"\"",
         "return name if TENANT_NAME.match(name) else \"\"", [T + "test_tenant_name_rule.py"], "tenant rule: match() admits a valid prefix"),
    Case("D43", SRC + "tenant_access.py", "if not isinstance(value, str) or not value.isascii():",
         "if not isinstance(value, str):", [T + "test_tenant_name_rule.py"], "tenant rule: KELVIN SIGN folds to 'k'"),
    Case("D44", SRC + "deps.py", "    if not tenant:     # an X-Tenant that is not a tenant name: refused, never passed on\n        raise HTTPException(status_code=400, detail=\"invalid X-Tenant\")\n",
         "", [T + "test_tenant_name_rule.py"], "REST door does not refuse an unusable X-Tenant"),
    Case("D45", SRC + "api.py", "    tenant = valid_tenant_name(explicit) if explicit else config.tenant\n",
         "    tenant = explicit or config.tenant\n", [T + "test_tenant_name_rule.py"], "/auth/token passes X-Tenant through"),
    Case("D46", SRC + "live_api.py", "    tenant = (valid_tenant_name(raw_tenant) if raw_tenant\n",
         "    tenant = (raw_tenant if raw_tenant\n", [T + "test_tenant_name_rule.py"], "live ?tenant= passed through"),
    Case("D47", SRC + "mcp_server.py", "        if not tenant:     # an X-Tenant that is not a tenant name: refused, never passed on\n",
         "        if False:\n", [T + "test_tenant_name_rule.py"], "MCP door does not refuse an unusable X-Tenant"),

]


def _git_clean(path: str) -> bool:
    r = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", path], cwd=REPO)
    return r.returncode == 0


def _purge_bytecode(path: Path) -> None:
    """A mutant and its original are often the same size, and a restore lands in
    the same second: Python's mtime+size pyc check then keeps running the MUTANT
    after the source is restored. (This happened while building the harness and
    made later baselines fail.) So never write bytecode, and drop any that exists."""
    cache = path.parent / "__pycache__"
    for pyc in cache.glob(path.stem + ".*.pyc") if cache.is_dir() else []:
        pyc.unlink()


def _run(tests) -> int:
    env = dict(os.environ, PYTHONPATH="src", PYTHONDONTWRITEBYTECODE="1",
               FUZZ_ITERATIONS=os.environ.get("FUZZ_ITERATIONS", "100"))
    r = subprocess.run([sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider",
                        *tests], cwd=REPO, env=env, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=600)
    return r.returncode


def main(argv) -> int:
    if "--list" in argv:
        for c in CASES:
            print(f"{c.id}  {c.file}  {c.what}")
        return 0
    chosen = [c for c in CASES if not argv or c.id in argv]
    for c in chosen:
        if not _git_clean(c.file):
            print(f"REFUSING: {c.file} has uncommitted changes (commit or stash first)")
            return 2
        n = (REPO / c.file).read_text().count(c.find)
        if n != 1:
            print(f"BAD CASE {c.id}: snippet occurs {n} times in {c.file}")
            return 2

    results = []
    for c in chosen:
        path = REPO / c.file
        original = path.read_bytes()
        _purge_bytecode(path)
        if _run(c.tests) != 0:
            results.append((c, "ERROR (selected tests fail without the mutant)"))
            print(f"{c.id:4} {results[-1][1]}", flush=True)
            continue

        def _restore(*_a):
            path.write_bytes(original)
            raise SystemExit(130)
        old_int = signal.signal(signal.SIGINT, _restore)
        old_term = signal.signal(signal.SIGTERM, _restore)
        try:
            path.write_bytes(original.decode().replace(c.find, c.replace, 1).encode())
            rc = _run(c.tests)
        finally:
            path.write_bytes(original)
            _purge_bytecode(path)
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
        status = "killed" if rc in (1, 2) else ("ERROR (no tests ran)" if rc == 5 else
                                                 "SURVIVED" if rc == 0 else f"ERROR rc={rc}")
        results.append((c, status))
        print(f"{c.id:4} {status:9} {c.file}: {c.what}", flush=True)

    killed = sum(1 for _, s in results if s == "killed")
    print(f"\n{killed}/{len(results)} killed")
    for c in chosen:
        assert _git_clean(c.file), f"{c.file} NOT restored"
    return 0 if killed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
