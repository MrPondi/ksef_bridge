import json
import logging
import os
import shutil
import tempfile
from base64 import b64decode, b64encode
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import frappe
import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from frappe.tests import IntegrationTestCase
from frappe.utils import today

from ksef_bridge import utils, white_list
from ksef_bridge.client import (
	KSeFAuthenticationError,
	KSeFClient,
	KSeFError,
	KSeFIntegrationsOff,
	KSeFRateLimited,
)
from ksef_bridge.tests.fixtures import BUYER_NIP, make_token
from ksef_bridge.utils import IntegrationsOff, integrations_live

TOKEN = make_token()
DATA = frappe.get_app_path("ksef_bridge", "tests", "data")
FILTERS = {
	"subjectType": "Subject2",
	"dateRange": {
		"dateType": "PermanentStorage",
		"from": "2026-12-01T00:00:00.000Z",
		"to": "2026-12-13T00:00:00.000Z",
		"restrictToPermanentStorageHwmDate": True,
	},
}


def make_key():
	"""
	A key and a certificate of it standing for the Ministry's
	"""
	key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
	name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "KSeF test")])
	now = datetime.now(UTC)
	certificate = (
		x509.CertificateBuilder()
		.subject_name(name)
		.issuer_name(name)
		.public_key(key.public_key())
		.serial_number(1)
		.not_valid_before(now - timedelta(days=1))
		.not_valid_after(now + timedelta(days=30))
		.sign(key, hashes.SHA256())
	)
	der = b64encode(certificate.public_bytes(serialization.Encoding.DER)).decode()
	return key, der


KEY, CERTIFICATE = make_key()
NOW = datetime.now(UTC)
LATER = (NOW + timedelta(minutes=15)).isoformat()
MUCH_LATER = (NOW + timedelta(days=7)).isoformat()
PUBLIC_KEYS = [
	{
		"certificate": CERTIFICATE,
		"publicKeyId": "k" * 44,
		"usage": [usage],
		"validFrom": (NOW - timedelta(days=1)).isoformat(),
		"validTo": (NOW + timedelta(days=30)).isoformat(),
	}
	for usage in ("KsefTokenEncryption", "SymmetricKeyEncryption")
]


def answer(status_code=200, body=None, content=None, headers=None):
	if content is not None:
		return httpx.Response(status_code, content=content, headers=headers)
	return httpx.Response(status_code, json=body if body is not None else {}, headers=headers)


def ksef_exception(code, description, *details):
	"""
	An error as KSeF answers it in its old format
	"""
	return {
		"exception": {
			"exceptionDetailList": [
				{"exceptionCode": code, "exceptionDescription": description, "details": list(details)}
			]
		}
	}


def status(code, description="Done", details=()):
	return answer(
		body={
			"startDate": NOW.isoformat(),
			"authenticationMethodInfo": {
				"category": {"code": "Token", "rawCode": "Token", "displayName": "Token"},
				"code": "Token",
				"displayName": "Token KSeF",
			},
			"status": {"code": code, "description": description, "details": list(details)},
		}
	)


def authentication_answers(code=200):
	"""
	KSeF's answers to an authentication with a KSeF token, in order
	"""
	return [
		answer(body=PUBLIC_KEYS),
		answer(
			body={
				"challenge": "c" * 36,
				"timestamp": "2026-12-13T12:00:00Z",
				"timestampMs": 1797163200000,
				"clientIp": "127.0.0.1",
			}
		),
		answer(
			202,
			{"referenceNumber": "r" * 36, "authenticationToken": {"token": "auth-jwt", "validUntil": LATER}},
		),
		status(100, "W toku"),
		status(code, "Done", ["Token poza okresem ważności"] if code != 200 else []),
		answer(
			body={
				"accessToken": {"token": "access-jwt", "validUntil": LATER},
				"refreshToken": {"token": "refresh-jwt", "validUntil": MUCH_LATER},
			}
		),
	]


def no_invoices():
	return answer(body={"invoices": [], "hasMore": False, "isTruncated": False})


def resume_state(access_until=LATER, access="access-jwt"):
	return json.dumps(
		{
			"format_version": "1",
			"access_token": access,
			"access_token_valid_until": access_until,
			"refresh_token": "refresh-jwt",
			"refresh_token_valid_until": MUCH_LATER,
		}
	)


