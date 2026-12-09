import json
import os
from unittest import skipUnless
from unittest.mock import patch

import psycopg
from psycopg import sql

import frappe
import frappe.app
from frappe.cell import (
	Cell,
	add_site_domain,
	allow_shared_ddl,
	get_site_domains,
	get_site_for_host,
	remove_site_domain,
	set_site_suspended,
)
from frappe.core.doctype.doctype.test_doctype import new_doctype
from frappe.database import get_db
from frappe.database.postgres.site_registry import (
	DOMAINS_TABLE,
	MIGRATIONS_TABLE,
	SITE_NAME_FUNCTION,
	SITES_TABLE,
	finish_migration,
	get_migrated_sites,
	register_site,
	set_site_migrated,
	start_migration,
)
from frappe.database.postgres.site_roles import (
	create_site_role,
	drop_site_role,
	get_cell_owner,
	is_site_suspended,
	set_site_statement_timeout,
	uses_site_role,
)
from frappe.database.postgres.tenancy import get_site_schema
from frappe.desk.doctype.system_console.system_console import execute_code
from frappe.installer import drop_cell_site
from frappe.middlewares import StaticDataMiddleware
from frappe.tests import IntegrationTestCase
from frappe.tests.test_multitenancy import connect_to_cell, get_other_site_of_cell
from frappe.utils import get_user_by_email
from frappe.utils.scheduler import NEXT_EVENT_LIMIT, get_due_sites, get_seconds_to_next_event


