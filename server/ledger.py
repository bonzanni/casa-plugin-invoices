"""Read-only views of companies, issued invoices and open finalize claims."""
import os

import model
import store


class NoInvoice(model.ValidationError):
    """The reference names no invoice of any company."""


def _json_stems(folder: str) -> list[str]:
    return [name.removesuffix(".json") for name in store.listdir(folder)
            if not name.startswith(".") and name.endswith(".json")
            and os.path.isfile(store.path(folder, name))]


def company_ids() -> list[str]:
    return [cid for cid in _json_stems("companies") if model.is_company_id(cid)]


def company(company_id: str) -> dict:
    if model.is_company_id(company_id):
        record = store.read_json(f"companies/{company_id}.json")
        if record is not None:
            if not isinstance(record, dict) or record.get("id") != company_id:
                raise store.StoreError(
                    f"companies/{company_id}.json: not the record of company {company_id}")
            return record
    raise model.ValidationError(f"no company {company_id} (see invoice_company_list)")


def companies() -> list[dict]:
    return [company(cid) for cid in company_ids()]


def invoice_rel(company_id: str, number: str, ext: str = "json") -> str:
    return f"invoices/{company_id}/{number}.{ext}"


def claim_rel(company_id: str, number: str) -> str:
    return f"finalizing/{company_id}/{number}.json"


def _folders(root: str, company_id: str | None = None) -> list[str]:
    names = store.listdir(root) if company_id is None else [company_id]
    return [cid for cid in names if model.is_company_id(cid)
            and os.path.isdir(store.path(root, cid))]


def read(root: str, company_id: str, number: str) -> dict | None:
    """The record `<root>/<company_id>/<number>.json` ("invoices" or "finalizing"), or
    None when there is none. Every read of one goes through here: a record must be where
    it says it is, or a copy under another name or company would be taken for that
    invoice. One that stores no company_id gets its folder's, in memory only."""
    rel = f"{root}/{company_id}/{number}.json"
    record = store.read_json(rel)
    if record is None:
        return None
    if not isinstance(record, dict):
        raise store.StoreError(f"{rel}: not an invoice record")
    if record.get("invoice_number", number) != number:
        raise store.StoreError(f"{rel}: not the record of {number}")
    if record.get("company_id", company_id) != company_id:
        raise store.StoreError(f"{rel}: not a record of company {company_id}")
    if "seq" in record or "seq_year" in record:
        seq, year = record.get("seq"), record.get("seq_year")
        if (type(seq) is not int or seq < 1
                or type(year) is not int or not 1000 <= year <= 9999):
            raise store.StoreError(
                f"{rel}: set seq to a whole number from 1 and seq_year to a four-digit year")
    record["company_id"] = company_id
    return record


def _records(root: str, company_id: str | None) -> list[dict]:
    found = (read(root, cid, number) for cid in _folders(root, company_id)
             for number in _json_stems(f"{root}/{cid}"))
    return [r for r in found if r is not None]  # A claim can disappear between listing and reading.


def invoices(company_id: str | None = None) -> list[dict]:
    return _records("invoices", company_id)


def claims(company_id: str | None = None) -> list[dict]:
    return _records("finalizing", company_id)


def issued(company_id: str) -> list[tuple[str, int | None, int | None]]:
    """Numbers taken by invoices and claims, including older ones without a sequence."""
    return [(number, record.get("seq_year"), record.get("seq"))
            for root in ("invoices", "finalizing")
            for cid in _folders(root, company_id)
            for number in _json_stems(f"{root}/{cid}")
            if (record := read(root, cid, number)) is not None]


def resolve(ref) -> tuple[str, str]:
    """Resolve a bare or company-qualified number to one issued invoice."""
    missing = NoInvoice(f"no invoice {ref}")
    if not isinstance(ref, str) or "\x00" in ref:
        raise missing
    parts = ref.split("/")
    if len(parts) > 2 or any(not part or part.startswith(".") for part in parts):
        raise missing
    number = parts[-1]
    if len(parts) == 2:
        if not model.is_company_id(parts[0]):
            raise missing
        candidates = [parts[0]]
    else:
        candidates = sorted(set(_folders("finalizing")) | set(_folders("invoices")))

    matches = [cid for cid in candidates
               if os.path.isfile(store.path(claim_rel(cid, number)))
               or os.path.isfile(store.path(invoice_rel(cid, number)))]
    if not matches:
        raise missing
    if len(matches) > 1:
        choices = ", ".join(f"{cid}/{number}" for cid in matches)
        raise model.ValidationError(f"ambiguous invoice {ref}: use one of {choices}")
    cid = matches[0]
    if not os.path.isfile(store.path(invoice_rel(cid, number))):
        raise model.ValidationError(
            f"invoice {cid}/{number}: that finalize is not complete; finalize the draft again")
    return cid, number
