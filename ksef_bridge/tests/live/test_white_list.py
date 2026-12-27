"""
The VAT white list (wykazpodatnikowvat.mf.gov.pl), asked for real: public, without a key, so the switch alone runs it.
"""

import httpx
from frappe.utils import today

from ksef_bridge.tests.live import LiveTestCase
from ksef_bridge.white_list import TIMEOUT, is_account_on_white_list

# A large VAT payer whose accounts the white list publishes: PKN Orlen
NIP = "7740001454"
SEARCH_URL = "https://wykazpodatnikowvat.mf.gov.pl/api/search/nip/{nip}"


class TestWhiteList(LiveTestCase):
	def test_an_account_of_the_payer_is_on_the_list(self):
		# The search is limited to a few calls a day per address: one per run
		response = httpx.get(SEARCH_URL.format(nip=NIP), params={"date": today()}, timeout=TIMEOUT)
		response.raise_for_status()
		accounts = response.json()["result"]["subject"]["accountNumbers"]
		self.assertTrue(accounts)
		self.assertIs(is_account_on_white_list(NIP, accounts[0], today()), True)

	def test_another_account_is_not(self):
		self.assertIs(is_account_on_white_list(NIP, "PL61109010140000071219812874", today()), False)
