# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

"""
A company's connection to KSeF: its context (the NIP), its KSeF token and the token's last day, the pull's
state, and whether its invoices become Purchase Invoices. What needs someone about it (the token about to
expire, no pull succeeding) is `ksef_bridge.status`'s, shown on the form and in the workspace.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import date_diff, getdate, today

from ksef_bridge.client import KSeFClient, KSeFError
from ksef_bridge.ksef_token import parse_token
from ksef_bridge.purchase_invoice import describe_not_prod, may_make_purchase_invoices
from ksef_bridge.status import get_alerts
from ksef_bridge.utils import integrations_live, integrations_off_message, is_valid_nip, normalise_nip


class KSeFConnection(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		company: DF.Link
		draft_purchase_invoices: DF.Check
		enabled: DF.Check
		environment: DF.Literal["DEMO", "PROD"]
		input_vat_account: DF.Link | None
		ksef_token: DF.Password | None
		last_pull_message: DF.SmallText | None
		last_pull_on: DF.Datetime | None
		last_successful_pull_on: DF.Datetime | None
		log_all_requests: DF.Check
		nip: DF.Data
		sync_from: DF.Date
		synced_up_to: DF.Datetime | None
		token_reference: DF.Data | None
		token_valid_to: DF.Date | None
		token_valid_to_read: DF.Check
	# end: auto-generated types

	def validate(self):
		self.nip = normalise_nip(self.nip)
		if not is_valid_nip(self.nip):
			frappe.throw(_("{0} isn't a valid NIP").format(self.nip))
		company_nip = normalise_nip(frappe.db.get_value("Company", self.company, "tax_id"))
		if company_nip and company_nip != self.nip:
			frappe.throw(_("The NIP must be the Company's: {0}").format(company_nip))
		self.read_token()
		if self.draft_purchase_invoices and not may_make_purchase_invoices(self.environment):
			# DEMO's invoices into the books: only on a development site
			frappe.throw(
				" ".join(
					[
						describe_not_prod(self.environment),
						_("Untick Make Purchase Invoices to save this connection."),
					]
				),
				title=_("Make Purchase Invoices"),
			)
		if self.input_vat_account:
			account_company = frappe.db.get_value("Account", self.input_vat_account, "company")
			if account_company != self.company:
				frappe.throw(_("The input VAT account must be one of {0}").format(self.company))

	def onload(self):
		self.set_onload("alerts", get_alerts(self))

	def on_trash(self):
		# Its KSeF Invoices are what KSeF holds: they don't keep their Purchase Invoices from being deleted
		# (`ignore_links_on_delete`), so they are checked here
		if frappe.db.exists("KSeF Invoice", {"ksef_connection": self.name}):
			frappe.throw(_("{0} has KSeF Invoices: disable it instead").format(self.name))

	def read_token(self):
		"""
		Read the reference number, NIP and expiry a newly pasted token carries; one that carries no expiry
		takes the Valid To entered in the same save, as the KSeF portal shows it, never the token before's. An enabled connection with a token
		needs its last day, so the form and the workspace can warn before it.
		"""
		token = (self.ksef_token or "").strip()
		new_token = bool(token) and set(token) != {"*"}
		before = self.get_doc_before_save()
		valid_to_entered = not before or as_date(before.token_valid_to) != as_date(self.token_valid_to)
		if new_token:
			self.ksef_token = token
			info = parse_token(token)
			if info.context_type == "nip" and info.context_value != self.nip:
				frappe.throw(
					_("The KSeF token was made for the NIP {0}, not {1}").format(info.context_value, self.nip)
				)
			self.token_reference = info.reference_number
			if info.valid_to:
				self.token_valid_to, self.token_valid_to_read = info.valid_to, 1
			else:
				if not valid_to_entered:
					# The last day of the token before this one, read or entered: not this one's
					self.token_valid_to = None
				self.token_valid_to_read = 0
		if token and self.enabled and not self.token_valid_to:
			frappe.throw(
				_(
					"Enter the KSeF token's Valid To, as the KSeF portal (the Ministry's taxpayer app) lists it: "
					"the token doesn't carry it, and it is needed to warn before the token expires"
				),
				title=_("Token Valid To missing"),
			)
		if (
			(new_token or valid_to_entered)
			and self.token_valid_to
			and getdate(self.token_valid_to) < getdate(today())
		):
			frappe.throw(
				_("The KSeF token expired on {0}").format(frappe.format(self.token_valid_to, "Date"))
			)


def as_date(value):
	return getdate(value) if value else None


@frappe.whitelist(methods=["POST"])
def test_connection(connection: str) -> dict:
	"""
	Authenticate with the connection's saved token, and say how it went and how long the token lasts
	"""
	doc = frappe.get_doc("KSeF Connection", connection)
	doc.check_permission("write")
	if not integrations_live():
		return {"ok": False, "message": integrations_off_message("KSeF")}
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
			if valid_to != as_date(doc.token_valid_to) or not doc.token_valid_to_read:
				doc.db_set({"token_valid_to": valid_to, "token_valid_to_read": 1})
	if valid_to:
		days = date_diff(valid_to, today())
		message.append(
			(
				_("The token is valid until {0} (1 day).")
				if days == 1
				else _("The token is valid until {0} ({1} days).")
			).format(frappe.format(valid_to, "Date"), days)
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
	if not integrations_live():
		frappe.throw(integrations_off_message("KSeF"), title=_("Integrations are off"))
	enqueue_pull(doc.name)
	return _("The pull is queued; its result shows under Last Pull Message")


@frappe.whitelist(methods=["POST"])
def make_purchase_invoices(connection: str) -> str:
	"""
	Queue the Purchase Invoices of the connection's invoices waiting (New, No Supplier, Not Copied, Partly
	Copied whose draft was deleted): those pulled while it made none, before their seller was a Supplier, or
	that couldn't be submitted
	"""
	doc = frappe.get_doc("KSeF Connection", connection)
	doc.check_permission("write")
	frappe.has_permission("Purchase Invoice", "submit", throw=True)
	if not doc.draft_purchase_invoices:
		frappe.throw(_("Tick Make Purchase Invoices first"))
	if not may_make_purchase_invoices(doc.environment):
		frappe.throw(describe_not_prod(doc.environment))
	if not integrations_live():
		# Each with a bank account would be Not Copied, the VAT white list not asked
		frappe.throw(integrations_off_message(_("The VAT white list")), title=_("Integrations are off"))
	frappe.enqueue(
		"ksef_bridge.purchase_invoice.make_waiting",
		queue="long",
		job_id=f"ksef_bridge:make:{doc.name}",
		deduplicate=True,
		enqueue_after_commit=True,
		connection=doc.name,
	)
	return _("The Purchase Invoices are queued: the KSeF Invoices show how each went")
