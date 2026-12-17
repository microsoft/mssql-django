# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

import json
import unittest

from eng.devfoundry.contracts import (
    ContractError, issue_input, parse_result, validate_repair_result, validate_result,
)
from eng.devfoundry.policy import (
    AuthorizationError, eligibility, label_plan, readiness_gates, require_maintainer,
    required_drivers, triage_disposition,
)
from eng.devfoundry.validation import PROFILE_PATH, load_profile

PROFILE = load_profile()
SHA = "b" * 40


def packet(labels=()):
    return issue_input("owner/repo", {"number": 7, "title": "t", "body": "b", "labels": list(labels)}, [])


def proposal(p, **overrides):
    result = {
        "schema_version": 1, "repository": "owner/repo", "issue_number": 7,
        "input_sha256": p["input_sha256"], "classification": "bug",
        "component": "query-compilation", "affected_driver": "unknown",
        "evidence": ["e"], "reason": "r", "reproducible_detail": True, "risk": "low",
        "upstream_suspected": False, "reported_django": "5.2",
    }
    result.update(overrides)
    return result


class ContractTests(unittest.TestCase):
    def test_all_four_classifications_have_a_disposition(self):
        p = packet()
        expected = {"bug": "candidate", "enhancement": "triaged", "feature": "triaged",
                    "needs-information": "triaged"}
        for classification, status in expected.items():
            with self.subTest(classification=classification):
                result = validate_result(proposal(p, classification=classification), p)
                self.assertEqual(triage_disposition(p, result, PROFILE)[0], status)

    def test_invalid_schema_is_rejected(self):
        p = packet()
        for bad in (
            proposal(p, classification="bugfix"), proposal(p, input_sha256="0" * 64),
            proposal(p, risk="none"), proposal(p, reproducible_detail="yes"),
            {**proposal(p), "extra": 1}, proposal(p, reported_django="latest"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ContractError):
                    validate_result(bad, p)
        with self.assertRaisesRegex(ContractError, "duplicate key"):
            parse_result('{"a": 1, "a": 2}')

    def test_fixed_repair_requires_regression_test_and_failure_signature(self):
        p = {"schema_version": 1, "repository": "owner/repo", "issue_number": 7, "input_sha256": "x"}
        good = {**p, "outcome": "fixed", "layer": "query-compilation", "root_cause": "c",
                "regression_tests": ["testapp.tests.test_x.T.test_y"], "targeted_tests": [],
                "expected_failure": "AssertionError", "evidence": ["e"], "reason": "r"}
        self.assertEqual(validate_repair_result(good, p), good)
        for bad in ({**good, "regression_tests": []}, {**good, "expected_failure": None},
                    {**good, "regression_tests": ["x; rm -rf /"]}):
            with self.subTest(bad=bad):
                with self.assertRaises(ContractError):
                    validate_repair_result(bad, p)


class PolicyTests(unittest.TestCase):
    def test_conflicting_human_labels_and_security_go_to_human_triage(self):
        p = packet(["enhancement"])
        self.assertEqual(triage_disposition(p, proposal(p), PROFILE)[0], "human-triage")
        p = packet(["area: connectivity-auth"])
        self.assertEqual(triage_disposition(p, proposal(p), PROFILE)[0], "human-triage")
        p = packet()
        self.assertEqual(triage_disposition(p, proposal(p, component="security"), PROFILE)[0],
                         "human-triage")
        self.assertEqual(triage_disposition(p, proposal(p, upstream_suspected=True), PROFILE)[0],
                         "human-triage")

    def test_ineligible_issue_selection(self):
        p = packet()
        issue = {"number": 7, "state": "open", "labels": []}
        ok = dict(allowlist={7}, open_prs=set(), lease_owner=None, owner="me", supported=True)
        self.assertEqual(eligibility(issue, proposal(p), **ok), [])
        cases = {
            "allowlist": ({**ok, "allowlist": set()}, proposal(p)),
            "open pull request": ({**ok, "open_prs": {9}}, proposal(p)),
            "lease": ({**ok, "lease_owner": "other"}, proposal(p)),
            "matrix": ({**ok, "supported": False}, proposal(p)),
            "risk": (ok, proposal(p, risk="medium")),
            "reproduction detail": (ok, proposal(p, reproducible_detail=False)),
            "bugs": (ok, proposal(p, classification="feature")),
        }
        for needle, (kwargs, result) in cases.items():
            with self.subTest(needle=needle):
                self.assertIn(needle, " ".join(eligibility(issue, result, **kwargs)).lower())

    def test_labels_are_never_invented(self):
        p = packet()
        plan = label_plan({"labels": []}, proposal(p, classification="feature"), "triaged", {"bug"}, PROFILE)
        self.assertIn(plan["action"], ("missing-label", "none"))
        self.assertEqual(label_plan({"labels": []}, proposal(p), "candidate", {"Bug"}, PROFILE)["action"], "add")
        self.assertEqual(label_plan({"labels": ["bug"]}, proposal(p), "candidate", {"bug"}, PROFILE)["action"], "none")

    def test_two_driver_selection(self):
        self.assertEqual(required_drivers("pyodbc", ["mssql/compiler.py"], PROFILE),
                         ["pyodbc", "mssql_python"])
        self.assertEqual(required_drivers("mssql_python", ["testapp/tests/test_x.py"], PROFILE),
                         ["mssql_python"])
        self.assertEqual(len(required_drivers("unknown", [], PROFILE)), 2)

    def test_committed_profile_holds_no_private_configuration(self):
        text = PROFILE_PATH.read_text(encoding="utf-8").lower()
        for private in ("agency_command", "approved_hosts", "password", "token", "write_repositories"):
            self.assertNotIn(private, text)


class MaintainerTests(unittest.TestCase):
    def test_only_maintain_or_admin_roles_pass_and_unknown_identities_fail_closed(self):
        role = load_profile()["maintainer_role"]
        for permissions in ({"maintain": True}, {"admin": True}):
            with self.subTest(permissions=permissions):
                access = {"login": "m", "permissions": {"pull": True, "push": True, **permissions}}
                self.assertEqual(require_maintainer(access, role, "o/r"), "m")
        for access in ({"login": "c", "permissions": {"pull": True, "triage": True, "push": True}},
                       {"login": "c", "permissions": None}, {"login": None, "permissions": {"admin": True}},
                       {"login": "c", "permissions": {"maintain": "true"}}, None):
            with self.subTest(access=access):
                with self.assertRaises(AuthorizationError):
                    require_maintainer(access, role, "o/r")


class ReadinessTests(unittest.TestCase):
    def gates(self, **overrides):
        args = dict(
            pr={"state": "open", "head_ref": "devfoundry/issue-7", "head_sha": SHA},
            expected_branch="devfoundry/issue-7", expected_sha=SHA, validated_shas={SHA},
            checks=[{"name": "CI", "state": "success"}], required_checks=["CI"], unprocessed=[],
            threads=[], reviews=[], blocking_comments=[], own_login="bot")
        args.update(overrides)
        return {g["gate"]: g["passed"] for g in readiness_gates(**args)}

    def test_all_gates_pass_only_when_everything_is_current(self):
        self.assertTrue(all(self.gates().values()))
        failing = {
            "expected-head": dict(expected_sha="c" * 40),
            "validated-current-head": dict(validated_shas=set()),
            "ci-success": dict(checks=[{"name": "CI", "state": "failure"}]),
        }
        for gate, override in failing.items():
            with self.subTest(gate=gate):
                self.assertFalse(self.gates(**override)[gate])
        for checks in ([], [{"name": "CI", "state": "pending"}], [{"name": "Other", "state": "success"}]):
            with self.subTest(checks=checks):
                self.assertFalse(self.gates(checks=checks)["ci-success"])
        self.assertFalse(self.gates(threads=[{"id": "T", "resolved": False, "outdated": False,
                                              "comment_ids": [1]}])["threads-resolved"])
        self.assertFalse(self.gates(unprocessed=[{"id": 1}])["no-new-comments"])
        self.assertFalse(self.gates(blocking_comments=[("review", 1)])["no-human-only-feedback"])

    def test_latest_change_request_per_reviewer_counts(self):
        requested = [{"author": "m", "state": "CHANGES_REQUESTED"}]
        self.assertFalse(self.gates(reviews=requested)["no-change-requests"])
        resolved = requested + [{"author": "m", "state": "APPROVED"}]
        self.assertTrue(self.gates(reviews=resolved)["no-change-requests"])


if __name__ == "__main__":
    unittest.main()
