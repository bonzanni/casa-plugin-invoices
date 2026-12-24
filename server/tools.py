# server/tools.py
"""The MCP tools (the 15 for the agent, and `describe_call` for Casa's approval
cards): schemas and handlers, registered into
`invoices_server.TOOLS`. A handler returns text or a dict (sent as JSON) and
raises for errors; the dispatcher holds the write lock around every tool
registered with `writes=True`, so nothing here takes it.
"""
from __future__ import annotations

import os
import pathlib
import re
import secrets

import email_template
import finalize
import invoice
import invoice_pdf
import invoices_server
import ledger
import model
import numbering
import store
from model import ValidationError

PLUGIN_ROOT = str(pathlib.Path(__file__).resolve().parents[1])
OUTBOX_ENV = "CASA_PLUGIN_OUTBOX_DIR"
DEFAULT_OUTBOX = "/data/plugin-outbox"
SETUP_FIRST = "Set up a company first (invoice_company_set)"

invoices_server.USER_ERRORS[:] = [ValidationError, store.StoreError,
                                  finalize.RefMismatch, finalize.PublishError]


def tool(name: str, description: str, properties: dict | None = None,
         required: tuple = (), *, writes: bool = False, setup: bool = True):
    """Register the decorated handler. `setup=True`: refuse until a company exists."""
    schema = {"type": "object", "properties": properties or {},
              "required": list(required), "additionalProperties": False}

    def wrap(fn):
        def run(args: dict):
            for key in required:
                if args.get(key) is None:
                    raise ValidationError(f"{key}: is required")
            if setup and not ledger.company_ids():
                raise ValidationError(SETUP_FIRST)
            return fn(args)
        invoices_server.TOOLS[name] = {"description": description, "schema": schema,
                                       "fn": run, "writes": writes}
        return fn
    return wrap


# ---------------------------------------------------------------- helpers

def _key(value, what: str) -> str:
    """A file-name key (customer id, draft id) or ValidationError."""
    if not isinstance(value, str) or not value or "/" in value or value.startswith("."):
        raise ValidationError(f"{what}: {value!r} is not valid")
    return value


def _company(company_id) -> dict:
    return ledger.company(company_id)


def _the_company(arg) -> dict:
    """The company named by `arg`; without one, the only company there is."""
    if arg is not None:
        return _company(arg)
    ids = ledger.company_ids()
    if not ids:
        raise ValidationError(SETUP_FIRST)
    if len(ids) > 1:
        raise ValidationError(f"company: say which one ({', '.join(ids)})")
    return _company(ids[0])


def _customer(cid) -> dict:
    customer = store.read_json(f"customers/{_key(cid, 'customer')}.json")
    if customer is None:
        raise ValidationError(f"no customer {cid} (see invoice_customer_list)")
    return customer


def _draft(draft_id) -> dict:
    draft = store.read_json(f"drafts/{_key(draft_id, 'draft_id')}.json")
    if draft is None:
        raise ValidationError(f"no draft {draft_id}")
    return draft


def _records(sub: str) -> list[dict]:
    """Every `<sub>/*.json` record; one deleted since the listing is skipped."""
    recs = (store.read_json(f"{sub}/{n}") for n in store.listdir(sub)
            if n.endswith(".json") and not n.startswith("."))
    return [r for r in recs if r is not None]


def _field(rec: dict, key: str):
    """A field of an invoice record: top level (legacy), else its frozen content."""
    if rec.get(key) is not None:
        return rec[key]
    content = rec.get("content")
    return content.get(key) if isinstance(content, dict) else None


def _issue_order(rec: dict) -> tuple:
    """Sorts issued invoices, the last one last. Two companies' numbers say nothing
    about which came later; the moment of finalize does."""
    return _field(rec, "invoice_date") or "", rec.get("finalized_at") or "", rec["invoice_number"]


def _content(draft: dict, company: dict, customer: dict) -> dict:
    return invoice.frozen_content(draft, company, customer,
                                  email_template.load(customer, PLUGIN_ROOT))


def _summary(draft: dict, company: dict, customer: dict) -> str:
    content = _content(draft, company, customer)
    return invoice.render_summary(draft, content, invoice.compute_ref(content))


