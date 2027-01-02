"""Persistent notification queue and explicitly enabled group history; no credentials."""

import json
import sqlite3
import time
from contextlib import contextmanager

from .message_text import message_parts

MARKER_RETENTION = 30 * 86400
_PART_SIZE = 2500
_HISTORY_LIMIT_ERROR = "当天消息数量超过安全上限，请缩小记录范围"
_BIND = "INSERT OR IGNORE INTO targets(origin) VALUES (?)"
_SET = "INSERT OR REPLACE INTO kv(key,value) VALUES (?,?)"
# Legacy queues don't necessarily have defaults for status or attempts.
_INSERT = """INSERT INTO queue(id,origin,text,due,created,payload,batch_id,status,attempts)
             VALUES (?,?,?,?,?,?,?,'pending',0)"""


class QueueFull(ValueError):
    pass


def _decode_payload(raw):
    # CAST AS BLOB keeps invalid UTF-8 from aborting a query before we decode it.
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        # A damaged attachment must not block delivery of the stored text.
        return None
    return payload if isinstance(payload, dict) else None


class State:
    def __init__(self, path):
        self.on_enqueue = None
        self.db = sqlite3.connect(path)
        try:
            with self.db:
                # SQLite's implicit transactions don't cover schema changes.
                self.db.execute("BEGIN IMMEDIATE")
                self._init_schema()
        except BaseException:
            self.db.close()
            raise

    def game_id(self, origin, sender, *, verified=False):
        row = self.db.execute(
            "SELECT name FROM game_ids WHERE origin=? AND sender=? AND verified>=?",
            (origin, sender, verified),
        ).fetchone()
        return row[0] if row else None

    def game_id_taken(self, origin, name, sender):
        return bool(
            self.db.execute(
                "SELECT 1 FROM game_ids WHERE origin=? AND name=? AND sender<>?",
                (origin, name, sender),
            ).fetchone()
        )

    def bind_game_id(self, origin, sender, name, *, verified=False):
        with self.db:
            return (
                self.db.execute(
                    "INSERT INTO game_ids(origin,sender,name,verified) VALUES (?,?,?,?) "
                    "ON CONFLICT(origin,sender) DO UPDATE SET verified=1,name=excluded.name "
                    "WHERE game_ids.name=excluded.name AND game_ids.verified=0 AND excluded.verified=1 "
                    "ON CONFLICT DO NOTHING",
                    (origin, sender, name, verified),
                ).rowcount
                == 1
            )

    def unbind_game_id(self, origin, sender):
        with self.db:
            return (
                self.db.execute(
                    "DELETE FROM game_ids WHERE origin=? AND sender=?", (origin, sender)
                ).rowcount
                == 1
            )

    def _init_schema(self):
        self.db.execute("""CREATE TABLE IF NOT EXISTS game_ids (
            origin TEXT NOT NULL, sender TEXT NOT NULL, name TEXT NOT NULL COLLATE NOCASE,
            PRIMARY KEY(origin,sender), UNIQUE(origin,name))""")
        if "verified" not in {
            r[1] for r in self.db.execute("PRAGMA table_info(game_ids)")
        }:
            self.db.execute(
                "ALTER TABLE game_ids ADD COLUMN verified INTEGER NOT NULL DEFAULT 0"
            )
        self.db.execute("CREATE TABLE IF NOT EXISTS targets (origin TEXT PRIMARY KEY)")
        self.db.execute("""CREATE TABLE IF NOT EXISTS queue (
            id TEXT PRIMARY KEY, origin TEXT NOT NULL, text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            due REAL NOT NULL, created REAL NOT NULL, payload TEXT, batch_id TEXT)""")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(queue)")}
        if "payload" not in columns:
            self.db.execute("ALTER TABLE queue ADD COLUMN payload TEXT")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS queue_status_created ON queue(status,created)"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS queue_pending_due ON queue(due) WHERE status='pending'"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS queue_failed_due ON queue(due) WHERE status='failed'"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        if "batch_id" not in columns:
            self.db.execute("ALTER TABLE queue ADD COLUMN batch_id TEXT")
            self._upgrade_pending_parts()
        self.db.execute(
            """CREATE INDEX IF NOT EXISTS queue_batch ON queue(batch_id)
               WHERE batch_id IS NOT NULL"""
        )
        self.db.execute("""CREATE TABLE IF NOT EXISTS history (
            origin TEXT, message_id TEXT, timestamp REAL, sender TEXT, text TEXT,
            PRIMARY KEY(origin,message_id))""")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS history_time ON history(origin,timestamp)"
        )
        # The hourly retention pass spans every origin, unlike a daily summary.
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS history_expiry ON history(timestamp)"
        )

    def _upgrade_pending_parts(self):
        # Old multipart inserts shared one creation time and acceptance marker.
        # Only recover those batches, leaving unrelated IDs ending in :N alone.
        batches = {}
        for key, origin, created, due, status in self.db.execute(
            """SELECT id,origin,created,due,status FROM queue
               WHERE status IN ('pending','failed','cancelled')
                 AND created IN (SELECT created FROM queue WHERE status='pending')
               ORDER BY rowid"""
        ):
            prefix, sep, number = key.rpartition(":")
            if sep and number.isdecimal():
                batches.setdefault((prefix, origin, created), []).append(
                    (key, due, status)
                )
        for (prefix, _, _), parts in batches.items():
            if (
                len(parts) < 2
                or not self.db.execute(
                    "SELECT 1 FROM kv WHERE key=?", ("accepted:" + prefix,)
                ).fetchone()
            ):
                continue
            # Old workers could defer or abandon just the first part. Apply its
            # hold to the unsent tail without changing historical failures.
            deadline = max((d for _, d, s in parts if s == "pending"), default=None)
            status = "pending"
            for key, due, previous in parts:
                if previous != "pending":
                    status, deadline = previous, due
                    continue
                self.db.execute(
                    "UPDATE queue SET batch_id=?,status=?,due=? WHERE id=?",
                    (prefix, status, deadline, key),
                )

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def namespace(self, prefix):
        """Load one internal, colon-delimited namespace with an indexed range scan."""
        if not prefix.endswith(":"):
            raise ValueError("A namespace must end with ':'")
        # In SQLite's default binary collation, ';' immediately follows ':'.
        rows = self.db.execute(
            "SELECT key,CAST(value AS BLOB) FROM kv WHERE key>=? AND key<?",
            (prefix, prefix[:-1] + ";"),
        )
        result = {}
        for key, value in rows:
            try:
                result[key[len(prefix) :]] = json.loads(value)
            except (ValueError, TypeError, RecursionError):
                # A broken legacy opt-in must not disable other recipients.
                result[key[len(prefix) :]] = None
        return result

    def set(self, key, value):
        with self.db:
            self.db.execute(_SET, (key, json.dumps(value)))

    def set_many(self, entries):
        with self.db:
            self._set_many(entries)

    def _set_many(self, entries):
        # Reuse the caller's transaction, including multipart queue admission.
        self.db.executemany(_SET, ((k, json.dumps(v)) for k, v in entries.items()))

    def delete(self, key):
        with self.db:
            self.db.execute("DELETE FROM kv WHERE key=?", (key,))

    @contextmanager
    def revoke_summaries(self, origins):
        """Roll back cancellations if the panel cannot save the new rules."""
        with self.db:
            for origin in origins:
                self.db.execute(
                    """UPDATE queue SET status='cancelled'
                       WHERE origin=? AND status='pending' AND id GLOB 'summary:*'""",
                    (origin,),
                )
                # Match the full origin literally, including any glob characters.
                self.db.execute(
                    """DELETE FROM kv WHERE key GLOB 'summary:????-??-??:*'
                       AND substr(key, length('summary:YYYY-MM-DD:')+1) IN (?,?)""",
                    (origin + ":retry", origin + ":planned"),
                )
            yield

    def record(self, origin, message_id, timestamp, sender, text):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO history VALUES (?,?,?,?,?)",
                (origin, message_id, timestamp, sender[:100], text[:20000]),
            )

    def has_history(self, origin, start, end, minimum) -> bool:
        """Check the message threshold in [start, end) using only the time index."""
        if minimum <= 0:
            return True
        return (
            self.db.execute(
                """SELECT 1 FROM history
                   WHERE origin=? AND timestamp>=? AND timestamp<?
                   LIMIT 1 OFFSET ?""",
                (origin, start, end, minimum - 1),
            ).fetchone()
            is not None
        )

    def iter_history(self, origin, start, end, limit=20000):
        """Yield messages in [start, end), raising on the first row over budget."""
        if limit < 0:
            raise ValueError(_HISTORY_LIMIT_ERROR)
        rows = self.db.execute(
            """SELECT timestamp,sender,text FROM history
               WHERE origin=? AND timestamp>=? AND timestamp<?
               ORDER BY timestamp LIMIT ?""",
            (origin, start, end, limit + 1),
        )
        for index, row in enumerate(rows):
            if index >= limit:
                raise ValueError(_HISTORY_LIMIT_ERROR)
            yield row

    def history(self, origin, start, end, limit=20000):
        return list(self.iter_history(origin, start, end, limit))

    def prune(self, cutoff):
        now = time.time()
        with self.db:
            self.db.execute("DELETE FROM history WHERE timestamp<?", (cutoff,))
            self._prune_queue(now)
            # A Boolean marker has no timestamp. Start its grace period only
            # after the last key:index part is gone, including on old databases.
            self.db.execute(
                """UPDATE kv SET value=?
                   WHERE key GLOB 'accepted:*' AND key NOT GLOB 'accepted:push:*'
                     AND value='true' AND key || ':' NOT IN (
                         SELECT 'accepted:' || rtrim(id, '0123456789') FROM queue
                     )""",
                (str(now),),
            )
            self.db.execute(
                """DELETE FROM kv
                   WHERE (key GLOB 'accepted:*' AND value GLOB '[0-9]*'
                          AND CAST(value AS REAL) < ?1)
                      OR (key GLOB 'summary:????-??-??:*'
                          AND substr(key, 9, 10) < date(?1, 'unixepoch', '+8 hours'))
                      OR (key GLOB 'repair-day:????-??-??:*'
                          AND substr(key, 12, 10) < date(?1, 'unixepoch', '+8 hours'))""",
                (now - MARKER_RETENTION,),
            )

    def _prune_queue(self, now):
        self.db.execute(
            "DELETE FROM queue WHERE status IN ('sent','cancelled') AND created<?",
            (now - 7 * 86400,),
        )
        # Retain terminal status and deduplication keys for diagnostics. A
        # failed batch's due time is set when the final attempt is exhausted.
        self.db.execute(
            """UPDATE queue SET text='', payload=NULL
               WHERE status='failed' AND max(created,due)<?
                 AND (text!='' OR payload IS NOT NULL)""",
            (now - 90 * 86400,),
        )

    def deferred_count(self):
        return self.db.execute(
            "SELECT count(*) FROM kv WHERE key GLOB 'github-deferred:*'"
        ).fetchone()[0]

    def delivery_alarms(self, now):
        return self.db.execute(
            """SELECT (SELECT count(*) FROM queue INDEXED BY queue_pending_due
                       WHERE status='pending' AND due < ?),
                      (SELECT count(*) FROM queue INDEXED BY queue_failed_due
                       WHERE status='failed' AND due >= ?)""",
            (now - 300, now - 86400),
        ).fetchone()

    def delivery_status(self, key):
        """Return a batch status, or None if no delivery record remains."""
        states = {
            row[0]
            for row in self.db.execute(
                "SELECT status FROM queue WHERE id=? OR batch_id=?", (key + ":0", key)
            )
        }
        for status in ("failed", "cancelled", "pending", "sent"):
            if status in states:
                return "delivery_failed" if status == "failed" else status
        return None

    def counts(self):
        return dict(
            self.db.execute("SELECT status,count(*) FROM queue GROUP BY status")
        )

    def card_paths(self):
        paths = set()
        for entry in self.namespace("github-deferred:").values():
            payload = entry.get("payload") if isinstance(entry, dict) else None
            if isinstance(payload, dict) and isinstance(payload.get("image"), str):
                paths.add(payload["image"])
        for (raw,) in self.db.execute(
            "SELECT CAST(payload AS BLOB) FROM queue WHERE payload IS NOT NULL"
        ):
            payload = _decode_payload(raw)
            if payload and isinstance(payload.get("image"), str):
                paths.add(payload["image"])
        return paths

    def _check_capacity(self, additional, limit):
        pending = self.db.execute(
            "SELECT count(*) FROM queue WHERE status='pending'"
        ).fetchone()[0]
        if pending + additional > limit:
            raise QueueFull("notification queue is full")

    def accept(
        self, key, origin, text, due, payload=None, *, updates=None, retain_key=True
    ) -> bool:
        """Bind an authorized target and return whether this key was newly accepted.

        Optional KV updates are committed with the new parts, never on a duplicate.
        Locally generated IDs can use just the queue rows for deduplication.
        """
        with self.db:
            self.db.execute(_BIND, (origin,))
            accepted = self._insert_parts(
                key, origin, text, due, payload, updates, retain_key=retain_key
            )
        if accepted and self.on_enqueue:
            self.on_enqueue()
        return accepted

    def enqueue_parts(self, key, origin, text, due, payload=None):
        """Accept all parts for an already bound target, or accept nothing."""
        if not self.bound(origin):
            raise ValueError("target is not bound")
        with self.db:
            accepted = self._insert_parts(key, origin, text, due, payload)
        if accepted and self.on_enqueue:
            self.on_enqueue()

    def _insert_parts(
        self, key, origin, text, due, payload, updates=None, *, retain_key=True
    ):
        marker = "accepted:" + key
        if retain_key:
            # Claim the marker before counting pending rows so writers serialize.
            inserted = self.db.execute(
                "INSERT INTO kv(key,value) VALUES (?, 'true') ON CONFLICT(key) DO NOTHING",
                (marker,),
            )
            if not inserted.rowcount:
                return False
        elif self.db.execute(
            "SELECT 1 FROM queue WHERE id=? OR batch_id=? LIMIT 1", (key + ":0", key)
        ).fetchone():
            # A pending or failed tail may outlive the first part after pruning.
            return False
        parts = message_parts(text, _PART_SIZE)
        self._check_capacity(len(parts), 1000)
        now = time.time()
        attachment = json.dumps(payload) if payload else None
        self.db.executemany(
            _INSERT,
            (
                (
                    f"{key}:{index}",
                    origin,
                    part,
                    due,
                    now,
                    attachment if index == 0 else None,
                    key if len(parts) > 1 else None,
                )
                for index, part in enumerate(parts)
            ),
        )
        if updates:
            if marker in updates:
                raise ValueError("cannot overwrite the acceptance marker")
            self._set_many(updates)
        return True

    def bind(self, origin):
        with self.db:
            self.db.execute(_BIND, (origin,))

    def unbind(self, origin):
        with self.db:
            self.db.execute("DELETE FROM targets WHERE origin=?", (origin,))
            self.db.execute(
                "UPDATE queue SET status='cancelled' WHERE origin=? AND status='pending'",
                (origin,),
            )

    def bound(self, origin):
        return (
            self.db.execute(
                "SELECT 1 FROM targets WHERE origin=?", (origin,)
            ).fetchone()
            is not None
        )

    def enqueue(self, key, origin, text):
        if not self.bound(origin):
            raise ValueError("target is not bound")
        row = self.db.execute(
            "SELECT origin,text,status FROM queue WHERE id=?", (key,)
        ).fetchone()
        if row:
            if row[:2] != (origin, text):
                raise ValueError("idempotency key reused with different content")
            return row[2]
        now = time.time()
        with self.db:
            self._prune_queue(now)
            self._check_capacity(1, 100)
            self.db.execute(_INSERT, (key, origin, text, now, now, None, None))
        if self.on_enqueue:
            self.on_enqueue()
        return "pending"

    def next_due(self):
        """Return the earliest pending timestamp, including overdue work."""
        return self.db.execute(
            """SELECT min(due) FROM queue INDEXED BY queue_pending_due
               WHERE status='pending'"""
        ).fetchone()[0]

    def _next_row(self):
        # EXISTS gives a 0/1 limit from the due index, skipping the FIFO search
        # when all work is deferred. Rowid breaks ties in insertion order (:2 before :10).
        return self.db.execute(
            """SELECT id,origin,text,attempts,CAST(payload AS BLOB)
               FROM queue INDEXED BY queue_status_created
               WHERE status='pending' AND due<=?1
               ORDER BY created,rowid
               LIMIT EXISTS (SELECT 1 FROM queue INDEXED BY queue_pending_due
                             WHERE status='pending' AND due<=?1)""",
            (time.time(),),
        ).fetchone()

    def next(self):
        row = self._next_row()
        return row[:4] if row else None

    def next_delivery(self):
        """Peek at the oldest eligible notification with its optional payload."""
        row = self._next_row()
        return (*row[:4], _decode_payload(row[4])) if row else None

    def payload(self, key):
        row = self.db.execute(
            "SELECT CAST(payload AS BLOB) FROM queue WHERE id=?", (key,)
        ).fetchone()
        return _decode_payload(row[0]) if row else None

    def finish(self, key, status):
        with self.db:
            # A failed delivery may be acknowledged later to clear its alarm.
            changed = self.db.execute(
                "UPDATE queue SET status=? WHERE id=? AND status IN ('pending','failed')",
                (status, key),
            )
            if changed.rowcount and status in {"cancelled", "failed"}:
                self._hold_remaining_parts(key)

    def retry(self, key, attempts):
        with self.db:
            changed = self.db.execute(
                "UPDATE queue SET attempts=?,due=?,status=? WHERE id=? AND status='pending'",
                (
                    attempts,
                    time.time() + min(300, 30 * 2**attempts),
                    "failed" if attempts >= 3 else "pending",
                    key,
                ),
            )
            if changed.rowcount:
                self._hold_remaining_parts(key)

    def _hold_remaining_parts(self, key):
        # A retry or terminal failure affects only unsent parts in this batch.
        # Preserve each part's own attempt count and every unrelated deadline.
        self.db.execute(
            """UPDATE queue SET (status,due)=(SELECT status,due FROM queue WHERE id=?1)
               WHERE status='pending' AND id<>?1
               AND batch_id=(SELECT batch_id FROM queue WHERE id=?1)""",
            (key,),
        )

    def close(self):
        self.db.close()
