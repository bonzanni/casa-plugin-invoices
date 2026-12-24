# invoices

Invoicing for [Casa](https://github.com/bonzanni/ha-casa-app): your companies and your
customers, invoice drafts reused from the previous invoice, numbered invoices with a
PDF rendered in-process, and a filled email ready to send. Everything is configured by
talking to the agent.

The plugin never sends email. On finalize it publishes the PDF to Casa's handoff folder
and returns the email (recipients, subject, body); the main assistant sends it with the
Gmail plugin, behind Gmail's own approval.

Successor to `lesina-invoice`, which was hard-wired to one sender and one customer and
used n8n for the PDF and the email.

## What it does

- One or more sender companies, each with its own profile and its own invoice number
  series, and one customer list they share. Each customer has billing details, VAT
  handling and the email recipients (to, cc, bcc) for their invoices.
- **"Invoice Acme like last time, no travel this month"**: a new draft copies the
  last invoice the customer got from the sending company, moves the period one month
  on, and you only say what differs. Drafts can also start from scratch or from any
  earlier invoice.
- A new draft comes from the company that invoiced the customer before. When more
  than one company has, or there are several and the customer is new, you are asked
  which one. An open draft can be moved to another company of the same currency.
- Every draft is shown as a summary computed by the plugin, with the sender on its
  `From:` line; the agent never does the arithmetic. Amounts are kept in integer
  cents.
- A draft preview as a PDF marked DRAFT, sent in the chat.
- Finalize on your explicit approval of the exact summary you saw: the invoice gets
  the next number, its PDF is stored permanently and published to Casa's handoff
  folder, and the filled email comes back for sending.
- Python 3.11, standard library only: no third-party packages, nothing vendored, runs
  on `amd64` and `aarch64`.

Not included: sending email, payment tracking, reminders, credit notes, several
currencies on one invoice (each company has its own currency), per-line VAT rates.

## Requirements

- **Casa v0.376.1 or later**. The draft summary is a Markdown table that Casa shows
  on Telegram as a rich message: v0.376.0 added rich messages, and v0.376.1 keeps
  single line breaks, so the lines around the table and a line's detail under its
  description (a `<br>` in the cell) display as intended. Older releases show the
  `<br>` literally. The plugin file handoff (`/data/handoff`, where finalized PDFs are
  published) and plugin media (`/data/plugin-outbox`, used for draft previews) came
  earlier, in v0.326.0. Casa runs the server with its own `python3` (3.11).
- **The Gmail plugin (`casa-plugin-gmail`) 0.14.0 or later** for the send step:
  `send_email` with `cc` and `bcc`. The invoice email's `from_address` works when it is
  a send-as alias of the Gmail account; otherwise the email is sent from the account's
  own address.

## Installing

The plugin is meant for the finance specialist (the agent the main assistant delegates
money matters to). Ask Casa's assistant in chat, for example: *"Install the invoices
plugin from bonzanni/casa-plugin-invoices for the finance specialist."* Casa's
configurator installs the latest release and asks for your consent. No environment
variables or secrets are needed.

## First-time setup

Ask the finance specialist to set up invoicing. It asks, in one go, only for what is
missing for your company: company name and address, VAT and registration ids (with
the labels to print, e.g. "BTW-id" and "KvK"), email, IBAN and bank, payment terms,
default VAT rate, and **the last invoice number you already used** in the series, so
numbering continues after it. Each company gets a short id (such as `example`); add
another company the same way, with its own id and its own last invoice number. Then
tell it about your customers: name, address, ids, the email recipients,
and any VAT override (a customer at 0% gets a note such as "VAT reverse-charged").

Change anything later the same way ("Acme's invoices also go to their accountant in
cc"). Number formatting follows the company's locale (`nl-NL`, `de-DE`, `en-GB`,
`en-US`).

The email template is plain text with fixed placeholders (`{invoice_number}`,
`{company_name}`, `{customer_name}`, `{period}`, `{total}`, `{due_date}`,
`{invoice_date}`, `{iban}`, `{period_dash}`, `{period_for}`). The shipped default is
[`templates/email.md`](templates/email.md); a customer can carry its own.

## The flow

```
you ──"invoice Acme for November, like last time, no travel"──▶ main assistant
main assistant ──delegates──▶ finance specialist (has this plugin)
finance specialist: invoice_new → invoice_edit → summary with Draft and Ref
you ──"approve"──▶ invoice_finalize                         [Casa approval tap]
finance specialist ──returns the package──▶ main assistant
main assistant: shows recipients, subject, attachment;
                Gmail send_email(to, cc, bcc, subject, body, from_address,
                attachment_paths=[pdf_path], request_id)    [Gmail approval tap]
```

The package is `{company_id, invoice_number, pdf_path, email {to, cc, bcc,
from_address, subject, body}, request_id, total}`. `request_id` lets Gmail refuse a
duplicate send of the same invoice. The handoff copy of the PDF expires after 7 days;
asking for the invoice again (`invoice_package`) republishes the stored PDF and returns
the same package.

Finalize, discarding a draft and removing a customer are protected: Casa shows you
an approval button before they run.

Under **Casa v0.399.0 or later** that approval card says what the call acts on, in
the plugin's own words, directly under its summary. The manifest names `describe_call` as
`casa.describeTool`, and Casa asks it while it writes the card:

- finalize and discard, three lines: `From: Example Holding B.V. (example)`,
  `Customer: Acme B.V. (acme)`, `Total: December 2026, € 10.527,00` (the period, when
  there is one, and the total). For finalize the lines appear only when the call's
  `approval_ref` is the draft's current one and its `customer` is the draft's, the
  two things the tool itself checks, so the total on the card is the total of what
  would be issued. A draft that already has its number has an `Invoice` line in place
  of the `Total` line: `INV-2026-0001 (number already assigned), December 2026,
  € 10.527,00`;
- removing a customer, two lines: `Customer: Acme B.V. (acme)` and `Invoices: 12
  issued, the latest dated 2026-11-30` (or `none issued`), counting the invoices of
  every company.

A company and a customer are always shown with their id, which no edit changes; the
name is the one last saved (for a draft that already has its number, the name on
that invoice). There are no lines, and the card then reads as it did before,
when a discard names a draft that does not exist or is being finalized, when the
customer to remove does not exist or still has an open draft, and for anything the
plugin cannot show exactly as stored. The lines say what the record was when the
card was written; the approval covers the call's arguments. `describe_call` only
reads and is not meant for a conversation. An older Casa ignores the declaration.

## Numbering

- Each company has its own pattern with `{YYYY}` and `{seq:N}` tokens, default
  `INV-{YYYY}-{seq:4}`. One series per company per year: the sequence restarts at 1
  in a new year. Two companies can therefore have the same number; an invoice is then
  named `<company>/<number>`, e.g. `example/INV-2026-0042`.
- The number is assigned **at finalize**, never to a draft, so a discarded draft never
  leaves a gap.
- The files are the truth: the next number is one past the company's highest issued
  number of the year, and never below the floor set at setup (the last number you
  already used). `next_seq` and `last_invoice_number` can raise the next number, with a
  new pattern too, but never bring it below what was already issued that year. A
  number that already exists, written by an earlier pattern (of any year), is never
  issued again: the series moves on to the next free one, so a year can then start
  past 1.
- Finalize runs under a lock shared by every session and writes a recoverable claim
  first; if it is interrupted, the next finalize completes that invoice before
  assigning any new number. Finalizing the same draft twice returns the same invoice.

## Data

Kept under the plugin's data directory (`CLAUDE_PLUGIN_DATA`), plain JSON, written
atomically and durably:

| Path | Content |
|---|---|
| `companies/<id>.json` | One file per sender company: profile and numbering |
| `customers/<id>.json` | One file per customer |
| `drafts/<draft_id>.json` | Open drafts |
| `invoices/<company>/<number>.json` | Immutable issued invoice with its sequence (`seq`), invoice year (`seq_year`) and a snapshot of the company and customer details as issued |
| `invoices/<company>/<number>.pdf` | The issued PDF, kept permanently |
| `finalizing/<company>/<number>.json` | Claim with the same `seq` and `seq_year`, present only while a finalize is in flight |
| `templates/email.md` | Optional override of the shipped email template |

## Upgrading to 0.5.1

Invoices issued before 0.5.1 lack `seq` and `seq_year`. This matters only if you
change the number pattern. Before changing it, add both fields by hand to each
older invoice's JSON record at the top level, using the original sequence and
invoice year (for example, `"seq": 12, "seq_year": 2025`). Otherwise two limits apply.

- The new pattern can read digits in an old number as part of the sequence and skip unused numbers.
- A year other than the current one can restart at 1 if the new pattern matches none of its old numbers.

For such invoices a `next_seq` given together with the new pattern can also start the
current year below what was already issued.

## Upgrading from 0.4.0

The data layout changed, and 0.5.0 does not read the old one. Nothing is converted
for you. If a finalize was interrupted (there is a file in `finalizing/`), complete it
with 0.4.0 first. Make a copy of the data directory before you start, and do not use
the plugin until all four steps are done. Then choose an id for your company (such as
`example`) and, in the plugin's data directory:

1. Move `company.json` to `companies/<id>.json` and add `"id": "<id>"` to it.
2. Move the files in `invoices/` (JSON and PDF) to `invoices/<id>/`.
3. Add to each moved invoice record `"company_id": "<id>"` and a `request_id`:
   `"invoice-<number>"` for an invoice you already emailed, so that Gmail still
   recognizes a second send, or `"invoice:<id>:<number>"` for one you have not sent.
   Without a `request_id` the invoice cannot be packaged again. Leave the `content`
   of a record as it is.
4. Add `"company_id": "<id>"` to every open draft in `drafts/`.

After the upgrade, an open draft's summary must be shown and approved again, because
its Ref changes.

## Development

Python 3.11, standard library only.

```bash
python3.11 -m unittest discover -s tests   # unit tests
python3.11 tests/e2e_smoke.py              # real server over stdio: setup, draft, preview, finalize
```

`server/money.py` and `server/casa_handoff.py` are verbatim copies from Casa's
bank-feed plugin; see [`server/VENDORED.md`](server/VENDORED.md) before touching them.

## License

MIT, see [LICENSE](LICENSE).
