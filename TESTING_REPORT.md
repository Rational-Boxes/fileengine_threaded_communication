# discussion_threaded_communication — testing report (2026-12-30)

Branch `test/hardening-mutation-fuzz`, cut from local `main` (b4b09e1). Tests only:
no file under `src/discussion/` was changed.

## Scope and how to run

```sh
PYTHONPATH=src python3 -m pytest src/tests -q                  # whole suite
python3 src/tests/mutation/run_mutations.py                    # mutation harness (all cases)
python3 src/tests/mutation/run_mutations.py D03 D08            # selected cases; --list to list
FUZZ_ITERATIONS=1000 FUZZ_SEED=7 PYTHONPATH=src python3 -m pytest src/tests -q -k fuzz
```

* `FUZZ_ITERATIONS` (default 200) bounds every fuzz loop. HTTP-level targets run a quarter
  of it. `FUZZ_SEED` (default 20261230) seeds every loop, and failure messages carry both.
* The harness (same design as audit_service's) refuses to run on a target file with
  uncommitted changes. It checks that the selected tests pass unmutated, applies one
  mutant at a time, and always restores the file (`try/finally` plus signal handlers).
  It runs with `PYTHONDONTWRITEBYTECODE=1` and purges the target's `.pyc`, because a
  same-size mutant restored within one second otherwise leaves the mutant's bytecode in
  use.

## Baseline vs after

| | passed | failed | skipped | xfailed (strict) |
|---|---|---|---|---|
| baseline (`main`) | 314 | 0 | 6 | 0 |
| after | 348 | 0 | 6 | 22 |

**Not run:** `test_reviews_store_live.py` (6 tests). It needs the discussion Postgres on
:5434, which was not running. The brief said it was up; no `postgres-db-1` container
exists and the port refuses connections. It was not started, as the brief requires. The
skip reason (`no discussion database: connection failed … 5434`) is truthful. Nothing
here exercised the real `Store` SQL (anchor JSONB, `mark_anchor_stale`), the gRPC core or
LDAP. Every API test uses in-memory fakes.

## Short-circuit findings

| file:line (original) | problem | fix |
|---|---|---|
| `test_ldap_filter_escaping.py:86` | `except Exception: pass` around the sign-in call. A crash after the escaped search (bind, role lookup), and any assertion raised in there, was swallowed. A crash before the search was still caught by `assert seen`. | Removed. The test now asserts the hostile name yields an unauthenticated identity. Measured: unescaping the filter fails the test, and so does a crash at entry. |
| `test_permissions_cache.py` (all) + every API test | The real `Permissions.check` was never run. API tests swap in `FakePerms`, and the cache test replaces `check` with an always-True stub. So fail-closed handling and the `entity_exists` pairing (the core's CheckPermission is TRUE for a missing uid) were untested. Mutants D09 and D10 survived. | `test_permissions_unit.py`: a fake core client covers grant vs existence, both error paths, empty uid, per-user and per-tenant cache keys, scoped invalidation, the W bit, and a cache-vs-fresh fuzz. |
| `test_threads.py:393` (`test_body_validation`) | Tests blank and MAX+1 only. Exactly MAX was never shown to be accepted (D01 `>`→`>=` survived). | The fuzz posts MAX−1, MAX, MAX+1 and 100k and asserts the exact verdict. |
| (none) | Mention dedupe (D07) and underscore stripping in the search projection (D14) were untested. | `test_fuzz_validate_targets_dedupes_and_never_admits_the_unknown`, `test_plaintext_examples`, and the projection fuzz. |
| reviewed, OK | `test_token_revocation.py:364`, `test_token_store_revocation_epoch.py:86` (asserts inside `try/finally`, cleanup only), `test_schema.py:60,72` (`or` across two DDL spellings). | No change. |

## Mutation results (17 cases, final run: 17 killed / 0 survived)

"Pre-existing" shows whether the selectors that existed on `main` killed the mutant (11
were re-run that way). "—" means it was not re-run, but its killing test predates this pass.

| id | file | mutation | killing test(s) | pre-existing | final |
|---|---|---|---|---|---|
| D01 | threads_api.py | length limit `>` → `>=` | test_fuzz_inputs (bodies) | survived | killed |
| D02 | threads_api.py | open thread without the READ check | test_threads | — | killed |
| D03 | threads_api.py | reply parent from another thread | test_threads | — | killed |
| D04 | threads_api.py | anyone may edit any comment | test_threads | — | killed |
| D05 | threads_api.py | anyone may resolve any thread | test_threads | — | killed |
| D06 | targets.py | mention a user without READ | test_threads | killed | killed |
| D07 | targets.py | dedupe of mention targets dropped | test_fuzz_inputs (targets) | survived | killed |
| D08 | permissions.py | READ cache key ignores the user | test_permissions_cache, test_permissions_unit | killed (incidentally, via `invalidate_member`) | killed |
| D09 | permissions.py | grant on a missing uid allowed | test_permissions_unit | survived | killed |
| D10 | permissions.py | check fails OPEN on error | test_permissions_unit | survived | killed |
| D11 | tenant_access.py | backslash not escaped in LDAP filters | test_ldap_filter_escaping | killed | killed |
| D12 | http_auth.py | X-Tenant may name `login` | test_reserved_tenant_labels | killed | killed |
| D13 | reviews_api.py | over-fetch `limit+1` dropped (never truncated) | test_reviews | killed | killed |
| D14 | markdown_text.py | `_` emphasis not stripped | test_fuzz_inputs (markdown) | survived | killed |
| D15 | consumer.py | anchors not marked stale on `file.updated` | test_consumer | — | killed |
| D16 | schema.py | schema name may carry `"` / `-` | test_schema | killed | killed |
| D17 | dashboard_api.py | attention feed not READ-filtered | test_dashboard | — | killed |

No equivalent mutants were kept.

## Fuzz targets (`test_fuzz_inputs.py`, `test_permissions_unit.py`)

| target | iterations | out-of-range classes mixed in | result |
|---|---|---|---|
| POST thread/comment bodies, incl. anchor/markup/mentions/parent/viewpoint (never an unexplained 500; 201 means stored == stripped and ≤ MAX; anchor round-trips) | 50 | wrong types, NaN/±inf, 2**63/2**64, MAX−1/MAX/MAX+1/100k, NUL, lone surrogates, traversal, homoglyphs, 500-deep JSON | pass (D1–D6, D8 recognised) |
| PATCH comment edits | 50 | blank, whitespace, MAX, MAX+1, 100k, NUL, surrogates | pass (D5 recognised) |
| `to_plaintext` (length ≤ input, no `*` `_` `~~`, no triple blank lines, < 2 s) | 200 | MAX-sized `[`, `![`, `[a](`; 100k backticks/fences/`#`/`*_`; NUL, surrogates | pass at MAX size (quadratic beyond = D7) |
| `/reviews` limit + truncated | 50 | 0, −1, 501, 2**63, 2**64, NaN, Infinity, `1e3`, `1.5`, NUL, `%00`, SQL-ish; window −1/3651/2**63 | pass |
| `/dashboard/attention` and `/search` limits (cap = `min(limit, max_results)`) | 50 | as above, plus 201/101; hostile `q` (5000 chars, `*)(uid=*`, `../..`) | pass |
| `escape_filter_value` (no raw specials, exact unescape round-trip) | 200 | `\ * ( ) NUL`, 100k, surrogates, homoglyphs | pass |
| `validate_targets` (dedupe, only resolvable + readable, tenant stamped) | 200 | blank, padded, case/homoglyph, NUL, `*`, traversal, None | pass |
| `extract_tenant` (never a reserved label; explicit header wins; host label lowercased, no `-`/`.`) | 200 | `LOGIN`, `Login `, `www`, empty host, port 99999, `..` | pass |
| `decode_basic` (never raises) | 200 | invalid base64, bad UTF-8, no colon, 100k | pass |
| `schema_name` (`tenant_[A-Za-z0-9_]+`) | 200 | quotes/SQL, NUL, surrogates, 100 chars, None | pass |
| `Permissions.can_read` cache vs fresh decision | 50 | blank/case/homoglyph users, blank tenants, `../f1`, NUL, 1000-char uids | pass |

## Product bugs found (pinned `xfail(strict=True)` in `test_product_bugs_pinned.py`)

Root cause of D1–D4: the routes take `body: dict` with no schema and call `.strip()`, or
iterate, on whatever arrived.

| id | bug | impact |
|---|---|---|
| BUG-D1 | A non-string comment `body` gives a 500, not a 422. Affects open thread, add comment, edit comment and redaction `reason`. | Wrong error, and a stack trace in the logs. |
| BUG-D2 | A non-string thread `title`/`version` gives a 500. | Same as D1. |
| BUG-D3 | `mentions` that are not a list of strings (`5`, `[5]`, `[None, 3]`) give a 500. A plain string is iterated per character, so `"carol"` comes back as five invalid one-letter mentions. | Same as D1. |
| BUG-D4 | A non-string `parent_comment_id` on a reply gives a 500. | Same as D1. |
| BUG-D5 | A lone surrogate (`\udXXX` JSON escape) in a comment is accepted, then cannot be UTF-8 encoded: 500. | The Postgres write would fail the same way. |
| BUG-D6 | NaN/Infinity inside `anchor`/`markup` is accepted: 201 here, rendered as `null`. A bare NaN request body is a 500. | In production psycopg would send the non-JSON token `NaN` and the JSONB insert would fail. Not verified: no database. |
| BUG-D7 | `to_plaintext` is quadratic on unmatched `[` / `![`: about 0.4 s for a legal 10,000-char comment, 1.3 s for 20k, 8 s for 50k. | It runs synchronously inside the async open/add/edit handlers, so it blocks the event loop. |
| BUG-D8 | A `markup`/`anchor` nested about 300 deep is STORED, then the response cannot be serialised (500). Every later `GET /files/{uid}/threads` for that file also 500s. | Any reader can break a file's discussion panel for everyone. **Highest severity.** |
| BUG-D9 | A non-UTF-8 event payload raises inside `RedisEventSource.read()`. | The whole read batch (up to 64 events) is left un-acked and never re-read, instead of one message being dropped. |

## Remaining gaps and recommendations

* Give the thread/comment routes pydantic request models: `body: str`, `title: str`,
  `mentions: list[str]`, and size and depth limits on `anchor`/`markup`. That closes
  D1–D6 and D8 together. Today `anchor`/`markup` are opaque and **unbounded**, while the
  comment body is capped at 10,000 chars. The redaction `reason` is unbounded too.
* A NUL byte in a comment body is accepted (201 against the fake store). Postgres TEXT
  rejects NUL, so production would answer 500. Not pinned: it could not be verified
  without a database.
* Move `to_plaintext` off the event loop and make the link/image regexes linear (D7).
* `schema_name` has no 63-byte cap. Postgres silently truncates longer identifiers, so
  two long tenant ids could collide. Valid tenant ids (≤ 31 chars) cannot reach this.
* Run `test_reviews_store_live.py` and an anchor-staleness test against a real Postgres.
  The `Store` SQL (anchor JSONB, `mark_anchor_stale`, pagination `LIMIT`s) has no
  hermetic coverage.