def _money(minor: int, company: dict) -> str:
    return model.format_money(minor, company["currency"], company["locale"])


def _this_year(company: dict) -> int:
    return int(model.today(company["timezone"])[:4])


# ---------------------------------------------------------------- company

COMPANY_ARG = {"company": {"type": "string", "description": "Company id, e.g. example."}}


@tool("invoice_company_list", "List the sender companies (id, name).", setup=False)
def company_list(args):
    return {"companies": [{"id": c["id"], "name": c["name"]} for c in ledger.companies()]}


def _with_next_number(company: dict, issued: list) -> dict:
    """The company with the number its next invoice gets if dated today: the stored
    `next_seq` is only a floor."""
    n = company["numbering"]
    number, _ = numbering.next_number(n["pattern"], _this_year(company), issued, n)
    return {"company": company, "next_invoice_number": number}


@tool("invoice_company_get",
      "Show the profile of a sender company, as used on its invoices. company may be left "
      "out while there is only one. numbering.next_seq is a starting number; "
      "next_invoice_number is what the next invoice gets.", COMPANY_ARG, writes=True, setup=False)
def company_get(args):
    if args.get("company") is None and not ledger.company_ids():
        return f"No company is set up yet. {SETUP_FIRST}."
    company = _the_company(args.get("company"))
    return _with_next_number(company, ledger.issued(company["id"]))


def _year_of(pattern: str, number: str) -> tuple[int, int]:
    for year in sorted({int(y) for y in re.findall(r"(?=([0-9]{4}))", number)}):
        if 1000 <= year:
            seq = numbering.parse_seq(pattern, number, year)
            if seq is not None:
                return year, seq
    raise ValidationError(
        f"last_invoice_number: {number!r} does not match the number pattern {pattern!r}")


@tool("invoice_company_set",
      "Create or update a sender company (partial update: only the fields given "
      "change; null clears an optional field). company is its id, a slug such as "
      "\"example\": each company has its own id and its own invoice number series, and "
      "a new id creates a new company. Fields: name, address_lines[], country, "
      "vat_id, vat_label, registration_id, registration_label, email, iban, bic, bank, "
      "payment_terms_days, default_vat_rate (\"21\"), tax_name, currency, locale "
      "(nl-NL, de-DE, en-GB, en-US), timezone, numbering {pattern (\"INV-{YYYY}-{seq:4}\"), "
      "next_seq, seq_year}; next_seq is a starting number, and in the answer "
      "next_invoice_number is what the next invoice gets. At first setup ask for the "
      "last invoice number already used in the series and pass it as last_invoice_number; numbering then continues after it. "
      "Changing numbering.pattern continues the current series at its next number; next_seq "
      "and last_invoice_number can raise that number, never bring it below what was already "
      "issued that year.",
      {**COMPANY_ARG, "fields": {"type": "object", "description": "Company fields to set."},
       "last_invoice_number": {"type": "string",
                               "description": "Last number already issued, e.g. INV-2026-0041."}},
      ("company", "fields"), writes=True, setup=False)
