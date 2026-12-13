"""
The client of KSeF's API 2.0 (the Ministry's open-api.json, https://github.com/CIRFMF/ksef-docs), as far as
the pull needs it: authentication with a KSeF token, the invoices' metadata, one invoice's XML.

**Authentication** is by the KSeF token only, never a certificate: POST /auth/challenge, then
POST /auth/ksef-token with `{token}|{the challenge's timestampMs}` encrypted RSA-OAEP (SHA-256) with the
Ministry's `KsefTokenEncryption` key, poll the operation until it is done, and redeem it once for an access
token and a refresh token, each with its `validUntil`. Both are kept in Redis (not the database, so a rolled
back job keeps them) until shortly before they lapse; an access token that has lapsed is refreshed, and one
that can't be is made again from the KSeF token.

A request KSeF turns away as busy (429) is sent again after its `Retry-After`, as is one that fails (5xx) or
whose connection drops, a few times within a time limit; a 429 that asks for longer raises KSeFRateLimited,
for the next run. Failed requests, and all of them while the connection's Log All Requests is ticked, are kept
as Integration Requests (service "KSeF") with `frappe.deferred_insert`, so a rolled-back job keeps its log. The
KSeF token, the tokens KSeF gives and the invoices' XML are never kept in them.
"""

import hashlib
import random
import traceback
from base64 import b64decode, b64encode
from datetime import UTC, datetime
from itertools import count
from time import monotonic, sleep
from typing import Self

import frappe
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from frappe import _
from frappe.deferred_insert import deferred_insert
from frappe.utils import cstr

from ksef_bridge.utils import parse_ksef_datetime