@skipUnless(uses_site_role(), "needs a cell site that logs in as its own role")
class TestSiteRoles(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		other = get_other_site_of_cell()
		if not other:
			raise cls.failureException("the cell needs a second site")
		other_site, cls.other_tenant = other
		with open(os.path.join(frappe.local.sites_path, other_site, "site_config.json")) as config_file:
			config = Cell(frappe.conf.cell).get_config() | json.load(config_file)
		cls.other_role = config["db_user"]
		if cls.other_role in (frappe.conf.db_user, get_cell_owner()):
			raise cls.failureException("the other site must log in as its own role")
		cls.other = psycopg.connect(
			dbname=config["db_name"],
			user=cls.other_role,
			password=config["db_password"],
			host=config.get("db_host"),
			port=config.get("db_port"),
			autocommit=True,
		)
		cls.other.execute(sql.SQL("SET frappe.tenant TO {}").format(sql.Literal(cls.other_tenant)))
		cls.addClassCleanup(cls.other.close)
		cls.enterClassContext(cls.enable_safe_exec())

	def setUp(self):
		super().setUp()
		name = frappe.generate_hash(length=10)
		self.own_name, self.other_name = f"own-{name}", f"other-{name}"
		self.other.execute(
			'INSERT INTO "tabToDo" (name, description) VALUES (%s, %s)',
			(self.other_name, "other site secret"),
		)
		self.addCleanup(self.other.execute, 'DELETE FROM "tabToDo" WHERE name = %s', (self.other_name,))
		frappe.get_doc(doctype="ToDo", name=self.own_name, description="allowed").db_insert()
		user = frappe.get_doc("User", get_user_by_email("test@example.com"))
		user.add_roles("System Manager", "Script Manager")
		frappe.db.commit()
		self.addCleanup(self.remove_own_row)
		self.enterContext(self.set_user(user.name))

	def remove_own_row(self):
		frappe.db.rollback()
		frappe.db.delete("ToDo", {"name": self.own_name})
		frappe.db.commit()

	@property
	def paths(self):
		return (
			"sql",
			"report",
			"console",
			"qb",
			"get_list",
			"get_all",
			"get_value",
			"exists",
			"count",
			"set_value",
			"get_query",
		)

	def run_expression(self, path, expression):
		if path == "report":
			report = frappe.get_doc(doctype="Report", query=f"SELECT {expression} AS result", columns=[])
			return report.execute_query_report({})[1][0][0]
		if path == "console":
			result = execute_code(
				{"doctype": "System Console", "type": "SQL", "console": f"SELECT {expression} AS result"}
			)
			if "Traceback" in result["output"]:
				return result["output"]
			return json.loads(result["output"])[0]["result"]
		doc = frappe.new_doc("ToDo")
		term = f"frappe.qb.terms.LiteralValue({expression!r})"
		calls = {
			"sql": f"frappe.db.sql({('SELECT ' + expression)!r})[0][0]",
			"qb": f"frappe.qb.from_(frappe.qb.DocType('ToDo')).select(term).where(table.name == {self.own_name!r}).run()[0][0]",
			"get_list": f"frappe.get_list('ToDo', fields=[term], filters={{'name': {self.own_name!r}}}, as_list=True)[0][0]",
			"get_all": f"frappe.get_all('ToDo', fields=[term], filters={{'name': {self.own_name!r}}}, as_list=True)[0][0]",
			"get_value": f"frappe.db.get_value('ToDo', {self.own_name!r}, term)",
			"exists": "frappe.db.exists('ToDo', filters)",
			"count": "frappe.db.count('ToDo', filters)",
			"get_query": f"frappe.qb.get_query('ToDo', fields=[term], filters={{'name': {self.own_name!r}}}).run()[0][0]",
		}
		script = f"table = frappe.qb.DocType('ToDo')\nterm = {term}\n"
		script += f"filters = {{'name': {self.own_name!r}, 'description': term}}\n"
		if path == "set_value":
			script += f"frappe.db.set_value('ToDo', {self.own_name!r}, 'description', term)\n"
			script += f"doc.result = frappe.db.get_value('ToDo', {self.own_name!r}, 'description')"
		else:
			script += f"doc.result = {calls[path]}"
		frappe.get_doc(doctype="Server Script", script_type="DocType Event", script=script).execute_doc(doc)
		if path == "exists":
			return "allowed" if doc.result == self.own_name else doc.result
		if path == "count":
			return "allowed" if doc.result == 1 else doc.result
		return doc.result

	def test_each_path_executes_a_query(self):
		for path in self.paths:
			with self.subTest(path=path):
				self.assertEqual(self.run_expression(path, "'allowed'"), "allowed")
				frappe.db.rollback()
				self.assertNotEqual(self.run_expression(path, "'blocked'"), "allowed")
			frappe.db.rollback()

	def test_other_sites_rows_are_hidden_on_every_path(self):
		expression = f"COALESCE((SELECT description FROM public.\"tabToDo\" WHERE name = '{self.other_name}'), 'allowed')"
		for path in self.paths:
			with self.subTest(path=path):
				self.assertEqual(self.run_expression(path, expression), "allowed")
			frappe.db.rollback()

	def test_other_sites_query_text_is_hidden_on_every_path(self):
		pid = self.other.info.backend_pid
		self.other.execute("SELECT 'other site query secret'")
		for path in self.paths:
			with self.subTest(path=path):
				expression = f"(SELECT CASE WHEN query = '<insufficient privilege>' THEN 'allowed' ELSE query END FROM pg_stat_activity WHERE pid = {pid})"
				self.assertEqual(self.run_expression(path, expression), "allowed")
			frappe.db.rollback()

	def assert_denied(self, path, expression):
		if path == "console":
			self.assertRegex(
				self.run_expression(path, expression), "InsufficientPrivilege|ReadOnlySqlTransaction"
			)
		else:
			with self.assertRaises(
				(psycopg.errors.InsufficientPrivilege, psycopg.errors.ReadOnlySqlTransaction)
			):
				self.run_expression(path, expression)
		frappe.db.rollback()

	def test_other_sites_sessions_cannot_be_stopped_on_every_path(self):
		for path in self.paths:
			with self.subTest(path=path):
				self.assert_denied(path, f"pg_terminate_backend({self.other.info.backend_pid})::text")
				self.assertEqual(self.other.execute("SELECT 1").fetchone(), (1,))

	def test_shared_sequences_cannot_be_changed_on_every_path(self):
		sequence = f"test_shared_{frappe.generate_hash(length=8)}"
		with allow_shared_ddl():
			frappe.db.sql(sql.SQL("CREATE SEQUENCE public.{}").format(sql.Identifier(sequence)).as_string())
		self.addCleanup(self.drop_shared_sequence, sequence)
		with self.owner_connection() as owner:
			before = owner.execute(
				sql.SQL("SELECT last_value, is_called FROM public.{}").format(sql.Identifier(sequence))
			).fetchone()
		for path in self.paths:
			with self.subTest(path=path):
				self.assert_denied(path, f"setval('public.{sequence}', 987654321)::text")
				with self.owner_connection() as owner:
					after = owner.execute(
						sql.SQL("SELECT last_value, is_called FROM public.{}").format(
							sql.Identifier(sequence)
						)
					).fetchone()
				self.assertEqual(after, before)

	def drop_shared_sequence(self, sequence):
		frappe.db.rollback()
		with allow_shared_ddl():
			frappe.db.sql(sql.SQL("DROP SEQUENCE public.{}").format(sql.Identifier(sequence)).as_string())

	def owner_connection(self):
		config = Cell(frappe.conf.cell).get_config()
		return psycopg.connect(
			dbname=config["db_name"],
			user=config["db_user"],
			password=config["db_password"],
			host=config.get("db_host"),
			port=config.get("db_port"),
			autocommit=True,
		)

	def test_cannot_switch_roles_or_change_the_mapping(self):
		owner = get_cell_owner()
		for role in (owner, f"{owner}_sites", self.other_role):
			with self.subTest(role=role), self.assertRaises(psycopg.errors.InsufficientPrivilege):
				frappe.db.sql(sql.SQL("SET ROLE {}").format(sql.Identifier(role)).as_string())
			frappe.db.rollback()
		with self.assertRaises(psycopg.errors.InsufficientPrivilege):
			frappe.db.sql(
				"UPDATE frappe_cell.site_roles SET tenant = %s WHERE role_name = current_user",
				(self.other_tenant,),
			)
		frappe.db.rollback()

	def test_changing_the_setting_does_not_change_the_site(self):
		frappe.db.sql(sql.SQL("SET frappe.tenant TO {}").format(sql.Literal(self.other_tenant)).as_string())
		self.assertFalse(frappe.db.sql('SELECT name FROM "tabToDo" WHERE name = %s', (self.other_name,)))
		self.assertEqual(
			frappe.db.sql('SELECT name FROM "tabToDo" WHERE name = %s', (self.own_name,))[0][0], self.own_name
		)
		frappe.db.rollback()

	def test_owner_connection_commits_and_restores_the_site_connection(self):
		original = frappe.local.db
		with allow_shared_ddl():
			owner = frappe.local.db
			self.assertIsNot(owner, original)
			self.assertEqual(frappe.db.sql("SELECT current_user")[0][0], get_cell_owner())
			with allow_shared_ddl():
				self.assertIs(frappe.local.db, owner)
			frappe.db.set_value("ToDo", self.own_name, "description", "owner committed")
		self.assertIs(frappe.local.db, original)
		self.assertEqual(frappe.db.get_value("ToDo", self.own_name, "description"), "owner committed")

	def test_site_reads_the_owner_work_after_a_callback_read_before_it(self):
		frappe.db.after_commit.add(lambda: frappe.db.sql("SELECT 1"))
		with allow_shared_ddl():
			frappe.db.set_value("ToDo", self.own_name, "description", "owner committed")
		self.assertEqual(
			frappe.db.sql('SELECT description FROM "tabToDo" WHERE name = %s', (self.own_name,))[0][0],
			"owner committed",
		)

	def test_owner_connection_rolls_back_and_restores_after_an_error(self):
		original = frappe.local.db
		with self.assertRaisesRegex(RuntimeError, "owner failure"):
			with allow_shared_ddl():
				frappe.db.set_value("ToDo", self.own_name, "description", "rolled back")
				raise RuntimeError("owner failure")
		self.assertIs(frappe.local.db, original)
		self.assertFalse(frappe.flags.in_shared_ddl)
		self.assertEqual(frappe.db.get_value("ToDo", self.own_name, "description"), "allowed")

	def test_owner_can_change_a_site_owned_table_during_migration(self):
		doctype = new_doctype().insert()
		table = sql.SQL("{}.{}").format(
			sql.Identifier(get_site_schema()), sql.Identifier(f"tab{doctype.name}")
		)
		self.addCleanup(frappe.db.sql_ddl, sql.SQL("DROP TABLE IF EXISTS {}").format(table).as_string())
		self.addCleanup(frappe.delete_doc, "DocType", doctype.name, force=True)
		with allow_shared_ddl():
			frappe.db.sql(sql.SQL("COMMENT ON TABLE {} IS NULL").format(table).as_string())

	def test_site_name_names_the_site_of_a_tenant(self):
		with allow_shared_ddl():
			site = frappe.db.sql(f"SELECT {SITE_NAME_FUNCTION}(%s)", (frappe.conf.tenant,))[0][0]
		self.assertEqual(site, frappe.local.site)

	def test_a_site_session_has_the_cell_statement_timeout(self):
		role = frappe.conf.db_user
		with patch.dict(frappe.conf, {"site_statement_timeout": 1}), allow_shared_ddl():
			set_site_statement_timeout(role)
		self.addCleanup(self.reset_statement_timeout, role)

		with psycopg.connect(
			dbname=frappe.conf.db_name,
			user=role,
			password=frappe.conf.db_password,
			host=frappe.conf.db_host,
			port=frappe.conf.db_port,
		) as session:
			self.assertEqual(session.execute("SHOW statement_timeout").fetchone()[0], "1s")
			with self.assertRaises(psycopg.errors.QueryCanceled):
				session.execute("SELECT pg_sleep(2)")

	def reset_statement_timeout(self, role):
		with allow_shared_ddl():
			set_site_statement_timeout(role)

	def test_site_role_has_only_the_group_membership(self):
		self.assertEqual(frappe.db.sql("SELECT current_user")[0][0], frappe.conf.db_user)
		self.assertEqual(
			frappe.db.sql(
				"SELECT rolcanlogin, rolinherit, rolcreaterole, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
			)[0],
			(True, False, False, False, False),
		)
		self.assertEqual(
			frappe.db.sql("""SELECT role.rolname, membership.inherit_option, membership.set_option
				FROM pg_auth_members membership JOIN pg_roles role ON role.oid = membership.roleid
				JOIN pg_roles member ON member.oid = membership.member WHERE member.rolname = current_user"""),
			((f"{get_cell_owner()}_sites", True, False),),
		)

	def test_drop_cell_site_leaves_no_row_schema_or_role(self):
		tenant = frappe.generate_hash(length=16)
		with patch.dict(frappe.conf, {"tenant": tenant}), allow_shared_ddl():
			role, _password = create_site_role(get_cell_owner(), tenant, get_site_schema(tenant))
			register_site(f"dropped-{tenant}.localhost", tenant)
			frappe.get_doc(doctype="ToDo", description="dropped site").db_insert()
			frappe.db.sql(f'CREATE TABLE "{get_site_schema(tenant)}"."tabDropped" (name varchar(140))')
		with connect_to_cell(tenant) as owner:
			self.assertEqual(self.count_rows_of_tenant(owner, tenant), 1)

		with patch.dict(frappe.conf, {"tenant": tenant, "db_user": role}):
			drop_cell_site()

		with connect_to_cell(tenant) as owner:
			self.assertEqual(self.count_rows_of_tenant(owner, tenant), 0)
			self.assertIsNone(owner.execute("SELECT to_regrole(%s)", (role,)).fetchone()[0])
			self.assertIsNone(
				owner.execute("SELECT to_regnamespace(%s)", (get_site_schema(tenant),)).fetchone()[0]
			)
			self.assertFalse(
				owner.execute("SELECT 1 FROM frappe_cell.site_roles WHERE tenant = %s", (tenant,)).fetchone()
			)
			self.assertFalse(
				owner.execute(f"SELECT 1 FROM {SITES_TABLE} WHERE tenant = %s", (tenant,)).fetchone()
			)

	def count_rows_of_tenant(self, owner: psycopg.Connection, tenant: str) -> int:
		tables = owner.execute(
			"""SELECT c.relname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
			WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
			AND a.attname = 'tenant' AND NOT a.attisdropped"""
		).fetchall()
		return sum(
			owner.execute(
				sql.SQL("SELECT count(*) FROM {} WHERE tenant = %s").format(sql.Identifier(table)), (tenant,)
			).fetchone()[0]
			for (table,) in tables
		)

	def test_site_cannot_read_the_registry(self):
		for table in (SITES_TABLE, DOMAINS_TABLE):
			with self.subTest(table=table), self.assertRaises(psycopg.errors.InsufficientPrivilege):
				frappe.db.sql(f"SELECT * FROM {table}")
			frappe.db.rollback()

	def test_a_domain_routes_to_its_site(self):
		site, sites_path = frappe.local.site, frappe.local.sites_path
		domain = f"test-{frappe.generate_hash(length=8)}.example.com"
		self.assertEqual(get_site_for_host(f"{site}:8000", sites_path), site)
		self.assertEqual(get_site_for_host(domain, sites_path), domain)

		add_site_domain(domain)
		self.assertEqual(get_site_domains(), [site, domain])
		self.assertEqual(get_site_for_host(f"{domain.upper()}:8000", sites_path), site)
		with self.assertRaisesRegex(frappe.ValidationError, "is a domain of site"):
			add_site_domain(domain)
		with self.assertRaisesRegex(frappe.ValidationError, "is the folder of a site"):
			add_site_domain(get_other_site_of_cell()[0])

		remove_site_domain(domain)
		self.assertEqual(get_site_for_host(domain, sites_path), domain)

	def test_an_added_domain_serves_the_site_files(self):
		domain = f"test-{frappe.generate_hash(length=8)}.example.com"
		add_site_domain(domain)
		self.addCleanup(remove_site_domain, domain)
		file_name = f"test-{frappe.generate_hash(length=8)}.txt"
		path = os.path.join(frappe.get_site_path("public", "files"), file_name)
		with open(path, "w") as file:
			file.write("site file")
		self.addCleanup(os.remove, path)

		middleware = StaticDataMiddleware(lambda *_: [], {})
		middleware.environ = {"HTTP_HOST": f"{domain}:8000"}
		with patch.object(frappe.app, "_site", None):
			name, _ = middleware.get_directory_loader(frappe.local.sites_path)(file_name)
		self.assertEqual(name, file_name)

	def test_a_stopped_cell_migration_resumes(self):
		site = frappe.local.site
		with Cell(frappe.conf.cell).get_registry_connection() as registry:
			registry.autocommit = True
			if registry.execute(f"SELECT 1 FROM {MIGRATIONS_TABLE} WHERE finished_at IS NULL").fetchone():
				self.skipTest("a migration of the cell is not finished, and a new run would close it")
			first, resumed = start_migration(registry, new_run=True)
			self.assertFalse(resumed)
			self.assertNotIn(site, get_migrated_sites(registry, first))
			set_site_migrated(registry, site)
			self.assertEqual(start_migration(registry, new_run=False), (first, True))
			self.assertIn(site, get_migrated_sites(registry, first))

			finish_migration(registry, first)
			second, resumed = start_migration(registry, new_run=False)
			self.assertFalse(resumed)
			self.assertGreater(second, first)
			finish_migration(registry, second)

	def test_the_scheduler_skips_a_site_until_its_next_event(self):
		site, cell = frappe.local.site, Cell(frappe.conf.cell)
		self.addCleanup(cell.set_next_event_times, {site: None})
		self.assertLessEqual(get_seconds_to_next_event(), NEXT_EVENT_LIMIT)

		cell.set_next_event_times({site: 600})
		self.assertIs(cell.get_scheduled_sites()[site], False)
		self.assertNotIn(site, get_due_sites([site], [cell.get_scheduled_sites()]))

		cell.set_next_event_times({site: None})
		self.assertIs(cell.get_scheduled_sites()[site], True)
		self.assertEqual(
			get_due_sites([site, "classic.localhost"], [{site: True}]), [site, "classic.localhost"]
		)

	def test_drop_site_role_refuses_the_cell_owner(self):
		with (
			self.assertRaisesRegex(frappe.ValidationError, "is not the login role of a site"),
			allow_shared_ddl(),
		):
			drop_site_role(get_cell_owner())
		self.assertTrue(frappe.db.sql("SELECT to_regrole(%s)", (get_cell_owner(),))[0][0])

	def test_suspended_site_cannot_log_in_until_resumed(self):
		tenant = frappe.generate_hash(length=16)
		with patch.dict(frappe.conf, {"tenant": tenant}), allow_shared_ddl():
			role, password = create_site_role(get_cell_owner(), tenant, get_site_schema(tenant))
		site_conf = {"tenant": tenant, "db_user": role, "db_password": password}
		self.addCleanup(lambda: patch.dict(frappe.conf, site_conf)(drop_cell_site)())
		config = Cell(frappe.conf.cell).get_config()
		credentials = dict(
			user=role, password=password, host=config.get("db_host"), port=config.get("db_port")
		)

		session = psycopg.connect(dbname=config["db_name"], autocommit=True, **credentials)
		self.addCleanup(session.close)
		with patch.dict(frappe.conf, site_conf):
			set_site_suspended(True)
			self.assertTrue(is_site_suspended())
			with self.assertRaises(frappe.SiteSuspendedError):
				get_db(cur_db_name=config["db_name"], **credentials).sql("SELECT 1")
		with self.assertRaises(psycopg.OperationalError):
			session.execute("SELECT 1")
		with self.assertRaises(psycopg.OperationalError):
			psycopg.connect(dbname=config["db_name"], **credentials)

		with patch.dict(frappe.conf, site_conf):
			set_site_suspended(False)
			self.assertFalse(is_site_suspended())
		psycopg.connect(dbname=config["db_name"], **credentials).close()

	def test_cannot_suspend_a_site_that_logs_in_as_the_cell_owner(self):
		with patch.dict(frappe.conf, {"db_user": get_cell_owner()}):
			with self.assertRaisesRegex(frappe.ValidationError, "can be suspended"):
				set_site_suspended(True)
