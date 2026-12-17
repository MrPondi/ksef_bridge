"""
What needs someone about each KSeF Connection, for a workspace to show (prestige_garden's), and for the
connection's form: the KSeF token about to expire or expired, its expiry unknown, no pull succeeding for a
while, the site's integrations off. Nothing is emailed or notified from here: the workspace asks.

`get_status` (whitelisted) gives, for each KSeF Connection the user may read:

- `connection`, `company`, `environment`, `enabled`;
- `status`: "OK", "Warning", "Error" (the worst of its alerts), or "Disabled" (no alerts then);
- `alerts`: a list of `{"level": "error" | "warning" | "info", "code": ..., "message": ...}`, the worst
  first, the codes being `integrations_off`, `no_token`, `token_expiry_unknown`, `token_expired`,
  `token_expiring` (a warning from TOKEN_WARNING_DAYS before the token's last day, an error from
  TOKEN_URGENT_DAYS), `pull_stale` (no pull has succeeded for PULL_STALE_HOURS since the last one recorded),
  `purchase_invoices_not_prod` (a warning: Make Purchase Invoices ticked on a connection that isn't PROD, on a
  site not in developer mode, so it makes none, and can't be saved until it is unticked) and `pull_not_recorded` (info: no successful pull recorded yet, as right after the field came, or the switch
  went on; it says nothing of the status);
- `token_valid_to`, `token_days_left`, `last_pull_on`, `last_successful_pull_on`, `last_pull_message`, and
  `integrations_live` (the site's).

`get_draft_purchase_invoices` (whitelisted) gives the KSeF Invoices whose Purchase Invoice is still a draft,
unfinished: `{"count": ..., "invoices": [...]}`.
"""

from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import date_diff, get_datetime, now_datetime, today

from ksef_bridge.purchase_invoice import may_make_purchase_invoices
from ksef_bridge.utils import integrations_live

CONNECTION = "KSeF Connection"
# Days before the token's last day from which it is a warning, and an error
TOKEN_WARNING_DAYS = 14
TOKEN_URGENT_DAYS = 3
# Hours without a successful pull after which the connection is flagged: the pull runs every hour
PULL_STALE_HOURS = 6

FIELDS = (
	"name",
	"company",
	"environment",
	"enabled",
	"ksef_token",
	"token_valid_to",
	"token_valid_to_read",
	"last_pull_on",
	"last_successful_pull_on",
	"last_pull_message",
	"draft_purchase_invoices",
)
LEVELS = {"warning": "Warning", "error": "Error"}
# The order of the alerts, the worst first: info says nothing of the status
RANKS = {"error": 0, "warning": 1, "info": 2}


@frappe.whitelist(methods=["GET", "POST"])
def get_status(company: str | None = None) -> list[dict]:
	"""
	Each KSeF Connection the user may read (of one Company, if given), with what needs someone about it
	"""
	filters = {"company": company} if company else {}
	names = frappe.get_list(CONNECTION, filters=filters, pluck="name", order_by="name asc")
	# Read past the list's permissions, already checked: the token's column only says whether there is one
	return [describe(frappe.db.get_value(CONNECTION, name, FIELDS, as_dict=True)) for name in names]


def describe(connection) -> dict:
	alerts = get_alerts(connection)
	return {
		"connection": connection.name,
		"company": connection.company,
		"environment": connection.environment,
		"enabled": bool(connection.enabled),
		"status": (get_level(alerts) or "OK") if connection.enabled else "Disabled",
		"alerts": alerts,
		"token_valid_to": connection.token_valid_to,
		"token_days_left": date_diff(connection.token_valid_to, today())
		if connection.token_valid_to
		else None,
		"last_pull_on": connection.last_pull_on,
		"last_successful_pull_on": connection.last_successful_pull_on,
		"last_pull_message": connection.last_pull_message,
		"integrations_live": integrations_live(),
	}


