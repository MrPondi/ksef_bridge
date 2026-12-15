"""
What the tests work on, made inside the test's transaction, which IntegrationTestCase rolls back: a company
of their own with its chart of accounts, its KSeF Connection, a Supplier of the seller's NIP with its bank
account, and Items, and invoices as KSeF's
TEST environment really gave them (`data/`: sent there from the random NIP 7494126630 to the random NIP
9068434580, and pulled back, in December 2026; the app no longer reaches TEST). Nothing is committed. It needs a site whose setup wizard is done, as
the dev site's is and CI's (`setup_site` below).
"""

import json
import os
from copy import deepcopy

import frappe
from frappe.utils import getdate

COMPANY = "_Test KSeF Bridge"
ABBR = "_TKB"
# The random NIPs of the invoices in data/: never a real company's
BUYER_NIP = "9068434580"
SELLER_NIP = "7494126630"
SUPPLIER = "_Test KSeF Seller"
# The account the invoices in data/ ask to be paid to
SELLER_ACCOUNT = "34141506133293878941564600"
DATA = os.path.join(os.path.dirname(__file__), "data")
# What the invoices in data/ are
VAT = "vat"
SPLIT_PAYMENT = "mpp"
CORRECTION = "kor"
ITEMS = {
	"DON-30-ANT": "_Test KSeF Donica",
	"ZIE-UNI-20L": "_Test KSeF Ziemia",
	"SEK-PRO-200": "_Test KSeF Sekator",
}


def read_xml(kind: str) -> bytes:
	with open(os.path.join(DATA, f"invoice-{kind}.xml"), "rb") as file:
		return file.read()


def read_metadata(kind: str, **values) -> dict:
	with open(os.path.join(DATA, "metadata.json")) as file:
		meta = deepcopy(json.load(file)[kind])
	meta.update(values)
	return meta


def clear_stored_invoices(names: list[str] | None = None) -> None:
	"""
	Remove, inside the test's transaction, KSeF Invoices a site already holds (by default those of data/): a
	site that pulled them for real stored the same KSeF numbers. The rollback puts them back.
	"""
	if names is None:
		with open(os.path.join(DATA, "metadata.json")) as file:
			names = [meta["ksefNumber"] for meta in json.load(file).values()]
	if not names:
		return
	frappe.db.set_value("Purchase Invoice", {"ksef_number": ("in", names)}, "ksef_number", None)
	for doctype in ("KSeF Invoice Item", "KSeF Invoice Tax", "KSeF Invoice Extra Data"):
		frappe.db.delete(doctype, {"parent": ("in", names), "parenttype": "KSeF Invoice"})
	frappe.db.delete("KSeF Invoice", {"name": ("in", names)})


def make_company() -> str:
	if not frappe.db.exists("Company", COMPANY):
		frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": COMPANY,
				"abbr": ABBR,
				"default_currency": "PLN",
				"country": "Poland",
				"chart_of_accounts": "Standard",
				"tax_id": f"PL{BUYER_NIP}",
			}
		).insert()
	return COMPANY


def make_fiscal_year(date) -> None:
	"""
	A Fiscal Year of the company that has the date, unless one has it
	"""
	from erpnext.accounts.utils import FiscalYearError, get_fiscal_year

	try:
		get_fiscal_year(date, company=COMPANY)
		return
	except FiscalYearError:
		pass
	year = getdate(date).year
	frappe.get_doc(
		{
			"doctype": "Fiscal Year",
			"year": f"{year} {ABBR}",
			"year_start_date": f"{year}-01-01",
			"year_end_date": f"{year}-12-31",
			"companies": [{"company": COMPANY}],
		}
	).insert()


def make_input_vat_account() -> str:
	name = f"VAT naliczony - {ABBR}"
	if not frappe.db.exists("Account", name):
		parent = frappe.db.get_value(
			"Account", {"company": COMPANY, "account_type": "Tax", "is_group": 1}, "name"
		) or frappe.db.get_value("Account", {"company": COMPANY, "root_type": "Asset", "is_group": 1}, "name")
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "VAT naliczony",
				"company": COMPANY,
				"parent_account": parent,
				"account_type": "Tax",
			}
		).insert()
	return name