def company_set(args):
    cid, fields = args["company"], args["fields"]
    if not model.is_company_id(cid):
        raise ValidationError(f"company: {cid!r} is not a company id "
                              "(1-40 lowercase letters, digits or '-')")
    if not isinstance(fields, dict):
        raise ValidationError("fields: expected an object")
    current = store.read_json(f"companies/{cid}.json")
    model.check_new_tax_name(fields.get("tax_name"))
    num_patch = fields.get("numbering") or {}
    if not isinstance(num_patch, dict):
        raise ValidationError("numbering: expected an object")
    if "pattern" in num_patch:
        numbering.validate_pattern(num_patch["pattern"])
        numbering.check_new_pattern(num_patch["pattern"])
    company = model.merge_company(current, fields, cid)
    if current is not None and company["currency"] != current["currency"]:
        drafts = sorted(d["draft_id"] for d in _records("drafts") if d.get("company_id") == cid)
        if drafts:
            raise ValidationError(
                f"currency: finalize the open drafts of company {cid} "
                f"({', '.join(drafts)}) first, or discard those not yet being finalized")
    n = company["numbering"]
    year = _this_year(company)
    old = (current or model.COMPANY_DEFAULTS)["numbering"]
    old_pattern, floor_year = old["pattern"], old["seq_year"]
    if n["pattern"] != old_pattern and floor_year not in (None, year):
        # The floor is one (year, seq) pair; a pattern change would replace it.
        raise ValidationError(
            f"numbering.pattern: a starting number for {floor_year} is set; change the "
            f"pattern after issuing that year's invoices, or set last_invoice_number "
            f"for the current year first")
    if "next_seq" in num_patch and num_patch.get("seq_year") is None:
        n["seq_year"] = year                # a bare next_seq is for this year
    issued = ledger.issued(cid)
    if n["pattern"] != old_pattern and "next_seq" not in num_patch:
        # A clash under the old pattern need not be a clash under the new one.
        n["next_seq"] = numbering.next_seq(old_pattern, year, issued, old)
        n["seq_year"] = year
    last = args.get("last_invoice_number")
    if last is not None:
        if not isinstance(last, str):
            raise ValidationError("last_invoice_number: must be text")
        n["seq_year"], seq = _year_of(n["pattern"], last.strip())
        n["next_seq"] = seq + 1
    company = model.validate_company(company)
    answer = _with_next_number(company, issued)
    store.write_json(f"companies/{cid}.json", company)
    return answer


# ---------------------------------------------------------------- customers

CUSTOMER_ARG = {"customer": {"type": "string", "description": "Customer id, e.g. acme."}}


@tool("invoice_customer_list", "List the customers (id, name, email recipients).", setup=False)
def customer_list(args):
    return {"customers": [{"id": c["id"], "name": c["name"], "email": c.get("email")}
                          for c in _records("customers")]}


@tool("invoice_customer_get", "Show one customer.", CUSTOMER_ARG, ("customer",), setup=False)
def customer_get(args):
    return _customer(args["customer"])


@tool("invoice_customer_set",
      "Create or update a customer (partial update; null clears an optional field). "
      "Fields: name, address_lines[], country, vat_id, registration_id, "
      "email {to[], cc[], bcc[]}, payment_terms_days and vat_rate (override the "
      "company's), vat_note (e.g. \"VAT reverse-charged\" at rate 0), email_template "
      "(\"Subject: ...\" line, blank line, body).",
      {**CUSTOMER_ARG, "fields": {"type": "object", "description": "Customer fields to set."}},
      ("customer", "fields"), writes=True, setup=False)
def customer_set(args):
    cid, fields = _key(args["customer"], "customer"), args["fields"]
    if not isinstance(fields, dict):
        raise ValidationError("fields: expected an object")
    if fields.get("id") not in (None, cid):
        raise ValidationError(f"customer id: {fields['id']!r} differs from customer {cid!r}")
    current = store.read_json(f"customers/{cid}.json")
    customer = model.merge_customer(current, {**fields, "id": cid})
    if customer.get("email_template"):
        email_template.validate(customer["email_template"])
    store.write_json(f"customers/{cid}.json", customer)
    return customer


@tool("invoice_customer_remove",
      "Remove a customer that has no open drafts (issued invoices keep their own copy "
      "of the customer's details).",
      CUSTOMER_ARG, ("customer",), writes=True, setup=False)
def customer_remove(args):
    cid = _customer(args["customer"])["id"]
    drafts = sorted(d["draft_id"] for d in _records("drafts") if d.get("customer_id") == cid)
    if drafts:
        raise ValidationError(
            f"customer {cid} has open drafts ({', '.join(drafts)}); finalize or discard them first")
    store.delete(f"customers/{cid}.json")
    return f"Removed customer {cid}."


# ---------------------------------------------------------------- drafts

ITEM_SCHEMA = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "description": {"type": "string"},
                   "detail": {"type": "string"}, "qty": {"type": "string"},
                   "unit_price": {"type": "string",
                                  "description": "Plain amount with a dot: \"13000.00\"."}},
    "required": ["description", "qty", "unit_price"],
}


def _draft_company(draft: dict) -> dict:
    return _company(draft["company_id"])


