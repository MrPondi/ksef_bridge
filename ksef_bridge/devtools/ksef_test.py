"""Dev-only tool to exercise KSeF 2.0's TEST environment, without Frappe.

KSeF's TEST environment is shared with other integrators: everything here uses random NIPs and made-up
names, never real company data. The tool talks to TEST only and refuses any other host.

	make-token      make a KSeF token for a (random) NIP, authenticating by XAdES with a self-signed seal
	send-invoices   send FA(3) invoices from one NIP to another in an online session
	token-status    authenticate with a KSeF token, show the token and the invoices the NIP received

Run it in the bench container, from the bench root:

	env/bin/python apps/ksef_bridge/ksef_bridge/devtools/ksef_test.py make-token --save /tmp/buyer.json

It needs requests, lxml and cryptography only. Importing it has no side effects.
"""

import argparse
import base64
import datetime
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.parse
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.x509.oid import NameOID
from lxml import etree

TEST_HOST = "api-test.ksef.mf.gov.pl"
BASE_URL = f"https://{TEST_HOST}/v2"
TIMEOUT = (10, 60)  # connect, read
USER_AGENT = "ksef-bridge-devtools/1.0"
REPO_ROOT = Path(__file__).resolve().parents[2]

AUTH_NS = "http://ksef.mf.gov.pl/auth/token/2.0"
DS_NS = "http://www.w3.org/2000/09/xmldsig#"
XADES_NS = "http://uri.etsi.org/01903/v1.3.2#"
EXC_C14N = "http://www.w3.org/2001/10/xml-exc-c14n#"
ENVELOPED = "http://www.w3.org/2000/09/xmldsig#enveloped-signature"
RSA_SHA256 = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
SHA256 = "http://www.w3.org/2001/04/xmlenc#sha256"
SIGNED_PROPERTIES_TYPE = "http://uri.etsi.org/01903#SignedProperties"

FA_NS = "http://crd.gov.pl/wzor/2025/06/25/13775/"
FA_XSD = "schemat_FA(3)_v1-0E.xsd"
FA_XSD_BASE = ("StrukturyDanych_v10-0E.xsd", "ElementarneTypyDanych_v10-0E.xsd", "KodyKrajow_v10-0E.xsd")
FA_XSD_URL = "https://raw.githubusercontent.com/CIRFMF/ksef-docs/main/faktury/schemy/FA/"
FORM_CODE = {"systemCode": "FA (3)", "schemaVersion": "1-0E", "value": "FA"}

NIP_WEIGHTS = (6, 5, 7, 2, 3, 4, 5, 6, 7)
_random = secrets.SystemRandom()


def log(*args):
	print(*args, file=sys.stderr, flush=True)


# --- NIP and other identifiers ------------------------------------------------------------------------


def nip_is_valid(nip: str) -> bool:
	"""Ten digits with the NIP checksum, as KSeF's TNIP pattern also wants (no leading 0, not x00...)."""
	if len(nip) != 10 or not nip.isdigit() or nip[0] == "0" or nip[1:3] == "00":
		return False
	check = sum(int(d) * w for d, w in zip(nip, NIP_WEIGHTS, strict=False)) % 11
	return check != 10 and check == int(nip[9])


def random_nip() -> str:
	while True:
		digits = [_random.randint(1, 9)] + [_random.randint(0, 9) for _ in range(8)]
		if digits[1] == 0 and digits[2] == 0:
			continue
		check = sum(d * w for d, w in zip(digits, NIP_WEIGHTS, strict=False)) % 11
		if check != 10:
			return "".join(map(str, digits)) + str(check)


def checked_nip(nip: str) -> str:
	if not nip_is_valid(nip):
		raise SystemExit(f"Not a valid NIP: {nip!r}")
	return nip


def random_nrb() -> str:
	"""A Polish account number (NRB, 26 digits) with valid IBAN check digits."""
	bban = "".join(str(_random.randint(0, 9)) for _ in range(24))
	check = 98 - int(bban + "252100") % 97  # "PL00" moved to the end, P=25, L=21
	return f"{check:02d}{bban}"


def random_gtin13() -> str:
	body = "590" + "".join(str(_random.randint(0, 9)) for _ in range(9))
	total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(body))
	return body + str((10 - total % 10) % 10)


# --- HTTP ---------------------------------------------------------------------------------------------


class KsefError(Exception):
	"""A KSeF call that failed, with KSeF's error body."""

	def __init__(self, method, path, status, body):
		self.method, self.path, self.status, self.body = method, path, status, body
		super().__init__(f"{method} {path} -> HTTP {status}: {describe_error(body)}")


