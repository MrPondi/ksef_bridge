from base64 import b64decode, b64encode
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import frappe
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from frappe.tests import IntegrationTestCase

from ksef_bridge.client import (
	BASE_URLS,
	KSeFAuthenticationError,
	KSeFClient,
	KSeFError,
	KSeFRateLimited,
	describe_error,
)
from ksef_bridge.tests.fixtures import BUYER_NIP, make_token

TOKEN = make_token()


def answer(status_code=200, body=None, text=None, headers=None, content=None):
	response = MagicMock(spec=requests.Response)
	response.status_code = status_code
	response.ok = status_code < 400
	response.reason = ""
	response.headers = headers or {}
	response.content = content if content is not None else b""
	response.text = text if text is not None else frappe.as_json(body)
	if text is not None or content is not None:
		response.json.side_effect = ValueError("not JSON")
	else:
		response.json.return_value = body
	return response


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
LATER = (datetime.now(UTC) + timedelta(minutes=15)).isoformat()
MUCH_LATER = (datetime.now(UTC) + timedelta(days=7)).isoformat()
PUBLIC_KEYS = [
	{
		"certificate": CERTIFICATE,
		"publicKeyId": "k" * 44,
		"usage": ["KsefTokenEncryption"],
		"validFrom": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
		"validTo": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
	},
	{
		"certificate": "not used",
		"usage": ["SymmetricKeyEncryption"],
		"validFrom": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
		"validTo": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
	},
]


def authentication_answers(status_code=200):
	"""
	KSeF's answers to an authentication with a KSeF token, in order
	"""
	return [
		answer(
			body={"challenge": "c" * 36, "timestamp": "2026-12-13T12:00:00Z", "timestampMs": 1797163200000}
		),
		answer(body=PUBLIC_KEYS),
		answer(
			202,
			{"referenceNumber": "r" * 36, "authenticationToken": {"token": "auth-jwt", "validUntil": LATER}},
		),
		answer(body={"status": {"code": 100, "description": "W toku"}}),
		answer(
			body={
				"status": {
					"code": status_code,
					"description": "Done",
					"details": ["Token poza okresem ważności"],
				}
			}
		),
		answer(
			body={
				"accessToken": {"token": "access-jwt", "validUntil": LATER},
				"refreshToken": {"token": "refresh-jwt", "validUntil": MUCH_LATER},
			}
		),
	]


class ClientTestCase(IntegrationTestCase):
	def setUp(self):
		self.client = KSeFClient("TEST", BUYER_NIP, TOKEN)
		self.client.forget_tokens()
		frappe.cache.delete_value("ksef_bridge:public_keys:TEST")
		patcher = patch.object(self.client.session, "request")
		self.request = patcher.start()
		self.addCleanup(patcher.stop)
		for name in ("ksef_bridge.client.sleep",):
			sleeper = patch(name)
			sleeper.start()
			self.addCleanup(sleeper.stop)
		self.addCleanup(self.client.forget_tokens)

	def calls(self):
		return [
			(call.args[0], call.args[1].removeprefix(BASE_URLS["TEST"]))
			for call in self.request.call_args_list
		]


