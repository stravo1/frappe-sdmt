import csv
import os
import tempfile
from unittest.mock import patch

import frappe
from frappe.cell import is_multitenant, owner_connection
from frappe.cell_transfer import ROWS_FOLDER, SiteArchive, has_shared_meta_rows, move_site
from frappe.tests import IntegrationTestCase


class TestCellTransfer(IntegrationTestCase):
	def setUp(self):
		if not is_multitenant():
			self.skipTest("needs a cell site")

	def test_export_writes_only_the_site_rows(self):
		with tempfile.TemporaryDirectory() as folder, owner_connection():
			tables = SiteArchive(folder).export_rows(frappe.db.db_schema)
			with open(
				os.path.join(folder, ROWS_FOLDER, frappe.db.db_schema, "tabUser.csv"), newline=""
			) as file:
				tenants = {row["tenant"] for row in csv.DictReader(file)}
		self.assertEqual(tenants, {frappe.conf.tenant})
		self.assertIn("tabUser", tables)

	def test_import_refuses_a_cell_that_has_the_site(self):
		manifest = {"shared_meta_apps": [], "tables": {frappe.db.db_schema: {}}, "domains": []}
		with owner_connection(), self.assertRaisesRegex(frappe.ValidationError, "already has site"):
			SiteArchive("").check_cell(manifest)

	def test_the_meta_check_sees_the_rows_of_an_app(self):
		with owner_connection():
			self.assertTrue(has_shared_meta_rows("frappe"))
			self.assertFalse(has_shared_meta_rows("not_an_app"))

	def test_a_site_cannot_move_to_its_own_cell(self):
		with self.assertRaisesRegex(frappe.ValidationError, "already"):
			move_site(frappe.conf.cell, "", "")

	def test_the_old_cell_is_dropped_before_the_config_changes(self):
		"""update_site_config also changes frappe.conf, so a drop after it would delete the new copy."""
		old_cell, steps = frappe.conf.cell, []
		with (
			patch("frappe.cell_transfer.Cell"),
			patch("frappe.cell_transfer.set_site_suspended"),
			patch.object(SiteArchive, "export_site"),
			patch.object(SiteArchive, "import_site", return_value=("role", "password")),
			patch(
				"frappe.installer.drop_cell_site",
				side_effect=lambda: steps.append(("drop", frappe.conf.cell)),
			),
			patch(
				"frappe.installer.update_site_config",
				side_effect=lambda key, value: steps.append((key, value)),
			),
		):
			move_site("another-cell", "", "")
		self.assertEqual(
			steps,
			[("drop", old_cell), ("cell", "another-cell"), ("db_user", "role"), ("db_password", "password")],
		)
