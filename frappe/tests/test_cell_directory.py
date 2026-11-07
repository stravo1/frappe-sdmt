from unittest import skipUnless

import frappe
from frappe.cell import (
	_domain_sites,
	add_site_domain,
	find_domain_site,
	get_site_domains,
	is_multitenant,
	remove_site_domain,
)
from frappe.cell_directory import get_cell_directory
from frappe.tests import IntegrationTestCase


@skipUnless(is_multitenant(), "needs a cell site")
class TestCellDirectory(IntegrationTestCase):
	def setUp(self):
		self.directory = get_cell_directory(frappe.local.sites_path)
		if not self.directory:
			self.skipTest("the bench has no cell directory")

	def test_an_added_domain_routes_through_the_directory(self):
		domain = f"directory-{frappe.generate_hash(length=8)}.example.test"
		add_site_domain(domain)
		self.addCleanup(lambda: domain in get_site_domains() and remove_site_domain(domain))

		self.assertEqual(self.directory.get_domain_site(domain), frappe.local.site)
		_domain_sites.pop(domain, None)
		self.assertEqual(find_domain_site(domain, frappe.local.sites_path), frappe.local.site)

		remove_site_domain(domain)
		self.assertIsNone(self.directory.get_domain_site(domain))

	def test_the_router_map_names_the_cell_of_each_host(self):
		self.assertIn(f'\t"{frappe.local.site}" {frappe.conf.cell};', self.directory.get_router_map())

	def test_removing_a_site_from_its_old_cell_keeps_its_domains_in_the_new_cell(self):
		site = f"moved-{frappe.generate_hash(length=8)}.example.test"
		self.directory.add_domain("old-cell", site, site)
		self.directory.add_domain("new-cell", site, site)
		self.addCleanup(self.directory.remove_site, "new-cell", site)

		self.directory.remove_site("old-cell", site)
		self.assertEqual(self.directory.get_domain_site(site), site)
