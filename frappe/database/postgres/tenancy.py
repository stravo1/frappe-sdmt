import re

import frappe
from frappe.database.postgres.custom_values import CUSTOM_COLUMN

TENANT_COLUMN = "tenant"
TENANT_SETTING = "frappe.tenant"
POLICY_NAME = "tenant_isolation"
# current_setting raises when the setting is missing, so a query without a site fails closed
TENANT_EXPRESSION = f"current_setting('{TENANT_SETTING}')"
# as a subquery the setting is read once for each query, not once for each row a scan filters
POLICY_CONDITION = f"{TENANT_COLUMN} = (SELECT {TENANT_EXPRESSION})"
INDEX_COLUMNS_PATTERN = re.compile(r"(USING \w+ \()")
SITE_SCHEMA_PREFIX = "t_"


def get_site_schema() -> str:
	"""The schema for the current site's custom DocType tables. `search_path` puts it after `public`."""
	return f"{SITE_SCHEMA_PREFIX}{frappe.conf.tenant}"


class TenantTable:
	"""Give a table the multi-tenant shape: a tenant column, tenant-first keys and row-level security."""

	def __init__(self, table_name: str):
		self.table_name = table_name

	@property
	def quoted_name(self) -> str:
		return f'"{self.table_name}"'

	def ensure(self):
		self.add_tenant_column()
		self.add_custom_column()
		self.prefix_primary_key()
		self.prefix_unique_constraints()
		self.prefix_unique_indexes()
		self.enable_row_level_security()

	def add_tenant_column(self):
		if self.has_tenant_column:
			return
		# separate steps: ADD COLUMN would evaluate the default once, for existing rows, with no site set
		frappe.db.sql(f"ALTER TABLE {self.quoted_name} ADD COLUMN IF NOT EXISTS {TENANT_COLUMN} varchar(140)")
		frappe.db.sql(
			f"ALTER TABLE {self.quoted_name} ALTER COLUMN {TENANT_COLUMN} SET DEFAULT {TENANT_EXPRESSION}, "
			f"ALTER COLUMN {TENANT_COLUMN} SET NOT NULL"
		)

	def add_custom_column(self):
		"""Custom Fields of a shared table are keys in `_custom`. A site schema table has real columns."""
		if self.is_in_site_schema or self.has_column(CUSTOM_COLUMN):
			return
		frappe.db.sql(
			f"ALTER TABLE {self.quoted_name} ADD COLUMN IF NOT EXISTS {CUSTOM_COLUMN} jsonb NOT NULL DEFAULT '{{}}'"
		)

	@property
	def is_in_site_schema(self) -> bool:
		return bool(
			frappe.db.sql(
				"SELECT 1 FROM pg_class WHERE oid = to_regclass(%s) AND relnamespace::regnamespace::text LIKE %s",
				(self.quoted_name, SITE_SCHEMA_PREFIX.replace("_", "\\_") + "%"),
			)
		)

	def has_column(self, column: str) -> bool:
		return bool(
			frappe.db.sql(
				"SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass(%s) AND attname = %s AND NOT attisdropped",
				(self.quoted_name, column),
			)
		)

	def prefix_primary_key(self):
		for name, columns in self.get_constraints("p"):
			if columns[0] != TENANT_COLUMN:
				frappe.db.sql(
					f'ALTER TABLE {self.quoted_name} DROP CONSTRAINT "{name}", '
					f'ADD CONSTRAINT "{name}" PRIMARY KEY ({self.get_column_list(columns)})'
				)

	def prefix_unique_constraints(self):
		for name, columns in self.get_constraints("u"):
			if columns[0] != TENANT_COLUMN:
				frappe.db.sql(
					f'ALTER TABLE {self.quoted_name} DROP CONSTRAINT "{name}", '
					f'ADD CONSTRAINT "{name}" UNIQUE ({self.get_column_list(columns)})'
				)

	def prefix_unique_indexes(self):
		"""Unique indexes that no constraint owns, such as the ones Frappe makes for unique fields."""
		for name, definition, first_column in self.get_unique_indexes():
			if first_column != TENANT_COLUMN:
				frappe.db.sql(f'DROP INDEX "{name}"')
				frappe.db.sql(INDEX_COLUMNS_PATTERN.sub(rf"\1{TENANT_COLUMN}, ", definition, count=1))

	def enable_row_level_security(self):
		if not self.has_forced_row_level_security:
			frappe.db.sql(f"ALTER TABLE {self.quoted_name} ENABLE ROW LEVEL SECURITY")
			# FORCE applies the policy to the table owner too, which is the role sites connect as
			frappe.db.sql(f"ALTER TABLE {self.quoted_name} FORCE ROW LEVEL SECURITY")
		if not self.has_policy:
			frappe.db.sql(
				f'CREATE POLICY "{POLICY_NAME}" ON {self.quoted_name} '
				f"USING ({POLICY_CONDITION}) WITH CHECK ({POLICY_CONDITION})"
			)

	@property
	def has_tenant_column(self) -> bool:
		"""The column with its default and NOT NULL, so that a sync with nothing to change runs no DDL."""
		return bool(
			frappe.db.sql(
				"""SELECT 1 FROM pg_attribute a JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
				WHERE a.attrelid = to_regclass(%s) AND a.attname = %s AND a.attnotnull""",
				(self.quoted_name, TENANT_COLUMN),
			)
		)

	@property
	def has_forced_row_level_security(self) -> bool:
		return bool(
			frappe.db.sql(
				"SELECT 1 FROM pg_class WHERE oid = to_regclass(%s) AND relrowsecurity AND relforcerowsecurity",
				(self.quoted_name,),
			)
		)

	@property
	def has_policy(self) -> bool:
		return bool(
			frappe.db.sql(
				"SELECT 1 FROM pg_policy WHERE polrelid = to_regclass(%s) AND polname = %s",
				(self.quoted_name, POLICY_NAME),
			)
		)

	def get_constraints(self, kind: str) -> list[tuple[str, list[str]]]:
		rows = frappe.db.sql(
			"""SELECT c.conname, array_agg(a.attname ORDER BY k.position)
			FROM pg_constraint c
			CROSS JOIN unnest(c.conkey) WITH ORDINALITY AS k(attnum, position)
			JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
			WHERE c.conrelid = to_regclass(%s) AND c.contype = %s
			GROUP BY c.conname""",
			(self.quoted_name, kind),
		)
		return [(name, list(columns)) for name, columns in rows]

	def get_unique_indexes(self) -> list[tuple[str, str, str | None]]:
		return frappe.db.sql(
			"""SELECT ic.relname, pg_get_indexdef(i.indexrelid), a.attname
			FROM pg_index i
			JOIN pg_class ic ON ic.oid = i.indexrelid
			LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
			LEFT JOIN pg_constraint c ON c.conindid = i.indexrelid
			WHERE i.indrelid = to_regclass(%s) AND i.indisunique AND c.oid IS NULL""",
			(self.quoted_name,),
		)

	@staticmethod
	def get_column_list(columns: list[str]) -> str:
		return ", ".join(f'"{column}"' for column in [TENANT_COLUMN, *columns])


def ensure_tenant_tables(table_names: list[str] | None = None):
	"""Bring the given tables, or every table in the schema, into the multi-tenant shape."""
	for table_name in table_names or frappe.db.get_tables(cached=False):
		TenantTable(table_name).ensure()
