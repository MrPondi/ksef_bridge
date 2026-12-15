"""
The client of KSeF's API 2.0 (the Ministry's open-api.json, https://github.com/CIRFMF/ksef-api), on the
library ksef2 (https://github.com/stacking-hq/ksef2, pinned in pyproject.toml), as far as the pull needs it:
authentication with a KSeF token, the invoices' metadata, one invoice's XML, a token's status.

ksef2 makes the calls: the authentication (challenge, the token encrypted with the Ministry's key, polling,
redeeming), refreshing the access token shortly before it lapses and once after a 401, sending a request
again on 429 (after its Retry-After), 502 to 504 and a dropped connection, and reading KSeF's answers into
its models.
What stays the app's, around it:

- **Its own httpx.Client**, through KSeFTransport: no request leaves a site whose site config doesn't set
  `integrations_live` (a restored or copied site), tests never reach KSeF (only live tests may, and never
  PROD), and failed requests, and all of them while the connection's Log All Requests is ticked, are kept as
  Integration Requests (service "KSeF") with `frappe.deferred_insert`, so a rolled-back job keeps its log. The
  KSeF token, the tokens KSeF gives and the invoices' XML are never kept in them.
- **The access and refresh tokens in Redis** (not the database, so a rolled back job keeps them), as ksef2's
  resume state, until the refresh token lapses. A sign-in that KSeF no longer takes is made again from the
  KSeF token, once.
- **Its errors:** what ksef2 raises becomes a KSeFError, a KSeFAuthenticationError, or a KSeFRateLimited when
  KSeF asks to wait longer than a run waits, for the next run.
- **Dicts, not models:** the pull reads KSeF's answers as KSeF gives them (camelCase), through ksef2's raw
  endpoints, which check them against the API's schema all the same.

The hourly budget of queries and downloads is the pull's (pull.py), as ksef2 keeps none across processes.
"""

import hashlib
import traceback
from contextlib import contextmanager
from time import monotonic, time
from typing import Self

import frappe
import httpx
import ksef2
from frappe import _
from frappe.deferred_insert import deferred_insert
from frappe.utils import cstr
from ksef2.raw import spec
from pydantic import ValidationError

from ksef_bridge.utils import integrations_live, integrations_off_message

SERVICE = "KSeF"
CONNECTION = "KSeF Connection"
# Never TEST: shared with every integrator, and not supported (CLAUDE.md)
ENVIRONMENTS = {
	"DEMO": ksef2.Environment.DEMO,
	"PROD": ksef2.Environment.PRODUCTION,
}
BASE_URLS = {name: f"{environment.base_url}/" for name, environment in ENVIRONMENTS.items()}
# Seconds KSeF has to answer
TIMEOUT = 60
# How often a request is sent, the first time included
MAX_ATTEMPTS = 4
# The longest Retry-After waited for: in a job, and while a person waits. Longer raises KSeFRateLimited
RETRY_TIME_LIMIT = 120
RETRY_TIME_LIMIT_IN_REQUEST = 10
# How long to wait for an authentication to finish, and how often to ask
AUTHENTICATION_TIME_LIMIT = 60
AUTHENTICATION_POLL_INTERVAL = 1
# The tokens are kept no longer than the refresh token lasts, less this many seconds
TOKEN_MARGIN = 60
# The most of an answer an Integration Request keeps
LOGGED_RESPONSE_LENGTH = 64 * 1024
# Paths whose requests or answers hold a token
SECRET_PATHS = ("auth/", "tokens")
# What KSeF answers for a token's status it doesn't give (tokens/rev2 isn't everywhere yet)
NO_TOKEN_STATUS = (403, 404, 405, 410)


class KSeFError(Exception):
	"""
	KSeF couldn't be asked, or turned the request down
	"""

	def __init__(self, message: str, status_code: int | None = None, codes: tuple = ()):
		super().__init__(message)
		self.status_code = status_code
		self.codes = codes


class KSeFAuthenticationError(KSeFError):
	"""
	KSeF refused the KSeF token
	"""


