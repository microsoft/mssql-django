# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

"""Persisted lifecycle state (local SQLite) with leases and idempotency keys.

SQLite is for local/controlled hosts only; ephemeral CI runners need an
approved durable store before any remote write is enabled there.
"""

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DISCOVERED = "DISCOVERED"
TRIAGED = "TRIAGED"
ELIGIBLE = "ELIGIBLE"
REPRODUCING = "REPRODUCING"
REPRODUCED = "REPRODUCED"
IMPLEMENTING = "IMPLEMENTING"
VALIDATING = "VALIDATING"
PR_DRAFT = "PR_DRAFT"
WAITING_REVIEW = "WAITING_REVIEW"
REVIEW_FEEDBACK = "REVIEW_FEEDBACK"
READY_FOR_HUMAN = "READY_FOR_HUMAN"
BLOCKED = "BLOCKED"
FAILED = "FAILED"

TRANSITIONS = {
    DISCOVERED: {TRIAGED, BLOCKED, FAILED},
    TRIAGED: {ELIGIBLE, BLOCKED, DISCOVERED},
    ELIGIBLE: {REPRODUCING, BLOCKED, DISCOVERED},
    REPRODUCING: {REPRODUCED, BLOCKED, FAILED},
    REPRODUCED: {IMPLEMENTING, BLOCKED},
    IMPLEMENTING: {VALIDATING, BLOCKED, FAILED},
    VALIDATING: {IMPLEMENTING, PR_DRAFT, BLOCKED, FAILED},
    PR_DRAFT: {WAITING_REVIEW, BLOCKED},
    WAITING_REVIEW: {REVIEW_FEEDBACK, READY_FOR_HUMAN, BLOCKED},
    REVIEW_FEEDBACK: {WAITING_REVIEW, BLOCKED, FAILED},
    READY_FOR_HUMAN: {WAITING_REVIEW, REVIEW_FEEDBACK, BLOCKED},
    BLOCKED: {DISCOVERED},
    FAILED: set(),
}
FIELDS = (
    "base_sha", "classification", "input_sha256", "execution_id", "branch", "pr_number",
    "head_sha", "attempts", "plan",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_items (
    repository TEXT NOT NULL, issue_number INTEGER NOT NULL, state TEXT NOT NULL,
    reason TEXT, base_sha TEXT, classification TEXT, input_sha256 TEXT,
    execution_id TEXT, branch TEXT, pr_number INTEGER, head_sha TEXT,
    attempts INTEGER NOT NULL DEFAULT 0, plan TEXT, updated_at REAL NOT NULL,
    PRIMARY KEY (repository, issue_number));
CREATE UNIQUE INDEX IF NOT EXISTS work_items_pr ON work_items(repository, pr_number)
    WHERE pr_number IS NOT NULL;
CREATE TABLE IF NOT EXISTS transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, repository TEXT, issue_number INTEGER,
    from_state TEXT, to_state TEXT, reason TEXT, at REAL);
CREATE TABLE IF NOT EXISTS leases (
    repository TEXT NOT NULL, issue_number INTEGER NOT NULL, owner TEXT NOT NULL,
    expires_at REAL NOT NULL, PRIMARY KEY (repository, issue_number));
CREATE TABLE IF NOT EXISTS operations (
    key TEXT PRIMARY KEY, status TEXT NOT NULL, result TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS processed_comments (
    repository TEXT, pr_number INTEGER, kind TEXT, comment_id INTEGER, category TEXT,
    head_sha TEXT, response_sha TEXT, at REAL,
    PRIMARY KEY (repository, pr_number, kind, comment_id));
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT, repository TEXT, issue_number INTEGER,
    sha TEXT, kind TEXT, passed INTEGER, detail TEXT, at REAL);
