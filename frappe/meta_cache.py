import typing

import frappe
from frappe.cell import has_shared_meta, is_multitenant

if typing.TYPE_CHECKING:
	from frappe.model.meta import Meta

SITE_META_DOCTYPES_KEY = "site_meta_doctypes"
LARGE_TABLES_KEY = "cell_large_tables"
# (table, column that names the DocType, condition): rows that give a site its own meta of a DocType
SITE_META_SOURCES = (
	("DocType", "name", ("custom", 1)),
	("Custom Field", "dt", None),
	("Property Setter", "doc_type", None),
	("Custom DocPerm", "parent", None),
	("DocType Link", "parent", ("custom", 1)),
	("DocType Action", "parent", ("custom", 1)),
	("DocType State", "parent", ("custom", 1)),
)


class MetaCache:
	"""The cached meta of one DocType. In a cell with shared meta rows, every site with a standard
	DocType's app and no change to the DocType has the same meta, so Redis keeps one copy for the cell.
	Each request reads its own copy: code changes meta objects with site values, and one shared object
	would show them to other sites. Other meta is cached for each site."""

	def __init__(self, doctype: str):
		self.doctype = doctype
		self.site_key = f"doctype_meta::{doctype}"
		self.cell_key = f"{frappe.conf.cell}|doctype_meta::{doctype}"

	@property
	def is_shared(self) -> bool:
		return has_shared_meta() and self.doctype not in get_site_meta_doctypes()

	def get_meta(self) -> "Meta | None":
		if self.is_shared and (meta := self.get_cell_meta()):
			return meta
		return frappe.client_cache.get_value(self.site_key)

	def get_cell_meta(self) -> "Meta | None":
		meta = frappe.cache.get_value(self.cell_key, shared=True)
		if not meta:
			return None
		# install_app adds the app to the installed apps only after it syncs the app
		app = frappe.local.module_app.get(frappe.scrub(meta.module))
		if app != frappe.flags.in_install and app not in frappe.get_installed_apps():
			return None
		if hasattr(meta, "is_large_table"):
			meta.is_large_table = self.get_is_large_table(meta)
		return meta

	def set_meta(self, meta: "Meta"):
		if has_shared_meta() and not meta.get("custom") and self.doctype not in reload_site_meta_doctypes():
			frappe.cache.set_value(self.cell_key, meta, shared=True)
			if hasattr(meta, "is_large_table"):
				frappe.cache.hset(LARGE_TABLES_KEY, self.doctype, meta.is_large_table)
		else:
			frappe.client_cache.set_value(self.site_key, meta)

	def get_is_large_table(self, meta: "Meta") -> bool:
		"""The flag counts the site's own rows, so each site keeps its own."""
		is_large_table = frappe.cache.hget(LARGE_TABLES_KEY, self.doctype)
		if is_large_table is None:
			meta.check_if_large_table()
			is_large_table = meta.is_large_table
			frappe.cache.hset(LARGE_TABLES_KEY, self.doctype, is_large_table)
		return is_large_table

	def clear(self):
		frappe.client_cache.delete_value(self.site_key)
		if is_multitenant():
			frappe.cache.delete_value(self.cell_key, shared=True)
			frappe.cache.hdel(LARGE_TABLES_KEY, self.doctype)
			frappe.client_cache.delete_value(SITE_META_DOCTYPES_KEY)

	@staticmethod
	def clear_all():
		frappe.client_cache.delete_keys("doctype_meta::*")
		if is_multitenant():
			frappe.cache.delete_keys(f"{frappe.conf.cell}|doctype_meta::*", shared=True)
			frappe.cache.delete_value(LARGE_TABLES_KEY)
			frappe.client_cache.delete_value(SITE_META_DOCTYPES_KEY)


def get_site_meta_doctypes() -> set[str]:
	"""The DocTypes whose meta is the site's own: its custom DocTypes and the ones it changed."""
	return frappe.client_cache.get_value(SITE_META_DOCTYPES_KEY, generator=load_site_meta_doctypes)


def reload_site_meta_doctypes() -> set[str]:
	"""Read the set again before a meta goes to the cell: the cached set can come from before a change
	that this transaction made."""
	doctypes = load_site_meta_doctypes()
	frappe.client_cache.set_value(SITE_META_DOCTYPES_KEY, doctypes)
	return doctypes


def load_site_meta_doctypes() -> set[str]:
	# the query builder, not get_all: get_all reads meta, and meta reads this set
	doctypes = set()
	for table, column, condition in SITE_META_SOURCES:
		if not frappe.db.table_exists(table):
			continue
		# a new cell's core tables come from the bootstrap SQL, which has no `custom` column yet
		if condition and not frappe.db.has_column(table, condition[0]):
			continue
		query = frappe.qb.from_(table).select(column).distinct()
		if condition:
			query = query.where(frappe.qb.Field(condition[0]) == condition[1])
		doctypes.update(query.run(pluck=True))
	return doctypes
