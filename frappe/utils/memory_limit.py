import resource

import frappe
from frappe.utils import cint


def set_memory_limit():
	"""Cap the address space of this process at `process_memory_limit_mb` from common_site_config, so a
	runaway request or job fails with MemoryError instead of exhausting the host. Off unless set.

	Call once, when a web or worker process starts; forked children inherit the limit. It counts virtual
	memory, so leave room for thread stacks and for programs the process runs, like a PDF renderer."""
	limit_mb = cint(frappe.get_conf().get("process_memory_limit_mb"))
	if limit_mb <= 0:
		return

	_soft, hard = resource.getrlimit(resource.RLIMIT_AS)
	limit = limit_mb * 1024 * 1024
	if hard != resource.RLIM_INFINITY:
		limit = min(limit, hard)
	resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
