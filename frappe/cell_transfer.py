import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from contextlib import contextmanager

from psycopg import sql

import frappe
from frappe import _
from frappe.cell import Cell, find_domain_site, owner_connection, set_site_suspended, shared_meta

MANIFEST_FILE = "manifest.json"
ROWS_FOLDER = "rows"
SITE_SCHEMA_FILE = "site_schema.sql"
FILES_ARCHIVE = "files.tar.gz"
FILE_FOLDERS = ("public/files", "private/files")
# the cell that a site moves into gives it these
CELL_KEYS = ("cell", "db_user", "db_password")
IMPORT_TABLE = "cell_site_import"
# pg_dump's first statement; a cell revokes set_config, and SET does the same for any role
DUMP_SEARCH_PATH = "SELECT pg_catalog.set_config('search_path', '', false);\n"


class SiteArchive:
	"""A cell site in a folder: a CSV file of its rows for each table, the DDL of its site schema, its files
	and a manifest. The site keeps its tenant, and so its site schema name, in every cell."""

	def __init__(self, path: str):
		self.path = path

	def get_path(self, *parts: str) -> str:
		return os.path.join(self.path, *parts)

	@property
	def manifest(self) -> dict:
		return frappe.get_file_json(self.get_path(MANIFEST_FILE))

	def export_site(self, root_login: str, root_password: str, with_files: bool = True):
		"""Write the current cell site into the folder. pg_dump calls set_config, so the DDL of the site
		schema needs the Postgres superuser. The rows are read as the cell owner."""
		from frappe.database.postgres.site_registry import get_site_domains
		from frappe.database.postgres.tenancy import get_site_schema

		with owner_connection():
			tables = {schema: self.export_rows(schema) for schema in (frappe.db.db_schema, get_site_schema())}
			domains = get_site_domains(frappe.local.site)
			apps = frappe.get_installed_apps()
			shared_meta_apps = [app for app in apps if has_shared_meta_rows(app)]
		self.export_site_schema(root_login, root_password)
		if with_files:
			self.export_files()
		site_config = frappe.get_file_json(frappe.get_site_path("site_config.json"))
		manifest = {
			"site": frappe.local.site,
			"tenant": frappe.conf.tenant,
			"apps": apps,
			"shared_meta_apps": shared_meta_apps,
			"domains": domains,
			"tables": tables,
			"site_config": {key: value for key, value in site_config.items() if key not in CELL_KEYS},
		}
		with open(self.get_path(MANIFEST_FILE), "w") as manifest_file:
			json.dump(manifest, manifest_file, indent=1)

	def export_rows(self, schema: str) -> dict[str, list[str]]:
		"""Each table of the schema that has rows of the site, with its columns."""
		from frappe.database.postgres.tenancy import TENANT_COLUMN

		os.makedirs(self.get_path(ROWS_FOLDER, schema), exist_ok=True)
		tables = {}
		for table, columns in get_table_columns(schema).items():
			rows = sql.SQL("FROM {} WHERE {} = {}").format(
				sql.Identifier(schema, table), sql.Identifier(TENANT_COLUMN), sql.Literal(frappe.conf.tenant)
			)
			if not frappe.db.sql(sql.SQL("SELECT EXISTS (SELECT 1 {})").format(rows).as_string())[0][0]:
				continue
			frappe.db.copy_to_file(
				sql.SQL("COPY (SELECT {} {}) TO STDOUT (FORMAT csv, HEADER)").format(
					get_column_list(columns), rows
				),
				self.get_path(ROWS_FOLDER, schema, f"{table}.csv"),
			)
			tables[table] = columns
		return tables

	def export_site_schema(self, root_login: str, root_password: str):
		from frappe.database.postgres.tenancy import get_site_schema

		run_postgres_tool(
			"pg_dump",
			Cell(frappe.conf.cell).get_config(),
			root_login,
			root_password,
			["--schema-only", "--no-owner", "--no-privileges", f"--schema={get_site_schema()}"],
			f"--file={self.get_path(SITE_SCHEMA_FILE)}",
		)

	def export_files(self):
		with tarfile.open(self.get_path(FILES_ARCHIVE), "w:gz") as archive:
			for folder in FILE_FOLDERS:
				path = frappe.get_site_path(*folder.split("/"))
				if os.path.isdir(path):
					archive.add(path, arcname=folder)

	def import_site(self) -> tuple[str, str]:
		"""Add the current site to the cell of its config. Return its new login role and password.
		A failed import removes what it added to the cell."""
		from frappe.database.postgres.site_registry import add_domain, register_site
		from frappe.database.postgres.site_roles import create_site_role, get_cell_owner
		from frappe.database.postgres.tenancy import TenantTable, get_site_schema

		manifest = self.manifest
		if manifest["tenant"] != frappe.conf.tenant:
			frappe.throw(_("The archive holds another site's data"), title=_("Wrong Archive"))
		with owner_connection():
			self.check_cell(manifest)
			role, password = create_site_role(get_cell_owner(), frappe.conf.tenant, get_site_schema())
			register_site(frappe.local.site, frappe.conf.tenant)
			for domain in manifest["domains"]:
				if domain != frappe.local.site:
					add_domain(frappe.local.site, domain)
		try:
			self.restore_site_schema(role, password)
			with owner_connection():
				for table in get_table_columns(get_site_schema()):
					TenantTable(table).enable_row_level_security()
				for schema, tables in manifest["tables"].items():
					self.import_rows(schema, tables)
		except Exception:
			remove_site_from_cell(role)
			raise
		return role, password

	def check_cell(self, manifest: dict):
		"""Refuse, before any change, a cell that has the site or lacks something the site needs."""
		from frappe.database.postgres.site_registry import SITES_TABLE

		site, tenant = frappe.local.site, frappe.conf.tenant
		if frappe.db.sql(f"SELECT 1 FROM {SITES_TABLE} WHERE name = %s OR tenant = %s", (site, tenant)):
			frappe.throw(_("Cell {0} already has site {1}").format(frappe.conf.cell, site))
		if missing := [app for app in manifest["shared_meta_apps"] if not has_shared_meta_rows(app)]:
			frappe.throw(
				_("Cell {0} has no DocTypes of {1}. Install the apps on a site of the cell first.").format(
					frappe.conf.cell, ", ".join(missing)
				)
			)
		cell_tables = get_table_columns(frappe.db.db_schema)
		if missing := [
			f"{table} ({', '.join(sorted(set(columns) - set(cell_tables[table])))})"
			if table in cell_tables
			else table
			for table, columns in manifest["tables"][frappe.db.db_schema].items()
			if not set(columns) <= set(cell_tables.get(table, ()))
		]:
			frappe.throw(
				_("Cell {0} lacks tables or columns: {1}").format(frappe.conf.cell, "; ".join(missing))
			)
		for domain in manifest["domains"]:
			if find_domain_site(domain, frappe.local.sites_path) not in (None, site):
				frappe.throw(_("{0} is a domain of another site").format(domain), title=_("Domain Taken"))

	def restore_site_schema(self, role: str, password: str):
		"""Run the DDL as the site's own role, so that it owns its tables, as when it made them. The cell owner
		made the schema already, and adds the policies after, for the roles of this cell."""
		from frappe.database.postgres.tenancy import get_site_schema

		schema_line = f"CREATE SCHEMA {get_site_schema()};\n"
		with (
			open(self.get_path(SITE_SCHEMA_FILE)) as dump,
			tempfile.NamedTemporaryFile("w", suffix=".sql") as script,
		):
			for line in dump:
				if line == DUMP_SEARCH_PATH:
					script.write("SET search_path = '';\n")
				elif line != schema_line and not line.startswith("CREATE POLICY "):
					script.write(line)
			script.flush()
			run_postgres_tool(
				"psql",
				Cell(frappe.conf.cell).get_config(),
				role,
				password,
				["--no-psqlrc", "--quiet", "--set=ON_ERROR_STOP=1", "--single-transaction"],
				f"--file={script.name}",
			)

	def import_rows(self, schema: str, tables: dict[str, list[str]]):
		"""Postgres refuses COPY FROM into a table with row-level security, so each file goes into a temporary
		table first. The insert from it then passes the cell owner's policy for the site's tenant."""
		temporary = sql.Identifier(IMPORT_TABLE)
		for table, columns in tables.items():
			column_list, target = get_column_list(columns), sql.Identifier(schema, table)
			frappe.db.sql(
				sql.SQL("CREATE TEMPORARY TABLE {} AS SELECT {} FROM {} WITH NO DATA")
				.format(temporary, column_list, target)
				.as_string()
			)
			frappe.db.copy_from_file(
				sql.SQL("COPY {} FROM STDIN (FORMAT csv, HEADER MATCH)").format(temporary),
				self.get_path(ROWS_FOLDER, schema, f"{table}.csv"),
			)
			frappe.db.sql(
				sql.SQL("INSERT INTO {} ({}) SELECT {} FROM {}")
				.format(target, column_list, column_list, temporary)
				.as_string()
			)
			frappe.db.sql(sql.SQL("DROP TABLE {}").format(temporary).as_string())

	def import_files(self):
		path = self.get_path(FILES_ARCHIVE)
		if os.path.exists(path):
			with tarfile.open(path) as archive:
				archive.extractall(frappe.get_site_path(), filter="data")