class TestAuthentication(ClientTestCase):
	def test_it_authenticates_with_the_encrypted_token_and_keeps_the_tokens(self):
		self.request.side_effect = [
			*authentication_answers(),
			answer(body={"invoices": [], "hasMore": False}),
		]
		self.client.query_metadata({"subjectType": "Subject2"})
		self.assertEqual(
			self.calls(),
			[
				("POST", "auth/challenge"),
				("GET", "security/public-key-certificates"),
				("POST", "auth/ksef-token"),
				("GET", f"auth/rev2/{'r' * 36}"),
				("GET", f"auth/rev2/{'r' * 36}"),
				("POST", "auth/token/redeem"),
				("POST", "invoices/query/metadata"),
			],
		)
		body = self.request.call_args_list[2].kwargs["json"]
		self.assertEqual(body["contextIdentifier"], {"type": "Nip", "value": BUYER_NIP})
		self.assertEqual(body["publicKeyId"], "k" * 44)
		decrypted = KEY.decrypt(
			b64decode(body["encryptedToken"]),
			padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
		)
		self.assertEqual(decrypted.decode(), f"{TOKEN}|1797163200000")
		self.assertEqual(self.request.call_args_list[3].kwargs["headers"]["Authorization"], "Bearer auth-jwt")
		self.assertEqual(
			self.request.call_args_list[6].kwargs["headers"]["Authorization"], "Bearer access-jwt"
		)

		# The next call takes the kept access token
		self.request.side_effect = [answer(body={"invoices": [], "hasMore": False})]
		self.request.reset_mock()
		self.client.query_metadata({"subjectType": "Subject2"})
		self.assertEqual(self.calls(), [("POST", "invoices/query/metadata")])

	def test_a_lapsed_access_token_is_refreshed(self):
		frappe.cache.set_value(
			self.client.cache_key,
			{"access": "old", "access_until": 0, "refresh": "refresh-jwt", "refresh_until": 9e12},
		)
		self.request.side_effect = [
			answer(body={"accessToken": {"token": "new-access", "validUntil": LATER}}),
			answer(body={"invoices": [], "hasMore": False}),
		]
		self.client.query_metadata({})
		self.assertEqual(self.calls(), [("POST", "auth/token/refresh"), ("POST", "invoices/query/metadata")])
		self.assertEqual(
			self.request.call_args_list[0].kwargs["headers"]["Authorization"], "Bearer refresh-jwt"
		)
		self.assertEqual(
			self.request.call_args_list[1].kwargs["headers"]["Authorization"], "Bearer new-access"
		)

	def test_an_access_token_ksef_no_longer_takes_is_made_again(self):
		frappe.cache.set_value(self.client.cache_key, {"access": "revoked", "access_until": 9e12})
		self.request.side_effect = [
			answer(401, {}),
			*authentication_answers(),
			answer(body={"invoices": [], "hasMore": False}),
		]
		self.client.query_metadata({})
		self.assertEqual(
			self.request.call_args_list[-1].kwargs["headers"]["Authorization"], "Bearer access-jwt"
		)

	def test_a_refused_token_says_why(self):
		self.request.side_effect = authentication_answers(450)
		with self.assertRaisesRegex(KSeFAuthenticationError, "450.*Token poza okresem ważności"):
			self.client.authenticate()

	def test_the_old_status_path_is_asked_where_rev2_is_missing(self):
		answers = authentication_answers()
		answers.insert(3, answer(404, {}))
		self.request.side_effect = answers
		self.client.authenticate()
		self.assertIn(("GET", f"auth/{'r' * 36}"), self.calls())

	def test_an_unknown_key_is_read_again_once(self):
		unknown = answer(
			400,
			{
				"exception": {
					"exceptionDetailList": [
						{"exceptionCode": 21470, "exceptionDescription": "Klucz nieznany"}
					]
				}
			},
		)
		answers = authentication_answers()
		self.request.side_effect = [
			answers[0],
			answers[1],
			unknown,
			answers[0],
			answer(body=PUBLIC_KEYS),
			*answers[2:],
		]
		self.client.authenticate()
		self.assertEqual(self.calls().count(("GET", "security/public-key-certificates")), 2)

	def test_no_token_no_authentication(self):
		self.assertRaises(KSeFAuthenticationError, KSeFClient("TEST", BUYER_NIP, "").authenticate)


class TestRequests(ClientTestCase):
	def setUp(self):
		super().setUp()
		frappe.cache.set_value(self.client.cache_key, {"access": "access-jwt", "access_until": 9e12})

	def test_an_invoice_is_its_xml_and_hash(self):
		self.request.return_value = answer(content=b"<Faktura/>", headers={"x-ms-meta-hash": "abc="})
		self.assertEqual(self.client.get_invoice("123-20261213-ABC-DE"), (b"<Faktura/>", "abc="))
		self.assertEqual(self.request.call_args.kwargs["headers"]["Accept"], "application/xml")

	def test_a_busy_or_failing_ksef_is_asked_again(self):
		self.request.side_effect = [
			answer(503, {}),
			answer(429, {}, headers={"Retry-After": "1"}),
			requests.ConnectionError("dropped"),
			answer(body={"invoices": [], "hasMore": False}),
		]
		self.assertEqual(self.client.query_metadata({})["invoices"], [])
		self.assertEqual(self.request.call_count, 4)

	def test_a_long_wait_is_left_to_the_next_run(self):
		self.request.return_value = answer(429, {"status": {"code": 429}}, headers={"Retry-After": "3600"})
		with self.assertRaises(KSeFRateLimited) as raised:
			self.client.query_metadata({})
		self.assertEqual(raised.exception.retry_after, 3600)
		self.request.assert_called_once()

	def test_a_refused_request_carries_ksefs_reason(self):
		self.request.return_value = answer(
			400,
			{
				"exception": {
					"exceptionDetailList": [
						{
							"exceptionCode": 21405,
							"exceptionDescription": "Błąd walidacji",
							"details": ["dateRange"],
						}
					]
				}
			},
		)
		with self.assertRaisesRegex(KSeFError, "21405: Błąd walidacji dateRange"):
			self.client.query_metadata({})
		self.request.assert_called_once()

	def test_tests_never_reach_ksef(self):
		client = KSeFClient("TEST", BUYER_NIP, TOKEN)
		with self.assertRaisesRegex(KSeFError, "Tests must not call KSeF"):
			client.request("POST", "auth/challenge")


class TestDescribeError(IntegrationTestCase):
	def test_each_of_ksefs_error_formats(self):
		self.assertEqual(
			describe_error(
				answer(429, {"status": {"code": 429, "description": "Too Many", "details": ["wait 30 s"]}})
			),
			("Too Many wait 30 s", ()),
		)
		self.assertEqual(describe_error(answer(400, {"title": "Bad", "detail": "no"})), ("Bad no", ()))
		self.assertEqual(
			describe_error(answer(502, text="<html>gateway</html>")), ("<html>gateway</html>", ())
		)
