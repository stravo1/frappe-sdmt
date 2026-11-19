import datetime
import json
import os
import shutil
import tempfile
from contextlib import nullcontext
from unittest import skipUnless
from unittest.mock import patch

import psycopg
from psycopg import sql

import frappe
from frappe.cell import Cell, allow_shared_ddl, get_site_db_address, has_shared_meta, is_multitenant
from frappe.core.doctype.doctype.test_doctype import new_doctype
from frappe.core.doctype.log_settings.log_settings import clear_log_table
from frappe.custom.doctype.custom_field.custom_field import create_custom_field
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.database.postgres.custom_values import get_custom_value_fields
from frappe.database.postgres.database import modify_query
from frappe.database.postgres.shared_ddl_guard import GUARD_SETTING, get_guard_mode
from frappe.database.postgres.site_roles import uses_site_role
from frappe.database.postgres.tenancy import TENANT_SETTING, get_site_schema
from frappe.meta_cache import LARGE_TABLES_KEY, MetaCache
from frappe.model.meta import get_cached_meta
from frappe.rate_limiter import RateLimiter
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime
from frappe.utils.safe_exec import safe_exec


def get_other_site_of_cell() -> tuple[str, str] | None:
	"""Another site of the current cell, and its tenant."""
	sites_path = frappe.local.sites_path
	for site in sorted(os.listdir(sites_path)):
		config_path = os.path.join(sites_path, site, "site_config.json")
		if site == frappe.local.site or not os.path.isfile(config_path):
			continue
		with open(config_path) as config_file:
			config = json.load(config_file)
		if config.get("cell") == frappe.conf.cell:
			return site, config["tenant"]
	return None


def connect_to_cell(tenant: str | None) -> psycopg.Connection:
	conf = frappe._dict(Cell(frappe.conf.cell).get_config())
	connection = psycopg.connect(
		dbname=conf.db_name,
		user=conf.db_user,
		password=conf.db_password,
		host=conf.db_host,
		port=conf.db_port,
		autocommit=True,
	)
	if tenant:
		connection.execute(sql.SQL("SET {} TO {}").format(sql.SQL(TENANT_SETTING), sql.Literal(tenant)))
	return connection