SERVICE = "KSeF"
CONNECTION = "KSeF Connection"
BASE_URLS = {
	"DEMO": "https://api-demo.ksef.mf.gov.pl/v2/",
	"PROD": "https://api.ksef.mf.gov.pl/v2/",
}
# Seconds KSeF has to answer
TIMEOUT = 60
MAX_RETRIES = 3
# Seconds within which a request is sent again: in a job, and while a person waits
RETRY_TIME_LIMIT = 120
RETRY_TIME_LIMIT_IN_REQUEST = 10
# How long to wait for an authentication to finish, polling once a second or so
AUTHENTICATION_TIME_LIMIT = 60
# A token is taken as lapsed this many seconds before it does
TOKEN_MARGIN = 60
PUBLIC_KEYS_CACHE_SECONDS = 6 * 60 * 60
# KSeF's error: the key the token was encrypted with is unknown or withdrawn
UNKNOWN_KEY = 21470
# The most of an answer an Integration Request keeps
LOGGED_RESPONSE_LENGTH = 64 * 1024
# Paths whose requests or answers hold a token
SECRET_PATHS = ("auth/", "tokens")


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
	):
		if environment not in BASE_URLS:
			raise KSeFError(_("Unknown KSeF environment: {0}").format(environment))
		self.environment = environment
		self.base_url = BASE_URLS[environment]
		self.nip = cstr(nip).strip()
		self.ksef_token = cstr(ksef_token).strip()
		self.log_all_requests = bool(log_all_requests)
		self.connection = connection
		self.session = requests.Session()
		self.session.headers["Accept"] = "application/json"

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
		One page of the metadata of the invoices that match the filters, oldest first
		"""
		response = self.call(
			"POST",
			"invoices/query/metadata",
			params={"pageOffset": page_offset, "pageSize": page_size, "sortOrder": "Asc"},
			json=filters,
		)
		body = self.read_json(response)
		if not isinstance(body, dict) or not isinstance(body.get("invoices"), list):
			raise KSeFError(
				_("KSeF answered the query without its invoices: {0}").format(response.text[:500])
			)
		return body

	def get_invoice(self, ksef_number: str) -> tuple[bytes, str | None]:
		"""
		An invoice's XML, as KSeF holds it, and the SHA-256 KSeF gives of it (Base64), if any
		"""
		response = self.call(
			"GET", f"invoices/ksef/{ksef_number}", accept="application/xml", reference=("KSeF Invoice", None)
		)
		if not response.ok:
			raise self.error(response)
		if not response.content:
			raise KSeFError(_("KSeF answered without the XML of {0}").format(ksef_number))
		return response.content, response.headers.get("x-ms-meta-hash")

	def get_token_status(self, reference_number: str) -> dict | None:
		"""
		What KSeF says of a KSeF token (its status, validFrom, validTo), or None when it says nothing
		"""
		response = self.call("GET", f"tokens/rev2/{reference_number}")
		if response.status_code in (403, 404, 405, 410):
			return None
		body = self.read_json(response)
		return body if isinstance(body, dict) else None

	# Authentication

	def call(self, method: str, path: str, **kwargs) -> requests.Response:
		"""
		A request with the access token, made again if KSeF no longer takes the one kept
		"""
		response = self.request(method, path, bearer=self.get_access_token(), **kwargs)
		if response.status_code == 401:
			self.forget_tokens()
			response = self.request(method, path, bearer=self.get_access_token(), **kwargs)
		return response

	def get_access_token(self) -> str:
		tokens = frappe.cache.get_value(self.cache_key) or {}
		now = datetime.now(UTC).timestamp()
		if tokens.get("access") and tokens.get("access_until", 0) - TOKEN_MARGIN > now:
			return tokens["access"]
		if tokens.get("refresh") and tokens.get("refresh_until", 0) - TOKEN_MARGIN > now:
			response = self.request("POST", "auth/token/refresh", bearer=tokens["refresh"])
			if response.ok:
				access = self.read_json(response).get("accessToken") or {}
				if access.get("token"):
					tokens["access"] = access["token"]
					tokens["access_until"] = get_timestamp(access.get("validUntil"))
					self.keep_tokens(tokens)
					return tokens["access"]
		return self.authenticate()["access"]

	def authenticate(self) -> dict:
		"""
		Authenticate with the KSeF token, and keep the access and refresh tokens it gives
		"""
		if not self.ksef_token:
			raise KSeFAuthenticationError(_("No KSeF token to authenticate with"))
		for attempt in range(2):
			challenge = self.read_json(self.request("POST", "auth/challenge"))
			try:
				timestamp = int(challenge["timestampMs"])
				key, key_id = self.get_public_key("KsefTokenEncryption", reload=attempt > 0)
				body = {
					"challenge": challenge["challenge"],
					"contextIdentifier": {"type": "Nip", "value": self.nip},
					"encryptedToken": encrypt(key, f"{self.ksef_token}|{timestamp}".encode()),
				}
				if key_id:
					# Without it, a request made as KSeF changes its keys fails
					body["publicKeyId"] = key_id
			except (KeyError, TypeError, ValueError) as error:
				raise KSeFError(_("KSeF's challenge couldn't be read: {0}").format(error))
			response = self.request("POST", "auth/ksef-token", json=body)
			if response.status_code == 400 and UNKNOWN_KEY in describe_error(response)[1] and not attempt:
				continue
			started = self.read_json(response)
			break
		try:
			reference_number = started["referenceNumber"]
			authentication_token = started["authenticationToken"]["token"]
		except (KeyError, TypeError):
			raise KSeFError(_("KSeF didn't start the authentication: {0}").format(response.text[:500]))

		self.wait_for_authentication(reference_number, authentication_token)
		redeemed = self.read_json(
			self.request("POST", "auth/token/redeem", bearer=authentication_token, retry_on_error=False)
		)
		try:
			tokens = {
				"access": redeemed["accessToken"]["token"],
				"access_until": get_timestamp(redeemed["accessToken"].get("validUntil")),
				"refresh": redeemed["refreshToken"]["token"],
				"refresh_until": get_timestamp(redeemed["refreshToken"].get("validUntil")),
			}
		except (KeyError, TypeError):
			raise KSeFError(_("KSeF gave no tokens"))
		self.keep_tokens(tokens)
		return tokens

	def wait_for_authentication(self, reference_number: str, authentication_token: str) -> dict:
		"""
		Poll an authentication until KSeF says it is done, and raise when it failed
		"""
		started = monotonic()
		path = f"auth/rev2/{reference_number}"
		for attempt in count():
			response = self.request("GET", path, bearer=authentication_token)
			if response.status_code in (404, 405, 410) and "rev2" in path:
				# Until KSeF has the new revision everywhere
				path = f"auth/{reference_number}"
				continue
			body = self.read_json(response)
			status = body.get("status") or {}
			code = status.get("code")
			if code == 200:
				return body
			if code != 100:
				details = "; ".join(cstr(detail) for detail in status.get("details") or [])
				raise KSeFAuthenticationError(
					_("KSeF refused the authentication: {0} {1}").format(
						code, " ".join(filter(None, (status.get("description"), details)))
					),
					code,
				)
			if monotonic() - started > AUTHENTICATION_TIME_LIMIT:
				raise KSeFError(_("KSeF didn't finish the authentication in time"))
			sleep(min(0.5 * (attempt + 1), 3))
		raise AssertionError("unreachable")

	@property
	def cache_key(self) -> str:
		token_hash = hashlib.sha256(self.ksef_token.encode()).hexdigest()[:16]
		return f"ksef_bridge:tokens:{self.environment}:{self.nip}:{token_hash}"

	def keep_tokens(self, tokens: dict) -> None:
		lifetime = int(max(tokens.get("refresh_until", 0), tokens.get("access_until", 0)) - time_now())
		if lifetime > 0:
			frappe.cache.set_value(self.cache_key, tokens, expires_in_sec=lifetime)

	def forget_tokens(self) -> None:
		frappe.cache.delete_value(self.cache_key)

	def get_public_key(self, usage: str, reload: bool = False) -> tuple:
		"""
		The Ministry's public key for this use (valid now, the latest to start), and its publicKeyId
		"""
		cache_key = f"ksef_bridge:public_keys:{self.environment}"
		certificates = None if reload else frappe.cache.get_value(cache_key)
		if not certificates:
			certificates = self.read_json(self.request("GET", "security/public-key-certificates"))
			if not isinstance(certificates, list):
				raise KSeFError(_("KSeF gave no public keys"))
			frappe.cache.set_value(cache_key, certificates, expires_in_sec=PUBLIC_KEYS_CACHE_SECONDS)
		now = datetime.now(UTC)
		usable = [
			certificate
			for certificate in certificates
			if usage in (certificate.get("usage") or [])
			and (parse_ksef_datetime(certificate.get("validFrom")) or now) <= now
			and now <= (parse_ksef_datetime(certificate.get("validTo")) or now)
		]
		if not usable:
			raise KSeFError(_("KSeF has no public key for {0}").format(usage))
		latest = max(usable, key=lambda certificate: parse_ksef_datetime(certificate.get("validFrom")) or now)
		public_key = x509.load_der_x509_certificate(b64decode(latest["certificate"])).public_key()
		return public_key, latest.get("publicKeyId")

	# Requests

	def request(
		self,
		method: str,
		path: str,
		bearer: str | None = None,
		params: dict | None = None,
		json: dict | None = None,
		accept: str = "application/json",
		retry_on_error: bool = True,
		reference: tuple[str | None, str | None] = (None, None),
	) -> requests.Response:
		url = self.base_url + path
		# Tests mock KSeF: one that forgot to must not reach it. Live tests (tests/live) may, never PROD
		if frappe.in_test and frappe.flags.live_test:
			if self.environment == "PROD":
				raise KSeFError(f"Live tests must not call KSeF's PROD: {method} {url}")
		elif frappe.in_test and getattr(self.session.request, "__func__", None) is requests.Session.request:
			raise KSeFError(f"Tests must not call KSeF: {method} {url}")
		headers = {"Accept": accept}
		if bearer:
			headers["Authorization"] = f"Bearer {bearer}"
		started = monotonic()
		for attempt in count():
			try:
				response = self.session.request(
					method, url, params=params, json=json, headers=headers, timeout=TIMEOUT
				)
			except requests.RequestException as error:
				retry_in = get_retry_delay(attempt, started, error=error) if retry_on_error else None
				self.log_request(method, path, json, error=traceback.format_exc(), retry_in=retry_in)
				if retry_in is None:
					raise KSeFError(_("KSeF couldn't be reached: {0}").format(error)) from error
			else:
				retry_in = get_retry_delay(attempt, started, response=response, retry_on_error=retry_on_error)
				if self.log_all_requests or not response.ok:
					self.log_request(
						method, path, json, response=response, retry_in=retry_in, reference=reference
					)
				if retry_in is None:
					if response.status_code == 429:
						retry_after = parse_retry_after(response.headers.get("Retry-After"))
						raise KSeFRateLimited(
							_("KSeF asks to wait {0} seconds before asking again").format(
								int(retry_after) if retry_after is not None else "?"
							),
							retry_after,
						)
					return response
			sleep(retry_in)
		raise AssertionError("unreachable")

	def read_json(self, response: requests.Response):
		if not response.ok:
			raise self.error(response)
		try:
			return response.json()
		except ValueError:
			raise KSeFError(_("KSeF answered something that isn't JSON: {0}").format(response.text[:500]))

	def error(self, response: requests.Response) -> KSeFError:
		message, codes = describe_error(response)
		error_class = KSeFAuthenticationError if response.status_code in (401, 403) else KSeFError
		return error_class(
			_("KSeF answered {0}: {1}").format(response.status_code, message), response.status_code, codes
		)

	def log_request(
		self,
		method: str,
		path: str,
		data: dict | None,
		response: requests.Response | None = None,
		error: str | None = None,
		retry_in: float | None = None,
		reference: tuple[str | None, str | None] = (None, None),
	) -> None:
		"""
		Keep a request as an Integration Request, without the tokens or an invoice's XML
		"""
		if frappe.in_test:
			return
		secret = path.startswith(SECRET_PATHS)
		failed = bool(error) or (response is not None and not response.ok)
		if response is not None and not response.ok and not error:
			error = f"{response.status_code} {response.reason or ''}".strip()
		if retry_in is not None:
			error = f"{error}\nSent again in {retry_in:.1f} s"
		output = None
		if response is not None:
			if secret and response.ok:
				output = _("(holds a token: not kept)")
			elif "xml" in (response.headers.get("Content-Type") or "") and response.ok:
				output = _("(an invoice's XML, {0} bytes: kept with its KSeF Invoice)").format(
					len(response.content or b"")
				)
			else:
				output = response.text[:LOGGED_RESPONSE_LENGTH]
		elapsed = f" ({response.elapsed.total_seconds():.2f} s)" if response is not None else ""
		deferred_insert(
			"Integration Request",
			[
				{
					"integration_request_service": SERVICE,
					"request_description": f"{method} {path}{elapsed}"[:140],
					"url": self.base_url + path,
					"data": _("(holds a token: not kept)") if secret and data else frappe.as_json(data or {}),
					"output": output,
					"error": error,
					"status": "Failed" if failed else "Completed",
					"reference_doctype": reference[0] or (CONNECTION if self.connection else None),
					"reference_docname": reference[1] or self.connection,
				}
			],
		)


def encrypt(public_key, data: bytes) -> str:
	"""
	Data encrypted RSA-OAEP with SHA-256 under a public key, in Base64
	"""
	encrypted = public_key.encrypt(
		data, padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
	)
	return b64encode(encrypted).decode()


def describe_error(response: requests.Response) -> tuple[str, tuple]:
	"""
	The error KSeF gives in its answer, and its error codes. KSeF answers an ExceptionResponse, a status (429),
	or Problem Details.
	"""
	try:
		body = response.json()
	except ValueError:
		return (response.text[:500] or response.reason or ""), ()
	if not isinstance(body, dict):
		return response.text[:500], ()
	exception = body.get("exception")
	if isinstance(exception, dict) and exception.get("exceptionDetailList"):
		messages, codes = [], []
		for detail in exception["exceptionDetailList"]:
			codes.append(detail.get("exceptionCode"))
			text = " ".join(
				filter(
					None,
					(
						f"{detail.get('exceptionCode')}:",
						cstr(detail.get("exceptionDescription")),
						"; ".join(cstr(item) for item in detail.get("details") or []),
					),
				)
			)
			messages.append(text)
		return " | ".join(messages)[:1000], tuple(codes)
	status = body.get("status")
	if isinstance(status, dict):
		details = "; ".join(cstr(item) for item in status.get("details") or [])
		return " ".join(filter(None, (cstr(status.get("description")), details)))[:1000], ()
	if body.get("title") or body.get("detail"):
		return " ".join(filter(None, (cstr(body.get("title")), cstr(body.get("detail")))))[:1000], ()
	return response.text[:500], ()


def get_retry_delay(
	attempt: int, started: float, response=None, error=None, retry_on_error: bool = True
) -> float | None:
	"""
	How many seconds to wait before sending a request again, or None to keep what it got.

	A request is sent again when KSeF turned it away as busy (429), and, unless `retry_on_error` is off (as for
	redeeming an authentication, which works once only), when it failed (5xx) or its connection dropped. It
	waits 1, 2 and 4 seconds, a little longer at random, or the Retry-After KSeF asks for when that is longer,
	at most MAX_RETRIES times and only while the next try starts within the time limit. A timeout isn't sent
	again, and neither is an SSL error.
	"""
	if attempt >= MAX_RETRIES:
		return None
	retry_after = None
	if response is not None:
		if response.status_code == 429:
			retry_after = parse_retry_after(response.headers.get("Retry-After"))
		elif response.status_code < 500 or not retry_on_error:
			return None
	elif (
		not retry_on_error
		or not isinstance(error, requests.exceptions.ConnectionError)
		or isinstance(error, requests.exceptions.SSLError | requests.exceptions.Timeout)
	):
		return None
	delay = max(2**attempt * random.uniform(1, 1.5), retry_after or 0)
	time_limit = RETRY_TIME_LIMIT_IN_REQUEST if frappe.request else RETRY_TIME_LIMIT
	if monotonic() - started + delay > time_limit:
		return None
	return delay


def parse_retry_after(value) -> float | None:
	"""
	The seconds a Retry-After header asks to wait
	"""
	value = cstr(value).strip()
	try:
		return max(0.0, float(value))
	except ValueError:
		return None


def get_timestamp(value) -> float:
	moment = parse_ksef_datetime(value)
	return moment.timestamp() if moment else time_now() + 600


def time_now() -> float:
	return datetime.now(UTC).timestamp()