class KSeFIntegrationsOff(KSeFError):
	"""
	The site calls no outside service (`integrations_live` isn't set): nothing was sent to KSeF
	"""


class KSeFRateLimited(KSeFError):
	"""
	KSeF asked to wait longer than a run waits
	"""

	def __init__(self, message: str, retry_after: float | None = None):
		super().__init__(message, 429)
		self.retry_after = retry_after


class KSeFClient:
	def __init__(
		self,
		environment: str,
		nip: str,
		ksef_token: str,
		log_all_requests: bool = False,
		connection: str | None = None,
		transport: httpx.BaseTransport | None = None,
	):
		"""
		`transport` stands in for the network: tests give an httpx.MockTransport
		"""
		if environment not in ENVIRONMENTS:
			raise KSeFError(_("Unknown KSeF environment: {0}").format(environment))
		self.environment = environment
		self.base_url = BASE_URLS[environment]
		self.nip = cstr(nip).strip()
		self.ksef_token = cstr(ksef_token).strip()
		self.log_all_requests = bool(log_all_requests)
		self.connection = connection
		self.transport = KSeFTransport(self, transport)
		self.ksef = ksef2.Client(
			ENVIRONMENTS[environment],
			http_client=httpx.Client(transport=self.transport, timeout=TIMEOUT),
			transport_config=ksef2.TransportConfig(
				retry=ksef2.RetryConfig(
					max_attempts=MAX_ATTEMPTS,
					initial_delay=1,
					max_delay=8,
					max_retry_after=RETRY_TIME_LIMIT_IN_REQUEST if frappe.request else RETRY_TIME_LIMIT,
				),
			),
		)
		self.session = None

	@classmethod
	def from_connection(cls, connection) -> Self:
		"""
		A client with a KSeF Connection's settings, of its saved token unless the form sends a new one
		"""
		if isinstance(connection, str):
			connection = frappe.get_doc(CONNECTION, connection)
		token = connection.ksef_token
		if not token or set(token) == {"*"}:
			token = connection.get_password("ksef_token", raise_exception=False)
		if not token:
			raise KSeFAuthenticationError(
				_("The KSeF Connection {0} has no KSeF token").format(connection.name)
			)
		return cls(
			connection.environment,
			connection.nip,
			token,
			connection.log_all_requests,
			connection.name if not connection.is_new() else None,
		)

	# What the pull asks

	def query_metadata(self, filters: dict, page_offset: int = 0, page_size: int = 250) -> dict:
		"""
		One page of the metadata of the invoices that match the filters, oldest first, as KSeF gives it
		"""
		try:
			body = spec.InvoiceQueryFilters.model_validate(filters)
		except ValidationError as error:
			raise KSeFError(_("The query's filters aren't KSeF's: {0}").format(error))
		answer = self.call(
			lambda session: session.raw.invoices.query_metadata(
				body, pageOffset=page_offset, pageSize=page_size, sortOrder="Asc"
			)
		)
		return as_dict(answer)

	def get_invoice(self, ksef_number: str) -> tuple[bytes, str | None]:
		"""
		An invoice's XML, as KSeF holds it, and the SHA-256 KSeF gives of it (Base64), if any
		"""
		xml = self.call(lambda session: session.raw.invoices.download(ksef_number))
		answer = self.transport.last_response
		if not xml:
			raise KSeFError(
				_("KSeF answered without the XML of {0}").format(ksef_number),
				answer.status_code if answer is not None else None,
			)
		return xml, answer.headers.get("x-ms-meta-hash") if answer is not None else None

	def get_token_status(self, reference_number: str) -> dict | None:
		"""
		What KSeF says of a KSeF token (its status, validFrom, validTo), or None when it says nothing
		"""
		try:
			answer = self.call(
				lambda session: session.raw.tokens.token_status_rev2(reference_number=reference_number)
			)
		except KSeFError as error:
			if error.status_code in NO_TOKEN_STATUS:
				return None
			raise
		return as_dict(answer)

	# Authentication

	def call(self, operation):
		"""
		An operation of ksef2's authenticated client, `operation(session)`, signed in again once if KSeF no
		longer takes the tokens kept
		"""
		with ksef_errors():
			fresh = self.session is None and not self.resume()
			if fresh:
				self.sign_in()
			try:
				result = operation(self.session)
			except ksef2.KSeFAuthError:
				if fresh:
					raise
				self.forget_tokens()
				self.sign_in()
				result = operation(self.session)
			self.keep_tokens()
			return result

	def authenticate(self) -> None:
		"""
		Authenticate with the KSeF token, and keep the access and refresh tokens it gives
		"""
		with ksef_errors():
			self.sign_in()

	def sign_in(self) -> None:
		if not self.ksef_token:
			raise KSeFAuthenticationError(_("No KSeF token to authenticate with"))
		try:
			self.session = self.ksef.authentication.with_token(
				ksef_token=self.ksef_token,
				nip=self.nip,
				timeout=AUTHENTICATION_TIME_LIMIT,
				poll_interval=AUTHENTICATION_POLL_INTERVAL,
			)
		except ksef2.KSeFAuthError as error:
			# ksef2 says the status's description, not its details, which say why (an expired token)
			raise KSeFAuthenticationError(
				_("KSeF refused the authentication: {0}").format(self.last_status() or error),
				error.status_code,
			) from error
		self.keep_tokens()

	def resume(self) -> bool:
		"""
		Take up the tokens kept, if any: ksef2 refreshes the access token while the refresh token lasts
		"""
		state = frappe.cache.get_value(self.cache_key)
		if not state:
			return False
		try:
			self.session = self.ksef.authentication.resume(state)
		except ksef2.KSeFException:
			self.forget_tokens()
			return False
		return True

	def last_status(self) -> str | None:
		"""
		The code, description and details of the status in KSeF's last answer, if it has one
		"""
		answer = self.transport.last_response
		try:
			status = answer.json().get("status") if answer is not None else None
		except ValueError, AttributeError:
			return None
		if not isinstance(status, dict) or not status.get("code"):
			return None
		details = "; ".join(cstr(detail) for detail in status.get("details") or [])
		return " ".join(filter(None, (cstr(status["code"]), cstr(status.get("description")), details)))

	@property
	def cache_key(self) -> str:
		token_hash = hashlib.sha256(self.ksef_token.encode()).hexdigest()[:16]
		return f"ksef_bridge:tokens:{self.environment}:{self.nip}:{token_hash}"

	def keep_tokens(self) -> None:
		"""
		Keep the session's tokens, as ksef2's resume state, while its refresh token lasts
		"""
		if self.session is None:
			return
		state = self.session.resume_state()
		lifetime = int(state.refresh_token_valid_until.timestamp() - time()) - TOKEN_MARGIN
		if lifetime > 0:
			frappe.cache.set_value(self.cache_key, state.to_json(), expires_in_sec=lifetime)

	def forget_tokens(self) -> None:
		self.session = None
		frappe.cache.delete_value(self.cache_key)


