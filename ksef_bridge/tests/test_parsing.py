from datetime import UTC, date, datetime

from frappe.tests import IntegrationTestCase

from ksef_bridge.invoice_xml import FA2_NAMESPACE, FA3_NAMESPACE, parse_invoice
from ksef_bridge.ksef_token import parse_token
from ksef_bridge.tests.fixtures import CORRECTION, SPLIT_PAYMENT, VAT, make_token, read_xml
from ksef_bridge.utils import is_valid_nip, normalise_nip, parse_ksef_datetime, to_ksef_datetime


class TestUtils(IntegrationTestCase):
	def test_a_nip_is_normalised_and_checked(self):
		self.assertEqual(normalise_nip(" PL 954-287-35-68 "), "9542873568")
		self.assertTrue(is_valid_nip("9542873568"))
		self.assertTrue(is_valid_nip("9068434580"))
		self.assertFalse(is_valid_nip("9542873569"))
		self.assertFalse(is_valid_nip("0542873568"))
		self.assertFalse(is_valid_nip("954287356"))

	def test_ksef_moments_are_read_with_seven_digit_fractions(self):
		self.assertEqual(
			parse_ksef_datetime("2026-12-13T12:21:36.0859565+00:00"),
			datetime(2026, 12, 13, 12, 21, 36, 85956, tzinfo=UTC),
		)
		self.assertEqual(
			parse_ksef_datetime("2026-12-13T12:21:36Z"), datetime(2026, 12, 13, 12, 21, 36, tzinfo=UTC)
		)
		self.assertIsNone(parse_ksef_datetime("yesterday"))
		self.assertIsNone(parse_ksef_datetime(None))
		self.assertEqual(
			to_ksef_datetime(datetime(2026, 12, 13, 12, 21, 36, 85956, tzinfo=UTC)),
			"2026-12-13T12:21:36.085Z",
		)


class TestToken(IntegrationTestCase):
	def test_a_rev2_token_says_its_reference_nip_and_expiry(self):
		info = parse_token(make_token())
		self.assertEqual(info.reference_number, "20261201-EC-0000000000-0000000000-00")
		self.assertEqual((info.context_type, info.context_value), ("nip", "9068434580"))
		self.assertEqual(info.valid_to, date(2027, 12, 13))

	def test_a_token_without_an_expiry_does_not_expire(self):
		self.assertIsNone(parse_token(make_token(expires=None)).valid_to)

	def test_a_token_of_another_form_says_nothing(self):
		info = parse_token("some-opaque-token")
		self.assertEqual(info, type(info)())