@skipUnless(is_multitenant(), "needs a site in a cell")
class TestCellIsolation(IntegrationTestCase):
	"""Sites in one cell share tables, and row-level security keeps their rows apart."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		other = get_other_site_of_cell()
		if not other:
			raise cls.failureException("the cell needs a second site for these tests")
		cls.other_site, cls.other_tenant = other
		cls.other = connect_to_cell(cls.other_tenant)

	@classmethod
	def tearDownClass(cls):
		cls.other.close()
		super().tearDownClass()

	def insert_other_todo(self, name: str) -> str:
		self.other.execute(
			"""INSERT INTO "tabToDo" (name, description, status, priority, creation, modified)
			VALUES (%s, 'other site secret', 'Open', 'Medium', now(), now())""",
			(name,),
		)
		self.addCleanup(self.other.execute, 'DELETE FROM "tabToDo" WHERE name = %s', (name,))
		# a fresh snapshot, so that only row-level security can hide the committed row
		frappe.db.commit()
		return name

	def test_rows_of_another_site_are_hidden(self):
		name = self.insert_other_todo(f"other-{frappe.generate_hash(length=8)}")
		self.assertEqual(
			self.other.execute('SELECT count(*) FROM "tabToDo" WHERE name = %s', (name,)).fetchone()[0], 1
		)

		todo = frappe.qb.DocType("ToDo")
		self.assertFalse(frappe.db.exists("ToDo", name))
		self.assertIsNone(frappe.db.get_value("ToDo", name, "description"))
		self.assertNotIn(name, frappe.get_all("ToDo", pluck="name"))
		self.assertNotIn(name, frappe.get_list("ToDo", pluck="name", ignore_permissions=True))
		self.assertFalse(frappe.qb.from_(todo).select(todo.name).where(todo.name == name).run())
		self.assertFalse(frappe.db.sql("select name from `tabToDo` where name = %s", name))
		self.assertFalse(frappe.db.sql("select name from `tabToDo` where description = 'other site secret'"))
		self.assertRaises(frappe.DoesNotExistError, frappe.get_doc, "ToDo", name)

	@skipUnless(uses_site_role(), "needs a site with its own role")
	def test_an_index_finds_the_site_rows_through_the_tenant(self):
		frappe.db.sql("SET LOCAL enable_seqscan TO off")
		plan = frappe.db.sql('EXPLAIN SELECT description FROM "tabToDo" WHERE name = %s', ("x",), pluck=True)
		self.assertRegex("\n".join(plan), r"Index Cond: \(+tenant\)::text")

	def test_another_site_cannot_change_this_sites_rows(self):
		todo = frappe.get_doc(doctype="ToDo", description="this site's row").insert()
		frappe.db.commit()
		self.addCleanup(lambda: frappe.delete_doc("ToDo", todo.name, force=True) or frappe.db.commit())

		updated = self.other.execute(
			"""UPDATE "tabToDo" SET description = 'changed by other site' WHERE name = %s""", (todo.name,)
		)
		deleted = self.other.execute('DELETE FROM "tabToDo" WHERE name = %s', (todo.name,))
		self.assertEqual((updated.rowcount, deleted.rowcount), (0, 0))
		self.assertEqual(frappe.db.get_value("ToDo", todo.name, "description"), "this site's row")

		with self.assertRaises(psycopg.errors.InsufficientPrivilege):
			self.other.execute(
				"""INSERT INTO "tabToDo" (name, description, tenant) VALUES ('forged', 'x', %s)""",
				(frappe.conf.tenant,),
			)

	def test_the_same_name_is_allowed_in_each_site(self):
		name = self.insert_other_todo(f"shared-{frappe.generate_hash(length=8)}")
		frappe.get_doc(doctype="ToDo", name=name, description="this site's copy").db_insert()

		self.assertEqual(frappe.db.get_value("ToDo", name, "description"), "this site's copy")

	def test_a_query_without_a_site_fails(self):
		with connect_to_cell(tenant=None) as connection:
			with self.assertRaises(psycopg.errors.UndefinedObject):
				connection.execute('SELECT name FROM "tabToDo" LIMIT 1')
			with self.assertRaises(psycopg.errors.UndefinedObject):
				connection.execute("""INSERT INTO "tabToDo" (name, description) VALUES ('no-site', 'x')""")

	def test_site_sql_cannot_change_the_tenant_setting(self):
		change = f"select set_config('{TENANT_SETTING}', '{self.other_tenant}', false)"
		for run in (lambda: frappe.db.sql(change), lambda: safe_exec(f'frappe.db.sql("{change}")')):
			with self.subTest(run=run), self.assertRaises(psycopg.errors.InsufficientPrivilege):
				run()
			frappe.db.rollback()

		expected = None if uses_site_role() else frappe.conf.tenant
		self.assertEqual(frappe.db.sql("SELECT current_setting(%s, true)", (TENANT_SETTING,))[0][0], expected)

	def test_shared_tables_change_only_in_install_and_migrate(self):
		change = 'COMMENT ON TABLE "tabToDo" IS NULL'
		self.set_guard_mode("refuse")
		self.addCleanup(self.set_guard_mode, get_guard_mode(frappe.conf))

		error = psycopg.errors.InsufficientPrivilege if uses_site_role() else psycopg.errors.RaiseException
		message = "must be owner of table" if uses_site_role() else "only in install-app and migrate"
		with self.assertRaisesRegex(error, message):
			frappe.db.sql(change)
		frappe.db.rollback()

		with allow_shared_ddl():
			frappe.db.sql(change)
		frappe.db.rollback()

	@staticmethod
	def set_guard_mode(mode: str):
		# committed: a SET in a transaction that rolls back is undone, and would leak the mode into later tests
		frappe.db.sql(f"SET {GUARD_SETTING} TO '{mode}'")
		frappe.db.commit()

	def test_clearing_a_log_table_keeps_other_sites_rows(self):
		insert = 'INSERT INTO "tabScheduled Job Log" (name, creation, modified) VALUES (%s, %s, %s)'
		old = add_days(now_datetime(), -30)
		other_name, own_name = (f"{owner}-log-{frappe.generate_hash(length=8)}" for owner in ("other", "own"))
		self.other.execute(insert, (other_name, old, old))
		self.addCleanup(
			self.other.execute, 'DELETE FROM "tabScheduled Job Log" WHERE name = %s', (other_name,)
		)
		frappe.db.sql(insert, (own_name, old, old))
		frappe.db.commit()

		clear_log_table("Scheduled Job Log", days=7)

		self.assertFalse(frappe.db.exists("Scheduled Job Log", own_name))
		other_rows = self.other.execute(
			'SELECT count(*) FROM "tabScheduled Job Log" WHERE name = %s', (other_name,)
		)
		self.assertEqual(other_rows.fetchone()[0], 1)

	def test_custom_doctype_lives_in_the_site_schema(self):
		doctype = new_doctype(autoname="autoincrement").insert()
		table = f"tab{doctype.name}"
		self.addCleanup(self.drop_site_table, table)
		self.addCleanup(frappe.delete_doc, "DocType", doctype.name, force=True)

		self.assertEqual(frappe.db.get_table_schema(table), get_site_schema())
		self.assertTrue(frappe.db.table_exists(doctype.name))
		self.assertIn("some_fieldname", frappe.db.get_table_columns(doctype.name))
		todo = frappe.get_doc(doctype=doctype.name, some_fieldname="kept").insert()
		self.assertEqual(frappe.db.get_value(doctype.name, todo.name, "some_fieldname"), "kept")
		shared = self.other.execute("SELECT to_regclass(%s)", (f'public."{table}"',)).fetchone()[0]
		self.assertIsNone(shared)

	def test_autoincrement_names_need_no_sequence(self):
		doctype = new_doctype().insert()
		self.addCleanup(self.drop_site_table, f"tab{doctype.name}")
		self.addCleanup(frappe.delete_doc, "DocType", doctype.name, force=True)
		doctype.autoname = "autoincrement"
		doctype.save()

		names = [frappe.get_doc(doctype=doctype.name).insert().name for _ in range(2)]
		self.assertEqual(names, [1, 2])
		sequence = f"{frappe.scrub(doctype.name)}_id_seq"
		self.assertFalse(frappe.db.sql("SELECT 1 FROM pg_class WHERE relname = %s", (sequence,)))

	def test_autoincrement_counters_are_separate_for_each_site(self):
		doctype, counter = "Web Form List Column", "web_form_list_column_id_seq"
		self.other.execute(
			"""INSERT INTO "tabSeries" (name, current) VALUES (%s, 1000)
			ON CONFLICT (tenant, name) DO UPDATE SET current = 1000""",
			(counter,),
		)
		self.addCleanup(self.other.execute, 'DELETE FROM "tabSeries" WHERE name = %s', (counter,))

		first = frappe.db.get_next_sequence_val(doctype)
		self.assertEqual(frappe.db.get_next_sequence_val(doctype), first + 1)
		self.assertLess(first, 1000)
		other = self.other.execute('SELECT current FROM "tabSeries" WHERE name = %s', (counter,))
		self.assertEqual(other.fetchone()[0], 1000)
		frappe.db.rollback()

	def test_autoincrement_counter_starts_after_the_highest_name(self):
		doctype = new_doctype(autoname="autoincrement").insert()
		self.addCleanup(self.drop_site_table, f"tab{doctype.name}")
		self.addCleanup(frappe.delete_doc, "DocType", doctype.name, force=True)
		frappe.get_doc(doctype=doctype.name).insert()
		frappe.db.delete("Series", {"name": f"{frappe.scrub(doctype.name)}_id_seq"})

		self.assertEqual(frappe.get_doc(doctype=doctype.name).insert().name, 2)
		frappe.db.set_next_sequence_val(doctype.name, 50, is_val_used=True)
		self.assertEqual(frappe.get_doc(doctype=doctype.name).insert().name, 51)

	def drop_site_table(self, table: str):
		frappe.db.sql_ddl(f'DROP TABLE IF EXISTS "{get_site_schema()}"."{table}"')

	def test_cell_refuses_standard_doctypes_and_shared_names(self):
		with self.assertRaisesRegex(frappe.ValidationError, "only install-app and migrate"):
			new_doctype(custom=0).insert()
		with self.assertRaisesRegex(frappe.ValidationError, "name of a shared DocType"):
			new_doctype("Note").insert()

	def test_property_setters_cannot_change_shared_columns(self):
		with self.assertRaisesRegex(frappe.ValidationError, "length of a field on the standard DocType Note"):
			make_property_setter("Note", "title", "length", "300", "Int")

	def test_meta_only_property_setters_leave_the_shared_table_alone(self):
		column_default = """SELECT column_default FROM information_schema.columns
			WHERE table_schema = 'public' AND table_name = 'tabToDo' AND column_name = 'priority'"""
		before = frappe.db.sql(column_default)[0][0]
		setter = make_property_setter("ToDo", "priority", "default", "High", "Text")
		self.addCleanup(
			lambda: frappe.delete_doc("Property Setter", setter.name) or frappe.clear_cache(doctype="ToDo")
		)

		frappe.db.updatedb("ToDo")

		self.assertEqual(frappe.get_meta("ToDo").get_field("priority").default, "High")
		self.assertEqual(frappe.db.sql(column_default)[0][0], before)

	def add_custom_field(self, fieldtype: str, **properties) -> str:
		fieldname = f"cell_{frappe.generate_hash(length=8)}"
		create_custom_field(
			"ToDo", {"fieldname": fieldname, "label": fieldname, "fieldtype": fieldtype, **properties}
		)
		self.addCleanup(lambda: frappe.delete_doc("Custom Field", f"ToDo-{fieldname}") or frappe.db.commit())
		return fieldname

	def test_custom_fields_of_shared_tables_live_in_jsonb(self):
		region, due = self.add_custom_field("Data"), self.add_custom_field("Date")
		todo = frappe.get_doc(
			doctype="ToDo", description="custom", **{region: "north", due: "2026-01-02"}
		).insert()

		columns = self.other.execute(
			"SELECT column_name FROM information_schema.columns WHERE table_name = 'tabToDo'"
		).fetchall()
		self.assertNotIn(region, [column for (column,) in columns])
		self.assertEqual(frappe.get_doc("ToDo", todo.name).get(due), datetime.date(2026, 1, 2))
		self.assertEqual(frappe.get_all("ToDo", filters={region: "north"}, pluck="name"), [todo.name])
		self.assertEqual(
			frappe.get_all("ToDo", filters={"name": todo.name}, fields=["*"])[0][region], "north"
		)
		frappe.db.set_value("ToDo", todo.name, region, "south")
		self.assertEqual(frappe.db.get_value("ToDo", todo.name, [region, "description"]), ("south", "custom"))
		table = frappe.qb.DocType("ToDo")
		frappe.qb.update(table).set(table[region], "west").set(table.description, "both").where(
			table.name == todo.name
		).run()
		self.assertEqual(
			frappe.db.get_value("ToDo", todo.name, [region, due]), ("west", datetime.date(2026, 1, 2))
		)

	def test_custom_value_fields_follow_the_meta_after_a_rollback(self):
		region = self.add_custom_field("Data")
		frappe.db.commit()

		frappe.delete_doc("Custom Field", f"ToDo-{region}")
		frappe.clear_cache(doctype="ToDo")
		self.assertNotIn(region, get_custom_value_fields("ToDo"))
		frappe.db.rollback()

		self.assertIn(region, get_custom_value_fields("ToDo"))
		self.assertIn(region, [field.fieldname for field in frappe.get_meta("ToDo").fields])

	def test_custom_fields_of_shared_tables_cannot_be_unique(self):
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be unique"):
			self.add_custom_field("Data", unique=1)

	def test_installed_apps_belong_to_each_site(self):
		installed_apps = """SELECT defvalue FROM "tabDefaultValue"
			WHERE parent = '__global' AND defkey = 'installed_apps'"""
		(other_apps,) = self.other.execute(installed_apps).fetchone()
		self.other.execute(
			"""UPDATE "tabDefaultValue" SET defvalue = %s WHERE parent = '__global' AND defkey = 'installed_apps'""",
			(json.dumps([*json.loads(other_apps), "other_site_app"]),),
		)
		self.addCleanup(
			self.other.execute,
			"""UPDATE "tabDefaultValue" SET defvalue = %s WHERE parent = '__global' AND defkey = 'installed_apps'""",
			(other_apps,),
		)
		frappe.db.commit()
		frappe.clear_cache()

		self.assertNotIn("other_site_app", frappe.get_installed_apps())
		self.assertNotIn("other_site_app", frappe.get_hooks("app_name"))

	def test_truncate_empties_only_this_site(self):
		name = self.insert_other_todo(f"kept-{frappe.generate_hash(length=8)}")

		frappe.db.truncate("ToDo")

		self.assertEqual(frappe.db.count("ToDo"), 0)
		self.assertEqual(
			self.other.execute('SELECT count(*) FROM "tabToDo" WHERE name = %s', (name,)).fetchone()[0], 1
		)

	def test_cache_keys_start_with_the_site_name(self):
		self.assertTrue(frappe.cache.make_key("anything").startswith(f"{frappe.local.site}|".encode()))

	def test_tenant_column_is_hidden_from_frappe(self):
		self.assertNotIn("tenant", frappe.db.get_table_columns("ToDo"))
		self.assertNotIn("tenant", frappe.get_doc(doctype="ToDo", description="x").insert().as_dict())

	def test_table_exists_agrees_with_the_site_tables(self):
		site_tables = set(frappe.db.get_site_tables())
		shared_tables = frappe.db.sql(
			"""SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace
			AND relkind IN ('r', 'p') AND relname LIKE 'tab%%'""",
			pluck=True,
		)
		for table in [*shared_tables, "tabNo Such DocType"]:
			with self.subTest(table=table):
				self.assertEqual(frappe.db.table_exists(table.removeprefix("tab")), table in site_tables)

	def test_the_cached_table_list_follows_a_new_doctype(self):
		self.assertTrue(frappe.db.table_exists("ToDo"))
		doctype = new_doctype().insert()
		self.assertTrue(frappe.db.table_exists(doctype.name))
		doctype.delete()
		frappe.db.sql_ddl(f'DROP TABLE "tab{doctype.name}"')
		self.assertFalse(frappe.db.table_exists(doctype.name))
		self.assertEqual(frappe.db.get_tables(), frappe.db.get_site_tables(cached=False))

	def test_keys_and_btree_indexes_start_with_the_tenant_column(self):
		for query, expected in (
			(
				'ALTER TABLE "tabDock" ADD CONSTRAINT "a key" UNIQUE ("app")',
				'ALTER TABLE "tabDock" ADD CONSTRAINT "a key" UNIQUE ("tenant", "app")',
			),
			(
				'CREATE UNIQUE INDEX "k" ON "tabDock" ("app")',
				'CREATE UNIQUE INDEX "k" ON "tabDock" ("tenant", "app")',
			),
			(
				'CREATE UNIQUE INDEX "k" ON "tabDock" ("tenant", "app")',
				'CREATE UNIQUE INDEX "k" ON "tabDock" ("tenant", "app")',
			),
			(
				'CREATE TABLE "tabNew" (name varchar(140) UNIQUE)',
				'CREATE TABLE "tabNew" (name varchar(140) UNIQUE)',
			),
			(
				'CREATE INDEX IF NOT EXISTS "k" ON "tabDock"("app")',
				'CREATE INDEX IF NOT EXISTS "k" ON "tabDock"("tenant", "app")',
			),
			(
				'CREATE INDEX "k" ON "tabDock" USING btree ("app", "dock")',
				'CREATE INDEX "k" ON "tabDock" USING btree ("tenant", "app", "dock")',
			),
			(
				'CREATE INDEX "k" ON "tabDock" USING gin ("app" gin_trgm_ops)',
				'CREATE INDEX "k" ON "tabDock" USING gin ("app" gin_trgm_ops)',
			),
		):
			with self.subTest(query=query):
				self.assertEqual(modify_query(query), expected)

		without_tenant = frappe.db.sql(
			"""SELECT pg_get_indexdef(x.indexrelid) FROM pg_index x JOIN pg_class c ON c.oid = x.indrelid
			JOIN pg_am am ON am.oid = (SELECT relam FROM pg_class WHERE oid = x.indexrelid)
			JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = x.indkey[0]
			WHERE am.amname = 'btree' AND c.relnamespace = 'public'::regnamespace AND c.relname LIKE 'tab%%'
			AND a.attname <> 'tenant'""",
			pluck=True,
		)
		self.assertEqual(without_tenant, [])

	def test_conflict_targets_get_the_tenant_column(self):
		self.assertEqual(
			modify_query('insert into "tabSeries" (name) values (%s) on conflict (name) do nothing'),
			'insert into "tabSeries" (name) values (%s) on conflict ("tenant", name) do nothing',
		)
		self.assertEqual(modify_query("select 'on conflict (name)'"), "select 'on conflict (name)'")


class TestCellSiteConfig(IntegrationTestCase):
	"""Runs on any site: it builds a cell site's config in a temporary sites folder."""

	def get_config(self, common: dict, site: dict, cell: dict | None = None) -> dict:
		sites_path = tempfile.mkdtemp()
		self.addCleanup(shutil.rmtree, sites_path)
		files = {
			"common_site_config.json": common,
			"cells/cell9.json": {"db_type": "postgres", "db_name": "sdmt_cell9", **(cell or {})},
			"cell9-a/site_config.json": {"cell": "cell9", "tenant": "t9", **site},
		}
		for name, values in files.items():
			os.makedirs(os.path.dirname(os.path.join(sites_path, name)), exist_ok=True)
			with open(os.path.join(sites_path, name), "w") as config_file:
				json.dump(values, config_file)
		return frappe.get_site_config(sites_path, os.path.join(sites_path, "cell9-a"), cached=False)

	def test_cell_site_refuses_developer_mode(self):
		for common, site in (({"developer_mode": 1}, {}), ({}, {"developer_mode": 1})):
			with self.subTest(common=common, site=site):
				with self.assertRaisesRegex(frappe.ValidationError, "developer mode"):
					self.get_config(common, site)

		self.assertEqual(self.get_config({"developer_mode": 1}, {"developer_mode": 0}).db_name, "sdmt_cell9")

	def test_cell_site_refuses_a_shared_encryption_key(self):
		for common, cell in (({"encryption_key": "shared"}, {}), ({}, {"encryption_key": "shared"})):
			with self.subTest(common=common, cell=cell):
				with self.assertRaisesRegex(frappe.ValidationError, "encryption_key must be its own"):
					self.get_config(common, {"encryption_key": "own"}, cell)

		self.assertEqual(self.get_config({}, {"encryption_key": "own"}).encryption_key, "own")


