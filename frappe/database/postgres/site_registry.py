import psycopg

import frappe
from frappe import _
from frappe.database.postgres.site_roles import CELL_SCHEMA

SITES_TABLE = f"{CELL_SCHEMA}.sites"
DOMAINS_TABLE = f"{CELL_SCHEMA}.domains"


def ensure_site_registry():
	"""As the cell owner. Site roles have no grant on these tables, so a site cannot read them."""
	frappe.db.sql(
		f"CREATE TABLE IF NOT EXISTS {SITES_TABLE} (name text PRIMARY KEY, tenant varchar(140) NOT NULL UNIQUE)"
	)
	frappe.db.sql(
		f"""CREATE TABLE IF NOT EXISTS {DOMAINS_TABLE} (domain text PRIMARY KEY,
		site text NOT NULL REFERENCES {SITES_TABLE} ON DELETE CASCADE)"""
	)
	frappe.db.sql(f"REVOKE ALL ON {SITES_TABLE}, {DOMAINS_TABLE} FROM PUBLIC")


def register_site(site: str, tenant: str):
	"""As the cell owner. The site's own name is its first domain."""
	frappe.db.sql(
		f"INSERT INTO {SITES_TABLE} (name, tenant) VALUES (%s, %s) ON CONFLICT DO NOTHING", (site, tenant)
	)
	frappe.db.sql(
		f"INSERT INTO {DOMAINS_TABLE} (domain, site) VALUES (%s, %s) ON CONFLICT DO NOTHING", (site, site)
	)


def unregister_site(tenant: str):
	"""As the cell owner. Its domains go with it."""
	frappe.db.sql(f"DELETE FROM {SITES_TABLE} WHERE tenant = %s", (tenant,))


def add_domain(site: str, domain: str):
	"""As the cell owner."""
	frappe.db.sql(f"INSERT INTO {DOMAINS_TABLE} (domain, site) VALUES (%s, %s)", (domain, site))


def remove_domain(site: str, domain: str):
	"""As the cell owner. The site's own name stays, because its folder routes it anyway."""
	if domain == site:
		frappe.throw(
			_("{0} is the name of the site, not an added domain").format(domain), title=_("Invalid Domain")
		)
	if not frappe.db.sql(
		f"DELETE FROM {DOMAINS_TABLE} WHERE domain = %s AND site = %s RETURNING domain", (domain, site)
	):
		frappe.throw(_("{0} is not a domain of site {1}").format(domain, site), title=_("Invalid Domain"))


def get_domain_site(connection: psycopg.Connection, domain: str) -> str | None:
	"""On a plain owner connection: requests look up a host before any site is set up."""
	try:
		row = connection.execute(f"SELECT site FROM {DOMAINS_TABLE} WHERE domain = %s", (domain,)).fetchone()
	except psycopg.errors.UndefinedTable:
		# a cell made before the registry, which has no domains yet
		return None
	return row[0] if row else None