def import_new_site(path: str, cell: str, sites_path: str):
	"""Make a site folder from an archive and add the site to a cell of this bench."""
	from frappe.installer import make_site_dirs, update_site_config

	archive = SiteArchive(path)
	manifest = archive.manifest
	site = manifest["site"]
	site_path = os.path.join(sites_path, site)
	if os.path.exists(site_path):
		frappe.throw(
			_("Site {0} already exists. Use move-cell-site to move a site of this bench.").format(site)
		)
	os.makedirs(site_path)
	with open(os.path.join(site_path, "site_config.json"), "w") as config_file:
		json.dump(manifest["site_config"] | {"cell": cell}, config_file, indent=1)
	try:
		frappe.init(site, sites_path=sites_path)
		make_site_dirs()
		role, password = archive.import_site()
		update_site_config("db_user", role)
		update_site_config("db_password", password)
		archive.import_files()
	except Exception:
		shutil.rmtree(site_path)
		raise
	finally:
		frappe.destroy()


def move_site(cell: str, root_login: str, root_password: str):
	"""Move the current cell site to another cell of this bench. It is suspended while it moves, and its
	folder stays where it is."""
	from frappe.installer import drop_cell_site, update_site_config

	if cell == frappe.conf.cell:
		frappe.throw(_("Site {0} is in cell {1} already").format(frappe.local.site, cell))
	Cell(cell).get_config()
	set_site_suspended(True)
	role = None
	try:
		with tempfile.TemporaryDirectory() as folder:
			archive = SiteArchive(folder)
			archive.export_site(root_login, root_password, with_files=False)
			with site_in_cell(cell):
				role, password = archive.import_site()
		# before the config changes: update_site_config also changes frappe.conf
		drop_cell_site()
	except Exception:
		if role:
			with site_in_cell(cell):
				remove_site_from_cell(role)
		set_site_suspended(False)
		raise
	update_site_config("cell", cell)
	update_site_config("db_user", role)
	update_site_config("db_password", password)