class TestCellDrop(IntegrationTestCase):
	def test_only_the_keys_of_the_given_prefixes_are_deleted(self):
		from frappe.cell import delete_cache_keys

		keys = [b"gone.example.com|session", b"gone.example.com|a::b", b"gone.example.com.other|x", b"kept|y"]
		for key in keys:
			frappe.cache.set(key, 1)
		self.addCleanup(frappe.cache.delete, *keys)

		self.assertEqual(delete_cache_keys(["gone.example.com"]), 2)
		self.assertEqual([frappe.cache.exists(key, shared=True) for key in keys], [0, 0, 1, 1])

	def test_a_cell_with_sites_is_not_dropped(self):
		sites_path = tempfile.mkdtemp()
		self.addCleanup(shutil.rmtree, sites_path)
		files = {
			"cells/cell9.json": {"db_type": "postgres", "db_name": "sdmt_cell9", "db_user": "sdmt_cell9"},
			"cell9-a/site_config.json": {"cell": "cell9", "tenant": "t9"},
		}
		for name, values in files.items():
			os.makedirs(os.path.dirname(os.path.join(sites_path, name)), exist_ok=True)
			with open(os.path.join(sites_path, name), "w") as config_file:
				json.dump(values, config_file)

		with self.assertRaisesRegex(frappe.ValidationError, "still has sites: cell9-a"):
			Cell("cell9", sites_path).drop("postgres", "")
		self.assertTrue(Cell("cell9", sites_path).exists)

	def test_a_dropped_site_is_suspended_first_and_its_cache_keys_go_last(self):
		from frappe.installer import drop_cell_site

		for failure, expected in (
			(None, [True, "delete", "cache"]),
			(RuntimeError("busy"), [True, "delete", False]),
		):
			steps = []

			def delete(tenant, failure=failure):
				steps.append("delete")
				if failure:
					raise failure

			with (
				self.subTest(failure=failure),
				patch.dict(frappe.conf, {"tenant": "t9", "db_user": "sdmt_cell9_t9"}),
				patch("frappe.database.postgres.site_roles.uses_site_role", return_value=True),
				patch("frappe.installer.set_site_suspended", side_effect=steps.append),
				patch("frappe.installer.owner_connection", nullcontext),
				patch(
					"frappe.installer.delete_cache_keys", side_effect=lambda prefixes: steps.append("cache")
				),
				patch("frappe.database.postgres.tenancy.delete_tenant", side_effect=delete),
				patch("frappe.database.postgres.site_registry.ensure_site_registry"),
				patch("frappe.database.postgres.site_registry.unregister_site"),
				patch("frappe.database.postgres.site_roles.drop_site_role"),
			):
				if failure:
					with self.assertRaises(RuntimeError):
						drop_cell_site()
				else:
					drop_cell_site()
			self.assertEqual(steps, expected)


