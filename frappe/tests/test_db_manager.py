import subprocess
import sys

from frappe.tests import UnitTestCase


class TestHasTerminal(UnitTestCase):
	def test_a_process_in_a_new_session_has_no_terminal(self):
		# as Pilot starts frappe: `2>/dev/tty` fails there
		result = subprocess.run(
			[
				sys.executable,
				"-c",
				"from frappe.database.db_manager import has_terminal; print(has_terminal())",
			],
			start_new_session=True,
			capture_output=True,
			text=True,
			check=True,
		)
		self.assertEqual(result.stdout.strip(), "False")
