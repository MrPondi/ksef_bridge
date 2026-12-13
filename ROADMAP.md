# Roadmap

The plan of `ksef_bridge`, by phase. Nothing is built yet. Each entry says why it matters and where to start. Remove an entry in the commit that does it, and move its design into CLAUDE.md's Architecture.

## What it is for

KSeF (Krajowy System e-Faktur, the Ministry of Finance's National e-Invoice System) is where Polish VAT invoices between businesses are issued and received since 2026 (KSeF 2.0; mandatory to receive from 1 February 2026, to issue from 1 February or 1 April 2026 by size, the smallest from 2027: check the dates that apply with the accountant). Every invoice a supplier issues to the company is in KSeF, as FA(3) XML, with a KSeF number of its own.

This app reads the company's **incoming invoices** (the company as the buyer, KSeF's `Subject2`) and brings them into ERPNext: first as records of what KSeF holds, then as draft Purchase Invoices for the accountant. **Sending** the company's own invoices to KSeF is planned only (phase 4): it needs much testing and the accountant's decisions first.

It is a separate app from `polish_payments` on purpose: purchase invoices, not the shop's payments; it needs ERPNext only, not woocommerce_conduit, so it suits any Polish ERPNext company; and invoicing with legal effect is released and tested on its own. Supplier-specific data is `prestige_garden`'s, not this app's (phase 3).

## The KSeF API, as read so far

From the Ministry's documentation (`https://github.com/CIRFMF/ksef-docs`, with `open-api.json`; the OpenAPI pages are at `https://api-test.ksef.mf.gov.pl/docs/v2`). Not yet tried against the API: check each call on TEST before relying on it.

