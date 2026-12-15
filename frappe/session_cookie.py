"""Session cookie names and paths when one host serves many sites through an edge proxy.

The edge, the only client that can reach the web server, names the session cookie of the request's site with
X-Frappe-Session-Cookie and scopes the other cookies with X-Frappe-Cookie-Path. A "__Host-" cookie can only be
set by its own host, so a site on a sibling subdomain cannot plant a session on this one (cookie tossing).
Without these headers, cookies are as upstream Frappe sets them.
"""

import re

import frappe

SESSION_COOKIE = "sid"
HOST_PREFIX = "__Host-"
_NAME = re.compile(r"^__Host-[A-Za-z0-9_-]{1,64}$")
_PATH = re.compile(r"^/(?:[A-Za-z0-9_-]+/)*$")


def _request_header(name: str) -> str:
	request = getattr(frappe.local, "request", None)
	return (request.headers.get(name) if request is not None else None) or ""


def session_cookie_name() -> str:
	name = _request_header("X-Frappe-Session-Cookie")
	return name if _NAME.match(name) else SESSION_COOKIE


def cookie_name(key: str) -> str:
	"""The name a cookie has in the browser: the session cookie may be renamed by the edge."""
	return session_cookie_name() if key == SESSION_COOKIE else key


def cookie_path(name: str, path: str | None = "/") -> str:
	"""The path a cookie gets in the browser: its own path, under the edge's path for the site."""
	if name.startswith(HOST_PREFIX):
		return "/"  # required for a __Host- cookie
	path = path or "/"
	site_path = _request_header("X-Frappe-Cookie-Path")
	return site_path + path.lstrip("/") if _PATH.match(site_path) else path


def must_be_secure(name: str) -> bool:
	return name.startswith(HOST_PREFIX)
