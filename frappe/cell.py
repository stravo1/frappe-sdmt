import json
import os
from contextlib import contextmanager

import frappe

CELLS_FOLDER = "cells"
REGISTRY_TABLE = "__Cell Site"
SET_CONFIG_FUNCTION = "pg_catalog.set_config(text, text, boolean)"


def is_multitenant() -> bool:
	"""True when the current site lives in a cell: one Postgres database shared by many sites."""
	conf = getattr(frappe.local, "conf", None)
	return bool(conf and conf.get("cell"))


@contextmanager
def allow_shared_ddl():
	"""Let install-app and migrate change the shared tables of a cell. Elsewhere the guard warns or refuses."""
	from frappe.database.postgres.shared_ddl_guard import ALLOW_SETTING

	# nested calls, such as install_app for a required app, keep the outer setting
	if not is_multitenant() or frappe.flags.in_shared_ddl:
		yield
		return
	frappe.flags.in_shared_ddl = True
	frappe.db.sql(f"SET {ALLOW_SETTING} TO 'allowed'")
	try:
		yield
	finally:
		frappe.flags.in_shared_ddl = False
	# not after an error: the transaction is aborted, and the command ends the session
	frappe.db.sql(f"RESET {ALLOW_SETTING}")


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

		config = {"db_type": "postgres", "db_name": db_name, "db_user": db_name, "db_password": db_password}
		config |= {key: value for key, value in db_settings.items() if value}

		frappe.init("", sites_path=self.sites_path)
		frappe.local.conf.update(config)
		frappe.flags.root_login, frappe.flags.root_password = root_login, root_password
		try:
			self.create_database()
		finally:
			frappe.destroy()

		# written last: a failed run leaves no config, and setup_database drops a leftover database
		os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
		with open(self.config_path, "w") as config_file:
			json.dump(config, config_file, indent=1)

	def create_database(self):
		from frappe.database.postgres.setup_db import import_db_from_sql, setup_database
		from frappe.database.postgres.tenancy import ensure_tenant_tables

		setup_database()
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
		ensure_tenant_tables()
		frappe.db.commit()
		self.secure_database()

	def secure_database(self):
		"""Steps that only a superuser can do: revoke set_config, so SQL cannot change frappe.tenant (Frappe
		sets it with SET, which site SQL cannot run), and add the guard against runtime DDL on shared tables."""
		from frappe.database import get_db
		from frappe.database.postgres.shared_ddl_guard import install_shared_ddl_guard

		root_db = get_db(
			socket=frappe.conf.db_socket,
			host=frappe.conf.db_host,
			port=frappe.conf.db_port,
			user=frappe.flags.root_login,
			password=frappe.flags.root_password,
			cur_db_name=frappe.conf.db_name,
		)
		try:
			root_db.sql(f"REVOKE EXECUTE ON FUNCTION {SET_CONFIG_FUNCTION} FROM PUBLIC")
			install_shared_ddl_guard(root_db)
			root_db.commit()
		finally:
			root_db.close()


def register_site(site: str):
	"""Record the current site in its cell. The row is the site's own, so only the site can see it."""
	frappe.db.sql(f'INSERT INTO "{REGISTRY_TABLE}" (name) VALUES (%s)', (site,))