class FakeKSeF:
	"""
	KSeF, answering each request with the next answer, and keeping the requests
	"""

	def __init__(self):
		self.answers = []
		self.requests = []

	def __call__(self, request: httpx.Request):
		self.requests.append(request)
		if not self.answers:
			raise AssertionError(f"No answer left for {request.method} {request.url.path}")
		next_answer = self.answers.pop(0)
		if isinstance(next_answer, Exception):
			raise next_answer
		return next_answer

	def calls(self):
		return [(request.method, request.url.path.removeprefix("/v2/")) for request in self.requests]


class ClientTestCase(IntegrationTestCase):
	def setUp(self):
		self.ksef = FakeKSeF()
		self.client = self.make_client()
		self.client.forget_tokens()
		self.addCleanup(self.client.forget_tokens)
		# ksef2 waits with time.sleep, between retries and polls
		sleeper = patch("time.sleep")
		self.sleep = sleeper.start()
		self.addCleanup(sleeper.stop)

	def make_client(self, token=TOKEN):
		return KSeFClient("DEMO", BUYER_NIP, token, transport=httpx.MockTransport(self.ksef))

	def bearer(self, index):
		return self.ksef.requests[index].headers.get("Authorization")


class TestAuthentication(ClientTestCase):
	def test_it_authenticates_with_the_encrypted_token_and_keeps_the_tokens(self):
		self.ksef.answers = [*authentication_answers(), no_invoices()]
		self.client.query_metadata(FILTERS)
		self.assertEqual(
			self.ksef.calls(),
			[
				("GET", "security/public-key-certificates"),
				("POST", "auth/challenge"),
				("POST", "auth/ksef-token"),
				("GET", f"auth/rev2/{'r' * 36}"),
				("GET", f"auth/rev2/{'r' * 36}"),
				("POST", "auth/token/redeem"),
				("POST", "invoices/query/metadata"),
			],
		)
		body = json.loads(self.ksef.requests[2].content)
		self.assertEqual(body["contextIdentifier"], {"type": "Nip", "value": BUYER_NIP})
		self.assertEqual(body["publicKeyId"], "k" * 44)
		decrypted = KEY.decrypt(
			b64decode(body["encryptedToken"]),
			padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
		)
		self.assertEqual(decrypted.decode(), f"{TOKEN}|1797163200000")
		self.assertEqual(self.bearer(3), "Bearer auth-jwt")
		self.assertEqual(self.bearer(6), "Bearer access-jwt")

		# Another client, as the next job is, takes the kept tokens from Redis
		self.ksef.answers, self.ksef.requests = [no_invoices()], []
		self.make_client().query_metadata(FILTERS)
		self.assertEqual(self.ksef.calls(), [("POST", "invoices/query/metadata")])
		self.assertEqual(self.bearer(0), "Bearer access-jwt")

	def test_a_lapsed_access_token_is_refreshed(self):
		frappe.cache.set_value(
			self.client.cache_key, resume_state(access_until=NOW.isoformat(), access="old")
		)
		self.ksef.answers = [
			answer(body={"accessToken": {"token": "new-access", "validUntil": LATER}}),
			no_invoices(),
		]
		self.client.query_metadata(FILTERS)
		self.assertEqual(
			self.ksef.calls(), [("POST", "auth/token/refresh"), ("POST", "invoices/query/metadata")]
		)
		self.assertEqual(self.bearer(0), "Bearer refresh-jwt")
		self.assertEqual(self.bearer(1), "Bearer new-access")
		# The refreshed token is kept for the next job
		self.assertIn("new-access", frappe.cache.get_value(self.client.cache_key))

	def test_tokens_ksef_no_longer_takes_are_made_again(self):
		frappe.cache.set_value(self.client.cache_key, resume_state(access="revoked"))
		self.ksef.answers = [
			answer(401, {"title": "Unauthorized", "status": 401}),
			answer(401, {"title": "Unauthorized", "status": 401}),
			*authentication_answers(),
			no_invoices(),
		]
		self.client.query_metadata(FILTERS)
		self.assertEqual(
			self.ksef.calls()[:2], [("POST", "invoices/query/metadata"), ("POST", "auth/token/refresh")]
		)
		self.assertEqual(self.ksef.calls()[-1], ("POST", "invoices/query/metadata"))
		self.assertEqual(self.bearer(-1), "Bearer access-jwt")

	def test_a_refused_token_says_why(self):
		self.ksef.answers = authentication_answers(450)
		with self.assertRaisesRegex(KSeFAuthenticationError, "450.*Token poza okresem ważności"):
			self.client.authenticate()

	def test_no_token_no_authentication(self):
		self.assertRaises(KSeFAuthenticationError, self.make_client(token="").authenticate)


