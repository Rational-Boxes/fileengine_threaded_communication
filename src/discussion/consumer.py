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

"""Consume the core's event stream (SPECIFICATION §8 / M4a).

A background worker (separate process, like CSAI's ingest) that reads
``fileengine:events`` and:
  - file.created/updated/restored → record document_activity (§4/§10a);
    file.updated also marks prior-version threads anchor_stale (§4).
  - file.deleted       → prune the file's document_activity (drop it from the feed).
  - acl.changed        → evict the READ permission cache for that resource (§5).
  - role.assigned / role.member_removed → evict for that member.
  - role.deleted       → evict the whole tenant.
Rendition events (our own kind of output-ish churn) are ignored.

At-least-once delivery via a consumer group (XREADGROUP + XACK). ``handle`` is pure
and unit-tested; ``process`` is one read/handle/ack cycle; ``run_forever`` is the
loop. Launch: ``discuss-consumer``.

RETRY (decision 6, 2026-12-30; the audit_service BUG-A6 fix, with DISC_* keys).
``XREADGROUP ... >`` only returns entries never delivered to the group, so an
un-acked event is invisible to it: before this, a failed handle() was logged and
ACKED anyway, and an event in flight when the process died was never handled.
Now an entry is acked only AFTER it was handled. The consumer re-reads its own
pending list (id ``0``) at start and after every failed cycle, and periodically
XAUTOCLAIMs entries any consumer of the group left idle. An event whose own
handling fails while the database answers counts an attempt; after
``DISC_MAX_HANDLE_ATTEMPTS`` it is diverted to ``DISC_DEAD_LETTER_STREAM`` with its
raw payload and a CRITICAL log. A payload that can never be handled (not UTF-8
JSON, not an object, trimmed from the stream) is diverted at once. A failure the
database is to blame for counts nothing: an outage must never push good events
into the dead-letter stream. Nothing is ever dropped; the dead-letter stream is
never trimmed by this service.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import List, Tuple

from .notifications import KINDS as NOTIFY_KINDS, SYSTEM_ACTOR

log = logging.getLogger("discussion.consumer")

_ACTIVITY = {"file.created": "created", "file.updated": "updated", "file.restored": "restored"}
Entry = Tuple[str, dict]


# The name this service acknowledges erasures under; must match the core's
# FILEENGINE_ERASURE_PARTICIPANTS entry, or the core waits forever for an
# acknowledgement filed under a name it is not looking for.
ERASURE_PARTICIPANT = "discussion"


class EventConsumer:
    def __init__(self, config, *, activity, store, permissions, notifications=None,
                 core=None):
        self.config = config
        self.activity = activity
        self.store = store
        self.permissions = permissions
        # Optional so existing constructions (and tests) keep working; a share
        # event with no store logs and moves on rather than crashing the loop.
        self.notifications = notifications
        # Optional so existing constructions and tests need not grow a gRPC
        # dependency they do not use. Without it an erasure is still honoured
        # locally — the data is destroyed — but cannot be acknowledged, so the
        # core keeps offering it and the sweep will retry. That is the safe
        # direction: unacknowledged is visible, silently-uncomplied is not.
        self.core = core

    # ── Erasure (PROPOSAL_accountability_record.md §5.4) ────────────────────

    def _honour_erasure(self, tenant: str, uid: str, erasure_id: str = "") -> None:
        """Destroy this file's discussion, then say so — or say plainly that we could not."""
        try:
            counts = self.store.erase_file(tenant, uid, erasure_id)
            self.activity.delete_for_file(tenant, uid)
        except Exception as e:            # noqa: BLE001 — the reason must reach the record
            log.error("erasure %s: could not destroy discussion for %s: %s",
                      erasure_id or "(event)", uid, e)
            self._acknowledge(tenant, erasure_id, False, f"destroy failed: {e}")
            raise
        log.info("erased discussion for %s (threads=%s, comments=%s)",
                 uid, counts["threads"], counts["comments"])
        self._acknowledge(
            tenant, erasure_id, True,
            f"destroyed {counts['threads']} thread(s), {counts['comments']} comment(s), "
            "revisions and pre-redaction bodies")

    def _acknowledge(self, tenant: str, erasure_id: str, complied: bool, detail: str) -> None:
        if not erasure_id or self.core is None:
            return
        try:
            state = self.core.acknowledge_erasure(
                erasure_id, ERASURE_PARTICIPANT, complied=complied, detail=detail,
                tenant=tenant)
            log.info("acknowledged erasure %s (complied=%s) -> %s", erasure_id, complied, state)
        except Exception as e:            # noqa: BLE001
            # The destruction already committed. A lost ack delays completion,
            # which is the safe direction; the sweep re-offers it.
            log.warning("erasure %s destroyed locally but ack failed: %s", erasure_id, e)

    def sweep_erasures(self, tenants, limit: int = 100) -> int:
        """The guarantee path (§5.4.5).

        The event bus is fail-open and drop-oldest, so a dropped erasure event
        would leave comments quoting an erased document in place — silently. This
        poll is what the attestation actually counts, and it is how a service that
        was down, or restored from a pre-erasure backup, converges.
        """
        if self.core is None:
            return 0
        # ONE call, across every tenant. `tenants` is accepted for callers that
        # want to narrow it, but the default is all of them: guessing the tenant
        # set from local activity or config was wrong in the quiet direction —
        # an erasure in a tenant we had not been told about sat unacknowledged
        # for ever, with nothing saying so. The core is the authority.
        try:
            pending = self.core.list_pending_erasures(ERASURE_PARTICIPANT, limit=limit,
                                                      all_tenants=True)
        except Exception as e:            # noqa: BLE001
            log.warning("erasure sweep: could not list pending erasures: %s", e)
            return 0

        wanted = set(tenants or [])
        done = 0
        for item in pending:
            # The tenant the ROW carries. Acknowledging into the wrong schema
            # would leave the real erasure outstanding while looking answered.
            tenant = item.get("tenant") or "default"
            if wanted and tenant not in wanted:
                continue
            try:
                self._honour_erasure(tenant, item["uid"], item["erasure_id"])
                done += 1
            except Exception:             # noqa: BLE001 — logged; keep sweeping
                continue
        return done

    def handle(self, event: dict) -> None:
        if event.get("is_rendition"):
            return
        etype = event.get("type", "")
        tenant = event.get("tenant") or "default"
        uid = event.get("file_uid", "")

        if etype in _ACTIVITY:
            if uid:
                self.activity.record(tenant, event_type=_ACTIVITY[etype], file_uid=uid,
                                     version=event.get("version", ""), name=event.get("name", ""),
                                     path=event.get("path", ""), actor=event.get("actor", ""))
            if etype == "file.updated" and uid:
                self.store.mark_anchor_stale(tenant, uid, event.get("version", ""))
        elif etype == "file.deleted" and uid:
            # A soft-deleted file must drop out of the activity feed/digest. Prune its
            # rows at the source so every reader is consistent; file.restored re-records.
            self.activity.delete_for_file(tenant, uid)
        elif etype == "file.erased" and uid:
            # Deliberately its own branch. file.deleted is a SOFT delete the core
            # can reverse, so the threads survive and file.restored brings the
            # activity back. This one is irreversible and the comment bodies —
            # which quote the document — are exactly what has to go.
            self._honour_erasure(tenant, uid, event.get("erasure_id", ""))
        elif etype == "acl.changed" and uid:
            self._invalidate("invalidate_resource", tenant, uid)
        elif etype in ("role.assigned", "role.member_removed"):
            member = event.get("member")
            if member:
                self._invalidate("invalidate_member", tenant, member)
        elif etype == "role.deleted":
            self._invalidate("invalidate_tenant", tenant)
        elif etype.startswith("share."):
            # Share links (spec §10.6). share_service publishes these onto the
            # same stream the core uses, so no new transport is introduced.
            #
            # WHICH events exist is share_service's decision (its
            # `share.attention_events` setting) — this end raises whatever
            # arrives. Gating in both places would mean an operator turning an
            # event on and nothing happening.
            #
            # A drop ALSO arrives as an ordinary file.created, which is handled
            # above. That branch records document ACTIVITY and never writes a
            # notification, so a drop is not raised twice.
            self._share_notification(tenant, etype, event)

    def _share_notification(self, tenant: str, etype: str, event: dict) -> None:
        if self.notifications is None:
            log.warning("share event %s dropped: no notification store", etype)
            return
        creator = event.get("creator") or ""
        if not creator:
            log.warning("share event %s has no creator; nothing to notify", etype)
            return
        kind = etype.replace(".", "_", 1)
        if kind not in NOTIFY_KINDS:
            log.warning("share event %s maps to unknown kind %s", etype, kind)
            return
        # The actor must never be the creator: add() suppresses
        # self-notification, so a creator's own links could otherwise never
        # notify them. An external redeemer is named; a link that simply went
        # dead has no human behind it and gets the reserved system actor.
        actor = event.get("actor") or SYSTEM_ACTOR
        if actor == creator:
            actor = SYSTEM_ACTOR
        try:
            self.notifications.add(
                tenant, user_id=creator, kind=kind,
                file_uid=event.get("file_uid", ""), actor=actor,
                share_link_uid=event.get("link_uid") or None,
                # Denormalized so the row renders without resolving the
                # resource — the point of which is that "your link stopped
                # working" usually means the creator can no longer read it.
                detail_text=event.get("detail") or None)
        except Exception:
            # Re-raised (decision 6): the entry stays pending and is retried,
            # rather than acked with the notification never written.
            log.exception("failed recording share notification %s", etype)
            raise

    def _invalidate(self, method: str, *args) -> None:
        fn = getattr(self.permissions, method, None)
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:
            log.warning("cache invalidation (%s) failed", method, exc_info=True)

    def _start_erasure_sweeper(self) -> None:
        """Poll for erasures we owe, forever, in a daemon thread. Never fatal."""
        # getattr, not self.core: run_forever is exercised against a bare
        # EventConsumer.__new__ in the resilience tests, which have no __init__
        # and so no attributes. The sweeper must not be what breaks that — it is
        # an addition to the loop, not a precondition for it.
        if getattr(self, "core", None) is None:
            log.warning("erasure sweeper not started: no core client")
            return
        import threading

        interval = int(getattr(self.config, "erasure_sweep_interval_s", 60) or 60)

        def loop() -> None:
            while True:
                try:
                    done = self.sweep_erasures([])
                    if done:
                        log.info("erasure sweep honoured %d outstanding erasure(s)", done)
                except Exception:
                    log.exception("erasure sweep failed; retrying next tick")
                time.sleep(interval)

        threading.Thread(target=loop, name="erasure-sweep", daemon=True).start()
        log.info("erasure sweeper started (every %ss, participant=%s)",
                 interval, ERASURE_PARTICIPANT)

    def _tenants_for_sweep(self) -> list:
        """Tenants to poll. Configured list, else the default tenant alone.

        Deliberately explicit rather than discovered: this service has no
        authoritative view of the tenant set, and guessing wrong in the quiet
        direction (missing a tenant) would leave erasures unacknowledged with
        nothing saying so.
        """
        raw = getattr(self.config, "erasure_sweep_tenants", "") or ""
        tenants = [t.strip() for t in raw.split(",") if t.strip()]
        return tenants or [getattr(self.config, "default_tenant", "default") or "default"]

    # ------------------------------ retry state ----------------------------
    def _retry_state(self) -> None:
        """Lazily, so a bare ``EventConsumer.__new__`` (the resilience tests)
        works. Start by re-reading our own pending list: whatever was in flight
        when this consumer last stopped is invisible to '>' reads."""
        if not hasattr(self, "_attempts"):
            self._attempts = {}      # msg id -> failed handles while the DB answered
            self._replay = True
            self._next_claim = 0.0
            self._failed = False
            self.handled = 0
            self.dead_lettered = 0

    def _cfg(self, name: str, default):
        return getattr(getattr(self, "config", None), name, default)

    def _db_healthy(self) -> bool:
        """Does a FRESH database connection answer? Decides whether a failed
        handle() is that event's fault (counts an attempt) or an outage's."""
        probe = getattr(self, "db_probe", None)
        if probe is not None:
            return bool(probe())
        config = getattr(self, "config", None)
        if config is None:
            return True
        try:
            from .db import connect
            conn = connect(config)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
                return True
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - any failure means "not attributable"
            return False

    def _divert(self, source, msg_id: str, reason: str, attempts: int) -> bool:
        """Dead-letter one entry (copy raw, then ack). True when it was acked."""
        log.critical("DISCUSSION EVENT NOT HANDLED: message %s diverted to %s after %d "
                     "attempt(s): %s", msg_id, source.dead_letter_stream, attempts,
                     reason[:_REASON_MAX])
        try:
            source.dead_letter(msg_id, reason, attempts)
        except Exception:
            log.exception("could not dead-letter event %s; it stays pending", msg_id)
            self._replay = self._failed = True
            return False
        self._attempts.pop(msg_id, None)
        self.dead_lettered += 1
        return True

    def _handle_entries(self, source, entries) -> int:
        """Handle each entry; ack each one only after it was handled."""
        limit = max(1, int(self._cfg("max_handle_attempts", 5)))
        acked = 0
        for msg_id, event in entries:
            if event is None:
                # Poison: no retry can make it handleable.
                why = ("entry was trimmed from the stream before it was handled; payload lost"
                       if source.is_trimmed(msg_id) else
                       "payload is not a UTF-8 JSON object")
                acked += self._divert(source, msg_id, why, 1)
                continue
            try:
                self.handle(event)
            except Exception as e:  # noqa: BLE001 - counted, retried, then diverted
                if not self._db_healthy():
                    log.exception("discussion consumer: database unavailable; %s stays "
                                  "pending (no attempt counted)", msg_id)
                    self._replay = self._failed = True
                    break
                n = self._attempts[msg_id] = self._attempts.get(msg_id, 0) + 1
                log.exception("failed handling event %s (attempt %d/%d)", msg_id, n, limit)
                if n >= limit:
                    acked += self._divert(source, msg_id, f"handling failed {n} times: {e!r}", n)
                else:
                    self._replay = self._failed = True
                continue
            source.ack([msg_id])
            self._attempts.pop(msg_id, None)
            self.handled += 1
            acked += 1
        return acked

    def process(self, source) -> int:
        """One cycle: our pending list first when owed, then idle claims, then
        new entries. Returns the number of entries acked."""
        self._retry_state()
        self._failed = False
        count = int(self._cfg("events_read_count", 64))
        if self._replay:
            pending = source.read_pending(count)
            if pending:
                return self._handle_entries(source, pending)
            self._replay = False
        now = time.monotonic()
        if now >= self._next_claim:
            self._next_claim = now + max(1, int(self._cfg("claim_interval_s", 60)))
            try:
                claimed = source.claim_stale(int(self._cfg("claim_min_idle_ms", 300000)), count)
            except Exception:
                log.exception("discussion consumer could not claim idle pending entries")
                claimed = []
            if claimed:
                log.warning("discussion consumer claimed %d idle pending entr(ies)", len(claimed))
                return self._handle_entries(source, claimed)
        return self._handle_entries(source, source.read(count))

    # ------------------------------ run loop -------------------------------
    def run_forever(self, source) -> None:
        source.ensure_group()
        # The erasure guarantee path (§5.4.5), on a timer beside the event loop.
        # The event that triggers a purge is fail-open and drop-oldest by design,
        # so a dropped one would leave comments quoting an erased document in
        # place — silently. In a thread rather than folded into the loop below,
        # which blocks on a read for seconds at a time.
        self._start_erasure_sweeper()
        self._retry_state()
        while True:
            # The whole CYCLE is guarded, not just handle(). Only the per-event
            # work used to be, so anything raised by source.read() or ack() — a
            # dropped connection, a restarted server — escaped the loop and ended
            # the process. Exiting 0 under `restart_policy: always` looks like a
            # clean stop, so the failure showed up as a container quietly
            # restarting every few minutes rather than as an error anyone chased.
            try:
                self.process(source)
            except KeyboardInterrupt:  # pragma: no cover - operator stop
                log.info("discussion consumer stopping")
                return
            except Exception:
                # Back off before retrying: if Redis is genuinely down, an
                # unthrottled loop would spin on failed connections. Whatever
                # was in flight is still pending: re-read it next cycle.
                log.exception("discussion consumer cycle failed; retrying in %ss",
                              CYCLE_BACKOFF_S)
                source.reset()
                self._replay = True
                time.sleep(CYCLE_BACKOFF_S)
                continue
            if self._failed:
                # A pending-list replay does not block; without this a failing
                # handler or a database outage would spin.
                time.sleep(CYCLE_BACKOFF_S)


