import psycopg

import frappe
from frappe import _
from frappe.database.postgres.site_roles import CELL_SCHEMA

SITES_TABLE = f"{CELL_SCHEMA}.sites"
DOMAINS_TABLE = f"{CELL_SCHEMA}.domains"
MIGRATIONS_TABLE = f"{CELL_SCHEMA}.migrations"
SITE_NAME_FUNCTION = f"{CELL_SCHEMA}.site_name"


def ensure_site_registry():
	"""As the cell owner. Site roles have no grant on these tables, so a site cannot read them."""
	frappe.db.sql(
		f"CREATE TABLE IF NOT EXISTS {SITES_TABLE} (name text PRIMARY KEY, tenant varchar(140) NOT NULL UNIQUE)"
	)
	# when the scheduler next visits the site; NULL is now
	frappe.db.sql(f"ALTER TABLE {SITES_TABLE} ADD COLUMN IF NOT EXISTS next_event_at timestamptz")
	# when the site last finished a cell migration, so that a stopped run can skip it
	frappe.db.sql(f"ALTER TABLE {SITES_TABLE} ADD COLUMN IF NOT EXISTS migrated_at timestamptz")
	frappe.db.sql(
		f"""CREATE TABLE IF NOT EXISTS {MIGRATIONS_TABLE} (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
		started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz)"""
	)
	frappe.db.sql(f"REVOKE ALL ON {MIGRATIONS_TABLE} FROM PUBLIC")
	frappe.db.sql(
		f"""CREATE TABLE IF NOT EXISTS {DOMAINS_TABLE} (domain text PRIMARY KEY,
		site text NOT NULL REFERENCES {SITES_TABLE} ON DELETE CASCADE)"""
	)
	frappe.db.sql(f"REVOKE ALL ON {SITES_TABLE}, {DOMAINS_TABLE} FROM PUBLIC")
	# names the site of any row: SELECT frappe_cell.site_name(tenant), * FROM "tabError Log"
	frappe.db.sql(
		f"""CREATE OR REPLACE FUNCTION {SITE_NAME_FUNCTION}(site_tenant text) RETURNS text
		LANGUAGE sql STABLE SET search_path = pg_catalog
		AS $$ SELECT name FROM {SITES_TABLE} WHERE tenant = site_tenant $$"""
	)
	frappe.db.sql(f"REVOKE ALL ON FUNCTION {SITE_NAME_FUNCTION}(text) FROM PUBLIC")


def get_directory():
	"""The bench's cell directory, when it has one and the current cell is known."""
	from frappe.cell_directory import get_cell_directory

	return frappe.conf.get("cell") and get_cell_directory(frappe.local.sites_path)


def register_site(site: str, tenant: str):
	"""As the cell owner. The site's own name is its first domain."""
	frappe.db.sql(
		f"INSERT INTO {SITES_TABLE} (name, tenant) VALUES (%s, %s) ON CONFLICT DO NOTHING", (site, tenant)
	)
	frappe.db.sql(
		f"INSERT INTO {DOMAINS_TABLE} (domain, site) VALUES (%s, %s) ON CONFLICT DO NOTHING", (site, site)
	)
	if directory := get_directory():
		directory.add_domain(frappe.conf.cell, site, site)


def unregister_site(tenant: str):
	"""As the cell owner. Its domains go with it."""
	sites = frappe.db.sql(
		f"DELETE FROM {SITES_TABLE} WHERE tenant = %s RETURNING name", (tenant,), pluck=True
	)
	if sites and (directory := get_directory()):
		directory.remove_site(frappe.conf.cell, sites[0])


def add_domain(site: str, domain: str):
	"""As the cell owner."""
	frappe.db.sql(f"INSERT INTO {DOMAINS_TABLE} (domain, site) VALUES (%s, %s)", (domain, site))
	if directory := get_directory():
		directory.add_domain(frappe.conf.cell, site, domain)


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
	if directory := get_directory():
		directory.remove_domain(frappe.conf.cell, domain)


def get_site_domains(site: str) -> list[str]:
	"""As the cell owner. The site's own name comes first."""
	return frappe.db.sql(
		f"SELECT domain FROM {DOMAINS_TABLE} WHERE site = %s ORDER BY domain <> site, domain",
		(site,),
		pluck=True,
	)


def get_scheduled_sites(connection: psycopg.Connection) -> dict[str, bool]:
	"""On a plain owner connection: each site of the cell, and whether the scheduler must visit it now."""
	try:
		rows = connection.execute(
			f"SELECT name, coalesce(next_event_at <= now(), true) FROM {SITES_TABLE}"
		).fetchall()
	except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
		# a cell made before the registry: the scheduler visits its sites on every tick
		return {}
	return dict(rows)


def set_next_event_times(connection: psycopg.Connection, seconds: dict[str, float | None]):
	"""On a plain owner connection. None makes the scheduler visit the site on its next tick."""
	with connection.cursor() as cursor:
		cursor.executemany(
			f"UPDATE {SITES_TABLE} SET next_event_at = now() + make_interval(secs => %s) WHERE name = %s",
			[(site_seconds, site) for site, site_seconds in seconds.items()],
		)


def start_migration(connection: psycopg.Connection, new_run: bool) -> tuple[int, bool]:
	"""On a plain owner connection: the unfinished migration run of the cell, else a new one.
	Returns its id and whether it is resumed."""
	if not new_run and (
		row := connection.execute(
			f"SELECT id FROM {MIGRATIONS_TABLE} WHERE finished_at IS NULL ORDER BY id DESC LIMIT 1"
		).fetchone()
	):
		return row[0], True
	connection.execute(f"UPDATE {MIGRATIONS_TABLE} SET finished_at = now() WHERE finished_at IS NULL")
	return connection.execute(f"INSERT INTO {MIGRATIONS_TABLE} DEFAULT VALUES RETURNING id").fetchone()[
		0
	], False


def get_migrated_sites(connection: psycopg.Connection, migration: int) -> set[str]:
	"""The sites that finished since the run started."""
	return {
		row[0]
		for row in connection.execute(
			f"""SELECT s.name FROM {SITES_TABLE} s, {MIGRATIONS_TABLE} m
			WHERE m.id = %s AND s.migrated_at >= m.started_at""",
			(migration,),
		)
	}


def set_site_migrated(connection: psycopg.Connection, site: str):
	connection.execute(f"UPDATE {SITES_TABLE} SET migrated_at = now() WHERE name = %s", (site,))


def finish_migration(connection: psycopg.Connection, migration: int):
	connection.execute(f"UPDATE {MIGRATIONS_TABLE} SET finished_at = now() WHERE id = %s", (migration,))


def get_domain_site(connection: psycopg.Connection, domain: str) -> str | None:
	"""On a plain owner connection: requests look up a host before any site is set up."""
	try:
		row = connection.execute(f"SELECT site FROM {DOMAINS_TABLE} WHERE domain = %s", (domain,)).fetchone()
	except psycopg.errors.UndefinedTable:
		# a cell made before the registry, which has no domains yet
		return None
	return row[0] if row else None
