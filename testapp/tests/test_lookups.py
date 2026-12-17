# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

from django.db import connection
from django.test import TestCase
from ..models import Author, Pizza, Topping

class TestLookups(TestCase):
    def test_regex_lookup_disables_ignore_pattern_whitespace(self):
        # Issue #615: the REGEXP_LIKE CLR compiles patterns with
        # IgnorePatternWhitespace, so a literal space in the pattern was dropped.
        # The (?-x) inline option must precede the user's pattern.
        pattern = r'^Widget \d+$'
        for lookup, case_sensitive in (('regex', 1), ('iregex', 0)):
            with self.subTest(lookup=lookup):
                queryset = Author.objects.filter(**{'name__%s' % lookup: pattern})
                sql, params = queryset.query.get_compiler(connection=connection).as_sql()
                self.assertIn(
                    "dbo.REGEXP_LIKE([testapp_author].[name], N'(?-x)' + %%s, %d)=1" % case_sensitive,
                    sql,
                )
                self.assertEqual(params[-1], pattern)

    def test_large_number_of_params_UUID(self):
        iterations = 3000
        for _ in range(iterations):
            Pizza.objects.create()
            Topping.objects.create()
        prefetch_result = Pizza.objects.prefetch_related('toppings')

        self.assertEqual(len(prefetch_result), iterations)
