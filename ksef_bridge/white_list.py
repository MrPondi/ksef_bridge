"""
The VAT white list (Wykaz podatników VAT, https://wl-api.mf.gov.pl): whether a bank account is one a VAT payer
registered. Free, without a key. A payment over 15,000 zł to an account off the list loses its tax deduction,
so an invoice's account is checked before it is paid.
"""

import re

import frappe
import requests
from frappe.utils import cstr

URL = "https://wl-api.mf.gov.pl/api/check/nip/{nip}/bank-account/{account}"
TIMEOUT = 15


def normalise_account(value) -> str:
	"""
	A Polish account number (NRB) as 26 digits, without PL or spaces; another IBAN as it is, without spaces
	"""
	account = re.sub(r"[\s\-]", "", cstr(value)).upper()
	return account[2:] if account.startswith("PL") and len(account) == 28 else account


def is_account_on_white_list(nip: str, account: str, date: str) -> bool | None:
	"""
	Whether the white list has this account for this NIP on that date, or None when it couldn't be asked
	"""
	account = normalise_account(account)
	if not re.fullmatch(r"\d{26}", account):
		return None
	if frappe.in_test and not frappe.flags.live_test:
		raise AssertionError("Tests must not call the VAT white list: only live tests (tests/live) may")
	try:
		response = requests.get(URL.format(nip=nip, account=account), params={"date": date}, timeout=TIMEOUT)
		body = response.json() if response.ok else None
	except (requests.RequestException, ValueError):
		return None
	assigned = ((body or {}).get("result") or {}).get("accountAssigned")
	return {"TAK": True, "NIE": False}.get(assigned)