class TestRequests(ClientTestCase):
	def setUp(self):
		super().setUp()
		frappe.cache.set_value(self.client.cache_key, resume_state())

	def test_the_metadata_is_as_ksef_gives_it(self):
		with open(f"{DATA}/metadata.json") as file:
			meta = json.load(file)["vat"]
		self.ksef.answers = [
			answer(
				body={
					"invoices": [meta],
					"hasMore": False,
					"isTruncated": False,
					"permanentStorageHwmDate": "2026-12-13T12:30:00+00:00",
				}
			)
		]
		page = self.client.query_metadata(FILTERS, 250, 50)
		invoice = page["invoices"][0]
		for key in ("ksefNumber", "invoiceHash", "invoiceType", "grossAmount", "currency"):
			self.assertEqual(invoice[key], meta[key])
		self.assertEqual(invoice["seller"]["nip"], meta["seller"]["nip"])
		self.assertTrue(invoice["permanentStorageDate"].startswith("2026-12-13T12:21:36.590301"))
		self.assertTrue(page["permanentStorageHwmDate"].startswith("2026-12-13T12:30:00"))
		request = self.ksef.requests[0]
		self.assertEqual(
			dict(request.url.params), {"pageOffset": "250", "pageSize": "50", "sortOrder": "Asc"}
		)
		self.assertEqual(json.loads(request.content)["dateRange"]["dateType"], "PermanentStorage")

	def test_an_invoice_is_its_xml_and_hash(self):
		self.ksef.answers = [
			answer(
				content=b"<Faktura/>", headers={"x-ms-meta-hash": "abc=", "Content-Type": "application/xml"}
			)
		]
		self.assertEqual(self.client.get_invoice("123-20261213-ABC-DE"), (b"<Faktura/>", "abc="))
		self.assertEqual(self.ksef.calls(), [("GET", "invoices/ksef/123-20261213-ABC-DE")])

	def test_a_busy_or_failing_ksef_is_asked_again(self):
		self.ksef.answers = [
			answer(503, {}),
			answer(429, {"status": {"code": 429, "description": "Too Many"}}, headers={"Retry-After": "1"}),
			httpx.ConnectError("dropped"),
			no_invoices(),
		]
		self.assertEqual(self.client.query_metadata(FILTERS)["invoices"], [])
		self.assertEqual(len(self.ksef.requests), 4)
		self.sleep.assert_any_call(1.0)

	def test_a_long_wait_is_left_to_the_next_run(self):
		self.ksef.answers = [
			answer(429, {"status": {"code": 429, "description": "Too Many"}}, headers={"Retry-After": "3600"})
		]
		with self.assertRaises(KSeFRateLimited) as raised:
			self.client.query_metadata(FILTERS)
		self.assertEqual(raised.exception.retry_after, 3600)
		self.assertEqual(len(self.ksef.requests), 1)

	def test_a_refused_request_carries_ksefs_reason(self):
		self.ksef.answers = [answer(400, ksef_exception(21405, "Błąd walidacji", "dateRange"))]
		with self.assertRaisesRegex(KSeFError, "21405.*Błąd walidacji.*dateRange") as raised:
			self.client.query_metadata(FILTERS)
		self.assertEqual(raised.exception.codes, (21405,))
		self.assertEqual(len(self.ksef.requests), 1)

	def test_filters_that_arent_ksefs_are_refused_before_asking(self):
		with self.assertRaisesRegex(KSeFError, "filters"):
			self.client.query_metadata({"subjectType": "Subject2"})
		self.assertEqual(self.ksef.requests, [])

	def test_a_token_status_ksef_doesnt_give_is_none(self):
		self.ksef.answers = [answer(404, ksef_exception(21000, "Nie znaleziono"))]
		self.assertIsNone(self.client.get_token_status("20261201-EC-0000000000-0000000000-00"))