@skipUnless(is_multitenant(), "needs a cell site")
class TestCellTableColumnsCache(IntegrationTestCase):
	def test_a_shared_table_has_one_column_list_for_the_cell(self):
		frappe.db.clear_table_columns_cache("tabToDo")
		columns = frappe.db.get_db_table_columns("tabToDo")

		self.assertIn("description", columns)
		self.assertNotIn("tenant", columns)
		cell_key = frappe.db.get_cell_table_columns_key("tabToDo")
		self.assertEqual(frappe.client_cache.get_value(cell_key, shared=True), columns)
		self.assertIsNone(frappe.client_cache.get_value("table_columns::tabToDo"))

		frappe.db.clear_table_columns_cache("tabToDo")
		self.assertIsNone(frappe.client_cache.get_value(cell_key, shared=True))


@skipUnless(is_multitenant(), "needs a cell site")
class TestCellLimits(IntegrationTestCase):
	def test_the_row_estimate_counts_only_the_site_rows(self):
		frappe.cache.delete_value("estimate_count::tabToDo")
		self.assertEqual(frappe.db.estimate_count("ToDo"), frappe.db.count("ToDo"))

	def test_only_a_site_role_connects_through_the_pooler(self):
		with patch.dict(frappe.conf, {"site_db_host": "pooler", "site_db_port": 6432}):
			self.assertEqual(get_site_db_address(), ("pooler", 6432))
			with patch.dict(frappe.conf, {"db_user": Cell(frappe.conf.cell).get_config()["db_user"]}):
				self.assertEqual(get_site_db_address(), (frappe.conf.db_host, frappe.conf.db_port))

	def test_each_site_has_its_own_request_budget(self):
		self.assertTrue(RateLimiter(1, 60).key.decode().startswith(f"{frappe.local.site}|"))


