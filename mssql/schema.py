# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

import binascii
import copy
import datetime


from collections import defaultdict

from django.db.backends.base.schema import (
    BaseDatabaseSchemaEditor,
    _related_non_m2m_objects,
    logger,
)
from django.db.backends.ddl_references import (
    Columns,
    Expressions,
    IndexName,
    Statement as DjStatement,
    Table,
)
from django import VERSION as django_version
from django.core.exceptions import FieldDoesNotExist
from django.db.models import F, NOT_PROVIDED, Index, UniqueConstraint
from django.db.migrations.operations.fields import RenameField
from django.db.migrations.operations.models import CreateModel
from django.db.models.fields import AutoField, BigAutoField
from django.db.models.fields.related import ForeignKey
from django.db.models.sql import Query
from django.db.models.sql.where import AND
from django.db.transaction import TransactionManagementError
from django.utils.encoding import force_str
from django.db.migrations.state import ProjectState


def _clone_index_with_replacements(index, replacements):
    """Clone a structured Meta.indexes definition with renamed field references.

    Deep-copies the index and rewrites its known field-referencing
    attributes directly on the clone, rather than reconstructing through
    index.deconstruct()'s constructor arguments: a custom Index subclass's
    deconstruct() may omit fields/include/condition/positional expressions
    from the constructor arguments it considers unaffected, so
    unconditionally reinjecting them as kwargs raises TypeError - even for
    an index that doesn't reference the renamed field at all, since every
    index is cloned whenever a rename occurs. Attribute assignment has no
    such contract and leaves any other subclass-specific state - and the
    historical definition retained by a preserved project state - alone.
    """
    if not replacements:
        return index
    clone = copy.deepcopy(index)
    clone.fields = [
        ('-' if field_name.startswith('-') else '') + replacements.get(
            field_name.lstrip('-'), field_name.lstrip('-')
        )
        for field_name in index.fields
    ]
    # create_sql() reads fields_orders, not fields, for key columns/ordering.
    clone.fields_orders = [
        (field_name.lstrip('-'), 'DESC' if field_name.startswith('-') else '')
        for field_name in clone.fields
    ]
    if index.include:
        clone.include = tuple(
            replacements.get(field_name, field_name) for field_name in index.include
        )
    if index.condition:
        _replace_condition_field_names(clone.condition, replacements)
    if index.expressions:
        clone.expressions = tuple(
            _replace_expression_field_names(expression, replacements)
            for expression in clone.expressions
        )
    return clone


def _clone_constraint_with_replacements(constraint, replacements):
    """Clone a structured Meta.constraints UniqueConstraint with renamed
    field references.

    Mirrors _clone_index_with_replacements(): rewrites known
    field-referencing attributes on a deep-copied clone rather than
    reconstructing through constraint.deconstruct()'s constructor
    arguments, so a custom UniqueConstraint subclass whose deconstruct()
    omits fields/include/condition/positional expressions from its
    constructor arguments doesn't raise TypeError on every clone. Django
    does not update Meta.constraints references on
    ProjectState.rename_field() / RenameField.state_forwards(), so a
    renamed field left in a preserved UniqueConstraint raises FieldError
    when a later migration operation renders it.
    """
    if not replacements or not isinstance(constraint, UniqueConstraint):
        return constraint
    clone = copy.deepcopy(constraint)
    clone.fields = tuple(
        replacements.get(field_name, field_name)
        for field_name in constraint.fields
    )
    if constraint.include:
        clone.include = tuple(
            replacements.get(field_name, field_name)
            for field_name in constraint.include
        )
    if constraint.condition:
        _replace_condition_field_names(clone.condition, replacements)
    if constraint.expressions:
        clone.expressions = tuple(
            _replace_expression_field_names(expression, replacements)
            for expression in clone.expressions
        )
    return clone


def _split_field_lookup(name):
    """Split a lookup/transform path into its root field name and suffix."""
    return name.split('__', 1) if '__' in name else (name, '')


def _resolve_pk_alias(model, field_name):
    """Resolve the 'pk' query alias to the model's actual primary key field
    name.

    Django's Q()/F() lookups accept 'pk' as an alias for the primary key
    (e.g. `Q(pk__gt=0)` in an Index/UniqueConstraint condition), but
    `Options.get_field()` does not recognize it and raises
    FieldDoesNotExist. Any reference-name resolution derived from a
    condition must resolve this alias first.
    """
    return model._meta.pk.name if field_name == 'pk' else field_name


def _field_rename_replacements(field, old_name, new_name):
    """Build a Q()/F() condition replacement mapping for renaming a field
    from `old_name` to `new_name`, covering both its logical name and its
    physical attname (e.g. a ForeignKey's '<name>_id').

    Django's Q()/F() lookups accept either form (`Q(parent_id__isnull=...)`
    alongside `Q(parent__isnull=...)`), so a preserved index/constraint
    condition referencing a renamed ForeignKey by attname must be rewritten
    too, or it is left stale - still naming the pre-rename attname - once
    the field's own name changes, and later resolves to FieldDoesNotExist
    (or fails to be recognized as referencing the renamed field at all, so
    it is never dropped before the rename and SQL Server rejects the
    rename outright: "index '...' is dependent on column '...'").

    Only ForeignKey/OneToOneField override Field.get_attname() to append
    '_id' to the name; every other concrete field's attname equals its
    name. `field` need not be bound to a model - a ModelState's cloned
    Field instances have both .name and .attname unset until rendered into
    a real model - only its concrete class is inspected, so this never
    heuristically treats an unrelated field whose *name* happens to end in
    '_id' as a relation.
    """
    replacements = {old_name: new_name}
    if isinstance(field, ForeignKey):
        replacements[old_name + '_id'] = new_name + '_id'
    return replacements


def _replace_condition_field_names(condition, replacements):
    """Rewrite lookup roots and nested F() references in a copied Q tree.

    Only field references are replaced; literal condition values are retained.
    """
    for index, child in enumerate(condition.children):
        if hasattr(child, 'children'):
            _replace_condition_field_names(child, replacements)
        elif isinstance(child, tuple):
            field_name, lookup = _split_field_lookup(child[0])
            condition.children[index] = (
                replacements.get(field_name, field_name) + ('__' + lookup if lookup else ''),
                _replace_expression_field_names(child[1], replacements),
            )
        else:
            condition.children[index] = _replace_expression_field_names(
                child, replacements
            )


def _replace_expression_field_names(expression, replacements):
    """Rewrite F() references in a copied condition expression tree.

    Recurses into list/tuple RHS values (e.g. `a__in=(F('b'),)`) and strips
    a lookup/transform suffix before replacing only the root of an F() path
    (e.g. `F('a__year')` renaming `a`, not the literal string `'a__year'`).
    """
    if isinstance(expression, F):
        root, suffix = _split_field_lookup(expression.name)
        return F(replacements.get(root, root) + ('__' + suffix if suffix else ''))
    if isinstance(expression, (list, tuple)):
        return type(expression)(
            _replace_expression_field_names(item, replacements)
            for item in expression
        )
    if hasattr(expression, 'get_source_expressions'):
        expression.set_source_expressions([
            _replace_expression_field_names(source_expression, replacements)
            for source_expression in expression.get_source_expressions()
        ])
    return expression


def _replace_options_field_names(options, replacements):
    """Rewrite renamed field references in a Meta options mapping's
    structured indexes/constraints (shared by ModelState.options and a raw
    migration operation's .options dict)."""
    indexes = options.get('indexes')
    if indexes is not None:
        options['indexes'] = [
            _clone_index_with_replacements(index, replacements)
            for index in indexes
        ]
    constraints = options.get('constraints')
    if constraints is not None:
        options['constraints'] = [
            _clone_constraint_with_replacements(constraint, replacements)
            for constraint in constraints
        ]


def _replace_meta_index_field_names(model_state, replacements):
    """Replace renamed field references in structured Meta.indexes/
    .constraints state.

    ModelState.clone() shallow-copies options, so _replace_options_field_names()
    replaces each affected list rather than mutating it, to protect the
    preserved state used by a migration operation.
    """
    _replace_options_field_names(model_state.options, replacements)


def _rename_field_with_meta_indexes(self, app_label, model_name, old_name, new_name):
    """Keep structured Meta.indexes state consistent with Django field renames.

    Django's rename_field() updates fields but not ModelState.options['indexes'].
    RenameField.database_forwards() is too late to make reconstructed state
    durable, and mssql imports this module while initializing its backend before
    MigrationExecutor builds state.
    """
    model_state = self.models[(app_label, model_name)]
    if old_name in model_state.fields:
        field = model_state.fields[old_name]
        _replace_meta_index_field_names(
            model_state, _field_rename_replacements(field, old_name, new_name)
        )
    return ProjectState._mssql_original_rename_field(
        self, app_label, model_name, old_name, new_name
    )


def _rename_field_state_forwards_with_meta_indexes(self, app_label, state):
    """Keep Django 3.2 Meta.indexes state consistent with field renames."""
    model_state = state.models[(app_label, self.model_name_lower)]
    if self.old_name in model_state.fields:
        field = model_state.fields[self.old_name]
        _replace_meta_index_field_names(
            model_state,
            _field_rename_replacements(field, self.old_name, self.new_name),
        )
    return RenameField._mssql_original_state_forwards(self, app_label, state)


# The private sentinels prevent a module reload from stacking wrappers.
if django_version >= (4, 0) and not hasattr(ProjectState, '_mssql_original_rename_field'):
    ProjectState._mssql_original_rename_field = ProjectState.rename_field
    ProjectState.rename_field = _rename_field_with_meta_indexes

if (3, 2) <= django_version < (4, 0) and not hasattr(
    RenameField, '_mssql_original_state_forwards'
):
    RenameField._mssql_original_state_forwards = RenameField.state_forwards
    RenameField.state_forwards = _rename_field_state_forwards_with_meta_indexes


def _create_model_reduce_with_meta_indexes(self, operation, app_label):
    """Keep structured Meta.indexes/.constraints consistent when the
    migration optimizer folds a RenameField into this CreateModel.

    CreateModel.reduce() rewrites only unique_together/index_together when
    absorbing a RenameField (see Django's migrations/operations/models.py);
    an optimizer pass that performs this fold (e.g. squashmigrations, or
    autodetector-side optimization within one makemigrations run) leaves a
    structured Index/UniqueConstraint predicate referencing the pre-rename
    field name.
    """
    result = CreateModel._mssql_original_reduce(self, operation, app_label)
    if (
        isinstance(operation, RenameField)
        and self.name_lower == operation.model_name_lower
        and isinstance(result, list)
        and len(result) == 1
        and isinstance(result[0], CreateModel)
    ):
        field = dict(result[0].fields).get(operation.new_name)
        _replace_options_field_names(
            result[0].options,
            _field_rename_replacements(field, operation.old_name, operation.new_name),
        )
    return result


if not hasattr(CreateModel, '_mssql_original_reduce'):
    CreateModel._mssql_original_reduce = CreateModel.reduce
    CreateModel.reduce = _create_model_reduce_with_meta_indexes


# Import CompositePrimaryKey only if Django version is 5.2 or higher
if django_version >= (5, 2):
    from django.db.models.fields.composite import CompositePrimaryKey


class Statement(DjStatement):
    def __hash__(self):
        return hash((self.template, str(self.parts['name'])))

    def __eq__(self, other):
        return self.template == other.template and str(self.parts['name']) == str(other.parts['name'])


class ExplicitIndexName(Table):
    """Reference an explicitly named index in deferred schema SQL.

    Renders its fixed name and keeps Table's references_index() and table
    renames, but is not an IndexName, so it is never mistaken for a generated
    index name on the same table and columns.
    """

    def __init__(self, table, name, quote_name):
        super().__init__(table, quote_name)
        self.name = name

    def __str__(self):
        return self.quote_name(self.name)


class NullableColumns(Columns):
    """Reference nullable unique-index columns in deferred schema SQL."""

    def __str__(self):
        return ' WHERE ' + ' AND '.join(
            '%s IS NOT NULL' % self.quote_name(column) for column in self.columns
        )

class IndexCondition(Expressions):
    """Reference any filtered-index predicate in deferred schema SQL."""

    def __init__(self, model, condition, schema_editor):
        query = Query(model=model, alias_cols=False)
        where = query.build_where(condition)
        compiler = query.get_compiler(connection=schema_editor.connection)
        super().__init__(
            model._meta.db_table, where, compiler, schema_editor.quote_value
        )

    def __str__(self):
        return ' WHERE ' + super().__str__()




