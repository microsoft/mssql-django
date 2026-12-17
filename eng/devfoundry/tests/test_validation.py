# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

import unittest
from pathlib import Path

from eng.devfoundry.simulation import BASE_FILES, FakeExecutor, FakeWorkspace, SIM_LABEL, SIM_TEST
from eng.devfoundry.validation import (
    Validator, check_scope, django_supported, environment_status, load_profile,
    parse_test_output, support_matrix,
)

PROFILE = load_profile()
REPO_ROOT = Path(__file__).resolve().parents[3]
TEST_BODY = "class SimulationTests:\n    def test_quoting(self):\n        self.assertEqual(1, 1)\n"


class OutputParsingTests(unittest.TestCase):
    def test_environment_failure_is_not_a_reproduction(self):
        for output in ("django.db.utils.OperationalError: ('08001', '[08001] TCP Provider')\n"
                       "Ran 1 test in 0.1s\n\nFAILED (errors=1)\n",
                       "Got an error creating the test database: Login failed\n"):
            with self.subTest(output=output[:30]):
                outcome = parse_test_output(output, 1)
                self.assertTrue(outcome.environment_failure)
                self.assertFalse(outcome.red)

    def test_zero_tests_and_collection_errors_are_not_green_or_red(self):
        self.assertFalse(parse_test_output("Ran 0 tests in 0.000s\n\nOK\n", 0).green)
        broken = parse_test_output("ERROR: x (unittest.loader._FailedTest)\nRan 1 test in 0s\n\n"
                                   "FAILED (errors=1)\n", 1)
        self.assertFalse(broken.red)
        outcome = parse_test_output("Ran 3 tests in 1s\n\nOK (skipped=1)\n", 0)
        self.assertTrue(outcome.green)
        self.assertEqual((outcome.ran, outcome.skipped), (3, 1))
        self.assertFalse(parse_test_output("Ran 3 tests in 1s\n\nOK\n", 0, timed_out=True).green)


class ConfigurationTests(unittest.TestCase):
    def test_matrix_and_version_gating_come_from_repository_files(self):
        matrix = support_matrix(REPO_ROOT)
        self.assertEqual(matrix["drivers"], ["mssql_python", "pyodbc"])
        self.assertTrue(matrix["environments"])
        self.assertTrue(django_supported(matrix["django_versions"][0] + ".3", matrix))
        self.assertFalse(django_supported("3.2", matrix))
        self.assertTrue(django_supported(None, matrix))

    def test_missing_or_unapproved_environment_blocks(self):
        self.assertFalse(environment_status({}, {})[0])
        approved = {"test_environment": {"disposable": True, "approved_hosts": ["sqltest"]}}
        self.assertFalse(environment_status(approved, {"MSSQL_HOST": "prod-db"})[0])
        self.assertTrue(environment_status(approved, {"MSSQL_HOST": "SQLTEST"})[0])
        not_disposable = {"test_environment": {"disposable": "yes", "approved_hosts": ["sqltest"]}}
        self.assertFalse(environment_status(not_disposable, {"MSSQL_HOST": "sqltest"})[0])


