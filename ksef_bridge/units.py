"""
A line's unit (FA(3)'s `P_8A`, free text: "szt.", "SZT", "op.", "kpl", "mb", "kg") as one of its Item's units, so
that its quantity and rate are copied in the unit the invoice means.

The Item's units are its stock unit and its UOM conversion rows. A UOM is the line's unit when its name, its
symbol or its UN/CEFACT code (the UOM's `common_code`) is a way of writing it: the common spellings of Polish
invoices and ERPNext's own names are known (`UNITS`); any other spelling is the unit when a UOM is named, or
has the symbol, as the invoice writes it (case, dots, spaces and Polish letters aside). When the line's GTIN
is one of the Item's barcodes with a unit of its own, the line's unit must be that one.

Nothing is guessed: a unit that is none of the Item's, or several with different conversion factors, or a
line without a unit whose Item is bought in several, is UnitNotFound, with the reason naming the unit.
"""

import re

import frappe
from frappe import _
from frappe.utils import cstr, flt

POLISH_LETTERS = str.maketrans("ąćęłńóśźż", "acelnoszz")
# Each unit: the ways invoices and ERPNext write it (normalised by `normalise`), and its UN/CEFACT codes
UNITS = {
	"piece": (
		{
			"szt",
			"sztuka",
			"sztuki",
			"sztuk",
			"nos",
			"pcs",
			"pc",
			"piece",
			"pieces",
			"unit",
			"units",
			"ea",
			"each",
		},
		{"C62", "H87", "EA"},
	),
	"pack": (
		{"op", "opak", "opakowanie", "opakowania", "opakowan", "pack", "pk", "pkg", "package"},
		{"PK", "XPK", "NMP"},
	),
	"set": (
		{"kpl", "kompl", "komplet", "komplety", "kompletow", "zest", "zestaw", "zestawy", "set"},
		{"SET", "SX"},
	),
	"metre": ({"m", "mb", "mbiez", "metr", "metry", "metrow", "meter", "metre", "mtr"}, {"MTR", "LM"}),
	"square metre": ({"m2", "mkw", "metrkwadratowy", "squaremeter", "squaremetre", "sqm"}, {"MTK"}),
	"cubic metre": ({"m3", "mszesc", "metrszescienny", "cubicmeter", "cubicmetre", "cbm"}, {"MTQ"}),
	"kilogram": ({"kg", "kgs", "kilogram", "kilogramy", "kilogramow"}, {"KGM"}),
	"gram": ({"g", "gram", "gramy", "gramow"}, {"GRM"}),
	"tonne": ({"t", "tona", "tony", "ton", "tonne"}, {"TNE"}),
	"litre": ({"l", "litr", "litry", "litrow", "litre", "liter", "ltr"}, {"LTR"}),
	"millilitre": ({"ml", "mililitr", "mililitry", "millilitre", "milliliter"}, {"MLT"}),
	"pair": ({"para", "pary", "par", "pair", "pr"}, {"PR"}),
	"hour": ({"h", "godz", "godzina", "godziny", "godzin", "hour", "hours", "hr"}, {"HUR"}),
	"box": ({"karton", "kartony", "kart", "box", "ctn", "carton"}, {"BX", "XBX", "CT"}),
	"roll": ({"rol", "rolka", "rolki", "rolek", "roll"}, {"RO", "XRO"}),
	"bag": ({"worek", "worki", "workow", "bag"}, {"BG", "XBG"}),
	"pallet": ({"pal", "paleta", "palety", "palet", "pallet"}, {"PF", "XPX"}),
}
SPELLINGS = {spelling: unit for unit, (spellings, _codes) in UNITS.items() for spelling in spellings}
CODES = {code: unit for unit, (_spellings, codes) in UNITS.items() for code in codes}


class UnitNotFound(Exception):
	"""
	A line's unit isn't one of its Item's units for certain: the reason names it
	"""


def normalise(text) -> str:
	"""
	A unit as written, without case, dots, spaces, dashes or Polish letters: "Szt." and "SZT" are "szt"
	"""
	text = cstr(text).casefold().translate(POLISH_LETTERS).replace("²", "2").replace("³", "3")
	return re.sub(r"[\s.\-_/]", "", text)


