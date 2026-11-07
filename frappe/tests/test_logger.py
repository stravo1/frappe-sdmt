import logging

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils.logger import create_handler


class TestLogger(IntegrationTestCase):
	def test_a_log_line_names_its_site(self):
		handler = create_handler("frappe", stream_only=True)[0]
		record = logging.getLogger("frappe").makeRecord(
			"frappe", logging.ERROR, __file__, 1, "something failed", None, None
		)
		self.assertIn(f"ERROR frappe {frappe.local.site} something failed", handler.format(record))
