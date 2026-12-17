---
name: devfoundry-regression-testing
description: Write and validate mssql-django regression tests and minimal fixes that pass DevFoundry's red-before, green-after, scope, and driver gates.
---

1. Put the regression test in the closest existing module under
   `testapp/tests/` (for example `test_queries.py`, `test_expressions.py`,
   `test_fields.py`). Name it after the behavior, not the issue number, and add
   a one-line docstring or comment that references the issue.
2. The test must fail on the base commit for the reported reason and pass with
   the fix. It must not depend on test order, wall-clock time, or a specific
   driver unless the defect is driver-specific.
3. Fix the root cause under `mssql/` with the smallest change. Follow the
   repository instructions for the touched file (for example `as_microsoft`
   overrides in `functions.py`, structured ORDER BY handling in `compiler.py`).
   Do not post-process compiled SQL with regular expressions.
4. Never weaken the suite: no new skips, `expectedFailure`, `EXCLUDED_TESTS`
   entries, deleted tests, removed assertions, or lowered `supports_*` flags.
   Do not touch workflows, packaging, settings, or the DevFoundry factory.
5. Changes under `mssql/` are shared by both drivers, so the controller
   validates `pyodbc` and `mssql_python`. Run the regression test with each
   driver when your environment allows.
6. List the regression label(s) in `regression_tests` and any nearby suites
   you ran in `targeted_tests`, as dotted labels such as
   `testapp.tests.test_queries.QueryTests.test_name`. Do not add a changelog
   entry; maintainers decide release notes.
