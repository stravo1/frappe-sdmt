import json
import os

import psycopg
from psycopg import sql

import frappe
from frappe.cell import Cell

CONFIG_FILE = "cell_directory.json"
DOMAINS_TABLE = "domains"


class CellDirectory:
	"""One index of every domain of every cell site, in its own Postgres database: one query finds the cell
	and the site of a host, and a front router sends each host to its cell. The cell registries own the
	domains; the registry functions also write them here, and `sync` rebuilds the index from the registries."""

	def __init__(self, sites_path: str):
		self.sites_path = sites_path

	@property
	def config_path(self) -> str:
		return os.path.join(self.sites_path, CONFIG_FILE)

	@property
	def exists(self) -> bool:
		return os.path.exists(self.config_path)

	def get_config(self) -> dict:
		return frappe.get_file_json(self.config_path)

	def get_connection(self) -> psycopg.Connection:
		config = self.get_config()
		return psycopg.connect(
			dbname=config["db_name"],
			user=config["db_user"],
			password=config["db_password"],
			host=config.get("db_host"),
			port=config.get("db_port"),
			autocommit=True,
		)

	def create(self, db_name: str, db_password: str, root_login: str, root_password: str, **db_settings):
		"""As the Postgres superuser: the directory's database and its owner role, then its table."""
		if self.exists:
			raise frappe.ValidationError(f"The cell directory exists already: {self.config_path}")
		config = {"db_name": db_name, "db_user": db_name, "db_password": db_password}
		config |= {key: value for key, value in db_settings.items() if value}
		root = dict(
			user=root_login, password=root_password, host=config.get("db_host"), port=config.get("db_port")
		)
		with psycopg.connect(dbname="postgres", autocommit=True, **root) as connection:
			role = sql.Identifier(db_name)
			connection.execute(
				sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(role, sql.Literal(db_password))
			)
			connection.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(db_name), role))
		with open(self.config_path, "w") as config_file:
			json.dump(config, config_file, indent=1)
		with self.get_connection() as connection:
			connection.execute(
				f"""CREATE TABLE {DOMAINS_TABLE} (domain text PRIMARY KEY, site text NOT NULL, cell text NOT NULL)"""
			)
			connection.execute(f"CREATE INDEX ON {DOMAINS_TABLE} (cell, site)")

	def add_domain(self, cell: str, site: str, domain: str):
		"""A domain moves to the cell that adds it last, as a moved site does."""
		with self.get_connection() as connection:
			connection.execute(
				f"""INSERT INTO {DOMAINS_TABLE} (domain, site, cell) VALUES (%s, %s, %s)
				ON CONFLICT (domain) DO UPDATE SET site = excluded.site, cell = excluded.cell""",
				(domain, site, cell),
			)

	def remove_domain(self, cell: str, domain: str):
		with self.get_connection() as connection:
			connection.execute(f"DELETE FROM {DOMAINS_TABLE} WHERE domain = %s AND cell = %s", (domain, cell))

	def remove_site(self, cell: str, site: str):
		"""Only the cell's rows: a site that moved has its domains in the new cell already."""
		with self.get_connection() as connection:
			connection.execute(f"DELETE FROM {DOMAINS_TABLE} WHERE site = %s AND cell = %s", (site, cell))

	def get_domain_site(self, domain: str) -> str | None:
		with self.get_connection() as connection:
			row = connection.execute(
				f"SELECT site FROM {DOMAINS_TABLE} WHERE domain = %s", (domain,)
			).fetchone()
		return row[0] if row else None

	def sync(self) -> int:
		"""Replace the rows of each cell with the domains in its registry. Return the number of domains."""
		from frappe.database.postgres.site_registry import DOMAINS_TABLE as REGISTRY_DOMAINS

		count = 0
		with self.get_connection() as connection, connection.transaction():
			for cell in Cell.get_cells(self.sites_path):
				with cell.get_registry_connection() as registry:
					if not registry.execute("SELECT to_regclass(%s)", (REGISTRY_DOMAINS,)).fetchone()[0]:
						continue
					rows = registry.execute(f"SELECT domain, site FROM {REGISTRY_DOMAINS}").fetchall()
				connection.execute(f"DELETE FROM {DOMAINS_TABLE} WHERE cell = %s", (cell.name,))
				with connection.cursor() as cursor:
					cursor.executemany(
						f"""INSERT INTO {DOMAINS_TABLE} (domain, site, cell) VALUES (%s, %s, %s)
						ON CONFLICT (domain) DO UPDATE SET site = excluded.site, cell = excluded.cell""",
						[(domain, site, cell.name) for domain, site in rows],
					)
				count += len(rows)
		return count

	def get_router_map(self) -> str:
		"""An nginx map from each host to its cell. Each cell needs an upstream block of the same name."""
		with self.get_connection() as connection:
			rows = connection.execute(f"SELECT domain, cell FROM {DOMAINS_TABLE} ORDER BY domain").fetchall()
		lines = [f'\t"{domain}" {cell};' for domain, cell in rows]
		return "\n".join(["map $host $frappe_cell {", '\tdefault "";', *lines, "}", ""])


def get_cell_directory(sites_path: str) -> CellDirectory | None:
	directory = CellDirectory(sites_path)
	return directory if directory.exists else None
