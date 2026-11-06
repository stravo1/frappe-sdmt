import json

from pypika.queries import Table
from pypika.terms import Field, Term
from pypika.utils import format_alias_sql, format_quotes, ignore_copy

import frappe
from frappe.cell import is_multitenant

CUSTOM_COLUMN = "_custom"
CACHE_KEY = "custom_value_fields"


def get_custom_value_fields(doctype: str) -> dict[str, dict]:
	"""Custom Fields that a cell keeps in the `_custom` JSONB column of a standard DocType's shared table,
	by fieldname. A real column would appear for every site of the cell (ADR 0004)."""
	if not is_multitenant():
		return {}
	fields = frappe.client_cache.get_value(CACHE_KEY)
	if fields is None:
		fields = load_custom_value_fields()
		frappe.client_cache.set_value(CACHE_KEY, fields)
	return fields.get(doctype, {})


def load_custom_value_fields() -> dict[str, dict[str, dict]]:
	from frappe.database.schema import get_definition
	from frappe.model import data_fieldtypes, table_fields

	if not frappe.db.table_exists("Custom Field"):
		return {}
	rows = frappe.db.sql(
		"""SELECT cf.dt, cf.fieldname, cf.fieldtype, cf.length, cf.precision
		FROM "tabCustom Field" cf JOIN "tabDocType" d ON d.name = cf.dt
		WHERE d.custom = 0 AND d.issingle = 0 AND d.is_virtual = 0 AND cf.fieldtype IN %s""",
		(tuple(set(data_fieldtypes) - set(table_fields)),),
		as_dict=True,
	)
	fields = {}
	for row in rows:
		definition = get_definition(row.fieldtype, row.precision, row.length)
		fields.setdefault(row.dt, {})[row.fieldname] = {"fieldtype": row.fieldtype, "definition": definition}
	return fields


def clear_custom_value_fields_cache():
	frappe.client_cache.delete_value(CACHE_KEY)


class CustomValueField(Field):
	"""A Custom Field of a shared table. It reads its key in `_custom`, cast to the field's column type."""

	def __init__(self, name: str, table: Table, definition: str):
		super().__init__(name, table=table)
		self.definition = definition

	def get_sql(self, **kwargs) -> str:
		with_alias = kwargs.pop("with_alias", False)
		with_namespace = kwargs.pop("with_namespace", False)
		quote_char = kwargs.pop("quote_char", None)
		column = format_quotes(CUSTOM_COLUMN, quote_char)
		if self.table and (with_namespace or self.table.alias):
			column = f"{format_quotes(self.table.get_table_name(), quote_char)}.{column}"
		key = self.name.replace("'", "''")
		value = f"({column}->>'{key}')"
		# ->> gives text: a cast to varchar or text only hides the expression from an index on it
		sql = (
			value
			if self.definition.startswith(("varchar", "text", "longtext"))
			else f"CAST({value} AS {self.definition})"
		)
		if with_alias:
			return format_alias_sql(sql, self.alias or self.name, quote_char=quote_char, **kwargs)
		return sql


class CustomValueTable(Table):
	"""The table of a standard DocType that has Custom Fields in `_custom`."""

	def __init__(self, name: str, doctype: str, *args, **kwargs):
		super().__init__(name, *args, **kwargs)
		self.doctype = doctype

	def get_field(self, name: str) -> Field:
		if field := get_custom_value_fields(self.doctype).get(name):
			return CustomValueField(name, table=self, definition=field["definition"])
		return Field(name, table=self)

	# frappe.query_builder patches Selectable the same way, with Field instead of get_field
	__getattr__ = ignore_copy(get_field)
	__getitem__ = ignore_copy(get_field)


def get_custom_values_set_sql(updates: list[tuple[Field, Term]], **kwargs) -> str:
	"""`_custom = _custom || jsonb_build_object(...)` for the Custom Field updates of one UPDATE.
	It sets their keys and keeps the others. Values are stored as text; reads cast them back."""
	column = format_quotes(CUSTOM_COLUMN, kwargs.get("quote_char"))
	pairs = ", ".join(
		f"'{field.name.replace(chr(39), chr(39) * 2)}', CAST({value.get_sql(**kwargs)} AS text)"
		for field, value in updates
	)
	return f"{column}={column} || jsonb_build_object({pairs})"


def pack_custom_values(doctype: str, row: dict) -> dict:
	"""Move the values of Custom Fields that live in `_custom` into it, for an INSERT or UPDATE."""
	fields = get_custom_value_fields(doctype)
	if not fields:
		return row
	values = {name: row.pop(name) for name in fields if name in row}
	row[CUSTOM_COLUMN] = json.dumps(values, default=str)
	return row


def unpack_custom_values(doctype: str, row: dict) -> dict:
	"""Turn the `_custom` column of a row read with SELECT * into fields, with their Custom Field types."""
	from frappe.utils.data import cast

	values = row.pop(CUSTOM_COLUMN)
	if isinstance(values, str):
		values = json.loads(values)
	for name, field in get_custom_value_fields(doctype).items():
		value = values.get(name)
		row[name] = None if value is None else cast(field["fieldtype"], value)
	return row


def rename_custom_value(doctype: str, old_fieldname: str, new_fieldname: str):
	"""Rename a Custom Field's key in `_custom`. Row-level security limits it to the site's rows."""
	frappe.db.sql(
		f"""UPDATE `tab{doctype}`
		SET "{CUSTOM_COLUMN}" = ("{CUSTOM_COLUMN}" - %(old)s)
			|| jsonb_build_object(CAST(%(new)s AS text), "{CUSTOM_COLUMN}" -> %(old)s)
		WHERE "{CUSTOM_COLUMN}" -> %(old)s IS NOT NULL""",
		{"old": old_fieldname, "new": new_fieldname},
	)
