# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Frappe/ERPNext app (`ksef_bridge`, requires only `erpnext`) that brings the invoices the company receives in **KSeF** (Krajowy System e-Faktur, Poland's National e-Invoice System) into ERPNext: as read-only records of what KSeF holds, with their XML, then copied into Purchase Invoices, submitted when they agree with KSeF. Sending the company's own invoices is planned only.

The repo root is the app dir; the Python package is the nested `ksef_bridge/`, and the Frappe module `ksef_bridge/ksef_bridge/` ("KSeF Bridge") holds the doctypes.

[ROADMAP.md](ROADMAP.md) holds the KSeF API as used, the follow-ups, and the plan of phases 3 (a supplier's extra data, in prestige_garden) and 4 (sending). Add to it any gap or follow-up the current task won't cover, with why it matters and where to start; put a choice the user or the accountant has to make under Open questions; remove an entry in the commit that does it.

## Development setup

The bench is the frappe_docker devcontainer: edit and use git on the host, run bench only in the container (`docker exec -u frappe -w /workspace/development/frappe-bench frappe_docker_devcontainer-frappe-1 bash -lc '<bench command>'`; start it with `/home/dev/workspace/frappe_docker/development/start-frappe.sh`). The app's branch is `version-16`.

`development.localhost` is a test site, not production: it may be migrated and written to. Run the tests on a throwaway site all the same, without touching the bench's `apps/ksef_bridge`, which other work uses at the same time:

- copy the branch's app dir, without `.git`, under `/workspace` (say `/workspace/development/.ksef_wt`), and run bench with `docker exec -e PYTHONPATH=/workspace/development/.ksef_wt`, which imports the copy before the installed app;
- `bench new-site <name>.localhost --mariadb-root-password 123 --admin-password admin --install-app erpnext --install-app ksef_bridge`, then, with `--site`, `set-config allow_tests true`, `scheduler disable` and `execute ksef_bridge.tests.fixtures.setup_site`;
- drop the site and the copy when done.

## Commands

```bash
bench --site <site> migrate                       # after doctype JSON or custom field changes
bench --site <site> run-tests --app ksef_bridge   # on a throwaway site
bench --site <site> run-tests --app ksef_bridge --module ksef_bridge.tests.test_pull
bench build --app ksef_bridge
pre-commit run --all-files                        # in the app dir, on the host; `git add` new files first
```

- Python style: **tabs**, double quotes, line length 110 (`pyproject.toml`). Lint versions follow conduit's.
- `bench start`'s worker keeps the code it started with: restart it after changing code a job runs.
- **Live tests** (`ksef_bridge/tests/live/`: KSeF's DEMO and the VAT white list, read only) are skipped unless switched on, as `development/CLAUDE.md` says. Secrets: `KSEF_DEMO_NIP`, `KSEF_DEMO_TOKEN`. They also need the site's `integrations_live` on (`set-config -p integrations_live 1`).
- **CI** calls woocommerce_conduit's shared workflows (its `.github/shared-ci/README.md`), on the Frappe and ERPNext versions its `versions.yml` pins for every app at once. A push to `version-16` that passes starts prestige_garden's Integration.

## Where things are

The module docstrings hold the full rules: read a module's before changing it.

- `client.py`: KSeF's API, on the library ksef2; `ksef_token.py`: what a token says of itself.
- `pull.py`: the hourly pull; `store.py`, `invoice_xml.py`: an invoice's XML stored and parsed.
- `purchase_invoice.py`: everything between a KSeF Invoice and its Purchase Invoice (copying, Re-check, linking, the statuses, trying again); `units.py`: a line's unit; `white_list.py`: the seller's bank account.
- `status.py`: what needs someone, for prestige_garden's workspace and the connection's form.
- `custom_fields.py`: the fields on ERPNext's doctypes, made on install and after every migrate, not fixtures.

## Architecture: decisions

**Boundaries**

- This app knows KSeF and FA(3), and **no supplier in particular**. It keeps every invoice's XML and its `DodatkowyOpis` pairs, and calls the hook `ksef_invoice_stored`; what one supplier's data means is prestige_garden's.
- The shop's Sales Invoices, payments and fiscal receipts are polish_payments': this app knows no printer and keeps no fiscal state.
- prestige_garden depends on `ksef_bridge.status.get_status` and `get_draft_purchase_invoices` (their signatures, keys and alert codes) and on the KSeF Invoice's statuses: **don't rename them**. Alerts are for its workspace: nothing is emailed or notified from this app (the owner's decision).

**The integrations switch** (the contract every app of the bench keeps)

- A site calls no outside service unless its own `site_config.json` sets `integrations_live`, so a restored or copied site never does. `utils.integrations_live()` reads that file, never `frappe.conf`, which merges the bench's common config.
- Every outbound call checks it. Off, jobs and hooks skip quietly, with a line in the log (`utils.skipped`), and a person's button says so.

**The connection**

- One KSeF Connection per Company, as a KSeF context is a NIP. Provider configuration lives there, never in code or site config.
- **Only PROD's invoices go into the books** (`may_make_purchase_invoices`): DEMO's have no legal effect, and anyone may send one to the company's real NIP. A site in developer mode may copy DEMO's too; that reads the merged config, so a `developer_mode` in the bench's common config counts for every site.
- The token's last day is required while the connection is enabled, as only it lets anyone be warned. One read from the token or from KSeF stops the pull once past; one entered by hand may be wrong, so it only warns.
- **KSeF token only, never a certificate:** the company signs XAdES only through an external proxy, so the app holds no private key, and a person makes a new token each year.
- ksef2 is pinned exactly, as it allows breaking changes in minor releases: read its changelog before each bump.

**The pull**

- By `PermanentStorage` (when KSeF stored the invoice), up to KSeF's high-water mark: `Issue` or `Invoicing` would miss invoices sent late.
- Each invoice is committed on its own, and `synced_up_to` moves to it, so a run that stops anywhere carries on. The budget in Redis keeps under KSeF's hourly limits.
- **One invoice never stops the pull:** it is set aside as Storing Failed and tried again each run. Only what fails every invoice stops a run (`fails_every_invoice`), as does the database failing for a moment (`utils.TRANSIENT_ERRORS`, re-raised wherever errors are caught: never the invoice's fault).
- The XML is the original: stored unchanged, its hash checked against KSeF's. An invoice that can't be read is stored as Needs Review, never dropped.

**From KSeF Invoice to Purchase Invoice**

- **One way.** The KSeF Invoice is read only (`validate` refuses any save but the app's own, which sets `ignore_permissions`); the Purchase Invoice is a copy, which staff may change. Only the KSeF Invoice's status follows the copy (`copy_submitted`, `copy_cancelled`).
- **One registry: the KSeF number.** It names the KSeF Invoice, and only one Purchase Invoice not cancelled may carry it (`ksef_number`): that one, a draft included, is the copy, and no second is made.
- **The app links only its own copies.** A Purchase Invoice entered by hand with the invoice's number (`normalise_bill_no`, loose on purpose, as a match only ever makes nothing) keeps a copy from being made, lest the invoice be booked twice; a person links it, or ignores the KSeF Invoice.
- **A cancelled copy is never made again on its own**, deleted or not: a person cancelled it. A deleted partial draft is.
- **The Supplier is the one enabled Supplier with the seller's NIP as its Tax ID**, trusted, as Supplier data is kept with care. None, or several: No Supplier, copied nowhere.
- **Nothing is matched by guess.** An Item is found by the Supplier Part Number or a unique GTIN, never by name; a unit must be one of the Item's for certain.
- **Made on its own, a copy is submitted only when it is the invoice to the grosz and nothing is said of it.** When only some lines match, those are a draft (Partly Copied), an alert for staff to fix ERPNext's data and Re-check; anything else is Not Copied, tried again once its cause may be fixed. Nothing half-made is left: `try_make` rolls back to a savepoint.
- **Needs Review is for what data can't fix**, and is never tried again on its own: an unreadable XML, a correction or advance, an invoice priced gross (a Purchase Invoice's rates are net), a unit price of more decimals than a rate holds, a due date before the issue date.
- **Re-check submits a draft as it is only when it matches KSeF line by line** (`compare_with_ksef`: in doubt it doesn't match); otherwise it copies the lines and VAT again, replacing hand edits, which the button's confirmation says.
- VAT is one Actual row per rate, the invoice's own amounts. The posting date is when KSeF received the invoice, when its VAT may be deducted.
- A line bills one Purchase Receipt (or Order) row in its own unit that covers it whole, and is never split. An Item with receipts to bill, none covering the line, is said, so it isn't billed past them.

**Sending** (phase 4) isn't built without the accountant; its decisions are in ROADMAP.md. conduit and polish_payments already read `ksef_status` and `send_to_ksef` by name: keep those names.

## Gotchas

- **Never a production token outside PROD**, and never KSeF's TEST environment (shared with every integrator, not supported). DEMO's token is the company's: it lives only in `development/live-tests.env` and the GitHub Environment `live`.
- KSeF's documentation is the Ministry's `https://github.com/CIRFMF/ksef-api` (`open-api.json`, `api-changelog.md`); mirrors and SDKs lag it.
- **A lock doesn't refresh what the transaction reads.** Under REPEATABLE READ a plain read (`doc.reload()`, `get_value`) after `for_update` still sees the snapshot of the transaction's first read, without what another job just committed. Read what decides with locking reads (`for_update=True`), as `try_make` does. A test in one transaction can't show such a race: two processes on a throwaway site can.
- Ask the VAT white list before taking locks (an insert locks the naming series), so none is held while it answers.
- **A Purchase Invoice entered by hand while a copy is being made isn't seen** (`check_booked_by_hand` is a plain read), and both stand: known and rare, see ROADMAP.md.
- KSeF's high-water mark lags by minutes: a pull just after an invoice is sent may not see it yet.
- ksef2 leaves the details of a refused authentication out of its error: `KSeFClient.last_status` adds them.
- **Tests never reach KSeF.** They mock the client (`test_pull.py`'s FakeClient) or give it an `httpx.MockTransport` (`test_client.py`'s FakeKSeF, with `time.sleep` patched, as ksef2 waits with it); a mocked answer must be complete, as ksef2 checks it against the API's schema. Code that commits does so through a module-level `commit`, which tests patch, as they do `frappe.log_error` (the Error Log outlives the rollback), `integrations_live` and `purchase_invoice.developer_mode`.
- `IntegrationTestCase` rolls back once a test class is done, not after each test. Never import `erpnext.tests.utils`: it commits ERPNext's whole set of test records.
- **A test module inside a doctype's folder needs `IGNORE_TEST_RECORD_DEPENDENCIES`** (as `test_ksef_connection.py` has), else Frappe makes and commits ERPNext's test records for the doctype's links, System Settings included. Put tests in `ksef_bridge/tests/` where you can.
- Don't hand-edit a doctype's `DF` types block: export it with `TypeExporter(frappe.get_doc("DocType", name)).export_types()` (`frappe.types.exporter`), then let ruff format it.

## Shared notes

Rules shared by every app of this bench (new sites, live tests) are in `/home/dev/workspace/frappe_docker/development/CLAUDE.md`. A worktree doesn't load them by itself: read that file before starting.
