GUARD_SETTING = "frappe.shared_ddl_guard"
ALLOW_SETTING = "frappe.shared_ddl"
GUARD_MODES = ("warn", "refuse")
DEFAULT_GUARD_MODE = "warn"
GUARD_FUNCTION = "frappe_guard_shared_ddl"
SHARED_SCHEMA = "public"

# An event trigger sees every DDL statement, whoever runs it. Only a superuser can create or drop one.
GUARD_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION {SHARED_SCHEMA}.{GUARD_FUNCTION}() RETURNS event_trigger LANGUAGE plpgsql AS $guard$
DECLARE
	changed text;
BEGIN
	IF current_setting('{ALLOW_SETTING}', true) = 'allowed' THEN
		RETURN;
	END IF;
	IF TG_EVENT = 'sql_drop' THEN
		SELECT string_agg(object_identity, ', ') INTO changed
		FROM pg_event_trigger_dropped_objects() WHERE schema_name = '{SHARED_SCHEMA}';
	ELSE
		SELECT string_agg(object_identity, ', ') INTO changed
		FROM pg_event_trigger_ddl_commands() WHERE schema_name = '{SHARED_SCHEMA}';
	END IF;
	IF changed IS NULL THEN
		RETURN;
	END IF;
	IF current_setting('{GUARD_SETTING}', true) = 'warn' THEN
		RAISE WARNING 'frappe shared DDL in % tenant %: % on % | %', current_database(),
			current_setting('frappe.tenant', true), TG_TAG, changed, left(current_query(), 500);
	ELSE
		RAISE EXCEPTION 'Shared tables change only in install-app and migrate: % on %', TG_TAG, changed;
	END IF;
END
$guard$
"""

GUARD_TRIGGER_SQL = (
	f"CREATE EVENT TRIGGER {GUARD_FUNCTION}_end ON ddl_command_end "
	f"EXECUTE FUNCTION {SHARED_SCHEMA}.{GUARD_FUNCTION}()",
	f"CREATE EVENT TRIGGER {GUARD_FUNCTION}_drop ON sql_drop EXECUTE FUNCTION {SHARED_SCHEMA}.{GUARD_FUNCTION}()",
)


def install_shared_ddl_guard(root_db):
	"""Create the guard in a cell database. `root_db` must log in as a superuser."""
	root_db.sql(GUARD_FUNCTION_SQL)
	for statement in GUARD_TRIGGER_SQL:
		root_db.sql(statement)


def get_guard_mode(conf) -> str:
	mode = conf.get("shared_ddl_guard") or DEFAULT_GUARD_MODE
	if mode not in GUARD_MODES:
		raise ValueError(f"shared_ddl_guard must be one of {GUARD_MODES}, not {mode!r}")
	return mode