def get_alerts(connection) -> list[dict]:
	"""
	What needs someone about an enabled KSeF Connection (a document or a row with FIELDS), the worst first
	"""
	if not connection.enabled:
		return []
	alerts = []

	def alert(level: str, code: str, message: str) -> None:
		alerts.append({"level": level, "code": code, "message": message})

	live = integrations_live()
	if not live:
		alert(
			"warning",
			"integrations_off",
			_(
				"Integrations are off on this site (its site config doesn't set integrations_live): nothing is "
				"pulled from KSeF"
			),
		)

	if not connection.ksef_token:
		alert("error", "no_token", _("No KSeF token: paste one, made in the KSeF portal, to pull invoices"))
	elif not connection.token_valid_to:
		alert(
			"error",
			"token_expiry_unknown",
			_(
				"The KSeF token's expiry isn't known: enter its Valid To, as the KSeF portal shows it, so you are "
				"warned before it expires"
			),
		)
	else:
		valid_to = frappe.format(connection.token_valid_to, "Date")
		days = date_diff(connection.token_valid_to, today())
		if days < 0:
			alert(
				"error",
				"token_expired",
				_("The KSeF token expired on {0}: no invoices are pulled. Paste a new one.").format(valid_to)
				if connection.token_valid_to_read
				# Entered by hand: the pull goes on, and KSeF says whether the token holds
				else _(
					"The KSeF token expired on {0}, as its Valid To was entered: paste a new one, or correct the "
					"date"
				).format(valid_to),
			)
		elif days <= TOKEN_WARNING_DAYS:
			alert(
				"error" if days <= TOKEN_URGENT_DAYS else "warning",
				"token_expiring",
				(
					_("The KSeF token expires today ({0}): make a new one and paste it here")
					if days == 0
					else _("The KSeF token expires in 1 day ({0}): make a new one and paste it here")
					if days == 1
					else _("The KSeF token expires in {1} days ({0}): make a new one and paste it here")
				).format(valid_to, days),
			)

	if connection.draft_purchase_invoices and not may_make_purchase_invoices(connection.environment):
		# Ticked before the rule came, or on a site that was in developer mode: nothing says why its invoices
		# stay New, and the connection can't be saved (a new token pasted) until it is unticked
		alert(
			"warning",
			"purchase_invoices_not_prod",
			_(
				"Make Purchase Invoices is ticked, but a connection on {0} makes none outside developer mode: only "
				"PROD's invoices go into the books. Its invoices are pulled and stored, and stay New. Untick Make "
				"Purchase Invoices: the connection can't be saved while it is ticked."
			).format(connection.environment or _("no environment")),
		)

	if live:
		since = connection.last_successful_pull_on
		if not since:
			# Never stale before one is recorded: right after the field came, or the switch went on
			alert("info", "pull_not_recorded", _("No successful pull from KSeF recorded yet"))
		elif get_datetime(since) < now_datetime() - timedelta(hours=PULL_STALE_HOURS):
			message = _("No pull from KSeF has succeeded since {0}").format(frappe.format(since, "Datetime"))
			if connection.last_pull_message:
				message += ". " + _("The last one: {0}").format(connection.last_pull_message)
			alert("error", "pull_stale", message)

	return sorted(alerts, key=lambda alert: RANKS[alert["level"]])


def get_level(alerts: list[dict]) -> str | None:
	"""
	The worst level of the alerts, as a status ("Error", "Warning"), or None without any
	"""
	for level in ("error", "warning"):
		if any(alert["level"] == level for alert in alerts):
			return LEVELS[level]
	return None


@frappe.whitelist(methods=["GET", "POST"])
def get_draft_purchase_invoices(company: str | None = None) -> dict:
	"""
	The KSeF Invoices (of one Company, if given) whose Purchase Invoice is still a draft, so unfinished: one
	that carries the KSeF number, docstatus 0, whoever made it (the app's draft short of lines, Partly Copied;
	one made by hand from the KSeF Invoice; a Purchase Invoice staff made by hand and linked, Linked; an
	amendment of a cancelled copy), the oldest first (by posting date, when KSeF received it). Only the
	drafts the user may read, as the Purchase Invoice list shows them (roles and User Permissions, by
	Company, Supplier or any other); the KSeF Invoice's status, number, date and total only where the user may
	read it too (else None). `{"count": n, "invoices": [{"ksef_invoice", "purchase_invoice", "status",
	"company", "supplier", "invoice_number", "issue_date", "grand_total"}, ...]}`. prestige_garden's workspace
	counts them: keep its name and keys.
	"""
	if not frappe.has_permission("Purchase Invoice", "read"):
		return {"count": 0, "invoices": []}
	filters = {"docstatus": 0, "ksef_number": ("is", "set")}
	if company:
		filters["company"] = company
	drafts = frappe.get_list(
		"Purchase Invoice",
		filters=filters,
		fields=["name", "ksef_number", "company", "supplier"],
		order_by="posting_date asc, name asc",
	)
	if not drafts:
		return {"count": 0, "invoices": []}
	invoices = (
		{
			invoice.name: invoice
			for invoice in frappe.get_list(
				"KSeF Invoice",
				filters={"name": ("in", [draft.ksef_number for draft in drafts])},
				fields=["name", "status", "invoice_number", "issue_date", "grand_total"],
			)
		}
		if frappe.has_permission("KSeF Invoice", "read")
		else {}
	)
	rows = []
	for draft in drafts:
		invoice = invoices.get(draft.ksef_number) or frappe._dict()
		rows.append(
			frappe._dict(
				ksef_invoice=draft.ksef_number,
				purchase_invoice=draft.name,
				status=invoice.status,
				company=draft.company,
				supplier=draft.supplier,
				invoice_number=invoice.invoice_number,
				issue_date=invoice.issue_date,
				grand_total=invoice.grand_total,
			)
		)
	return {"count": len(rows), "invoices": rows}
