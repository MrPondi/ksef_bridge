"""
What a KSeF token says of itself.

A token made with POST /tokens/rev2 reads `{reference number}|nip-{NIP}|exp-{YYYYMMDD}|…|{64 hex digits}`
(the pattern of GenerateTokenResponseRev2 in the Ministry's open-api.json): the reference number that
GET /tokens/rev2/{referenceNumber} takes, the context it was made in, and, when it was made with an expiry,
its last day. A token made before rev2 has no `exp-` part and doesn't expire.
"""

import re
from dataclasses import dataclass
from datetime import date

from frappe.utils import cstr

REFERENCE = re.compile(r"\d{8}-EC-[0-9A-F]{10}-[0-9A-F]{10}-[0-9A-F]{2}")
CONTEXT = re.compile(r"(nip|internalid)-([0-9\-]+)")
EXPIRY = re.compile(r"exp-(\d{4})(\d{2})(\d{2})")


@dataclass(frozen=True)
class TokenInfo:
	reference_number: str | None = None
	context_type: str | None = None
	context_value: str | None = None
	valid_to: date | None = None


def parse_token(token) -> TokenInfo:
	"""
	The reference number, context and expiry a token carries, as far as it carries them
	"""
	parts = cstr(token).strip().split("|")
	reference_number = context_type = context_value = valid_to = None
	if parts and REFERENCE.fullmatch(parts[0]):
		reference_number = parts[0]
	for part in parts[1:-1]:
		if match := CONTEXT.fullmatch(part):
			context_type, context_value = match.groups()
		elif match := EXPIRY.fullmatch(part):
			try:
				valid_to = date(*(int(group) for group in match.groups()))
			except ValueError:
				valid_to = None
	return TokenInfo(reference_number, context_type, context_value, valid_to)
