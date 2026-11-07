import os
import tempfile
from unittest.mock import patch

import frappe
from frappe.cell_migration import get_schema_sites, get_worker_pool
from frappe.model.sync import sync_for
from frappe.tests import IntegrationTestCase


class TestCellMigration(IntegrationTestCase):
	def test_the_pool_replaces_workers_that_reach_their_site_limit(self):
		with patch("frappe.cell_migration.SITES_PER_WORKER", 1), get_worker_pool(2) as pool:
			results = pool.imap_unordered(abs, range(-5, 0))
			self.assertEqual(sorted(results.next(timeout=60) for _ in range(5)), [1, 2, 3, 4, 5])

	def test_each_app_syncs_on_a_site_that_has_it(self):
		with tempfile.TemporaryDirectory() as sites_path:
			with open(os.path.join(sites_path, "apps.txt"), "w") as apps_file:
				apps_file.write("builder\nfrappe\ncrm\n")
			installed_apps = {"b.localhost": ["frappe", "builder"], "a.localhost": ["frappe"]}
			self.assertEqual(
				get_schema_sites(installed_apps, sites_path),
				{"a.localhost": ["frappe"], "b.localhost": ["builder"]},
			)

	def test_the_schema_sync_imports_only_doctypes(self):
		with (
			patch("frappe.model.sync.import_file_by_path", return_value=False) as import_file,
			patch("frappe.model.sync.sync_site_rows_of_shared_meta") as sync_site_rows,
			patch("frappe.model.sync.import_desktop_icon_fixtures") as import_icons,
		):
			sync_for("frappe", doctypes_only=True)

		folders = {
			os.path.basename(os.path.dirname(os.path.dirname(call.args[0])))
			for call in import_file.call_args_list
		}
		self.assertEqual(folders, {"doctype"})
		self.assertIn(
			frappe.get_app_path("frappe", "core", "doctype", "user", "user.json"),
			[call.args[0] for call in import_file.call_args_list],
		)
		sync_site_rows.assert_not_called()
		import_icons.assert_not_called()