def _started(draft_id: str) -> dict | None:
    """The open claim or issued invoice of a draft whose finalize has started: its
    frozen content is what was approved, whatever the draft or the profiles say now.
    Claims first: `finalize.complete` writes the invoice before it deletes the claim,
    so a reader without the lock finds one of the two."""
    for records in (ledger.claims, ledger.invoices):
        for rec in records():
            if rec.get("source_draft") == draft_id and isinstance(rec.get("content"), dict):
                return rec
    return None


def _issued(ref) -> dict:
    return ledger.read("invoices", *ledger.resolve(ref))


def _sender_and_source(cid: str, company_id, choice) -> tuple[dict, dict | None]:
    if choice not in (None, "last", "none"):
        source = _issued(choice)
        return _company(source["company_id"] if company_id is None else company_id), source

    mine = [r for r in ledger.invoices() if _field(r, "customer_id") == cid]

    if company_id is None:
        senders = sorted({r["company_id"] for r in mine})
        if len(senders) > 1:
            last = max(mine, key=_issue_order)
            sender = last["company_id"]
            raise ValidationError(
                f"company: {cid} was invoiced by {', '.join(senders)}; the last invoice "
                f"({sender}/{last['invoice_number']}) was from {sender}. Say which company sends this one.")
        if not senders:
            senders = ledger.company_ids()
            if len(senders) > 1:
                raise ValidationError(f"company: say which company sends this one ({', '.join(senders)})")
        company_id = senders[0]

    company = _company(company_id)
    if choice == "none":
        return company, None
    if not mine:
        if choice == "last":
            raise ValidationError(
                f'customer {cid} has no previous invoice; give items (from: "none")')
        return company, None
    own = [r for r in mine if r["company_id"] == company_id]
    return company, max(own or mine, key=_issue_order)


@tool("invoice_new",
      "Start a draft for a customer and return its summary (show it verbatim). "
      "company: sender company id. from: \"last\" (default when the customer has a previous "
      "invoice: copies the lines of the sender's last invoice for this customer, or of the "
      "customer's latest when that sender has none, and moves the period one month on), <number> or "
      "<company>/<number> to copy, or \"none\" (then "
      "items are required). items replace the copied lines. period: \"2026-11\" or "
      "\"November 2026\". invoice_date: YYYY-MM-DD, default today.",
      {**CUSTOMER_ARG,
       "company": {"type": "string",
                   "description": "Company id, e.g. example. Needed when more than one company "
                                  "has billed this customer, or there are several companies "
                                  "and no history."},
       "from": {"type": "string",
                "description": "\"last\", <number> or <company>/<number>, or \"none\"."},
       "period": {"type": "string"}, "invoice_date": {"type": "string"},
       "items": {"type": "array", "items": ITEM_SCHEMA}},
      ("customer",), writes=True)
def invoice_new(args):
    customer = _customer(args["customer"])
    company, source = _sender_and_source(customer["id"], args.get("company"), args.get("from"))
    source_company = source_currency = None
    if source is not None:
        source_company = source["company_id"]
        snapshot = (source.get("content") or {}).get("company")
        source_currency = (snapshot or _company(source_company))["currency"]
    existing = {n[:-5] for n in store.listdir("drafts") if n.endswith(".json")}
    draft = invoice.new_draft(customer, company, source, period=args.get("period"),
                              invoice_date=args.get("invoice_date"),
                              items=args.get("items"),
                              source_company=source_company, source_currency=source_currency,
                              existing_ids=frozenset(existing | finalize.used_draft_ids()))
    store.write_json(f"drafts/{draft['draft_id']}.json", draft)
    return _summary(draft, company, customer)


