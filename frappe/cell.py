import json
import os
import time
from contextlib import contextmanager, nullcontext

import psycopg
from psycopg import sql

import frappe
from frappe import _

CELLS_FOLDER = "cells"
SET_CONFIG_FUNCTION = "pg_catalog.set_config(text, text, boolean)"
OLD_REGISTRY_TABLE = "__Cell Site"
# each process keeps a looked-up domain, or a miss, a while, so unknown hosts do not reach the cells.
# A miss expires sooner, so a domain that another process just added routes within seconds.
DOMAIN_LOOKUP_SECONDS = 60
DOMAIN_MISS_SECONDS = 5
DOMAIN_LOOKUP_LIMIT = 10_000
_domain_sites: dict[str, tuple[str | None, float]] = {}


def is_multitenant() -> bool:
	"""True when the current site lives in a cell: one Postgres database shared by many sites."""
	conf = getattr(frappe.local, "conf", None)
	return bool(conf and conf.get("cell"))


@contextmanager
def owner_connection():
	"""Run the block on a new connection as the cell owner and commit it. The site connection comes back after."""
	original = getattr(frappe.local, "db", None)
	owner = Cell(frappe.conf.cell).get_owner_connection()
	frappe.local.db = owner
	try:
		yield
		owner.commit()
	except Exception:
		owner.rollback()
		raise
	finally:
		frappe.local.db = original
		owner.close()


@contextmanager
def allow_shared_ddl():
	"""For site logins, commit the current transaction before owner work and restore its connection."""
	from frappe.database.postgres.shared_ddl_guard import ALLOW_SETTING
	from frappe.database.postgres.site_roles import uses_site_role

	if not is_multitenant() or frappe.flags.in_shared_ddl:
		yield
		return
	site_role = uses_site_role()
	if site_role:
		frappe.db.commit()
	with owner_connection() if site_role else nullcontext():
		frappe.flags.in_shared_ddl = True
		try:
			frappe.db.sql(f"SET {ALLOW_SETTING} TO 'allowed'")
			yield
			frappe.db.sql(f"RESET {ALLOW_SETTING}")
		except Exception:
			frappe.db.rollback()
			raise
		finally:
			frappe.flags.in_shared_ddl = False
	if site_role:
		# a repeatable read snapshot that an after-commit callback took would miss the owner's work
		frappe.db.commit()


def is_changing_apps() -> bool:
	"""Install, uninstall and migrate change the DocTypes that a cell site reads, also without DDL."""
	flags = frappe.flags
	return bool(
		flags.in_install or flags.in_install_db or flags.in_uninstall or flags.in_migrate or flags.new_site
	)


def has_shared_meta() -> bool:
	"""The cell stores standard DocType rows once for each app, not once for each site."""
	return is_multitenant() and bool(frappe.conf.get("shared_meta"))


def get_shared_meta_app(doc: dict) -> str | None:
	"""The app whose shared rows hold this document from an app file, or None for a site row."""
	if doc.get("doctype") != "DocType" or doc.get("custom") or not has_shared_meta():
		return None
	return frappe.local.module_app[frappe.scrub(doc["module"])]


def get_doctype_shared_meta_app(doctype: str) -> str | None:
	"""The app whose shared rows hold this DocType, or None for a site row."""
	from frappe.database.postgres.tenancy import SHARED_TENANT_PREFIX

	if not has_shared_meta():
		return None
	tenants = frappe.db.sql('SELECT tenant FROM "tabDocType" WHERE name = %s', (doctype,), pluck=True)
	shared = [tenant for tenant in tenants if tenant.startswith(SHARED_TENANT_PREFIX)]
	return shared[0].removeprefix(SHARED_TENANT_PREFIX) if shared else None


@contextmanager
def shared_meta(app: str):
	"""On the owner connection, read and write the app's shared rows in meta tables. Other tables keep
	the site's rows."""
	from frappe.database.postgres.tenancy import META_TENANT_SETTING, get_shared_tenant

	with allow_shared_ddl():
		frappe.db.sql(
			sql.SQL("SET {} TO {}")
			.format(sql.SQL(META_TENANT_SETTING), sql.Literal(get_shared_tenant(app)))
			.as_string()
		)
		try:
			yield
		except Exception:
			frappe.db.rollback()
			raise
		finally:
			frappe.db.sql(f"RESET {META_TENANT_SETTING}")