def describe_error(body) -> str:
	"""Both of KSeF's error formats: ExceptionResponse (default, deprecated) and Problem Details."""
	if not isinstance(body, dict):
		return str(body)[:2000]
	parts = []
	exception = body.get("exception")
	if isinstance(exception, dict):
		for d in exception.get("exceptionDetailList") or []:
			details = "; ".join(d.get("details") or [])
			parts.append(
				f"[{d.get('exceptionCode')}] {d.get('exceptionDescription')}"
				+ (f" ({details})" if details else "")
			)
		if exception.get("referenceNumber"):
			parts.append(f"referenceNumber {exception['referenceNumber']}")
	if "title" in body or "errors" in body:
		parts.append(f"{body.get('title')}: {body.get('detail')}")
		for e in body.get("errors") or []:
			details = "; ".join(e.get("details") or [])
			parts.append(f"[{e.get('code')}] {e.get('description')}" + (f" ({details})" if details else ""))
		if body.get("traceId"):
			parts.append(f"traceId {body['traceId']}")
	if isinstance(body.get("status"), dict):  # 429 TooManyRequestsResponse
		s = body["status"]
		parts.append(f"[{s.get('code')}] {s.get('description')} {'; '.join(s.get('details') or [])}")
	return " | ".join(parts) or json.dumps(body, ensure_ascii=False)[:2000]


class KsefClient:
	"""A minimal client for KSeF's TEST environment."""

	def __init__(self):
		frappe = sys.modules.get("frappe")
		if frappe is not None and getattr(frappe, "in_test", False):
			raise RuntimeError("ksef_test refuses to reach KSeF under frappe.in_test")
		self.http = requests.Session()
		self.http.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
		self.access_token = None
		self._public_keys = None

	def request(
		self,
		method,
		path,
		*,
		json_body=None,
		data=None,
		content_type=None,
		params=None,
		token=None,
		headers=None,
		accept=None,
		idempotent=True,
		raw=False,
	):
		url = BASE_URL + path
		if urllib.parse.urlsplit(url).hostname != TEST_HOST:
			raise RuntimeError(f"Refusing a host other than {TEST_HOST}: {url}")
		h = dict(headers or {})
		bearer = token or self.access_token
		if bearer:
			h["Authorization"] = f"Bearer {bearer}"
		if content_type:
			h["Content-Type"] = content_type
		if accept:
			h["Accept"] = accept
		attempt = 0
		while True:
			attempt += 1
			try:
				response = self.http.request(
					method, url, json=json_body, data=data, params=params, headers=h, timeout=TIMEOUT
				)
			except (requests.ConnectionError, requests.Timeout) as e:
				if not idempotent or attempt >= 5:
					raise
				wait = min(2**attempt, 30)
				log(f"  {method} {path}: {type(e).__name__}, retrying in {wait}s")
				time.sleep(wait)
				continue
			if response.status_code == 429 and attempt < 10:
				wait = retry_after(response)
				log(f"  {method} {path}: 429, retrying after {wait}s")
				time.sleep(wait)
				continue
			if response.status_code >= 500 and idempotent and attempt < 5:
				wait = min(2**attempt, 30)
				log(f"  {method} {path}: HTTP {response.status_code}, retrying in {wait}s")
				time.sleep(wait)
				continue
			if response.status_code >= 400:
				try:
					body = response.json()
				except ValueError:
					body = response.text
				raise KsefError(method, path, response.status_code, body)
			if warning := response.headers.get("X-System-Warning"):
				log(f"  KSeF warning on {method} {path}: {warning}")
			if raw:
				return response
			if not response.content:
				return None
			return response.json()

	# Public keys

	def public_key(self, usage):
		"""The Ministry's public key for usage KsefTokenEncryption or SymmetricKeyEncryption."""
		if self._public_keys is None:
			self._public_keys = self.request("GET", "/security/public-key-certificates")
		now = datetime.datetime.now(datetime.UTC)
		candidates = [
			k
			for k in self._public_keys
			if usage in k.get("usage", []) and parse_dt(k["validFrom"]) <= now < parse_dt(k["validTo"])
		]
		if not candidates:
			raise RuntimeError(f"KSeF lists no valid public key for {usage}")
		key = max(candidates, key=lambda k: parse_dt(k["validFrom"]))
		cert = x509.load_der_x509_certificate(base64.b64decode(key["certificate"]))
		return cert.public_key(), key.get("publicKeyId")

	# Authentication

	def challenge(self):
		return self.request("POST", "/auth/challenge", idempotent=True)

	def authenticate_xades(self, nip, cert, key):
		challenge = self.challenge()
		log(f"  challenge {challenge['challenge']}")
		signed = sign_xades(auth_token_request(challenge["challenge"], nip), cert, key)
		init = self.request(
			"POST",
			"/auth/xades-signature",
			data=signed,
			content_type="application/xml; charset=utf-8",
			params={"verifyCertificateChain": "false"},
		)
		return self._finish_auth(init)

	def authenticate_ksef_token(self, nip, ksef_token):
		challenge = self.challenge()
		public_key, key_id = self.public_key("KsefTokenEncryption")
		plain = f"{ksef_token}|{challenge['timestampMs']}".encode()
		encrypted = public_key.encrypt(plain, oaep())
		body = {
			"challenge": challenge["challenge"],
			"contextIdentifier": {"type": "Nip", "value": nip},
			"encryptedToken": base64.b64encode(encrypted).decode(),
		}
		if key_id:
			body["publicKeyId"] = key_id
		init = self.request("POST", "/auth/ksef-token", json_body=body)
		return self._finish_auth(init)

	def _finish_auth(self, init):
		reference, auth_token = init["referenceNumber"], init["authenticationToken"]["token"]
		log(f"  authentication {reference}")
		status = poll(
			lambda: self.auth_status(reference, auth_token),
			lambda s: s["status"]["code"] != 100,
			what="authentication",
		)
		if status["status"]["code"] != 200:
			raise RuntimeError(f"Authentication failed: {json.dumps(status['status'], ensure_ascii=False)}")
		tokens = self.request("POST", "/auth/token/redeem", token=auth_token, idempotent=False)
		self.access_token = tokens["accessToken"]["token"]
		log(f"  access token valid until {tokens['accessToken']['validUntil']}")
		return tokens

	def auth_status(self, reference, auth_token):
		return self.request("GET", f"/auth/rev2/{reference}", token=auth_token)

	# KSeF tokens

	def create_token(self, permissions, description, valid_to):
		body = {"permissions": permissions, "description": description, "validTo": iso_z(valid_to)}
		return self.request("POST", "/tokens/rev2", json_body=body, idempotent=False)

	def token_status(self, reference):
		return self.request("GET", f"/tokens/rev2/{reference}")

	# Online sessions

	def open_session(self, encrypted_key, iv, key_id=None):
		encryption = {
			"encryptedSymmetricKey": base64.b64encode(encrypted_key).decode(),
			"initializationVector": base64.b64encode(iv).decode(),
		}
		if key_id:
			encryption["publicKeyId"] = key_id
		body = {"formCode": FORM_CODE, "encryption": encryption}
		return self.request("POST", "/sessions/online", json_body=body, idempotent=False)

	def send_invoice(self, session, xml: bytes, key, iv):
		encrypted = aes_encrypt(xml, key, iv)
		body = {
			"invoiceHash": b64_sha256(xml),
			"invoiceSize": len(xml),
			"encryptedInvoiceHash": b64_sha256(encrypted),
			"encryptedInvoiceSize": len(encrypted),
			"encryptedInvoiceContent": base64.b64encode(encrypted).decode(),
		}
		return self.request("POST", f"/sessions/online/{session}/invoices", json_body=body, idempotent=False)

	def close_session(self, session):
		return self.request("POST", f"/sessions/online/{session}/close", idempotent=False)

	def session_status(self, session):
		return self.request("GET", f"/sessions/{session}")

	def session_invoices(self, session):
		invoices, continuation = [], None
		while True:
			headers = {"x-continuation-token": continuation} if continuation else None
			page = self.request(
				"GET", f"/sessions/{session}/invoices", params={"pageSize": 100}, headers=headers
			)
			invoices += page.get("invoices") or []
			continuation = page.get("continuationToken")
			if not continuation:
				return invoices

	# Invoices

	def query_metadata(self, filters, page_size=100):
		invoices, offset = [], 0
		while True:
			page = self.request(
				"POST",
				"/invoices/query/metadata",
				json_body=filters,
				params={"pageOffset": offset, "pageSize": page_size, "sortOrder": "Asc"},
			)
			invoices += page.get("invoices") or []
			if not page.get("hasMore"):
				return page | {"invoices": invoices}
			if page.get("isTruncated"):
				raise RuntimeError("Query truncated: narrow the date range")
			offset += 1

	def invoice_xml(self, ksef_number):
		return self.request("GET", f"/invoices/ksef/{ksef_number}", accept="application/xml", raw=True)


