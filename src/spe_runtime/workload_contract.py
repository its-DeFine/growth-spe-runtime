"""Offline-only W1/W2 boundary. No host integration or authenticated approval.

Reuses Store's SQLite/WAL and canonical digests, in separate contract_* tables.
All computation and its durable receipt commit together; no external work is run.
"""

import json
from contextlib import contextmanager

from .contracts import amount, canonical, digest, instant
from .store import Store

VERSION = "w1-w2-offline/1"
REVIEWER = "synthetic:chief"
TASK = "ef04d5a4-bab0-47ab-bbbe-1f31ea90ca4f"
REVISION = "59e0367a-3e33-4f88-be01-9152ba6fbc3e"
DESKS = {"livepeer", "technology", "markets"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def dated(doc, now):
    require(instant(doc["as_of"]) <= instant(now) < instant(doc["valid_until"]), "stale/future input")


def evidence_check(rows, cutoff):
    for row in rows:
        require(bool(row["locator"] and row["origin"] and row["revision"]), "missing provenance")
        require(digest(row["content"]) == row["sha256"], "evidence digest mismatch")
        require(
            instant(row["published_at"]) <= instant(row["learned_at"]) <= instant(cutoff), "future evidence"
        )


class OfflineContract(Store):
    def __init__(self, path, *, fixture_mode=False):
        require(fixture_mode is True, "offline fixture only; production approval not implemented")
        self._connect(path)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS contract_objects(hash TEXT PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS contract_editions(hash TEXT PRIMARY KEY, parent TEXT, review TEXT);
        CREATE TABLE IF NOT EXISTS contract_head(id INTEGER PRIMARY KEY CHECK(id=1), hash TEXT);
        CREATE TABLE IF NOT EXISTS contract_candidates(id TEXT PRIMARY KEY, initial TEXT, binding TEXT,
          state TEXT, active_gap TEXT, runs INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS contract_gaps(hash TEXT PRIMARY KEY, candidate TEXT, question_key TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS contract_answers(hash TEXT PRIMARY KEY, gap TEXT);
        CREATE TABLE IF NOT EXISTS contract_reviews(id TEXT PRIMARY KEY, hash TEXT, answer TEXT, edition TEXT);
        CREATE TABLE IF NOT EXISTS contract_results(key TEXT PRIMARY KEY, candidate TEXT, body TEXT);
        CREATE TABLE IF NOT EXISTS contract_history(seq INTEGER PRIMARY KEY, candidate TEXT, body TEXT);
        """)
        self._open_ledger()

    def _save(self, value):
        key = digest(value)
        self.db.execute("INSERT OR IGNORE INTO contract_objects VALUES(?,?)", (key, canonical(value)))
        return key

    def get(self, key):
        row = self.db.execute("SELECT body FROM contract_objects WHERE hash=?", (key,)).fetchone()
        require(row is not None, "unknown object")
        value = json.loads(row[0])
        require(digest(value) == key, "stored object corrupted")
        return value

    def head(self):
        row = self.db.execute("SELECT hash FROM contract_head WHERE id=1").fetchone()
        return row[0] if row else None

    def _chief(self, review, payload, now):
        require(
            review["reviewer"] == REVIEWER and review["scope"] == "offline-fixture-only",
            "synthetic Chief review required",
        )
        require(
            review["decision"] == "accept" and review["payload_hash"] == digest(payload),
            "unreviewed or mismatched review",
        )
        require(
            instant(review["reviewed_at"]) <= instant(now) < instant(review["expires_at"]),
            "stale/future review",
        )

    def _edition(self, edition, now):
        dated(edition, now)
        require(edition["version"] == VERSION, "edition version mismatch")
        require(bool(edition["claims"]), "claims required")
        for claim in edition["claims"].values():
            require(claim["domain"] in DESKS, "unknown desk")
            require(claim["status"] in {"supported", "disputed", "unknown", "retracted"}, "claim status")
            require(bool(claim["evidence"]), "scoped evidence or explicit coverage record required")
            evidence_check(claim["evidence"], edition["as_of"])
        if edition["parent"] is not None:
            require(
                instant(self.get(edition["parent"])["as_of"]) <= instant(edition["as_of"]),
                "edition cannot move cutoff backwards",
            )
        key = self._save(edition)
        self.db.execute(
            "INSERT INTO contract_editions VALUES(?,?,?)", (key, edition["parent"], "synthetic Chief")
        )
        self.db.execute("INSERT OR REPLACE INTO contract_head VALUES(1,?)", (key,))
        return key

    def seed(self, edition, review, now):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._chief(review, edition, now)
            if self.head() is not None:
                require(self.head() == digest(edition), "seed cannot replace history")
                return self.head()
            require(instant(edition["as_of"]) <= instant(review["reviewed_at"]), "review predates edition")
            require(edition["parent"] is None, "seed parent must be absent")
            key = self._edition(edition, now)
            self._save(review)
            return key

    def _bundle(self, bundle, now):
        require(
            set(bundle) == {"world", "mandate", "registry", "outcomes", "context", "pins"},
            "four exact W2 inputs required",
        )
        context = bundle["context"]
        require(context["task_id"] == TASK and context["revision_id"] == REVISION, "task/revision mismatch")
        require(context["version"] == VERSION and bool(context["operation_id"]), "operation/version required")
        require(instant(context["cutoff"]) <= instant(now), "future cutoff")
        key = bundle["world"]
        require(
            self.db.execute("SELECT 1 FROM contract_editions WHERE hash=?", (key,)).fetchone(),
            "unreviewed world-state edition",
        )
        require(key == self.head(), "superseded edition; rebind required")
        edition = self.get(key)
        dated(edition, now)
        for name in ("mandate", "registry", "outcomes"):
            dated(bundle[name], now)
            require(bool(bundle[name]["id"] and bundle[name]["revision"]), "input identity/revision required")
            require(instant(bundle[name]["as_of"]) <= instant(context["cutoff"]), "input beyond cutoff")
        require(instant(edition["as_of"]) <= instant(context["cutoff"]), "world beyond cutoff")
        require(
            bundle["pins"]
            == {
                name: bundle[name] if name == "world" else digest(bundle[name])
                for name in ("world", "mandate", "registry", "outcomes")
            },
            "input pin mismatch",
        )
        require(
            bool(bundle["mandate"]["goal"] and bundle["mandate"]["questions"]), "mandate/questions required"
        )
        for item in bundle["outcomes"]["items"]:
            require(
                bool(item["candidate"] and item["outcome"] and item["revisit_trigger"]),
                "prior outcome incomplete",
            )
        for program in bundle["registry"]["programs"]:
            require(bool(program["rules"] and program["eligibility"]), "dated program rules required")
            require(program["funding_status"] in {"verified", "unknown", "unavailable"}, "funding status")
            evidence_check(program["evidence"], bundle["registry"]["as_of"])
            if program["funding_status"] == "verified":
                require(
                    bool(program["evidence"] and program["verification_locator"]),
                    "funding verification required",
                )
                amount(program["available_amount"])
                require(
                    program["verification_locator"] in [e["locator"] for e in program["evidence"]],
                    "funding verification locator mismatch",
                )
            else:
                require(program["available_amount"] is None, "unknown funds cannot become available funds")
        return edition

    def open_candidate(self, candidate, bundle, now):
        with self._transaction():
            edition = self._bundle(bundle, now)
            require(
                bool(candidate["claims"]) and all(k in edition["claims"] for k in candidate["claims"]),
                "candidate claim mismatch",
            )
            require(
                type(candidate["version"]) is int and candidate["version"] > 0, "candidate version required"
            )
            initial = self._save({"candidate": candidate, "bundle": bundle})
            row = self.db.execute(
                "SELECT initial FROM contract_candidates WHERE id=?", (candidate["id"],)
            ).fetchone()
            if row:
                require(row[0] == initial, "candidate identity conflict")
                return
            binding = self._save(bundle)
            self.db.execute(
                "INSERT INTO contract_candidates VALUES(?,?,?,'ready',NULL,0)",
                (candidate["id"], initial, binding),
            )
            self._history(candidate["id"], {"event": "bound", "binding": binding, "at": now})

    def _candidate(self, candidate):
        row = self.db.execute(
            "SELECT initial,binding,state,active_gap,runs FROM contract_candidates WHERE id=?", (candidate,)
        ).fetchone()
        require(row is not None, "unknown candidate")
        return row

    def _history(self, candidate, event):
        self.db.execute(
            "INSERT INTO contract_history(candidate,body) VALUES(?,?)", (candidate, canonical(event))
        )

    def gap(self, candidate, claim, discriminator, resume_condition, revisit_trigger, now):
        require(all((discriminator, resume_condition, revisit_trigger)), "gap conditions required")
        with self._transaction():
            row = self._candidate(candidate)
            bundle = self.get(row[1])
            # Stable across editions: repeating the same unanswered question cannot create work.
            question_key = digest([candidate, claim, discriminator])
            prior = self.db.execute(
                "SELECT hash FROM contract_gaps WHERE question_key=?", (question_key,)
            ).fetchone()
            if prior:
                return prior[0]
            require(row[2] in ("ready", "paused"), "candidate already evaluated/resumed/parked")
            if row[2] == "paused":  # OP14: a further question; only I1 moves to the current head
                bundle = self._rebound(bundle, self.head(), now)
            edition = self._bundle(bundle, now)
            require(claim in self.get(row[0])["candidate"]["claims"], "gap not a candidate dependency")
            payload = {
                "candidate": candidate,
                "binding": row[1],
                "edition": bundle["world"],
                "claim": claim,
                "discriminator": discriminator,
                "resume_condition": resume_condition,
                "revisit_trigger": revisit_trigger,
                "as_of": now,
                "owner": "Knowledge",
                "desks": [edition["claims"][claim]["domain"]],
            }
            if row[2] == "paused":  # OP14 C-6; a first gap from ready keeps today's payload and key
                payload["edition_review"] = self._receipt_id(bundle["world"])
                payload["edition_is_seed"] = self.get(bundle["world"])["parent"] is None
            key = self._save(payload)
            self.db.execute("INSERT INTO contract_gaps VALUES(?,?,?)", (key, candidate, question_key))
            self.db.execute(
                "UPDATE contract_candidates SET state='paused',active_gap=? WHERE id=?", (key, candidate)
            )
            event = "paused_for_Knowledge" if row[2] == "ready" else "further_gap_for_Knowledge"
            self._history(candidate, {"event": event, "gap": key, "at": now})
            return key

    def factual_lookup(self, *args, **kwargs):
        raise PermissionError("Opportunities has no lookup capability; persist a gap for Knowledge")

    def knowledge_return(self, answer, *, actor, now, open_only=False):
        require(actor == "Knowledge", "new facts may only enter through Knowledge")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            gap = self.get(answer["gap"])
            if open_only:
                self._require_open_gap(answer["gap"], gap["candidate"])
            require(
                answer["claim"] == gap["claim"] and answer["discriminator"] == gap["discriminator"],
                "answer question mismatch",
            )
            require(answer["base_edition"] == self.head(), "stale answer edition")
            require(answer["desk"] in gap["desks"], "unassigned desk")
            require(answer["status"] in {"resolved", "unknown"}, "answer status")
            dated(answer, now)
            require(bool(answer["evidence"]), "answer evidence/coverage required")
            evidence_check(answer["evidence"], answer["as_of"])
            if answer["status"] == "unknown":
                require(bool(answer["revisit_trigger"]), "unknown needs revisit trigger")
            key = self._save(answer)
            self.db.execute("INSERT OR IGNORE INTO contract_answers VALUES(?,?)", (key, answer["gap"]))
            return key

    def review_answer(self, answer_hash, edition, review, now, *, open_only=False):
        payload = {"answer": answer_hash, "edition": digest(edition)}
        with self._transaction():
            self._chief(review, payload, now)
            prior = self.db.execute(
                "SELECT hash FROM contract_reviews WHERE id=?", (review["id"],)
            ).fetchone()
            if prior:
                require(prior[0] == digest(review), "review receipt conflict")
                return review["id"]
            require(
                self.db.execute("SELECT 1 FROM contract_answers WHERE hash=?", (answer_hash,)).fetchone(),
                "answer did not come through Knowledge",
            )
            answer = self.get(answer_hash)
            if open_only:
                self._require_open_gap(answer["gap"], self.get(answer["gap"])["candidate"])
            dated(answer, now)
            require(answer["base_edition"] == self.head() == edition["parent"], "stale review parent")
            require(
                instant(answer["as_of"]) <= instant(edition["as_of"]) <= instant(review["reviewed_at"]),
                "edition/review cutoff mismatch",
            )
            claim = edition["claims"][answer["claim"]]
            require(
                claim["value"] == answer["value"] and claim["evidence"] == answer["evidence"],
                "edition does not contain reviewed answer",
            )
            require(
                claim["status"] == ("unknown" if answer["status"] == "unknown" else "supported"),
                "answer/claim status mismatch",
            )
            new_key = self._edition(edition, now)
            self._save(review)
            self.db.execute(
                "INSERT INTO contract_reviews VALUES(?,?,?,?)",
                (review["id"], digest(review), answer_hash, new_key),
            )
            return review["id"]

    def _result(self, key, candidate):
        row = self.db.execute(
            "SELECT body FROM contract_results WHERE key=? AND candidate=?", (key, candidate)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def _compute(self, candidate, bundle):
        spec = self.get(self._candidate(candidate)[0])["candidate"]
        edition = self.get(bundle["world"])
        claims = {k: edition["claims"][k] for k in spec["claims"]}
        # Deliberately simple fixture rule, not model reasoning or a production recommendation.
        expansion = any(c["value"] == "zero_unsubsidized_repeat" for c in claims.values())
        return {
            "version": VERSION,
            "candidate": candidate,
            "world": bundle["world"],
            "input_hash": digest(bundle),
            "claims": claims,
            "decision": "park_expansion" if expansion else "private_test_design_only",
            "revisit_trigger": "buyer returns unsubsidized and benchmark meets target" if expansion else None,
            "funding": "not_authorized",
            "external_execution": False,
        }

    def run_independent(self, candidate, now):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self._candidate(candidate)
            key = "initial:" + candidate
            prior = self._result(key, candidate)
            if prior:
                return {"executed": False, "result": prior}
            require(row[2] == "ready", "dependent candidate must wait")
            bundle = self.get(row[1])
            edition = self._bundle(bundle, now)
            require(
                all(
                    edition["claims"][k]["status"] == "supported"
                    for k in self.get(row[0])["candidate"]["claims"]
                ),
                "unsettled claim requires gap",
            )
            result = self._compute(candidate, bundle)
            self._commit_result(key, candidate, result, "evaluated", row[1], now)
            return {"executed": True, "result": result}

    def _commit_result(self, key, candidate, result, state, binding, now):
        self.db.execute("INSERT INTO contract_results VALUES(?,?,?)", (key, candidate, canonical(result)))
        self.db.execute(
            "UPDATE contract_candidates SET state=?,binding=?,runs=runs+1 WHERE id=?",
            (state, binding, candidate),
        )
        self._history(candidate, {"event": state, "result_key": key, "binding": binding, "at": now})

    def resume(self, candidate, review_id, now, *, exact_review=False):
        """OP14 (Chief S4-4a option a; S4-4g2 rule). A valid reviewed, resolved answer for an open
        gap of a paused candidate settles that gap. The candidate resumes exactly once: at the
        first call after which no gap is open and every dependent claim is supported at head.
        Otherwise it stays paused (runs unchanged, nothing computed) and the return names the open
        gaps and the unsupported claims. An unknown answer parks the candidate and closes every other
        open gap of it (A3); a later answer for a closed gap is refused and writes nothing."""
        with self._transaction():
            reviewed = self.db.execute(
                "SELECT hash,answer,edition FROM contract_reviews WHERE id=?", (review_id,)
            ).fetchone()
            require(reviewed is not None, "unreviewed answer")
            answer = self.get(reviewed[1])
            gap = self.get(answer["gap"])
            require(gap["candidate"] == candidate, "review/candidate mismatch")
            key = "gap:" + answer["gap"]
            settled = self._settled_row(answer["gap"])
            require(settled is None or settled[1] != "closed_by_park", "candidate parked; gap closed")
            if exact_review and settled is not None:
                require(settled[0] == review_id, "gap already settled by another review")
            prior = self._final_result(candidate)
            if prior:
                return {"executed": False, "result": prior}
            row = self._candidate(candidate)
            require(row[2] == "paused", "not waiting for this gap")
            require(settled is None or settled[0] == review_id, "gap already settled by another review")
            if settled is None:
                require(answer["gap"] in self._open_gaps(candidate), "not waiting for this gap")
                require(reviewed[2] == self.head(), "superseded answer; Chief must re-review")
            review = self.get(reviewed[0])
            self._chief(review, {"answer": reviewed[1], "edition": reviewed[2]}, now)
            dated(answer, now)
            bundle = self._rebound(self.get(row[1]), self.head(), now)
            self._bundle(bundle, now)  # C-3: I1 at head; I2-I4 pins and freshness as today
            bound_review = review_id
            if reviewed[2] != self.head():  # C-1: an exact-reviewed rebind needs the head's own receipt
                bound_review = self._head_receipt(now)
            if answer["status"] == "unknown":
                binding = self._save(bundle)
                result = {
                    "candidate": candidate,
                    "decision": "park_unknown",
                    "world": reviewed[2],
                    "input_hash": binding,
                    "revisit_trigger": answer["revisit_trigger"],
                    "external_execution": False,
                }
                # S4-4g1 (OP14): the unknown answer settles its gap; the candidate is parked.
                self._save_result(key, candidate, result)
                self._settle(answer["gap"], candidate, review_id, "unknown")
                # S4-4g3 (OP14, A3): every other open gap is closed by the park, in this transaction.
                closed = self._open_gaps(candidate)
                for other in closed:
                    self._settle(other, candidate, review_id, "closed_by_park")
                self.db.execute(
                    "UPDATE contract_candidates SET state='parked',binding=? WHERE id=?", (binding, candidate)
                )
                event = {"event": "parked_unknown", "result_key": key, "binding": binding}
                named = {"closed_gaps": closed} if closed else {}  # one-gap ledgers keep the old event
                self._history(candidate, event | named | {"at": now})
                return {"executed": False, "result": result}
            if settled is None:
                self._settle(answer["gap"], candidate, review_id, "resolved")
            waiting = {
                "open_gaps": self._open_gaps(candidate),
                "unsupported_claims": self._unsupported(candidate),
            }
            if waiting["open_gaps"] or waiting["unsupported_claims"]:
                # paused, no resume: nothing computed, runs unchanged; the return says what is missing
                if settled is None:  # the settlement is journalled; an exact repeat writes nothing
                    event = {"event": "answer_settled", "gap": answer["gap"], "review": review_id}
                    self._history(candidate, event | {"how": "resolved", **waiting, "at": now})
                return {"executed": False, "settled": answer["gap"], **waiting}
            binding = self._save(bundle)
            result = self._compute(candidate, bundle)
            result["resume"] = {
                "gap": answer["gap"],
                "review": review_id,
                "from_edition": gap["edition"],
                "answer": reviewed[1],
                "changed_claim": answer["claim"],
                "retained_inputs": {
                    name: "unchanged exact prior input; freshness rechecked"
                    for name in ("mandate", "registry", "outcomes")
                },
            }
            record = self._resume_record(candidate, reviewed[2], bundle, bound_review)
            if exact_review:
                review_set = {"bound": bound_review, "settled": record.get("settled_gaps", [review_id])}
                review_set_hash = digest(review_set)
                record |= {
                    "review_set": review_set,
                    "review_set_hash": review_set_hash,
                    "continuation_id": digest([candidate, row[0], digest(bundle), review_set_hash]),
                }
            if record:  # C-2/C-4: the new record shape and its continuation identity
                result["resume"] |= record
                result["continuation_id"] = record["continuation_id"]
                key = "continuation:" + record["continuation_id"]
            self._commit_result(key, candidate, result, "resumed", binding, now)
            return {"executed": True, "result": result}

    @contextmanager
    def _transaction(self):
        if getattr(self.db, "in_transaction", False):
            yield
        else:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                yield

    def review_and_resume(self, candidate, answer_hash, edition, review, now):
        """Publish the reviewed edition and settle the gap in one ledger transaction."""
        with self._transaction():
            review_id = self.review_answer(answer_hash, edition, review, now, open_only=True)
            return self.resume(candidate, review_id, now, exact_review=True)

    def continuation_result(self, continuation_id):
        row = self.db.execute(
            "SELECT body FROM contract_results WHERE key=?", ("continuation:" + continuation_id,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def snapshot(self):
        return {
            "version": VERSION,
            # S4-4g1 (OP14): ledger_format, and open_gaps for each candidate.
            "ledger_format": self._form,
            "head": self.head(),
            "candidates": self._candidate_rows(),
            "history": [
                json.loads(r[0]) for r in self.db.execute("SELECT body FROM contract_history ORDER BY seq")
            ],
            "objects": {
                h: json.loads(b)
                for h, b in self.db.execute("SELECT hash,body FROM contract_objects ORDER BY hash")
            },
            "results": [
                json.loads(r[0]) for r in self.db.execute("SELECT body FROM contract_results ORDER BY key")
            ],
        }

    def park_by_review(self, candidate, now):
        """OP16 (Chief S4-4a option c; S4-4d D1): a Chief review with outcome unknown parks an
        evaluated candidate. Allowed only from 'evaluated'; every other state is refused. In the
        graph only W2.park_candidate writes it (wired in S10). Unlike 'parked' (resume() with a
        reviewed unknown Knowledge answer), no gap or answer is involved."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self._candidate(candidate)
            require(row[2] == "evaluated", "only an evaluated candidate can be parked by review")
            self.db.execute(
                "UPDATE contract_candidates SET state='parked_by_review' WHERE id=?", (candidate,)
            )
            event = {"event": "parked_by_review", "binding": row[1], "at": now}
            self._history(candidate, event)
            return {"executed": True, "result": event}

    # S4-4g1/g1b (OP14, Chief N2): ledger format marker and settlement rows. Kept at the end of the
    # class so the line references of as-built picture 5 and s4-ledger-map.json do not move.
    # Opening never writes to an old ledger: form 1 opens read-only; only migrate() upgrades it.
    # S4-4g1c: the read-only open leaves the ledger directory unchanged (no -wal/-shm files).
    def _connect(self, path):
        self._path, self._form = path, _probe_format(path)
        if self._form == "1":
            self.db = _ReadOnlyLedger(path)
        elif self._form == UNFINISHED:
            self.db = _UnfinishedLedger()
        else:
            Store.__init__(self, path)

    def _open_ledger(self):
        if self._form in ("1", UNFINISHED) or (self._form is None and self._unmarked_old_ledger()):
            return
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS contract_meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS contract_settled(gap TEXT PRIMARY KEY, candidate TEXT, review TEXT, how TEXT);
        """)
        if self._form is None:  # a new ledger is created in form 2
            self.db.execute("INSERT OR IGNORE INTO contract_meta VALUES('ledger_format',?)", (LEDGER_FORMAT,))
            self._form = LEDGER_FORMAT
        self.db.commit()

    def _unmarked_old_ledger(self):
        """The main file showed no ledger, but the writable connection (which reads the -wal) finds
        an unmarked one: a form-1 ledger with an unfinished write. Nothing has been written yet;
        close it and refuse every statement until migrate()."""
        meta = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='contract_meta'")
        if meta.fetchone() or not self.db.execute("SELECT 1 FROM contract_objects LIMIT 1").fetchone():
            return False
        self.db.close()
        self._form, self.db = UNFINISHED, _UnfinishedLedger()
        return True

    def migrate(self):
        """Form 1 -> form 2, explicit and in one transaction. Each gap with a 'gap:<hash>' result
        was settled by resume() and gets its settlement row; a gap without a result stays open.
        Idempotent: on a form-2 ledger it writes nothing and returns the same settlements."""
        if self._form != LEDGER_FORMAT:
            self.db.close()
            Store.__init__(self, self._path)  # explicit: migrate() opens the ledger for writing
            try:
                self._migrate_once()
            except BaseException:  # rolled back: the ledger is still form 1; read-only again
                self.db.close()
                self._connect(self._path)
                raise
            self._form = LEDGER_FORMAT
        rows = self.db.execute("SELECT gap,candidate,review,how FROM contract_settled ORDER BY gap")
        return {"ledger_format": self._form, "settled": [list(r) for r in rows]}

    def _migrate_once(self):
        """One transaction. An unfinished ledger may turn out to be form 2 already (nothing to do)."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            require("contract_objects" in tables, "not a contract ledger")
            if "contract_meta" in tables:
                row = self.db.execute("SELECT value FROM contract_meta WHERE key='ledger_format'").fetchone()
                form = row[0] if row else "1"
                require(form in READABLE_FORMATS, f"unknown ledger format {form}; this build reads 1 and 2")
                if form == LEDGER_FORMAT:
                    return
            self.db.execute("CREATE TABLE IF NOT EXISTS contract_meta(key TEXT PRIMARY KEY, value TEXT)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS contract_settled(gap TEXT PRIMARY KEY, candidate TEXT, review TEXT, how TEXT)"
            )
            rows = self.db.execute(
                "SELECT key,candidate,body FROM contract_results WHERE key LIKE 'gap:%' ORDER BY key"
            ).fetchall()
            for key, candidate, body in rows:
                gap, result = key[len("gap:") :], json.loads(body)
                if result["decision"] == "park_unknown":
                    how, review = "unknown", self._review_for(gap, result["world"])
                else:
                    how, review = "resolved", result["resume"]["review"]
                self._settle(gap, candidate, review, how)
            self.db.execute("INSERT INTO contract_meta VALUES('ledger_format',?)", (LEDGER_FORMAT,))

    def _review_for(self, gap, edition):
        for review_id, answer, reviewed in self.db.execute(
            "SELECT id,answer,edition FROM contract_reviews ORDER BY id"
        ).fetchall():
            if reviewed == edition and self.get(answer)["gap"] == gap:
                return review_id
        return None

    def _save_result(self, key, candidate, result):
        self.db.execute("INSERT INTO contract_results VALUES(?,?,?)", (key, candidate, canonical(result)))

    def _candidate_rows(self):
        rows = self.db.execute("SELECT * FROM contract_candidates ORDER BY id").fetchall()
        return [
            dict(zip(("id", "initial", "binding", "state", "gap", "runs"), row))
            | {"open_gaps": self._open_gaps(row[0])}
            | {"unsupported_claims": self._unsupported(row[0]) if row[3] == "paused" else []}
            for row in rows
        ]

    def _rebound(self, bundle, world, now):
        """A copy of the bound inputs with I1 (world) moved to the given reviewed edition."""
        bundle = json.loads(canonical(bundle))
        bundle["world"] = world
        bundle["pins"]["world"] = world
        bundle["context"]["cutoff"] = now
        return bundle

    def _resume_record(self, candidate, reviewed_edition, bundle, bound_review):
        """One gap reviewed at the bound head: {} (the record and key stay as they were, so old
        ledgers replay). Otherwise name the bound edition with its own receipt, every settled gap
        with its own review, the I2-I4 pins, and a continuation id over the candidate, its version,
        the settled gaps with their reviews and the target bundle (OP14 C-2, C-3, C-4)."""
        rows = self.db.execute(
            "SELECT s.gap, s.review, r.edition FROM contract_settled s JOIN contract_reviews r "
            "ON r.id = s.review WHERE s.candidate=? ORDER BY s.rowid",
            (candidate,),
        ).fetchall()
        bound = bundle["world"]
        if len(rows) == 1 and reviewed_edition == bound:
            return {}
        settled = [{"gap": g, "review": r, "reviewed_edition": e} for g, r, e in rows]
        initial = self._candidate(candidate)[0]
        target = digest(bundle)
        return {
            "bound_edition": bound,
            "bound_review": bound_review,
            "settled_gaps": settled,
            "retained_inputs": {
                name: {
                    "pin": bundle["pins"][name],
                    "reason": "unchanged exact prior input; freshness rechecked",
                }
                for name in ("mandate", "registry", "outcomes")
            },
            "target_bundle": target,
            "continuation_id": digest([candidate, initial, [[g, r] for g, r, _ in rows], target]),
        }

    def _receipt_id(self, edition):
        """The id of the Chief review receipt that made this edition, or None (the seed's receipt
        is not indexed in contract_reviews)."""
        row = self.db.execute("SELECT id FROM contract_reviews WHERE edition=?", (edition,)).fetchone()
        return row[0] if row else None

    def _head_receipt(self, now):
        head = self.head()
        row = self.db.execute(
            "SELECT id,hash,answer FROM contract_reviews WHERE edition=?", (head,)
        ).fetchone()
        require(row is not None, "head edition has no Chief review receipt; candidate stays paused")
        try:
            self._chief(self.get(row[1]), {"answer": row[2], "edition": head}, now)
        except ValueError as error:
            raise ValueError(
                f"head edition review receipt not valid ({error}); candidate stays paused"
            ) from None
        return row[0]

    def _unsupported(self, candidate):
        """Dependent claims not supported at head, in the candidate's claim order (OP14)."""
        edition = self.get(self.head())
        claims = self.get(self._candidate(candidate)[0])["candidate"]["claims"]
        return [k for k in claims if edition["claims"][k]["status"] != "supported"]

    def _final_result(self, candidate):
        """The one stored gap result of a candidate that resumed or was parked, else None."""
        row = self.db.execute(
            "SELECT body FROM contract_results WHERE candidate=? AND (key LIKE 'gap:%' OR key LIKE "
            "'continuation:%')",
            (candidate,),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def _settled_row(self, gap):
        if self._form != LEDGER_FORMAT:
            return None
        return self.db.execute("SELECT review, how FROM contract_settled WHERE gap=?", (gap,)).fetchone()

    def _settle(self, gap, candidate, review, how):
        self.db.execute("INSERT INTO contract_settled VALUES(?,?,?,?)", (gap, candidate, review, how))

    def _require_open_gap(self, gap, candidate):
        require(gap in self._open_gaps(candidate), "gap is closed")

    def _open_gaps(self, candidate):
        return [
            r[0]
            for r in self.db.execute(
                "SELECT hash FROM contract_gaps WHERE candidate=? AND hash NOT IN "
                f"({_SETTLED[self._form]}) ORDER BY rowid",
                (candidate,),
            )
        ]


# Ledger table layout, separate from VERSION (S4-4g1, OP14). Form 1 = no marker (before S4-4g1).
LEDGER_FORMAT = "2"
READABLE_FORMATS = {"1", "2"}
OLD_FORM_WRITE = "old ledger (form 1) is read-only; call migrate() before any write"
UNFINISHED = "unfinished"
UNFINISHED_WRITE = (
    "ledger has an unfinished write (a non-empty -wal file beside it); a read-only open would change "
    "the directory; call migrate() to open it for writing"
)
# Settled gaps per form. Form 1 keeps no settlement rows: a gap with a 'gap:<hash>' result is settled.
_SETTLED = {
    "1": "SELECT substr(key, 5) FROM contract_results WHERE key LIKE 'gap:%'",
    "2": "SELECT gap FROM contract_settled",
}


def _probe_format(path):
    """None for a new ledger, else its form. Reads only; an unknown marker is refused."""
    from pathlib import Path

    if str(path) == ":memory:" or not Path(path).exists():
        return None
    conn = _read_only_connection(path)  # main file only: classifies, and never touches the directory
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "contract_objects" not in tables:
            return None
        row = None
        if "contract_meta" in tables:
            row = conn.execute("SELECT value FROM contract_meta WHERE key='ledger_format'").fetchone()
    finally:
        conn.close()
    form = row[0] if row else "1"
    require(form in READABLE_FORMATS, f"unknown ledger format {form}; this build reads 1 and 2")
    # Only a form-1 ledger is opened read-only, so only there does an unfinished write matter. A
    # form-2 ledger with a live -wal (another open handle) opens for writing as before.
    return UNFINISHED if form == "1" and _unfinished_write(path) else form


def _unfinished_write(path):
    from pathlib import Path

    wal = Path(f"{path}-wal")
    return wal.exists() and wal.stat().st_size > 0


def _read_only_connection(path):
    """The one read-only connection of both the probe and _ReadOnlyLedger. immutable=1 makes SQLite
    read the main file only and create no -wal/-shm beside it. The reads are complete only when no
    non-empty -wal file holds an unfinished write: _ReadOnlyLedger requires that; the probe only
    classifies the ledger from the main file."""
    import sqlite3
    from pathlib import Path

    uri = f"{Path(path).resolve().as_uri()}?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True, check_same_thread=False)


class _UnfinishedLedger:
    """A ledger with an unfinished write: no connection is opened, every statement is refused."""

    def execute(self, sql, params=()):
        raise ValueError(UNFINISHED_WRITE)

    def executescript(self, script):
        """Schema setup in __init__ is skipped; migrate() opens the ledger for writing."""

    def commit(self):
        """Nothing to commit."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        """No connection to close."""


class _ReadOnlyLedger:
    """A form-1 ledger opened by this build: SELECT only, through a read-only connection. Every
    mutating call starts with BEGIN IMMEDIATE (or another write) and is refused, naming migrate()."""

    def __init__(self, path):
        require(not _unfinished_write(path), UNFINISHED_WRITE)
        self._conn = _read_only_connection(path)

    def execute(self, sql, params=()):
        require(sql.lstrip().upper().startswith("SELECT"), OLD_FORM_WRITE)
        return self._conn.execute(sql, params)

    def refuse_write(self):
        """Store.deliver calls this before any sink call when a row is due (S4 R1)."""
        raise ValueError(OLD_FORM_WRITE)

    def executescript(self, script):
        """Schema setup in __init__: a form-1 ledger already has its tables; nothing is run."""

    def commit(self):
        """Nothing to commit: no write is accepted."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        self._conn.close()
