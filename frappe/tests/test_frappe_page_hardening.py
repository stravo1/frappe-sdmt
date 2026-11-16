"""The frappe-sdmt hardening of frappe.page: what tenant code in the sandbox cannot reach, how much mail it
can send, how fast a new domain routes, and the process memory limit."""

import http.server
import json
import os
import resource
import socket
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

import frappe
import frappe.cell
import frappe.utils.safe_exec as safe_exec_utils
from frappe.cell import DOMAIN_LOOKUP_SECONDS, DOMAIN_MISS_SECONDS, find_domain_site
from frappe.tests import IntegrationTestCase
from frappe.utils.jinja import render_template
from frappe.utils.password import set_encrypted_password
from frappe.utils.safe_exec import SECRET_ATTRIBUTES, BlockedRequest, safe_exec

SECRET = "sdmt-hardening-secret"


def enable_sandbox():
	"""Like IntegrationTestCase.enable_safe_exec, without writing the bench's common_site_config.json."""
	return patch.object(safe_exec_utils, "is_safe_exec_enabled", return_value=True)


class RecordingHandler(http.server.BaseHTTPRequestHandler):
	"""Answers every request like a Frappe site would, and records it."""

	requests: list[str]

	def answer(self):
		self.requests.append(f"{self.command} {self.path}")
		status = 404 if self.path.startswith("/fail") else 200
		body = json.dumps({"message": "ok"}).encode()
		self.send_response(status)
		self.send_header("Content-Type", "application/json")
		self.send_header("Content-Length", str(len(body)))
		self.end_headers()
		self.wfile.write(body)

	do_GET = do_POST = do_PUT = answer

	def log_message(self, *args):
		pass


