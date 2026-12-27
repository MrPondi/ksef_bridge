"""
The VAT white list (Wykaz podatników VAT, https://wykazpodatnikowvat.mf.gov.pl): whether a bank account is one a VAT payer
registered. Free, without a key. A payment over 15,000 zł to an account off the list loses its tax deduction,
so an invoice's account is checked before it is paid. Never asked from a site whose site config doesn't set
`integrations_live`.
"""

import re

import frappe
import httpx
from frappe.utils import cstr

from ksef_bridge.utils import require_integrations_live

URL = "https://wykazpodatnikowvat.mf.gov.pl/api/check/nip/{nip}/bank-account/{account}"
TIMEOUT = 15
SERVICE = "The VAT white list"


def normalise_account(value) -> str:
	"""
	A Polish account number (NRB) as 26 digits, without PL or spaces; another IBAN as it is, without spaces
	"""
	account = re.sub(r"[\s\-]", "", cstr(value)).upper()
	return account[2:] if account.startswith("PL") and len(account) == 28 else account


def is_account_on_white_list(nip: str, account: str, date: str) -> bool | None:
	"""
	Whether the white list has this account for this NIP on that date, or None when it couldn't be asked.
	Raises IntegrationsOff on a site whose integrations are off.
	"""
	account = normalise_account(account)
	if not re.fullmatch(r"\d{26}", account):
		return None
	if frappe.in_test and not frappe.flags.live_test:
		raise AssertionError("Tests must not call the VAT white list: only live tests (tests/live) may")
	require_integrations_live(SERVICE)
	try:
		response = httpx.get(URL.format(nip=nip, account=account), params={"date": date}, timeout=TIMEOUT)
		body = response.json() if response.is_success else None
	except httpx.HTTPError, ValueError:
		return None
	assigned = ((body or {}).get("result") or {}).get("accountAssigned")
	return {"TAK": True, "NIE": False}.get(assigned)
