import re

from psycopg import sql

import frappe
from frappe.database.postgres.custom_values import CUSTOM_COLUMN
from frappe.database.postgres.site_roles import CELL_SCHEMA, TENANT_FUNCTION, get_cell_owner, get_group_role

TENANT_COLUMN = "tenant"
TENANT_SETTING = "frappe.tenant"
POLICY_NAME = "tenant_isolation"
# current_setting raises when the setting is missing, so a query without a site fails closed
OWNER_TENANT_EXPRESSION = f"current_setting('{TENANT_SETTING}'::text)"
TENANT_EXPRESSION = (
	f"COALESCE({TENANT_FUNCTION}(CURRENT_USER), ({OWNER_TENANT_EXPRESSION})::character varying)"
)
# as a subquery the setting is read once for each query, not once for each row a scan filters
POLICY_CONDITION = f"{TENANT_COLUMN} = (SELECT {OWNER_TENANT_EXPRESSION})"
SITE_POLICY_NAME = "site_rows"
# the function takes a name, so its result has collation C, which no tenant index can serve.
# Written as Postgres prints it, so that a cell with an older condition gets this one.
SITE_POLICY_CONDITION = (
	f"(({TENANT_COLUMN})::text = ((( SELECT {TENANT_FUNCTION}(CURRENT_USER) AS site_tenant_for_role))::text "
	'COLLATE "default"))'
)
# standard DocType rows are stored once for each app, with tenant '@<app>', and the sites of the cell read them
META_TABLES = frozenset(
	("tabDocType", "tabDocField", "tabDocPerm", "tabDocType Action", "tabDocType Link", "tabDocType State")
)
SHARED_TENANT_PREFIX = "@"
META_TENANT_SETTING = "frappe.meta_tenant"
META_TENANT_EXPRESSION = f"NULLIF(current_setting('{META_TENANT_SETTING}'::text, true), ''::text)"
# a site role's own tenant, else the app whose shared rows install and migrate write, else the owner's site
OWN_TENANT_EXPRESSION = (
	f"COALESCE({TENANT_FUNCTION}(CURRENT_USER), ({META_TENANT_EXPRESSION})::character varying, "
	f"({OWNER_TENANT_EXPRESSION})::character varying)"
)
# a policy cannot name the columns of tabDefaultValue: Postgres would refuse to change their types
META_TENANTS_FUNCTION = f"{CELL_SCHEMA}.meta_tenants"
# one condition for reads, so that the primary key, which starts with tenant, still finds a row
META_POLICY_NAME = "meta_rows"
META_READ_CONDITION = f"{TENANT_COLUMN}::text = ANY ((SELECT {META_TENANTS_FUNCTION}())::text[])"
OWN_TENANT_CONDITION = f"{TENANT_COLUMN} = (SELECT {OWN_TENANT_EXPRESSION})"
# a trigger and not a policy: a policy would hide shared rows from UPDATE and DELETE, which then change nothing
META_GUARD_FUNCTION = f"{CELL_SCHEMA}.refuse_shared_meta_change"
META_GUARD_TRIGGER = "refuse_shared_meta_change"
INDEX_COLUMNS_PATTERN = re.compile(r"(USING \w+ \()")
SITE_SCHEMA_PREFIX = "t_"


def get_shared_tenant(app: str) -> str:
	return f"{SHARED_TENANT_PREFIX}{app}"


def get_site_schema(tenant: str | None = None) -> str:
	"""The schema for the current site's custom DocType tables. `search_path` puts it after `public`."""
	return f"{SITE_SCHEMA_PREFIX}{tenant or frappe.conf.tenant}"


