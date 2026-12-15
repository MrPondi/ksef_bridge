"""
Small helpers shared by the app: NIPs, KSeF's moments in time, and the database errors that pass
"""

import re
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import cstr, get_system_timezone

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


# The database failing for a moment (a deadlock, a lock waited for too long): never taken for the invoice's
# fault. The transaction is lost, so the job stops, rolled back, and the invoice is tried again.
TRANSIENT_ERRORS = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)
