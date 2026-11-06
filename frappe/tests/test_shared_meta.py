import json
from unittest import skipUnless

import psycopg

import frappe
from frappe.cell import has_shared_meta, shared_meta
from frappe.database.postgres.site_roles import uses_site_role
from frappe.database.postgres.tenancy import META_TABLES, get_shared_tenant
from frappe.installer import delete_doctype_row
from frappe.model.sync import remove_orphan_doctypes
from frappe.tests import IntegrationTestCase
from frappe.tests.test_multitenancy import connect_to_cell, get_other_site_of_cell

HIDDEN_APP = "test_hidden_app"


@skipUnless(has_shared_meta() and uses_site_role(), "needs a cell site with shared meta and its own role")
class TestSharedMeta(IntegrationTestCase):
	"""Standard DocType rows are stored once for each app, and the sites of the cell read them."""

	def get_tenants(self, doctype: str) -> list[str]:
		return frappe.db.sql('SELECT tenant FROM "tabDocType" WHERE name = %s', (doctype,), pluck=True)

	def test_site_has_no_copy_of_standard_doctypes(self):
		self.assertEqual(self.get_tenants("ToDo"), [get_shared_tenant("frappe")])
		for table in META_TABLES:
			with self.subTest(table=table):
				self.assertFalse(
					frappe.db.sql(
						f'SELECT 1 FROM "{table}" WHERE tenant = %s AND parent IN '
						'(SELECT name FROM "tabDocType" WHERE custom = 0) LIMIT 1'
						if table != "tabDocType"
						else 'SELECT 1 FROM "tabDocType" WHERE tenant = %s AND custom = 0 LIMIT 1',
						(frappe.conf.tenant,),
					)
				)

	def test_site_cannot_change_shared_rows(self):
		changes = {
			"update": lambda: frappe.db.sql(
				"""UPDATE "tabDocType" SET description = 'x' WHERE name = 'ToDo'"""
			),
			"delete": lambda: frappe.db.sql("""DELETE FROM "tabDocField" WHERE parent = 'ToDo'"""),
			"set_value": lambda: frappe.db.set_value("DocType", "ToDo", "description", "x"),
		}
		for label, change in changes.items():
			with self.subTest(label):
				with self.assertRaisesRegex(
					psycopg.errors.InsufficientPrivilege, "standard DocType ToDo: app frappe owns"
				):
					change()
				frappe.db.rollback()
		with self.assertRaises(psycopg.errors.InsufficientPrivilege):
			frappe.db.sql(
				'INSERT INTO "tabDocType" (name, tenant) VALUES (%s, %s)',
				("Test Shared Write", get_shared_tenant("frappe")),
			)
		frappe.db.rollback()

	def test_doctypes_of_an_app_the_site_has_not_installed_are_hidden(self):
		name = f"Test Hidden {frappe.generate_hash(length=6)}"
		with shared_meta(HIDDEN_APP):
			frappe.db.sql('INSERT INTO "tabDocType" (name, module) VALUES (%s, %s)', (name, "Core"))
		self.addCleanup(self.delete_hidden_doctype, name)
		self.assertFalse(self.get_tenants(name))

		installed_apps = frappe.get_installed_apps()
		frappe.db.set_global("installed_apps", json.dumps([*installed_apps, HIDDEN_APP]))
		self.assertEqual(self.get_tenants(name), [get_shared_tenant(HIDDEN_APP)])
		frappe.db.rollback()

	def delete_hidden_doctype(self, name):
		frappe.db.rollback()
		with shared_meta(HIDDEN_APP):
			frappe.db.sql('DELETE FROM "tabDocType" WHERE name = %s', (name,))

	def test_reloading_a_standard_doctype_writes_its_shared_row(self):
		frappe.reload_doc("desk", "doctype", "todo", force=True)
		self.assertEqual(self.get_tenants("ToDo"), [get_shared_tenant("frappe")])
		self.assertIn("description", [field.fieldname for field in frappe.get_meta("ToDo").fields])

	def test_uninstall_keeps_the_shared_rows(self):
		delete_doctype_row("ToDo")
		self.assertEqual(self.get_tenants("ToDo"), [get_shared_tenant("frappe")])
		frappe.db.rollback()

	def test_an_orphan_shared_doctype_is_deleted_as_its_app(self):
		name = f"Test Orphan {frappe.generate_hash(length=6)}"
		with shared_meta("frappe"):
			frappe.db.sql('INSERT INTO "tabDocType" (name, module) VALUES (%s, %s)', (name, "Core"))
		self.addCleanup(self.delete_frappe_doctype, name)
		remove_orphan_doctypes()
		self.assertFalse(self.get_tenants(name))

	def delete_frappe_doctype(self, name):
		frappe.db.rollback()
		with shared_meta("frappe"):
			frappe.db.sql('DELETE FROM "tabDocType" WHERE name = %s', (name,))

	def test_reloading_an_unchanged_doctype_keeps_the_site_transaction(self):
		frappe.reload_doc("desk", "doctype", "todo")
		note = frappe.get_doc(doctype="Note", title=f"Test Reload {frappe.generate_hash(length=6)}").insert()
		frappe.reload_doc("desk", "doctype", "todo")
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Note", note.name))

	def test_custom_rows_on_a_shared_doctype_belong_to_the_site(self):
		link = frappe.get_doc(
			doctype="DocType Link",
			parent="ToDo",
			parenttype="DocType",
			parentfield="links",
			link_doctype="User",
			link_fieldname="name",
			custom=1,
		)
		link.db_insert()
		frappe.db.commit()
		self.addCleanup(self.delete_custom_link, link.name)
		frappe.clear_cache(doctype="ToDo")
		self.assertIn(link.name, [row.name for row in frappe.get_meta("ToDo").links])

		_, other_tenant = get_other_site_of_cell()
		with connect_to_cell(other_tenant) as other:
			rows = other.execute('SELECT 1 FROM "tabDocType Link" WHERE name = %s', (link.name,)).fetchall()
		self.assertFalse(rows)

	def delete_custom_link(self, name):
		frappe.db.delete("DocType Link", {"name": name})
		frappe.db.commit()
		frappe.clear_cache(doctype="ToDo")