"""


class StateError(RuntimeError):
    pass


class Store:
    def __init__(self, path, clock=time.time):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._clock = clock

    def close(self):
        self._db.close()

    @contextmanager
    def _transaction(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._db
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    # -- work items -----------------------------------------------------
    def ensure(self, repository, issue_number):
        """Record discovery idempotently; returns True when newly created."""
        with self._transaction() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO work_items (repository, issue_number, state, updated_at)"
                " VALUES (?, ?, ?, ?)", (repository, issue_number, DISCOVERED, self._clock()))
            if cursor.rowcount:
                db.execute(
                    "INSERT INTO transitions (repository, issue_number, from_state, to_state,"
                    " reason, at) VALUES (?, ?, NULL, ?, ?, ?)",
                    (repository, issue_number, DISCOVERED, "Discovered", self._clock()))
            return bool(cursor.rowcount)

    def get(self, repository, issue_number):
        row = self._db.execute(
            "SELECT * FROM work_items WHERE repository = ? AND issue_number = ?",
            (repository, issue_number)).fetchone()
        return _item(row)

    def by_pr(self, repository, pr_number):
        row = self._db.execute(
            "SELECT * FROM work_items WHERE repository = ? AND pr_number = ?",
            (repository, pr_number)).fetchone()
        return _item(row)

    def items(self, repository=None):
        query, args = "SELECT * FROM work_items", ()
        if repository:
            query, args = query + " WHERE repository = ?", (repository,)
        return [_item(row) for row in self._db.execute(query + " ORDER BY issue_number", args)]

    def transition(self, repository, issue_number, to_state, reason, *, expected=None, **fields):
        unknown = set(fields) - set(FIELDS)
        if unknown:
            raise StateError("Unknown work item fields: " + ", ".join(sorted(unknown)))
        with self._transaction() as db:
            row = db.execute(
                "SELECT state FROM work_items WHERE repository = ? AND issue_number = ?",
                (repository, issue_number)).fetchone()
            if row is None:
                raise StateError(f"Issue #{issue_number} is not tracked.")
            current = row["state"]
            if expected is not None and current != expected:
                raise StateError(f"Issue #{issue_number} is {current}, expected {expected}.")
            if to_state not in TRANSITIONS[current]:
                raise StateError(f"Invalid transition {current} -> {to_state}.")
            values = {k: (json.dumps(v) if k in ("classification", "plan") else v)
                      for k, v in fields.items()}
            assignments = "".join(f", {key} = ?" for key in values)
            db.execute(
                f"UPDATE work_items SET state = ?, reason = ?, updated_at = ?{assignments}"
                " WHERE repository = ? AND issue_number = ?",
                (to_state, reason, self._clock(), *values.values(), repository, issue_number))
            db.execute(
                "INSERT INTO transitions (repository, issue_number, from_state, to_state, reason,"
                " at) VALUES (?, ?, ?, ?, ?, ?)",
                (repository, issue_number, current, to_state, reason, self._clock()))

    def update(self, repository, issue_number, **fields):
        """Update fields without changing state (e.g. attempt counters)."""
        unknown = set(fields) - set(FIELDS)
        if unknown or not fields:
            raise StateError("Invalid work item update.")
        values = {k: (json.dumps(v) if k in ("classification", "plan") else v)
                  for k, v in fields.items()}
        with self._transaction() as db:
            db.execute(
                "UPDATE work_items SET " + ", ".join(f"{k} = ?" for k in values)
                + ", updated_at = ? WHERE repository = ? AND issue_number = ?",
                (*values.values(), self._clock(), repository, issue_number))

    def history(self, repository, issue_number):
        return [dict(row) for row in self._db.execute(
            "SELECT from_state, to_state, reason FROM transitions WHERE repository = ? AND"
            " issue_number = ? ORDER BY id", (repository, issue_number))]

    # -- leases ---------------------------------------------------------
    def acquire_lease(self, repository, issue_number, owner, ttl=3600):
        now = self._clock()
        with self._transaction() as db:
            row = db.execute(
                "SELECT owner, expires_at FROM leases WHERE repository = ? AND issue_number = ?",
                (repository, issue_number)).fetchone()
            if row and row["owner"] != owner and row["expires_at"] > now:
                return False
            db.execute(
                "INSERT OR REPLACE INTO leases (repository, issue_number, owner, expires_at)"
                " VALUES (?, ?, ?, ?)", (repository, issue_number, owner, now + ttl))
            return True

    def release_lease(self, repository, issue_number, owner):
        with self._transaction() as db:
            db.execute("DELETE FROM leases WHERE repository = ? AND issue_number = ? AND owner = ?",
                       (repository, issue_number, owner))

    def lease_owner(self, repository, issue_number):
        row = self._db.execute(
            "SELECT owner, expires_at FROM leases WHERE repository = ? AND issue_number = ?",
            (repository, issue_number)).fetchone()
        return row["owner"] if row and row["expires_at"] > self._clock() else None

    # -- idempotent operations -------------------------------------------
    def operation(self, key):
        row = self._db.execute("SELECT * FROM operations WHERE key = ?", (key,)).fetchone()
        return None if row is None else {
            "key": key, "status": row["status"],
            "result": json.loads(row["result"]) if row["result"] else None}

    def set_operation(self, key, status, result=None):
        with self._transaction() as db:
            db.execute("INSERT OR REPLACE INTO operations (key, status, result, updated_at)"
                       " VALUES (?, ?, ?, ?)", (key, status, json.dumps(result), self._clock()))

    # -- review comments ---------------------------------------------------
    def processed_comments(self, repository, pr_number):
        return {(row["kind"], row["comment_id"]): dict(row) for row in self._db.execute(
            "SELECT * FROM processed_comments WHERE repository = ? AND pr_number = ?",
            (repository, pr_number))}

    def record_comment(self, repository, pr_number, kind, comment_id, category, head_sha,
                       response_sha=None):
        with self._transaction() as db:
            db.execute(
                "INSERT OR REPLACE INTO processed_comments (repository, pr_number, kind,"
                " comment_id, category, head_sha, response_sha, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (repository, pr_number, kind, comment_id, category, head_sha, response_sha,
                 self._clock()))

    # -- evidence ----------------------------------------------------------
    def record_evidence(self, repository, issue_number, sha, kind, passed, detail):
        with self._transaction() as db:
            db.execute(
                "INSERT INTO evidence (repository, issue_number, sha, kind, passed, detail, at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (repository, issue_number, sha, kind, int(bool(passed)), json.dumps(detail),
                 self._clock()))

    def validated_shas(self, repository, issue_number):
        return {row["sha"] for row in self._db.execute(
            "SELECT sha FROM evidence e WHERE repository = ? AND issue_number = ? AND"
            " kind = 'validation' AND passed = 1 AND id = (SELECT MAX(id) FROM evidence WHERE"
            " repository = e.repository AND issue_number = e.issue_number AND sha = e.sha AND"
            " kind = 'validation')", (repository, issue_number))}

    def evidence(self, repository, issue_number, sha=None):
        query = "SELECT * FROM evidence WHERE repository = ? AND issue_number = ?"
        args = [repository, issue_number]
        if sha:
            query += " AND sha = ?"
            args.append(sha)
        return [{**dict(row), "detail": json.loads(row["detail"])}
                for row in self._db.execute(query + " ORDER BY id", args)]


def _item(row):
    if row is None:
        return None
    item = dict(row)
    for key in ("classification", "plan"):
        if item[key]:
            item[key] = json.loads(item[key])
    return item
