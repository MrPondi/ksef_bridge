# Roadmap

The plan of `ksef_bridge`, by phase, with what is still to build. Phases 0 to 2 (the KSeF Connection, the pull into KSeF Invoices, draft Purchase Invoices) and the hook of phase 3 are built: CLAUDE.md's Architecture describes them. Each entry here says why it matters and where to start. Remove an entry in the commit that does it, and move its design into CLAUDE.md's Architecture.

## What it is for

KSeF (Krajowy System e-Faktur, the Ministry of Finance's National e-Invoice System) is where Polish VAT invoices between businesses are issued and received since 2026 (KSeF 2.0; mandatory to receive from 1 February 2026, to issue from 1 February or 1 April 2026 by size, the smallest from 2027: check the dates that apply with the accountant). Every invoice a supplier issues to the company is in KSeF, as FA(3) XML, with a KSeF number of its own.

This app reads the company's **incoming invoices** (the company as the buyer, KSeF's `Subject2`) and brings them into ERPNext: first as records of what KSeF holds, then as draft Purchase Invoices for the accountant. **Sending** the company's own invoices to KSeF is planned only (phase 4): it needs much testing and the accountant's decisions first.

It is a separate app from `polish_payments` on purpose: purchase invoices, not the shop's payments; it needs ERPNext only, not woocommerce_conduit, so it suits any Polish ERPNext company; and invoicing with legal effect is released and tested on its own. Supplier-specific data is `prestige_garden`'s, not this app's (phase 3).

## The KSeF API, as used

From the Ministry's documentation (`https://github.com/CIRFMF/ksef-docs`, with `open-api.json`; the OpenAPI pages are at `https://api-test.ksef.mf.gov.pl/docs/v2`). Every call below the app makes was tried on KSeF's TEST environment in December 2026, before the app stopped reaching TEST; the live tests (`tests/live`) try them on DEMO. Recheck the `api-changelog.md` before relying on the rest.

