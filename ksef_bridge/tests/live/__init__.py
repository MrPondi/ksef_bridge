"""
Live tests: the tests that reach a real service (KSeF's DEMO, the VAT white list), kept apart from the others,
which never leave the machine. Each is a LiveTestCase, in this folder, and is skipped unless the switch
LIVE_TESTS=1 is set and the environment variables of its secrets are there: the ordinary run, and CI's, skip
them all. Run them with the secrets of development/live-tests.env (development/CLAUDE.md, "Live tests"):

	docker exec --env-file development/live-tests.env -e LIVE_TESTS=1 ... bench run-tests --app ksef_bridge

They need the site's `integrations_live` on (`bench --site <site> set-config integrations_live 1`), as the
app calls no outside service without it; with LIVE_TESTS=1 and it off, they fail saying so. They work inside
the test's transaction like the others, so nothing they make is kept, and they never reach a production
service: the client refuses KSeF's PROD under a test.
"""

import os
import unittest

import frappe
from frappe.tests import IntegrationTestCase

from ksef_bridge.utils import INTEGRATIONS_LIVE, integrations_live

SWITCH = "LIVE_TESTS"


def live_tests_enabled() -> bool:
	return os.environ.get(SWITCH, "").strip().lower() in ("1", "true", "yes", "on")


class LiveTestCase(IntegrationTestCase):
	"""
	A test class that reaches a real service: skipped without the switch or one of its `secrets`
	"""

	# The environment variables the class needs; one missing skips it, saying which
	secrets: tuple[str, ...] = ()

	@classmethod
	def setUpClass(cls):
		if not live_tests_enabled():
			raise unittest.SkipTest(f"A live test: set {SWITCH}=1 to run it")
		missing = [name for name in cls.secrets if not os.environ.get(name)]
		if missing:
			raise unittest.SkipTest(f"A live test without its secrets: {', '.join(missing)}")
		if not integrations_live():
			raise AssertionError(
				f"{SWITCH}=1, but the site's {INTEGRATIONS_LIVE} is off, and the app calls no outside service "
				f"without it: bench --site {frappe.local.site} set-config {INTEGRATIONS_LIVE} 1"
			)
		super().setUpClass()
		# What lets the app's clients through their guard against tests reaching a service
		frappe.flags.live_test = True
		cls.addClassCleanup(setattr, frappe.flags, "live_test", False)

	@staticmethod
	def secret(name: str) -> str:
		return os.environ[name].strip()
