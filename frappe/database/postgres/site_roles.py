import secrets

from psycopg import sql

import frappe
from frappe import _

CELL_SCHEMA = "frappe_cell"
ROLE_MAP = f"{CELL_SCHEMA}.site_roles"
TENANT_FUNCTION = f"{CELL_SCHEMA}.site_tenant_for_role"
SHARED_TENANT_PREFIX = "@"
# a policy cannot name the columns of tabDefaultValue: Postgres would refuse to change their types
SHARED_TENANTS_FUNCTION = f"{CELL_SCHEMA}.shared_tenants"


def get_cell_owner() -> str:
	from frappe.cell import Cell

	return Cell(frappe.conf.cell).get_config()["db_user"]


def get_group_role(owner: str) -> str:
	return f"{owner}_sites"


def get_site_role(owner: str, tenant: str) -> str:
	role = f"{owner}_{tenant}"
	if len(role.encode()) > 63:
		frappe.throw(
			_("Role name {0} exceeds the PostgreSQL limit of 63 bytes").format(role),
			title=_("Invalid Role Name"),
		)
	return role


def setup_cell_roles(owner: str):
	"""Run as the cell owner. Safe to repeat when upgrading an existing cell."""
	group = sql.Identifier(get_group_role(owner))
	if not frappe.db.sql("SELECT 1 FROM pg_roles WHERE rolname = %s", (get_group_role(owner),)):
		frappe.db.sql(sql.SQL("CREATE ROLE {} NOLOGIN").format(group).as_string())
	statements = [
		f"CREATE SCHEMA IF NOT EXISTS {CELL_SCHEMA}",
		f"REVOKE ALL ON SCHEMA {CELL_SCHEMA} FROM PUBLIC",
		f"""CREATE TABLE IF NOT EXISTS {ROLE_MAP} (
			role_name name PRIMARY KEY, tenant varchar(140) NOT NULL UNIQUE)""",
		f"REVOKE ALL ON {ROLE_MAP} FROM PUBLIC",
		# the caller's role comes in as an argument: inside SECURITY DEFINER, current_user is the owner
		f"""CREATE OR REPLACE FUNCTION {TENANT_FUNCTION}(role name) RETURNS varchar
			LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog
			AS $$ SELECT tenant FROM {ROLE_MAP} WHERE role_name = role $$""",
		f"REVOKE ALL ON FUNCTION {TENANT_FUNCTION}(name) FROM PUBLIC",
		# the tenants of the shared rows that the current site reads: frappe, and its installed apps
		f"""CREATE OR REPLACE FUNCTION {SHARED_TENANTS_FUNCTION}() RETURNS text[]
			LANGUAGE sql STABLE SET search_path = pg_catalog
			AS $$ SELECT ARRAY(SELECT '{SHARED_TENANT_PREFIX}' || jsonb_array_elements_text(defvalue::jsonb)
			FROM public."tabDefaultValue" WHERE parent = '__global' AND defkey = 'installed_apps')
			|| '{SHARED_TENANT_PREFIX}frappe'::text $$""",
		f"REVOKE ALL ON FUNCTION {SHARED_TENANTS_FUNCTION}() FROM PUBLIC",
		"GRANT USAGE ON SCHEMA {schema} TO {group}",
		"GRANT EXECUTE ON FUNCTION {function}(name) TO {group}",
		"GRANT EXECUTE ON FUNCTION {shared_tenants}() TO {group}",
		"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {group}",
		"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {group}",
		"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {group}",
		"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE ON SEQUENCES TO {group}",
	]
	for statement in statements:
		frappe.db.sql(
			sql.SQL(statement)
			.format(
				schema=sql.Identifier(CELL_SCHEMA),
				group=group,
				function=sql.SQL(TENANT_FUNCTION),
				shared_tenants=sql.SQL(SHARED_TENANTS_FUNCTION),
			)
			.as_string()
		)


def create_site_role(owner: str, tenant: str, site_schema: str) -> tuple[str, str]:
	"""As the cell owner: a login role for one site, its mapping row and its site schema."""
	role, password = get_site_role(owner, tenant), secrets.token_urlsafe(24)
	identifier = sql.Identifier(role)
	frappe.db.sql(
		sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}")
		.format(identifier, sql.Literal(password))
		.as_string()
	)
	frappe.db.sql(
		sql.SQL("GRANT {} TO {} WITH INHERIT TRUE, SET FALSE")
		.format(sql.Identifier(get_group_role(owner)), identifier)
		.as_string()
	)
	frappe.db.sql(
		sql.SQL("GRANT {} TO {} WITH INHERIT TRUE, SET FALSE")
		.format(identifier, sql.Identifier(owner))
		.as_string()
	)
	frappe.db.sql(f"INSERT INTO {ROLE_MAP} (role_name, tenant) VALUES (%s, %s)", (role, tenant))
	schema = sql.Identifier(site_schema)
	frappe.db.sql(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(schema).as_string())
	frappe.db.sql(sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(schema, identifier).as_string())
	return role, password


def check_site_role(role: str):
	"""Refuse a role without a mapping row, such as the cell owner."""
	if not frappe.db.sql(f"SELECT 1 FROM {ROLE_MAP} WHERE role_name = %s", (role,)):
		frappe.throw(_("{0} is not the login role of a site").format(role), title=_("Invalid Role"))


def drop_site_role(role: str):
	"""As the cell owner: drop a site's login role, what it owns, and its mapping row."""
	check_site_role(role)
	frappe.db.sql(f"DELETE FROM {ROLE_MAP} WHERE role_name = %s", (role,))
	identifier = sql.Identifier(role)
	frappe.db.sql(sql.SQL("DROP OWNED BY {}").format(identifier).as_string())
	frappe.db.sql(sql.SQL("DROP ROLE {}").format(identifier).as_string())


def set_site_role_login(role: str, can_login: bool):
	"""As the cell owner. Sessions end after the commit, so that a reconnect is refused."""
	check_site_role(role)
	login = sql.SQL("LOGIN" if can_login else "NOLOGIN")
	frappe.db.sql(sql.SQL("ALTER ROLE {} {}").format(sql.Identifier(role), login).as_string())
	if not can_login:
		frappe.db.commit()
		frappe.db.sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", (role,))


def is_site_suspended() -> bool:
	"""Opens an owner connection: a suspended site's own role cannot log in to check."""
	from frappe.cell import owner_connection

	if not uses_site_role():
		return False
	with owner_connection():
		return bool(
			frappe.db.sql(
				"SELECT 1 FROM pg_roles WHERE rolname = %s AND NOT rolcanlogin", (frappe.conf.db_user,)
			)
		)


def uses_site_role() -> bool:
	"""New cell sites log in as their own role. Sites made before site roles log in as the cell owner."""
	from frappe.cell import is_multitenant

	return is_multitenant() and frappe.conf.db_user != get_cell_owner()
