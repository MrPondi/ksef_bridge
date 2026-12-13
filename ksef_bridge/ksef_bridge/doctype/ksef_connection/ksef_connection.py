# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

"""
A company's connection to KSeF: its context (the NIP), its KSeF token, the pull's state, and which sellers'
invoices become Purchase Invoices
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, date_diff, getdate, today

from ksef_bridge.client import KSeFClient, KSeFError
from ksef_bridge.ksef_token import parse_token
from ksef_bridge.utils import is_valid_nip, normalise_nip

# Days before the token's last day on which System and Accounts Managers are reminded
REMINDER_DAYS = (30, 14, 7, 3, 1, 0)


class KSeFConnection(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from ksef_bridge.ksef_bridge.doctype.ksef_connection_supplier.ksef_connection_supplier import (
			KSeFConnectionSupplier,
		)

		company: DF.Link
		draft_purchase_invoices: DF.Check
		enabled: DF.Check
		environment: DF.Literal["TEST", "DEMO", "PROD"]
		input_vat_account: DF.Link | None
		ksef_token: DF.Password | None
		last_pull_message: DF.SmallText | None
		last_pull_on: DF.Datetime | None
		log_all_requests: DF.Check
		nip: DF.Data
		suppliers: DF.Table[KSeFConnectionSupplier]
		sync_from: DF.Date
		synced_up_to: DF.Datetime | None
		token_reference: DF.Data | None
		token_valid_to: DF.Date | None
	# end: auto-generated types

	def validate(self):
		self.nip = normalise_nip(self.nip)
		if not is_valid_nip(self.nip):
			frappe.throw(_("{0} isn't a valid NIP").format(self.nip))
		if self.environment in ("PROD", "DEMO"):
			company_nip = normalise_nip(frappe.db.get_value("Company", self.company, "tax_id"))
			if company_nip and company_nip != self.nip:
				frappe.throw(
					_("On {0} the NIP must be the Company's: {1}").format(self.environment, company_nip)
				)
		self.read_token()
		self.validate_suppliers()
		if self.input_vat_account:
			account_company = frappe.db.get_value("Account", self.input_vat_account, "company")
			if account_company != self.company:
				frappe.throw(_("The input VAT account must be one of {0}").format(self.company))

	def read_token(self):
		"""
		Read the reference number, NIP and expiry a newly pasted token carries
		"""
		token = (self.ksef_token or "").strip()
		if not token or set(token) == {"*"}:
			return
		self.ksef_token = token
		info = parse_token(token)
		if info.context_type == "nip" and info.context_value != self.nip:
			frappe.throw(
				_("The KSeF token was made for the NIP {0}, not {1}").format(info.context_value, self.nip)
			)
		self.token_reference = info.reference_number
		self.token_valid_to = info.valid_to
		if self.token_valid_to and getdate(self.token_valid_to) < getdate(today()):
			frappe.throw(
				_("The KSeF token expired on {0}").format(frappe.format(self.token_valid_to, "Date"))
			)

	def validate_suppliers(self):
		seen = set()
		for row in self.suppliers:
			row.seller_nip = normalise_nip(row.seller_nip)
			if row.seller_nip in seen:
				frappe.throw(_("Row {0}: the seller {1} is listed twice").format(row.idx, row.seller_nip))
			seen.add(row.seller_nip)
			if row.import_invoices and not row.supplier:
				frappe.throw(
					_("Row {0}: pick the Supplier of {1} to import its invoices").format(
						row.idx, row.seller_nip
					)
				)

	def on_update(self):
		before = self.get_doc_before_save()
		ticked_before = (
			{row.seller_nip for row in before.suppliers if row.import_invoices and row.supplier}
			if before
			else set()
		)
		drafting_before = before.draft_purchase_invoices if before else 0
		if not self.draft_purchase_invoices:
			return
		for row in self.suppliers:
			if (
				row.import_invoices
				and row.supplier
				and (row.seller_nip not in ticked_before or not drafting_before)
			):
				frappe.enqueue(
					"ksef_bridge.purchase_invoice.draft_for_seller",
					queue="long",
					job_id=f"ksef_bridge:draft:{self.name}:{row.seller_nip}",
					deduplicate=True,
					enqueue_after_commit=True,
					connection=self.name,
					seller_nip=row.seller_nip,
				)


@frappe.whitelist(methods=["POST"])
def test_connection(connection: str) -> dict:
	"""
	Authenticate with the connection's saved token, and say how it went and how long the token lasts
	"""
	doc = frappe.get_doc("KSeF Connection", connection)
	doc.check_permission("write")
	client = KSeFClient.from_connection(doc)
	client.forget_tokens()
	try:
		client.authenticate()
	except KSeFError as error:
		return {"ok": False, "message": str(error)}
	message = [_("KSeF {0} took the token for the NIP {1}.").format(doc.environment, doc.nip)]
	valid_to = doc.token_valid_to
	if doc.token_reference:
		try:
			status = client.get_token_status(doc.token_reference) or {}
		except KSeFError:
			status = {}
		if status.get("validTo"):
			valid_to = getdate(status["validTo"][:10])
			if valid_to != doc.token_valid_to:
				doc.db_set("token_valid_to", valid_to)
	if valid_to:
		message.append(
			_("The token is valid until {0} ({1} days).").format(
				frappe.format(valid_to, "Date"), date_diff(valid_to, today())
			)
		)
	else:
		message.append(_("The token has no expiry."))
	return {"ok": True, "message": " ".join(message)}


@frappe.whitelist(methods=["POST"])
def fetch_now(connection: str) -> str:
	"""
	Queue a pull of the connection now
	"""
	from ksef_bridge.pull import enqueue_pull

	doc = frappe.get_doc("KSeF Connection", connection)
	doc.check_permission("write")
	if not doc.enabled:
		frappe.throw(_("Enable the KSeF Connection first"))
	enqueue_pull(doc.name)
	return _("The pull is queued; its result shows under Last Pull Message")


def notify_expiring_tokens() -> None:
	"""
	Remind the System and Accounts Managers, in the desk and by email, of a KSeF token about to expire
	"""
	for connection in frappe.get_all(
		"KSeF Connection",
		filters={"enabled": 1, "token_valid_to": ("is", "set")},
		fields=["name", "environment", "nip", "token_valid_to"],
	):
		days = date_diff(connection.token_valid_to, today())
		if days not in REMINDER_DAYS and days >= 0:
			continue
		if days < 0 and cint(days) % 7:
			# Once a week after it lapsed
			continue
		subject = (
			_("The KSeF token of {0} expires in {1} days ({2})").format(
				connection.name, days, frappe.format(connection.token_valid_to, "Date")
			)
			if days >= 0
			else _("The KSeF token of {0} expired on {1}: no invoices are pulled").format(
				connection.name, frappe.format(connection.token_valid_to, "Date")
			)
		)
		body = _(
			"Make a new KSeF token for the NIP {0} ({1}) with the InvoiceRead permission, valid for up to 365 days, "
			"paste it into the KSeF Connection {2}, then revoke the old one."
		).format(connection.nip, connection.environment, connection.name)
		users = get_managers()
		for user in users:
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"for_user": user,
					"type": "Alert",
					"document_type": "KSeF Connection",
					"document_name": connection.name,
					"subject": subject,
					"email_content": body,
				}
			).insert(ignore_permissions=True)
		emails = [
			email for email in frappe.get_all("User", filters={"name": ("in", users)}, pluck="email") if email
		]
		if emails:
			frappe.sendmail(
				recipients=emails,
				subject=subject,
				message=body,
				reference_doctype="KSeF Connection",
				reference_name=connection.name,
			)


def get_managers() -> list[str]:
	users = frappe.get_all(
		"Has Role",
		filters={"role": ("in", ("System Manager", "Accounts Manager")), "parenttype": "User"},
		pluck="parent",
		distinct=True,
	)
	return [
		user
		for user in frappe.get_all(
			"User", filters={"name": ("in", users), "enabled": 1, "user_type": "System User"}, pluck="name"
		)
		if user not in ("Administrator", "Guest")
	] or ["Administrator"]
