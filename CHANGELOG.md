# Changelog

## 0.5.2 — 2026-12-24

Casa floor: v0.376.1 (unchanged). The company profile says the next invoice number.

- Changed: `invoice_company_get` answers as `invoice_company_set` does: the stored
  record is now under `company`, and `next_invoice_number` is the number an invoice
  dated today would get. It returned the record only, and its starting number
  (`next_seq`) was taken for the next number after later invoices were issued (#17).
  To read the invoices it now waits for another invoices call to finish, as
  `invoice_get` does, and answers "busy" when that takes too long; before, it answered
  at once.
- The descriptions of both tools and the skill say that `next_seq` is a starting
  number.

## 0.5.1 — 2026-12-24

Casa floor: v0.376.1 (unchanged). Fixes the nine open defects. One behaviour changed,
see the second item.

- An issued invoice records its sequence and year (`seq`, `seq_year`), and the next
  number comes from those instead of from reading old numbers with the current
  pattern. After a pattern change the series goes on where it was: an old number is no
  longer read as a much higher sequence (#6), and an invoice dated in an earlier year
  continues that year's series instead of starting it again at 1 (#7). A number that
  already exists under another pattern is skipped, never issued twice.
- Changed: there is one series per company and year, however the number is written.
  `next_seq` and `last_invoice_number` can raise the next number, with a new pattern
  too, but no longer bring it below what was already issued that year. In 0.5.0 a new
  pattern given together with `next_seq: 1` started again at 1.
- Invoices issued before 0.5.1 do not have the two fields and behave as in 0.5.0;
  nothing is converted. See "Upgrading to 0.5.1" in the README before changing a
  number pattern.
- A number pattern being set may not start or end with a space, or hold two spaces in
  a row: the first gave a PDF file name that differed from the number (#9), the second
  an approval card without lines on a retry (#8). A stored pattern keeps issuing.
- A change of a company's currency is refused while the company has open drafts, which
  it silently re-denominated; with a currency without decimals they could no longer
  be read, and neither could the invoice list (#12).
- A starting number given with a null year (`next_seq` with `seq_year: null`) counts
  for this year when the company stores no year; it was stored without effect (#14).
- A draft whose finalize was interrupted shows and checks what was approved: its
  summary, preview, approval card and the customer check of the retry come from the
  approved content, not from the current company and customer. A retry is no longer
  refused after the customer was renamed (#10), and the summary no longer shows a Ref
  that cannot be issued (#11).
- Tests: the PDF helper reads a stream by its declared length; it could cut the last
  byte and fail a test at random (#13).

## 0.5.0 — 2026-12-24

Casa floor: v0.376.1 (unchanged). The approval card lines need Casa v0.399.0. The
data layout changed and is not backward compatible; see "Upgrading from 0.4.0" in
the README.

- The plugin holds several sender companies, which share one customer list. Each has
  an id and its own invoice number series.
- A new tool, `invoice_company_list`, lists them. `invoice_company_get`,
  `invoice_company_set`, `invoice_list` and `invoice_new` take a `company`.
- A new draft comes from the company that invoiced the customer before. When that is
  not clear, `invoice_new` asks for the company.
- The draft summary and the approval card name the sender. The card of a finalize or
  a discard has three lines: sender, customer, and the period with the total.
- An open draft can change its sender with `invoice_edit`, between companies of the
  same currency.
- When two companies have the same invoice number, it is named `<company>/<number>`.
- The package carries `company_id`, and its `request_id` is now
  `invoice:<company>:<number>`.
- `numbering: null` is refused, so a company's numbering cannot be reset to the
  defaults by clearing it. A stored starting year can no longer be cleared with
  `seq_year: null` either, which dropped the starting number; to correct a starting
  number, set `last_invoice_number`, or `next_seq` with its year.
- Data is kept per company: `companies/<id>.json`, `invoices/<company>/` and
  `finalizing/<company>/`.

## 0.4.0 — 2026-12-24

Casa floor: v0.376.1 (unchanged). The new lines need Casa v0.399.0; an older Casa
ignores the declaration and shows its cards as before.

- The approval card of a protected call says what the call acts on. A new tool,
  `describe_call`, is named in the manifest as `casa.describeTool`; Casa asks it while
  it writes the card and shows its lines first. Finalize and discard show the draft's
  customer, period and total; removing a customer shows the customer and how many
  invoices were issued to it, with the date of the latest.
- For finalize the lines appear only when the call carries the draft's current Ref and
  the draft's own customer, as the tool requires. A draft that already has its number
  shows that number.
- A customer is shown as `Name (id)`, so two customers of one name read differently.
- `describe_call` reads only and takes no lock. There are no lines for a call it has
  nothing to say about: a discard of a draft that does not exist or is being finalized,
  the removal of a customer that does not exist or still has an open draft.

## 0.3.0 — 2026-11-18

Casa floor: v0.376.1 (was v0.326.0). The summary is a table that Casa shows on
Telegram as a rich message (v0.376.0), and it needs v0.376.1's line breaks for the
lines around the table and for a line's detail, which older releases show as a
literal `<br>`. Not backward compatible with older Casa.

- The draft summary shows its lines as a table (Item, Qty, Unit price, Amount, the
  amounts right-aligned) with Subtotal, VAT and a bold Total as its last rows, instead
  of a fixed-width block in a code box. Descriptions are shown in full (they were cut
  at 22 characters) and a line's detail sits under its description in the same cell.
- Markdown characters in customer names, descriptions, details and notes are escaped,
  so a `|` or `*` in a description shows as written and cannot break the table.
- The skill tells the agent to show invoice, draft and customer lists, and a fetched
  invoice's lines, as a narrow table with named columns.
- The Ref is unchanged: it still covers the invoice content, not the summary text, so
  approvals given on 0.2.x summaries match the same drafts.

## 0.2.1 — 2026-11-16

Casa floor: v0.326.0 (unchanged).

- PDF: the QTY, UNIT PRICE and AMOUNT columns are sized from the invoice's own
  numbers. Large amounts (ten digits and more) no longer overprint the unit price,
  and long fractional quantities no longer run into the description. Invoices with
  ordinary numbers keep the same layout.
- PDF: a multi-page invoice carries "Invoice <number> · Page i of n" (drafts:
  "Draft invoice · Page i of n") under the footer of every page.
- PDF: more room between the VAT row and the rule under it. Totals labels wrap
  beside their amounts, which stay full size unless a sum is extraordinarily long.
- Company profile: `tax_name` is at most 30 characters (VAT, BTW, MwSt, ...), so the
  totals block always fits on a page.
- Numbering: a pattern holds at most 20 characters besides `{YYYY}` and `{seq:N}`,
  so invoice numbers stay readable in the header and page labels.

## 0.2.0 — 2026-11-16

Casa floor: v0.326.0 (unchanged).

- The one-time import from `lesina-invoice` is removed from the plugin: the
  `invoice_import_legacy` tool, its approval entry and its README section are gone.
  The plugin now has 14 tools.

## 0.1.0 — 2026-11-16

Casa floor: v0.326.0 (plugin file handoff). The send step needs the Gmail plugin
0.14.0 or later (cc/bcc).

First release. Successor to `lesina-invoice`, for any Casa owner's company and
customers.

- Company profile and customers (billing details, VAT rate or note, email to/cc/bcc,
  per-customer email template), set up and changed by conversation.
- Drafts from the customer's last invoice (period moved one month on), from any earlier
  invoice, or from scratch; all-or-none edits; server-rendered summaries with a `Ref`
  guard so only the approved content is issued.
- Numbering assigned at finalize under a cross-process lock, with a recoverable claim
  and resume; one series per year; idempotent per draft.
- In-process PDF (standard library only, A4, Helvetica), draft previews marked DRAFT
  via Casa's media outbox.
- Finalized PDFs stored permanently and published to Casa's handoff folder; the package
  carries a filled plain-text email for the Gmail plugin's `send_email` (cc/bcc need
  Gmail 0.14.0 or later). `invoice_package` republishes after the 7-day handoff expiry.
- One-time import from `lesina-invoice`. Cutover: re-save one default in the old
  plugin, resolve any pending submission, disable the n8n invoice workflows, install
  and import, then uninstall `lesina-invoice` (README, "Moving from lesina-invoice").