class TenantTable:
	"""Give a table the multi-tenant shape: a tenant column, tenant-first keys and row-level security."""

	def __init__(self, table_name: str):
		self.table_name = table_name

	@property
	def quoted_name(self) -> str:
		return f'"{self.table_name}"'

	@property
	def is_meta_table(self) -> bool:
		return self.table_name in META_TABLES

	@property
	def tenant_default(self) -> str:
		return OWN_TENANT_EXPRESSION if self.is_meta_table else TENANT_EXPRESSION

	def ensure(self):
		self.add_tenant_column()
		self.add_custom_column()
		self.prefix_primary_key()
		self.prefix_unique_constraints()
		self.prefix_indexes()
		self.enable_row_level_security()

	def add_tenant_column(self):
		if self.has_tenant_column:
			return
		# separate steps: ADD COLUMN would evaluate the default once, for existing rows, with no site set
		frappe.db.sql(f"ALTER TABLE {self.quoted_name} ADD COLUMN IF NOT EXISTS {TENANT_COLUMN} varchar(140)")
		frappe.db.sql(
			f"ALTER TABLE {self.quoted_name} ALTER COLUMN {TENANT_COLUMN} SET DEFAULT {self.tenant_default}, "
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

	def prefix_indexes(self):
		"""Btree indexes that no constraint owns, such as the ones Frappe makes for indexed or unique fields."""
		for name, definition, first_column in self.get_indexes():
			if first_column != TENANT_COLUMN:
				frappe.db.sql(f'DROP INDEX "{name}"')
				frappe.db.sql(INDEX_COLUMNS_PATTERN.sub(rf"\1{TENANT_COLUMN}, ", definition, count=1))

	def enable_row_level_security(self):
		if not self.has_forced_row_level_security:
			frappe.db.sql(f"ALTER TABLE {self.quoted_name} ENABLE ROW LEVEL SECURITY")
			frappe.db.sql(f"ALTER TABLE {self.quoted_name} FORCE ROW LEVEL SECURITY")
		owner = get_cell_owner() if frappe.conf.get("cell") else frappe.db.user
		group = get_group_role(owner)
		if self.is_meta_table:
			self.enable_meta_policies([owner, group])
			return
		self.ensure_policy(POLICY_NAME, [owner], POLICY_CONDITION, check=POLICY_CONDITION)
		self.ensure_policy(
			SITE_POLICY_NAME,
			[group],
			SITE_POLICY_CONDITION,
			check=SITE_POLICY_CONDITION,
			is_condition_printed=True,
		)

	def enable_meta_policies(self, roles: list[str]):
		for name in set(self.get_policy_names()) - {META_POLICY_NAME}:
			frappe.db.sql(
				sql.SQL("DROP POLICY {} ON {}")
				.format(sql.Identifier(name), sql.Identifier(self.table_name))
				.as_string()
			)
		self.ensure_policy(META_POLICY_NAME, roles, META_READ_CONDITION, check=OWN_TENANT_CONDITION)
		if not frappe.db.sql(
			"SELECT 1 FROM pg_trigger WHERE tgrelid = to_regclass(%s) AND tgname = %s",
			(self.quoted_name, META_GUARD_TRIGGER),
		):
			frappe.db.sql(
				sql.SQL("CREATE TRIGGER {} BEFORE UPDATE OR DELETE ON {} FOR EACH ROW EXECUTE FUNCTION {}()")
				.format(
					sql.Identifier(META_GUARD_TRIGGER),
					sql.Identifier(self.table_name),
					sql.SQL(META_GUARD_FUNCTION),
				)
				.as_string()
			)

	def ensure_policy(
		self,
		name: str,
		roles: list[str],
		condition: str,
		command: str = "ALL",
		check: str | None = None,
		is_condition_printed: bool = False,
	):
		"""`is_condition_printed`: `condition` is written as Postgres prints it, so a policy with another
		condition is made again."""
		if self.has_policy(name, roles, condition if is_condition_printed else None):
			return
		frappe.db.sql(f'DROP POLICY IF EXISTS "{name}" ON {self.quoted_name}')
		frappe.db.sql(
			sql.SQL("CREATE POLICY {} ON {} FOR {} TO {} USING ({}){}")
			.format(
				sql.Identifier(name),
				sql.Identifier(self.table_name),
				sql.SQL(command),
				sql.SQL(", ").join(map(sql.Identifier, roles)),
				sql.SQL(condition),
				sql.SQL(" WITH CHECK ({})").format(sql.SQL(check)) if check else sql.SQL(""),
			)
			.as_string()
		)

	def get_policy_names(self) -> list[str]:
		return frappe.db.sql(
			"SELECT polname FROM pg_policy WHERE polrelid = to_regclass(%s)", (self.quoted_name,), pluck=True
		)

	@property
	def has_tenant_column(self) -> bool:
		"""The column with its default and NOT NULL, so that a sync with nothing to change runs no DDL."""
		return bool(
			frappe.db.sql(
				"""SELECT 1 FROM pg_attribute a JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
				WHERE a.attrelid = to_regclass(%s) AND a.attname = %s AND a.attnotnull
				AND pg_get_expr(d.adbin, d.adrelid) = %s""",
				(self.quoted_name, TENANT_COLUMN, self.tenant_default),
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

	def has_policy(self, name: str, roles: list[str] | None = None, condition: str | None = None) -> bool:
		policy = frappe.db.sql(
			"""SELECT ARRAY(SELECT rolname::text FROM pg_roles WHERE oid = ANY(polroles) ORDER BY rolname),
			pg_get_expr(polqual, polrelid)
			FROM pg_policy WHERE polrelid = to_regclass(%s) AND polname = %s""",
			(self.quoted_name, name),
		)
		if not policy:
			return False
		policy_roles, policy_condition = policy[0]
		return (roles is None or policy_roles == sorted(roles)) and (
			condition is None or policy_condition == condition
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

	def get_indexes(self) -> list[tuple[str, str, str | None]]:
		return frappe.db.sql(
			"""SELECT ic.relname, pg_get_indexdef(i.indexrelid), a.attname
			FROM pg_index i
			JOIN pg_class ic ON ic.oid = i.indexrelid
			JOIN pg_am am ON am.oid = ic.relam AND am.amname = 'btree'
			LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
			LEFT JOIN pg_constraint c ON c.conindid = i.indexrelid
			WHERE i.indrelid = to_regclass(%s) AND c.oid IS NULL""",
			(self.quoted_name,),
		)

	@property
	def meta_conditions(self) -> sql.Composable:
		"""Rows of a standard DocType: the DocType itself, or its children that came from the app file."""
		conditions = [sql.SQL("t.custom = 0")] if self.has_column("custom") else []
		if self.table_name != "tabDocType":
			conditions.append(sql.SQL("t.parenttype = 'DocType'"))
		return sql.SQL(" AND ").join(conditions)

	@property
	def doctype_column(self) -> sql.Identifier:
		return sql.Identifier("t", "name" if self.table_name == "tabDocType" else "parent")

	def copy_to_shared_rows(self):
		columns = frappe.db.sql(
			"""SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(%s)
			AND attnum > 0 AND NOT attisdropped AND attname <> %s ORDER BY attnum""",
			(self.quoted_name, TENANT_COLUMN),
			pluck=True,
		)
		frappe.db.sql(
			sql.SQL(
				"INSERT INTO {table} ({tenant}, {columns}) SELECT s.shared_tenant, {source_columns} "
				"FROM {table} t JOIN shared_source s ON t.{tenant} = s.source AND {doctype} = s.name "
				"WHERE {conditions}"
			)
			.format(
				table=sql.Identifier(self.table_name),
				tenant=sql.Identifier(TENANT_COLUMN),
				columns=sql.SQL(", ").join(map(sql.Identifier, columns)),
				source_columns=sql.SQL(", ").join(sql.Identifier("t", column) for column in columns),
				doctype=self.doctype_column,
				conditions=self.meta_conditions,
			)
			.as_string()
		)

	def delete_site_copies(self):
		frappe.db.sql(
			sql.SQL(
				"DELETE FROM {table} t WHERE t.{tenant} NOT LIKE %s AND {conditions} AND {doctype} IN "
				'(SELECT name FROM "tabDocType" WHERE {tenant} LIKE %s)'
			)
			.format(
				table=sql.Identifier(self.table_name),
				tenant=sql.Identifier(TENANT_COLUMN),
				doctype=self.doctype_column,
				conditions=self.meta_conditions,
			)
			.as_string(),
			(f"{SHARED_TENANT_PREFIX}%",) * 2,
		)

	@staticmethod
	def get_column_list(columns: list[str]) -> str:
		return ", ".join(f'"{column}"' for column in [TENANT_COLUMN, *columns])


def ensure_meta_tenants_function(owner: str):
	"""The tenants whose meta rows the session reads: its own, frappe's, and its installed apps'."""
	frappe.db.sql(
		f"""CREATE OR REPLACE FUNCTION {META_TENANTS_FUNCTION}() RETURNS text[]
		LANGUAGE sql STABLE SET search_path = pg_catalog
		AS $$ SELECT ARRAY[({OWN_TENANT_EXPRESSION})::text, '{get_shared_tenant("frappe")}']
		|| ARRAY(SELECT '{SHARED_TENANT_PREFIX}' || jsonb_array_elements_text(defvalue::jsonb)
		FROM public."tabDefaultValue" WHERE parent = '__global' AND defkey = 'installed_apps') $$"""
	)
	frappe.db.sql(f"REVOKE ALL ON FUNCTION {META_TENANTS_FUNCTION}() FROM PUBLIC")
	frappe.db.sql(
		sql.SQL("GRANT EXECUTE ON FUNCTION {}() TO {}")
		.format(sql.SQL(META_TENANTS_FUNCTION), sql.Identifier(get_group_role(owner)))
		.as_string()
	)


def ensure_meta_guard_function():
	"""Refuse a change to another tenant's meta row, with an error that names the DocType. Superusers skip it,
	as they skip row-level security."""
	frappe.db.sql(
		f"""CREATE OR REPLACE FUNCTION {META_GUARD_FUNCTION}() RETURNS trigger
		LANGUAGE plpgsql SET search_path = pg_catalog
		AS $$
		BEGIN
			IF NOT (SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user) THEN
				IF OLD.{TENANT_COLUMN}::text IS DISTINCT FROM ({OWN_TENANT_EXPRESSION})::text THEN
					RAISE EXCEPTION USING ERRCODE = 'insufficient_privilege',
						MESSAGE = 'A site cannot change the standard DocType '
							|| COALESCE(to_jsonb(OLD) ->> 'parent', OLD.name) || ': app '
							|| substr(OLD.{TENANT_COLUMN}, 2) || ' owns its rows in ' || TG_TABLE_NAME,
						HINT = 'Change the DocType in its app and run migrate, or use Customize Form.';
				END IF;
			END IF;
			IF TG_OP = 'DELETE' THEN
				RETURN OLD;
			END IF;
			RETURN NEW;
		END $$"""
	)


def ensure_tenant_tables(table_names: list[str] | None = None):
	"""Bring the given tables, or every table in the schema, into the multi-tenant shape."""
	ensure_meta_tenants_function(get_cell_owner() if frappe.conf.get("cell") else frappe.db.user)
	ensure_meta_guard_function()
	for table_name in table_names or frappe.db.get_tables(cached=False):
		TenantTable(table_name).ensure()


def ensure_site_schema_policies():
	"""Bring the policies of the tables in every site schema up to date. ensure_tenant_tables sees only
	the shared tables. The cell owner can change these tables: it is a member of each site role."""
	search_path = frappe.db.sql("SHOW search_path")[0][0]
	tables = frappe.db.sql(
		"""SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
		WHERE n.nspname LIKE %s AND c.relkind IN ('r', 'p') ORDER BY n.nspname""",
		(SITE_SCHEMA_PREFIX.replace("_", "\\_") + "%",),
	)
	try:
		for schema, table_name in tables:
			frappe.db.sql(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)).as_string())
			TenantTable(table_name).enable_row_level_security()
	finally:
		frappe.db.sql(f"SET search_path TO {search_path}")


def delete_tenant(tenant: str):
	"""Delete the tenant's rows in every shared table, and its site schema."""
	tables = frappe.db.sql(
		"""SELECT c.relname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
		WHERE c.relnamespace = to_regnamespace(%s) AND c.relkind IN ('r', 'p')
		AND a.attname = %s AND NOT a.attisdropped""",
		(frappe.db.db_schema, TENANT_COLUMN),
		pluck=True,
	)
	for table in tables:
		frappe.db.sql(
			sql.SQL("DELETE FROM {} WHERE {} = %s")
			.format(sql.Identifier(table), sql.Identifier(TENANT_COLUMN))
			.as_string(),
			(tenant,),
		)
	frappe.db.sql(
		sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE")
		.format(sql.Identifier(get_site_schema(tenant)))
		.as_string()
	)


def move_meta_to_shared_rows() -> int:
	"""As a superuser: replace the sites' copies of standard DocType rows with the rows of each app,
	taken from the newest copy. A DocType whose module has no Module Def keeps its copies."""
	shared = f"{SHARED_TENANT_PREFIX}%"
	frappe.db.sql(
		"""CREATE TEMP TABLE shared_source ON COMMIT DROP AS
		SELECT DISTINCT ON (d.name) d.tenant AS source, d.name, %s || m.app_name AS shared_tenant
		FROM "tabDocType" d JOIN "tabModule Def" m ON m.tenant = d.tenant AND m.name = d.module
		WHERE d.custom = 0 AND d.tenant NOT LIKE %s
		AND NOT EXISTS (SELECT 1 FROM "tabDocType" s WHERE s.name = d.name AND s.tenant LIKE %s)
		ORDER BY d.name, d.modified DESC""",
		(SHARED_TENANT_PREFIX, shared, shared),
	)
	tables = [TenantTable(table_name) for table_name in sorted(META_TABLES)]
	for table in tables:
		table.copy_to_shared_rows()
	for table in tables:
		table.delete_site_copies()
	return frappe.db.sql("SELECT count(*) FROM shared_source")[0][0]
