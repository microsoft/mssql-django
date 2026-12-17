---
name: devfoundry-django-reproduction
description: Reproduce a reported mssql-django defect as a failing Django test against the configured disposable SQL Server, distinguishing real reproduction from environment failures.
---

1. Confirm the environment first: run `python -m testapp.check_driver` with the
   driver selected by `MSSQL_PYTHON_DRIVER` (`pyodbc` or `mssql_python`). A
   login, network, ODBC driver, or database-creation error is an environment
   failure, not a reproduction. Stop and report `environment-failure`.
2. Translate the report into the smallest ORM-level scenario: reuse models in
   `testapp/models.py` when possible; add a model and migration under
   `testapp/` only when no existing model can express the scenario.
3. Encode the expected (correct) behavior as assertions, for example the rows a
   queryset must return or the value a field must round-trip to. Prefer
   asserting results over asserting generated SQL text.
4. Run only the new test label with the repository command
   `python manage.py test <label> --noinput -v 2` and read the output. A real
   reproduction fails with an assertion or the reported SQL Server error.
   Import errors, `_FailedTest`, zero tests run, or setup errors mean the test
   is broken, not that the bug reproduced.
5. Record a stable substring of the failure (the assertion message or SQL
   Server error number) as `expected_failure`; the controller requires the same
   signature when it re-runs the test on the base commit.
6. If the scenario passes on the base commit, report `not-reproduced` with what
   you tried. If the root cause is in Django, a driver, or SQL Server, report
   `upstream-defect`. Do not reproduce security reports.