@contextmanager
def site_in_cell(cell: str):
	"""Point the current site's config at another cell for the block."""
	conf = frappe.local.conf
	frappe.local.conf = frappe._dict(conf | Cell(cell).get_config() | {"cell": cell})
	try:
		yield
	finally:
		frappe.local.conf = conf


def remove_site_from_cell(role: str):
	"""As the cell owner: the current site's rows, site schema, registry rows and login role."""
	from frappe.database.postgres.site_registry import unregister_site
	from frappe.database.postgres.site_roles import drop_site_role
	from frappe.database.postgres.tenancy import delete_tenant

	with owner_connection():
		delete_tenant(frappe.conf.tenant)
		unregister_site(frappe.conf.tenant)
		drop_site_role(role)


def has_shared_meta_rows(app: str) -> bool:
	"""As the cell owner. The meta policy shows a site only the shared rows of the apps it has installed."""
	from frappe.database.postgres.tenancy import get_shared_tenant

	with shared_meta(app):
		return bool(
			frappe.db.sql('SELECT 1 FROM "tabDocType" WHERE tenant = %s LIMIT 1', (get_shared_tenant(app),))
		)


def get_table_columns(schema: str) -> dict[str, list[str]]:
	"""Each table of the schema, with its columns in table order."""
	return dict(
		frappe.db.sql(
			"""SELECT c.relname, array_agg(a.attname::text ORDER BY a.attnum)
			FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
			WHERE c.relnamespace = to_regnamespace(%s) AND c.relkind IN ('r', 'p')
			AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = ''
			GROUP BY c.relname""",
			(schema,),
		)
	)


def get_column_list(columns: list[str]) -> sql.Composable:
	return sql.SQL(", ").join(sql.Identifier(column) for column in columns)


def run_postgres_tool(tool: str, config: dict, user: str, password: str, options: list[str], argument: str):
	"""Run pg_dump or psql on the cell database, or raise with the tool's error."""
	from frappe.database import get_command, get_postgres_tool

	connection = get_command(
		socket=config.get("db_socket"),
		host=config.get("db_host"),
		port=config.get("db_port"),
		user=user,
		db_name=config["db_name"],
	)[1][0]
	result = subprocess.run(
		[get_postgres_tool(tool), *options, f"--dbname={connection}", argument],
		capture_output=True,
		text=True,
		env=os.environ | {"PGPASSWORD": password},
	)
	if result.returncode:
		raise frappe.ValidationError(f"{tool} failed: {result.stderr.strip()}")
