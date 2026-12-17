# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

"""
Tests for mssql/operations.py — DatabaseOperations helpers.
"""

import datetime
import zoneinfo
from unittest import mock

from django.test import SimpleTestCase
from django.test.utils import override_settings

from mssql.operations import DatabaseOperations


def _ops():
    """Return a DatabaseOperations instance with a mocked timezone."""
    return DatabaseOperations(mock.MagicMock(timezone_name="UTC"))


class TestQuoteName(SimpleTestCase):
    """Regression tests for quote_name bracket escaping (issue #607)."""

    def test_simple_name(self):
        """An unadorned name is wrapped in brackets."""
        self.assertEqual(_ops().quote_name("col"), "[col]")

    def test_empty_string(self):
        """Empty string passes through unchanged."""
        self.assertEqual(_ops().quote_name(""), "")

    def test_none(self):
        """None passes through unchanged."""
        self.assertIsNone(_ops().quote_name(None))

    def test_already_quoted(self):
        """An already bracket-quoted name is returned as-is."""
        self.assertEqual(_ops().quote_name("[col]"), "[col]")

    def test_name_with_closing_bracket(self):
        """#607: A name containing ] must escape it as ]]."""
        self.assertEqual(_ops().quote_name("a]b"), "[a]]b]")

    def test_name_with_multiple_closing_brackets(self):
        """All ] characters are doubled."""
        self.assertEqual(_ops().quote_name("a]]b"), "[a]]]]b]")

    def test_name_starting_with_bracket(self):
        """A name that starts with ] but isn't already quoted."""
        self.assertEqual(_ops().quote_name("]col"), "[]]col]")

    def test_name_ending_with_bracket(self):
        """A name that ends with ] but isn't already quoted."""
        self.assertEqual(_ops().quote_name("col]"), "[col]]]")

    def test_already_quoted_with_inner_bracket(self):
        """Already-quoted name with inner ] is returned as-is (quoted once).

        ``[a]]b]`` is the valid T-SQL representation of the identifier ``a]b``
        — the ``]]`` escapes the inner bracket. The early-return path must
        recognise this as already-quoted without re-quoting.
        """
        self.assertEqual(_ops().quote_name("[a]]b]"), "[a]]b]")

    def test_dot_in_name(self):
        """Dots are treated as literal characters, not schema separators."""
        self.assertEqual(_ops().quote_name("schema.table"), "[schema.table]")


class TestDateTimeFieldAdaptation(SimpleTestCase):
    @override_settings(USE_TZ=True)
    def test_aware_datetime_uses_per_database_timezone(self):
        database_timezone = zoneinfo.ZoneInfo("Europe/Berlin")
        operations = DatabaseOperations(
            mock.MagicMock(timezone_name="Europe/Berlin", timezone=database_timezone)
        )
        value = datetime.datetime(2024, 3, 28, 16)

        read = operations.convert_datetimefield_value(value, None, operations.connection)
        adapted = operations.adapt_datetimefield_value(read)

        self.assertEqual(
            read,
            datetime.datetime(2024, 3, 28, 16, tzinfo=database_timezone),
        )
        self.assertEqual(adapted, read)
        self.assertIs(adapted.tzinfo, database_timezone)
