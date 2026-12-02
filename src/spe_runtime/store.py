"""Single-writer local development store; not a broker or distributed scheduler."""

import json
import sqlite3

from .contracts import amount, canonical, digest


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS records(source TEXT, id TEXT, cursor INTEGER, hash TEXT, body TEXT,
          PRIMARY KEY(source,id));
        CREATE TABLE IF NOT EXISTS watermarks(source TEXT PRIMARY KEY, cursor INTEGER);
        CREATE TABLE IF NOT EXISTS events(operation TEXT PRIMARY KEY, input_hash TEXT, changed INTEGER);
        CREATE TABLE IF NOT EXISTS outbox(key TEXT, destination TEXT, payload TEXT, state TEXT DEFAULT 'pending',
          attempts INTEGER DEFAULT 0, next_at REAL DEFAULT 0, receipt TEXT, PRIMARY KEY(key,destination));
        CREATE TABLE IF NOT EXISTS reservations(operation TEXT PRIMARY KEY, tokens INTEGER, cost TEXT);
        """)
        self.db.commit()

    def ingest(self, operation, records):
        fingerprint = digest(records)
        with self.db:
            existing = self.db.execute(
                "SELECT input_hash,changed FROM events WHERE operation=?", (operation,)
            ).fetchone()
            if existing:
                if existing[0] != fingerprint:
                    raise ValueError("operation id reused with changed input")
                return existing[1]
            changed = 0
            for row in records:
                key = row["source_id"], row["record_id"]
                prior = self.db.execute(
                    "SELECT cursor,hash FROM records WHERE source=? AND id=?", key
                ).fetchone()
                fingerprint_row = digest(row)
                if prior and row["cursor"] == prior[0] and fingerprint_row != prior[1]:
                    raise ValueError("same cursor has conflicting content; quarantine batch")
                if not prior or row["cursor"] > prior[0]:
                    self.db.execute(
                        "INSERT OR REPLACE INTO records VALUES(?,?,?,?,?)",
                        (*key, row["cursor"], fingerprint_row, canonical(row)),
                    )
                    changed += 1
                self.db.execute(
                    "INSERT INTO watermarks VALUES(?,?) ON CONFLICT(source) DO UPDATE SET cursor=max(cursor,excluded.cursor)",
                    (row["source_id"], row["cursor"]),
                )
            if changed and self.db.execute("SELECT 1 FROM sqlite_master WHERE name='reviewed'").fetchone():
                # Conservative correction propagation across all local downstream artifacts.
                self.db.execute("DELETE FROM reviewed")
            self.db.execute("INSERT INTO events VALUES(?,?,?)", (operation, fingerprint, changed))
        return changed

    def records(self):
        return [json.loads(r[0]) for r in self.db.execute("SELECT body FROM records ORDER BY source,id")]

    def watermark(self, source):
        row = self.db.execute("SELECT cursor FROM watermarks WHERE source=?", (source,)).fetchone()
        return row[0] if row else None

    def enqueue(self, key, destination, payload):
        data = canonical(payload)
        with self.db:
            prior = self.db.execute(
                "SELECT payload FROM outbox WHERE key=? AND destination=?", (key, destination)
            ).fetchone()
            if prior and prior[0] != data:
                raise ValueError("outbox key conflict")
            self.db.execute(
                "INSERT OR IGNORE INTO outbox(key,destination,payload) VALUES(?,?,?)",
                (key, destination, data),
            )

    def deliver(self, destination, sink, now, max_attempts=5, max_rows=2):
        """At least once with read-before-write reconciliation, readback and bounded retries.

        A host sink MUST implement get(key) and idempotent put(key,payload); a timeout is
        uncertain until get reconciles. No business graph is invoked by this method.
        """
        if type(max_rows) is not int or not 1 <= max_rows <= 10:
            raise ValueError("bounded delivery row count required")
        rows = self.db.execute(
            "SELECT key,payload,attempts FROM outbox WHERE destination=? AND state!='verified' AND next_at<=? AND attempts<? ORDER BY rowid LIMIT ?",
            (destination, now, max_attempts, max_rows),
        ).fetchall()
        refuse = getattr(self.db, "refuse_write", None)  # only a read-only ledger has one
        if rows and refuse:
            refuse()  # before any sink call: a read-only ledger could not record the outcome
        for key, raw, attempts in rows:
            payload = json.loads(raw)
            try:
                found = sink.get(key)
                if found is None:
                    sink.put(key, payload)
                    found = sink.get(key)
                if found != payload:
                    raise ValueError("receiver readback mismatch")
                state, receipt = "verified", digest(found)
            except Exception:  # noqa: BLE001 -- redact provider failures; retain pending retry
                # Never store exception text: remote errors can contain secrets.
                state, receipt = "retry", None
            with self.db:
                self.db.execute(
                    "UPDATE outbox SET state=?,attempts=attempts+1,next_at=?,receipt=? WHERE key=? AND destination=?",
                    (state, now + min(3600, 2 ** (attempts + 1)), receipt, key, destination),
                )

    def reserve(self, operation, tokens, cost, token_limit, cost_limit):
        """Reserve worst case before a future model request; uncertain calls keep their reservation."""
        if type(tokens) is not int or tokens < 0 or type(token_limit) is not int or token_limit < 0:
            raise ValueError("invalid token budget")
        cost, cost_limit = amount(cost), amount(cost_limit)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            prior = self.db.execute(
                "SELECT tokens,cost FROM reservations WHERE operation=?", (operation,)
            ).fetchone()
            if prior:
                if prior != (tokens, str(cost)):
                    raise ValueError("reservation conflict")
                return
            rows = self.db.execute("SELECT tokens,cost FROM reservations").fetchall()
            if (
                sum(r[0] for r in rows) + tokens > token_limit
                or sum((amount(r[1]) for r in rows), amount(0)) + cost > cost_limit
            ):
                raise ValueError("model budget exceeded")
            self.db.execute("INSERT INTO reservations VALUES(?,?,?)", (operation, tokens, str(cost)))

    def close(self):
        self.db.close()
