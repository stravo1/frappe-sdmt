import contextlib
import multiprocessing
import os
import time
from collections.abc import Iterable
from functools import partial
from multiprocessing.pool import Pool

import frappe
from frappe.cell import Cell, allow_shared_ddl

# a worker process handles this many sites, then a new one starts, so per-site caches cannot grow without end
SITES_PER_WORKER = 50


class CellMigration:
	"""Migrate every site of a cell with the sites up. Stage one runs each site's `before_migrate` hooks and
	pre-model-sync patches, on one site first; stage two syncs the shared DocTypes once for the cell; stage
	three runs the rest of each site's migrate; and stage four deletes the shared DocTypes whose files are
	gone, once. Stages one and three run in parallel workers, and a failed site does not stop the others. A
	second run resumes an unfinished one and skips the sites it finished."""

	def __init__(self, cell: Cell, workers: int = 4, skip_failing: bool = False, new_run: bool = False):
		self.cell, self.workers, self.skip_failing, self.new_run = cell, workers, skip_failing, new_run
		self.failures: dict[str, str] = {}

	def run(self) -> dict[str, str]:
		"""Return the sites that failed, with their errors."""
		from filelock import FileLock

		if not self.cell.get_config().get("shared_meta"):
			raise frappe.ValidationError(
				f"Cell {self.cell.name} has no shared meta. Run bench share-cell-meta first."
			)
		lock_path = os.path.join(self.cell.sites_path, "..", "config", f"migrate_{self.cell.name}.lock")
		with FileLock(lock_path, timeout=1), self.cell.get_registry_connection() as registry:
			registry.autocommit = True
			self.migrate(registry)
		return self.failures

	def migrate(self, registry):
		from frappe.database.postgres.site_registry import (
			finish_migration,
			get_migrated_sites,
			set_site_migrated,
			start_migration,
		)

		migration, resumed = start_migration(registry, self.new_run)
		done = get_migrated_sites(registry, migration)
		sites = sorted(set(self.cell.get_site_tenants()) - done)
		print(
			f"{'Resuming' if resumed else 'Starting'} migration {migration} of cell {self.cell.name}: "
			f"{len(sites)} sites to migrate, {len(done)} done before"
		)

		with get_worker_pool(self.workers) as pool:
			installed_apps = self.run_first_stage(pool, sites)
			for site, apps in get_schema_sites(installed_apps, self.cell.sites_path).items():
				print(f"[schema] {pool.apply(sync_cell_schema, (self.cell.sites_path, site, apps))}")
			for site, _ in self.run_stage(pool, list(installed_apps), before_schema=False):
				set_site_migrated(registry, site)
			for site in get_schema_sites(installed_apps, self.cell.sites_path):
				print(f"[orphans] {pool.apply(remove_shared_orphans, (self.cell.sites_path, site))}")

		if not self.failures:
			finish_migration(registry, migration)

	def run_first_stage(self, pool: Pool, sites: list[str]) -> dict[str, list[str]]:
		"""Stage one on one site, then on the rest at once. A pre-model-sync patch can create a row of the
		shared meta (a new DocType), and sites that run it at the same time would each insert it."""
		installed_apps: dict[str, list[str]] = {}
		for index, site in enumerate(sites):
			installed_apps.update(self.run_stage(pool, [site], before_schema=True))
			if installed_apps:
				break
		else:
			return installed_apps
		installed_apps.update(self.run_stage(pool, sites[index + 1 :], before_schema=True))
		return installed_apps

	def run_stage(self, pool: Pool, sites: list[str], before_schema: bool) -> Iterable[tuple[str, list[str]]]:
		"""Yield each site that finished the stage, with its installed apps."""
		stage = "before" if before_schema else "after"
		migrate = partial(
			migrate_site, self.cell.sites_path, before_schema=before_schema, skip_failing=self.skip_failing
		)
		for count, (site, apps, error, seconds) in enumerate(pool.imap_unordered(migrate, sites), 1):
			print(
				f"[{stage} schema {count}/{len(sites)}] {site} {'failed: ' + error if error else 'done'} "
				f"in {seconds:.1f}s",
				flush=True,
			)
			if error:
				self.failures[site] = error
			else:
				yield site, apps


def get_worker_pool(workers: int) -> Pool:
	"""A pool that replaces each worker after SITES_PER_WORKER sites. Not ProcessPoolExecutor: with
	max_tasks_per_child it starts no new workers once the first ones exit (CPython gh-115634)."""
	return multiprocessing.get_context("spawn").Pool(workers, maxtasksperchild=SITES_PER_WORKER)


