from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime, today

from ksef_bridge import status
from ksef_bridge.tests.fixtures import COMPANY, make_company, make_connection, make_token


class TestStatus(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# The company, which the class rolls back once done
		make_company()

	def setUp(self):
		frappe.db.savepoint("status_test")
		self.addCleanup(frappe.db.rollback, save_point="status_test")
		self.connection = make_connection()
		self.connection.db_set(
			{
				"token_valid_to": add_days(today(), 60),
				"last_successful_pull_on": now_datetime() - timedelta(hours=1),
			}
		)
		patcher = patch.object(status, "integrations_live", return_value=True)
		self.integrations_live = patcher.start()
		self.addCleanup(patcher.stop)

	def get_status(self):
		[connection] = [
			row for row in status.get_status(COMPANY) if row["connection"] == self.connection.name
		]
		return connection

	def codes(self):
		connection = self.get_status()
		return {alert["code"]: alert["level"] for alert in connection["alerts"]}

	def test_a_connection_with_nothing_amiss_is_ok(self):
		connection = self.get_status()
		self.assertEqual(connection["status"], "OK")
		self.assertEqual(connection["alerts"], [])
		self.assertEqual(connection["token_days_left"], 60)
		self.assertTrue(connection["integrations_live"])
		for field in ("token_valid_to", "last_pull_on", "last_successful_pull_on", "last_pull_message"):
			self.assertIn(field, connection)

	def test_the_token_is_a_warning_from_14_days_before_and_an_error_from_3(self):
		for days, expected in (
			(15, {}),
			(14, {"token_expiring": "warning"}),
			(4, {"token_expiring": "warning"}),
		):
			self.connection.db_set("token_valid_to", add_days(today(), days))
			self.assertEqual(self.codes(), expected, days)
		self.assertEqual(self.get_status()["status"], "Warning")

		for days in (3, 1, 0):
			self.connection.db_set("token_valid_to", add_days(today(), days))
			self.assertEqual(self.codes(), {"token_expiring": "error"}, days)
		self.assertEqual(self.get_status()["status"], "Error")

		self.connection.db_set("token_valid_to", add_days(today(), -1))
		self.assertEqual(self.codes(), {"token_expired": "error"})
		self.assertIn("no invoices are pulled", self.get_status()["alerts"][0]["message"])

		# Entered by hand, it may be wrong: the pull goes on, and KSeF says whether the token holds
		self.connection.db_set("token_valid_to_read", 0)
		message = self.get_status()["alerts"][0]["message"]
		self.assertIn("as its Valid To was entered", message)
		self.assertNotIn("no invoices are pulled", message)

	def test_a_token_whose_expiry_isnt_known_is_an_error(self):
		self.connection.db_set("token_valid_to", None)
		self.assertEqual(self.codes(), {"token_expiry_unknown": "error"})
		self.assertIsNone(self.get_status()["token_days_left"])

	def test_no_token_is_an_error(self):
		frappe.db.delete("__Auth", {"doctype": "KSeF Connection", "name": self.connection.name})
		self.connection.db_set("ksef_token", None)
		self.assertEqual(self.codes(), {"no_token": "error"})

	def test_no_pull_succeeding_for_6_hours_is_an_error(self):
		self.connection.db_set(
			{
				"last_successful_pull_on": now_datetime() - timedelta(hours=7),
				"last_pull_message": "0 new invoices stored. Stopped: KSeF refused the authentication",
			}
		)
		connection = self.get_status()
		self.assertEqual(connection["status"], "Error")
		[alert] = connection["alerts"]
		self.assertEqual(alert["code"], "pull_stale")
		self.assertIn("KSeF refused the authentication", alert["message"])

	def test_no_successful_pull_recorded_yet_isnt_stale(self):
		# As right after the field came, or the switch went on, on a connection made long ago
		self.connection.db_set("last_successful_pull_on", None)
		frappe.db.set_value(
			"KSeF Connection",
			self.connection.name,
			"creation",
			now_datetime() - timedelta(days=30),
			update_modified=False,
		)
		connection = self.get_status()
		self.assertEqual(self.codes(), {"pull_not_recorded": "info"})
		self.assertIn("recorded yet", connection["alerts"][0]["message"])
		self.assertEqual(connection["status"], "OK")

	def test_a_site_whose_integrations_are_off_says_so_and_isnt_stale(self):
		self.integrations_live.return_value = False
		self.connection.db_set("last_successful_pull_on", now_datetime() - timedelta(days=3))
		self.assertEqual(self.codes(), {"integrations_off": "warning"})
		self.assertFalse(self.get_status()["integrations_live"])

	def test_the_errors_come_first(self):
		self.integrations_live.return_value = False
		self.connection.db_set("token_valid_to", add_days(today(), -1))
		levels = [alert["level"] for alert in self.get_status()["alerts"]]
		self.assertEqual(levels, ["error", "warning"])
		self.integrations_live.return_value = True
		self.connection.db_set("last_successful_pull_on", None)
		levels = [alert["level"] for alert in self.get_status()["alerts"]]
		self.assertEqual(levels, ["error", "info"])

	def test_a_disabled_connection_needs_no_one(self):
		self.connection.db_set({"enabled": 0, "token_valid_to": add_days(today(), -1)})
		connection = self.get_status()
		self.assertEqual(connection["status"], "Disabled")
		self.assertEqual(connection["alerts"], [])

	def test_only_the_connections_the_user_may_read(self):
		self.assertTrue(frappe.has_permission("KSeF Connection", "read"))
		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")
		try:
			result = status.get_status()
		except frappe.PermissionError:
			result = []
		self.assertEqual(result, [])

	def test_a_new_token_pasted_on_the_form_counts(self):
		# The form's document holds the token pasted, not yet saved
		self.connection.ksef_token = make_token()
		self.assertEqual(status.get_alerts(self.connection), [])
