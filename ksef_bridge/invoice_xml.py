"""
Reads an invoice's XML, FA(3) (`schemat_FA(3)_v1-0E.xsd`, namespace FA3_NAMESPACE), into the fields of a KSeF
Invoice, its lines, its VAT by rate and its DodatkowyOpis pairs.

Elements are found by their namespace and name, never by their order, and every optional one may be missing.
An FA(2) invoice, whose elements are mostly the same, is read the same way but is not `supported`: what came
of it is for a person to check against the XML. Anything else is not read at all. Parsing never raises: what
it couldn't read is in `error`.
"""

import re
from dataclasses import dataclass, field

from lxml import etree

FA3_NAMESPACE = "http://crd.gov.pl/wzor/2025/06/25/13775/"
FA2_NAMESPACE = "http://crd.gov.pl/wzor/2023/06/29/12648/"
NAMESPACES = {FA3_NAMESPACE: "FA (3)", FA2_NAMESPACE: "FA (2)"}
SUPPORTED_FORMS = ("FA (3)",)

# The invoice's sums by VAT rate: (net, VAT, VAT in PLN, the rate's name)
TAX_GROUPS = (
	("P_13_1", "P_14_1", "P_14_1W", "23%"),
	("P_13_2", "P_14_2", "P_14_2W", "8%"),
	("P_13_3", "P_14_3", "P_14_3W", "5%"),
	("P_13_4", "P_14_4", "P_14_4W", "taxi flat rate"),
	("P_13_5", "P_14_5", None, "OSS"),
	("P_13_6_1", None, None, "0% KR"),
	("P_13_6_2", None, None, "0% WDT"),
	("P_13_6_3", None, None, "0% EX"),
	("P_13_7", None, None, "zw"),
	("P_13_8", None, None, "np I"),
	("P_13_9", None, None, "np II"),
	("P_13_10", None, None, "oo"),
	("P_13_11", None, None, "margin"),
)
PAYMENT_FORMS = {
	"1": "Gotówka",
	"2": "Karta",
	"3": "Bon",
	"4": "Czek",
	"5": "Kredyt",
	"6": "Przelew",
	"7": "Mobilna",
}
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass
class ParsedInvoice:
	form_code: str | None = None
	fields: dict = field(default_factory=dict)
	items: list[dict] = field(default_factory=list)
	taxes: list[dict] = field(default_factory=list)
	extra_data: list[dict] = field(default_factory=list)
	error: str | None = None

	@property
	def supported(self) -> bool:
		return self.form_code in SUPPORTED_FORMS and not self.error


def parse_invoice(xml: bytes) -> ParsedInvoice:
	"""
	What an invoice's XML says, as far as it can be read
	"""
	parsed = ParsedInvoice()
	try:
		parser = etree.XMLParser(
			resolve_entities=False, no_network=True, remove_comments=True, huge_tree=False
		)
		root = etree.fromstring(xml, parser)
	except (etree.XMLSyntaxError, ValueError) as error:
		parsed.error = f"The XML can't be read: {error}"
		return parsed

	namespace = etree.QName(root).namespace
	if etree.QName(root).localname != "Faktura" or namespace not in NAMESPACES:
		parsed.error = f"Not an FA invoice: {root.tag}"
		return parsed
	reader = Reader(namespace)
	parsed.form_code = (
		reader.attribute(root, "Naglowek", "KodFormularza", name="kodSystemowy") or NAMESPACES[namespace]
	)
	try:
		read_invoice(reader, root, parsed)
	except Exception as error:
		parsed.error = f"The invoice couldn't be read: {error!r}"
	return parsed


class Reader:
	"""
	Finds an invoice's elements in its namespace
	"""

	def __init__(self, namespace: str):
		self.namespace = namespace

	def path(self, names) -> str:
		return "/".join(f"{{{self.namespace}}}{name}" for name in names)

	def find(self, element, *names):
		return element.find(self.path(names)) if element is not None else None

	def find_all(self, element, *names) -> list:
		return element.findall(self.path(names)) if element is not None else []

	def text(self, element, *names) -> str | None:
		found = self.find(element, *names)
		if found is None or found.text is None:
			return None
		return found.text.strip() or None

	def number(self, element, *names) -> float | None:
		value = self.text(element, *names)
		if value is None:
			return None
		try:
			return float(value.replace(",", "."))
		except ValueError:
			return None

	def date(self, element, *names) -> str | None:
		value = self.text(element, *names)
		return value[:10] if value and DATE.match(value) else None

	def attribute(self, element, *names, name: str) -> str | None:
		found = self.find(element, *names)
		return found.get(name) if found is not None else None


