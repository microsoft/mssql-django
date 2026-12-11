# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

import uuid
from unittest import mock

from django.core.management.color import no_style
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from ..models import Author, Comment, Post


class SqlFlushAllowCascadeTests(TestCase):
    """Regression tests for #165: sql_flush ignored allow_cascade."""

    def _deleted_tables(self, **kwargs):
        statements = connection.ops.sql_flush(no_style(), [Author._meta.db_table], **kwargs)
        return {
            stmt[len('DELETE FROM '):-1]
            for stmt in statements
            if stmt.startswith('DELETE FROM ')
        }

    def test_allow_cascade_flushes_referencing_tables(self):
        deleted = self._deleted_tables(allow_cascade=True)
        # Post references Author; Comment references Post (transitively).
        for model in (Author, Post, Comment):
            self.assertIn(connection.ops.quote_name(model._meta.db_table), deleted)

    def test_without_allow_cascade_only_given_tables(self):
        deleted = self._deleted_tables(allow_cascade=False)
        self.assertEqual(deleted, {connection.ops.quote_name(Author._meta.db_table)})

    def test_allow_cascade_leaves_no_dangling_rows(self):
        author = Author.objects.create(name='a')
        post = Post.objects.create(title='p', author=author)
        Comment.objects.create(post=post, text='c')
        statements = connection.ops.sql_flush(
            no_style(), [Author._meta.db_table], allow_cascade=True
        )
        connection.ops.execute_sql_flush(statements)
        self.assertFalse(Author.objects.exists())
        self.assertFalse(Post.objects.exists())
        self.assertFalse(Comment.objects.exists())

    def test_allow_cascade_lists_each_table_once(self):
        tables = [Author._meta.db_table, Post._meta.db_table]
        statements = connection.ops.sql_flush(no_style(), tables, allow_cascade=True)
        deletes = [stmt for stmt in statements if stmt.startswith('DELETE FROM ')]
        self.assertEqual(len(deletes), len(set(deletes)))
        for model in (Author, Post, Comment):
            self.assertIn('DELETE FROM %s;' % connection.ops.quote_name(model._meta.db_table), deletes)

    def test_allow_cascade_adds_one_query(self):
        # sql_flush runs on every TransactionTestCase teardown: finding the
        # referencing tables must not cost one query per table.
        tables = [Author._meta.db_table, Post._meta.db_table, Comment._meta.db_table]
        with CaptureQueriesContext(connection) as without_cascade:
            connection.ops.sql_flush(no_style(), tables, allow_cascade=False)
        with CaptureQueriesContext(connection) as with_cascade:
            connection.ops.sql_flush(no_style(), tables, allow_cascade=True)
        self.assertEqual(len(with_cascade) - len(without_cascade), 1)

    def _execute(self, sql):
        with connection.cursor() as cursor:
            cursor.execute(sql)

    def test_allow_cascade_qualifies_table_in_other_schema(self):
        # A referencing table outside the default schema must not be mistaken
        # for the table of the same name in the default schema.
        schema = 'sql_flush_165'
        table = '[%s].%s' % (schema, connection.ops.quote_name(Comment._meta.db_table))
        self._execute('CREATE SCHEMA [%s]' % schema)
        self.addCleanup(self._execute, 'DROP SCHEMA [%s]' % schema)
        self._execute(
            'CREATE TABLE %s (id int PRIMARY KEY, author_id int NOT NULL REFERENCES %s (id))'
            % (table, connection.ops.quote_name(Author._meta.db_table))
        )
        self.addCleanup(self._execute, 'DROP TABLE %s' % table)
        self.assertIn(table, self._deleted_tables(allow_cascade=True))

    def test_allow_cascade_from_default_schema_qualified_table(self):
        # A table given as '[default schema].[table]' is the same table as its
        # unqualified name, so its referencing tables are flushed too.
        with connection.cursor() as cursor:
            cursor.execute('SELECT SCHEMA_NAME()')
            default_schema = cursor.fetchone()[0]
        table = '[%s].%s' % (default_schema, connection.ops.quote_name(Author._meta.db_table))
        statements = connection.ops.sql_flush(no_style(), [table], allow_cascade=True)
        for model in (Post, Comment):
            self.assertIn(
                'DELETE FROM %s;' % connection.ops.quote_name(model._meta.db_table), statements)

    def test_allow_cascade_reseeds_cascaded_unmanaged_identity_table(self):
        # A referencing table Django doesn't manage is not in sequence_list(),
        # but reset_sequences must reseed its identity when the flush cascades.
        table = connection.ops.quote_name('sql_flush_165_%s' % uuid.uuid4().hex[:8])
        self._execute(
            'CREATE TABLE %s (id int IDENTITY(1, 1) PRIMARY KEY, author_id int NOT NULL REFERENCES %s (id))'
            % (table, connection.ops.quote_name(Author._meta.db_table))
        )
        self.addCleanup(self._execute, 'DROP TABLE %s' % table)
        author = Author.objects.create(name='a')
        for _ in range(3):
            self._execute('INSERT INTO %s (author_id) VALUES (%d)' % (table, author.pk))
        statements = connection.ops.sql_flush(
            no_style(), [Author._meta.db_table], reset_sequences=True, allow_cascade=True
        )
        connection.ops.execute_sql_flush(statements)
        author = Author.objects.create(name='b')
        self._execute('INSERT INTO %s (author_id) VALUES (%d)' % (table, author.pk))
        with connection.cursor() as cursor:
            cursor.execute('SELECT id FROM %s' % table)
            self.assertEqual(cursor.fetchone()[0], 1)

    def _unmanaged_identity_child(self, name):
        table = connection.ops.quote_name(name)
        self._execute(
            'CREATE TABLE %s (id int IDENTITY(1, 1) PRIMARY KEY, author_id int NOT NULL REFERENCES %s (id))'
            % (table, connection.ops.quote_name(Author._meta.db_table))
        )
        self.addCleanup(self._execute, 'DROP TABLE %s' % table)
        return table

    def test_allow_cascade_reseeds_only_model_sequences_of_given_tables(self):
        # On a case-sensitive database a model table 'FOO' is not the cascaded
        # table 'foo'. Model sequences come from the given tables only, so a
        # model table that merely differs in case from a cascaded one is not
        # reseeded (its rows are not deleted either).
        child = 'sql_flush_165_%s' % uuid.uuid4().hex[:8]
        self._unmanaged_identity_child(child)
        sequences = connection.introspection.sequence_list() + [{'table': child.upper(), 'column': 'id'}]
        with mock.patch.object(connection.introspection, 'sequence_list', return_value=sequences):
            statements = connection.ops.sql_flush(
                no_style(), [Author._meta.db_table], reset_sequences=True, allow_cascade=True
            )
        reseeds = [stmt for stmt in statements if stmt.startswith('DBCC CHECKIDENT')]
        self.assertFalse([stmt for stmt in reseeds if child.upper() in stmt])
        self.assertTrue([stmt for stmt in reseeds if child in stmt])
        self.assertTrue([stmt for stmt in reseeds if Author._meta.db_table in stmt])

    def test_allow_cascade_reseeds_cascaded_table_with_apostrophe(self):
        # DBCC CHECKIDENT takes the table name as a string literal, so a
        # quote in the name must be doubled.
        table = self._unmanaged_identity_child("sql_flush_165_%s's" % uuid.uuid4().hex[:8])
        author = Author.objects.create(name='a')
        self._execute('INSERT INTO %s (author_id) VALUES (%d)' % (table, author.pk))
        statements = connection.ops.sql_flush(
            no_style(), [Author._meta.db_table], reset_sequences=True, allow_cascade=True
        )
        connection.ops.execute_sql_flush(statements)
        author = Author.objects.create(name='b')
        self._execute('INSERT INTO %s (author_id) VALUES (%d)' % (table, author.pk))
        with connection.cursor() as cursor:
            cursor.execute('SELECT id FROM %s' % table)
            self.assertEqual(cursor.fetchone()[0], 1)