def get_schema_sites(installed_apps: dict[str, list[str]], sites_path: str) -> dict[str, list[str]]:
	"""For each app on any site, one site that has it, so its DocTypes import with the app's modules.
	Frappe comes first, then the apps in the order of apps.txt."""
	bench_apps = frappe.get_file_items(os.path.join(sites_path, "apps.txt"))
	schema_sites: dict[str, list[str]] = {}
	for app in ["frappe", *(app for app in bench_apps if app != "frappe")]:
		if site := next((site for site, apps in sorted(installed_apps.items()) if app in apps), None):
			schema_sites.setdefault(site, []).append(app)
	return schema_sites


def migrate_site(sites_path: str, site: str, before_schema: bool, skip_failing: bool):
	"""In a worker process: one stage of one site's migrate. Its output goes to the site's logs/migrate.log."""
	from frappe.migrate import DBQueryProgressMonitor, SiteMigration
	from frappe.utils.synchronization import filelock

	start, apps, error = time.monotonic(), None, None
	log_path = os.path.join(sites_path, site, "logs", "migrate.log")
	with open(log_path, "a") as log, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
		try:
			frappe.init(site, sites_path=sites_path)
			frappe.connect()
			frappe.flags.in_cell_migration = True
			migration = SiteMigration(skip_failing=skip_failing)
			migration.db_monitor = DBQueryProgressMonitor()
			with filelock("bench_migrate", timeout=1):
				migration.setUp()
				try:
					with allow_shared_ddl():
						run_site_stage(migration, before_schema)
					apps = frappe.get_installed_apps()
				finally:
					migration.tearDown()
		except Exception as exception:
			print(frappe.get_traceback())
			error = f"{type(exception).__name__}: {exception}"
		finally:
			frappe.destroy()
	return site, apps, error, time.monotonic() - start


def run_site_stage(migration, before_schema: bool):
	if before_schema:
		migration.pre_schema_updates()
		migration.run_pre_model_sync_patches()
		return
	migration.run_model_sync()
	sync_site_schema_tables()
	migration.post_schema_updates()


def sync_site_schema_tables():
	"""Bring the tables of the site's custom DocTypes, in its site schema, to the current standard columns."""
	for doctype in frappe.get_all("DocType", filters={"custom": 1, "is_virtual": 0}, pluck="name"):
		frappe.db.updatedb(doctype)
	frappe.db.commit()


def sync_cell_schema(sites_path: str, site: str, apps: list[str]) -> str:
	"""In a worker process, as the cell owner: the DocType files of the apps, once for the cell. Its output
	goes to the site's logs/migrate.log."""
	start = time.monotonic()
	log_path = os.path.join(sites_path, site, "logs", "migrate.log")
	with open(log_path, "a") as log, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
		sync_doctypes(sites_path, site, apps)
	return f"synced the DocTypes of {', '.join(apps)} on {site} in {time.monotonic() - start:.1f}s"


def remove_shared_orphans(sites_path: str, site: str) -> str:
	"""In a worker process: delete the shared DocTypes whose files are gone, once for the cell, after every
	site's migrate ran the patches that may still read them. Its output goes to the site's logs/migrate.log."""
	from frappe.model.sync import remove_orphan_doctypes

	start = time.monotonic()
	log_path = os.path.join(sites_path, site, "logs", "migrate.log")
	with open(log_path, "a") as log, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
		try:
			frappe.init(site, sites_path=sites_path)
			frappe.connect()
			frappe.flags.in_migrate = True
			remove_orphan_doctypes()
		except Exception as exception:
			print(frappe.get_traceback())
			return (
				f"could not delete the orphaned DocTypes on {site}: {type(exception).__name__}: {exception}"
			)
		finally:
			frappe.flags.in_migrate = False
			frappe.destroy()
	return f"deleted the orphaned DocTypes on {site} in {time.monotonic() - start:.1f}s"


def sync_doctypes(sites_path: str, site: str, apps: list[str]):
	from frappe.model.sync import sync_for
	from frappe.modules.patch_handler import _patch_mode

	try:
		frappe.init(site, sites_path=sites_path)
		frappe.connect()
		frappe.setup_module_map(include_all_apps=False)
		frappe.flags.in_migrate = True
		with allow_shared_ddl():
			_patch_mode(True)
			for app in apps:
				sync_for(app, doctypes_only=True)
			_patch_mode(False)
		frappe.clear_cache()
	finally:
		frappe.flags.in_migrate = False
		frappe.destroy()
