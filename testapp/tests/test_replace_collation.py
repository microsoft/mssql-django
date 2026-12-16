# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

from unittest import mock

from django.db import connection
from django.db.models import Value
from django.db.models.functions import Replace
from django.db.models.sql import Query
from django.test import SimpleTestCase

from ..models import Author


class _DatabaseCollationCursor:
    """A cursor that reports `collation` as the database's default collation.

    Every other statement goes to the real cursor, so the test needs no
    database of its own with that collation.
    """

    def __init__(self, cursor, collation):
        self.cursor = cursor
        self.collation = collation
        self.reporting = False
        self.reported = False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.cursor.close()

    def execute(self, sql, params=None):
        self.reporting = 'DATABASEPROPERTYEX' in sql
        if not self.reporting:
            return self.cursor.execute(sql, params)
        self.reported = True

    def fetchone(self):
        return (self.collation,) if self.reporting else self.cursor.fetchone()

    def __getattr__(self, attr):
        return getattr(self.cursor, attr)


class ReplaceCollationTests(SimpleTestCase):
    """Replace() is case-sensitive whatever the database collation (#420).

    It used to swap _CI for _CS in the database collation, which makes an
    invalid collation when there is no such twin, e.g. for
    SQL_Latin1_General_CP1_CI_AI (no SQL_Latin1_General_CP1_CS_AI exists).
    """

    databases = {'default'}

    def _replace(self, collation, text, old, new):
        real_cursor = connection.cursor
        cursors = []

        def cursor():
            cursors.append(_DatabaseCollationCursor(real_cursor(), collation))
            return cursors[-1]

        expression = Replace(Value(text), Value(old), Value(new))
        with mock.patch.object(connection, 'cursor', cursor):
            sql, params = Query(Author).get_compiler(connection=connection).compile(expression)
        # Without this the test would quietly run on the real database collation.
        self.assertTrue(any(c.reported for c in cursors), 'The collation lookup was not replaced.')
        with connection.cursor() as cursor:
            cursor.execute('SELECT %s' % sql, params)
            return cursor.fetchone()[0]

    def test_case_sensitive_for_database_collation(self):
        for collation in (
            'Latin1_General_CI_AS',
            'Latin1_General_CS_AS',
            'SQL_Latin1_General_CP1_CI_AI',  # No _CS_AI twin.
            'SQL_Danish_Pref_CP1_CI_AS',  # No case-sensitive form at all.
        ):
            with self.subTest(collation=collation):
                self.assertEqual(self._replace(collation, 'some value', 'value', 'data'), 'some data')
                self.assertEqual(self._replace(collation, 'some Value', 'value', 'data'), 'some Value')