class TestSandboxFrappeClient(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.enterClassContext(enable_sandbox())

	def setUp(self):
		handler = type("Handler", (RecordingHandler,), {"requests": []})
		self.requests = handler.requests
		server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
		threading.Thread(target=server.serve_forever, daemon=True).start()
		self.addCleanup(server.server_close)
		self.addCleanup(server.shutdown)
		self.local_url = f"http://127.0.0.1:{server.server_address[1]}"

	def test_every_verb_to_localhost_is_blocked(self):
		calls = {
			"GET": "client.get_list('User')",
			"POST": "client.insert({'doctype': 'ToDo', 'description': 'x'})",
			"PUT": "client.update({'doctype': 'ToDo', 'name': 'x', 'description': 'y'})",
			"GET api": "client.get_api('frappe.ping')",
			"POST api": "client.post_api('frappe.ping')",
		}
		for verb, call in calls.items():
			with self.subTest(verb=verb):
				script = f"client = FrappeClient('{self.local_url}', api_key='k', api_secret='s')\n{call}"
				self.assertRaises(BlockedRequest, safe_exec, script)
		self.assertEqual(self.requests, [])

	def test_login_to_localhost_is_blocked(self):
		self.assertRaises(
			BlockedRequest, safe_exec, f"FrappeClient('{self.local_url}', 'Administrator', 'x')"
		)
		self.assertEqual(self.requests, [])

	def test_cloud_metadata_address_is_blocked(self):
		script = "FrappeClient('http://169.254.169.254', api_key='k', api_secret='s').get_api('x')"
		self.assertRaises(BlockedRequest, safe_exec, script)

	def test_a_public_host_is_reachable(self):
		try:
			socket.create_connection(("frappe.io", 443), timeout=5).close()
		except OSError:
			self.skipTest("no network")

		_globals, _locals = safe_exec("result = FrappeClient('https://frappe.io').get_api('ping')", None, {})
		self.assertEqual(_locals["result"], "pong")

	def test_the_client_session_cannot_be_used_around_the_guard(self):
		for script in (
			"FrappeClient('https://frappe.io').session.adapters",
			"FrappeClient('https://frappe.io').session.get_adapter('https://frappe.io')",
		):
			with self.subTest(script=script):
				self.assertRaises(SyntaxError, safe_exec, script)

	def test_an_error_response_does_not_hand_out_its_adapter(self):
		# the adapter's proxy_manager_for would open a connection without the guard
		script = f"""
try:
	frappe.make_get_request('{self.local_url}/fail')
except Exception as e:
	e.response.connection.proxy_manager_for('http://169.254.169.254')
"""
		with (
			patch.object(safe_exec_utils, "validate_request_url", lambda url: None),
			patch.object(safe_exec_utils, "validate_request_address", lambda ip: None),
		):
			self.assertRaisesRegex(SyntaxError, "SSRFGuardedAdapter", safe_exec, script)
		self.assertEqual(self.requests, ["GET /fail"])


class TestSandboxSecrets(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.enterClassContext(enable_sandbox())
		set_encrypted_password("User", "Administrator", SECRET, "api_secret")

	def assertBlocked(self, script: str, _globals: dict | None = None):
		with self.assertRaisesRegex(frappe.PermissionError, "hands out a secret"):
			safe_exec(script, _globals)

	def test_every_secret_attribute_is_blocked(self):
		holder = frappe._dict({name: SECRET for name in SECRET_ATTRIBUTES})
		for name in SECRET_ATTRIBUTES:
			with self.subTest(name=name):
				if name.startswith("_"):
					# RestrictedPython refuses the name when it compiles the script
					self.assertRaises(SyntaxError, safe_exec, f"holder.{name}", {"holder": holder})
				else:
					self.assertBlocked(f"holder.{name}", {"holder": holder})

	def test_a_password_field_cannot_be_decrypted(self):
		self.assertEqual(frappe.get_doc("User", "Administrator").get_password("api_secret"), SECRET)
		self.assertBlocked("frappe.get_doc('User', 'Administrator').get_password('api_secret')")

	def test_a_method_called_by_name_passes_the_guard(self):
		for dispatch in ("run_method", "run_trigger", "queue_action"):
			with self.subTest(dispatch=dispatch):
				self.assertBlocked(f"frappe.get_doc('User', 'Administrator').{dispatch}('get_password')")
		# other methods still run by name
		safe_exec("frappe.get_doc('User', 'Administrator').run_method('get_fullname')")

	def test_site_config_is_out_of_reach(self):
		for script in (
			"frappe.conf",
			"frappe.get_site_config()",
			"frappe.get_common_site_config()",
			"frappe.get_doc('User', 'Administrator').conf",
		):
			with self.subTest(script=script):
				self.assertBlocked(script)

	def test_the_site_config_mail_account_is_out_of_reach(self):
		operator_mail = {"mail_server": "smtp.example.com", "mail_password": SECRET}
		with patch.dict(frappe.conf, operator_mail):
			for method in ("get_account_details_from_site_config", "find_outgoing", "find_from_config"):
				with self.subTest(method=method):
					self.assertBlocked(f"frappe.new_doc('Email Account').{method}()")

	def test_an_ai_provider_key_is_out_of_reach(self):
		if "builder" not in frappe.get_installed_apps():
			self.skipTest("needs Builder")
		provider = frappe.new_doc("Builder AI Provider", provider_name="Hardening Test", api_key=SECRET)
		self.assertBlocked("provider.resolved_key()", {"provider": provider})

	def test_a_template_cannot_decrypt_a_password_field(self):
		doc = frappe.get_doc("User", "Administrator")
		self.assertRaisesRegex(
			Exception, "unsafe", render_template, "{{ doc.get_password('api_secret') }}", {"doc": doc}
		)


class TestSandboxSendmail(IntegrationTestCase):
	member = "sdmt-member@example.com"
	disabled_member = "sdmt-disabled@example.com"
	outsider = "sdmt-outsider@example.com"

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.enterClassContext(enable_sandbox())
		cls.make_user(cls.member, enabled=1)
		cls.make_user(cls.disabled_member, enabled=0)
		cls.make_user(cls.outsider, enabled=1, roles=[])

	@classmethod
	def make_user(cls, email: str, enabled: int, roles: tuple = ("Website Manager",)):
		user = frappe.get_doc(
			doctype="User", email=email, first_name="Hardening", enabled=enabled, send_welcome_email=0
		)
		user.insert(ignore_permissions=True)
		user.add_roles(*roles)

	def setUp(self):
		self.enterContext(patch.object(safe_exec_utils, "is_multitenant", return_value=True))
		# with no outgoing account, muted mail still goes into the queue
		self.enterContext(patch.dict(frappe.flags, {"mute_emails": True}))
		frappe.cache.delete(frappe.cache.make_key(f"sandbox_mail:{frappe.utils.nowdate()}"))

	def send(self, **kwargs):
		# RestrictedPython has no ** in calls, so the arguments go into the script
		arguments = "".join(f", {key}={value!r}" for key, value in kwargs.items())
		safe_exec(f"frappe.sendmail(subject='Hardening', message='m'{arguments})")

	def queued_to(self, address: str) -> int:
		return frappe.db.count("Email Queue Recipient", {"recipient": address})

	def test_a_member_can_be_mailed(self):
		self.send(recipients=[f"Member <{self.member}>"])
		self.assertTrue(self.queued_to(f"Member <{self.member}>"))

	def test_an_outsider_is_refused_in_any_recipient_field(self):
		queued = self.queued_to(self.outsider)
		for field, value in (
			("recipients", [self.outsider]),
			("recipients", f"{self.member}, {self.outsider}"),
			("cc", [self.outsider]),
			("bcc", self.outsider),
			("recipients", [self.disabled_member]),
		):
			with self.subTest(field=field, value=value):
				kwargs = {"recipients": [self.member], field: value}
				self.assertRaisesRegex(frappe.PermissionError, "only send email", self.send, **kwargs)
		self.assertEqual(self.queued_to(self.outsider), queued)

	def test_a_positional_cc_is_checked_too(self):
		# cc is the 19th parameter of frappe.sendmail
		args = [[self.member], "", "Hardening", "m", *([None] * 14), [self.outsider]]
		with self.assertRaises(frappe.PermissionError):
			safe_exec(f"frappe.sendmail({', '.join(map(repr, args))})")

	def test_a_form_notification_address_can_be_mailed(self):
		with patch.dict(frappe.conf, {"form_notification_recipients": ["forms@example.com"]}):
			self.send(recipients=["forms@example.com"])
		self.assertTrue(self.queued_to("forms@example.com"))

	def test_mail_stops_at_the_daily_limit(self):
		with patch.dict(frappe.conf, {"sandbox_mail_daily_limit": 2}):
			self.send(recipients=[self.member])
			self.send(recipients=[self.member])
			self.assertRaises(frappe.RateLimitExceededError, self.send, recipients=[self.member])
			# a refused call does not use up the budget
			sent = frappe.cache.get(frappe.cache.make_key(f"sandbox_mail:{frappe.utils.nowdate()}"))
			self.assertEqual(int(sent), 2)

	def test_a_classic_site_mails_anyone(self):
		with patch.object(safe_exec_utils, "is_multitenant", return_value=False):
			self.send(recipients=[self.outsider])
		self.assertTrue(self.queued_to(self.outsider))


class TestDomainLookupCache(IntegrationTestCase):
	domain = "sdmt-fresh-domain.example.com"

	def setUp(self):
		self.sites = {}
		self.lookups = []
		self.now = 1000.0
		test = self

		class Directory:
			def get_domain_site(self, domain):
				test.lookups.append(domain)
				return test.sites.get(domain)

		frappe.cell._domain_sites.pop(self.domain, None)
		self.addCleanup(frappe.cell._domain_sites.pop, self.domain, None)
		self.enterContext(patch("frappe.cell_directory.get_cell_directory", return_value=Directory()))
		self.enterContext(patch.object(frappe.cell.time, "monotonic", lambda: self.now))

	def find(self, after_seconds: float) -> str | None:
		self.now += after_seconds
		return find_domain_site(self.domain, frappe.local.sites_path)

	def test_a_miss_is_kept_for_five_seconds(self):
		self.assertEqual(DOMAIN_MISS_SECONDS, 5)
		self.assertIsNone(self.find(0))
		self.sites[self.domain] = "s-claimed"
		self.assertIsNone(self.find(DOMAIN_MISS_SECONDS - 1))
		self.assertEqual(self.find(1.1), "s-claimed")
		self.assertEqual(len(self.lookups), 2)

	def test_a_hit_is_kept_for_sixty_seconds(self):
		self.assertEqual(DOMAIN_LOOKUP_SECONDS, 60)
		self.sites[self.domain] = "s-claimed"
		self.assertEqual(self.find(0), "s-claimed")
		del self.sites[self.domain]
		self.assertEqual(self.find(DOMAIN_LOOKUP_SECONDS - 1), "s-claimed")
		self.assertIsNone(self.find(1.1))
		self.assertEqual(len(self.lookups), 2)


class TestProcessMemoryLimit(IntegrationTestCase):
	"""Each check runs in a new Python process, so the test runner keeps its own limit."""

	def run_python(self, code: str, config: dict) -> list[str]:
		with tempfile.TemporaryDirectory() as sites_path:
			with open(os.path.join(sites_path, "common_site_config.json"), "w") as config_file:
				json.dump(config, config_file)
			process = subprocess.run(
				[sys.executable, "-c", code],
				cwd=sites_path,
				env={**os.environ, "SITES_PATH": sites_path},
				capture_output=True,
				text=True,
				timeout=120,
			)
		self.assertEqual(process.returncode, 0, process.stderr)
		return process.stdout.split()

	def test_the_limit_is_off_by_default(self):
		code = """
import resource
from frappe.utils.memory_limit import set_memory_limit
set_memory_limit()
print(resource.getrlimit(resource.RLIMIT_AS)[0])
"""
		inherited = resource.getrlimit(resource.RLIMIT_AS)[0]
		self.assertEqual(self.run_python(code, {}), [str(inherited)])

	def test_an_allocation_over_the_limit_fails(self):
		code = """
import resource
from frappe.utils.memory_limit import set_memory_limit
set_memory_limit()
print(resource.getrlimit(resource.RLIMIT_AS)[0])
try:
	bytearray(1024 * 1024 * 1024)
	print("allocated")
except MemoryError:
	print("MemoryError")
"""
		limit, outcome = self.run_python(code, {"process_memory_limit_mb": 768})
		self.assertEqual(int(limit), 768 * 1024 * 1024)
		self.assertEqual(outcome, "MemoryError")

	def test_a_web_process_sets_the_limit_at_start(self):
		code = "import resource\nimport frappe.app\nprint(resource.getrlimit(resource.RLIMIT_AS)[0])"
		self.assertEqual(self.run_python(code, {"process_memory_limit_mb": 4096}), [str(4096 * 1024 * 1024)])

	def test_a_worker_sets_the_limit_at_start(self):
		code = """
import resource
from unittest.mock import patch
import frappe.utils.background_jobs as jobs

class Worker:
	def __init__(self, *args, **kwargs):
		pass

	def work(self, **kwargs):
		print(resource.getrlimit(resource.RLIMIT_AS)[0])

with (
	patch.object(jobs, "FrappeBaseWorker", Worker),
	patch.object(jobs, "get_redis_conn"),
	patch.object(jobs, "get_queue_list", return_value=[]),
	patch("os.nice"),
):
	jobs.start_worker(burst=True)
"""
		self.assertEqual(self.run_python(code, {"process_memory_limit_mb": 4096}), [str(4096 * 1024 * 1024)])