def read_invoice(r: Reader, root, parsed: ParsedInvoice) -> None:
	fields = parsed.fields
	seller = r.find(root, "Podmiot1")
	fields["seller_nip"] = r.text(seller, "DaneIdentyfikacyjne", "NIP")
	fields["seller_name"] = r.text(seller, "DaneIdentyfikacyjne", "Nazwa")
	fields["seller_address"] = read_address(r, r.find(seller, "Adres"))

	buyer = r.find(root, "Podmiot2")
	identification = r.find(buyer, "DaneIdentyfikacyjne")
	fields["buyer_nip"] = (
		r.text(identification, "NIP")
		or " ".join(filter(None, (r.text(identification, "KodUE"), r.text(identification, "NrVatUE"))))
		or r.text(identification, "NrID")
	)
	fields["buyer_name"] = r.text(identification, "Nazwa")
	fields["buyer_address"] = read_address(r, r.find(buyer, "Adres"))

	fa = r.find(root, "Fa")
	fields["currency"] = r.text(fa, "KodWaluty")
	fields["issue_date"] = r.date(fa, "P_1")
	fields["invoice_number"] = r.text(fa, "P_2")
	fields["sale_date"] = r.date(fa, "P_6") or r.date(fa, "OkresFa", "P_6_Do")
	fields["grand_total"] = r.number(fa, "P_15")
	fields["exchange_rate"] = r.number(fa, "KursWalutyZ")
	fields["invoice_type"] = r.text(fa, "RodzajFaktury")
	fields["split_payment"] = 1 if r.text(fa, "Adnotacje", "P_18A") == "1" else 0
	fields["correction_reason"] = r.text(fa, "PrzyczynaKorekty")
	corrected = r.find_all(fa, "DaneFaKorygowanej")
	fields["corrected_ksef_number"] = (
		"\n".join(filter(None, (r.text(entry, "NrKSeFFaKorygowanej") for entry in corrected))) or None
	)
	fields["corrected_invoice_number"] = (
		"\n".join(filter(None, (r.text(entry, "NrFaKorygowanej") for entry in corrected))) or None
	)

	for net_name, tax_name, tax_pln_name, label in TAX_GROUPS:
		net = r.number(fa, net_name)
		tax = r.number(fa, tax_name) if tax_name else None
		tax_pln = r.number(fa, tax_pln_name) if tax_pln_name else None
		if net or tax:
			parsed.taxes.append(
				{"vat_rate": label, "net_amount": net or 0, "tax_amount": tax or 0, "tax_amount_pln": tax_pln}
			)
	fields["net_total"] = round(sum(row["net_amount"] for row in parsed.taxes), 2)
	fields["vat_total"] = round(sum(row["tax_amount"] for row in parsed.taxes), 2)

	for line in r.find_all(fa, "FaWiersz"):
		parsed.items.append(
			{
				"line_no": int(r.number(line, "NrWierszaFa") or 0) or None,
				"description": r.text(line, "P_7"),
				"seller_code": r.text(line, "Indeks"),
				"gtin": r.text(line, "GTIN"),
				"unit": r.text(line, "P_8A"),
				"qty": r.number(line, "P_8B"),
				"net_rate": r.number(line, "P_9A"),
				"gross_rate": r.number(line, "P_9B"),
				"discount": r.number(line, "P_10"),
				"net_amount": r.number(line, "P_11"),
				"gross_amount": r.number(line, "P_11A"),
				"vat_amount": r.number(line, "P_11Vat"),
				"vat_rate": r.text(line, "P_12"),
				"exchange_rate": r.number(line, "KursWaluty"),
				"before_correction": 1 if r.text(line, "StanPrzed") == "1" else 0,
			}
		)

	for pair in r.find_all(fa, "DodatkowyOpis"):
		parsed.extra_data.append(
			{
				"line_no": int(r.number(pair, "NrWiersza") or 0) or None,
				"data_key": r.text(pair, "Klucz"),
				"data_value": r.text(pair, "Wartosc"),
			}
		)

	read_payment(r, r.find(fa, "Platnosc"), fields)
	fields["order_numbers"] = (
		"\n".join(
			filter(
				None,
				(
					r.text(order, "NrZamowienia")
					for order in r.find_all(fa, "WarunkiTransakcji", "Zamowienia")
				),
			)
		)
		or None
	)


def read_payment(r: Reader, payment, fields: dict) -> None:
	terms, due_dates = [], []
	for term in r.find_all(payment, "TerminPlatnosci"):
		if due := r.date(term, "Termin"):
			due_dates.append(due)
			terms.append(due)
		description = r.find(term, "TerminOpis")
		if description is not None:
			terms.append(
				" ".join(
					filter(
						None,
						(
							r.text(description, "Ilosc"),
							r.text(description, "Jednostka"),
							r.text(description, "ZdarzeniePoczatkowe"),
						),
					)
				)
			)
	fields["due_date"] = min(due_dates) if due_dates else None
	fields["payment_terms"] = "\n".join(filter(None, terms)) or None
	form = r.text(payment, "FormaPlatnosci")
	fields["payment_form"] = PAYMENT_FORMS.get(form, form) or r.text(payment, "OpisPlatnosci")
	fields["paid"] = 1 if r.text(payment, "Zaplacono") == "1" else 0
	fields["payment_date"] = r.date(payment, "DataZaplaty")
	accounts = [
		re.sub(r"\s", "", account)
		for account in (r.text(entry, "NrRB") for entry in r.find_all(payment, "RachunekBankowy"))
		if account
	]
	fields["bank_account"] = accounts[0] if accounts else None
	fields["other_bank_accounts"] = "\n".join(accounts[1:]) or None


def read_address(r: Reader, address) -> str | None:
	if address is None:
		return None
	lines = [r.text(address, "AdresL1"), r.text(address, "AdresL2")]
	country = r.text(address, "KodKraju")
	if country and country != "PL":
		lines.append(country)
	return "\n".join(filter(None, lines)) or None
