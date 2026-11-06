import secrets

from psycopg import sql

import frappe
from frappe import _

CELL_SCHEMA = "frappe_cell"
ROLE_MAP = f"{CELL_SCHEMA}.site_roles"
TENANT_FUNCTION = f"{CELL_SCHEMA}.site_tenant_for_role"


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
		"GRANT USAGE ON SCHEMA {schema} TO {group}",
		"GRANT EXECUTE ON FUNCTION {function}(name) TO {group}",
		"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {group}",
		"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {group}",
		"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {group}",
		"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE ON SEQUENCES TO {group}",
	]
	for statement in statements:
		frappe.db.sql(
			sql.SQL(statement)
			.format(schema=sql.Identifier(CELL_SCHEMA), group=group, function=sql.SQL(TENANT_FUNCTION))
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


def drop_site_role(role: str):
	"""As the cell owner: drop a site's login role, what it owns, and its mapping row."""
	if not frappe.db.sql(f"DELETE FROM {ROLE_MAP} WHERE role_name = %s RETURNING role_name", (role,)):
		frappe.throw(_("{0} is not the login role of a site").format(role), title=_("Invalid Role"))
	identifier = sql.Identifier(role)
	frappe.db.sql(sql.SQL("DROP OWNED BY {}").format(identifier).as_string())
	frappe.db.sql(sql.SQL("DROP ROLE {}").format(identifier).as_string())


def uses_site_role() -> bool:
	"""New cell sites log in as their own role. Sites made before site roles log in as the cell owner."""
	from frappe.cell import is_multitenant

	return is_multitenant() and frappe.conf.db_user != get_cell_owner()