- **Environments:** TEST `https://api-test.ksef.mf.gov.pl/v2` (release candidates; self-signed certificates allowed, data shared with other integrators; not supported by the app), DEMO `https://api-demo.ksef.mf.gov.pl/v2` (pre-production), PROD `https://api.ksef.mf.gov.pl/v2` (legal effect).
- **Authentication with a KSeF token** (`client.py`): `POST /auth/challenge` → `POST /auth/ksef-token` with the `challenge`, `contextIdentifier` `{type: "Nip", value}`, `encryptedToken` (`{token}|{timestamp in ms}`, RSA-OAEP SHA-256 with the Ministry's `KsefTokenEncryption` key, Base64) and that key's `publicKeyId` (recommended; error 21470 means an unknown key: read the keys again and retry) → poll `GET /auth/rev2/{referenceNumber}` (status 100 in progress, 200 done; `GET /auth/{referenceNumber}` goes on 15 June 2027, and the client falls back to it only while rev2 is missing) → `POST /auth/token/redeem` (once only) → an access token and a refresh token, each with `validUntil` → `POST /auth/token/refresh`.
- **KSeF tokens** look like `{referenceNumber}|nip-{NIP}|…|{64 hex}`, sometimes with `exp-{YYYYMMDD}`; the app reads the reference and the NIP from it, and `validTo` from `GET /tokens/rev2/{referenceNumber}` (on PROD only from 1 January 2027; the Test Connection button reads it), else from the token's own `exp-YYYYMMDD` part when it has one. `validTo` is 90 days after `validFrom` by default, at most 365; a token past it fails with status 450. A token made in a session a token authenticated is `AwaitingApproval` until approved with a signature, so the app cannot renew its own token. The old `/tokens` endpoints go on 30 September 2027. At most 100 live tokens per context.
- **Listing invoices:** `POST /invoices/query/metadata` (`pageOffset`, `pageSize` at most 250, `sortOrder`), filters `subjectType` (`Subject1` seller, `Subject2` buyer, `Subject3` third party, `SubjectAuthorized`) and `dateRange` (`from`, `to`, `dateType` `PermanentStorage`, at most 3 months), with `restrictToPermanentStorageHwmDate`. The answer gives `hasMore`, `isTruncated` (past 10,000 records: carry on from the last record's date) and `permanentStorageHwmDate`. The high-water mark lags the newest invoices by minutes, so an invoice stored just now comes in the next run.
- **One invoice:** `GET /invoices/ksef/{ksefNumber}` gives its XML, and the headers `x-ms-meta-hash` (SHA-256, Base64), `-acquisition-date` and `-permanent-storage-date`.
- **Errors** come as `{"exception": {"exceptionDetailList": [...]}}`, or `{"status": ...}` on 429; `X-Error-Format: problem-details` asks for RFC 7807. 429 gives `Retry-After`.
- **Limits** (`limity/limity-api.md`, the same on PROD and DEMO): metadata queries 20 an hour and 16 a minute, invoice downloads 64 an hour and 16 a minute. `pull.py` keeps under them with an hourly budget in Redis.
- **Exports** (`POST /invoices/exports`, an AES-256 encrypted ZIP of XMLs and `_metadata.json`; at most 20 an hour) are not used: queries and downloads suffice for a few dozen invoices a day. See Later.

## Follow-ups of phases 0 to 2

- **A DEMO token for the live tests.** `tests/live/test_ksef_demo.py` is skipped until there is one: someone with the company's signature signs in to DEMO (the Ministry's taxpayer app, DEMO environment), makes a KSeF token with `InvoiceRead`, and puts it, with the NIP, in `development/live-tests.env` and the GitHub Environment `live` (`KSEF_DEMO_NIP`, `KSEF_DEMO_TOKEN`). It expires: renew it with PROD's.
- **Corrections, advance invoices and their settlements** (`KOR`, `ZAL`, `ROZ`, `KOR_ZAL`, `KOR_ROZ`) are stored and parsed, but not drafted: they are Needs Review, for a person. A correction would be a debit note (`is_return`, `return_against`) against the Purchase Invoice of the invoice it corrects (`corrected_ksef_number`), from the lines after the correction minus those before (`before_correction`); the accountant decides how advances are booked. Start in `purchase_invoice.py`'s `DRAFTABLE_TYPES`.
- **Rounding of a line's rate.** A line's rate is its net amount divided by its quantity, so a quantity like 3 can make the draft's net differ from the invoice's by a grosz; `check_totals` then comments on it. Worth fixing, if it happens with real suppliers, with a line discount or a rounding row.
- **Remembering an Item for a line without a code.** A picked Item is remembered on the Item (Item Supplier's part number) only when the line gives the seller's code; a seller without codes is picked again on every invoice. A match by description, per supplier, is a guess: only with the accountant's say.
- **Tests of a cancelled or amended Purchase Invoice.** Cancelling or deleting a drafted Purchase Invoice makes its KSeF Invoice New again (`release_ksef_invoice`); an amendment carries the `ksef_number` (Frappe copies no_copy fields when amending) and links it back on save (`link_ksef_invoice`). Neither has a test yet.
- **The supplier's payment terms.** The draft sets `due_date` from the invoice. A Supplier with a Payment Terms Template may give the draft a schedule of its own instead: try it, and ask the accountant whether the template or the invoice wins.
- **A workspace.** KSeF Connections and KSeF Invoices are reached from the search bar and the Purchase Invoice's link only. A workspace (Accounting's, or one of its own) with the invoices Needs Review and the token's expiry would help the accountant.
- **Subject3** (third-party invoices, the company as payer) and **SubjectAuthorized**: not pulled. Rare; once a day is enough, as the docs suggest.

## Phase 3: one supplier's extra data (in prestige_garden)

A supplier puts data of its own into its invoices, which `prestige_garden` keeps. `ksef_bridge` knows no supplier: it keeps every invoice's `DodatkowyOpis` pairs (the KSeF Invoice's Extra Data) and the XML, and calls the hook `ksef_invoice_stored` once a KSeF Invoice is stored (built: `store.py`'s `run_stored_hooks`).

- prestige_garden, still to build: for the supplier's NIP, reads its fields from the Extra Data rows (or from the XML, if they are elsewhere: `Zalacznik`, a line's description), and keeps them in a doctype or custom fields of its own, from the KSeF Invoice, and later the Purchase Invoice and its Items. Which supplier, which data, and where it goes: Open questions. Decided to build once real invoices of that supplier's are pulled from PROD, to see what they hold.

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
- **Exports instead of queries**, when the volume asks for it: one export a run instead of a query and a download per invoice, under the same limits.
- **Certificate authentication** (KSeF certificates, XAdES): set aside, as the app would need a private key of its own (see the KSeF token in CLAUDE.md's Architecture). Reconsider it if the yearly token becomes a burden, or for phase 4's `Offline` certificate (QR code II). A KSeF certificate of type `Authentication` (EC P-256 recommended, or RSA 2048) is requested by someone signed in with XAdES (`/certificates/enrollments`, never in a token session). From 1 January 2027 on PROD it can be limited to one context (`OU=nip-…` in the CSR). The app would then sign the `AuthTokenRequest` (enveloped XAdES, `/auth/xades-signature`) with that key. KSeF checks its own certificates at once, without the OCSP/CRL wait that qualified ones have.

## Open questions

- **A library for phase 4?** Phases 1 and 2 use the app's own client (decided). PyPI has community KSeF 2.0 clients (`ksef2`; `ksef-client`), which would save the sessions' encryption and the UPO: look at them again for sending. PyPI has a package named `ksef`: hence the app's name.
- **Leaving the old finance program** (it sends the company's invoices to KSeF today; ERPNext's invoicing retires it, phase 4): which invoice types it issues (corrections, advances, B2C), its numbering series (ERPNext's must carry on without a gap or a clash), whether it also keeps the incoming invoices (so the pull runs beside it for a while and the two are compared), and what of its history is to be brought into ERPNext. Ask the accountant, with a cut-over date.
- **Phase 2, for the accountant** (the user decided: a person picks each seller's Supplier and ticks it for import; a line without an Item is Needs Review; the posting date is when KSeF received the invoice): is that posting date right for the books? Should a line without an Item fall back to a default expense item per supplier? Draft only, or submitted for some suppliers? Corrections and advances: how are they booked?
- **Fiscal receipts, for the accountant:**
  - How soon after a sale (its payment) must the receipt be printed, when the printer is turned on only now and then? The daily report is due for each day with sales.
  - Returns never go through the printer (decided): where is the register of returns kept, which lowers the printer's turnover?
- **Phase 3:** which supplier (its NIP), which of its data, where in its invoices (`DodatkowyOpis`?), and what prestige_garden does with it. A real invoice of that supplier's from KSeF answers most of it.