def get_site_db_address() -> tuple[str | None, int | None]:
	"""The host and port of the current site's connection. A site that logs in as its own role can go
	through a pooler in transaction mode, `site_db_host` and `site_db_port` in the cell config: its sessions
	differ only by role, and the pooler keeps one pool for each role. The cell owner sets frappe.tenant for
	each session, so it and sites that log in as it connect directly."""
	from frappe.database.postgres.site_roles import uses_site_role

	conf = frappe.local.conf
	if conf.get("site_db_port") and uses_site_role():
		return conf.get("site_db_host") or conf.db_host, conf.site_db_port
	return conf.db_host, conf.db_port


def set_site_suspended(suspended: bool):
	"""Postgres refuses every new connection of a suspended site. Suspending also ends its open sessions."""
	from frappe.database.postgres.site_roles import set_site_role_login, uses_site_role

	if not uses_site_role():
		frappe.throw(
			_("Only a cell site with its own login role can be suspended"), title=_("Cannot Suspend Site")
		)
	with owner_connection():
		set_site_role_login(frappe.conf.db_user, can_login=not suspended)


def get_site_for_host(host: str, sites_path: str) -> str:
	"""The site of a request: the folder named like the host, else the site of that domain in a cell's
	registry. A host found nowhere keeps its name, which `frappe.init` then refuses."""
	from frappe.utils import get_site_name

	name = get_site_name(host)
	if os.path.isdir(os.path.join(sites_path, name)):
		return name
	return find_domain_site(name.lower(), sites_path) or name


def find_domain_site(domain: str, sites_path: str) -> str | None:
	from frappe.cell_directory import get_cell_directory

	site, expires = _domain_sites.get(domain, (None, 0.0))
	if expires > time.monotonic():
		return site
	if directory := get_cell_directory(sites_path):
		site = directory.get_domain_site(domain)
	else:
		site = next(filter(None, (cell.get_domain_site(domain) for cell in Cell.get_cells(sites_path))), None)
	if len(_domain_sites) >= DOMAIN_LOOKUP_LIMIT:
		_domain_sites.clear()
	seconds = DOMAIN_LOOKUP_SECONDS if site else DOMAIN_MISS_SECONDS
	_domain_sites[domain] = (site, time.monotonic() + seconds)
	return site


def add_site_domain(domain: str):
	"""Route requests for the domain to the current site of a cell."""
	from frappe.database.postgres.site_registry import add_domain, register_site

	domain = domain.lower()
	sites_path = frappe.local.sites_path
	if not is_multitenant():
		frappe.throw(_("Only a cell site has domains in a registry"), title=_("Not a Cell Site"))
	if os.path.isdir(os.path.join(sites_path, domain)):
		frappe.throw(_("{0} is the folder of a site").format(domain), title=_("Domain Taken"))
	_domain_sites.pop(domain, None)
	if site := find_domain_site(domain, sites_path):
		frappe.throw(_("{0} is a domain of site {1}").format(domain, site), title=_("Domain Taken"))
	with allow_shared_ddl():
		register_site(frappe.local.site, frappe.conf.tenant)
		add_domain(frappe.local.site, domain)
	_domain_sites.pop(domain, None)


def get_site_domains() -> list[str]:
	"""The domains that route to the current site of a cell, its own name first."""
	from frappe.database.postgres.site_registry import get_site_domains as get_registry_domains

	if not is_multitenant():
		frappe.throw(_("Only a cell site has domains in a registry"), title=_("Not a Cell Site"))
	with owner_connection():
		return get_registry_domains(frappe.local.site)


def remove_site_domain(domain: str):
	from frappe.database.postgres.site_registry import remove_domain

	domain = domain.lower()
	if not is_multitenant():
		frappe.throw(_("Only a cell site has domains in a registry"), title=_("Not a Cell Site"))
	with allow_shared_ddl():
		remove_domain(frappe.local.site, domain)
	_domain_sites.pop(domain, None)


