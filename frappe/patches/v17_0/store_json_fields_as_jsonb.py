import frappe
from frappe.cell import is_multitenant


def execute():
	"""In a cell, migrate-cell changes the shared tables, and a site changes only its site schema."""
	if frappe.db.db_type != "postgres":
		return

	from frappe.database.postgres.schema import convert_json_columns
	from frappe.database.postgres.tenancy import get_site_schema

	convert_json_columns(get_site_schema() if is_multitenant() else frappe.db.db_schema)
