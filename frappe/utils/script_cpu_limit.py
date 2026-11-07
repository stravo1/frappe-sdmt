import sys
import threading
import time
from contextlib import contextmanager
from types import CodeType

import frappe
from frappe import _

# sys.monitoring tool ids 0 to 2 and 5 are taken by debuggers, coverage, profilers and optimizers
TOOL_ID = 4
TOOL_NAME = "frappe.server_script_cpu_limit"
_deadlines = threading.local()
_register_lock = threading.Lock()


class ServerScriptCPULimitExceeded(frappe.ValidationError):
	pass


@contextmanager
def script_cpu_limit(code: CodeType):
	"""Stop the script once its thread has used `server_script_cpu_limit` seconds of CPU time. Only the
	script's own code objects send line events, so Frappe code runs untraced, and its CPU time counts at
	the script's next line. Database time is not CPU time: the statement timeout covers it."""
	seconds = frappe.conf.get("server_script_cpu_limit")
	if not seconds:
		yield
		return
	register_tool()
	enable_line_events(code)
	previous = getattr(_deadlines, "deadline", None)
	_deadlines.deadline = min(previous or float("inf"), time.thread_time() + float(seconds))
	_deadlines.seconds = seconds
	try:
		yield
	finally:
		_deadlines.deadline = previous


def register_tool():
	monitoring = sys.monitoring
	with _register_lock:
		tool = monitoring.get_tool(TOOL_ID)
		if tool == TOOL_NAME:
			return
		if tool is not None:
			raise RuntimeError(
				f"sys.monitoring tool {TOOL_ID} is taken by {tool}, so scripts cannot be limited"
			)
		monitoring.use_tool_id(TOOL_ID, TOOL_NAME)
		monitoring.register_callback(TOOL_ID, monitoring.events.LINE, check_deadline)


def enable_line_events(code: CodeType):
	sys.monitoring.set_local_events(TOOL_ID, code, sys.monitoring.events.LINE)
	for constant in code.co_consts:
		if isinstance(constant, CodeType):
			enable_line_events(constant)


def check_deadline(code: CodeType, line: int):
	deadline = getattr(_deadlines, "deadline", None)
	if deadline is not None and time.thread_time() > deadline:
		# the deadline stays: a script that catches this gets it again on its next line
		raise ServerScriptCPULimitExceeded(
			_("The script stopped after {0} seconds of CPU time, its limit").format(_deadlines.seconds)
		)
