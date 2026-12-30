"""
Small helpers shared by the app: whether the site may call outside services, NIPs, KSeF's moments in time,
errors as said to a person, and the database errors that pass
"""

import logging
import re
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, cstr, get_system_timezone, strip_html

KSEF_INVOICE = "KSeF Invoice"
CONNECTION = "KSeF Connection"
# The site config's switch every app of the bench checks before it calls an outside service
INTEGRATIONS_LIVE = "integrations_live"


class IntegrationsOff(Exception):
	"""
	The site calls no outside service: its `integrations_live` isn't set
	"""


# What turns it on, case aside; anything else, or nothing, is off
INTEGRATIONS_ON = ("1", "true", "yes", "on")


def integrations_live() -> bool:
	"""
	Whether this site may call outside services (KSeF, the VAT white list): only when the site's own
	site_config.json sets `integrations_live` to 1, true, yes or on (`bench --site <site> set-config -p
	integrations_live 1`). Not `frappe.conf`, which also takes common_site_config.json, shared by every site of
	the bench. Off unless set, so a site restored or copied from another never does.
	"""
	value = read_site_config().get(INTEGRATIONS_LIVE)
	if isinstance(value, bool):
		return value
	return cstr(value).strip().lower() in INTEGRATIONS_ON


def developer_mode() -> bool:
	"""
	Whether the site is in developer mode, as Frappe reads it (`frappe.conf`, the site config merged over the
	bench's `common_site_config.json`, so a bench-wide `developer_mode` counts for every site of the bench): a
	development site, never production
	"""
	return bool(cint(frappe.conf.get("developer_mode")))


def read_site_config() -> dict:
	"""
	The site's own site_config.json, without the bench's common_site_config.json; empty if it can't be read
	"""
	try:
		values = frappe.get_file_json(frappe.get_site_path("site_config.json"))
	except (OSError, ValueError):
		return {}
	return values if isinstance(values, dict) else {}


def skipped(what: str) -> None:
	"""
	A scheduled job or hook skipped while integrations are off: a warning in logs/ksef_bridge.log (and the
	site's), once a run (a job, a request)
	"""
	seen = frappe.flags.setdefault("ksef_bridge_skipped", set())
	if what in seen:
		return
	seen.add(what)
	logger = frappe.logger("ksef_bridge", allow_site=True)
	# Kept whatever the bench's log level (ERROR in production)
	if logger.level > logging.WARNING:
		logger.setLevel(logging.WARNING)
	logger.warning(f"{what}: skipped, as {INTEGRATIONS_LIVE} isn't set in the site's config")


def integrations_off_message(service: str) -> str:
	return _(
		"{0} isn't called: integrations are off on this site (its site config doesn't set integrations_live)"
	).format(service)


def require_integrations_live(service: str) -> None:
	"""
	Raise IntegrationsOff, saying so, unless the site may call outside services
	"""
	if not integrations_live():
		raise IntegrationsOff(integrations_off_message(service))


NIP_WEIGHTS = (6, 5, 7, 2, 3, 4, 5, 6, 7)
# KSeF writes fractions of a second with up to 7 digits; Python reads 6
FRACTION = re.compile(r"(\.\d{6})\d+")


def normalise_nip(value) -> str:
	"""
	A NIP as KSeF writes it: ten digits, without a PL prefix, spaces or dashes
	"""
	nip = re.sub(r"[\s\-]", "", cstr(value)).upper()
	return nip.removeprefix("PL")


def is_valid_nip(nip: str) -> bool:
	"""
	Whether a NIP has ten digits and its check digit is right
	"""
	if not re.fullmatch(r"[1-9]\d{9}", nip or ""):
		return False
	check = sum(int(digit) * weight for digit, weight in zip(nip, NIP_WEIGHTS, strict=False)) % 11
	return check != 10 and check == int(nip[9])


def parse_ksef_datetime(value) -> datetime | None:
	"""
	An aware datetime of one KSeF gives in ISO 8601 (with an offset, or Z), or None
	"""
	value = cstr(value).strip()
	if not value:
		return None
	value = FRACTION.sub(r"\1", value.replace("Z", "+00:00"))
	try:
		moment = datetime.fromisoformat(value)
	except ValueError:
		return None
	if moment.tzinfo is None:
		moment = moment.replace(tzinfo=UTC)
	return moment


def to_system_datetime(moment: datetime | None) -> datetime | None:
	"""
	An aware datetime as Frappe stores one: naive, in the system's time zone
	"""
	if moment is None:
		return None
	return moment.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)


def from_system_datetime(value) -> datetime | None:
	"""
	A Frappe Datetime (naive, the system's time zone), or a Date taken at its midnight, as an aware datetime
	"""
	if not value:
		return None
	if isinstance(value, str):
		value = datetime.fromisoformat(value)
	elif isinstance(value, date) and not isinstance(value, datetime):
		value = datetime.combine(value, time())
	return value.replace(tzinfo=ZoneInfo(get_system_timezone()))


def to_ksef_datetime(moment: datetime) -> str:
	"""
	An aware datetime as KSeF takes it: ISO 8601 in UTC, with milliseconds
	"""
	return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def error_text(error: Exception) -> str:
	"""
	What an error raised for a person says, without its HTML
	"""
	return strip_html(str(error)) or error.__class__.__name__


# The database failing for a moment (a deadlock, a lock waited for too long): never taken for the invoice's
# fault. The transaction is lost, so the job stops, rolled back, and the invoice is tried again.
TRANSIENT_ERRORS = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)
