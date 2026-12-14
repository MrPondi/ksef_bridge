# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Frappe/ERPNext app (`ksef_bridge`, requires `erpnext`) that brings the invoices the company receives in **KSeF** (Krajowy System e-Faktur, Poland's National e-Invoice System) into ERPNext: as records of what KSeF holds, with their XML, and then as draft Purchase Invoices. Sending the company's own invoices to KSeF is planned only. It needs ERPNext alone: nothing of woocommerce_conduit or polish_payments, so it suits any Polish ERPNext company.

The repo root is the app dir; the Python package is the nested `ksef_bridge/` folder. The Frappe module is `ksef_bridge/ksef_bridge/` ("KSeF Bridge"), which holds all doctypes.

**Status:** the pull and the drafts (ROADMAP.md's phases 0 to 2) and the hook of phase 3 are built, and were tried end to end on KSeF's TEST environment in December 2026, which the app no longer reaches. prestige_garden's side of phase 3, and sending (phase 4), are not built. [ROADMAP.md](ROADMAP.md) holds the KSeF API as used, the follow-ups, and the plan of what is left. The Architecture below is what is built, then what is planned: keep it true as code lands.

## Development setup

The bench is the frappe_docker devcontainer that `development/CLAUDE.md` and polish_payments' [CLAUDE.md](../polish_payments/CLAUDE.md) describe: edit from the host (`/home/dev/workspace/frappe_docker/development/frappe-bench/apps/ksef_bridge`, where git is), run bench only in the container `frappe_docker_devcontainer-frappe-1` (bench at `/workspace/development/frappe-bench`), start it with `/home/dev/workspace/frappe_docker/development/start-frappe.sh`. The one site is `development.localhost` (developer mode, `allow_tests`), whose company Prestige Garden has the NIP `PL9542873568`. Its data is the dev data: test records that the test runner commits stay in it.

The app is on its own branch `version-16`, like the bench's Frappe 16 and ERPNext 16.

## Commands

Run bench in the container, from the bench root:

```bash
docker exec -u frappe -w /workspace/development/frappe-bench frappe_docker_devcontainer-frappe-1 bash -lc '<bench command>'
```

```bash
bench --site development.localhost migrate                       # after doctype JSON, custom field or patch changes
bench --site development.localhost clear-cache
bench --site development.localhost run-tests --app ksef_bridge
bench build --app ksef_bridge
```

Live tests (`ksef_bridge/tests/live/`: KSeF's DEMO, the VAT white list) are skipped unless switched on; `development/CLAUDE.md`, "Live tests", says how to run them, locally and in CI (`.github/workflows/live.yml`). Their secrets: `KSEF_DEMO_NIP` and `KSEF_DEMO_TOKEN`.

`bench start`'s worker keeps the code it started with: restart bench after changing code a job runs. For a quick script against the site, run a file with `env/bin/python` that `os.chdir("sites")`, then calls `frappe.init("development.localhost")` and `frappe.connect()`; it must be under `/workspace`, and not be named like a standard library module. Delete it after.

Lint/format (in the app dir): `pre-commit run --all-files` (ruff, eslint, prettier); `git add` new files first. Python style: **tabs**, double quotes, line length 110, target py314 (`[tool.ruff]` in `pyproject.toml`). Lint versions follow conduit's, which follow Frappe's.

CI (`.github/workflows/ci.yml`) installs ERPNext `version-16` and the app on a fresh bench of Frappe `version-16` and runs `run-tests --app ksef_bridge`; `linter.yml` runs Frappe's Semgrep rules and pip-audit.

## Roadmap and follow-ups

[ROADMAP.md](ROADMAP.md) is the plan and lists what is still to be built, each entry with why it matters and where to start. Add to it whenever you come across a feature to build, a gap, or a follow-up that the current task won't cover. Put a choice the user or the accountant has to make under Open questions. Remove an entry in the commit that does it.

## Architecture

- **Where things belong.** This app knows KSeF and FA(3), and no supplier in particular. A supplier's own data in its invoices is `prestige_garden`'s: this app keeps every invoice's XML and its `DodatkowyOpis` pairs, and calls the hook `ksef_invoice_stored` once a KSeF Invoice is stored, for prestige_garden to read what it wants (ROADMAP.md, phase 3). The shop's payments are polish_payments', and so are the shop's Sales Invoices and their fiscal receipts (it prints them through `posnet_connector`): this app knows no printer and keeps no fiscal state.
- **One KSeF Connection per Company** (named by it), as a KSeF context is a NIP: enabled, environment (DEMO, pre-production, or PROD), the NIP (the Company's `tax_id`), the KSeF token (Password field) with its reference and expiry read from it, where the pull got to (`sync_from`, `synced_up_to`, the last run's message), whether to draft Purchase Invoices and on which input VAT account, and the **Suppliers** table. Provider configuration lives there, never in code or site config. Test Connection authenticates and reads the token's `validTo`; Fetch Now queues a pull. `notify_expiring_tokens` (daily) warns the System and Accounts Managers from 30 days before the token expires.
- **The client** (`client.py`) is the library [`ksef2`](https://github.com/stacking-hq/ksef2) (pinned exactly in `pyproject.toml`: it allows breaking changes in minor releases, so read its changelog before each bump), inside the app's own `httpx.Client`; every HTTP call of the app is `httpx`'s. ksef2 authenticates with the KSeF token only (challenge, encrypted token, polling, redeem), never by certificate: the company signs XAdES only through an externally authenticated proxy, so the app holds no private key, and a person makes a new token each year. ksef2 refreshes the access token, and retries on 429 (after `Retry-After`), 502 to 504 and dropped connections; a 429 asking to wait longer than a run waits raises `KSeFRateLimited`. What is the app's, around it: `KSeFTransport` refuses a test that didn't mock KSeF (and PROD under any test), and keeps failed calls (all of them with Log All Requests) as Integration Requests (service "KSeF", `frappe.deferred_insert`), with tokens and invoice XML redacted; the tokens are kept in Redis, as ksef2's resume state, while the refresh token lasts, and a sign-in KSeF no longer takes is made again once; ksef2's errors become `KSeFError`s; and the pull reads KSeF's answers as dicts, through ksef2's raw endpoints (`ksef2.raw`), checked against the API's schema all the same. Sending (phase 4) builds on ksef2's sessions and FA(3) builder.
- **The pull** (`pull.py`, hourly on `long`, one job per connection, deduplicated) asks `query/metadata` for `Subject2` by `PermanentStorage`, oldest first, in windows of 90 days restricted to KSeF's high-water mark, and downloads each invoice it hasn't got. It keeps an hourly budget of queries and downloads per environment and NIP in Redis, under KSeF's limits, and stops when it is spent. Each invoice is stored and committed on its own, and `synced_up_to` moves to it, so a run that stops anywhere carries on next time; one that fails is rolled back, and the run stops there, logged.
- **One registry: the KSeF number.** A KSeF Invoice is named by it, and a Purchase Invoice carries it (`ksef_number`, a custom field; only one not cancelled may). A pull stores only what it hasn't got, so every run is idempotent; a Purchase Invoice made by hand is linked by Supplier and `bill_no`, not made again. Cancelling or deleting the Purchase Invoice makes its KSeF Invoice New again.
- **The XML is the original** (`store.py`, `invoice_xml.py`). It is stored unchanged with each KSeF Invoice (a private File, with its SHA-256 checked against KSeF's), and parsed into fields, lines, VAT by rate, payment and Extra Data (`DodatkowyOpis`). Parse by namespace with `lxml` (no entities, no network), never assuming an optional element is there; what isn't parsed today can be read from the XML later, or with Parse Again. An invoice that can't be read (or not FA(3), or not the company's, or whose hash differs) is stored and Needs Review, with the reason, never dropped. Its print format shows it as the accountant reads invoices.
- **The Suppliers table decides what is drafted** (user's decision). Every invoice is stored as a KSeF Invoice; each seller the pull meets is added to the connection's Suppliers table, unticked, prefilled with the Supplier when exactly one has that NIP as its `tax_id`. A person picks or creates the Supplier and ticks Import: only then are its invoices drafted, those already stored included (`draft_for_seller`). A KSeF Invoice can be Ignored (with a reason) and restored.
- **Draft Purchase Invoices only** (`purchase_invoice.py`): the accountant submits. Nothing is matched by guess: the Supplier by the Suppliers table, an Item by the supplier's code (Item Supplier's part number) or a unique GTIN, or picked by a person on the KSeF Invoice's line (and remembered), a Purchase Order by the order number the invoice gives. A line without an Item makes the invoice Needs Review. `bill_date` is the issue date, the posting date when KSeF received the invoice, the due date the invoice's. VAT is one Actual row per rate, the invoice's own amounts. Only VAT and UPR invoices are drafted; corrections and advances are Needs Review for now. Totals that differ, and a seller's bank account that isn't the Supplier's or is off the VAT white list (`white_list.py`), are said on both documents; split payment (MPP) is ticked on the Purchase Invoice.
- **No TEST.** KSeF's TEST environment (shared with every integrator, self-signed sign-in) was used once, to try the whole flow, and then removed (user's decision): the app, its tests and its tools reach DEMO and PROD only. `tests/data/` keeps the invoices TEST gave, as recorded files.
- **Live tests** (`tests/live/`, `development/CLAUDE.md`'s convention): `test_ksef_demo.py` takes the company's DEMO token, lists and downloads an invoice and checks its hash, and pulls the last 30 days, all read-only; `test_white_list.py` asks the real VAT white list. The client refuses PROD under any test.

### Planned

- **Sending** (phase 4) is not built without the accountant. Every submitted Sales Invoice is sent, with or without the buyer's NIP, with no check of this app's: a consumer's invoice is submitted only once polish_payments has printed its fiscal receipt. A per-Company switch, "Send to KSeF" (`send_to_ksef`), is off until the old finance program is retired; off is off (nothing submitted while it was off, nor anything still waiting when it goes off, is sent later), and it goes on only while polish_payments' own switch is on (a soft check). Every submitted Sales Invoice gets a `ksef_status` (Skipped while the switch is off), so one missed by mistake shows. No offline mode: an invoice waits for KSeF to be back. One KSeF rejects is flagged, and staff fix it and send it again. Polish law has no cancelled invoice: every change to an accepted invoice, a refund or a sale undone included, goes to KSeF as a correction (`KOR`), to 0 zł if need be. Whether an invoice may be cancelled (and amended) is its `ksef_status`'s to say, not its docstatus's: yes while Skipped or Rejected, never once Accepted, and not while Pending. This app emails the invoice to the customer, once accepted, with its KSeF number and QR code. Built in order: the fields and the switch, the XML, sending on DEMO, emailing (ROADMAP.md).

## Gotchas

- **Never a production token outside PROD**, and never KSeF's TEST environment (shared with every integrator; not supported). DEMO's token is the company's: it lives in `development/live-tests.env` and the GitHub Environment `live` only.
- KSeF 2.0's documentation is the Ministry's `https://github.com/CIRFMF/ksef-api` (Polish; it was `ksef-docs`, which redirects there), with its OpenAPI spec (`open-api.json`). Community mirrors and SDKs lag it: the Ministry's is the source of truth, and the API changes (its `api-changelog.md`).
- Incremental pulls use `dateType` `PermanentStorage` (when KSeF stored the invoice), not `Issue` or `Invoicing`, which can miss invoices sent late.
- Tests never reach KSeF: they mock the client (`tests/test_pull.py`'s FakeClient), or give it an `httpx.MockTransport` (`KSeFClient(..., transport=)`, `tests/test_client.py`'s FakeKSeF, with `time.sleep` patched, as ksef2 waits with it), and the client refuses a real request under `frappe.in_test`, unless a live test (`frappe.flags.live_test`) makes it. A mocked answer must be complete: ksef2 checks every answer against the API's schema. Tests that log errors patch `frappe.log_error` (the Error Log outlives the rollback). Code that commits (`pull.py`, `purchase_invoice.py`) does so through a module-level `commit`, which tests patch. Test data is real invoices from KSeF's TEST, recorded in `tests/data/`; a site that has the same KSeF numbers stored has them set aside in the test (`clear_stored_invoices`); `tests/fixtures.py` makes a company of its own, and CI's site runs its `setup_site`.
- **A test module inside a doctype's folder needs `IGNORE_TEST_RECORD_DEPENDENCIES`** (as `test_ksef_connection.py` has), else Frappe makes, and commits, ERPNext's whole set of test records for the doctype's links: test companies, users, accounting dimensions, even the System Settings' time zone. It did once, to the dev site. Put tests in `ksef_bridge/tests/` where you can.
- ksef2 asks KSeF for errors as Problem Details; KSeF answers some in its old format (`exception.exceptionDetailList`) all the same, which ksef2 reads too. ksef2 says why KSeF refused an authentication by the status's description only, so `KSeFClient.last_status` adds its details ("Token poza okresem ważności"). The high-water mark lags: a pull just after an invoice is sent may not see it yet.
- Frappe 16's `IntegrationTestCase` rolls back once a test class is done, not after each test. Never import `erpnext.tests.utils`: it commits ERPNext's whole set of test records.
- Don't hand-edit inside a doctype's auto-generated `DF` types block: export it with `TypeExporter(frappe.get_doc("DocType", name)).export_types()` (`frappe.types.exporter`) and let ruff format it. Custom fields on ERPNext's doctypes go in `custom_fields.py`, made on install and after every migrate, not in fixtures.