@skipUnless(has_shared_meta(), "needs a cell with shared meta")
class TestCellMetaCache(IntegrationTestCase):
	def setUp(self):
		frappe.clear_cache(doctype="ToDo")

	def start_request(self):
		frappe.local.cache.clear()

	def test_a_standard_doctype_has_one_meta_for_the_cell(self):
		frappe.get_meta("ToDo")

		self.assertIsNotNone(frappe.cache.get_value(MetaCache("ToDo").cell_key, shared=True))
		self.assertIsNone(frappe.client_cache.get_value("doctype_meta::ToDo"))

	def test_a_customized_doctype_keeps_a_meta_for_the_site(self):
		setter = make_property_setter("ToDo", "priority", "default", "High", "Text")
		self.addCleanup(
			lambda: frappe.delete_doc("Property Setter", setter.name) or frappe.clear_cache(doctype="ToDo")
		)

		self.assertEqual(frappe.get_meta("ToDo").get_field("priority").default, "High")
		self.assertIsNotNone(frappe.client_cache.get_value("doctype_meta::ToDo"))
		if cell_meta := frappe.cache.get_value(MetaCache("ToDo").cell_key, shared=True):
			self.assertNotEqual(cell_meta.get_field("priority").default, "High")

	def test_each_request_gets_its_own_meta(self):
		frappe.get_meta("ToDo").get_field("description").label = "Changed in one request"
		self.start_request()

		self.assertNotEqual(frappe.get_meta("ToDo").get_field("description").label, "Changed in one request")

	def test_the_large_table_flag_belongs_to_the_site(self):
		frappe.get_meta("ToDo")
		frappe.cache.hset(LARGE_TABLES_KEY, "ToDo", True)
		self.start_request()

		self.assertTrue(frappe.get_meta("ToDo").is_large_table)

	def test_a_site_without_the_app_does_not_get_the_meta(self):
		frappe.get_meta("ToDo")
		self.start_request()

		with patch("frappe.get_installed_apps", return_value=[]):
			self.assertIsNone(get_cached_meta("ToDo"))

	def test_the_app_being_installed_gets_the_meta(self):
		# install_app adds the app to the installed apps after it syncs the app
		frappe.get_meta("ToDo")
		self.start_request()

		with (
			patch("frappe.get_installed_apps", return_value=[]),
			patch.dict(frappe.flags, {"in_install": "frappe"}),
		):
			self.assertIsNotNone(get_cached_meta("ToDo"))