class KSeFTransport(httpx.BaseTransport):
	"""
	The way out to KSeF: refuses a test that didn't mock KSeF and a site whose integrations are off, and logs
	requests as Integration Requests
	"""

	def __init__(self, client: KSeFClient, transport: httpx.BaseTransport | None = None):
		self.client = client
		self.mocked = transport is not None
		self.transport = transport or httpx.HTTPTransport(http2=True)
		self.last_response: httpx.Response | None = None

	def handle_request(self, request: httpx.Request) -> httpx.Response:
		# Tests mock KSeF: one that forgot to must not reach it. Live tests (tests/live) may, never PROD
		if frappe.in_test and frappe.flags.live_test:
			if self.client.environment == "PROD":
				raise KSeFError(f"Live tests must not call KSeF's PROD: {request.method} {request.url}")
		elif frappe.in_test and not self.mocked:
			raise KSeFError(f"Tests must not call KSeF: {request.method} {request.url}")
		if not self.mocked and not integrations_live():
			raise KSeFIntegrationsOff(integrations_off_message(SERVICE))
		started = monotonic()
		try:
			response = self.transport.handle_request(request)
			response.read()
		except httpx.HTTPError:
			self.log(request, error=traceback.format_exc())
			raise
		self.last_response = response
		if self.client.log_all_requests or response.status_code >= 400:
			self.log(request, response, elapsed=monotonic() - started)
		return response

	def close(self) -> None:
		self.transport.close()

	def log(
		self,
		request: httpx.Request,
		response: httpx.Response | None = None,
		error: str | None = None,
		elapsed: float | None = None,
	) -> None:
		"""
		Keep a request as an Integration Request, without the tokens or an invoice's XML
		"""
		if frappe.in_test:
			return
		path = request.url.path.split("/v2/", 1)[-1]
		secret = path.startswith(SECRET_PATHS)
		failed = bool(error) or (response is not None and response.status_code >= 400)
		if response is not None and failed and not error:
			error = f"{response.status_code} {response.reason_phrase or ''}".strip()
		output = None
		if response is not None:
			if secret and not failed:
				output = _("(holds a token: not kept)")
			elif "xml" in (response.headers.get("Content-Type") or "") and not failed:
				output = _("(an invoice's XML, {0} bytes: kept with its KSeF Invoice)").format(
					len(response.content or b"")
				)
			else:
				output = response.text[:LOGGED_RESPONSE_LENGTH]
		data = request.content.decode(errors="replace") if request.content else "{}"
		took = f" ({elapsed:.2f} s)" if elapsed is not None else ""
		query = f"?{request.url.query.decode()}" if request.url.query else ""
		deferred_insert(
			"Integration Request",
			[
				{
					"integration_request_service": SERVICE,
					"request_description": f"{request.method} {path}{took}"[:140],
					"url": self.client.base_url + path + query,
					"data": _("(holds a token: not kept)") if secret and request.content else data,
					"output": output,
					"error": error,
					"status": "Failed" if failed else "Completed",
					"reference_doctype": CONNECTION if self.client.connection else None,
					"reference_docname": self.client.connection,
				}
			],
		)


