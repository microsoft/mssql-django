# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from eng.devfoundry import state as S
from eng.devfoundry.state import StateError, Store

REPO = "owner/repo"


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "nested" / "state.sqlite3"
        self.now = [1000.0]
        self.store = Store(self.path, clock=lambda: self.now[0])

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def test_duplicate_discovery_is_idempotent(self):
        self.assertTrue(self.store.ensure(REPO, 1))
        self.store.transition(REPO, 1, S.TRIAGED, "triaged")
        self.assertFalse(self.store.ensure(REPO, 1))
        self.assertEqual(self.store.get(REPO, 1)["state"], S.TRIAGED)
        self.assertEqual(len(self.store.items(REPO)), 1)

    def test_invalid_transitions_and_stale_expectations_are_rejected(self):
        self.store.ensure(REPO, 1)
        for target in (S.PR_DRAFT, S.READY_FOR_HUMAN, S.VALIDATING):
            with self.subTest(target=target):
                with self.assertRaisesRegex(StateError, "Invalid transition"):
                    self.store.transition(REPO, 1, target, "skip")
        with self.assertRaisesRegex(StateError, "expected"):
            self.store.transition(REPO, 1, S.TRIAGED, "x", expected=S.ELIGIBLE)
        with self.assertRaises(StateError):
            self.store.transition(REPO, 1, S.TRIAGED, "x", secret="nope")
        self.store.transition(REPO, 1, S.BLOCKED, "blocked")
        self.store.transition(REPO, 1, S.DISCOVERED, "re-triage")
        self.store.transition(REPO, 1, S.FAILED, "gave up")
        self.assertEqual(S.TRANSITIONS[S.FAILED], set())
        self.assertEqual([s for s, targets in S.TRANSITIONS.items() if S.READY_FOR_HUMAN in targets],
                         [S.WAITING_REVIEW])

    def test_lease_is_exclusive_until_released_or_expired(self):
        self.store.ensure(REPO, 1)
        self.assertTrue(self.store.acquire_lease(REPO, 1, "a", ttl=60))
        self.assertFalse(self.store.acquire_lease(REPO, 1, "b", ttl=60))
        self.assertTrue(self.store.acquire_lease(REPO, 1, "a", ttl=60))
        self.now[0] += 61
        self.assertIsNone(self.store.lease_owner(REPO, 1))
        self.assertTrue(self.store.acquire_lease(REPO, 1, "b", ttl=60))
        self.store.release_lease(REPO, 1, "a")  # not the owner: no effect
        self.assertEqual(self.store.lease_owner(REPO, 1), "b")

    def test_lease_is_atomic_across_connections(self):
        self.store.ensure(REPO, 1)
        winners, barrier = [], threading.Barrier(8)

        def contend(owner):
            store = Store(self.path)
            barrier.wait()
            if store.acquire_lease(REPO, 1, owner):
                winners.append(owner)
            store.close()

        threads = [threading.Thread(target=contend, args=(f"w{i}",)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(winners), 1)

    def test_restart_resumes_persisted_state_and_operations(self):
        self.store.ensure(REPO, 1)
        self.store.transition(REPO, 1, S.TRIAGED, "t", classification={"classification": "bug"})
        self.store.set_operation("create-pr:owner/repo:1", "done", {"number": 9})
        self.store.record_comment(REPO, 9, "review_comment", 5, "actionable", "a" * 40)
        self.store.record_evidence(REPO, 1, "c" * 40, "validation", True, {"status": "passed"})
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.get(REPO, 1)["classification"], {"classification": "bug"})
        self.assertEqual(self.store.operation("create-pr:owner/repo:1")["result"], {"number": 9})
        self.assertIn(("review_comment", 5), self.store.processed_comments(REPO, 9))
        self.assertEqual(self.store.validated_shas(REPO, 1), {"c" * 40})
        self.store.record_evidence(REPO, 1, "c" * 40, "validation", False, {"status": "failed"})
        self.assertEqual(self.store.validated_shas(REPO, 1), set())

    def test_one_work_item_per_pull_request(self):
        for number in (1, 2):
            self.store.ensure(REPO, number)
        self.store.update(REPO, 1, pr_number=9)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.update(REPO, 2, pr_number=9)


if __name__ == "__main__":
    unittest.main()
