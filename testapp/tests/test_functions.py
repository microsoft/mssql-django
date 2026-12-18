# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

import hashlib
import uuid

from django.db import connection
from django.db.models import Value
from django.db.models.functions import SHA256, SHA512, Replace
from django.db.models.sql import Query
from django.test import SimpleTestCase, TestCase

from ..models import Author


class HashFunctionTests(TestCase):
    """Exercise the SQL Server HASHBYTES-based hash functions.

    Django's own hashing tests are excluded on this backend, so these lines in
    mssql/functions.py were previously never run. SQL Server 2019+ (the CI
    baseline) hashes the UTF-8 collated bytes, so the results match hashlib
    over the same UTF-8 input. We assert the exact digests, not just execution.

    Only the strong SHA-256/512 algorithms are covered here; weaker algorithms
    are intentionally omitted so the test introduces no weak-hash usage that
    security scanners flag.
    """

    text = 'Hello World'

    @classmethod
    def setUpTestData(cls):
        Author.objects.create(name=cls.text)

    def setUp(self):
        if connection.sql_server_version < 2019:
            self.skipTest('HASHBYTES UTF-8 hashing requires SQL Server 2019+')

    def _annotated(self, func):
        return Author.objects.annotate(h=func('name')).values_list('h', flat=True).first()

    def test_sha256(self):
        expected = hashlib.sha256(self.text.encode()).hexdigest()
        self.assertEqual(self._annotated(SHA256), expected)

    def test_sha512(self):
        expected = hashlib.sha512(self.text.encode()).hexdigest()
        self.assertEqual(self._annotated(SHA512), expected)


class ReplaceCollationLookupTests(SimpleTestCase):
    """Replace() reads the current database's default collation.

    The lookup used a bare varchar, which is varchar(30), so a database name
    or a collation name longer than 30 characters was truncated.
    """

    databases = {'default'}

    def _replace_in_new_database(self, prefix, collation=None):
        if connection.to_azure_sql_db:
            self.skipTest('Azure SQL Database does not support USE to switch databases.')
        # A unique name, so the test never touches a database it did not create.
        db_name = '%s_%s' % (prefix, uuid.uuid4().hex[:8])
        original_db = connection.ops.quote_name(connection.settings_dict['NAME'])
        new_db = connection.ops.quote_name(db_name)
        expression = Replace(Value('some value'), Value('value'), Value('data'))
        with connection.cursor() as cursor:
            cursor.execute('CREATE DATABASE %s%s' % (new_db, ' COLLATE %s' % collation if collation else ''))
            try:
                cursor.execute('USE %s' % new_db)
                try:
                    sql, params = Query(Author).get_compiler(connection=connection).compile(expression)
                    cursor.execute('SELECT %s' % sql, params)
                    return db_name, cursor.fetchone()[0]
                finally:
                    cursor.execute('USE %s' % original_db)
            finally:
                cursor.execute('DROP DATABASE %s' % new_db)

    def test_database_name_longer_than_30_characters(self):
        db_name, result = self._replace_in_new_database('test_replace_database_name_longer_than_30')
        self.assertGreater(len(db_name), 30)
        self.assertEqual(result, 'some data')

    def test_collation_name_longer_than_30_characters(self):
        collation = 'Japanese_Bushu_Kakusu_100_CI_AS_KS_WS'
        self.assertGreater(len(collation), 30)
        db_name, result = self._replace_in_new_database('test_replace_coll', collation)
        # A short database name, so only the collation name is over the limit.
        self.assertLessEqual(len(db_name), 30)
        self.assertEqual(result, 'some data')