def retry_after(response) -> int:
	try:
		return max(1, min(int(response.headers.get("Retry-After", "5")), 300))
	except ValueError:
		return 5


def poll(fetch, done, *, what, timeout=180, interval=1.0):
	deadline = time.monotonic() + timeout
	while True:
		result = fetch()
		if done(result):
			return result
		if time.monotonic() > deadline:
			raise TimeoutError(f"Gave up waiting for {what} after {timeout}s: {result}")
		time.sleep(interval)
		interval = min(interval * 1.5, 5)


def parse_dt(value: str) -> datetime.datetime:
	return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


def iso_z(dt: datetime.datetime) -> str:
	return dt.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# --- Crypto -------------------------------------------------------------------------------------------


def oaep():
	return asym_padding.OAEP(mgf=asym_padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def aes_encrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
	padder = padding.PKCS7(128).padder()
	encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
	return encryptor.update(padder.update(data) + padder.finalize()) + encryptor.finalize()


def b64_sha256(data: bytes) -> str:
	return base64.b64encode(hashlib.sha256(data).digest()).decode()


def make_seal_certificate(nip: str, name: str):
	"""A self-signed equivalent of a company seal: organizationIdentifier VATPL-<NIP>, accepted on TEST only."""
	key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
	subject = x509.Name(
		[
			x509.NameAttribute(NameOID.COUNTRY_NAME, "PL"),
			x509.NameAttribute(NameOID.ORGANIZATION_NAME, name),
			x509.NameAttribute(x509.ObjectIdentifier("2.5.4.97"), f"VATPL-{nip}"),
			x509.NameAttribute(NameOID.COMMON_NAME, name),
		]
	)
	now = datetime.datetime.now(datetime.UTC)
	cert = (
		x509.CertificateBuilder()
		.subject_name(subject)
		.issuer_name(subject)
		.public_key(key.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(now - datetime.timedelta(minutes=61))
		.not_valid_after(now + datetime.timedelta(days=730))
		.add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
		.add_extension(
			x509.KeyUsage(
				digital_signature=True,
				content_commitment=True,
				key_encipherment=False,
				data_encipherment=False,
				key_agreement=False,
				key_cert_sign=False,
				crl_sign=False,
				encipher_only=False,
				decipher_only=False,
			),
			critical=True,
		)
		.sign(key, hashes.SHA256())
	)
	return cert, key


def cert_to_pem(cert) -> str:
	return cert.public_bytes(serialization.Encoding.PEM).decode()


def key_to_pem(key) -> str:
	return key.private_bytes(
		serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
	).decode()


# --- XAdES --------------------------------------------------------------------------------------------


def auth_token_request(challenge: str, nip: str) -> etree._Element:
	root = etree.Element(etree.QName(AUTH_NS, "AuthTokenRequest"), nsmap={None: AUTH_NS})
	etree.SubElement(root, etree.QName(AUTH_NS, "Challenge")).text = challenge
	context = etree.SubElement(root, etree.QName(AUTH_NS, "ContextIdentifier"))
	etree.SubElement(context, etree.QName(AUTH_NS, "Nip")).text = nip
	etree.SubElement(root, etree.QName(AUTH_NS, "SubjectIdentifierType")).text = "certificateSubject"
	return root


def c14n(element) -> bytes:
	return etree.tostring(element, method="c14n", exclusive=True, with_comments=False)


def _ds(parent, tag, text=None, **attrs):
	el = etree.SubElement(parent, etree.QName(DS_NS, tag), attrs)
	if text is not None:
		el.text = text
	return el


def _xades(parent, tag, text=None, **attrs):
	el = etree.SubElement(parent, etree.QName(XADES_NS, tag), attrs)
	if text is not None:
		el.text = text
	return el


def sign_xades(root: etree._Element, cert, key) -> bytes:
	"""Sign the document with an enveloped XAdES-BES signature (RSA-SHA256, exclusive C14N).

	The same shape as the Ministry's C# client (SignatureService.cs): two references, the document (enveloped
	signature + exc-c14n) and the SignedProperties (exc-c14n), and the signing certificate by SHA-256 digest.
	"""
	document_digest = b64_sha256(c14n(root))  # the enveloped transform removes the Signature added below

	signature = etree.SubElement(
		root, etree.QName(DS_NS, "Signature"), {"Id": "Signature"}, nsmap={"ds": DS_NS}
	)
	signed_info = _ds(signature, "SignedInfo")
	_ds(signed_info, "CanonicalizationMethod", Algorithm=EXC_C14N)
	_ds(signed_info, "SignatureMethod", Algorithm=RSA_SHA256)

	ref = _ds(signed_info, "Reference", URI="")
	transforms = _ds(ref, "Transforms")
	_ds(transforms, "Transform", Algorithm=ENVELOPED)
	_ds(transforms, "Transform", Algorithm=EXC_C14N)
	_ds(ref, "DigestMethod", Algorithm=SHA256)
	_ds(ref, "DigestValue", document_digest)

	props_ref = _ds(signed_info, "Reference", Type=SIGNED_PROPERTIES_TYPE, URI="#SignedProperties")
	_ds(_ds(props_ref, "Transforms"), "Transform", Algorithm=EXC_C14N)
	_ds(props_ref, "DigestMethod", Algorithm=SHA256)
	props_digest = _ds(props_ref, "DigestValue")

	signature_value = _ds(signature, "SignatureValue")
	x509_data = _ds(_ds(signature, "KeyInfo"), "X509Data")
	der = cert.public_bytes(serialization.Encoding.DER)
	_ds(x509_data, "X509Certificate", base64.b64encode(der).decode())

	obj = _ds(signature, "Object")
	qualifying = etree.SubElement(
		obj,
		etree.QName(XADES_NS, "QualifyingProperties"),
		{"Target": "#Signature"},
		nsmap={"xades": XADES_NS},
	)
	signed_props = _xades(qualifying, "SignedProperties", Id="SignedProperties")
	sig_props = _xades(signed_props, "SignedSignatureProperties")
	signing_time = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=1)
	_xades(sig_props, "SigningTime", signing_time.strftime("%Y-%m-%dT%H:%M:%SZ"))
	cert_el = _xades(_xades(sig_props, "SigningCertificate"), "Cert")
	cert_digest = _xades(cert_el, "CertDigest")
	_ds(cert_digest, "DigestMethod", Algorithm=SHA256)
	_ds(cert_digest, "DigestValue", b64_sha256(der))
	issuer_serial = _xades(cert_el, "IssuerSerial")
	_ds(issuer_serial, "X509IssuerName", cert.issuer.rfc4514_string())
	_ds(issuer_serial, "X509SerialNumber", str(cert.serial_number))

	props_digest.text = b64_sha256(c14n(signed_props))
	signed = key.sign(c14n(signed_info), asym_padding.PKCS1v15(), hashes.SHA256())
	signature_value.text = base64.b64encode(signed).decode()
	return etree.tostring(root, xml_declaration=True, encoding="UTF-8")


# --- FA(3) invoices -----------------------------------------------------------------------------------

TWO = Decimal("0.01")
RATES = {"23": ("1", Decimal("0.23")), "8": ("2", Decimal("0.08")), "5": ("3", Decimal("0.05"))}

CATALOGUE = [
	# Indeks, name, unit, net unit price, rate
	("DON-30-ANT", "Donica ceramiczna 30 cm, antracyt", "szt.", "45.90", "23"),
	("ZIE-UNI-20L", "Ziemia uniwersalna 20 l", "szt.", "18.50", "8"),
	("NAW-HORT-1KG", "Nawóz do hortensji 1 kg", "op.", "27.00", "8"),
	("SEK-PRO-200", "Sekator ogrodowy 200 mm", "szt.", "64.00", "23"),
	("WAZ-ROS-12", "Wąż ogrodowy 1/2 cala", "mb", "3.20", "23"),
	("NAS-TRAW-5KG", "Nasiona trawy sportowej 5 kg", "kg", "12.40", "8"),
]


def money(value: Decimal) -> str:
	return str(value.quantize(TWO, rounding=ROUND_HALF_UP))


def _el(parent, tag, text=None):
	el = etree.SubElement(parent, etree.QName(FA_NS, tag))
	if text is not None:
		el.text = str(text)
	return el


def party_name(nip: str, role: str) -> str:
	return f"Testowa {role} {nip} sp. z o.o."


def build_invoice(
	seller_nip,
	buyer_nip,
	number,
	lines,
	*,
	issue_date,
	descriptions=(),
	order_number=None,
	split_payment=False,
	correction=None,
) -> bytes:
	"""An FA(3) invoice. lines: dicts with indeks, name, unit, qty, price, rate, and optionally gtin, before.

	correction: dict with number, date, ksef_number and reason, making a KOR. Its lines are the state
	before (before=True) and after, and its totals are the difference.
	"""
	root = etree.Element(etree.QName(FA_NS, "Faktura"), nsmap={None: FA_NS})
	header = _el(root, "Naglowek")
	code = _el(header, "KodFormularza", "FA")
	code.set("kodSystemowy", "FA (3)")
	code.set("wersjaSchemy", "1-0E")
	_el(header, "WariantFormularza", 3)
	_el(header, "DataWytworzeniaFa", datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
	_el(header, "SystemInfo", "ksef_bridge devtools")

	seller = _el(root, "Podmiot1")
	ids = _el(seller, "DaneIdentyfikacyjne")
	_el(ids, "NIP", seller_nip)
	_el(ids, "Nazwa", party_name(seller_nip, "Hurtownia"))
	address = _el(seller, "Adres")
	_el(address, "KodKraju", "PL")
	_el(address, "AdresL1", "ul. Testowa 1")
	_el(address, "AdresL2", "00-001 Warszawa")
	contact = _el(seller, "DaneKontaktowe")
	_el(contact, "Email", f"faktury-{seller_nip}@example.com")

	buyer = _el(root, "Podmiot2")
	ids = _el(buyer, "DaneIdentyfikacyjne")
	_el(ids, "NIP", buyer_nip)
	_el(ids, "Nazwa", party_name(buyer_nip, "Firma"))
	address = _el(buyer, "Adres")
	_el(address, "KodKraju", "PL")
	_el(address, "AdresL1", "ul. Przykładowa 2")
	_el(address, "AdresL2", "00-002 Kraków")
	_el(buyer, "NrKlienta", f"K-{buyer_nip[-5:]}")
	_el(buyer, "JST", 2)
	_el(buyer, "GV", 2)

	fa = _el(root, "Fa")
	_el(fa, "KodWaluty", "PLN")
	_el(fa, "P_1", issue_date.isoformat())
	_el(fa, "P_1M", "Warszawa")
	_el(fa, "P_2", number)
	_el(fa, "P_6", issue_date.isoformat())

	net = {r: Decimal(0) for r in RATES}
	for line in lines:
		sign = -1 if line.get("before") else 1
		line["net"] = (Decimal(line["qty"]) * Decimal(line["price"])).quantize(TWO, rounding=ROUND_HALF_UP)
		net[line["rate"]] += sign * line["net"]
	total = Decimal(0)
	for rate, (field, factor) in RATES.items():
		if any(line["rate"] == rate for line in lines):
			vat = (net[rate] * factor).quantize(TWO, rounding=ROUND_HALF_UP)
			_el(fa, f"P_13_{field}", money(net[rate]))
			_el(fa, f"P_14_{field}", money(vat))
			total += net[rate] + vat
	_el(fa, "P_15", money(total))

	notes = _el(fa, "Adnotacje")
	_el(notes, "P_16", 2)
	_el(notes, "P_17", 2)
	_el(notes, "P_18", 2)
	_el(notes, "P_18A", 1 if split_payment else 2)
	_el(_el(notes, "Zwolnienie"), "P_19N", 1)
	_el(_el(notes, "NoweSrodkiTransportu"), "P_22N", 1)
	_el(notes, "P_23", 2)
	_el(_el(notes, "PMarzy"), "P_PMarzyN", 1)

	_el(fa, "RodzajFaktury", "KOR" if correction else "VAT")
	if correction:
		_el(fa, "PrzyczynaKorekty", correction["reason"])
		_el(fa, "TypKorekty", 1)
		corrected = _el(fa, "DaneFaKorygowanej")
		_el(corrected, "DataWystFaKorygowanej", correction["date"].isoformat())
		_el(corrected, "NrFaKorygowanej", correction["number"])
		_el(corrected, "NrKSeF", 1)
		_el(corrected, "NrKSeFFaKorygowanej", correction["ksef_number"])

	for key, value, line_no in descriptions:
		desc = _el(fa, "DodatkowyOpis")
		if line_no:
			_el(desc, "NrWiersza", line_no)
		_el(desc, "Klucz", key)
		_el(desc, "Wartosc", value)

	for i, line in enumerate(lines, 1):
		row = _el(fa, "FaWiersz")
		_el(row, "NrWierszaFa", i)
		_el(row, "P_7", line["name"])
		_el(row, "Indeks", line["indeks"])
		if line.get("gtin"):
			_el(row, "GTIN", line["gtin"])
		_el(row, "P_8A", line["unit"])
		_el(row, "P_8B", line["qty"])
		_el(row, "P_9A", line["price"])
		_el(row, "P_11", money(line["net"]))
		_el(row, "P_12", line["rate"])
		if line.get("before"):
			_el(row, "StanPrzed", 1)

	if not correction:
		payment = _el(fa, "Platnosc")
		_el(_el(payment, "TerminPlatnosci"), "Termin", (issue_date + datetime.timedelta(days=14)).isoformat())
		_el(payment, "FormaPlatnosci", 6)
		account = _el(payment, "RachunekBankowy")
		_el(account, "NrRB", random_nrb())
		_el(account, "NazwaBanku", "Bank Testowy S.A.")
	if order_number:
		orders = _el(_el(fa, "WarunkiTransakcji"), "Zamowienia")
		_el(orders, "DataZamowienia", (issue_date - datetime.timedelta(days=3)).isoformat())
		_el(orders, "NrZamowienia", order_number)

	return etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=True)


def catalogue_line(i, qty, *, gtin=False):
	indeks, name, unit, price, rate = CATALOGUE[i]
	line = {"indeks": indeks, "name": name, "unit": unit, "qty": qty, "price": price, "rate": rate}
	if gtin:
		line["gtin"] = random_gtin13()
	return line


def sample_invoices(seller_nip, buyer_nip, count, batch, issue_date):
	"""count VAT invoices of 2-3 lines at 23% and 8%, varied: GTIN on one line, DodatkowyOpis, P_18A."""
	# (catalogue index, quantity): every invoice has lines at both 23% and 8%
	variants = [
		[(0, "2"), (1, "5"), (3, "1")],
		[(4, "25"), (5, "2.5")],
		[(2, "3"), (3, "2"), (1, "10")],
	]
	invoices = []
	for n in range(count):
		picks = variants[n % len(variants)]
		lines = [catalogue_line(i, qty, gtin=(k == 0)) for k, (i, qty) in enumerate(picks)]
		number = f"FV/{batch}/{n + 1}"
		order = f"ZAM/{issue_date:%Y}/{batch}-{n + 1}"
		descriptions = [
			("Numer zamówienia klienta", order, None),
			("Magazyn wydania", "MAG-01", None),
			("Partia", f"P{batch}{n + 1}", 1),
		]
		xml = build_invoice(
			seller_nip,
			buyer_nip,
			number,
			lines,
			issue_date=issue_date,
			descriptions=descriptions,
			order_number=order,
			split_payment=(n == 1),
		)
		invoices.append({"number": number, "lines": lines, "xml": xml})
	return invoices


def correction_invoice(seller_nip, buyer_nip, original, ksef_number, batch, issue_date):
	"""A KOR of the original's first line: one unit returned."""
	first = dict(original["lines"][0])
	before = {k: first[k] for k in ("indeks", "name", "unit", "qty", "price", "rate", "gtin") if k in first}
	after = dict(before)
	after["qty"] = str(Decimal(before["qty"]) - 1)
	before["before"] = True
	number = f"KOR/{batch}/1"
	xml = build_invoice(
		seller_nip,
		buyer_nip,
		number,
		[before, after],
		issue_date=issue_date,
		descriptions=[("Zwrot", "RMA-" + batch, None)],
		correction={
			"number": original["number"],
			"date": issue_date,
			"ksef_number": ksef_number,
			"reason": "Zwrot 1 szt. towaru",
		},
	)
	return {"number": number, "xml": xml}


def fa3_schema(xsd_dir: Path | None) -> etree.XMLSchema:
	"""FA(3)'s XSD, with its import of crd.gov.pl's base types pointed at the local bazowe/ copies."""
	if xsd_dir is None:
		xsd_dir = Path(os.environ.get("KSEF_FA_XSD_DIR") or Path.home() / ".cache" / "ksef_test" / "FA")
		download_fa3_xsd(xsd_dir)
	tree = etree.parse(str(xsd_dir / FA_XSD))
	xs = {"xsd": "http://www.w3.org/2001/XMLSchema"}
	for imp in tree.getroot().xpath("xsd:import", namespaces=xs):
		name = imp.get("schemaLocation", "").rsplit("/", 1)[-1]
		if (xsd_dir / "bazowe" / name).exists():
			imp.set("schemaLocation", (xsd_dir / "bazowe" / name).resolve().as_uri())
	return etree.XMLSchema(tree)


def download_fa3_xsd(xsd_dir: Path):
	files = [FA_XSD] + [f"bazowe/{name}" for name in FA_XSD_BASE]
	for name in files:
		target = xsd_dir / name
		if target.exists():
			continue
		log(f"  downloading {name} from the Ministry's ksef-docs")
		response = requests.get(FA_XSD_URL + urllib.parse.quote(name), timeout=TIMEOUT)
		response.raise_for_status()
		target.parent.mkdir(parents=True, exist_ok=True)
		target.write_bytes(response.content)


def validate(schema: etree.XMLSchema, xml: bytes, label: str):
	doc = etree.fromstring(xml)
	if not schema.validate(doc):
		errors = "\n".join(f"  line {e.line}: {e.message}" for e in schema.error_log)
		raise SystemExit(f"{label} is not valid against FA(3):\n{errors}")


# --- Commands -----------------------------------------------------------------------------------------


def outside_repo(path: str) -> Path:
	p = Path(path).expanduser().resolve()
	if p == REPO_ROOT or REPO_ROOT in p.parents:
		raise SystemExit(f"Refusing to write secrets or KSeF data inside the app repo: {p}")
	return p


def load_identity(path: str):
	data = json.loads(Path(path).expanduser().read_text())
	cert = x509.load_pem_x509_certificate(data["certificate_pem"].encode())
	key = serialization.load_pem_private_key(data["private_key_pem"].encode(), password=None)
	return data, cert, key


def cmd_make_token(args):
	nip = checked_nip(args.nip) if args.nip else random_nip()
	if not 1 <= args.days <= 365:
		raise SystemExit("--days must be between 1 and 365")
	save = outside_repo(args.save) if args.save else None
	name = party_name(nip, "Firma")
	log(f"NIP {nip}: self-signed seal, XAdES authentication")
	cert, key = make_seal_certificate(nip, name)
	client = KsefClient()
	client.authenticate_xades(nip, cert, key)

	now = datetime.datetime.now(datetime.UTC)
	valid_to = now + datetime.timedelta(days=args.days) - datetime.timedelta(minutes=10)
	created = client.create_token(
		["InvoiceRead", "InvoiceWrite"], f"ksef_bridge devtools {iso_z(now)}", valid_to
	)
	reference, token = created["referenceNumber"], created["token"]
	log(f"  token {reference} created, waiting for Active")
	status = poll(
		lambda: client.token_status(reference),
		lambda s: s["status"]["code"] not in ("Pending", "NotYetActive"),
		what="the token",
	)
	if status["status"]["code"] != "Active":
		raise RuntimeError(f"Token is not Active: {json.dumps(status, ensure_ascii=False)}")

	print(f"NIP: {nip}")
	print(f"TOKEN_REFERENCE: {reference}")
	print(f"TOKEN_VALID_TO: {status.get('validTo')}")
	print(f"TOKEN: {token}")
	if save:
		identity = {
			"environment": "TEST",
			"nip": nip,
			"name": name,
			"token": token,
			"token_reference": reference,
			"token_valid_to": status.get("validTo"),
			"certificate_pem": cert_to_pem(cert),
			"private_key_pem": key_to_pem(key),
		}
		save.parent.mkdir(parents=True, exist_ok=True)
		fd = os.open(save, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
		with os.fdopen(fd, "w") as f:
			json.dump(identity, f, indent=1)
		log(f"  saved to {save}")


def cmd_send_invoices(args):
	seller_nip, buyer_nip = checked_nip(args.seller_nip), checked_nip(args.buyer_nip)
	if seller_nip == buyer_nip:
		raise SystemExit("Seller and buyer must differ")
	if args.auth_file:
		identity, cert, key = load_identity(args.auth_file)
		if identity["nip"] != seller_nip:
			raise SystemExit(f"{args.auth_file} is for NIP {identity['nip']}, not the seller {seller_nip}")
	else:
		cert, key = make_seal_certificate(seller_nip, party_name(seller_nip, "Hurtownia"))
	xml_dir = outside_repo(args.xml_dir) if args.xml_dir else None
	schema = fa3_schema(Path(args.xsd_dir) if args.xsd_dir else None)

	batch = secrets.token_hex(3).upper()
	today = datetime.datetime.now(datetime.UTC).date()
	invoices = sample_invoices(seller_nip, buyer_nip, args.count, batch, today)
	for inv in invoices:
		validate(schema, inv["xml"], inv["number"])
	log(f"{len(invoices)} invoice(s) valid against FA(3), batch {batch}")

	client = KsefClient()
	log(f"Seller {seller_nip}: XAdES authentication")
	client.authenticate_xades(seller_nip, cert, key)
	public_key, key_id = client.public_key("SymmetricKeyEncryption")
	aes_key, iv = os.urandom(32), os.urandom(16)
	session = client.open_session(public_key.encrypt(aes_key, oaep()), iv, key_id)["referenceNumber"]
	log(f"  online session {session}")

	def send(inv):
		if xml_dir:
			xml_dir.mkdir(parents=True, exist_ok=True)
			(xml_dir / (inv["number"].replace("/", "_") + ".xml")).write_bytes(inv["xml"])
		inv["reference"] = client.send_invoice(session, inv["xml"], aes_key, iv)["referenceNumber"]
		log(f"  sent {inv['number']}: {inv['reference']}")

	def wait_for(sent):
		refs = {inv["reference"] for inv in sent}
		rows = poll(
			lambda: [i for i in client.session_invoices(session) if i["referenceNumber"] in refs],
			lambda rows: len(rows) == len(refs) and all(r["status"]["code"] not in (100, 150) for r in rows),
			what="the invoices",
			timeout=300,
		)
		by_ref = {r["referenceNumber"]: r for r in rows}
		for inv in sent:
			inv["result"] = by_ref[inv["reference"]]

	try:
		for inv in invoices:
			send(inv)
		wait_for(invoices)
		if args.with_correction:
			first = invoices[0]
			if not first["result"].get("ksefNumber"):
				log("  no correction: the first invoice has no KSeF number")
			else:
				kor = correction_invoice(
					seller_nip, buyer_nip, first, first["result"]["ksefNumber"], batch, today
				)
				validate(schema, kor["xml"], kor["number"])
				send(kor)
				wait_for([kor])
				invoices.append(kor)
	finally:
		client.close_session(session)
		log(f"  session {session} closed")
	status = poll(
		lambda: client.session_status(session),
		lambda s: s["status"]["code"] not in (100, 150, 170),
		what="the session's UPO",
		timeout=300,
	)
	log(f"  session status {status['status']['code']} {status['status']['description']}")

	failed = 0
	for inv in invoices:
		r = inv["result"]
		if r.get("ksefNumber"):
			print(f"{inv['number']}\t{r['ksefNumber']}")
		else:
			failed += 1
			print(f"{inv['number']}\tERROR {json.dumps(r['status'], ensure_ascii=False)}")
	return 1 if failed else 0


def cmd_token_status(args):
	nip = checked_nip(args.nip)
	out_dir = outside_repo(args.out_dir) if args.out_dir else None
	client = KsefClient()
	log(f"NIP {nip}: KSeF token authentication")
	client.authenticate_ksef_token(nip, args.token)
	reference = args.token.split("|", 1)[0]
	print(json.dumps({"token": client.token_status(reference)}, ensure_ascii=False, indent=1))

	now = datetime.datetime.now(datetime.UTC)
	filters = {
		"subjectType": args.subject_type,
		"dateRange": {
			"dateType": "PermanentStorage",
			"from": iso_z(now - datetime.timedelta(days=args.days)),
			"to": iso_z(now),
		},
	}
	result = client.query_metadata(filters)
	print(json.dumps({"query": filters, "result": result}, ensure_ascii=False, indent=1))
	log(f"  {len(result['invoices'])} invoice(s) as {args.subject_type} in the last {args.days} day(s)")
	if out_dir:
		out_dir.mkdir(parents=True, exist_ok=True)
		(out_dir / "metadata.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))
		for inv in result["invoices"]:
			response = client.invoice_xml(inv["ksefNumber"])
			(out_dir / f"{inv['ksefNumber']}.xml").write_bytes(response.content)
			meta = {k: v for k, v in response.headers.items() if k.lower().startswith("x-ms-meta")}
			(out_dir / f"{inv['ksefNumber']}.headers.json").write_text(json.dumps(meta, indent=1))
		log(f"  saved metadata and XML to {out_dir}")


def build_parser():
	parser = argparse.ArgumentParser(
		prog="ksef_test", description="Exercise KSeF 2.0's TEST environment with random NIPs."
	)
	sub = parser.add_subparsers(dest="command", required=True)

	p = sub.add_parser("make-token", help="make a KSeF token for a (random) NIP, by XAdES")
	p.add_argument("--nip", help="the NIP (random if not given)")
	p.add_argument("--days", type=int, default=365, help="the token's validity, in days (max 365)")
	p.add_argument("--save", metavar="PATH", help="write NIP, token, certificate and key as JSON to PATH")
	p.set_defaults(func=cmd_make_token)

	p = sub.add_parser("send-invoices", help="send FA(3) invoices from one NIP to another")
	p.add_argument("--seller-nip", required=True)
	p.add_argument("--buyer-nip", required=True)
	p.add_argument("--count", type=int, default=3)
	p.add_argument("--with-correction", action="store_true", help="also send a KOR of the first invoice")
	p.add_argument("--auth-file", metavar="PATH", help="the seller's identity saved by make-token --save")
	p.add_argument("--xsd-dir", metavar="DIR", help="FA(3)'s XSD and its bazowe/ (downloaded if not given)")
	p.add_argument("--xml-dir", metavar="DIR", help="also write the invoices' XML to DIR")
	p.set_defaults(func=cmd_send_invoices)

	p = sub.add_parser("token-status", help="authenticate with a KSeF token and list received invoices")
	p.add_argument("--token", required=True)
	p.add_argument("--nip", required=True)
	p.add_argument("--days", type=int, default=7, help="query the last DAYS days (PermanentStorage)")
	p.add_argument("--subject-type", default="Subject2", choices=["Subject1", "Subject2", "Subject3"])
	p.add_argument("--out-dir", metavar="DIR", help="save the metadata and every invoice's XML to DIR")
	p.set_defaults(func=cmd_token_status)
	return parser


def main(argv=None):
	args = build_parser().parse_args(argv)
	try:
		return args.func(args) or 0
	except KsefError as e:
		log(f"KSeF error: {e}")
		return 2


if __name__ == "__main__":
	sys.exit(main())
