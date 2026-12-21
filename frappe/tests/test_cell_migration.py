import io
import os
import tempfile
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

import frappe
from frappe.cell import Cell
from frappe.cell_migration import CellMigration, get_schema_sites, get_worker_pool
from frappe.model.sync import get_app_doctypes, sync_for
from frappe.tests import IntegrationTestCase
from frappe.utils.doctor import get_sites_with_pending_jobs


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

	def test_stage_one_migrates_the_first_site_alone(self):
		pool = MagicMock()
		pool.imap_unordered.side_effect = lambda migrate, sites: [(site, [], None, 0) for site in sites]
		migration = CellMigration(MagicMock())
		with redirect_stdout(io.StringIO()):
			list(migration.run_stage(pool, ["a", "b", "c"], before_schema=True))
			list(migration.run_stage(pool, ["a", "b", "c"], before_schema=False))
		batches = [call.args[1] for call in pool.imap_unordered.call_args_list]
		self.assertEqual(batches, [["a"], ["b", "c"], ["a", "b", "c"]])

	def test_an_app_doctype_with_no_file_is_an_orphan(self):
		rows = [frappe._dict(name="User", module="Core"), frappe._dict(name="Gone Doctype", module="Core")]
		with patch("frappe.model.sync.frappe.get_all", return_value=rows):
			doctypes = get_app_doctypes("frappe")
		self.assertEqual(
			{doctype.name: doctype.has_file for doctype in doctypes}, {"User": True, "Gone Doctype": False}
		)

	def test_one_look_at_the_queues_finds_each_given_site_with_a_job(self):
		queue = MagicMock()
		queue.get_job_ids.return_value = ["a.localhost||1", "c.localhost||2"]
		queue.started_job_registry.get_job_ids.return_value = ["b.localhost||3", "a.localhost.au||4"]
		with (
			patch("frappe.utils.doctor.get_queue_list", return_value=["default", "long"]),
			patch("frappe.utils.doctor.get_queue", return_value=queue),
		):
			pending = get_sites_with_pending_jobs({"a.localhost", "b.localhost", "d.localhost"})
		self.assertEqual(pending, {"a.localhost", "b.localhost"})

	def test_a_cell_cache_clear_deletes_the_keys_of_its_sites_and_cell_only(self):
		keys = {b"x.localhost|pilot-test": True, b"cellx|pilot-test": True, b"other.localhost|pilot-test": False}
		for key in keys:
			frappe.cache.set(key, 1)
		try:
			with patch.object(Cell, "get_site_tenants", return_value={"x.localhost": "t1"}):
				Cell("cellx").clear_cache()
			self.assertEqual({key: not frappe.cache.exists(key, shared=True) for key in keys}, keys)
		finally:
			frappe.cache.delete(*keys)