def make_supplier() -> str:
	if not frappe.db.exists("Supplier", SUPPLIER):
		frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": SUPPLIER,
				"supplier_group": get_leaf("Supplier Group"),
				"tax_id": f"PL {SELLER_NIP[:3]}-{SELLER_NIP[3:6]}-{SELLER_NIP[6:8]}-{SELLER_NIP[8:]}",
			}
		).insert()
	return SUPPLIER


def make_bank_account(supplier: str = SUPPLIER, account: str = SELLER_ACCOUNT) -> str:
	"""
	The Supplier's bank account, as the invoices in data/ give it
	"""
	if not frappe.db.exists("Bank", "_Test KSeF Bank"):
		frappe.get_doc({"doctype": "Bank", "bank_name": "_Test KSeF Bank"}).insert()
	if name := frappe.db.get_value("Bank Account", {"party_type": "Supplier", "party": supplier}):
		return name
	return (
		frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": f"{supplier} {account[-4:]}",
				"bank": "_Test KSeF Bank",
				"party_type": "Supplier",
				"party": supplier,
				"bank_account_no": account,
			}
		)
		.insert()
		.name
	)


def make_items(with_supplier_codes: bool = True) -> dict:
	"""
	The Items of the invoices' lines: found by the seller's code, unless told otherwise
	"""
	supplier = make_supplier()
	for code, name in ITEMS.items():
		if frappe.db.exists("Item", name):
			continue
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": name,
				"item_name": name,
				"item_group": get_leaf("Item Group"),
				"stock_uom": "Nos",
				"is_stock_item": 0,
				"supplier_items": [{"supplier": supplier, "supplier_part_no": code}]
				if with_supplier_codes
				else [],
			}
		).insert()
	return ITEMS


def get_leaf(doctype: str) -> str:
	return frappe.get_all(doctype, filters={"is_group": 0}, order_by="lft", pluck="name", limit=1)[0]


def make_connection(make_invoices: bool = False, **values):
	"""
	The company's KSeF Connection on DEMO, enabled, with a token for the buyer's NIP; making Purchase
	Invoices when told
	"""
	make_company()
	if frappe.db.exists("KSeF Connection", COMPANY):
		frappe.delete_doc("KSeF Connection", COMPANY, force=True)
	doc = frappe.get_doc(
		{
			"doctype": "KSeF Connection",
			"company": COMPANY,
			"enabled": 1,
			"environment": "DEMO",
			"nip": BUYER_NIP,
			"ksef_token": make_token(),
			"sync_from": "2026-12-01",
			"draft_purchase_invoices": 1 if make_invoices else 0,
			"input_vat_account": make_input_vat_account() if make_invoices else None,
			**values,
		}
	)
	doc.insert()
	return doc


def make_token(nip: str = BUYER_NIP, expires: str | None = "20271213") -> str:
	"""
	A made-up KSeF token in the rev2 format
	"""
	parts = ["20261201-EC-0000000000-0000000000-00", f"nip-{nip}"]
	if expires:
		parts.append(f"exp-{expires}")
	parts.append("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	return "|".join(parts)


def setup_site() -> None:
	"""
	ERPNext's setup wizard, for CI's fresh site (`bench execute ksef_bridge.tests.fixtures.setup_site`)
	"""
	from frappe.desk.page.setup_wizard.setup_wizard import setup_complete

	if frappe.is_setup_complete():
		return
	year = getdate().year
	setup_complete(
		{
			"language": "English",
			"email": "test@erpnext.com",
			"full_name": "Test User",
			"password": "test",
			"country": "Poland",
			"timezone": "Europe/Warsaw",
			"currency": "PLN",
			"company_name": "KSeF Bridge CI",
			"company_abbr": "KBCI",
			"chart_of_accounts": "Standard",
			"fy_start_date": f"{year}-01-01",
			"fy_end_date": f"{year}-12-31",
			"enable_telemetry": 0,
		}
	)
	frappe.db.commit()
