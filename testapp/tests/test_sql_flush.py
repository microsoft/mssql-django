# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

from django.core.management.color import no_style
from django.db import connection
from django.test import TestCase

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