@tool("invoice_edit",
      "Apply operations to a draft, all or none, and return the new summary (show it "
      "verbatim). operations is a list of flat objects: "
      "{\"op\": \"change_item\", \"id\": \"L1\", \"field\": \"unit_price\"|\"qty\"|"
      "\"description\"|\"detail\", \"value\": ...}; {\"op\": \"remove_item\", \"id\": \"L2\"}; "
      "{\"op\": \"add_item\", \"item\": {\"description\", \"detail\"?, \"qty\", \"unit_price\"}}; "
      "{\"op\": \"set\", \"field\": \"invoice_date\"|\"period\"|\"notes\"|\"vat_rate\"|\"company\", "
      "\"value\": ...} (company takes a company id, null clears period or notes).",
      {"draft_id": {"type": "string"},
       "operations": {"type": "array", "items": {
           "type": "object",
           "properties": {"op": {"type": "string",
                                 "enum": ["change_item", "remove_item", "add_item", "set"]},
                          "id": {"type": "string"}, "field": {"type": "string"},
                          "value": {}, "item": ITEM_SCHEMA},
           "required": ["op"]}}},
      ("draft_id", "operations"), writes=True)
def invoice_edit(args):
    draft_id = _key(args["draft_id"], "draft_id")
    if finalize.is_draft_locked(draft_id):
        raise ValidationError(f"draft {draft_id} is being finalized and can no longer change")
    draft = _draft(draft_id)
    customer = _customer(draft["customer_id"])
    draft = invoice.apply_edits(draft, args["operations"], customer, _company)
    store.write_json(f"drafts/{draft_id}.json", draft)
    return _summary(draft, _draft_company(draft), customer)


def _invoice_view(rec: dict) -> dict:
    view = {k: rec.get(k) for k in ("company_id", "invoice_number", "legacy", "source_draft",
                                    "finalized_at") if rec.get(k) is not None}
    for k in ("customer_id", "invoice_date", "due_date", "period", "line_items",
              "vat_rate", "notes", "source_invoice", "source_company"):
        if _field(rec, k) is not None:
            view[k] = _field(rec, k)
    content = rec.get("content")
    if isinstance(content, dict):
        co = content["company"]
        view["company_name"] = co["name"]
        view["customer_name"] = content["customer"]["name"]
        view["totals"] = {k: model.format_money(content["totals"][k], co["currency"],
                                                co["locale"])
                          for k in ("subtotal", "vat", "total")}
    if rec.get("email"):
        view["email"] = rec["email"]
    return view


@tool("invoice_get",
      "Show a draft summary by draft id or an invoice by <number> or <company>/<number>.",
      {"id": {"type": "string", "description": "Draft id or invoice reference."}}, ("id",),
      writes=True)
def invoice_get(args):
    key = args["id"]
    if isinstance(key, str) and "/" not in key and "\x00" not in key:
        draft = store.read_json(f"drafts/{_key(key, 'id')}.json")
        if draft is not None:
            started = _started(key)
            if started is not None:
                content = started["content"]
                return invoice.render_summary(draft, content, invoice.compute_ref(content))
            return _summary(draft, _draft_company(draft), _customer(draft["customer_id"]))
    try:
        return _invoice_view(_issued(key))
    except ledger.NoInvoice:
        if "/" in str(key):
            raise
        raise ValidationError(f"no draft or invoice {key}") from None


@tool("invoice_list",
      "List open drafts and issued invoices, newest first, optionally filtered by customer, "
      "company and year of the invoice date.",
      {**CUSTOMER_ARG, **COMPANY_ARG, "year": {"type": "integer"}})
def invoice_list(args):
    cid, company_id, year = args.get("customer"), args.get("company"), args.get("year")
    if year is not None:
        try:
            year = int(year)
        except (TypeError, ValueError):
            raise ValidationError(f"year: {year!r} is not a year") from None
    if company_id is not None:
        _company(company_id)            # an unknown company is refused, not an empty list

    def keep(rec):
        date = _field(rec, "invoice_date") or ""
        return ((cid is None or _field(rec, "customer_id") == cid)
                and (company_id is None or rec["company_id"] == company_id)
                and (year is None or date[:4] == str(year)))

    drafts = []
    for d in filter(keep, _records("drafts")):
        company = _draft_company(d)
        t = invoice.totals(d["line_items"], d["vat_rate"], company["currency"])
        drafts.append({"company_id": d["company_id"], "draft_id": d["draft_id"],
                       "customer_id": d["customer_id"], "invoice_date": d["invoice_date"],
                       "period": d.get("period"), "total": _money(t["total"], company)})
    invoices = []
    for r in sorted(filter(keep, ledger.invoices()), key=_issue_order, reverse=True):
        row = {"company_id": r["company_id"], "invoice_number": r["invoice_number"],
               "customer_id": _field(r, "customer_id"),
               "invoice_date": _field(r, "invoice_date"), "period": _field(r, "period")}
        if r.get("legacy"):
            row["legacy"] = True
        else:
            co = r["content"]["company"]
            row["total"] = model.format_money(r["content"]["totals"]["total"],
                                              co["currency"], co["locale"])
        invoices.append(row)
    drafts.sort(key=lambda d: (d["invoice_date"] or "", d["draft_id"]), reverse=True)
    return {"drafts": drafts, "invoices": invoices}