#: A dead-letter reason is a diagnostic, not a record: keep it bounded.
_REASON_MAX = 500


def _decode(v) -> str:
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)


#: Socket read timeout. Deliberately well above the 5s block used by read(), so a
#: blocking XREADGROUP on an idle stream completes normally rather than racing the
#: socket deadline. Still bounded, so a genuinely hung server is detected.
SOCKET_TIMEOUT_S = 30

#: Pause after a failed cycle, so a persistently unreachable Redis is retried
#: steadily rather than spun on.
CYCLE_BACKOFF_S = 5


class RedisEventSource:
    """XREADGROUP over the core's stream for our consumer group (mirrors CSAI)."""
    def __init__(self, config, consumer_name: str = "worker-1"):
        self.config = config
        self.stream = config.events_stream
        self.group = config.events_group
        self.consumer = consumer_name
        self.dead_letter_stream = getattr(config, "dead_letter_stream", None) \
            or f"{self.stream}:dead:{self.group}"
        self._redis = None
        # Raw fields of the entries handed out by the LAST read, so an entry
        # diverted to the dead-letter stream carries its exact original bytes.
        # Replaced on every read: bounded by the read count.
        self._raw: dict = {}

    def _client(self):
        if self._redis is None:
            import redis
            self._redis = redis.Redis(
                host=self.config.redis_host, port=self.config.redis_port,
                password=self.config.redis_password or None, db=self.config.redis_db,
                # MUST exceed the block time of the read below. redis-py 8 defaults
                # socket_timeout to 5s and this consumer blocks for 5000ms, so on an
                # idle stream the socket gave up at the same instant the server was
                # due to answer "no events" — a guaranteed race that fired on every
                # quiet poll. Headroom turns the idle case back into an ordinary
                # empty reply instead of an exception plus a reconnect.
                socket_timeout=SOCKET_TIMEOUT_S)
        return self._redis

    def ensure_group(self) -> None:
        import redis
        try:
            self._client().xgroup_create(self.stream, self.group, id="$", mkstream=True)
        except redis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    @staticmethod
    def _parse(fields):
        """The decoded ``payload`` (a dict), or ``None`` for POISON: an entry
        that no retry can make handleable.

        Never raises (BUG-D9): this runs inside ``read()``, so a single non-UTF-8
        payload used to fail the whole read batch. A non-UTF-8, non-JSON or
        non-object payload, and a trimmed entry (fields nil), are poison; the
        consumer dead-letters them (decision 6) instead of acking them unseen."""
        if not fields:
            return None
        raw = fields.get(b"payload") or fields.get("payload")
        try:
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8")
            event = json.loads(raw) if raw else None
        except (ValueError, TypeError, RecursionError):
            log.warning("an event payload is not UTF-8 JSON; it will be dead-lettered")
            return None
        if not isinstance(event, dict):
            log.warning("an event payload is not a JSON object; it will be dead-lettered")
            return None
        return event

    def _collect(self, messages) -> List[Entry]:
        self._raw = {}
        out: List[Entry] = []
        for msg_id, fields in messages or []:
            mid = _decode(msg_id)
            self._raw[mid] = fields
            out.append((mid, self._parse(fields)))
        return out

    def read(self, count: int = 64, block_ms: int = 5000) -> List[Entry]:
        import redis
        try:
            resp = self._client().xreadgroup(self.group, self.consumer, {self.stream: ">"},
                                             count=count, block=block_ms)
        except redis.exceptions.TimeoutError:
            # Still caught, even with the headroom above: a caller may pass a
            # block_ms longer than the socket timeout, and a timed-out blocking
            # read means "no events", not a failure. Returning an empty batch is
            # what the poll loop already does with an idle stream.
            return []
        return self._collect([m for _stream, msgs in resp or [] for m in msgs])

    def read_pending(self, count: int = 64) -> List[Entry]:
        """This consumer's delivered-but-un-acked entries (its PEL), oldest first."""
        resp = self._client().xreadgroup(self.group, self.consumer, {self.stream: "0"},
                                         count=count)
        return self._collect([m for _stream, msgs in resp or [] for m in msgs])

    def claim_stale(self, min_idle_ms: int, count: int = 64) -> List[Entry]:
        """Entries any consumer of the group has left un-acked for at least
        ``min_idle_ms``, now claimed by (and pending on) this consumer."""
        resp = self._client().xautoclaim(self.stream, self.group, self.consumer,
                                         min_idle_time=int(min_idle_ms), start_id="0-0",
                                         count=count)
        if resp and len(resp) > 2 and resp[2]:
            # Redis 7 drops entries trimmed from the stream out of the PEL itself
            # and names them here. Nothing can be recovered; say so loudly.
            log.critical("DISCUSSION EVENTS LOST: %d pending entr(ies) were trimmed from %s "
                         "before they were handled: %s", len(resp[2]), self.stream,
                         [_decode(i) for i in resp[2]][:20])
        return self._collect(resp[1] if resp and len(resp) > 1 else [])

    def is_trimmed(self, msg_id: str) -> bool:
        """A pending entry whose body is gone from the stream (fields nil)."""
        return msg_id in self._raw and not self._raw[msg_id]

    def dead_letter(self, msg_id: str, reason: str, attempts: int) -> None:
        """Copy the entry, raw, to the dead-letter stream, THEN ack it.

        Not atomic: a crash between the two re-delivers the entry and it is
        diverted twice (same ``source_id``), which is the safe direction."""
        fields = self._raw.get(msg_id) or {}
        payload = fields.get(b"payload") or fields.get("payload") or b""
        self._client().xadd(self.dead_letter_stream, {
            "payload": payload,
            "source_stream": self.stream,
            "source_id": msg_id,
            "group": self.group,
            "consumer": self.consumer,
            "attempts": str(int(attempts)),
            "reason": reason[:_REASON_MAX],
            "diverted_at": datetime.now(timezone.utc).isoformat(),
        })
        self.ack([msg_id])
        self._raw.pop(msg_id, None)

    def ack(self, msg_ids: List[str]) -> None:
        if msg_ids:
            self._client().xack(self.stream, self.group, *msg_ids)

    def reset(self) -> None:
        """Drop the cached client so the next cycle reconnects.

        A connection that failed mid-cycle may be unusable; rebuilding is cheap
        and avoids retrying forever through a dead socket."""
        try:
            if self._redis is not None:
                self._redis.close()
        except Exception:
            pass
        self._redis = None


def main() -> None:
    import logging as _l

    from .activity_store import ActivityStore
    from .config import Config, load_dotenv
    from .notifications import NotificationStore
    from .permissions import Permissions
    from .store import ThreadStore

    _l.basicConfig(level=_l.INFO)
    load_dotenv()
    config = Config()
    # A core client, so erasures can actually be ACKNOWLEDGED. Without one the
    # data is still destroyed but the core is never told, so every erasure this
    # service participates in stays outstanding for ever — an alarm that means
    # nothing because it is always ringing.
    try:
        from .core_client import agent_client
        core = agent_client(config)
    except Exception:               # noqa: BLE001
        core = None
        log.warning("no core client: erasures will be honoured but not acknowledged",
                    exc_info=True)

    consumer = EventConsumer(config, activity=ActivityStore(config), store=ThreadStore(config),
                             permissions=Permissions(config),
                             notifications=NotificationStore(config),
                             core=core)
    log.info("discussion consumer — stream=%s group=%s dead-letter=%s", config.events_stream,
             config.events_group, config.dead_letter_stream)
    consumer.run_forever(RedisEventSource(config))


if __name__ == "__main__":
    main()
