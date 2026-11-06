import frappe
from frappe.database.postgres.tenancy import TENANT_COLUMN
from frappe.query_builder.functions import Max


def get_next_counter(doctype: str, counter: str) -> int:
	"""A cell site counts its autoincrement names in its own Series row. A shared sequence would show
	every site how many records the others make. The first call starts after the site's highest name."""
	if row := frappe.db.sql(
		'UPDATE "tabSeries" SET current = current + 1 WHERE name = %s RETURNING current', (counter,)
	):
		return row[0][0]
	table = frappe.qb.DocType(doctype)
	last = frappe.qb.from_(table).select(Max(table.name)).run()[0][0] or 0
	return frappe.db.sql(
		f"""INSERT INTO "tabSeries" (name, current) VALUES (%s, %s)
		ON CONFLICT ({TENANT_COLUMN}, name) DO UPDATE SET current = "tabSeries".current + 1
		RETURNING current""",
		(counter, int(last) + 1),
	)[0][0]


def set_counter(counter: str, current: int):
	frappe.db.sql(
		f"""INSERT INTO "tabSeries" (name, current) VALUES (%s, %s)
		ON CONFLICT ({TENANT_COLUMN}, name) DO UPDATE SET current = excluded.current""",
		(counter, current),
	)


def rename_counter(old: str, new: str):
	frappe.db.sql('UPDATE "tabSeries" SET name = %s WHERE name = %s', (new, old))