@contextmanager
def ksef_errors():
	"""
	ksef2's errors as the app's: KSeFRateLimited, KSeFAuthenticationError or KSeFError
	"""
	try:
		yield
	except KSeFError:
		raise
	except ksef2.KSeFRateLimitError as error:
		raise KSeFRateLimited(
			_("KSeF asks to wait {0} seconds before asking again").format(
				int(error.retry_after) if error.retry_after is not None else "?"
			),
			error.retry_after,
		) from error
	except (ksef2.KSeFAuthError, ksef2.KSeFPermissionDeniedError) as error:
		raise KSeFAuthenticationError(describe(error), error.status_code, codes(error)) from error
	except ksef2.KSeFApiError as error:
		raise KSeFError(describe(error), error.status_code, codes(error)) from error
	except ksef2.KSeFTransportError as error:
		raise KSeFError(
			_("KSeF couldn't be reached: {0}").format(error.cause_message or error.cause_type or error)
		) from error
	except ksef2.KSeFPollingTimeoutError as error:
		raise KSeFError(_("KSeF didn't finish the authentication in time")) from error
	except ksef2.KSeFResponseValidationError as error:
		raise KSeFError(_("KSeF answered something the client can't read: {0}").format(error)) from error
	except ksef2.KSeFException as error:
		raise KSeFError(str(error)) from error


def describe(error: ksef2.KSeFApiError) -> str:
	"""
	What KSeF answered, as ksef2 says it (the request, the HTTP status, KSeF's code, its description and
	details), without ksef2's hint or the trace ID
	"""
	lines = [line.strip() for line in str(error).splitlines()]
	return " ".join(line for line in lines if line and not line.startswith(("Hint:", "Trace ID:")))


def codes(error: ksef2.KSeFApiError) -> tuple:
	return (error.ksef_code,) if error.ksef_code is not None else ()


def as_dict(model) -> dict:
	"""
	One of ksef2's raw models as KSeF gives it: camelCase, without what it left out
	"""
	return model.model_dump(mode="json", by_alias=True, exclude_none=True)