class TestGuard(IntegrationTestCase):
	def test_tests_never_reach_ksef(self):
		client = KSeFClient("DEMO", BUYER_NIP, TOKEN)
		client.forget_tokens()
		with self.assertRaisesRegex(KSeFError, "Tests must not call KSeF"):
			client.authenticate()

	def test_live_tests_never_reach_prod(self):
		client = KSeFClient("PROD", BUYER_NIP, TOKEN)
		client.forget_tokens()
		frappe.flags.live_test = True
		self.addCleanup(frappe.flags.pop, "live_test", None)
		with self.assertRaisesRegex(KSeFError, "must not call KSeF's PROD"):
			client.authenticate()

	def test_test_is_no_environment(self):
		self.assertRaises(KSeFError, KSeFClient, "TEST", BUYER_NIP, TOKEN)

	def test_a_site_whose_integrations_are_off_never_reaches_ksef(self):
		client = KSeFClient("DEMO", BUYER_NIP, TOKEN)
		client.forget_tokens()
		# As a live test may reach DEMO: only the site's switch stops it, before the network
		frappe.flags.live_test = True
		self.addCleanup(frappe.flags.pop, "live_test", None)
		with (
			patch.object(utils, "read_site_config", return_value={"integrations_live": 0}),
			patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError("reached KSeF")),
		):
			with self.assertRaisesRegex(KSeFIntegrationsOff, "integrations are off"):
				client.authenticate()
			with self.assertRaisesRegex(KSeFIntegrationsOff, "integrations are off"):
				client.get_invoice("5265877635-20261213-0100A0A0A0A0-0A")


class TestIntegrationsLive(IntegrationTestCase):
	def test_it_is_off_unless_the_site_config_sets_it(self):
		for value, expected in (
			(None, False),
			(0, False),
			("0", False),
			("", False),
			(1, True),
			("1", True),
			(True, True),
			("true", True),
			("TRUE", True),
			("yes", True),
			("On", True),
			("no", False),
			("2", False),
			(False, False),
		):
			with patch.object(utils, "read_site_config", return_value={"integrations_live": value}):
				self.assertIs(integrations_live(), expected, value)

	def test_it_is_read_from_the_sites_own_config_only(self):
		directory = tempfile.mkdtemp()
		self.addCleanup(shutil.rmtree, directory)
		path = os.path.join(directory, "site_config.json")
		with patch.object(frappe, "get_site_path", return_value=path):
			# common_site_config.json, which frappe.conf takes too, is every site's: it doesn't count
			with patch.dict(frappe.conf, {"integrations_live": 1}):
				self.assertFalse(integrations_live())
			with open(path, "w") as config:
				json.dump({"integrations_live": 1}, config)
			self.assertTrue(integrations_live())
			with open(path, "w") as config:
				config.write("{not json")
			self.assertFalse(integrations_live())

	def test_a_job_skipped_says_so_once_a_run_as_a_warning(self):
		frappe.flags.pop("ksef_bridge_skipped", None)
		self.addCleanup(frappe.flags.pop, "ksef_bridge_skipped", None)
		logger = utils.frappe.logger("ksef_bridge", allow_site=True)
		with patch.object(logger, "warning") as warning:
			utils.skipped("The hourly KSeF pull")
			utils.skipped("The hourly KSeF pull")
		warning.assert_called_once()
		self.assertIn("integrations_live", warning.call_args.args[0])
		self.assertLessEqual(logger.level, logging.WARNING)

	def test_the_white_list_isnt_asked_while_it_is_off(self):
		frappe.flags.live_test = True
		self.addCleanup(frappe.flags.pop, "live_test", None)
		with (
			patch.object(utils, "read_site_config", return_value={"integrations_live": 0}),
			patch.object(white_list.httpx, "get", side_effect=AssertionError("asked the white list")),
		):
			with self.assertRaisesRegex(IntegrationsOff, "integrations are off"):
				white_list.is_account_on_white_list(BUYER_NIP, "61109010140000071219812874", today())