class ScopeTests(unittest.TestCase):
    def scope(self, changed, diff, deleted=()):
        return check_scope(changed, list(deleted), diff, PROFILE)["violations"]

    def test_valid_fix_has_no_violations(self):
        diff = ("+++ b/testapp/tests/test_x.py\n+    def test_y(self):\n+        self.assertEqual(1, 1)\n"
                "+++ b/mssql/compiler.py\n+    return fixed\n")
        self.assertEqual(self.scope(["mssql/compiler.py", "testapp/tests/test_x.py"], diff), [])

    def test_restricted_changes_are_violations(self):
        test, product = "testapp/tests/test_x.py", "mssql/compiler.py"
        cases = {
            "Forbidden": ([test, product, ".github/workflows/ci.yml"], ""),
            "outside": ([test, product, "docs/x.md"], ""),
            "skip": ([test, product], f"+++ b/{test}\n+    @unittest.skip('later')\n"),
            "Removes a test": ([test, product], f"+++ b/{test}\n-    def test_old(self):\n"),
            "Removes assertions": ([test, product], f"+++ b/{test}\n-        self.assertTrue(x)\n"),
            "feature flag": ([test, product, "mssql/features.py"],
                             "+++ b/mssql/features.py\n-    supports_x = True\n+    supports_x = False\n"),
            "No regression test": ([product], ""),
            "No product": ([test], ""),
        }
        for needle, (changed, diff) in cases.items():
            with self.subTest(needle=needle):
                self.assertIn(needle, " ".join(self.scope(changed, diff)))
        self.assertIn("deleted", " ".join(self.scope([test, product], "", deleted=[test])))
        self.assertIn("Forbidden", " ".join(self.scope([test, product, "testapp/settings.py"], "")))


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        self.workspace = FakeWorkspace(BASE_FILES, github=None)

    def candidate(self, files, base=None):
        base = base or self.workspace.base
        return self.workspace._store({**self.workspace.commits[base], **files}, base)

    def validate(self, candidate, base=None, *, healthy=True, environment=(True, "ok"),
                 expected="AssertionError"):
        executor = FakeExecutor(self.workspace, healthy=healthy)
        validator = Validator(self.workspace, executor, PROFILE, environment)
        report = validator.validate(base=base or self.workspace.base, candidate=candidate,
                                    regression=[SIM_LABEL], targeted=[], expected_failure=expected,
                                    affected_driver="pyodbc", name="v")
        return report, executor

    def fixed(self):
        return self.candidate({SIM_TEST: TEST_BODY, "mssql/operations.py": "# FIXED\n"})

    def test_red_before_green_after_on_both_drivers(self):
        report, executor = self.validate(self.fixed())
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["drivers"], ["pyodbc", "mssql_python"])
        phases = [(r["driver"], r["phase"]) for r in report["runs"]]
        self.assertEqual(phases, [("pyodbc", "base"), ("pyodbc", "candidate"),
                                  ("mssql_python", "base"), ("mssql_python", "candidate")])
        self.assertFalse(self.workspace.trees)  # every worktree cleaned up

    def test_test_passing_on_base_is_not_reproduced(self):
        base = self.candidate({"mssql/operations.py": "# FIXED already\n"})
        candidate = self.candidate({SIM_TEST: TEST_BODY, "mssql/operations.py": "# FIXED twice\n"}, base)
        self.assertEqual(self.validate(candidate, base)[0]["status"], "not-reproduced")

    def test_wrong_failure_signature_is_not_reproduced(self):
        self.assertEqual(self.validate(self.fixed(), expected="IntegrityError")[0]["status"],
                         "not-reproduced")

    def test_candidate_still_failing_is_failed(self):
        candidate = self.candidate({SIM_TEST: TEST_BODY, "mssql/operations.py": "# wrong fix\n"})
        report, _ = self.validate(candidate)
        self.assertEqual(report["status"], "failed")

    def test_environment_problems_block_without_running_tests(self):
        report, executor = self.validate(self.fixed(), healthy=False)
        self.assertEqual(report["status"], "blocked")
        self.assertIn("not a reproduction", report["reasons"][0])
        self.assertFalse([c for c in executor.calls if c[0] == "tests"])
        report, executor = self.validate(self.fixed(), environment=(False, "No approved database."))
        self.assertEqual((report["status"], executor.calls), ("blocked", []))

    def test_scope_violation_blocks_before_tests(self):
        candidate = self.candidate({SIM_TEST: TEST_BODY, "mssql/operations.py": "# FIXED\n",
                                    "setup.py": "evil\n"})
        report, executor = self.validate(candidate)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(executor.calls, [])


if __name__ == "__main__":
    unittest.main()