- **Environments:** TEST `https://api-test.ksef.mf.gov.pl` (release candidates; self-signed certificates allowed, data shared with other integrators: random NIPs only, never real data), DEMO `https://api-demo.ksef.mf.gov.pl` (pre-production), PROD `https://api.ksef.mf.gov.pl` (legal effect). Paths below are under `/v2` (check: the docs write them without it).
- **Authentication with a KSeF token:** `POST /auth/challenge` (a `challenge` and its `timestamp`, valid 10 minutes) → `POST /auth/ksef-token` with the `challenge`, `contextIdentifier` `{type: "Nip", value: <NIP>}` and `encryptedToken`: `{token}|{timestamp in ms}` encrypted RSA-OAEP (SHA-256, MGF1) with the Ministry's public key, Base64 → a temporary `authenticationToken` and a `referenceNumber` → poll `GET /auth/{referenceNumber}` (Bearer `authenticationToken`) until done → `POST /auth/token/redeem` (once only; again is 400) → an `accessToken` (a dozen-odd minutes, `exp` in the JWT) and a `refreshToken` (up to 7 days) → `POST /auth/token/refresh` (Bearer `refreshToken`) for a new `accessToken`.
- **The Ministry's public keys:** `GET /security/public-key-certificates`; take the certificate whose `usage` has `KsefTokenEncryption` (tokens) or `SymmetricKeyEncryption` (AES keys of exports and sessions), valid now, the latest `validFrom`. Error 21470 (unknown or revoked key): read the list again and retry.
- **KSeF tokens** are made in the company's context (its NIP) with fixed permissions: this app needs `InvoiceRead` only, until sending (`InvoiceWrite`). The first one needs an XAdES signature (qualified signature or seal, the trusted profile, a KSeF certificate) or the Węzeł Krajowy login once; then the Ministry's taxpayer app, or `POST /tokens/rev2`. A token can be revoked (`DELETE /tokens/{referenceNumber}`). Since API 2.10 (rev2 on PROD from 1 January 2027) a token has a validity period: `validTo` 90 days after `validFrom` by default, at most 365; using it after that fails with status 450. A token made in a session that a token itself authenticated is `AwaitingApproval` until someone approves it with a signature (`POST /tokens/{referenceNumber}/approve`, within 24 hours), so the app cannot renew its own token unattended. The old `POST /tokens`, `GET /tokens` and `GET /tokens/{referenceNumber}` are deprecated and go on 30 September 2027; `GET /auth/{referenceNumber}` gives way to `GET /auth/rev2/{referenceNumber}` by 15 June 2027. Limit: 100 live tokens per context.
- **Listing invoices:** `POST /invoices/query/metadata` (`pageOffset`, `pageSize`, `sortOrder`), filters `subjectType` (`Subject1` seller, `Subject2` buyer, `Subject3` third party, authorised subject) and `dateRange` (`from`, `to`, `dateType`: `Issue`, `Invoicing`, `PermanentStorage`). Each record is an `InvoiceMetadata` (KSeF number, the invoice's number, dates, the seller, amounts, currency, form code: read a real answer for the exact fields).
- **One invoice:** `GET /invoices/ksef/{ksefNumber}` gives its XML.
- **Exports, for incremental sync:** `POST /invoices/exports` (async; at most 20 an hour, shared by all subject types; at least 15 minutes apart per subject type), status `GET /invoices/exports/{referenceNumber}`: an AES-256 encrypted ZIP in parts (the key and IV are ours, sent encrypted with the Ministry's `SymmetricKeyEncryption` key), holding the XMLs and `_metadata.json`. The docs' incremental sync uses `dateType` `PermanentStorage` only (`Issue` or `Invoicing` can miss invoices), with `restrictToPermanentStorageHwmDate`; the package says `PermanentStorageHwmDate`, `IsTruncated` and `LastPermanentStorageDate`, and the next window starts at `LastPermanentStorageDate` when truncated, else at `PermanentStorageHwmDate`. Duplicates are dropped by KSeF number.
- **Limits:** 429 with `Retry-After` past them. The figures are in `limity/limity.md`: read before choosing how often to ask.

## Phase 0: foundations

- **KSeF Settings per company.** A KSeF context is a NIP, so one record per Company (a `KSeF Connection`, named after the Company), not one Single: `enabled`, the environment (TEST, DEMO, PROD), the NIP (the Company's `tax_id`, without `PL`), the KSeF token (Password field, read with `get_password`) and its `validTo`, the sync's state (where the last window ended). Provider configuration lives here, never in code or site config. The company's NIP on the dev site is `PL9542873568`, Prestige Garden.
- **The client** (`client.py`): the authentication above, the access token kept in Redis until shortly before its `exp` and refreshed with the refresh token, made again from the KSeF token when that fails; retries on 429 (honouring `Retry-After`), 5xx and dropped connections; failed calls (all of them while Log All Requests is ticked) kept as Integration Requests (service "KSeF", written with `frappe.deferred_insert`, as polish_payments does). It refuses a real request under `frappe.in_test`: tests mock it. Whether to write it or use a library is an Open question below.
- **A Test Connection button** on the KSeF Connection: authenticates and says so.
- **The KSeF token, renewed yearly by a person.** Decided: the app authenticates with a KSeF token only, never by certificate. The company signs XAdES only through a proxy that is authenticated outside ERPNext, and no one here holds the private key. Once a year, someone signs in through that proxy (the Ministry's taxpayer app, or `POST /tokens/rev2` in a signed session, so the token needs no approval). They make a token with `InvoiceRead` and `validTo` 365 days on, paste it into the KSeF Connection, and revoke the old one. Old and new tokens are valid independently, so the new one can go in before the old one lapses. The KSeF Connection warns (a notification and an email to the System Managers) from 30 days before `validTo`, and the Test Connection button shows it. Read `validTo` from `GET /tokens/rev2/{referenceNumber}`, or from the token's own `|exp-YYYYMMDD` part if a real token has one. A token for TEST needs no proxy: TEST accepts self-signed certificates, so a script can make one for a random NIP.
- **CI:** `.github/workflows/ci.yml` is polish_payments' without conduit. Its "Find tests" step fails until the first test exists. Tests that make Purchase Invoices need a site whose setup wizard is done: polish_payments runs conduit's `setup_site`; this app needs one of its own, or ERPNext's setup wizard, without depending on conduit.

## Phase 1: incoming invoices into ERPNext as KSeF Invoices

- **A KSeF Invoice** per invoice received, named by its **KSeF number** (unique: the registry, as polish_payments' `reference_no`; a pull books nothing it has). Made only by code (`in_create`). It keeps:
  - what the metadata and the XML say: the invoice's number, issue date, the date KSeF stored it, the type (`VAT`, `KOR`, `ZAL`, `ROZ`, `UPR`, `KOR_ZAL`, `KOR_ROZ`), the seller's NIP and name, the buyer's NIP (the Company), currency, net, VAT and gross, the payment terms and the seller's bank account, and for a correction the KSeF number of the invoice it corrects;
  - its lines, in a child table (name, quantity, unit, net price, VAT rate, the seller's code for the item, GTIN when given);
  - **the extra data**: every `DodatkowyOpis` pair (`Klucz`, `Wartosc`, and its line number when it is a line's), in a child table of its own, so a supplier's own fields can be read without the XML (phase 3);
  - **the XML itself, unchanged**, as a private File attached to it, with its hash: the legal original. Anything not parsed today can be read from it later.
  - a status: New, Purchase Invoice drafted, Linked (to a Purchase Invoice made by hand), Ignored (with a reason), Needs Review (with the reason).
- **The pull**, scheduled, and a Fetch Now button on the KSeF Connection: `Subject2`, `dateType` `PermanentStorage`, from where the last run ended. Start with `query/metadata` and a `GET` per new invoice (no package encryption; enough for a few dozen invoices a day); move to exports if the volume or the limits ask for it. Windows overlap a little and the KSeF number deduplicates, so a run again is harmless, as polish_payments' imports are. Jobs on `long`, `job_id` + `deduplicate`; each invoice committed once stored, one that fails rolled back and logged.
- **Parsing FA(3)** with `lxml` (Frappe has it), by its namespace: never assume the order of elements or that an optional one is there. An invoice of another form code (an older FA(2) one, kept until its storage ends) is stored with its XML and Needs Review.
- **A readable view:** a print format of the KSeF Invoice (seller, buyer, lines, VAT summary, payment), as the accountant reads invoices, not XML. The Ministry publishes a visualisation of FA(3) (an XSL stylesheet); using it instead is worth a look.
- **Testing on TEST:** two random NIPs: one sends invoices (`POST /sessions/online`) to the other, whose pull reads them. That is also the start of phase 4's sending.

## Phase 2: draft Purchase Invoices

Decided with the accountant before it is built (Open questions).

- **The Supplier** by NIP (`Supplier.tax_id`, compared without `PL`, spaces and dashes). An unknown seller is Needs Review, or a Supplier made from the invoice's `Podmiot1`, as the accountant prefers.
- **A draft Purchase Invoice** from a KSeF Invoice: `bill_no` the invoice's number, `bill_date` its issue date, the due date from its payment terms, the lines' items by the seller's code (Item Supplier's `supplier_part_no`), else a default expense item for the supplier, the VAT by each line's rate into the company's purchase tax template, and a custom field `ksef_number` (read-only, no-copy, in `custom_fields.py`). Drafts only: the accountant submits.
- **A Purchase Invoice made by hand** is linked, not duplicated: one of the Supplier with that `bill_no` gets the KSeF number written into it, and the KSeF Invoice is Linked.
- **Corrections** (`KOR`): a debit note (`is_return`) against the Purchase Invoice of the invoice corrected, found by its KSeF number.
- **Purchase Orders and Receipts:** the invoice's order number (`WarunkiTransakcji`, `Zamowienia`), when the supplier fills it in, finds the Purchase Order; else nothing is linked by guess.
- **The seller's bank account:** a payment to an account other than the Supplier's known one, or one off the VAT white list (`wl-api.mf.gov.pl`, free, no key), is flagged before the invoice is paid; split payment (`P_18A`, MPP) is carried to the Purchase Invoice.

## Phase 3: one supplier's extra data (in prestige_garden)

A supplier puts data of its own into its invoices, which `prestige_garden` keeps. `ksef_bridge` knows no supplier: it keeps every invoice's `DodatkowyOpis` pairs and the XML (phase 1), and calls a hook once a KSeF Invoice is stored, which `prestige_garden` implements:

- ksef_bridge: a hook `ksef_invoice_stored` in `hooks.py` (`frappe.get_hooks`), called with the KSeF Invoice after insert, each implementation inside a savepoint so one that fails is logged and leaves the invoice stored. Plain `doc_events` on KSeF Invoice would do too; a named hook says what it promises.
- prestige_garden: for the supplier's NIP, reads its fields from the extra rows (or from the XML, if they are elsewhere: `Zalacznik`, a line's description), and keeps them in a doctype or custom fields of its own; from the KSeF Invoice, and later the Purchase Invoice and its Items. Which supplier, which data, and where it goes: Open questions.

## Phase 4: sending the company's invoices to KSeF (plan only)

Not built until tested at length and agreed with the accountant.

The company's invoices are sent to KSeF today by the finance program that has kept its books for a while. The company has been moving off it one feature at a time, and invoicing from ERPNext is the last: once ERPNext sends its own invoices to KSeF, that program is retired. So this phase is where the app is headed, not an extra; it is planned only because a mistake in it has legal weight. Until it is done, the old program keeps sending, and nothing here may send the same invoice a second time.

### Fiscal receipts, before sending

Every sale to a buyer without a NIP is registered on the fiscal printer (a receipt) before its invoice exists in law. A consumer invoice is never issued without a receipt before it. Decided by the user:

- **Which invoices.** Every Sales Invoice without the buyer's NIP is printed: no exceptions. A return or correction (`is_return`, a refund to zero included) never goes through the printer.
- **Commercial invoices are untouched.** An invoice with the buyer's NIP is never printed, as a B2B sale is documented by its KSeF invoice. It is submitted the usual way and sent to KSeF with no fiscal step, check or wait.
- **Drafts until printed.** Sales Invoices are made automatically, as drafts. One without a NIP stays a draft, `fiscal_status` Pending, until it is submitted. Nothing prints on its own, on save or on a schedule.
- **Submitting prints.** Submitting a Pending invoice prints its receipt, and the invoice is submitted only if the receipt prints. Staff submit whenever they like, with the printer on:
  - **one invoice** with the form's Submit;
  - **many** with the list's Actions → Submit. Frappe submits fewer than 20 inside the request, and up to 500 in a background job (`short` queue, 1000 s timeout). Each invoice is committed on its own, and one that fails is rolled back alone while the rest carry on. Sales Invoice isn't `queue_in_background`, so `doc.submit()` runs this app's hooks directly.

  There is no button of this app's own for printing.
- **The Sales Invoice is the only record** (decided): its fiscal state is on the invoice itself, in no other doctype, as the invoice may not properly exist without its receipt. The fields are custom fields in `custom_fields.py`, read-only and no-copy:
  - `fiscal_status`: Not Required (the buyer has a NIP, or a return), Pending, Printed, Uncertain or Failed;
  - the receipt's number, the printer's unique number, when it was printed, and the last message, including the printer's error;
  - the exchange with the printer at the last attempt, as the connector logged it (a long text field: the log is on the invoice too).
- **How Submit prints, exactly once.** The printing happens inside the submit's own transaction, so a rollback must not lose a receipt that was printed:
  - `before_submit` sets the posting date to today, so the invoice's dates are the receipt's. On a draft that is already Printed (below), it takes the receipt's date and number instead, and nothing prints.
  - `on_submit` prints last, after ERPNext's own `on_submit` has made the GL and stock entries, so most failures happen before anything prints. Just before printing, it sets a marker in Redis (`frappe.cache`) that no DB rollback undoes.
  - **The receipt prints:** its fields are written on the invoice in the same transaction. A `frappe.db.after_rollback` callback (Frappe 16: it runs after a full rollback, in a fresh transaction) is queued with them. If anything after the print fails, the rollback undoes the submit, and the callback writes the same fields onto the draft and commits. The invoice is then a draft with `fiscal_status` Printed. The next Submit doesn't print it again, and its lines and totals can no longer change. Both the form's Submit and the bulk loop roll back in full, not to a savepoint, so the callback runs.
  - **The printer fails:** `on_submit` throws, and the submit rolls back. For Refused or Uncertain, the `after_rollback` callback writes the status and the printer's reason onto the draft. Offline changes nothing, as the invoice simply stays Pending.
  - **The process is killed** between the print and the commit (a gunicorn or job timeout, a crash): no callback runs. The Redis marker is what's left, and the next Submit finds "printing began, no receipt on the invoice". The invoice becomes Uncertain, never printed again on a guess.
  - The marker is cleared after the commit (`after_commit`). Redis outliving a few seconds is enough, as the marker only matters in that window.
- **The printer being off is normal**, an info and not an error: "The fiscal printer is offline: the invoice was not submitted."
  - The first Offline is remembered for a minute or two, so the rest of a bulk Submit fail at once rather than each waiting for a connection timeout.
  - Frappe's bulk loop writes its own "Bulk action failed" Error Log for each invoice that fails. That can't be turned off without patching Frappe, so a bulk Submit with the printer off leaves one Error Log per invoice.
- **One connection.** The printer takes one connection at a time, so every print takes one lock. A Submit that finds the printer busy waits a few seconds, then says so.
- **The clock.** Before printing, check that the printer's clock agrees with the server's, as the invoice takes the receipt's date. A submit that runs past midnight between the two dates throws, and the next Submit uses the receipt's date.
- **This app owns the rule and the state; a connector app talks to the printer.** `posnet_connector` (an app of its own, for the shop's Posnet Temo Online, below) implements the hook `ksef_fiscal_printer`. This app knows no printer, as it knows no supplier. With no connector installed, a Pending invoice can't be submitted.
- **Where the printer is.** The old finance program does the printing today, through InsERT's Menedżer Urządzeń Zewnętrznych. ERPNext reaches the printer by IP, as it runs on the same network.
- **The hook** takes one invoice at a time, as plain data: the lines (name, quantity, gross unit price, gross amount, VAT rate %, discount), the payments (Mode of Payment, amount), and the total. It answers with one of four outcomes:
  - **Printed**, with the receipt's number and the printer's unique number;
  - **Offline**: it couldn't connect, so nothing was sent;
  - **Refused**: the printer rejected the receipt and cancelled it, with the printer's code and message, so nothing was printed;
  - **Uncertain**: the connection was lost after the receipt began, and its outcome couldn't be read back.
- **A dropped connection is retried; an unreachable printer isn't.**
  - Before a receipt begins, a failed connection or an unanswered status query means Offline.
  - Once a receipt has begun, the connector reconnects a few times within a minute and reads the outcome from the printer.
  - Only if that fails is the invoice Uncertain. A person then settles it on the invoice (Mark as Printed with the receipt's number, or Back to Pending). It is never printed again on its own.
- **Totals and names:**
  - The receipt's gross total must equal the invoice's grand total to the grosz.
  - The printer computes VAT per rate over the whole receipt, so its VAT may differ from ERPNext's by a grosz.
  - Line names are the item's name, at most 40 characters, and stable: the printer refuses a name it sold before at another VAT rate.
- **Then KSeF.** Once submitted, a consumer's invoice is sent to KSeF like any other (decided), with the buyer as `BrakID` (no identifier) in FA(3)'s `Podmiot2`.
- **Tests** use a fake connector, so this app's tests never need a printer. They cover each path: a failure after the print, with the `after_rollback` callback; a killed process, with the marker; Offline in a bulk Submit.

### posnet_connector

The printer's side is the app [posnet_connector](https://github.com/MrPondi/posnet_connector) (on this bench, `../posnet_connector`): it implements `ksef_fiscal_printer` for the shop's Posnet Temo Online, over its POSNET protocol on TCP. Its ROADMAP.md holds the protocol as read so far and its plan. Change the hook's contract (above) in both apps together.

### Sending

- A submitted Sales Invoice made into FA(3) XML (seller, buyer, lines, VAT by rate, payment, the advance invoices it settles), checked against the Ministry's XSD before it is sent.
- Sent in an online session (`POST /sessions/online`: the invoice AES-256 encrypted, the key encrypted with the Ministry's `SymmetricKeyEncryption` key), its KSeF number and the UPO (official receipt) kept on the Sales Invoice; refused ones kept with KSeF's reasons.
- The printed invoice carries its KSeF number and the QR code ("KOD I") that verifies it; an invoice issued offline (offline24, a KSeF outage, an emergency) carries the second code ("KOD II", signed with a KSeF certificate) and is sent later.
- Corrections, advance invoices (faktura zaliczkowa, polish_payments' "Advance invoice when paid") and their final invoice. Invoices to consumers (B2C) are sent too (decided), each once its receipt is printed and it is submitted.
- The shop's invoices come from WooCommerce orders through conduit's Order Import: who issues the invoice, ERPNext or the shop, is the accountant's and the shop's question.

## Later

- **The company's own invoices, sent by the old finance program** (`Subject1`): until phase 4, pulling them would keep a KSeF Invoice of each sale too, and give an ERPNext Sales Invoice its KSeF number where one matches (by the invoice's number). Worth it if Sales Invoices are kept in ERPNext before phase 4; it is also the handover: the last invoice the old program sent is where ERPNext's numbering takes over. Read-only: it never sends.
- **Invoices as a third party** (`Subject3`: the company as payer, or another role on the invoice). Rare; once a day is enough, as the docs suggest.
- **Exports instead of queries** (phase 1), when the volume asks for it.
- **Certificate authentication** (KSeF certificates, XAdES): set aside, as the app would need a private key of its own (see the KSeF token in phase 0). Reconsider it if the yearly token becomes a burden, or for phase 4's `Offline` certificate (QR code II). A KSeF certificate of type `Authentication` (EC P-256 recommended, or RSA 2048) is requested by someone signed in with XAdES (`/certificates/enrollments`, never in a token session). From 1 January 2027 on PROD it can be limited to one context (`OU=nip-…` in the CSR). The app would then sign the `AuthTokenRequest` (enveloped XAdES, `/auth/xades-signature`) with that key. KSeF checks its own certificates at once, without the OCSP/CRL wait that qualified ones have.

## Open questions

- **Write the client, or use a library?** PyPI has community KSeF 2.0 clients (`ksef2`, FA(3) and sync/async, Python 3.12+; `ksef-client`, with a CLI). Not the Ministry's (its clients are C# and Java). The calls phase 1 needs are few: authentication, query, download, with `requests` and `cryptography` (both Frappe's). Writing them fits the house style (Integration Requests, retries, the in-test guard) and adds no fast-moving dependency to pin; a library saves the encryption and the exports' packages, and later the sending. The lean: write phase 1's calls; look at the libraries again for phase 4. Note PyPI has a package named `ksef`: hence the app's name.
- **Leaving the old finance program** (it sends the company's invoices to KSeF today; ERPNext's invoicing retires it, phase 4): which invoice types it issues (corrections, advances, B2C), its numbering series (ERPNext's must carry on without a gap or a clash), whether it also keeps the incoming invoices (so phase 1 runs beside it for a while and the two are compared), and what of its history is to be brought into ERPNext. Ask the accountant, with a cut-over date.
- **Phase 2, for the accountant:** a Supplier made from an unknown seller, or a person first? Which expense accounts and items by default? Draft only, or submitted for some suppliers? Which posting date (issue date, receipt in KSeF)?
- **Fiscal receipts, for the accountant:**
  - How soon after a sale (its payment) must the receipt be printed, when the printer is turned on only now and then? The daily report is due for each day with sales.
  - Returns never go through the printer (decided): where is the register of returns kept, which lowers the printer's turnover?
- **Phase 3:** which supplier (its NIP), which of its data, where in its invoices (`DodatkowyOpis`?), and what prestige_garden does with it. A real invoice of that supplier's from KSeF answers most of it.