class DatabaseSchemaEditor(BaseDatabaseSchemaEditor):

    _sql_check_constraint = " CONSTRAINT %(name)s CHECK (%(check)s)"
    _sql_select_default_constraint_name = "SELECT" \
                                          " d.name " \
                                          "FROM sys.default_constraints d " \
                                          "INNER JOIN sys.tables t ON" \
                                          " d.parent_object_id = t.object_id " \
                                          "INNER JOIN sys.columns c ON" \
                                          " d.parent_object_id = c.object_id AND" \
                                          " d.parent_column_id = c.column_id " \
                                          "INNER JOIN sys.schemas s ON" \
                                          " t.schema_id = s.schema_id " \
                                          "WHERE" \
                                          " t.name = %(table)s AND" \
                                          " c.name = %(column)s"
    sql_alter_column_default = "ADD DEFAULT %(default)s FOR %(column)s"
    sql_alter_column_no_default = "DROP CONSTRAINT %(column)s"
    sql_alter_column_not_null = "ALTER COLUMN %(column)s %(type)s NOT NULL"
    sql_alter_column_null = "ALTER COLUMN %(column)s %(type)s NULL"
    sql_alter_column_type = "ALTER COLUMN %(column)s %(type)s"
    sql_create_column = "ALTER TABLE %(table)s ADD %(column)s %(definition)s"
    sql_delete_column = "ALTER TABLE %(table)s DROP COLUMN %(column)s"
    sql_delete_default = "ALTER TABLE %(table)s DROP CONSTRAINT %(name)s"
    sql_delete_index = "DROP INDEX %(name)s ON %(table)s"
    sql_delete_table = """
        DECLARE @sql_foreign_constraint_name nvarchar(128)
        DECLARE @sql_drop_constraint nvarchar(300)
        WHILE EXISTS(SELECT 1
            FROM sys.foreign_keys
            WHERE referenced_object_id = object_id('%(table)s'))
        BEGIN
            SELECT TOP 1 @sql_foreign_constraint_name = name
            FROM sys.foreign_keys
            WHERE referenced_object_id = object_id('%(table)s')
            SELECT
            @sql_drop_constraint = 'ALTER TABLE [' + OBJECT_NAME(parent_object_id) + '] ' +
            'DROP CONSTRAINT [' + @sql_foreign_constraint_name + '] '
            FROM sys.foreign_keys
            WHERE referenced_object_id = object_id('%(table)s') and name = @sql_foreign_constraint_name
            exec sp_executesql @sql_drop_constraint
        END
        DROP TABLE %(table)s
"""
    sql_rename_column = "EXEC sp_rename '%(table)s.%(old_column)s', %(new_column)s, 'COLUMN'"
    sql_rename_table = "EXEC sp_rename %(old_table)s, %(new_table)s"
    sql_create_unique_null = "CREATE UNIQUE INDEX %(name)s ON %(table)s(%(columns)s) " \
                             "WHERE %(columns)s IS NOT NULL"
    sql_alter_table_comment= """
        IF NOT EXISTS (SELECT NULL FROM sys.extended_properties ep
            WHERE ep.major_id = OBJECT_ID('%(table)s')
            AND ep.name = 'MS_Description'
            AND ep.minor_id = 0)
                        EXECUTE sp_addextendedproperty
                        @name = 'MS_Description', @value = %(comment)s,
                        @level0type = 'SCHEMA', @level0name = 'dbo',
                        @level1type = 'TABLE', @level1name = %(table)s
            ELSE
                        EXECUTE sp_updateextendedproperty
                        @name = 'MS_Description', @value = %(comment)s,
                        @level0type = 'SCHEMA', @level0name = 'dbo',
                        @level1type = 'TABLE', @level1name = %(table)s
    """
    sql_alter_column_comment= """
        IF NOT EXISTS (SELECT NULL FROM sys.extended_properties ep
            WHERE ep.major_id = OBJECT_ID('%(table)s')
            AND ep.name = 'MS_Description'
            AND ep.minor_id = (SELECT column_id FROM sys.columns
                            WHERE name = '%(column)s'
                            AND object_id = OBJECT_ID('%(table)s')))
                EXECUTE sp_addextendedproperty
                @name = 'MS_Description', @value = %(comment)s,
                @level0type = 'SCHEMA', @level0name = 'dbo',
                @level1type = 'TABLE', @level1name = %(table)s,
                @level2type = 'COLUMN', @level2name = %(column)s
            ELSE
                EXECUTE sp_updateextendedproperty
                @name = 'MS_Description', @value = %(comment)s,
                @level0type = 'SCHEMA', @level0name = 'dbo',
                @level1type = 'TABLE', @level1name = %(table)s,
                @level2type = 'COLUMN', @level2name = %(column)s
    """
    _deferred_unique_indexes = defaultdict(list)

    def _alter_column_default_sql(self, model, old_field, new_field, drop=False):
        """
        Hook to specialize column default alteration.

        Return a (sql, params) fragment to add or drop (depending on the drop
        argument) a default to new_field's column.
        """
        new_default = self.effective_default(new_field)
        default = '%s'
        params = [new_default]
        column = self.quote_name(new_field.column)

        if drop:
            params = []
            # SQL Server requires the name of the default constraint
            result = self.execute(
                self._sql_select_default_constraint_name % {
                    "table": self.quote_value(model._meta.db_table),
                    "column": self.quote_value(new_field.column),
                },
                has_result=True
            )
            if result:
                for row in result:
                    column = self.quote_name(next(iter(row)))
        elif self.connection.features.requires_literal_defaults:
            # Some databases (Oracle) can't take defaults as a parameter
            # If this is the case, the SchemaEditor for that database should
            # implement prepare_default().
            default = self.prepare_default(new_default)
            params = []

        new_db_params = new_field.db_parameters(connection=self.connection)
        sql = self.sql_alter_column_no_default if drop else self.sql_alter_column_default
        return (
            sql % {
                'column': column,
                'type': new_db_params['type'],
                'default': default,
            },
            params,
        )

    def _alter_column_database_default_sql(
        self, model, old_field, new_field, drop=False
    ):
        """
        Hook to specialize column database default alteration.

        Return a (sql, params) fragment to add or drop (depending on the drop
        argument) a default to new_field's column.
        """
        column = self.quote_name(new_field.column)

        if drop:
            # SQL Server requires the name of the default constraint
            result = self.execute(
                self._sql_select_default_constraint_name % {
                    "table": self.quote_value(model._meta.db_table),
                    "column": self.quote_value(new_field.column),
                },
                has_result=True
            )
            if result:
                for row in result:
                    column = self.quote_name(next(iter(row)))

            sql = self.sql_alter_column_no_default
            default_sql = ""
            params = []
        else:
            sql = self.sql_alter_column_default
            default_sql, params = self.db_default_sql(new_field)

        new_db_params = new_field.db_parameters(connection=self.connection)
        return (
            sql
            % {
                "column": column,
                "type": new_db_params["type"],
                "default": default_sql,
            },
            params,
        )

    def _alter_column_comment_sql(self, model, new_field, new_type, new_db_comment):
        return (
            self.sql_alter_column_comment
            % {
                "table": self.quote_name(model._meta.db_table),
                "column": new_field.column,
                "comment": self._comment_sql(new_db_comment),
            },
            [],
        )

    def _alter_column_null_sql(self, model, old_field, new_field):
        """
        Hook to specialize column null alteration.

        Return a (sql, params) fragment to set a column to null or non-null
        as required by new_field, or None if no changes are required.
        """
        if (self.connection.features.interprets_empty_strings_as_nulls and
                new_field.get_internal_type() in ("CharField", "TextField")):
            # The field is nullable in the database anyway, leave it alone.
            return
        else:
            new_db_params = new_field.db_parameters(connection=self.connection)
            sql = self.sql_alter_column_null if new_field.null else self.sql_alter_column_not_null
            return (
                sql % {
                    'column': self.quote_name(new_field.column),
                    'type': new_db_params['type'],
                },
                [],
            )

    if django_version >= (4, 2):
        def _alter_column_type_sql(self, model, old_field, new_field, new_type, old_collation, new_collation):
            new_type = self._set_field_new_type_null_status(old_field, new_type)
            return super()._alter_column_type_sql(model, old_field, new_field, new_type, old_collation, new_collation)
    else:
        def _alter_column_type_sql(self, model, old_field, new_field, new_type):
            new_type = self._set_field_new_type_null_status(old_field, new_type)
            return super()._alter_column_type_sql(model, old_field, new_field, new_type)

    def alter_unique_together(self, model, old_unique_together, new_unique_together):
        """
        Deal with a model changing its unique_together. The input
        unique_togethers must be doubly-nested, not the single-nested
        ["foo", "bar"] format.
        """
        olds = {tuple(fields) for fields in old_unique_together}
        news = {tuple(fields) for fields in new_unique_together}
        # Deleted uniques
        for fields in olds.difference(news):
            meta_constraint_names = {constraint.name for constraint in model._meta.constraints}
            meta_index_names = {constraint.name for constraint in model._meta.indexes}
            columns = [model._meta.get_field(field).column for field in fields]
            self._delete_unique_constraint_for_columns(
                model, columns, exclude=meta_constraint_names | meta_index_names, strict=True)

        # Created uniques
        if django_version >= (4, 0):
            for field_names in news.difference(olds):
                fields = [model._meta.get_field(field) for field in field_names]
                columns = [model._meta.get_field(field).column for field in field_names]
                condition = ' AND '.join(["[%s] IS NOT NULL" % col for col in columns])
                sql = self._create_unique_sql(model, fields, condition=condition)
                self.execute(sql)
        else:
            for fields in news.difference(olds):
                columns = [model._meta.get_field(field).column for field in fields]
                condition = ' AND '.join(["[%s] IS NOT NULL" % col for col in columns])
                sql = self._create_unique_sql(model, columns, condition=condition)
                self.execute(sql)

    def _create_deferred_meta_index_sql(self, model, index):
        uses_default_create_sql = index.__class__.create_sql is Index.create_sql
        if index.condition is None or not uses_default_create_sql:
            return index.create_sql(model, self)
        condition = index.condition
        index = index.clone()
        index.condition = None
        statement = index.create_sql(model, self)
        if statement is not None:
            statement.parts['condition'] = IndexCondition(model, condition, self)
        return statement

    def _model_indexes_sql(self, model):
        """
        Return a list of all index SQL statements (field indexes,
        Meta.indexes) for the specified model.
        """
        if not model._meta.managed or model._meta.proxy or model._meta.swapped:
            return []
        output = []
        for field in model._meta.local_fields:
            output.extend(self._field_indexes_sql(model, field))
         # meta.index_together is removed in Django 5.1, so add a version check to handle compatibility
        if django_version < (5, 1):
            # Iterate over each set of field names defined in index_together
            for field_names in model._meta.index_together:
               # Get the actual field objects for each field name
               fields = [model._meta.get_field(field) for field in field_names]
               # Generate the SQL statement to create the index for these fields
               sql=self._create_index_sql(model, fields, suffix="_idx")
               # If SQL was generated (not None), add it to the output list
               if sql:
                 output.append(sql)

        if django_version >= (4, 0):
            for field_names in model._meta.unique_together:
                fields = [model._meta.get_field(field) for field in field_names]
                columns = [model._meta.get_field(field).column for field in field_names]
                condition = ' AND '.join(["[%s] IS NOT NULL" % col for col in columns])
                sql = self._create_unique_sql(model, fields, condition=condition)
                output.append(sql)
        else:
            for field_names in model._meta.unique_together:
                columns = [model._meta.get_field(field).column for field in field_names]
                condition = ' AND '.join(["[%s] IS NOT NULL" % col for col in columns])
                sql = self._create_unique_sql(model, columns, condition=condition)
                output.append(sql)
        for index in model._meta.indexes:
            if django_version >= (3, 2) and (
                not index.contains_expressions or
                self.connection.features.supports_expression_indexes
            ):
                sql = self._create_deferred_meta_index_sql(model, index)
                if sql:
                    output.append(sql)
            else:
                sql = self._create_deferred_meta_index_sql(model, index)
                if sql:
                    output.append(sql)
        return output

    def _db_table_constraint_names(self, db_table, column_names=None, column_match_any=False,
                                   unique=None, primary_key=None, index=None, foreign_key=None,
                                   check=None, type_=None, exclude=None, unique_constraint=None):
        """
        Return all constraint names matching the columns and conditions.
        Modified from base `_constraint_names` but with the following new arguments:
         - `unique_constraint` which explicitly finds unique implemented by CONSTRAINT not by an INDEX
         - `column_match_any`:
                False: (default) only return constraints covering exactly `column_names`
                True : return any constraints which include at least 1 of `column_names`
        """
        if column_names is not None:
            column_names = [
                self.connection.introspection.identifier_converter(name)
                for name in column_names
            ]
        with self.connection.cursor() as cursor:
            constraints = self.connection.introspection.get_constraints(cursor, db_table)
        result = []
        for name, infodict in constraints.items():
            if column_names is None or column_names == infodict['columns'] or (
                column_match_any and any(col in infodict['columns'] for col in column_names)
            ):
                if unique is not None and infodict['unique'] != unique:
                    continue
                if unique_constraint is not None and infodict['unique_constraint'] != unique_constraint:
                    continue
                if primary_key is not None and infodict['primary_key'] != primary_key:
                    continue
                if index is not None and infodict['index'] != index:
                    continue
                if check is not None and infodict['check'] != check:
                    continue
                if foreign_key is not None and not infodict['foreign_key']:
                    continue
                if type_ is not None and infodict['type'] != type_:
                    continue
                if not exclude or name not in exclude:
                    result.append(name)
        return result

    def _db_table_delete_constraint_sql(self, template, db_table, name):
        return Statement(
            template,
            table=Table(db_table, self.quote_name),
            name=self.quote_name(name),
            include=''
        )

    def _delete_deferred_unique_indexes_for_field(self, field):
        deferred_statements = self._deferred_unique_indexes.get(str(field), [])
        for stmt in deferred_statements:
            if stmt in self.deferred_sql:
                self.deferred_sql.remove(stmt)

    def _evict_deferred_unique_for_name(self, statement):
        """Drop pending unique statements that would take an already-created name.

        In a combined CreateModel + AlterField the unique_together CREATE UNIQUE
        INDEX is queued before the table exists, so the drop pass cannot see it.
        Once the restoration has created an unfiltered constraint under that name,
        the queued statement must not run at editor exit.

        Both table and name have to match: SQL Server index names are table-scoped,
        so a statement queued for another table can legitimately carry the same
        name (an explicit Meta.constraints name, or a generated one), and removing
        it would leave that table without its unique enforcement.
        """
        target_table = str(statement.parts['table'])
        target_name = str(statement.parts['name'])

        def _is_target(pending):
            if not hasattr(pending, 'parts'):
                return False
            if 'name' not in pending.parts or 'table' not in pending.parts:
                return False
            return str(pending.parts['table']) == target_table and str(pending.parts['name']) == target_name

        # Filter rather than remove(): Statement.__eq__ compares only template and
        # name, so list.remove() would drop whichever equal statement comes first,
        # regardless of which table it belongs to.
        self.deferred_sql[:] = [
            pending for pending in self.deferred_sql if not _is_target(pending)
        ]

    def _add_deferred_unique_index_for_field(self, field, statement):
        self._deferred_unique_indexes[str(field)].append(statement)

    def _column_generated_sql(self, field):
        """Return the SQL to use in a GENERATED ALWAYS clause."""
        expression_sql, params = field.generated_sql(self.connection)
        persistency_sql = "PERSISTED" if field.db_persist else ""
        if self.connection.features.requires_literal_defaults:
            expression_sql = expression_sql % tuple(self.quote_value(p) for p in params)
            params = ()
        return f"GENERATED ALWAYS AS ({expression_sql}) {persistency_sql}", params

    def _field_needs_unique_null_index(self, field):
        """A nullable unique field is enforced by a filtered unique INDEX
        (sql_create_unique_null), not a UNIQUE CONSTRAINT."""
        return (
            self.connection.features.supports_nullable_unique_constraints and
            not field.many_to_many and field.null and field.unique
        )

    def _statement_already_queued(self, statement, post_actions):
        """Whether an equivalent CREATE of `statement` (same template, table,
        columns, predicate and INCLUDE list) is already queued in
        self.deferred_sql or post_actions/other_actions.

        Deliberately avoids str()-comparing whole not-yet-executed Statements:
        a Statement's IndexName part memoizes its generated name on first
        __str__ and never recomputes it. If some other str() call (e.g. this
        same check, run earlier for a different field) froze that name before
        a later RenameField updated the Statement's column reference in place,
        string comparison would see a stale name and wrongly conclude the
        pending statement is unrelated - creating a duplicate index here that
        collides with the stale one once self.deferred_sql is flushed.
        The Statement's Columns part holds the live (possibly renamed) table
        and column list; only the name-free predicate and INCLUDE parts are
        rendered, so a queued conditional index on the same columns is not
        mistaken for an unconditional one. Names are compared by identity
        (a generated IndexName's live table, columns and suffix, or an explicit
        name's text) so an identically defined but differently named
        constraint does not stand in for this index either.
        """
        target = statement.parts['columns']

        def rendered(sql, part):
            return str(sql.parts.get(part) or '')

        def name_identity(sql):
            name = sql.parts.get('name')
            if isinstance(name, IndexName):
                return (name.table, list(name.columns), name.suffix)
            return str(name)

        def equivalent(sql):
            if not isinstance(sql, DjStatement) or sql.template != statement.template:
                return False
            columns = sql.parts.get('columns')
            return (
                getattr(columns, 'columns', None) == target.columns
                and columns.references_table(target.table)
                and name_identity(sql) == name_identity(statement)
                and rendered(sql, 'condition') == rendered(statement, 'condition')
                and rendered(sql, 'include') == rendered(statement, 'include')
            )

        return (
            any(equivalent(sql) for sql in self.deferred_sql)
            or any(equivalent(action[0]) for action in post_actions)
        )

    def _alter_field(self, model, old_field, new_field, old_type, new_type,
                     old_db_params, new_db_params, strict=False):
        """Actually perform a "physical" (non-ManyToMany) field update."""

        # ============================================================================
        # SQL Server Index/Constraint Management During Column Alterations
        # ============================================================================
        #
        # OVERVIEW:
        # SQL Server requires explicit DROP and RESTORE of indexes/constraints when
        # altering column types or nullability. This method handles alterations in
        # four phases:
        #
        # 1. Constraint and special case handling
        # 2. Column alter preparation
        # 3. Column alteration
        # 4. Column alteration cleanup
        #
        #
        # KNOWN BUGS/LIMITATIONS:
        #
        #   (none currently tracked for this method)
        #
        # ============================================================================
        # 1. Constraint and special case handling
        # ============================================================================

        # the backend doesn't support altering a column to/from AutoField as
        # SQL Server cannot alter columns to add and remove IDENTITY properties
        old_is_auto = False
        new_is_auto = False
        for t in (AutoField, BigAutoField):
            if isinstance(old_field, t):
                old_is_auto = True
            if isinstance(new_field, t):
                new_is_auto = True
        if (old_is_auto and not new_is_auto) or (not old_is_auto and new_is_auto):
            raise NotImplementedError("the backend doesn't support altering from %s to %s." %
                (old_field.get_internal_type(), new_field.get_internal_type()))
        meta_model = getattr(new_field, 'model', model)


        meta_index_replacements = self._get_meta_index_replacements(model)
        # Names actually dropped by _delete_indexes() below, as opposed to an
        # index merely not yet created (e.g. still queued in deferred_sql
        # from a CreateModel(options={'indexes': [...]}) in the same
        # migration) - _restore_missing_meta_indexes() and
        # _restore_dropped_meta_constraints() must only recreate the
        # former, or they race the still-pending deferred CREATE INDEX and
        # collide with it once the schema editor context exits.
        dropped_index_names = set()

        # Drop any FK constraints, we'll remake them later
        fks_dropped = set()
        if (
            old_field.remote_field
            and old_field.db_constraint
            and (django_version < (4,2)
                or
                (django_version >= (4, 2)
                and self._field_should_be_altered(
                    old_field,
                    new_field,
                    ignore={"db_comment"})
                )
            )
        ):
            # Drop index, SQL Server requires explicit deletion
            if (
                not hasattr(new_field, "db_constraint")
                or not new_field.db_constraint
            ):
                if(django_version < (4, 2)
                   or (
                       not isinstance(new_field, ForeignKey)
                       or type(new_field.db_comment) == type(None)
                       or "fk_on_delete_keep_index" not in new_field.db_comment
                       )
                   ):
                    index_names = self._constraint_names(model, [old_field.column], index=True)
                    for index_name in index_names:
                        self.execute(self._delete_constraint_sql(self.sql_delete_index, model, index_name))

            fk_names = self._constraint_names(model, [old_field.column], foreign_key=True)
            if strict and len(fk_names) != 1:
                raise ValueError("Found wrong number (%s) of foreign key constraints for %s.%s" % (
                    len(fk_names),
                    model._meta.db_table,
                    old_field.column,
                ))
            for fk_name in fk_names:
                fks_dropped.add((old_field.column,))
                self.execute(self._delete_constraint_sql(self.sql_delete_fk, model, fk_name))
        # Has unique been removed?
        if old_field.unique and (not new_field.unique or self._field_became_primary_key(old_field, new_field)):
            self._delete_unique_constraint_for_columns(model, [old_field.column], strict=strict)
        # Drop incoming FK constraints if the field is a primary key or unique,
        # which might be a to_field target, and things are going to change.
        drop_foreign_keys = (
            (
                (old_field.primary_key and new_field.primary_key) or
                (old_field.unique and new_field.unique)
            ) and old_type != new_type
        )
        related_fk_statements = []
        if drop_foreign_keys:
            # '_meta.related_field' also contains M2M reverse fields, these
            # will be filtered out
            for _old_rel, new_rel in _related_non_m2m_objects(old_field, new_field):
                rel_fk_names = self._constraint_names(
                    new_rel.related_model, [new_rel.field.column], foreign_key=True
                )
                for fk_name in rel_fk_names:
                    if new_rel.field.db_constraint:
                        statement = self._create_fk_sql(new_rel.related_model, new_rel.field, "_fk")
                        statement.parts['name'] = self.quote_name(fk_name)
                        related_fk_statements.append(statement)
                    self.execute(self._delete_constraint_sql(self.sql_delete_fk, new_rel.related_model, fk_name))

        # If working with an AutoField or BigAutoField drop all indexes on the related table
        # This is needed when doing ALTER column statements on IDENTITY fields
        # https://stackoverflow.com/questions/33429775/sql-server-alter-table-alter-column-giving-set-option-error
        for t in (AutoField, BigAutoField):
            if isinstance(old_field, t) or isinstance(new_field, t):
                index_names = self._constraint_names(model, index=True)
                dropped_index_names.update(index_names)
                for index_name in index_names:
                    self.execute(
                        self._delete_constraint_sql(self.sql_delete_index, model, index_name)
                    )
                break
        # Removed an index? (no strict check, as multiple indexes are possible)
        # Remove indexes if db_index switched to False or a unique constraint
        # will now be used in lieu of an index. The following lines from the
        # truth table show all True cases; the rest are False:
        #
        # old_field.db_index | old_field.unique | new_field.db_index | new_field.unique
        # ------------------------------------------------------------------------------
        # True               | False            | False              | False
        # True               | False            | False              | True
        # True               | False            | True               | True
        if (old_field.db_index and not old_field.unique and (not new_field.db_index or new_field.unique)) or (
                # Drop indexes on nvarchar columns that are changing to a different type
                # SQL Server requires explicit deletion
                (old_field.db_index or old_field.unique) and (
                    (old_type.startswith('nvarchar') and not new_type.startswith('nvarchar'))
                )):
            # Find the index for this field
            meta_index_names = {index.name for index in model._meta.indexes}
            # Retrieve only BTREE indexes since this is what's created with
            # db_index=True.
            index_names = self._constraint_names(model, [old_field.column], index=True, type_=Index.suffix)
            for index_name in index_names:
                if index_name not in meta_index_names:
                    # The only way to check if an index was created with
                    # db_index=True or with Index(['field'], name='foo')
                    # is to look at its name (refs #28053).
                    self.execute(self._delete_constraint_sql(self.sql_delete_index, model, index_name))
        # Change check constraints?
        if (old_db_params['check'] != new_db_params['check'] and old_db_params['check']) or (
            # SQL Server requires explicit deletion befor altering column type with the same constraint
            old_db_params['check'] == new_db_params['check'] and old_db_params['check'] and
            old_db_params['type'] != new_db_params['type']
        ):
            constraint_names = self._constraint_names(model, [old_field.column], check=True)
            if strict and len(constraint_names) != 1:
                raise ValueError("Found wrong number (%s) of check constraints for %s.%s" % (
                    len(constraint_names),
                    model._meta.db_table,
                    old_field.column,
                ))
            for constraint_name in constraint_names:
                self.execute(self._delete_constraint_sql(self.sql_delete_check, model, constraint_name))
        # Have they renamed the column?
        if old_field.column != new_field.column:
            sql_restore_index = ''
            # Identify Meta.constraints (UniqueConstraint) referencing the
            # renamed field before the generic unique-index drop below runs,
            # so the structured restoration further down - which alone knows
            # about INCLUDE columns and preserves them via
            # _clone_constraint_with_replacements() - has exclusive
            # responsibility for dropping and recreating them. Left to the
            # generic path (which rebuilds from an unfiltered
            # sys.index_columns listing that doesn't distinguish key from
            # INCLUDE columns), a covering constraint's INCLUDE column would
            # be silently promoted into the unique key.
            meta_constraint_names_to_protect = set()
            for constraint in model._meta.constraints:
                if not isinstance(constraint, UniqueConstraint):
                    continue
                condition_field_names = {
                    _resolve_pk_alias(model, name)
                    for name in self._get_condition_field_names(constraint.condition)
                }
                if (
                    old_field.name in list(constraint.fields) + list(constraint.include)
                    or old_field.name in condition_field_names
                    or old_field.attname in condition_field_names
                ):
                    meta_constraint_names_to_protect.add(constraint.name)
            # Drop any unique indexes which include the column to be renamed
            index_names = self._db_table_constraint_names(
                db_table=model._meta.db_table, column_names=[old_field.column], column_match_any=True,
                index=True, unique=True, exclude=meta_constraint_names_to_protect,
            )
            for index_name in index_names:
                # Before dropping figure out how to recreate it afterwards
                with self.connection.cursor() as cursor:
                    cursor.execute(f"""
                    SELECT COL_NAME(ic.object_id,ic.column_id) AS column_name,
                           filter_definition
                    FROM sys.indexes AS i
                    INNER JOIN sys.index_columns AS ic
                        ON i.object_id = ic.object_id AND i.index_id = ic.index_id
                    WHERE i.object_id = OBJECT_ID('{model._meta.db_table}')
                    and i.name = '{index_name}'
                    """)
                    result = cursor.fetchall()
                    columns_to_recreate_index = ', '.join(['%s' % self.quote_name(column[0]) for column in result])
                    filter_definition = result[0][1]
                sql_restore_index += 'CREATE UNIQUE INDEX %s ON %s (%s) WHERE %s;' % (
                    index_name, model._meta.db_table, columns_to_recreate_index, filter_definition)
                self.execute(self._db_table_delete_constraint_sql(
                    self.sql_delete_index, model._meta.db_table, index_name))

            meta_indexes_to_restore = []
            existing_index_names = set(
                self._db_table_constraint_names(model._meta.db_table, index=True)
            )
            for index in model._meta.indexes:
                if index.name not in existing_index_names:
                    continue
                base_replacements = meta_index_replacements.get(index.name, {})
                condition_field_names = {
                    _resolve_pk_alias(model, name)
                    for name in self._get_condition_field_names(index.condition)
                }
                if (
                    old_field.name not in condition_field_names
                    and old_field.attname not in condition_field_names
                ):
                    continue
                replacements = {
                    **base_replacements,
                    **_field_rename_replacements(old_field, old_field.name, new_field.name),
                }
                restored_index = _clone_index_with_replacements(index, replacements)
                statement = restored_index.create_sql(meta_model, self)
                if statement:
                    meta_indexes_to_restore.append(statement)
                    self.execute(
                        self._delete_constraint_sql(
                            self.sql_delete_index, model, index.name
                        )
                    )

            # A UniqueConstraint (Meta.constraints) whose fields/include/
            # condition reference the renamed field is protected from the
            # generic unique-index drop above (see
            # meta_constraint_names_to_protect), so it is still physically
            # present here; recreate it through create_sql() - which
            # preserves INCLUDE columns, unlike the generic path's raw
            # sys.index_columns-based rebuild - rather than leaving it for
            # the generic path to (incorrectly) handle.
            meta_constraints_to_restore = []
            for constraint in model._meta.constraints:
                if (
                    not isinstance(constraint, UniqueConstraint)
                    or constraint.name not in meta_constraint_names_to_protect
                    or constraint.name not in existing_index_names
                ):
                    continue
                restored_constraint = _clone_constraint_with_replacements(
                    constraint, _field_rename_replacements(old_field, old_field.name, new_field.name)
                )
                statement = restored_constraint.create_sql(meta_model, self)
                if statement:
                    meta_constraints_to_restore.append(statement)
                    self.execute(
                        self._delete_constraint_sql(
                            self.sql_delete_index, model, constraint.name
                        )
                    )
            self.execute(self._rename_field_sql(model._meta.db_table, old_field, new_field, new_type))
            # Restore index(es) now the column has been renamed
            if sql_restore_index:
                self.execute(sql_restore_index.replace(f'[{old_field.column}]', f'[{new_field.column}]'))
            for statement in meta_indexes_to_restore:
                self.execute(statement)
            for statement in meta_constraints_to_restore:
                self.execute(statement)
            # Rename all deferred references to the renamed column.
            for sql in self.deferred_sql:
                if isinstance(sql, DjStatement):
                    sql.rename_column_references(
                        model._meta.db_table, old_field.column, new_field.column
                    )

        # ===============================================================================
        # 2. Column alter preparation
        # ===============================================================================

        # Next, start accumulating actions to do
        actions = []
        null_actions = []
        post_actions = []

        # Column alter preparation: type change path
        # Triggers when: Column type changes (or db_comment changes in Django 4.2+)
        # Drops: Unique constraints + all indexes containing this field
        #
        # SQL Server requires indexes/constraints to be dropped before ALTER COLUMN
        # can change the column's data type. This path drops both unique constraints
        # and all indexes that include the altered field.

        if old_type != new_type or (django_version >= (4, 2) and
                self.connection.features.supports_comments
                and old_field.db_comment != new_field.db_comment
            ):
            if django_version >= (4, 2):
                fragment, other_actions = self._alter_column_type_sql(
                    model, old_field, new_field, new_type, old_collation=None, new_collation=None
                )
            else:
                fragment, other_actions =  self._alter_column_type_sql(model, old_field, new_field, new_type)
            actions.append(fragment)
            post_actions.extend(other_actions)
            # Drop unique constraint, SQL Server requires explicit deletion
            self._delete_unique_constraints(model, old_field, new_field, strict)
            # Drop indexes, SQL Server requires explicit deletion
            dropped_index_names.update(self._delete_indexes(
                meta_model, old_field, new_field,
                meta_index_replacements=meta_index_replacements,
            ))

        # db_default change?
        if django_version >= (5,0):
            if new_field.db_default is not NOT_PROVIDED:
                if (
                    old_field.db_default is NOT_PROVIDED
                    or new_field.db_default != old_field.db_default
                ):
                    actions.append(
                        self._alter_column_database_default_sql(model, old_field, new_field)
                    )
            elif old_field.db_default is not NOT_PROVIDED:
                actions.append(
                    self._alter_column_database_default_sql(
                        model, old_field, new_field, drop=True
                    )
                )
        # When changing a column NULL constraint to NOT NULL with a given
        # default value, we need to perform 4 steps:
        #  1. Add a default for new incoming writes
        #  2. Update existing NULL rows with new default
        #  3. Replace NULL constraint with NOT NULL
        #  4. Drop the default again.
        # Default change?
        old_default = self.effective_default(old_field)
        new_default = self.effective_default(new_field)
        needs_database_default = (
            old_field.null and
            not new_field.null and
            old_default != new_default and
            new_default is not None and
            not self.skip_default(new_field)
        )
        if django_version >= (5,0):
            needs_database_default = needs_database_default and new_field.db_default is NOT_PROVIDED
        if needs_database_default:
            actions.append(self._alter_column_default_sql(model, old_field, new_field))

        # Column alter preparation: nullability change path
        # Triggers when: Column nullability changes (NULL ↔ NOT NULL)
        # Drops: Unique constraints + all indexes containing this field
        #
        # SQL Server requires indexes/constraints to be dropped before ALTER COLUMN
        # can change the column's NULL/NOT NULL constraint.

        if old_field.null != new_field.null:
            fragment = self._alter_column_null_sql(model, old_field, new_field)
            if fragment:
                null_actions.append(fragment)
                # Drop unique constraint, SQL Server requires explicit deletion
                self._delete_unique_constraints(model, old_field, new_field, strict)
                # Drop indexes, SQL Server requires explicit deletion
                dropped_index_names.update(self._delete_indexes(
                    meta_model, old_field, new_field,
                    meta_index_replacements=meta_index_replacements,
                ))


        # ================================================================================
        # 3. Column alteration
        # ================================================================================

        # Only if we have a default and there is a change from NULL to NOT NULL
        four_way_default_alteration = (
            (new_field.has_default() or (django_version >= (5,0) and new_field.db_default is not NOT_PROVIDED)) and
            (old_field.null and not new_field.null)
        )
        if actions or null_actions:
            if not four_way_default_alteration:
                # If we don't have to do a 4-way default alteration we can
                # directly run a (NOT) NULL alteration
                actions = actions + null_actions
            # Combine actions together if we can (e.g. postgres)
            if self.connection.features.supports_combined_alters and actions:
                sql, params = tuple(zip(*actions))
                actions = [(", ".join(sql), sum(params, []))]
            # Apply those actions
            for sql, params in actions:
                self.execute(
                    self.sql_alter_column % {
                        "table": self.quote_name(model._meta.db_table),
                        "changes": sql,
                    },
                    params,
                )
            if four_way_default_alteration:
                if django_version >= (5,0) and new_field.db_default is not NOT_PROVIDED:
                    default_sql, params = self.db_default_sql(new_field)
                else:
                    default_sql = "%s"
                    params = [new_default]
                # Update existing rows with default value
                self.execute(
                    self.sql_update_with_default % {
                        "table": self.quote_name(model._meta.db_table),
                        "column": self.quote_name(new_field.column),
                        "default": default_sql,
                    },
                    params,
                )
                # Since we didn't run a NOT NULL change before we need to do it
                # now
                for sql, params in null_actions:
                    self.execute(
                        self.sql_alter_column % {
                            "table": self.quote_name(model._meta.db_table),
                            "changes": sql,
                        },
                        params,
                    )
        if post_actions:
            for sql, params in post_actions:
                self.execute(sql, params)
        # If primary_key changed to False, delete the primary key constraint.
        if old_field.primary_key and not new_field.primary_key:
            self._delete_primary_key(model, strict)
        # Added a unique?
        if self._unique_should_be_added(old_field, new_field):
            if self._field_needs_unique_null_index(new_field):

                self.execute(
                    self._create_index_sql(
                        model, [new_field], sql=self.sql_create_unique_null, suffix="_uniq"
                    )
                )
            else:
                if django_version >= (4, 0):
                    self.execute(self._create_unique_sql(model, [new_field]))
                else:
                    self.execute(self._create_unique_sql(model, [new_field.column]))
            self._delete_deferred_unique_indexes_for_field(new_field)
        # Added an index?
        # constraint will no longer be used in lieu of an index. The following
        # lines from the truth table show all True cases; the rest are False:
        #
        # old_field.db_index | old_field.unique | new_field.db_index | new_field.unique
        # ------------------------------------------------------------------------------
        # False              | False            | True               | False
        # False              | True             | True               | False
        # True               | True             | True               | False
        if (not old_field.db_index or old_field.unique) and new_field.db_index and not new_field.unique:
            self.execute(self._create_index_sql(model, [new_field]))

        # ================================================================================
        # 4. Column alteration cleanup
        # ================================================================================
        # WHEN THIS RUNS:
        #   - Only if type changed OR nullability changed
        #   - Only if column was NOT renamed (rename is handled separately)
        # Test:
        #   - test_index_from_meta_indexes_retained_after_rename_and_type_change
        #   - test_index_from_meta_indexes_retained_after_rename_and_nullability_change
        #

        # Restore indexes & unique constraints deleted above, SQL Server requires explicit restoration
        if (old_type != new_type or (old_field.null != new_field.null)) and (
            old_field.column == new_field.column  # column rename is handled separately above
        ):
            pending_statements = [str(sql) for sql in self.deferred_sql] + [str(s[0]) for s in post_actions]
            # --------------------------------------------------------------------------------
            # restore single-field unique constraints
            # --------------------------------------------------------------------------------
            # If the field had unique=True and still does, recreate the constraint.
            # Note: Nullable unique constraints use filtered indexes (ANSI NULL behavior).
            # Note: Primary keys are restored separately below.
            # --------------------------------------------------------------------------------
            if old_field.unique and new_field.unique and not new_field.primary_key:
                if new_field.null:
                    self.execute(
                        self._create_index_sql(
                            model, [old_field], sql=self.sql_create_unique_null, suffix="_uniq"
                        )
                    )
                else:
                    single_statement = self._create_unique_sql(model, [old_field]) if django_version >= (4, 0) \
                        else self._create_unique_sql(model, columns=[old_field.column])
                    self.execute(single_statement)
                    # A combined CreateModel + AlterField in the same schema-editor
                    # context queues the unique_together CREATE UNIQUE INDEX before
                    # the table exists, so _delete_indexes() cannot see it and
                    # leaves it in deferred_sql. Evict any pending statement that
                    # would take the name this restoration just created, otherwise
                    # the editor exit runs it and fails with SQL Server error 1913.
                    self._evict_deferred_unique_for_name(single_statement)
                self._delete_deferred_unique_indexes_for_field(old_field)
            # --------------------------------------------------------------------------------
            # Restore unique_together constraints
            # --------------------------------------------------------------------------------
            # Multi-field unique constraints that reference the altered column are restored
            # whether or not the column is itself unique. A field with unique=True that also
            # participates in unique_together needs both constraints back, so this can no
            # longer live in an else block.
            # Test: test_unique_together_retained_when_field_also_has_unique_true
            # https://github.com/microsoft/mssql-django/issues/494
            #
            # Deduplication: skip the statement when it is already queued in deferred_sql
            # (a CreateModel in the same schema-editor context may have queued it) or in
            # post_actions, otherwise the editor exit runs it a second time and SQL Server
            # rejects the duplicate index with error 1913.
            #
            # A singleton unique_together on a unique field generates the same object name
            # as that field's own single-field unique constraint, so it is skipped here:
            # the single-field restoration above already created that name.
            # --------------------------------------------------------------------------------
            single_unique_name = None
            if old_field.unique and new_field.unique and not new_field.primary_key:
                # The single-field restoration above has already created a unique object
                # on this column; a singleton unique_together generates the same name
                # (same table, columns and suffix) and would collide with it.
                single_unique_name = str(self._create_unique_sql(model, [old_field]).parts['name'])
            if django_version >= (4, 0):
                for field_names in model._meta.unique_together:
                    columns = [model._meta.get_field(field).column for field in field_names]
                    fields = [model._meta.get_field(field) for field in field_names]
                    if old_field.column in columns:
                        condition = ' AND '.join(["[%s] IS NOT NULL" % col for col in columns])
                        statement = self._create_unique_sql(model, fields, condition=condition)
                        if statement and str(statement) not in pending_statements and str(
                                statement.parts['name']) != single_unique_name:
                            self.execute(statement)
            else:
                for fields in model._meta.unique_together:
                    columns = [model._meta.get_field(field).column for field in fields]
                    if old_field.column in columns:
                        condition = ' AND '.join(["[%s] IS NOT NULL" % col for col in columns])
                        statement = self._create_unique_sql(model, columns, condition=condition)
                        if statement and str(statement) not in pending_statements and str(
                                statement.parts['name']) != single_unique_name:
                            self.execute(statement)

            # --------------------------------------------------------------------------------
            # Primary keys
            # --------------------------------------------------------------------------------
            # If the field was and still is a primary key, recreate the PK constraint.
            # --------------------------------------------------------------------------------
            if old_field.primary_key and new_field.primary_key:
                self.execute(
                    self.sql_create_pk % {
                        "table": self.quote_name(model._meta.db_table),
                        "name": self.quote_name(
                            self._create_index_name(model._meta.db_table, [new_field.column], suffix="_pk")
                        ),
                        "columns": self.quote_name(new_field.column),
                    }
                )

            # --------------------------------------------------------------------------------
            # AutoField/BigAutoField special handling - unique_together
            # --------------------------------------------------------------------------------
            # When altering an AutoField or BigAutoField, restore ALL unique_together
            # constraints across the entire model (not just those containing this field).
            # This is necessary due to SQL Server's IDENTITY column restrictions.
            # --------------------------------------------------------------------------------
            for t in (AutoField, BigAutoField):
                if isinstance(old_field, t) or isinstance(new_field, t):
                    for field_names in model._meta.unique_together:
                        columns = [model._meta.get_field(field).column for field in field_names]
                        fields = [model._meta.get_field(field) for field in field_names]
                        condition = ' AND '.join(["[%s] IS NOT NULL" % col for col in columns])
                        # We need to pass fields instead of columns when using >= Django 4.0 because
                        # of a backwards incompatible change to _create_unique_sql
                        if django_version >= (4, 0):
                            self.execute(
                                self._create_unique_sql(model, fields, condition=condition)
                            )
                        else:
                            self.execute(
                                self._create_unique_sql(model, columns, condition=condition)
                            )
                    break

            # --------------------------------------------------------------------------------
            # db_index, index_together, and Meta.indexes
            # --------------------------------------------------------------------------------
            # Build lists of indexes to restore, then restore them with deduplication.
            #
            # Two lists are built:
            #   - index_columns: Field lists for db_index and index_together
            #   - indexes_to_restore: Index objects from Meta.indexes (preserves names)
            #
            #   - Deduplication: Check against deferred_sql and post_actions to prevent
            #     double creation when both DROP paths triggered
            #
            # AutoField/BigAutoField changes are special: SQL Server requires dropping ALL
            # indexes on the table to change an IDENTITY column, so we must restore ALL
            # indexes (not just those involving the altered field).
            # --------------------------------------------------------------------------------
            index_columns = []
            indexes_to_restore = []
            unique_null_index_fields = []

            # Detect if this is an AutoField/BigAutoField type change
            is_autofield_change = (
                isinstance(old_field, (AutoField, BigAutoField)) or
                isinstance(new_field, (AutoField, BigAutoField))
            )

            # ------------------------------------------------------------------------------------
            # Collect db_index=True indexes
            # ------------------------------------------------------------------------------------
            if is_autofield_change:
                # AutoField changes drop ALL indexes - restore ALL db_index=True fields.
                # Nullable unique fields are enforced by a filtered unique index (not a
                # db_index, not a CONSTRAINT); collect them separately and restore below.
                for field in model._meta.local_fields:
                    if self._field_should_be_indexed(model, field):
                        index_columns.append([field])
                    elif self._field_needs_unique_null_index(field):
                        unique_null_index_fields.append(field)
            elif old_field.db_index and new_field.db_index:
                index_columns.append([old_field])

            # --------------------------------------------------------------------------------
            # index_together (Django < 5.1 only)
            # --------------------------------------------------------------------------------
            # Note: index_together is deprecated and removed in Django 5.1+.
            # For AutoField changes, restore ALL index_together indexes.
            # For other changes, only restore indexes involving the altered field.
            # --------------------------------------------------------------------------------
            if django_version < (5, 1):
                for fields in model._meta.index_together:
                    columns = [model._meta.get_field(field) for field in fields]
                    if is_autofield_change or old_field.column in [c.column for c in columns]:
                        index_columns.append(columns)

            # --------------------------------------------------------------------------------
            # Execute restoration: db_index and index_together
            # --------------------------------------------------------------------------------
            # Deduplication: Skip if already in deferred_sql (Django's queue) or
            # post_actions (other_actions from _alter_column_type_sql).
            # --------------------------------------------------------------------------------
            if index_columns:
                for columns in index_columns:
                    create_index_sql_statement = self._create_index_sql(model, columns)
                    if (str(create_index_sql_statement)
                            not in [str(sql) for sql in self.deferred_sql] + [str(statement[0]) for statement in post_actions]
                            ):
                        self.execute(create_index_sql_statement)

            # Restore nullable unique fields' filtered unique indexes (sql_create_unique_null),
            # collected above alongside index_columns since they are also dropped by the
            # blanket index drop on AutoField/BigAutoField changes but are neither a
            # db_index nor a CONSTRAINT.
            for field in unique_null_index_fields:
                statement = self._create_index_sql(
                    model, [field], sql=self.sql_create_unique_null, suffix="_uniq"
                )
                if not self._statement_already_queued(statement, post_actions):
                    self.execute(statement)

            # --------------------------------------------------------------------------------
            # Collect indexes defined in Meta.indexes
            # --------------------------------------------------------------------------------
            # Collect Index objects (not just field lists) to preserve explicit names
            # and other index attributes when calling index.create_sql().
            # For AutoField changes, restore ALL Meta.indexes.
            # For other changes, only restore indexes involving the altered field.
            # --------------------------------------------------------------------------------
            for index in meta_model._meta.indexes:
                if index.name not in meta_index_replacements:
                    continue
                replacements = meta_index_replacements.get(index.name, {})
                reference_names = [
                    field_name for field_name, _ in index.fields_orders
                ] + list(index.include) + self._get_condition_field_names(index.condition)
                fields = []
                for field_name in reference_names:
                    try:
                        fields.append(
                            meta_model._meta.get_field(
                                _resolve_pk_alias(meta_model, replacements.get(field_name, field_name))
                            )
                        )
                    except FieldDoesNotExist as exc:
                        raise FieldDoesNotExist(
                            "Meta index '%s' references unresolved field '%s'." % (
                                index.name, field_name
                            )
                        ) from exc
                index_fields = fields[:len(index.fields_orders)]
                included_fields = fields[
                    len(index.fields_orders):len(index.fields_orders) + len(index.include)
                ]
                condition_fields = fields[len(index.fields_orders) + len(index.include):]

                index_columns_list = [
                    field.column for field in index_fields + included_fields + condition_fields
                ]
                if is_autofield_change or old_field.column in index_columns_list or new_field.column in index_columns_list:
                    indexes_to_restore.append((index, replacements))

            # Restore Index objects using index.create_sql() to preserve explicit
            # names and attributes. Stale references are repaired only when the
            # existing physical index supplied an unambiguous replacement.
            for index, replacements in indexes_to_restore:
                restored_index = _clone_index_with_replacements(index, replacements)
                create_index_sql_statement = restored_index.create_sql(meta_model, self)
                if create_index_sql_statement and (str(create_index_sql_statement)
                        not in [str(sql) for sql in self.deferred_sql] + [str(statement[0]) for statement in post_actions]
                        ):
                    self.execute(create_index_sql_statement)


        # Type alteration on primary key? Then we need to alter the column
        # referring to us.
        rels_to_update = []
        if drop_foreign_keys:
            rels_to_update.extend(_related_non_m2m_objects(old_field, new_field))
        # Changed to become primary key?
        if self._field_became_primary_key(old_field, new_field):
            # Make the new one
            self.execute(
                self.sql_create_pk % {
                    "table": self.quote_name(model._meta.db_table),
                    "name": self.quote_name(
                        self._create_index_name(model._meta.db_table, [new_field.column], suffix="_pk")
                    ),
                    "columns": self.quote_name(new_field.column),
                }
            )
            # Update all referencing columns
            rels_to_update.extend(_related_non_m2m_objects(old_field, new_field))
        # Handle our type alters on the other end of rels from the PK stuff above
        for old_rel, new_rel in rels_to_update:
            rel_db_params = new_rel.field.db_parameters(connection=self.connection)
            rel_type = rel_db_params['type']
            related_table = old_rel.related_model._meta.db_table
            related_column = old_rel.field.column
            if django_version >= (4, 2):
                fragment, other_actions = self._alter_column_type_sql(
                    new_rel.related_model, old_rel.field, new_rel.field, rel_type, old_collation=None, new_collation=None
                )
            else:
                fragment, other_actions = self._alter_column_type_sql(
                    new_rel.related_model, old_rel.field, new_rel.field, rel_type
                )
            # Drop a PRIMARY KEY or UNIQUE CONSTRAINT tied to the related column first
            # SQL Server refuses to alter a column that such a constraint still
            # references, and neither constraint kind is picked up by the index=True
            # lookup below (see mssql/introspection.get_constraints) - both are
            # CONSTRAINT-backed, not INDEX-backed, so their `index` flag is False.
            with self.connection.cursor() as cursor:
                related_constraints = self.connection.introspection.get_constraints(
                    cursor, related_table
                )
            related_column_identifier = self.connection.introspection.identifier_converter(
                related_column
            )
            # The catalog FK join can repeat key columns; deduplicate without
            # losing the ordinal order of a composite key.
            related_pk_constraints = {
                name: list(dict.fromkeys(info['columns']))
                for name, info in related_constraints.items()
                if info['primary_key'] and related_column_identifier in info['columns']
            }
            related_unique_constraints = {
                name: list(dict.fromkeys(info['columns']))
                for name, info in related_constraints.items()
                if info['unique_constraint'] and related_column_identifier in info['columns']
            }
            if len(related_pk_constraints) > 1:
                raise ValueError(
                    "Found multiple primary key constraints on column %r of table %r; "
                    "expected at most one." % (related_column, related_table)
                )

            # Resolve every restoration statement before dropping constraints.
            related_pk_statements = [
                self.sql_create_pk % {
                    "table": self.quote_name(related_table),
                    "name": self.quote_name(name),
                    "columns": ', '.join(self.quote_name(column) for column in columns),
                }
                for name, columns in related_pk_constraints.items()
            ]
            related_unique_statements = []
            related_fields_by_column = {
                field.column: field for field in new_rel.related_model._meta.fields
            }
            for name, columns in related_unique_constraints.items():
                fields = []
                for column in columns:
                    try:
                        fields.append(related_fields_by_column[column])
                    except KeyError as exc:
                        raise FieldDoesNotExist(
                            "Related unique constraint '%s' references unresolved column '%s'."
                            % (name, column)
                        ) from exc
                related_unique_statements.append(
                    self._create_unique_sql(new_rel.related_model, fields, name=name)
                )
            for name in related_pk_constraints:
                self.execute(self._db_table_delete_constraint_sql(
                    self.sql_delete_pk, related_table, name))
            for name in related_unique_constraints:
                self.execute(self._db_table_delete_constraint_sql(
                    self.sql_delete_unique, related_table, name))
            # Drop related_model indexes, so it can be altered
            index_names = self._db_table_constraint_names(related_table, index=True)
            for index_name in index_names:
                self.execute(self._db_table_delete_constraint_sql(
                    self.sql_delete_index, related_table, index_name))
            self.execute(
                self.sql_alter_column % {
                    "table": self.quote_name(new_rel.related_model._meta.db_table),
                    "changes": fragment[0],
                },
                fragment[1],
            )
            for sql, params in other_actions:
                self.execute(sql, params)
            # Restore original names and complete ordered keys before field indexes.
            for statement in related_pk_statements:
                self.execute(statement)
            for statement in related_unique_statements:
                self.execute(statement)
            # Restore related_model indexes: NOT NULL unique fields via the PK/UNIQUE
            # constraint blocks above; nullable-unique fields via a filtered index below.
            for field in new_rel.related_model._meta.local_fields:
                if self._field_should_be_indexed(new_rel.related_model, field):
                    statement = self._create_index_sql(new_rel.related_model, [field])
                    if not self._statement_already_queued(statement, other_actions):
                        self.execute(statement)
                elif self._field_needs_unique_null_index(field):
                    statement = self._create_index_sql(
                        new_rel.related_model, [field],
                        sql=self.sql_create_unique_null, suffix="_uniq",
                    )
                    if not self._statement_already_queued(statement, other_actions):
                        self.execute(statement)
            # Restore unique_together clauses. A legacy constraint-backed one holding the
            # related column was already recreated above under the same generated name.
            restored_unique_names = {self.quote_name(name) for name in related_unique_constraints}
            for field_names in new_rel.related_model._meta.unique_together:
                columns = [new_rel.related_model._meta.get_field(field).column for field in field_names]
                fields = [new_rel.related_model._meta.get_field(field) for field in field_names]
                condition = ' AND '.join(["[%s] IS NOT NULL" % col for col in columns])
                # We need to pass fields instead of columns when using >= Django 4.0 because
                # of a backwards incompatible change to _create_unique_sql
                if django_version >= (4, 0):
                    statement = self._create_unique_sql(
                        new_rel.related_model, fields, condition=condition
                    )
                    if (
                        str(statement.parts['name']) not in restored_unique_names
                        and not self._statement_already_queued(statement, other_actions)
                    ):
                        self.execute(statement)
                else:
                    self.execute(
                        self._create_unique_sql(new_rel.related_model, columns, condition=condition)
                    )
            # The wholesale drop above also removes index-backed Meta.indexes/constraints.
            dropped_related_indexes = set(index_names)
            self._restore_missing_meta_indexes(
                new_rel.related_model, old_rel.field, new_rel.field, dropped_related_indexes
            )
            self._restore_dropped_meta_constraints(
                new_rel.related_model, old_rel.field, new_rel.field, dropped_related_indexes
            )
        # Does it have a foreign key?
        if (new_field.remote_field and
                (fks_dropped or not old_field.remote_field or not old_field.db_constraint) and
                new_field.db_constraint):
            self.execute(self._create_fk_sql(model, new_field, "_fk_%(to_table)s_%(to_column)s"))
        # Restore only catalog-found FKs dropped above, retaining their names.
        # Not-yet-created FKs remain in deferred_sql until the editor exits.
        for statement in related_fk_statements:
            self.execute(statement)
        # Does it have check constraints we need to add?
        if (old_db_params['check'] != new_db_params['check'] and new_db_params['check']) or (
            # SQL Server requires explicit creation after altering column type with the same constraint
            old_db_params['check'] == new_db_params['check'] and new_db_params['check'] and
            old_db_params['type'] != new_db_params['type']
        ):
            self.execute(
                self.sql_create_check % {
                    "table": self.quote_name(model._meta.db_table),
                    "name": self.quote_name(
                        self._create_index_name(model._meta.db_table, [new_field.column], suffix="_check")
                    ),
                    "column": self.quote_name(new_field.column),
                    "check": new_db_params['check'],
                }
            )
        # Drop the default if we need to
        # (Django usually does not use in-database defaults)
        if needs_database_default:
            changes_sql, params = self._alter_column_default_sql(model, old_field, new_field, drop=True)
            sql = self.sql_alter_column % {
                "table": self.quote_name(model._meta.db_table),
                "changes": changes_sql,
            }
            self.execute(sql, params)

        # A combined column rename with a type/nullability change drops a plain
        # Meta.indexes entry via _delete_indexes() above without recreating it,
        # because the "column alteration cleanup" restoration block is skipped
        # whenever the column was renamed (see comment there).
        if old_field.column != new_field.column:
            self._restore_missing_meta_indexes(
                meta_model, old_field, new_field, dropped_index_names
            )

        # A Meta.constraints UniqueConstraint that is physically backed by an
        # index (e.g. filtered by `condition`) can be dropped by
        # _delete_indexes() on any alter path - type change, nullability
        # change, or the AutoField/BigAutoField wholesale drop - not only
        # when the altered column is itself renamed. Restore it on every
        # path that can drop it.
        self._restore_dropped_meta_constraints(
            meta_model, old_field, new_field, dropped_index_names
        )

        # Reset connection if required
        if self.connection.features.connection_persists_old_columns:
            self.connection.close()

    def _get_all_index_metadata(self, model):
        """Return key and INCLUDE columns for every physical index on the
        table, keyed by index name.
        """
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT i.name, ic.is_included_column, c.name
                FROM sys.indexes AS i
                INNER JOIN sys.index_columns AS ic
                    ON i.object_id = ic.object_id AND i.index_id = ic.index_id
                INNER JOIN sys.columns AS c
                    ON ic.object_id = c.object_id AND ic.column_id = c.column_id
                WHERE i.object_id = OBJECT_ID(%s)
                ORDER BY i.name, ic.key_ordinal, ic.index_column_id
                """,
                [model._meta.db_table],
            )
            rows = cursor.fetchall()
        metadata_by_index = defaultdict(list)
        for index_name, is_included, column_name in rows:
            metadata_by_index[index_name].append((is_included, column_name))
        return metadata_by_index

    def _get_expression_field_names(self, expression):
        """Return field names referenced recursively by an expression tree."""
        if isinstance(expression, F):
            return [expression.name.split('__', 1)[0]]
        if isinstance(expression, (list, tuple)):
            return [
                field_name
                for item in expression
                for field_name in self._get_expression_field_names(item)
            ]
        if hasattr(expression, 'get_source_expressions'):
            return [
                field_name
                for source_expression in expression.get_source_expressions()
                for field_name in self._get_expression_field_names(source_expression)
            ]
        return []

    def _get_condition_field_names(self, condition):
        """Return lookup and expression field names referenced by a Q condition."""
        if condition is None:
            return []
        field_names = []
        for child in condition.children:
            if hasattr(child, 'children'):
                field_names.extend(self._get_condition_field_names(child))
            elif isinstance(child, tuple):
                field_names.append(child[0].split('__', 1)[0])
                field_names.extend(self._get_expression_field_names(child[1]))
            else:
                field_names.extend(self._get_expression_field_names(child))
        return field_names

    def _get_meta_index_replacements(self, model):
        """Map each reconciled Meta index to its unambiguous stale field replacements."""
        if not model._meta.indexes:
            return {}
        fields_by_column = {field.column: field for field in model._meta.fields}
        all_metadata = self._get_all_index_metadata(model)
        replacements = {}
        for index in model._meta.indexes:
            field_names = [field_name for field_name, _ in index.fields_orders]
            include_names = list(index.include)
            metadata = all_metadata.get(index.name)
            if not metadata:
                continue
            key_columns = [column for included, column in metadata if not included]
            included_columns = [column for included, column in metadata if included]
            if len(field_names) != len(key_columns) or len(include_names) != len(included_columns):
                continue

            index_replacements = {}
            for name, column in zip(field_names + include_names, key_columns + included_columns):
                field = model._meta._forward_fields_map.get(name)
                if field is None or field.column != column:
                    field = fields_by_column.get(column)
                    if field is None:
                        break
                    index_replacements[name] = field.name
            else:
                replacements[index.name] = index_replacements
        return replacements

    def _restore_missing_meta_indexes(self, model, old_field, new_field, dropped_index_names):
        """Recreate a named Meta.indexes entry that was dropped from the
        table earlier in this _alter_field() call.

        The rename-restoration block above only recreates a Meta.indexes entry
        whose filtered `condition` references the renamed field; a combined
        column rename and type/nullability change drops a plain (non-
        conditional) Meta.indexes entry via _delete_indexes() without
        recreating it, because the later "column alteration cleanup"
        restoration is skipped whenever the column was renamed. The
        AutoField/BigAutoField "drop all indexes" path above drops every
        index on the table regardless of which field it references, for the
        same reason - so a dropped index here is not necessarily one that
        references the renamed field at all; _clone_index_with_replacements()
        is a no-op for names it doesn't contain, so restoring unconditionally
        is safe.

        Restricting to `dropped_index_names` (rather than any index simply
        absent from the catalog) is required: an index declared inline via
        CreateModel(options={'indexes': [...]}) is legitimately absent until
        its deferred CREATE INDEX statement runs at schema_editor context
        exit, and would otherwise be recreated here too, colliding with that
        still-pending statement once it finally executes.

        When the drop came from the AutoField/BigAutoField path, every index
        and unique constraint on the table was unconditionally dropped, not
        just Meta.indexes - also restore db_index=True columns,
        index_together (Django < 5.1), and unique_together, the same way the
        non-renamed "column alteration cleanup" path restores them for a
        plain (non-renamed) AutoField/BigAutoField change.

        Restoring a dropped Meta.constraints UniqueConstraint is not this
        method's responsibility: _restore_dropped_meta_constraints() is
        called separately, unconditionally, after this method returns, so
        there is a single recreation owner shared by every alter path
        (type change, nullability change, and this AutoField/BigAutoField
        one) instead of only this one.

        The unique_together restoration is deduplicated against
        self.deferred_sql for the same reason as Meta.indexes above: a
        CreateModel(options={'unique_together': ...}) CREATE UNIQUE INDEX in
        the same combined migration may still be queued (not yet executed)
        when this AutoField-triggered restoration runs, and executing it
        again here would collide with the still-pending statement once the
        schema-editor context exits and runs it.
        """
        if not dropped_index_names:
            return
        existing_index_names = set(
            self._db_table_constraint_names(model._meta.db_table, index=True)
        )
        for index in model._meta.indexes:
            if index.name not in dropped_index_names or index.name in existing_index_names:
                continue
            restored_index = _clone_index_with_replacements(
                index, _field_rename_replacements(old_field, old_field.name, new_field.name)
            )
            statement = restored_index.create_sql(model, self)
            if statement:
                self.execute(statement)

        is_autofield_change = (
            isinstance(old_field, (AutoField, BigAutoField)) or
            isinstance(new_field, (AutoField, BigAutoField))
        )
        if not is_autofield_change:
            return

        index_columns = []
        for field in model._meta.fields:
            if field.db_index:
                index_columns.append([field])
        if django_version < (5, 1):
            for fields in model._meta.index_together:
                index_columns.append([model._meta.get_field(f) for f in fields])
        for columns in index_columns:
            create_index_sql_statement = self._create_index_sql(model, columns)
            if str(create_index_sql_statement) not in [str(sql) for sql in self.deferred_sql]:
                self.execute(create_index_sql_statement)

        for field_names in model._meta.unique_together:
            columns = [model._meta.get_field(f).column for f in field_names]
            fields = [model._meta.get_field(f) for f in field_names]
            condition = ' AND '.join(["[%s] IS NOT NULL" % col for col in columns])
            if django_version >= (4, 0):
                statement = self._create_unique_sql(model, fields, condition=condition)
            else:
                statement = self._create_unique_sql(model, columns, condition=condition)
            if statement and str(statement) not in [str(sql) for sql in self.deferred_sql]:
                self.execute(statement)

    def _restore_dropped_meta_constraints(self, model, old_field, new_field, dropped_index_names):
        """Recreate a Meta.constraints UniqueConstraint whose physically
        index-backed representation (e.g. filtered by `condition`, or
        covering via `include`) was dropped earlier in this _alter_field()
        call - see the Meta.constraints scan _delete_indexes() performs,
        and the AutoField/BigAutoField wholesale-drop path above.

        Unlike _restore_missing_meta_indexes(), which is only invoked when
        the altered column was itself renamed, this method is called
        unconditionally at the end of _alter_field() for every alter path -
        type change, nullability change, rename, and AutoField/BigAutoField
        - so a constraint dropped by any of them is recreated regardless of
        which one triggered the drop. It is the single owner of
        Meta.constraints restoration; only a constraint still absent from
        the catalog is recreated, and only when its rendered CREATE
        statement is not already queued in self.deferred_sql (mirroring the
        deferred-creation guard used by _restore_missing_meta_indexes()
        above, in case its CreateModel(options={'constraints': [...]})
        CREATE is still pending in the same combined migration).
        """
        if not dropped_index_names:
            return
        existing_index_names = set(
            self._db_table_constraint_names(model._meta.db_table, index=True)
        )
        for constraint in model._meta.constraints:
            if (
                not isinstance(constraint, UniqueConstraint)
                or constraint.name not in dropped_index_names
                or constraint.name in existing_index_names
            ):
                continue
            restored_constraint = _clone_constraint_with_replacements(
                constraint, _field_rename_replacements(old_field, old_field.name, new_field.name)
            )
            statement = restored_constraint.create_sql(model, self)
            if statement and str(statement) not in [str(sql) for sql in self.deferred_sql]:
                self.execute(statement)

    def _delete_indexes(self, model, old_field, new_field, meta_index_replacements=None):
        if (
            django_version >= (4, 2)
            and isinstance(new_field, ForeignKey)
            and type(new_field.db_comment) != type(None)
            and "fk_on_delete_keep_index" in new_field.db_comment
        ):
            return []
        if isinstance(old_field, (AutoField, BigAutoField)) or isinstance(new_field, (AutoField, BigAutoField)):
            return []

        meta_index_replacements = meta_index_replacements or {}
        index_columns = []
        index_names = []
        if old_field.db_index and new_field.db_index:
            index_columns.append([old_field.column])
        elif old_field.null != new_field.null:
            index_columns.append([old_field.column])
        if django_version < (5, 1):
            for fields in model._meta.index_together:
                columns = [model._meta.get_field(field).column for field in fields]
                if old_field.column in columns or new_field.column in columns:
                    index_columns.append(columns)

        existing_index_names = set(
            self._db_table_constraint_names(model._meta.db_table, index=True)
        )
        for index in model._meta.indexes:
            if index.name not in existing_index_names:
                continue
            replacements = meta_index_replacements.get(index.name, {})
            reference_names = [
                field_name for field_name, _ in index.fields_orders
            ] + list(index.include) + self._get_condition_field_names(index.condition)
            fields = []
            for field_name in reference_names:
                try:
                    fields.append(
                        model._meta.get_field(
                            _resolve_pk_alias(model, replacements.get(field_name, field_name))
                        )
                    )
                except FieldDoesNotExist as exc:
                    raise FieldDoesNotExist(
                        "Meta index '%s' references unresolved field '%s'." % (
                            index.name, field_name
                        )
                    ) from exc
            if old_field.column in [field.column for field in fields] or new_field.column in [field.column for field in fields]:
                index_names.append(index.name)

        # A Meta.constraints UniqueConstraint that is physically backed by an
        # index (unlike a plain table CONSTRAINT, e.g. one filtered by
        # `condition` or covering via `include`) depends on its own key,
        # include, condition, and expression columns exactly like a plain
        # Meta.indexes entry does - so it must be dropped here too when the
        # altered column is among them, or SQL Server rejects the ALTER
        # COLUMN because the index still depends on the column. Only a
        # constraint whose name is already a physical index (checked via
        # `existing_index_names`) is considered; an unconditional
        # multi-field UniqueConstraint without a condition/include is
        # implemented as a table CONSTRAINT instead, and is left to
        # _delete_unique_constraints().
        for constraint in model._meta.constraints:
            if not isinstance(constraint, UniqueConstraint) or constraint.name not in existing_index_names:
                continue
            reference_names = (
                list(constraint.fields)
                + list(constraint.include)
                + self._get_condition_field_names(constraint.condition)
                + self._get_expression_field_names(constraint.expressions)
            )
            fields = []
            for field_name in reference_names:
                try:
                    fields.append(
                        model._meta.get_field(_resolve_pk_alias(model, field_name))
                    )
                except FieldDoesNotExist as exc:
                    raise FieldDoesNotExist(
                        "Meta constraint '%s' references unresolved field '%s'." % (
                            constraint.name, field_name
                        )
                    ) from exc
            if old_field.column in [field.column for field in fields] or new_field.column in [field.column for field in fields]:
                index_names.append(constraint.name)

        for fields in model._meta.unique_together:
            columns = [model._meta.get_field(field).column for field in fields]
            if old_field.column in columns or new_field.column in columns:
                index_columns.append(columns)
        for columns in {tuple(columns) for columns in index_columns}:
            index_names.extend(self._constraint_names(model, columns, index=True))
        for index_name in set(index_names) & existing_index_names:
            self.execute(self._delete_constraint_sql(self.sql_delete_index, model, index_name))
        return index_names

    def _delete_unique_constraints(self, model, old_field, new_field, strict=False):
        unique_columns = []
        # Considering just this column, we only need to drop unique constraints in advance of altering the field
        # *if* it remains unique - if it wasn't unique before there's nothing to drop; if it won't remain unique
        # afterwards then that is handled separately in _alter_field
        if old_field.unique and new_field.unique:
            unique_columns.append([old_field.column])
        # Also consider unique_together because, although this is implemented with a filtered unique INDEX now, we
        # need to handle the possibility that we're acting on a database previously created by an older version of
        # this backend, where unique_together used to be implemented with a CONSTRAINT
        for fields in model._meta.unique_together:
            columns = [model._meta.get_field(field).column for field in fields]
            if old_field.column in columns:
                unique_columns.append(columns)

        if unique_columns:
            for columns in unique_columns:
                self._delete_unique_constraint_for_columns(model, columns, strict=strict)

    def _delete_unique_constraint_for_columns(self, model, columns, strict=False, **constraint_names_kwargs):
        constraint_names_unique = self._db_table_constraint_names(
            model._meta.db_table, columns, unique=True, unique_constraint=True, **constraint_names_kwargs)
        constraint_names_primary = self._db_table_constraint_names(
            model._meta.db_table, columns, unique=True, primary_key=True, **constraint_names_kwargs)
        constraint_names_normal = constraint_names_unique + constraint_names_primary
        constraint_names_index = self._db_table_constraint_names(
            model._meta.db_table, columns, unique=True, unique_constraint=False, primary_key=False,
            **constraint_names_kwargs)
        constraint_names = constraint_names_normal + constraint_names_index
        if django_version >= (4, 1):
            if constraint_names and self.connection.features.allows_multiple_constraints_on_same_fields:
                # Constraint matching the unique_together name.
                default_name = str(
                    self._unique_constraint_name(model._meta.db_table, columns, quote=False)
                )
                if default_name in constraint_names:
                    constraint_names = [default_name]
        if strict and len(constraint_names) != 1:
            raise ValueError("Found wrong number (%s) of unique constraints for columns %s" % (
                len(constraint_names),
                repr(columns),
            ))
        # Delete constraints which are implemented as a table CONSTRAINT (this may include some created by an
        # older version of this backend, even if the current version would implement it with an INDEX instead)
        for constraint_name in constraint_names_normal:
            self.execute(self._delete_constraint_sql(self.sql_delete_unique, model, constraint_name))
        # Delete constraints which are implemented with an explicit index instead (not a table CONSTRAINT)
        # These are used for example to enforce ANSI-compliant unique constraints on nullable columns.
        for index_name in constraint_names_index:
            self.execute(self._delete_constraint_sql(self.sql_delete_index, model, index_name))

    def _rename_field_sql(self, table, old_field, new_field, new_type):
        new_type = self._set_field_new_type_null_status(old_field, new_type)
        return super()._rename_field_sql(table, old_field, new_field, new_type)

    def _set_field_new_type_null_status(self, field, new_type):
        """
        Keep the null property of the old field. If it has changed, it will be
        handled separately.
        """
        if field.null:
            new_type += " NULL"
        else:
            new_type += " NOT NULL"
        return new_type

    def add_field(self, model, field):
        """
        Create a field on a model. Usually involves adding a column, but may
        involve adding a table instead (for M2M fields).
        """
        # Special-case implicit M2M tables
        if field.many_to_many and field.remote_field.through._meta.auto_created:
            return self.create_model(field.remote_field.through)
        # Get the column's definition
        definition, params = self.column_sql(model, field, include_default=True)
        # It might not actually have a column behind it
        if definition is None:
            return
        if col_type_suffix := field.db_type_suffix(connection=self.connection):
            definition += f" {col_type_suffix}"
        # Remove column type from definition if field is generated
        if (django_version >= (5,0) and field.generated):
            definition = definition[definition.find('AS'):]
        # Nullable columns with default values require 'WITH VALUES' to set existing rows
        if 'DEFAULT' in definition and field.null:
            definition = definition.replace('NULL', 'WITH VALUES')

        if self._field_needs_unique_null_index(field):

            definition = definition.replace(' UNIQUE', '')
            statement = self._create_index_sql(
                model, [field], sql=self.sql_create_unique_null, suffix="_uniq"
            )
            self.deferred_sql.append(statement)
            self._add_deferred_unique_index_for_field(field, statement)

        # Check constraints can go on the column SQL here
        db_params = field.db_parameters(connection=self.connection)
        if db_params['check']:
            definition += " CHECK (%s)" % db_params['check']
        # Build the SQL and run it
        sql = self.sql_create_column % {
            "table": self.quote_name(model._meta.db_table),
            "column": self.quote_name(field.column),
            "definition": definition,
        }
        self.execute(sql, params)
        # Drop the default if we need to
        # (Django usually does not use in-database defaults)
        if (
            ((django_version >= (5,0) and field.db_default is NOT_PROVIDED) or django_version < (5,0))
            and not self.skip_default(field)
            and self.effective_default(field) is not None
        ):
            changes_sql, params = self._alter_column_default_sql(model, None, field, drop=True)
            sql = self.sql_alter_column % {
                "table": self.quote_name(model._meta.db_table),
                "changes": changes_sql,
            }
            self.execute(sql, params)
        # Add field comment, if required.
        if django_version >= (4, 2):
            if (
                field.db_comment
                and self.connection.features.supports_comments
                and not self.connection.features.supports_comments_inline
            ):
                field_type = db_params["type"]
                self.execute(
                    *self._alter_column_comment_sql(
                        model, field, field_type, field.db_comment
                    )
                )
        # Add an index, if required
        self.deferred_sql.extend(self._field_indexes_sql(model, field))
        # Add any FK constraints later
        if field.remote_field and self.connection.features.supports_foreign_keys and field.db_constraint:
            self.deferred_sql.append(self._create_fk_sql(model, field, "_fk_%(to_table)s_%(to_column)s"))
        # Reset connection if required
        if self.connection.features.connection_persists_old_columns:
            self.connection.close()

    if django_version >= (4, 0):
        def _create_unique_sql(
                self,
                model,
                fields,
                name=None,
                condition=None,
                deferrable=None,
                include=None,
                opclasses=None,
                expressions=None,
                nulls_distinct=None
            ):
            if not self._unique_supported(
                condition=condition,
                deferrable=deferrable,
                include=include,
                expressions=expressions,
                nulls_distinct=nulls_distinct,
            ):
                return None

            def create_unique_name(*args, **kwargs):
                return self.quote_name(self._create_index_name(*args, **kwargs))

            compiler = Query(model, alias_cols=False).get_compiler(connection=self.connection)
            columns = [field.column for field in fields]
            table = model._meta.db_table

            if name is None:
                name = IndexName(table, columns, '_uniq', create_unique_name)
            else:
                name = self.quote_name(name)

            if columns:
                columns = self._index_columns(table, columns, col_suffixes=(), opclasses=opclasses)
            else:
                columns = Expressions(table, expressions, compiler, self.quote_value)
            statement_args = {
                "deferrable": self._deferrable_constraint_sql(deferrable)
            }
            include = self._index_include_sql(model, include)

            if condition:
                condition = (
                    condition
                    if isinstance(condition, (NullableColumns, IndexCondition))
                    else ' WHERE ' + condition
                )
                return Statement(
                    self.sql_create_unique_index,
                    table=self.quote_name(table),
                    name=name,
                    columns=columns,
                    condition=condition,
                    **statement_args,
                    include=include,
                    nulls_distinct='',
                ) if self.connection.features.supports_partial_indexes else None
            else:
                return Statement(
                    self.sql_create_unique,
                    table=self.quote_name(table),
                    name=name,
                    columns=columns,
                    **statement_args,
                    include=include,
                    nulls_distinct=''
                )
    else:
        def _create_unique_sql(self, model, columns,
                               name=None, condition=None, deferrable=None,
                               include=None, opclasses=None, expressions=None):
            if (deferrable and not getattr(self.connection.features, 'supports_deferrable_unique_constraints', False) or
                (condition and not self.connection.features.supports_partial_indexes) or
                (include and not self.connection.features.supports_covering_indexes) or
                    (expressions and not self.connection.features.supports_expression_indexes)):
                return None

            def create_unique_name(*args, **kwargs):
                return self.quote_name(self._create_index_name(*args, **kwargs))

            table = Table(model._meta.db_table, self.quote_name)
            if name is None:
                name = IndexName(model._meta.db_table, columns, '_uniq', create_unique_name)
            else:
                name = self.quote_name(name)
            columns = Columns(table, columns, self.quote_name)
            statement_args = {
                "deferrable": self._deferrable_constraint_sql(deferrable)
            } if django_version >= (3, 1) else {}
            include = self._index_include_sql(model, include) if django_version >= (3, 2) else ''

            if condition:
                return Statement(
                    self.sql_create_unique_index,
                    table=self.quote_name(table) if isinstance(table, str) else table,
                    name=name,
                    columns=columns,
                    condition=(
                        condition
                        if isinstance(condition, (NullableColumns, IndexCondition))
                        else ' WHERE ' + condition
                    ),
                    **statement_args,
                    include=include,
                ) if self.connection.features.supports_partial_indexes else None
            else:
                return Statement(
                    self.sql_create_unique,
                    table=self.quote_name(table) if isinstance(table, str) else table,
                    name=name,
                    columns=columns,
                    **statement_args,
                    include=include,
                )

    def _create_index_sql(self, model, fields, *, name=None, suffix='', using='',
                          db_tablespace=None, col_suffixes=(), sql=None, opclasses=(),
                          condition=None, include=None, expressions=None):
        """
        Return the SQL statement to create the index for one or several fields.
        `sql` can be specified if the syntax differs from the standard (GIS
        indexes, ...).
        """
        if django_version >= (3, 2):
            statement = super()._create_index_sql(
                model, fields=fields, name=name, suffix=suffix, using=using,
                db_tablespace=db_tablespace, col_suffixes=col_suffixes, sql=sql,
                opclasses=opclasses, condition=condition, include=include,
                expressions=expressions,
            )
        else:
            statement = super()._create_index_sql(
                model, fields=fields, name=name, suffix=suffix, using=using,
                db_tablespace=db_tablespace, col_suffixes=col_suffixes, sql=sql,
                opclasses=opclasses, condition=condition,
            )
        if name is not None and statement is not None:
            statement.parts['name'] = ExplicitIndexName(
                model._meta.db_table, name, self.quote_name
            )
        return statement

    def _validate_unique_constraint_condition(self, condition, constraint_name):
        """Recursively verify a conditional UniqueConstraint's Q tree only uses
        AND connectors with no negation, the only predicate shape SQL Server
        supports in a filtered index. A root-only check lets a nested OR
        (`Q(a=1) & (Q(b=2) | Q(c=3))`) or a negated Q (`~Q(a=1)`, which still
        reports connector == AND at the root) through, producing a filtered-index
        predicate SQL Server rejects with a raw syntax error instead of this
        NotImplementedError.
        """
        if condition.negated:
            raise NotImplementedError(
                "The backend does not support negated conditions on unique constraint %s." %
                constraint_name
            )
        if condition.connector != AND:
            raise NotImplementedError(
                "The backend does not support %s conditions on unique constraint %s." %
                (condition.connector, constraint_name)
            )
        for child in condition.children:
            if hasattr(child, 'children'):
                self._validate_unique_constraint_condition(child, constraint_name)

    def _create_deferred_unique_constraint_sql(self, model, constraint):
        """Create a conditional unique constraint as a deferred filtered index."""
        self._validate_unique_constraint_condition(constraint.condition, constraint.name)
        condition = IndexCondition(model, constraint.condition, self)
        kwargs = {
            'name': constraint.name,
            'condition': condition,
            'deferrable': constraint.deferrable,
            'include': [
                model._meta.get_field(field_name).column
                for field_name in constraint.include
            ],
            'opclasses': constraint.opclasses,
        }
        if hasattr(constraint, '_get_index_expressions'):
            kwargs['expressions'] = constraint._get_index_expressions(model, self)
        if hasattr(constraint, 'nulls_distinct'):
            kwargs['nulls_distinct'] = constraint.nulls_distinct
        if django_version >= (4, 0):
            fields = [
                model._meta.get_field(field_name) for field_name in constraint.fields
            ]
        else:
            fields = [
                model._meta.get_field(field_name).column
                for field_name in constraint.fields
            ]
        return self._create_unique_sql(model, fields, **kwargs)

    def create_model(self, model):
        """
        Takes a model and creates a table for it in the database.
        Will also create any accompanying indexes or unique constraints.
        """
        # Create column SQL, add FK deferreds if needed
        column_sqls = []
        params = []
        for field in model._meta.local_fields:
            # SQL
            definition, extra_params = self.column_sql(model, field)
            if definition is None:
                continue
            # Remove column type from definition if field is generated
            if (django_version >= (5,0) and field.generated):
                definition = definition[definition.find('AS'):]

            if self._field_needs_unique_null_index(field):

                definition = definition.replace(' UNIQUE', '')
                statement = self._create_index_sql(
                    model, [field], sql=self.sql_create_unique_null, suffix="_uniq"
                )
                self.deferred_sql.append(statement)
                self._add_deferred_unique_index_for_field(field, statement)

            # Check constraints can go on the column SQL here
            db_params = field.db_parameters(connection=self.connection)
            if db_params['check']:
                # SQL Server requires a name for the check constraint
                definition += self._sql_check_constraint % {
                    "name": self._create_index_name(model._meta.db_table, [field.column], suffix="_check"),
                    "check": db_params['check']
                }
            # Autoincrement SQL (for backends with inline variant)
            col_type_suffix = field.db_type_suffix(connection=self.connection)
            if col_type_suffix:
                definition += " %s" % col_type_suffix
            params.extend(extra_params)
            # FK
            if field.remote_field and field.db_constraint:
                to_table = field.remote_field.model._meta.db_table
                to_column = field.remote_field.model._meta.get_field(field.remote_field.field_name).column
                if self.sql_create_inline_fk:
                    definition += " " + self.sql_create_inline_fk % {
                        "to_table": self.quote_name(to_table),
                        "to_column": self.quote_name(to_column),
                    }
                elif self.connection.features.supports_foreign_keys:
                    self.deferred_sql.append(self._create_fk_sql(model, field, "_fk_%(to_table)s_%(to_column)s"))
            # Add the SQL to our big list
            column_sqls.append("%s %s" % (
                self.quote_name(field.column),
                definition,
            ))
            # Autoincrement SQL (for backends with post table definition variant)
            if field.get_internal_type() in ("AutoField", "BigAutoField", "SmallAutoField"):
                autoinc_sql = self.connection.ops.autoinc_sql(model._meta.db_table, field.column)
                if autoinc_sql:
                    self.deferred_sql.extend(autoinc_sql)

        # Initialize composite_pk_sql to None; will be set if composite primary key is detected
        composite_pk_sql = None
         # Check if Django version is >= 5.2 and the model has composite primary key fields
        if django_version >= (5, 2) and hasattr(model._meta, "pk_fields"):
          #specifically refers to the primary key field of that model.
          pk = model._meta.pk
          # Check if the primary key is a CompositePrimaryKey instance
          if isinstance(pk, CompositePrimaryKey):
              # Get the column names for all fields in the composite primary key
             pk_columns = [field.column for field in model._meta.pk_fields]
             # Build the PRIMARY KEY SQL clause for the composite key
             composite_pk_sql = "PRIMARY KEY (%s)" % ", ".join(self.quote_name(col) for col in pk_columns)
        # Add any unique_togethers (always deferred, as some fields might be
        # created afterwards, like geometry fields with some backends)
        for field_names in model._meta.unique_together:
            fields = [model._meta.get_field(field) for field in field_names]
            columns = [model._meta.get_field(field).column for field in field_names]
            condition = NullableColumns(
                model._meta.db_table, columns, self.quote_name
            )
            if django_version >= (4, 0):
                statement = self._create_unique_sql(model, fields, condition=condition)
            else:
                statement = self._create_unique_sql(model, columns, condition=condition)
            self.deferred_sql.append(statement)

        constraints = []
        for constraint in model._meta.constraints:
            uses_default_constraint_sql = (
                constraint.__class__.constraint_sql is UniqueConstraint.constraint_sql
            )
            if (
                isinstance(constraint, UniqueConstraint)
                and constraint.condition is not None
                and uses_default_constraint_sql
            ):
                statement = self._create_deferred_unique_constraint_sql(model, constraint)
                if statement is not None:
                    self.deferred_sql.append(statement)
            else:
                constraints.append(constraint.constraint_sql(model, self))
         # If a composite primary key SQL clause was generated, insert it at the beginning of the constraints list
        if composite_pk_sql:
          constraints.insert(0, composite_pk_sql)
        # Make the table
        sql = self.sql_create_table % {
            "table": self.quote_name(model._meta.db_table),
            'definition': ', '.join(constraint for constraint in (*column_sqls, *constraints) if constraint),
        }
        if model._meta.db_tablespace:
            tablespace_sql = self.connection.ops.tablespace_sql(model._meta.db_tablespace)
            if tablespace_sql:
                sql += ' ' + tablespace_sql
        # Prevent using [] as params, in the case a literal '%' is used in the definition
        self.execute(sql, params or None)

        if django_version >= (4, 2) and self.connection.features.supports_comments:
            # Add table comment.
            if model._meta.db_table_comment:
                self.alter_db_table_comment(model, None, model._meta.db_table_comment)
            # Add column comments.
            if not self.connection.features.supports_comments_inline:
                for field in model._meta.local_fields:
                    if field.db_comment:
                        field_db_params = field.db_parameters(
                            connection=self.connection
                        )
                        field_type = field_db_params["type"]
                        self.execute(
                            *self._alter_column_comment_sql(
                                model, field, field_type, field.db_comment
                            )
                        )
        # Add any field index and index_together's (deferred as SQLite3 _remake_table needs it)
        self.deferred_sql.extend(self._model_indexes_sql(model))
        self.deferred_sql = list(set(self.deferred_sql))

        # Make M2M tables
        for field in model._meta.local_many_to_many:
            if field.remote_field.through._meta.auto_created:
                self.create_model(field.remote_field.through)

    def _delete_unique_sql(
        self,
        model,
        name,
        condition=None,
        deferrable=None,
        include=None,
        opclasses=None,
        expressions=None,
        nulls_distinct=None,
    ):
        if not self._unique_supported(
            condition=condition,
            deferrable=deferrable,
            include=include,
            expressions=expressions,
            nulls_distinct=nulls_distinct,
        ):
            return None
        if condition or include or opclasses:
            sql = self.sql_delete_index
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM INFORMATION_SCHEMA.CONSTRAINT_COLUMN_USAGE WHERE CONSTRAINT_NAME = '%s'" % name)
                row = cursor.fetchone()
                if row:
                    sql = self.sql_delete_unique
        else:
            sql = self.sql_delete_unique
        return self._delete_constraint_sql(sql, model, name)

    def delete_model(self, model):
        super().delete_model(model)

    def execute(self, sql, params=(), has_result=False):
        """
        Executes the given SQL statement, with optional parameters.
        """
        result = None
        # Don't perform the transactional DDL check if SQL is being collected
        # as it's not going to be executed anyway.
        if not self.collect_sql and self.connection.in_atomic_block and not self.connection.features.can_rollback_ddl:
            raise TransactionManagementError(
                "Executing DDL statements while in a transaction on databases "
                "that can't perform a rollback is prohibited."
            )
        # Account for non-string statement objects.
        sql = str(sql)
        # Log the command we're running, then run it
        logger.debug("%s; (params %r)", sql, params, extra={'params': params, 'sql': sql})
        if self.collect_sql:
            ending = "" if sql.endswith(";") else ";"
            if params is not None:
                self.collected_sql.append((sql % tuple(map(self.quote_value, params))) + ending)
            else:
                self.collected_sql.append(sql + ending)
        else:
            cursor = self.connection.cursor()
            cursor.execute(sql, params)
            if has_result:
                result = cursor.fetchall()
            # the cursor can be closed only when the driver supports opening
            # multiple cursors on a connection because the migration command
            # has already opened a cursor outside this method
            if self.connection.supports_mars:
                cursor.close()
        return result

    def prepare_default(self, value):
        return self.quote_value(value)

    def quote_value(self, value):
        """
        Returns a quoted version of the value so it's safe to use in an SQL
        string. This is not safe against injection from user code; it is
        intended only for use in making SQL scripts or preparing default values
        for particularly tricky backends (defaults are not user-defined, though,
        so this is safe).
        """
        if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
            return "'%s'" % value
        elif isinstance(value, str):
            return "'%s'" % value.replace("'", "''")
        elif isinstance(value, (bytes, bytearray, memoryview)):
            return "0x%s" % force_str(binascii.hexlify(value))
        elif isinstance(value, bool):
            return "1" if value else "0"
        else:
            return str(value)

    def remove_field(self, model, field):
        """
        Removes a field from a model. Usually involves deleting a column,
        but for M2Ms may involve deleting a table.
        """
        # Special-case implicit M2M tables
        if field.many_to_many and field.remote_field.through._meta.auto_created:
            return self.delete_model(field.remote_field.through)
        # It might not actually have a column behind it
        if field.db_parameters(connection=self.connection)['type'] is None:
            return
        # Drop any FK constraints, SQL Server requires explicit deletion
        with self.connection.cursor() as cursor:
            constraints = self.connection.introspection.get_constraints(cursor, model._meta.db_table)
        for name, infodict in constraints.items():
            if field.column in infodict['columns'] and infodict['foreign_key']:
                self.execute(self._delete_constraint_sql(self.sql_delete_fk, model, name))
        # Drop any indexes, SQL Server requires explicit deletion
        for name, infodict in constraints.items():
            if field.column in infodict['columns'] and infodict['index']:
                self.execute(self.sql_delete_index % {
                    "table": self.quote_name(model._meta.db_table),
                    "name": self.quote_name(name),
                })
        # Drop primary key constraint, SQL Server requires explicit deletion
        for name, infodict in constraints.items():
            if field.column in infodict['columns'] and infodict['primary_key']:
                self.execute(self.sql_delete_pk % {
                    "table": self.quote_name(model._meta.db_table),
                    "name": self.quote_name(name),
                })
        # Drop check constraints, SQL Server requires explicit deletion
        for name, infodict in constraints.items():
            if field.column in infodict['columns'] and infodict['check']:
                self.execute(self.sql_delete_check % {
                    "table": self.quote_name(model._meta.db_table),
                    "name": self.quote_name(name),
                })
        # Drop unique constraints, SQL Server requires explicit deletion
        for name, infodict in constraints.items():
            if (field.column in infodict['columns'] and infodict['unique'] and
                    not infodict['primary_key'] and not infodict['index']):
                self.execute(self.sql_delete_unique % {
                    "table": self.quote_name(model._meta.db_table),
                    "name": self.quote_name(name),
                })
        # Drop default constraint, SQL Server requires explicit deletion
        for name, infodict in constraints.items():
            if field.column in infodict['columns'] and infodict['default']:
                self.execute(self.sql_delete_default % {
                    "table": self.quote_name(model._meta.db_table),
                    "name": self.quote_name(name),
                })
        # Delete the column
        sql = self.sql_delete_column % {
            "table": self.quote_name(model._meta.db_table),
            "column": self.quote_name(field.column),
        }
        self.execute(sql)
        # Reset connection if required
        if self.connection.features.connection_persists_old_columns:
            self.connection.close()
        # Remove all deferred statements referencing the deleted column.
        for sql in list(self.deferred_sql):
            if isinstance(sql, Statement) and sql.references_column(model._meta.db_table, field.column):
                self.deferred_sql.remove(sql)

    def add_constraint(self, model, constraint):
        if isinstance(constraint, UniqueConstraint) and constraint.condition:
            self._validate_unique_constraint_condition(constraint.condition, constraint.name)
        super().add_constraint(model, constraint)

    if django_version >= (4, 2):
        def _collate_sql(self, collation, old_collation=None, table_name=None):
            return ' COLLATE ' + collation if collation else ""
    else:
        def _collate_sql(self, collation):
            return ' COLLATE ' + collation

    def _create_index_name(self, table_name, column_names, suffix=""):
        index_name = super()._create_index_name(table_name, column_names, suffix)
        # Check if the db_table specified a user-defined schema
        if('].[' in index_name):
            new_index_name = index_name.replace('[', '').replace(']', '').replace('.', '_')
            return new_index_name
        return index_name

    def _unique_supported(
        self,
        condition=None,
        deferrable=None,
        include=None,
        expressions=None,
        nulls_distinct=None,
    ):
        return (
            (not condition or self.connection.features.supports_partial_indexes)
            and (
                not deferrable
                or self.connection.features.supports_deferrable_unique_constraints
            )
            and (not include or self.connection.features.supports_covering_indexes)
            and (
                not expressions or self.connection.features.supports_expression_indexes
            )
            and (
                nulls_distinct is None
                or self.connection.features.supports_nulls_distinct_unique_constraints
            )
        )