def validate_cell_site_config(config: dict, shared_config: dict):
	"""A cell site cannot run in developer mode. It writes into the app folder and changes standard DocTypes,
	which every site of the cell shares. Develop apps on a classic site and deploy them with migrate.
	Its encryption key is its own: from the common or cell config, every site would decrypt the others'
	passwords."""
	if config.get("developer_mode"):
		raise frappe.ValidationError(
			f"Site {frappe.local.site} is in cell {config['cell']} and cannot run in developer mode. "
			"Set developer_mode to 0 in its site_config.json, or remove it from common_site_config.json."
		)
	if "encryption_key" in shared_config:
		raise frappe.ValidationError(
			f"Site {frappe.local.site} is in cell {config['cell']}, and its encryption_key must be its own. "
			"Remove encryption_key from common_site_config.json and from the cell config."
		)


def delete_cache_keys(prefixes: list[str]) -> int:
	"""Delete the cache keys that start with one of `prefixes` and "|", in one scan. A cell site's keys start
	with its name, so a new site with the name of a dropped one would read the old keys."""
	prefixes = {f"{prefix}|".encode() for prefix in prefixes}
	keys = [key for key in frappe.cache.scan_iter(count=1000) if key.split(b"|", 1)[0] + b"|" in prefixes]
	for start in range(0, len(keys), 1000):
		frappe.cache.delete(*keys[start : start + 1000])
	return len(keys)


def assert_not_multitenant(action: str):
	"""Stop a database-wide operation that would act on every site in the cell."""
	if is_multitenant():
		raise frappe.ValidationError(
			f"Cannot {action} for site {frappe.local.site}: it shares the database of cell "
			f"{frappe.local.conf.cell} with other sites"
		)


# the site roles of a cell; the owner is a member too, as the creator of the group role
GROUP_MEMBERS_QUERY = """SELECT member.rolname FROM pg_auth_members
	JOIN pg_roles member ON member.oid = pg_auth_members.member
	JOIN pg_roles grp ON grp.oid = pg_auth_members.roleid
	WHERE grp.rolname = %s AND member.rolname <> %s"""