def unit_of(text) -> str | None:
	"""
	What a unit written so is: a unit of UNITS, else its own normalised spelling
	"""
	spelling = normalise(text)
	return SPELLINGS.get(spelling, spelling) or None


def get_item_units(item_code: str) -> dict[str, float]:
	"""
	The Item's units, each with how many of its stock unit it holds
	"""
	units = {frappe.get_cached_value("Item", item_code, "stock_uom"): 1.0}
	for row in frappe.get_all(
		"UOM Conversion Detail",
		filters={"parenttype": "Item", "parent": item_code},
		fields=["uom", "conversion_factor"],
	):
		if row.uom and flt(row.conversion_factor) > 0:
			units.setdefault(row.uom, flt(row.conversion_factor))
	return units


def get_uom_units(uoms) -> dict[str, set[str]]:
	"""
	What each UOM is: by its name, its symbol and its UN/CEFACT code
	"""
	found = {uom: {unit_of(uom)} for uom in uoms}
	for uom in frappe.get_all(
		"UOM", filters={"name": ("in", list(uoms))}, fields=["name", "symbol", "common_code"]
	):
		found[uom.name] |= {unit_of(uom.symbol), CODES.get(cstr(uom.common_code).strip().upper())}
	return {uom: units - {None} for uom, units in found.items()}


def get_barcode_uom(item_code: str, gtin) -> str | None:
	"""
	The unit of the Item's barcode that is the line's GTIN, if it has one
	"""
	if not gtin:
		return None
	return frappe.db.get_value(
		"Item Barcode", {"parenttype": "Item", "parent": item_code, "barcode": gtin}, "uom"
	)


def find_unit(item_code: str, written, gtin=None) -> tuple[str, float]:
	"""
	The Item's unit a line means, and its conversion factor, from the unit it writes (P_8A) and its GTIN.
	UnitNotFound when that isn't certain.
	"""
	units = get_item_units(item_code)
	barcode_uom = get_barcode_uom(item_code, gtin)
	if barcode_uom and barcode_uom not in units:
		raise UnitNotFound(
			_("the unit of its GTIN {0}, {1}, isn't one of {2}'s units ({3})").format(
				gtin, barcode_uom, item_code, ", ".join(units)
			)
		)
	described = describe_units(units)

	if not cstr(written).strip():
		if barcode_uom:
			return barcode_uom, units[barcode_uom]
		if len(units) == 1:
			return next(iter(units.items()))
		raise UnitNotFound(
			_("it gives no unit, and {0} is bought in several ({1})").format(item_code, described)
		)

	unit = unit_of(written)
	uom_units = get_uom_units(units)
	matches = [uom for uom in units if unit in uom_units[uom]]
	if barcode_uom:
		if barcode_uom not in matches:
			raise UnitNotFound(
				_("its unit “{0}” isn't {1}, the unit of its GTIN {2}").format(
					written.strip(), barcode_uom, gtin
				)
			)
		return barcode_uom, units[barcode_uom]
	if not matches:
		raise UnitNotFound(
			_(
				"its unit “{0}” is none of {1}'s units ({2}): add it to the Item's Units of Measure with its "
				'conversion factor, or give the UOM it is the symbol "{0}"'
			).format(written.strip(), item_code, described)
		)
	if len({units[uom] for uom in matches}) > 1:
		raise UnitNotFound(
			_("its unit “{0}” could be several of {1}'s units ({2})").format(
				written.strip(), item_code, describe_units({uom: units[uom] for uom in matches})
			)
		)
	# Several names of one unit, with one factor: the Item's own choice first
	purchase_uom = frappe.get_cached_value("Item", item_code, "purchase_uom")
	stock_uom = frappe.get_cached_value("Item", item_code, "stock_uom")
	uom = next((uom for uom in (purchase_uom, stock_uom) if uom in matches), sorted(matches)[0])
	return uom, units[uom]


def describe_units(units: dict[str, float]) -> str:
	return ", ".join(
		uom if factor == 1 else _("{0} of {1}").format(uom, f"{factor:g}") for uom, factor in units.items()
	)