class TestInvoiceXml(IntegrationTestCase):
	def test_an_fa3_invoice_is_read(self):
		parsed = parse_invoice(read_xml(VAT))
		self.assertTrue(parsed.supported)
		self.assertIsNone(parsed.error)
		self.assertEqual(parsed.form_code, "FA (3)")
		fields = parsed.fields
		self.assertEqual(fields["seller_nip"], "7494126630")
		self.assertEqual(fields["seller_address"], "ul. Testowa 1\n00-001 Warszawa")
		self.assertEqual(fields["buyer_nip"], "9068434580")
		self.assertEqual(fields["invoice_number"], "FV/D40A2D/1")
		self.assertEqual(fields["invoice_type"], "VAT")
		self.assertEqual(fields["issue_date"], "2026-12-13")
		self.assertEqual(fields["currency"], "PLN")
		self.assertEqual(
			(fields["net_total"], fields["vat_total"], fields["grand_total"]), (248.3, 43.23, 291.53)
		)
		self.assertEqual(fields["due_date"], "2026-12-27")
		self.assertEqual(fields["payment_form"], "Przelew")
		self.assertEqual(fields["bank_account"], "34141506133293878941564600")
		self.assertEqual(fields["order_numbers"], "ZAM/2026/D40A2D-1")
		self.assertEqual(fields["split_payment"], 0)

		self.assertEqual(
			[(tax["vat_rate"], tax["net_amount"], tax["tax_amount"]) for tax in parsed.taxes],
			[("23%", 155.8, 35.83), ("8%", 92.5, 7.4)],
		)
		self.assertEqual(len(parsed.items), 3)
		first = parsed.items[0]
		self.assertEqual(first["line_no"], 1)
		self.assertEqual(first["description"], "Donica ceramiczna 30 cm, antracyt")
		self.assertEqual((first["seller_code"], first["gtin"]), ("DON-30-ANT", "5905363359473"))
		self.assertEqual(
			(first["qty"], first["unit"], first["net_rate"], first["net_amount"]), (2, "szt.", 45.9, 91.8)
		)
		self.assertEqual(first["vat_rate"], "23")
		self.assertEqual(
			parsed.extra_data,
			[
				{"line_no": None, "data_key": "Numer zamówienia klienta", "data_value": "ZAM/2026/D40A2D-1"},
				{"line_no": None, "data_key": "Magazyn wydania", "data_value": "MAG-01"},
				{"line_no": 1, "data_key": "Partia", "data_value": "PD40A2D1"},
			],
		)

	def test_split_payment_is_read(self):
		self.assertEqual(parse_invoice(read_xml(SPLIT_PAYMENT)).fields["split_payment"], 1)

	def test_a_correction_says_what_it_corrects(self):
		parsed = parse_invoice(read_xml(CORRECTION))
		self.assertEqual(parsed.fields["invoice_type"], "KOR")
		self.assertEqual(parsed.fields["corrected_ksef_number"], "7494126630-20261213-5DF002400000-E6")
		self.assertEqual(parsed.fields["corrected_invoice_number"], "FV/D40A2D/1")
		self.assertEqual(parsed.fields["correction_reason"], "Zwrot 1 szt. towaru")
		self.assertEqual([item["before_correction"] for item in parsed.items], [1, 0])
		self.assertEqual(parsed.taxes[0]["tax_amount"], -10.56)

	def test_missing_optional_elements_are_none(self):
		xml = f"""<Faktura xmlns="{FA3_NAMESPACE}"><Naglowek><KodFormularza kodSystemowy="FA (3)"
			wersjaSchemy="1-0E">FA</KodFormularza></Naglowek><Fa><P_2>1/2026</P_2>
			<FaWiersz><P_7>Usługa</P_7></FaWiersz></Fa></Faktura>""".encode()
		parsed = parse_invoice(xml)
		self.assertIsNone(parsed.error)
		self.assertEqual(parsed.fields["invoice_number"], "1/2026")
		self.assertIsNone(parsed.fields["seller_nip"])
		self.assertIsNone(parsed.fields["due_date"])
		self.assertEqual(parsed.items[0]["description"], "Usługa")
		self.assertIsNone(parsed.items[0]["qty"])

	def test_an_fa2_invoice_is_read_but_not_supported(self):
		xml = (
			read_xml(VAT)
			.replace(FA3_NAMESPACE.encode(), FA2_NAMESPACE.encode())
			.replace(b"FA (3)", b"FA (2)")
		)
		parsed = parse_invoice(xml)
		self.assertIsNone(parsed.error)
		self.assertEqual(parsed.form_code, "FA (2)")
		self.assertFalse(parsed.supported)
		self.assertEqual(parsed.fields["invoice_number"], "FV/D40A2D/1")

	def test_what_cant_be_read_is_an_error_not_an_exception(self):
		for xml in (b"<not xml", b"<Invoice xmlns='urn:oasis'/>", b""):
			with self.subTest(xml=xml):
				parsed = parse_invoice(xml)
				self.assertTrue(parsed.error)
				self.assertFalse(parsed.supported)

	def test_entities_are_not_resolved(self):
		xml = f"""<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>
			<Faktura xmlns="{FA3_NAMESPACE}"><Fa><P_2>&e;</P_2></Fa></Faktura>""".encode()
		parsed = parse_invoice(xml)
		self.assertNotIn("root:", parsed.fields.get("invoice_number") or "")
