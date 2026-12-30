"""
The pull: the invoices KSeF holds with the company as the buyer (`Subject2`), stored as KSeF Invoices.

Every hour (`hourly_long`), and now from the KSeF Connection's Fetch Now, a job per enabled connection asks
`POST /invoices/query/metadata` by the date KSeF stored each invoice (`PermanentStorage`, oldest first), from
where the last run ended (`synced_up_to`, at first `sync_from`), and downloads the XML of each invoice it
hasn't got (`GET /invoices/ksef/{ksefNumber}`). A query covers at most WINDOW_DAYS, and is limited to KSeF's
high-water mark (`restrictToPermanentStorageHwmDate`): before it, KSeF promises no invoice will be added, so
the next window starts there without overlapping. Each invoice is committed once stored, and the KSeF number
deduplicates, so a run again, or one that stopped half-way, is harmless.

KSeF's limits are strict (`limity/limity-api.md`, the same on DEMO as on PROD): a run keeps an hourly budget
of queries and downloads per environment and NIP in Redis, spaced apart, and stops when it is spent, for the
next run to carry on from the last invoice stored. A run that fails stops there too, rolled back and logged.

A site whose site config doesn't set `integrations_live` (one restored or copied from another) pulls
nothing: the hourly run skips quietly, saying so once in the log. A run that ends having asked KSeF (all of
it, or until the hour's budget is spent) is the connection's last successful pull (`last_successful_pull_on`),
which `status.py` flags once it is old.

One invoice that can't be stored doesn't stop the pull: it is set aside (`store.set_aside`, a KSeF Invoice
Storing Failed, with the error and its XML), logged, and the run goes on past it. So is one whose XML KSeF
refuses DOWNLOAD_ATTEMPTS runs in a row, without it. Each run first tries again the invoices set aside
before, from their XML (downloaded again if they have none), so they are stored in full once the cause is
fixed; Store Again on the KSeF Invoice does it at once. What stops a run is what fails every invoice:
KSeF unreachable, refusing the token, asking to wait, its gateway down, the budget spent, a download refused
fewer times than that; and a database that can't take the invoice for a moment, or at all.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import sleep, time

import frappe
from frappe import _
from frappe.utils import getdate, now_datetime, today

from ksef_bridge.client import SERVICE, KSeFAuthenticationError, KSeFClient, KSeFError, KSeFRateLimited
from ksef_bridge.purchase_invoice import STORING_FAILED
from ksef_bridge.store import (
	describe_error,
	read_xml,
	set_aside,
	set_aside_reason,
	store_again,
	store_invoice,
)
from ksef_bridge.utils import (
	CONNECTION,
	KSEF_INVOICE,
	TRANSIENT_ERRORS,
	from_system_datetime,
	integrations_live,
	integrations_off_message,
	parse_ksef_datetime,
	skipped,
	to_ksef_datetime,
	to_system_datetime,
)

WINDOW_DAYS = 90
PAGE_SIZE = 250
JOB_TIMEOUT = 1800
# Runs in a row whose download of one invoice KSeF refused before it is set aside without its XML, and how long
# the count is kept
DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_FAILURES_KEPT = 7 * 24 * 3600
# KSeF's answers that say nothing of the invoice: the token, the limits, a timeout, its gateway down
EVERY_INVOICE_STATUSES = (401, 403, 408, 429, 502, 503, 504)


@dataclass(frozen=True)
class Limits:
	queries_per_hour: int
	downloads_per_hour: int
	# Seconds between two requests of a kind, to keep under the per-minute limit (16)
	interval: float
	downloads_per_run: int


# Under KSeF's own: 20 queries and 64 downloads an hour, on DEMO as on PROD
LIMITS = Limits(queries_per_hour=18, downloads_per_hour=60, interval=4.0, downloads_per_run=50)


class BudgetSpent(Exception):
	"""
	The hour's requests of a kind are spent: the next run carries on
	"""


class InvoiceNotStored(Exception):
	"""
	An invoice couldn't be stored, nor set aside: the run stops before it
	"""


def pull_all() -> None:
	"""
	The hourly pull: a job for each enabled KSeF Connection, unless the site's integrations are off
	"""
	names = frappe.get_all(CONNECTION, filters={"enabled": 1}, pluck="name")
	if names and not integrations_live():
		# Quietly, once a run: a site restored or copied from another calls no outside service
		skipped("The hourly KSeF pull")
		return
	for name in names:
		enqueue_pull(name)


def enqueue_pull(connection: str) -> None:
	frappe.enqueue(
		"ksef_bridge.pull.pull",
		queue="long",
		timeout=JOB_TIMEOUT,
		job_id=f"ksef_bridge:pull:{connection}",
		deduplicate=True,
		enqueue_after_commit=True,
		connection=connection,
	)


def pull(connection: str) -> str:
	"""
	Pull a KSeF Connection's invoices, and say how it went on the connection
	"""
	doc = frappe.get_doc(CONNECTION, connection)
	if not doc.enabled:
		return _("The KSeF Connection is disabled")
	if not integrations_live():
		skipped(f"The KSeF pull of {connection}")
		return integrations_off_message(SERVICE)
	# Only a last day read from the token or from KSeF stops the pull: one entered by hand may be wrong, and
	# KSeF says whether the token still holds (the form and the workspace warn of it all the same)
	if doc.token_valid_to and doc.token_valid_to_read and getdate(doc.token_valid_to) < getdate(today()):
		message = _("The KSeF token expired on {0}: paste a new one").format(
			frappe.format(doc.token_valid_to, "Date")
		)
		set_pull_result(doc, message)
		return message

	try:
		client = KSeFClient.from_connection(doc)
	except KSeFError as error:
		# No token: a person enters one, so it is said on the connection rather than logged every hour
		set_pull_result(doc, str(error))
		return str(error)

	puller = Puller(doc, client)
	succeeded = False
	try:
		puller.run()
		message = puller.describe()
		succeeded = True
	except BudgetSpent as error:
		# KSeF answered all this hour's requests: the next run carries on
		message = puller.describe(str(error))
		succeeded = True
	except KSeFRateLimited as error:
		message = puller.describe(str(error))
	except (KSeFError, InvoiceNotStored) as error:
		rollback()
		frappe.log_error(
			title=_("KSeF pull of {0} stopped").format(connection),
			reference_doctype=CONNECTION,
			reference_name=connection,
		)
		message = puller.describe(str(error))
	except Exception as error:
		rollback()
		frappe.log_error(
			title=_("KSeF pull of {0} failed").format(connection),
			reference_doctype=CONNECTION,
			reference_name=connection,
		)
		message = puller.describe(repr(error))
	set_pull_result(doc, message, succeeded)
	return message


def get_now() -> datetime:
	return datetime.now(UTC)


def commit() -> None:
	frappe.db.commit()


def rollback() -> None:
	frappe.db.rollback()


def set_pull_result(doc, message: str, succeeded: bool = False) -> None:
	now = now_datetime()
	values = {"last_pull_on": now, "last_pull_message": message}
	if succeeded:
		values["last_successful_pull_on"] = now
	frappe.db.set_value(CONNECTION, doc.name, values, update_modified=False)
	commit()


def take(connection, kind: str) -> None:
	"""
	Spend one request of the hour's budget of a kind (queries, downloads) for the connection's environment and
	NIP, after the interval since the last one
	"""
	per_hour = {"queries": LIMITS.queries_per_hour, "downloads": LIMITS.downloads_per_hour}[kind]
	key = f"ksef_bridge:budget:{connection.environment}:{connection.nip}:{kind}"
	now = time()
	used = [moment for moment in frappe.cache.get_value(key) or [] if moment > now - 3600]
	if len(used) >= per_hour:
		raise BudgetSpent(
			_("This hour's {0} {1} to KSeF are spent: the next run carries on").format(per_hour, _(kind))
		)
	if used and now - used[-1] < LIMITS.interval:
		sleep(LIMITS.interval - (now - used[-1]))
	used.append(time())
	frappe.cache.set_value(key, used, expires_in_sec=3600)


def store_set_aside_invoice(connection, doc, client: KSeFClient | None = None) -> str | None:
	"""
	Try again to store a KSeF Invoice that was set aside, from its XML (downloaded again, under the budget, if
	it isn't attached). None once stored; else why not, which it keeps as its reason.
	"""
	xml = ksef_hash = None
	if doc.xml_file:
		try:
			xml = read_xml(doc)
		except Exception:
			xml = None
	if xml is None:
		take(connection, "downloads")
		xml, ksef_hash = (client or KSeFClient.from_connection(connection)).get_invoice(doc.name)

	savepoint = "ksef_store_again"
	frappe.db.savepoint(savepoint)
	try:
		store_again(connection, doc, xml, ksef_hash)
		return None
	except TRANSIENT_ERRORS:
		raise
	except Exception as error:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		doc.reload()
		doc.db_set("status_reason", set_aside_reason(error), update_modified=False)
		return describe_error(error)


def fails_every_invoice(error: KSeFError) -> bool:
	"""
	Whether a download's failure says nothing of the invoice: KSeF unreachable, the token, the limits
	"""
	return (
		isinstance(error, KSeFAuthenticationError | KSeFRateLimited)
		or error.status_code is None
		or error.status_code in EVERY_INVOICE_STATUSES
	)


class Puller:
	def __init__(self, connection, client: KSeFClient):
		self.connection = connection
		self.client = client
		self.stored = 0
		self.downloads = 0
		# The KSeF numbers this run set aside, and those set aside before that still couldn't be stored
		self.set_aside = []
		self.still_set_aside = []
		self.stored_again = 0
		synced_up_to = from_system_datetime(connection.synced_up_to)
		self.synced_up_to = synced_up_to.astimezone(UTC) if synced_up_to else None
		self.start = self.synced_up_to or from_system_datetime(connection.sync_from).astimezone(UTC)

	def run(self) -> None:
		self.store_set_aside()
		now = get_now()
		start = self.start
		while True:
			window_end = start + timedelta(days=WINDOW_DAYS)
			open_ended = window_end >= now
			date_range = {
				"dateType": "PermanentStorage",
				"from": to_ksef_datetime(start),
				"restrictToPermanentStorageHwmDate": True,
			}
			if not open_ended:
				date_range["to"] = to_ksef_datetime(window_end)
			filters = {"subjectType": "Subject2", "dateRange": date_range}

			page_offset = 0
			while True:
				answer = self.query(filters, page_offset)
				invoices = answer["invoices"]
				for meta in invoices:
					self.process(meta)
				if not answer.get("hasMore") or not invoices:
					break
				if answer.get("isTruncated"):
					# KSeF lists at most 10,000 for one set of filters: go on from the last one listed
					last = parse_ksef_datetime(invoices[-1].get("permanentStorageDate"))
					date_range["from"] = to_ksef_datetime(last) if last else date_range["from"]
					page_offset = 0
				else:
					page_offset += 1

			high_water_mark = parse_ksef_datetime(answer.get("permanentStorageHwmDate"))
			if open_ended:
				end = high_water_mark
			else:
				end = min(window_end, high_water_mark) if high_water_mark else window_end
			if end:
				self.checkpoint(end)
			if open_ended or not end or end < window_end:
				return
			start = end

	def query(self, filters: dict, page_offset: int) -> dict:
		self.take("queries")
		return self.client.query_metadata(filters, page_offset, PAGE_SIZE)

	def store_set_aside(self) -> None:
		"""
		Try again, first, the invoices set aside before: from their XML, quietly (the first failure was logged)
		"""
		names = frappe.get_all(
			KSEF_INVOICE,
			filters={"ksef_connection": self.connection.name, "status": STORING_FAILED},
			pluck="name",
			order_by="permanent_storage_date asc",
		)
		for name in names:
			doc = frappe.get_doc(KSEF_INVOICE, name)
			if not doc.xml_file:
				self.count_download()
			try:
				error = store_set_aside_invoice(self.connection, doc, self.client)
			except (KSeFRateLimited, KSeFAuthenticationError):
				raise
			except KSeFError as download_error:
				# This invoice's download failed: the queries that follow say whether KSeF is down
				error = str(download_error)
			if error:
				self.still_set_aside.append(name)
			else:
				self.stored_again += 1
			commit()

	def process(self, meta: dict) -> None:
		ksef_number = meta.get("ksefNumber")
		stored_at = parse_ksef_datetime(meta.get("permanentStorageDate"))
		if ksef_number and not frappe.db.exists(KSEF_INVOICE, ksef_number):
			self.count_download()
			self.take("downloads")
			if downloaded := self.download(meta):
				self.store(meta, *downloaded)
		if stored_at:
			# Everything KSeF stored before it is in: a run again lists it again, and passes it over
			self.checkpoint(stored_at)
		commit()

	def download(self, meta: dict) -> tuple[bytes, str | None] | None:
		"""
		An invoice's XML and KSeF's hash of it. When KSeF refuses that invoice alone DOWNLOAD_ATTEMPTS runs in a
		row, it is set aside without its XML (None), for the run to go on; before that, and for what fails
		every invoice, the run stops.
		"""
		ksef_number = meta.get("ksefNumber")
		key = (
			f"ksef_bridge:download-failures:{self.connection.environment}:{self.connection.nip}:{ksef_number}"
		)
		try:
			downloaded = self.client.get_invoice(ksef_number)
		except KSeFError as error:
			if fails_every_invoice(error):
				raise
			failures = (frappe.cache.get_value(key) or 0) + 1
			if failures < DOWNLOAD_ATTEMPTS:
				frappe.cache.set_value(key, failures, expires_in_sec=DOWNLOAD_FAILURES_KEPT)
				raise
			self.set_invoice_aside(
				meta,
				None,
				None,
				error,
				_(
					"KSeF didn't give its XML, {0} runs in a row: {1}. Store Again, or the next pull, downloads "
					"it again."
				).format(failures, str(error)),
			)
			frappe.cache.delete_value(key)
			return None
		frappe.cache.delete_value(key)
		return downloaded

	def store(self, meta: dict, xml: bytes, ksef_hash: str | None) -> None:
		ksef_number = meta.get("ksefNumber")
		frappe.db.savepoint("ksef_store_invoice")
		try:
			store_invoice(self.connection, meta, xml, ksef_hash)
			self.stored += 1
		except TRANSIENT_ERRORS as error:
			raise InvoiceNotStored(
				_("The invoice {0} couldn't be stored: {1}").format(ksef_number, describe_error(error))
			) from error
		except Exception as error:
			frappe.db.rollback(save_point="ksef_store_invoice")
			frappe.clear_messages()
			self.set_invoice_aside(meta, xml, ksef_hash, error)

	def checkpoint(self, moment: datetime) -> None:
		if self.synced_up_to and moment <= self.synced_up_to:
			return
		self.synced_up_to = moment
		frappe.db.set_value(
			CONNECTION,
			self.connection.name,
			"synced_up_to",
			to_system_datetime(moment),
			update_modified=False,
		)

	def set_invoice_aside(
		self,
		meta: dict,
		xml: bytes | None,
		ksef_hash: str | None,
		error: Exception,
		reason: str | None = None,
	) -> None:
		"""
		Log an invoice that couldn't be stored, and keep what can be kept of it, for the run to go on past it
		"""
		ksef_number = meta.get("ksefNumber")
		frappe.log_error(
			title=_("The KSeF invoice {0} couldn't be stored").format(ksef_number),
			reference_doctype=CONNECTION,
			reference_name=self.connection.name,
		)
		try:
			set_aside(self.connection, meta, xml, ksef_hash, error, reason)
		except TRANSIENT_ERRORS:
			raise
		except Exception as aside_error:
			raise InvoiceNotStored(
				_("The invoice {0} couldn't be stored ({1}), nor set aside: {2}").format(
					ksef_number, describe_error(error), describe_error(aside_error)
				)
			) from aside_error
		self.set_aside.append(ksef_number)

	def count_download(self) -> None:
		if self.downloads >= LIMITS.downloads_per_run:
			raise BudgetSpent(_("{0} invoices are the most one run downloads").format(self.downloads))
		self.downloads += 1

	def take(self, kind: str) -> None:
		take(self.connection, kind)

	def describe(self, stopped: str | None = None) -> str:
		parts = [_("{0} new invoices stored").format(self.stored)]
		if self.stored_again:
			parts.append(_("{0} set aside before stored now").format(self.stored_again))
		if self.set_aside:
			parts.append(
				_("{0} couldn't be stored and are set aside, Storing Failed: {1}").format(
					len(self.set_aside), ", ".join(self.set_aside)
				)
			)
		if self.still_set_aside:
			parts.append(
				_("{0} set aside before still couldn't be stored: {1}").format(
					len(self.still_set_aside), ", ".join(self.still_set_aside)
				)
			)
		if self.synced_up_to:
			parts.append(
				_("synced up to {0}").format(frappe.format(to_system_datetime(self.synced_up_to), "Datetime"))
			)
		message = ", ".join(parts) + "."
		if stopped:
			message += " " + _("Stopped: {0}").format(stopped)
		return message