def _write_outbox(name: str, data: bytes) -> str:
    outbox = os.environ.get(OUTBOX_ENV) or DEFAULT_OUTBOX
    if not os.path.isdir(outbox):
        raise ValidationError(
            f"the media outbox {outbox} does not exist; this needs a Casa version "
            "with plugin media")
    final, part = os.path.join(outbox, name), os.path.join(outbox, name + ".part")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o644)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.rename(part, final)
    except BaseException:
        if os.path.exists(part):
            os.unlink(part)
        raise
    dfd = os.open(outbox, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    return final


@tool("invoice_preview",
      "Render the draft as a PDF marked DRAFT into Casa's media outbox and return its "
      "path, for send_media in the chat.",
      {"draft_id": {"type": "string"}}, ("draft_id",), writes=True)
def invoice_preview(args):
    draft = _draft(args["draft_id"])
    started = _started(args["draft_id"])
    content = (started["content"] if started is not None else
               _content(draft, _draft_company(draft), _customer(draft["customer_id"])))
    data = invoice_pdf.render_invoice(content, None, draft=True)
    name = f"invoice-draft-{draft['draft_id']}-{secrets.token_hex(3)}.pdf"
    return f"Path: {_write_outbox(name, data)}"


def _names_customer(given, cid: str, name: str) -> bool:
    """`given` is that customer's id or name (trimmed, any case)."""
    norm = given.strip().casefold() if isinstance(given, str) else None
    return norm in (cid.casefold(), name.strip().casefold())


def _check_finalize_customer(draft_id: str, given) -> None:
    """The `customer` shown on the approval card must be the draft's (id or
    name, trimmed, any case); once its finalize has started, the approved one."""
    started = _started(draft_id)
    if started is not None:
        cid, name = started["content"]["customer_id"], started["content"]["customer"]["name"]
        outcome = (f"It already has number {started['invoice_number']}; finalize it again "
                   "with that customer.")
    else:
        draft = store.read_json(f"drafts/{draft_id}.json")
        if draft is None:
            return                      # finalize reports the missing draft
        cid = draft["customer_id"]
        name = (store.read_json(f"customers/{cid}.json") or {}).get("name") or cid
        outcome = "Nothing was issued."
    if not _names_customer(given, cid, name):
        raise ValidationError(
            f"customer: {given!r} is not the customer of draft {draft_id}; it is for "
            f"{name} ({cid}). {outcome}")


@tool("invoice_finalize",
      "Issue the draft as the next numbered invoice, only after the operator explicitly "
      "approved its summary: approval_ref is the Ref line of that summary. Renders and "
      "stores the PDF, publishes a copy to handoff, deletes the draft and returns the "
      "package {company_id, invoice_number, pdf_path, email, request_id, total}; hand it back unchanged.",
      {"draft_id": {"type": "string"},
       "customer": {"type": "string", "description": "Customer display name, for the approval."},
       "approval_ref": {"type": "string", "description": "The Ref of the approved summary."}},
      ("draft_id", "customer", "approval_ref"), writes=True)
def invoice_finalize(args):
    draft_id = _key(args["draft_id"], "draft_id")
    _check_finalize_customer(draft_id, args["customer"])
    try:
        return finalize.finalize(draft_id, args["approval_ref"], PLUGIN_ROOT)
    except finalize.RefMismatch as exc:
        draft = store.read_json(f"drafts/{draft_id}.json")
        if draft is None:
            raise
        current = _summary(draft, _draft_company(draft), _customer(draft["customer_id"]))
        raise finalize.RefMismatch(
            f"{exc}. Nothing was issued. Show this summary to the operator and finalize "
            f"only after approval of its Ref:\n\n{current}") from None


@tool("invoice_package",
      "For an issued invoice: publish its stored PDF to handoff again (handoff copies "
      "expire after 7 days) and return the package again.",
      {"invoice_number": {"type": "string", "description": "<number> or <company>/<number>."}},
      ("invoice_number",), writes=True)
def invoice_package(args):
    return finalize.package(*ledger.resolve(args["invoice_number"]))


@tool("invoice_discard", "Delete a draft.", {"draft_id": {"type": "string"}},
      ("draft_id",), writes=True)
def invoice_discard(args):
    draft_id = _key(args["draft_id"], "draft_id")
    if finalize.is_draft_locked(draft_id):
        raise ValidationError(f"draft {draft_id} is being finalized and cannot be discarded")
    _draft(draft_id)
    store.delete(f"drafts/{draft_id}.json")
    return f"Discarded draft {draft_id}."


# ---------------------------------------------------------------- approval card
#
# A protected tool takes an id, and a card written from the call can show no
# more than that id. The manifest names `describe_call` as `casa.describeTool`:
# while Casa (0.399.0 and later) writes the approval card of a protected call,
# it starts this server in a process of its own, beside the agent's, calls the
# tool once with {"tool": <the protected tool>, "arguments": <the call's
# arguments>} and shows the answer's lines first on the card:
#
#     {"lines": [{"label": "From", "value": "Example Holding B.V. (example)"},
#                {"label": "Customer", "value": "Acme B.V. (acme)"},
#                {"label": "Total", "value": "November 2026, € 10.164,00"}]}
#
# Those are the three lines of a finalize or a discard: the sender company, the
# customer, and the total after the period when there is one. Once the draft has
# a number the third line is "Invoice" and starts with it: "INV-2026-0001
# (number already assigned), November 2026, € 10.164,00". A customer removal has
# two: the customer, and how many invoices all the companies issued to it.
#
# What Casa takes: the whole result is that one JSON object; at most three
# lines; a label of 1 to 32 characters and a value of 1 to 120. A line over a
# limit is dropped whole, and a character that does not print is spelled out as
# six, so a value is made plain and made to fit here.
#
# It only reads, and takes no lock: the arguments are the agent's and nobody has
# approved anything yet. An open claim is described, never completed.
#
# {"lines": []} is the ordinary answer, never an error. It is the answer for a
# tool or an id nothing has, for a file this cannot read, and for the calls the
# tool refuses on these checks: an `approval_ref` that is not the draft's
# current one or a `customer` that is not the draft's (finalize, by the tool's
# own checks), a draft that is being finalized (discard), a customer that still
# has an open draft (remove), a draft whose company is gone (finalize and
# discard). Other refusals are not looked for.
#
# A company and a customer are shown as "Name (id)". The name is whatever
# `invoice_company_set` or `invoice_customer_set` last wrote, which needs no
# approval (for a draft with a number: the name frozen on that invoice); the id
# is the part no edit changes, and it tells two of one name apart. So the id is
# never altered: lines are given only for an id of the shape this plugin stores,
# under a record that carries that same id. An issued invoice's company id is
# the folder it lies in, never one read from its content. Only a name is ever
# cut, and marked where it is; any other value that is empty, would not print as
# stored, or does not fit in a line means no lines at all.
#
# A line says what the record was when the card was written. The approval
# covers the call's arguments, as before.

LINE_VALUE_MAX = 120


def _plain(text) -> str:
    """One line of printable text: a character that does not print becomes a
    space, and a run of spaces becomes one."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in str(text)).split())


def _named(name, cid) -> str:
    """`Name (id)` for a company or customer id this plugin stores (at most 40
    characters, so the two always fit). A name too long for a card line is cut; the id never is."""
    if not model.is_customer_id(cid):
        raise ValidationError(f"id {cid!r} is not one this plugin stores")
    name = _plain(name or "")
    room = LINE_VALUE_MAX - len(cid) - 3                # " (" and ")"
    if not name or name == cid:
        return cid
    if len(name) > room:
        name = name[:room - 1].rstrip() + "…"
    return f"{name} ({cid})"


def _stored_customer(cid) -> dict:
    """The customer stored under `cid`, when the record carries that id itself."""
    customer = _customer(cid)
    if customer.get("id") != cid:
        raise ValidationError(f"customers/{cid}.json is another customer's record")
    return customer


def _line(label: str, value: str) -> dict:
    """A card line, for a value that is shown exactly as it is; else ValidationError."""
    if not isinstance(value, str) or value != _plain(value) or len(value) > LINE_VALUE_MAX:
        raise ValidationError(f"{label}: {value!r} cannot be shown in a card line")
    return {"label": label, "value": value}


def _invoice_lines(sender: str, customer: str, period, total: str, number=None) -> list[dict]:
    """The three lines of a draft; `sender` and `customer` as `_named` gives them."""
    parts = [f"{number} (number already assigned)"] if number is not None else []
    if period:
        parts.append(model.period_label(period))
    return [_line("From", sender), _line("Customer", customer),
            _line("Total" if number is None else "Invoice", ", ".join([*parts, total]))]


def _describe_finalize(args: dict) -> list[dict]:
    draft_id = _key(args.get("draft_id"), "draft_id")
    started = _started(draft_id)
    if started is not None:             # finalize hands that invoice back
        content, number = started["content"], started["invoice_number"]
        company_id = started["company_id"]
    else:
        draft, number = _draft(draft_id), None
        company_id = draft["company_id"]
        content = _content(draft, _company(company_id), _customer(draft["customer_id"]))
    # The Ref and the customer are checked against the content shown, from one reading:
    # the card takes no lock, and a second lookup could find a claim the first did not.
    if (invoice.compute_ref(content) != args.get("approval_ref")
            or not _names_customer(args.get("customer"), content["customer_id"],
                                   content["customer"]["name"])):
        return []
    company = content["company"]
    return _invoice_lines(_named(company["name"], company_id),
                          _named(content["customer"]["name"], content["customer_id"]),
                          content.get("period"), _money(content["totals"]["total"], company),
                          number)


def _describe_discard(args: dict) -> list[dict]:
    draft_id = _key(args.get("draft_id"), "draft_id")
    draft = _draft(draft_id)
    if finalize.is_draft_locked(draft_id):
        return []
    company = _draft_company(draft)
    customer = _stored_customer(draft["customer_id"])
    total = invoice.totals(draft["line_items"], draft["vat_rate"], company["currency"])
    return _invoice_lines(_named(company.get("name"), company["id"]),
                          _named(customer.get("name"), customer["id"]),
                          draft.get("period"), _money(total["total"], company))


def _describe_customer_remove(args: dict) -> list[dict]:
    customer = _stored_customer(args.get("customer"))
    cid = customer["id"]
    if any(d.get("customer_id") == cid for d in _records("drafts")):
        return []
    mine = [r for r in ledger.invoices() if _field(r, "customer_id") == cid]
    issued = "none issued"
    if mine:
        latest = max((_field(r, "invoice_date") or "" for r in mine))
        issued = f"{len(mine)} issued" + (f", the latest dated {latest}" if latest else "")
    return [_line("Customer", _named(customer.get("name"), cid)), _line("Invoices", issued)]


#: The protected tools, each with what says which record a call of it acts on.
DESCRIBED = {"invoice_finalize": _describe_finalize, "invoice_discard": _describe_discard,
             "invoice_customer_remove": _describe_customer_remove}


@tool("describe_call",
      "For Casa, not for a conversation. Casa calls this itself while it writes the "
      "approval card of invoice_finalize, invoice_discard or invoice_customer_remove, "
      "and shows the answer's lines first on the card: the sender, customer, period and "
      "total of the draft, or the customer and how many invoices it was issued. Reads only.",
      {"tool": {"type": "string", "description": "The protected tool about to be called."},
       "arguments": {"type": "object", "description": "That call's arguments."}},
      setup=False)
def describe_call(args):
    try:
        return {"lines": DESCRIBED[args.get("tool")](args.get("arguments"))}
    except Exception:       # a tool or an id nothing has, a file that cannot be read
        return {"lines": []}
