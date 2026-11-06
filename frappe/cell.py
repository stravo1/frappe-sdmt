import json
import os
from contextlib import contextmanager, nullcontext

from psycopg import sql

import frappe
from frappe import _

CELLS_FOLDER = "cells"
REGISTRY_TABLE = "__Cell Site"
SET_CONFIG_FUNCTION = "pg_catalog.set_config(text, text, boolean)"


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
	from frappe.database.postgres.site_roles import setup_cell_roles, uses_site_role
	from frappe.database.postgres.tenancy import ensure_tenant_tables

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
			setup_cell_roles(frappe.db.user)
			ensure_tenant_tables()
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


def has_shared_meta() -> bool:
	"""The cell stores standard DocType rows once for each app, not once for each site."""
	return is_multitenant() and bool(frappe.conf.get("shared_meta"))


def get_shared_meta_app(doc: dict) -> str | None:
	"""The app whose shared rows hold this document from an app file, or None for a site row."""
	if doc.get("doctype") != "DocType" or doc.get("custom") or not has_shared_meta():
		return None
	return frappe.local.module_app[frappe.scrub(doc["module"])]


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


def set_site_suspended(suspended: bool):
	"""Postgres refuses every new connection of a suspended site. Suspending also ends its open sessions."""
	from frappe.database.postgres.site_roles import set_site_role_login, uses_site_role

	if not uses_site_role():
		frappe.throw(
			_("Only a cell site with its own login role can be suspended"), title=_("Cannot Suspend Site")
		)
	with owner_connection():
		set_site_role_login(frappe.conf.db_user, can_login=not suspended)


def validate_cell_site_config(config: dict):
	"""A cell site cannot run in developer mode. It writes into the app folder and changes standard DocTypes,
	which every site of the cell shares. Develop apps on a classic site and deploy them with migrate."""
	if config.get("developer_mode"):
		raise frappe.ValidationError(
			f"Site {frappe.local.site} is in cell {config['cell']} and cannot run in developer mode. "
			"Set developer_mode to 0 in its site_config.json, or remove it from common_site_config.json."
		)


def assert_not_multitenant(action: str):
	"""Stop a database-wide operation that would act on every site in the cell."""
	if is_multitenant():
		raise frappe.ValidationError(
			f"Cannot {action} for site {frappe.local.site}: it shares the database of cell "
			f"{frappe.local.conf.cell} with other sites"
		)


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
		}
		config |= {key: value for key, value in db_settings.items() if value}

		frappe.init("", sites_path=self.sites_path)
		frappe.local.conf.update(config)
		frappe.flags.root_login, frappe.flags.root_password = root_login, root_password
		try:
			self.create_database()
		finally:
			frappe.destroy()

		# written last: a failed run leaves no config, and setup_database drops a leftover database
		self.save_config(config)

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
		from frappe.database.postgres.shared_ddl_guard import ALLOW_SETTING
		from frappe.database.postgres.site_roles import setup_cell_roles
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
			ensure_tenant_tables()
			frappe.db.commit()
		finally:
			frappe.destroy()

	def create_database(self):
		from frappe.database.postgres.setup_db import import_db_from_sql, setup_database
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
		frappe.db.sql(
			f'CREATE TABLE IF NOT EXISTS "{REGISTRY_TABLE}" '
			"(name varchar(140) PRIMARY KEY, creation timestamp(6) DEFAULT now())"
		)
		setup_cell_roles(frappe.conf.db_user)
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


def register_site(site: str):
	"""Record the current site in its cell. The row is the site's own, so only the site can see it."""
	frappe.db.sql(f'INSERT INTO "{REGISTRY_TABLE}" (name) VALUES (%s)', (site,))