class Cell:
	"""One Postgres database, with its credentials, that holds many sites."""

	def __init__(self, name: str, sites_path: str | None = None):
		self.name = name
		self.sites_path = sites_path or getattr(frappe.local, "sites_path", ".")

	@property
	def config_path(self) -> str:
		return os.path.join(self.sites_path, CELLS_FOLDER, f"{self.name}.json")

	@property
	def exists(self) -> bool:
		return os.path.exists(self.config_path)

	@classmethod
	def get_cells(cls, sites_path: str) -> list["Cell"]:
		folder = os.path.join(sites_path, CELLS_FOLDER)
		if not os.path.isdir(folder):
			return []
		return [
			cls(file_name.removesuffix(".json"), sites_path)
			for file_name in sorted(os.listdir(folder))
			if file_name.endswith(".json")
		]

	def get_site_tenants(self) -> dict[str, str]:
		"""The sites of this cell that have a folder, with their tenants."""
		site_tenants = {}
		for site in os.listdir(self.sites_path):
			config_path = os.path.join(self.sites_path, site, "site_config.json")
			if os.path.isfile(config_path):
				config = frappe.get_file_json(config_path)
				if config.get("cell") == self.name:
					site_tenants[site] = config["tenant"]
		return site_tenants

	def clear_cache(self) -> int:
		"""Delete the cache keys of each site of the cell and the cell's shared keys, in one scan, as after a
		restore of the cell database. Return how many keys went."""
		return delete_cache_keys([*self.get_site_tenants(), self.name])

	def get_registry_connection(self) -> psycopg.Connection:
		"""A plain owner connection, for request routing and the scheduler, which run before any site is set up."""
		config = self.get_config()
		return psycopg.connect(
			dbname=config["db_name"],
			user=config["db_user"],
			password=config["db_password"],
			host=config.get("db_socket") or config.get("db_host"),
			port=config.get("db_port"),
		)

	def get_domain_site(self, domain: str) -> str | None:
		from frappe.database.postgres.site_registry import get_domain_site

		with self.get_registry_connection() as connection:
			return get_domain_site(connection, domain)

	def get_scheduled_sites(self) -> dict[str, bool]:
		from frappe.database.postgres.site_registry import get_scheduled_sites

		with self.get_registry_connection() as connection:
			return get_scheduled_sites(connection)

	def set_next_event_times(self, seconds: dict[str, float | None]):
		from frappe.database.postgres.site_registry import set_next_event_times

		if seconds:
			with self.get_registry_connection() as connection:
				set_next_event_times(connection, seconds)

	def get_config(self) -> dict:
		if not self.exists:
			raise frappe.DoesNotExistError(f"Cell {self.name} does not exist: {self.config_path}")
		return frappe.get_file_json(self.config_path)

	def create(self, db_name: str, db_password: str, root_login: str, root_password: str, **db_settings):
		"""Write the cell config, create the database and its owner role, and create the core tables."""
		if self.exists:
			raise frappe.ValidationError(f"Cell {self.name} already exists: {self.config_path}")

		config = {
			"db_type": "postgres",
			"db_name": db_name,
			"db_user": db_name,
			"db_password": db_password,
			"shared_meta": 1,
			# the sites of a cell share the queues, so one site cannot fill them
			"max_queued_jobs_per_site": 200,
			# a statement of one site that runs longer is cancelled, so it cannot hold the cell
			"site_statement_timeout": 120,
			# each site's budget of request time: 60 seconds in each minute, then 429 until the next one
			"rate_limit": {"limit": 60, "window": 60},
			# the budget counts a request when it ends; this caps the web workers that one site holds
			"max_concurrent_requests_per_site": 4,
			"server_script_cpu_limit": 10,
		}
		config |= {key: value for key, value in db_settings.items() if value}

		frappe.init("", sites_path=self.sites_path)
		frappe.local.conf.update(config)
		# a cell has no site to read System Settings for, and new connections ask for its time zone
		frappe.local.system_settings = frappe._dict(time_zone="UTC")
		frappe.flags.root_login, frappe.flags.root_password = root_login, root_password
		try:
			self.create_database()
		finally:
			frappe.destroy()

		# written last: a failed run leaves no config, and setup_database drops a leftover database
		self.save_config(config)

	def drop(self, root_login: str, root_password: str):
		"""Drop the database, the roles and the config of a cell with no sites. The config goes last, so a
		failed run can run again."""
		from frappe.cell_directory import get_cell_directory
		from frappe.database.postgres.setup_db import _drop_database, _get_server_version, get_root_connection
		from frappe.database.postgres.site_roles import get_group_role

		if sites := self.get_site_tenants():
			raise frappe.ValidationError(f"Cell {self.name} still has sites: {', '.join(sorted(sites))}")
		config = self.get_config()
		owner, group = config["db_user"], get_group_role(config["db_user"])
		frappe.init("", sites_path=self.sites_path)
		frappe.local.conf.update(config)
		frappe.flags.root_login, frappe.flags.root_password = root_login, root_password
		try:
			self.clear_cache()
			root_db = get_root_connection()
			_drop_database(root_db, config["db_name"], _get_server_version(root_db))
			site_roles = root_db.sql(GROUP_MEMBERS_QUERY, (group, owner), pluck=True)
			for role in [*site_roles, group, owner]:
				root_db.execute_query(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
		finally:
			frappe.destroy()
		os.remove(self.config_path)
		if directory := get_cell_directory(self.sites_path):
			directory.sync()

	def save_config(self, config: dict):
		os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
		with open(self.config_path, "w") as config_file:
			json.dump(config, config_file, indent=1)

	def enable_role_creation(self):
		from frappe.database.postgres.setup_db import get_root_connection

		get_root_connection().sql(
			sql.SQL("ALTER ROLE {} CREATEROLE").format(sql.Identifier(frappe.conf.db_user)).as_string()
		)

	def get_owner_connection(self):
		from frappe.database import get_db

		config = self.get_config()
		return get_db(
			socket=config.get("db_socket"),
			host=config.get("db_host"),
			port=config.get("db_port"),
			user=config["db_user"],
			password=config["db_password"],
			cur_db_name=config["db_name"],
		)

	def upgrade_roles(self, root_login: str, root_password: str):
		"""Upgrade the cell's policies without changing credentials of existing sites."""
		from frappe.cell_directory import get_cell_directory
		from frappe.database.postgres.shared_ddl_guard import ALLOW_SETTING
		from frappe.database.postgres.site_registry import ensure_site_registry, register_site
		from frappe.database.postgres.site_roles import (
			get_site_roles,
			set_site_statement_timeout,
			setup_cell_roles,
		)
		from frappe.database.postgres.tenancy import ensure_tenant_tables

		config = self.get_config()
		frappe.init("", sites_path=self.sites_path)
		frappe.conf.update(config)
		frappe.local.system_settings = frappe._dict(time_zone="UTC")
		frappe.flags.root_login, frappe.flags.root_password = root_login, root_password
		try:
			self.enable_role_creation()
			frappe.local.db = self.get_owner_connection()
			frappe.db.sql(f"SET {ALLOW_SETTING} TO 'allowed'")
			setup_cell_roles(config["db_user"])
			ensure_site_registry()
			for site, tenant in self.get_site_tenants().items():
				register_site(site, tenant)
			for role in get_site_roles():
				set_site_statement_timeout(role)
			frappe.db.sql(f'DROP TABLE IF EXISTS "{OLD_REGISTRY_TABLE}"')
			ensure_tenant_tables()
			frappe.db.commit()
			if directory := get_cell_directory(self.sites_path):
				directory.sync()
		finally:
			frappe.destroy()

	def create_database(self):
		from frappe.database.postgres.setup_db import import_db_from_sql, setup_database
		from frappe.database.postgres.site_registry import ensure_site_registry
		from frappe.database.postgres.site_roles import setup_cell_roles
		from frappe.database.postgres.tenancy import ensure_tenant_tables

		setup_database()
		self.enable_role_creation()
		frappe.connect(set_admin_as_user=False)
		import_db_from_sql()
		frappe.connect(set_admin_as_user=False)
		frappe.db.create_auth_table()
		frappe.db.create_global_search_table()
		frappe.db.create_user_settings_table()
		# trigram indexes need it, and creating it later would change the shared schema at runtime
		frappe.db.sql("CREATE EXTENSION IF NOT EXISTS pg_trgm")
		setup_cell_roles(frappe.conf.db_user)
		ensure_site_registry()
		ensure_tenant_tables()
		frappe.db.commit()
		self.secure_database()

	def secure_database(self):
		"""Steps that only a superuser can do: revoke set_config, so SQL cannot change frappe.tenant (Frappe
		sets it with SET, which site SQL cannot run), and add the guard against runtime DDL on shared tables."""
		from frappe.database.postgres.shared_ddl_guard import install_shared_ddl_guard

		root_db = self.get_root_connection(frappe.flags.root_login, frappe.flags.root_password)
		try:
			root_db.sql(f"REVOKE EXECUTE ON FUNCTION {SET_CONFIG_FUNCTION} FROM PUBLIC")
			install_shared_ddl_guard(root_db)
			root_db.commit()
		finally:
			root_db.close()

	def get_root_connection(self, root_login: str, root_password: str):
		"""A superuser connection to the cell database, from `frappe.conf`. Row-level security does not limit it."""
		from frappe.database import get_db

		return get_db(
			socket=frappe.conf.db_socket,
			host=frappe.conf.db_host,
			port=frappe.conf.db_port,
			user=root_login,
			password=root_password,
			cur_db_name=frappe.conf.db_name,
		)

	def share_meta(self, root_login: str, root_password: str) -> int:
		"""Replace the sites' copies of standard DocType rows with shared rows, and turn on shared meta.
		Returns the number of DocTypes moved."""
		from frappe.database.postgres.shared_ddl_guard import ALLOW_SETTING
		from frappe.database.postgres.tenancy import move_meta_to_shared_rows

		self.upgrade_roles(root_login, root_password)
		config = self.get_config()
		frappe.init("", sites_path=self.sites_path)
		frappe.conf.update(config)
		frappe.local.system_settings = frappe._dict(time_zone="UTC")
		try:
			frappe.local.db = self.get_root_connection(root_login, root_password)
			frappe.db.sql(f"SET {ALLOW_SETTING} TO 'allowed'")
			moved = move_meta_to_shared_rows()
			frappe.db.commit()
		finally:
			frappe.destroy()
		self.save_config(config | {"shared_meta": 1})
		return moved
