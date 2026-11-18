import mimetypes
import os
from pathlib import Path

from werkzeug.wrappers import Response
from werkzeug.wsgi import wrap_file

import frappe
from frappe.website.page_renderers.base_renderer import BaseRenderer
from frappe.website.utils import is_binary_file

UNSUPPORTED_STATIC_PAGE_TYPES = (
	"css",
	"html",
	"js",
	"json",
	"md",
	"py",
	"pyc",
	"pyo",
	"txt",
	"xml",
)


class StaticPage(BaseRenderer):
	__slots__ = ("file_path", "path")

	def __init__(self, path, http_status_code=None):
		super().__init__(path=path, http_status_code=http_status_code)
		self.set_file_path()

	def set_file_path(self):
		self.file_path = get_static_file_path(self.path, frappe.get_active_apps()) or ""

	def can_render(self):
		return self.is_valid_file_path() and self.file_path

	def is_valid_file_path(self):
		return is_valid_static_path(self.path)

	def render(self):
		# file descriptor to be left open, closed by middleware
		f = open(self.file_path, "rb")
		response = Response(wrap_file(frappe.local.request.environ, f), direct_passthrough=True)
		response.mimetype = mimetypes.guess_type(self.file_path)[0] or "application/octet-stream"
		return response


def is_valid_static_path(path: str) -> bool:
	extension = path.rsplit(".", 1)[-1] if "." in path else ""
	return extension not in UNSUPPORTED_STATIC_PAGE_TYPES


def get_static_file_path(path: str, apps: list[str]) -> Path | None:
	"""The binary file at `path` in the `www` folder of the first of `apps` that has one."""
	if not is_valid_static_path(path):
		return None
	for app in apps:
		app_path = Path(frappe.get_app_path(app, "www"))
		requested_path = (app_path / path).resolve()
		if (
			requested_path.is_relative_to(app_path)
			and requested_path.is_file()
			and is_binary_file(requested_path)
		):
			return requested_path
	return None
