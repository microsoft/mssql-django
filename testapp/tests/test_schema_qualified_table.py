import uuid

from django.db import connection, models
from django.test import TransactionTestCase
from django.test.utils import isolate_apps


class TestDefaultConstraintOnSchemaQualifiedTable(TransactionTestCase):
    """
    Dropping a column default on a table in a non-default schema (issue #402).

    The default constraint is looked up by table name; a table named
    '[schema].[table]' was never found, so dropping the constraint failed
    with "'<column>' is not a constraint".
    """

    available_apps = []

    def setUp(self):
        suffix = uuid.uuid4().hex[:8]
        self.schema = "s402_%s" % suffix
        self.table = "t402_%s" % suffix
        with connection.cursor() as cursor:
            cursor.execute("CREATE SCHEMA [%s]" % self.schema)
        self.addCleanup(self.drop_schema)

    def drop_schema(self):
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS [%s].[%s]" % (self.schema, self.table))
            cursor.execute("DROP SCHEMA IF EXISTS [%s]" % self.schema)

    def default_constraints(self, column):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) FROM sys.default_constraints d "
                "JOIN sys.columns c ON d.parent_object_id = c.object_id "
                "AND d.parent_column_id = c.column_id "
                "WHERE d.parent_object_id = OBJECT_ID(%s) AND c.name = %s",
                ["[%s].[%s]" % (self.schema, self.table), column],
            )
            return cursor.fetchone()[0]

    @isolate_apps("testapp")
    def test_add_not_null_field_with_default(self):
        class Qualified(models.Model):
            name = models.CharField(max_length=10)

            class Meta:
                app_label = "testapp"
                db_table = "[%s].[%s]" % (self.schema, self.table)

        with connection.schema_editor() as editor:
            editor.create_model(Qualified)
        Qualified.objects.create(name="existing")

        field = models.IntegerField(default=7)
        field.set_attributes_from_name("added")
        with connection.schema_editor() as editor:
            editor.add_field(Qualified, field)

        with connection.cursor() as cursor:
            cursor.execute("SELECT added FROM [%s].[%s]" % (self.schema, self.table))
            self.assertEqual(cursor.fetchall(), [(7,)])
        # Django drops the default after back-filling existing rows.
        self.assertEqual(self.default_constraints("added"), 0)

    @isolate_apps("testapp")
    def test_drop_db_default(self):
        class Qualified(models.Model):
            name = models.CharField(max_length=10)
            num = models.IntegerField(db_default=5)

            class Meta:
                app_label = "testapp"
                db_table = "[%s].[%s]" % (self.schema, self.table)

        with connection.schema_editor() as editor:
            editor.create_model(Qualified)
        self.assertEqual(self.default_constraints("num"), 1)

        old_field = Qualified._meta.get_field("num")
        new_field = models.IntegerField()
        new_field.set_attributes_from_name("num")
        with connection.schema_editor() as editor:
            editor.alter_field(Qualified, old_field, new_field, strict=True)
        self.assertEqual(self.default_constraints("num"), 0)
