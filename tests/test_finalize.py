# tests/test_finalize.py
"""Finalize under the claim, resume after a crash, idempotency, and the package."""
import copy
import hashlib
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
sys.path.insert(0, str(SERVER))
import email_template  # noqa: E402
import finalize  # noqa: E402
import invoice  # noqa: E402
import invoice_pdf  # noqa: E402
import ledger  # noqa: E402
import model  # noqa: E402
import store  # noqa: E402

PLUGIN_ROOT = str(ROOT)

COMPANY = model.validate_company({
    **copy.deepcopy(model.COMPANY_DEFAULTS),
    "id": "example",
    "name": "Example Holding B.V.",
    "address_lines": ["Keizersgracht 1", "1015 CJ Amsterdam"],
    "country": "Netherlands",
    "vat_id": "NL123456789B01",
    "email": "invoices@example.com",
    "iban": "NL00BANK0417164300",
    "bank": "ABN AMRO",
    "tax_name": "BTW",
})
SECOND = model.validate_company({
    **copy.deepcopy(COMPANY), "id": "second", "name": "Second Co B.V.",
})
CUSTOMER = model.validate_customer({
    "id": "acme",
    "name": "Acme Biotech B.V.",
    "address_lines": ["Testlaan 2", "5678 CD Utrecht"],
    "country": "Netherlands",
    "email": {"to": ["ap@example.com", "ap2@example.com"],
              "cc": ["books@example.com"]},
})
ITEMS = [
    {"description": "Management fee", "detail": "Management services November 2026",
     "qty": "1", "unit_price": "8400.00"},
    {"description": "Travel expenses", "qty": "2", "unit_price": "178.92"},
]
STEPS = ("finalizing", "pdf", "invoice", "draft_deleted", "done")

#: Child: say "ready", wait for the go file, then finalize under the write lock
#: exactly as the dispatcher will, and print the number it got.
CHILD = textwrap.dedent("""
    import json, os, sys, time
    sys.path.insert(0, sys.argv[1])
    import finalize, store
    print("ready", flush=True)
    while not os.path.exists(sys.argv[2]):
        time.sleep(0.005)
    with store.write_lock():
        pkg = finalize.finalize(sys.argv[3], sys.argv[4], sys.argv[5])
    print(pkg["invoice_number"], flush=True)
""")


class Crash(Exception):
    pass


class FinalizeTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data = os.path.join(self.tmp, "data")
        self.handoff = os.path.join(self.tmp, "handoff")
        os.mkdir(self.handoff)
        patcher = mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_DATA": self.data,
                                               "CASA_HANDOFF_DIR": self.handoff})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, finalize, "_STEP_HOOK", None)
        store.write_json("companies/example.json", COMPANY)
        store.write_json("companies/second.json", SECOND)
        store.write_json("customers/acme.json", CUSTOMER)

    # helpers ------------------------------------------------------------
    def new_draft(self, items=ITEMS, company="example", **kw):
        args = {"period": "2026-11", "invoice_date": "2026-11-30"}
        args.update(kw)
        existing = {n[:-5] for n in store.listdir("drafts")} | finalize.used_draft_ids()
        d = invoice.new_draft(store.read_json("customers/acme.json"),
                              store.read_json(f"companies/{company}.json"), None,
                              items=copy.deepcopy(items),
                              existing_ids=frozenset(existing),
                              **args)
        store.write_json(f"drafts/{d['draft_id']}.json", d)
        return d["draft_id"], self.ref(d["draft_id"])

    def ref(self, draft_id):
        d = store.read_json(f"drafts/{draft_id}.json")
        customer = store.read_json(f"customers/{d['customer_id']}.json")
        company = store.read_json(f"companies/{d['company_id']}.json")
        content = invoice.frozen_content(d, company, customer,
                                         email_template.load(customer, PLUGIN_ROOT))
        return invoice.compute_ref(content)

    def finalize(self, draft_id, ref):
        return finalize.finalize(draft_id, ref, PLUGIN_ROOT)

    def files(self, sub):
        return [n for n in store.listdir(sub) if not n.startswith(".")]

    def invoice_bytes(self, company):
        folder = f"invoices/{company}"
        return {name: pathlib.Path(store.path(folder, name)).read_bytes()
                for name in self.files(folder)}

    def assert_same_package(self, first, again):
        self.assertNotEqual(first["pdf_path"], again["pdf_path"])
        self.assertEqual({k: v for k, v in again.items() if k != "pdf_path"},
                         {k: v for k, v in first.items() if k != "pdf_path"})
        self.assertEqual(pathlib.Path(again["pdf_path"]).read_bytes(),
                         pathlib.Path(first["pdf_path"]).read_bytes())

    def crash_at(self, step):
        def hook(name):
            if name == step:
                raise Crash(step)
        finalize._STEP_HOOK = hook

    def assert_complete(self, company, number, draft_id):
        rec = store.read_json(f"invoices/{company}/{number}.json")
        self.assertIsNotNone(rec, number)
        self.assertEqual(rec["company_id"], company)
        self.assertEqual(rec["request_id"], f"invoice:{company}:{number}")
        self.assertEqual(rec["invoice_number"], number)
        self.assertEqual(rec["source_draft"], draft_id)
        with open(store.path(f"invoices/{company}/{number}.pdf"), "rb") as f:
            data = f.read()
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertEqual(rec["pdf_sha256"], hashlib.sha256(data).hexdigest())
        # The stored PDF is exactly the frozen content's rendering.
        self.assertEqual(data, invoice_pdf.render_invoice(rec["content"], number, draft=False))
        self.assertFalse(store.exists(f"drafts/{draft_id}.json"))
        return rec


class TestFinalize(FinalizeTestBase):
    def test_finalize_happy_path(self):
        draft_id, ref = self.new_draft()
        draft = store.read_json(f"drafts/{draft_id}.json")
        expected = invoice.frozen_content(draft, COMPANY, CUSTOMER,
                                          email_template.load(CUSTOMER, PLUGIN_ROOT))
        pkg = self.finalize(draft_id, ref)

        n = "INV-2026-0001"
        self.assertEqual(self.files("invoices/example"), [f"{n}.json", f"{n}.pdf"])
        self.assertEqual(self.files("finalizing/example"), [])
        self.assertEqual(self.files("drafts"), [])
        rec = self.assert_complete("example", n, draft_id)
        self.assertEqual(rec["content"], expected)
        self.assertEqual(invoice.compute_ref(rec["content"]), ref)
        self.assertTrue(rec["finalized_at"])

        self.assertEqual(set(pkg), {"company_id", "invoice_number", "pdf_path", "email",
                                    "request_id", "total"})
        self.assertEqual(pkg["company_id"], "example")
        self.assertEqual(pkg["invoice_number"], n)
        self.assertEqual(pkg["request_id"], f"invoice:example:{n}")
        self.assertEqual(pkg["total"], "10596.99")   # 8757.84 + 21% = 1839.15
        self.assertTrue(pkg["pdf_path"].startswith(os.path.join(self.handoff, "invoices") + os.sep))
        self.assertTrue(pkg["pdf_path"].endswith(f"/{n}.pdf"))
        with open(pkg["pdf_path"], "rb") as f, open(store.path(f"invoices/example/{n}.pdf"), "rb") as g:
            self.assertEqual(f.read(), g.read())
        email = pkg["email"]
        self.assertEqual(email, rec["email"])
        self.assertEqual(email["to"], "ap@example.com, ap2@example.com")
        self.assertEqual(email["cc"], "books@example.com")
        self.assertEqual(email["bcc"], "")
        self.assertEqual(email["from_address"], "invoices@example.com")
        self.assertEqual(email["subject"],
                         f"Invoice {n} — Example Holding B.V. — November 2026")
        self.assertIn("Dear Acme Biotech B.V.,", email["body"])
        self.assertIn("€ 10.596,99", email["body"])
        self.assertIn("30-12-2026", email["body"])

    def test_two_companies_issue_the_same_number_independently(self):
        companies = ("example", "second", "example", "second")
        drafts = [self.new_draft(company=c) for c in companies]
        a1 = self.finalize(*drafts[0])
        before = self.invoice_bytes("example")
        b1 = self.finalize(*drafts[1])
        self.assertEqual(self.invoice_bytes("example"), before)
        a2 = self.finalize(*drafts[2])
        b2 = self.finalize(*drafts[3])
        packages = (a1, b1, a2, b2)
        self.assertEqual([p["invoice_number"] for p in packages],
                         ["INV-2026-0001", "INV-2026-0001", "INV-2026-0002", "INV-2026-0002"])
        expected = ["INV-2026-0001.json", "INV-2026-0001.pdf",
                    "INV-2026-0002.json", "INV-2026-0002.pdf"]
        self.assertEqual(self.files("invoices/example"), expected)
        self.assertEqual(self.files("invoices/second"), expected)
        for company, pkg, (draft_id, ref) in zip(companies, packages, drafts):
            self.assertEqual(pkg["company_id"], company)
            number = pkg["invoice_number"]
            rec = self.assert_complete(company, number, draft_id)
            self.assertEqual(invoice.compute_ref(rec["content"]), ref)
            self.assertEqual(pkg["email"], rec["email"])
            handoff = pathlib.Path(pkg["pdf_path"])
            self.assertEqual(handoff.name, f"{number}.pdf")
            stored = pathlib.Path(store.path(f"invoices/{company}/{number}.pdf"))
            self.assertEqual(handoff.read_bytes(), stored.read_bytes())

    def test_each_company_issues_from_its_own_floor(self):
        for company, floor in (("example", 42), ("second", 8)):
            path = f"companies/{company}.json"
            comp = store.read_json(path)
            comp["numbering"].update(next_seq=floor, seq_year=2026)
            store.write_json(path, comp)
        self.assertEqual(self.finalize(*self.new_draft(company="second"))["invoice_number"],
                         "INV-2026-0008")
        self.assertEqual(self.finalize(*self.new_draft(company="example"))["invoice_number"],
                         "INV-2026-0042")
        self.assertEqual(self.finalize(*self.new_draft(company="second"))["invoice_number"],
                         "INV-2026-0009")

    def test_number_uses_the_drafts_company_pattern(self):
        comp = store.read_json("companies/second.json")
        comp["numbering"]["pattern"] = "S-{seq:3}-{YYYY}"
        store.write_json("companies/second.json", comp)
        draft_id, ref = self.new_draft(company="second")
        self.assertEqual(self.finalize(draft_id, ref)["invoice_number"], "S-001-2026")
        self.assert_complete("second", "S-001-2026", draft_id)

    def test_the_request_id_names_company_and_number_and_is_stored(self):
        pkg = self.finalize(*self.new_draft(company="second"))
        self.assertEqual(pkg["request_id"], "invoice:second:INV-2026-0001")
        self.assertEqual(store.read_json("invoices/second/INV-2026-0001.json")["request_id"],
                         pkg["request_id"])
        self.assertEqual(finalize.package("second", "INV-2026-0001")["request_id"],
                         pkg["request_id"])

    def test_a_crash_at_each_step_resumes_under_the_right_company(self):
        n = "INV-2026-0001"
        for step in STEPS:
            with self.subTest(step=step):
                self.setUp()
                self.finalize(*self.new_draft())
                before = self.invoice_bytes("example")
                draft_id, ref = self.new_draft(company="second")
                self.crash_at(step)
                with self.assertRaises(Crash):
                    self.finalize(draft_id, ref)
                finalize._STEP_HOOK = None
                self.assertEqual(self.files("finalizing/example"), [])
                self.assertEqual(self.files("finalizing/second"),
                                 [] if step == "done" else [f"{n}.json"])
                pkg = self.finalize(draft_id, ref)
                self.assertEqual(pkg["company_id"], "second")
                self.assertEqual(pkg["invoice_number"], n)
                self.assertEqual(pkg["request_id"], "invoice:second:INV-2026-0001")
                self.assertEqual(self.files("invoices/second"), [f"{n}.json", f"{n}.pdf"])
                rec = self.assert_complete("second", n, draft_id)
                self.assertEqual(invoice.compute_ref(rec["content"]), ref)
                self.assertEqual(self.invoice_bytes("example"), before)
                self.assertEqual(self.files("finalizing/second"), [])

    def test_a_retry_returns_this_companys_invoice_when_another_has_the_number(self):
        other = self.finalize(*self.new_draft())
        draft_id, ref = self.new_draft(company="second")
        first = self.finalize(draft_id, ref)
        self.assertEqual(other["invoice_number"], "INV-2026-0001")
        self.assertEqual(first["invoice_number"], "INV-2026-0001")
        with self.assertRaises(finalize.RefMismatch):
            self.finalize(draft_id, "0" * 32)
        self.assertEqual(len(os.listdir(os.path.join(self.handoff, "invoices"))), 2)
        again = self.finalize(draft_id, ref)
        self.assertEqual(again["company_id"], "second")
        self.assert_same_package(first, again)
        self.assertEqual(self.files("invoices"), ["example", "second"])
        for company in ("example", "second"):
            self.assertEqual(self.files(f"invoices/{company}"),
                             ["INV-2026-0001.json", "INV-2026-0001.pdf"])
            self.assertEqual(self.files(f"finalizing/{company}"), [])

    def test_a_sender_switch_after_approval_is_refused(self):
        draft_id, ref = self.new_draft(company="example")
        path = f"drafts/{draft_id}.json"
        draft = store.read_json(path)
        draft["company_id"] = "second"
        store.write_json(path, draft)
        with self.assertRaises(finalize.RefMismatch):
            self.finalize(draft_id, ref)
        self.assertEqual(self.files("invoices/example") + self.files("invoices/second"), [])
        self.assertEqual(self.files("finalizing/example") + self.files("finalizing/second"), [])
        self.assertEqual(store.read_json(path), draft)

    def test_missing_draft_company_is_named(self):
        draft = self.new_draft(company="second")
        store.delete("companies/second.json")
        with self.assertRaisesRegex(model.ValidationError, "no company second"):
            self.finalize(*draft)
        self.assertEqual(self.files("invoices"), [])
        self.assertEqual(self.files("finalizing"), [])

    def test_a_record_laid_out_as_the_production_move_leaves_it_packages(self):
        issued = self.finalize(*self.new_draft())
        path = "invoices/example/INV-2026-0001.json"
        rec = store.read_json(path)
        del rec["content"]["company"]["id"]
        rec["request_id"] = "invoice-INV-2026-0001"
        store.write_json(path, rec)
        pkg = finalize.package("example", "INV-2026-0001")
        self.assertEqual(pkg["company_id"], "example")
        self.assertEqual(pkg["request_id"], "invoice-INV-2026-0001")
        self.assertEqual(pkg["email"], issued["email"])
        retry = self.finalize(rec["source_draft"], invoice.compute_ref(rec["content"]))
        self.assert_same_package(pkg, retry)
        self.assertEqual(store.read_json(path), rec)

    def test_a_stuck_claim_in_one_company_blocks_every_finalize(self):
        issued = self.new_draft(company="second")
        self.finalize(*issued)
        before = self.invoice_bytes("second")
        pending = self.new_draft()
        self.crash_at("finalizing")
        with self.assertRaises(Crash):
            self.finalize(*pending)
        finalize._STEP_HOOK = None
        path = "finalizing/example/INV-2026-0001.json"
        claim = store.read_json(path)
        store.write_json("invoices/example/INV-2026-0001.json", {**claim, "content": {}})
        new = self.new_draft(company="second")
        for draft in (new, issued):
            with self.subTest(draft=draft[0]):
                with self.assertRaises(store.StoreError) as cm:
                    self.finalize(*draft)
                self.assertIn(path, str(cm.exception))
                self.assertIn("invoices/example/INV-2026-0001.json", str(cm.exception))
                self.assertEqual(store.read_json(path), claim)
                self.assertEqual(self.invoice_bytes("second"), before)
                self.assertEqual(self.files("finalizing/second"), [])
                self.assertEqual(self.files("drafts"),
                                 sorted([f"{pending[0]}.json", f"{new[0]}.json"]))
                self.assertEqual(len(os.listdir(os.path.join(self.handoff, "invoices"))), 1)

    def test_a_stray_copy_of_another_invoice_among_the_claims_stops_recovery(self):
        n = "INV-2026-0001"
        self.finalize(*self.new_draft())
        issued = self.invoice_bytes("example")
        draft_id, ref = self.new_draft(company="second")
        self.crash_at("pdf")
        with self.assertRaises(Crash):
            self.finalize(draft_id, ref)
        finalize._STEP_HOOK = None
        claim = store.read_json(f"finalizing/second/{n}.json")
        pending = self.invoice_bytes("second")
        self.assertEqual(list(pending), [f"{n}.pdf"])
        stray = "finalizing/second/000-backup.json"
        store.write_json(stray, store.read_json(f"invoices/example/{n}.json"))
        for call in (finalize.resume_pending, lambda: self.finalize(draft_id, ref)):
            with self.assertRaisesRegex(store.StoreError, stray):
                call()
            self.assertEqual(store.read_json(f"finalizing/second/{n}.json"), claim)
            self.assertEqual(self.invoice_bytes("second"), pending)
            self.assertEqual(self.invoice_bytes("example"), issued)
            self.assertTrue(store.exists(f"drafts/{draft_id}.json"))
        store.delete(stray)                 # resolved by hand: the claim completes as approved
        self.assertEqual(self.finalize(draft_id, ref)["invoice_number"], n)
        self.assertEqual(self.assert_complete("second", n, draft_id)["content"], claim["content"])

    def test_a_claim_copied_to_another_company_stops_recovery(self):
        n = "INV-2026-0001"
        other = self.new_draft()
        draft_id, ref = self.new_draft(company="second")
        self.crash_at("invoice")
        with self.assertRaises(Crash):
            self.finalize(draft_id, ref)
        finalize._STEP_HOOK = None
        claim = store.read_json(f"finalizing/second/{n}.json")
        before = self.invoice_bytes("second")
        self.assertEqual(list(before), [f"{n}.json", f"{n}.pdf"])
        stray = f"finalizing/example/{n}.json"
        store.write_json(stray, claim)
        for call in (finalize.resume_pending, lambda: self.finalize(draft_id, ref),
                     lambda: self.finalize(*other)):
            with self.assertRaisesRegex(store.StoreError, stray):
                call()
            self.assertEqual(store.read_json(f"finalizing/second/{n}.json"), claim)
            self.assertEqual(self.invoice_bytes("second"), before)
            self.assertEqual(self.files("invoices/example"), [])
        store.delete(stray)                 # resolved by hand: each company issues its own
        pkg = self.finalize(draft_id, ref)
        self.assertEqual((pkg["company_id"], pkg["request_id"]), ("second", f"invoice:second:{n}"))
        pkg = self.finalize(*other)
        self.assertEqual((pkg["company_id"], pkg["request_id"]), ("example", f"invoice:example:{n}"))

    def test_an_issued_file_that_is_not_the_claims_invoice_is_named(self):
        n = "INV-2026-0001"
        draft_id, ref = self.new_draft(company="second")
        self.crash_at("invoice")
        with self.assertRaises(Crash):
            self.finalize(draft_id, ref)
        finalize._STEP_HOOK = None
        path, claim_path = f"invoices/second/{n}.json", f"finalizing/second/{n}.json"
        issued, claim = store.read_json(path), store.read_json(claim_path)
        # The content is the claim's, so only the check on reading can tell.
        for wrong, text in (({"company_id": "example"}, "not a record of company second"),
                            ({"invoice_number": "INV-2026-0009"}, f"not the record of {n}")):
            with self.subTest(wrong=wrong):
                store.write_json(path, {**issued, **wrong})
                with self.assertRaisesRegex(store.StoreError, f"^{path}: {text}$"):
                    finalize.resume_pending()
                self.assertEqual(store.read_json(claim_path), claim)
                self.assertTrue(store.exists(f"drafts/{draft_id}.json"))

    def test_resume_precedes_even_the_first_lookup(self):
        draft = self.new_draft()
        with mock.patch.object(finalize, "resume_pending", side_effect=Crash) as resume, \
                mock.patch.object(store, "read_json", wraps=store.read_json) as read, \
                mock.patch.object(store, "listdir", wraps=store.listdir) as listing:
            with self.assertRaises(Crash):
                self.finalize(*draft)
            resume.assert_called_once_with()
            read.assert_not_called()
            listing.assert_not_called()

    def test_a_claim_in_any_company_locks_its_draft_and_uses_its_id(self):
        example_draft, ref = self.new_draft()
        self.finalize(example_draft, ref)
        second_draft, ref = self.new_draft(company="second")
        self.crash_at("finalizing")
        with self.assertRaises(Crash):
            self.finalize(second_draft, ref)
        self.assertEqual(self.files("finalizing/example"), [])
        self.assertEqual(self.files("finalizing/second"), ["INV-2026-0001.json"])
        self.assertEqual(self.files("invoices/second"), [])
        claim = store.read_json("finalizing/second/INV-2026-0001.json")
        self.assertEqual(claim["company_id"], "second")
        self.assertEqual(claim["invoice_number"], "INV-2026-0001")
        self.assertEqual(claim["request_id"], "invoice:second:INV-2026-0001")
        self.assertEqual(claim["source_draft"], second_draft)
        self.assertEqual(invoice.compute_ref(claim["content"]), ref)
        self.assertTrue(finalize.is_draft_locked(second_draft))
        self.assertFalse(finalize.is_draft_locked(example_draft))
        self.assertEqual(finalize.used_draft_ids(), {example_draft, second_draft})

    def test_ref_mismatch_refuses_and_writes_nothing(self):
        draft_id, ref = self.new_draft()
        before = store.read_json(f"drafts/{draft_id}.json")
        with self.assertRaises(finalize.RefMismatch) as cm:
            self.finalize(draft_id, "0" * 32)
        self.assertIn("summary", str(cm.exception))
        self.assertIn("approv", str(cm.exception))
        # Content approved, then the customer's address changed: the Ref
        # covers the snapshot, so the old approval no longer holds.
        cust = store.read_json("customers/acme.json")
        cust["address_lines"] = ["Elsewhere 1"]
        store.write_json("customers/acme.json", cust)
        with self.assertRaises(finalize.RefMismatch):
            self.finalize(draft_id, ref)
        self.assertEqual(self.files("invoices/example"), [])
        self.assertEqual(self.files("finalizing/example"), [])
        self.assertEqual(store.read_json(f"drafts/{draft_id}.json"), before)
        self.assertEqual(os.listdir(self.handoff), [])

    def test_missing_draft_refused(self):
        with self.assertRaises(model.ValidationError) as cm:
            self.finalize("ZZZZ", "0" * 32)
        self.assertIn("ZZZZ", str(cm.exception))
        self.assertEqual(self.files("invoices/example"), [])

    def test_crash_at_each_step_resumes_same_number(self):
        for step in STEPS:
            with self.subTest(step=step):
                self.setUp()
                a, ref_a = self.new_draft()
                self.crash_at(step)
                with self.assertRaises(Crash):
                    self.finalize(a, ref_a)
                finalize._STEP_HOOK = None
                b, ref_b = self.new_draft(items=ITEMS[:1])
                pkg = self.finalize(b, ref_b)
                self.assertEqual(pkg["invoice_number"], "INV-2026-0002")
                rec_a = self.assert_complete("example", "INV-2026-0001", a)
                self.assertEqual(invoice.compute_ref(rec_a["content"]), ref_a)
                self.assert_complete("example", "INV-2026-0002", b)
                self.assertEqual(self.files("invoices/example"), [
                    "INV-2026-0001.json", "INV-2026-0001.pdf",
                    "INV-2026-0002.json", "INV-2026-0002.pdf"])
                self.assertEqual(self.files("finalizing/example"), [])
                self.assertEqual(self.files("drafts"), [])

    def test_crash_then_retry_same_draft(self):
        for step in STEPS:
            with self.subTest(step=step):
                self.setUp()
                a, ref_a = self.new_draft()
                self.crash_at(step)
                with self.assertRaises(Crash):
                    self.finalize(a, ref_a)
                finalize._STEP_HOOK = None
                if step != "done":
                    claim = store.read_json("finalizing/example/INV-2026-0001.json")
                    self.assertEqual((claim.get("seq"), claim.get("seq_year")), (1, 2026))
                pkg = self.finalize(a, ref_a)
                self.assertEqual(pkg["invoice_number"], "INV-2026-0001")
                rec = self.assert_complete("example", "INV-2026-0001", a)
                self.assertEqual((rec.get("seq"), rec.get("seq_year")), (1, 2026))
                self.assertEqual(self.files("finalizing/example"), [])

    def test_crash_during_resume_still_converges(self):
        a, ref_a = self.new_draft()
        self.crash_at("finalizing")
        with self.assertRaises(Crash):
            self.finalize(a, ref_a)
        self.crash_at("invoice")
        with self.assertRaises(Crash):
            finalize.resume_pending()
        finalize._STEP_HOOK = None
        self.assertEqual(finalize.resume_pending(), ["INV-2026-0001"])
        self.assert_complete("example", "INV-2026-0001", a)
        self.assertEqual(finalize.resume_pending(), [])

    def test_resume_rerenders_missing_pdf(self):
        a, ref_a = self.new_draft()
        self.crash_at("finalizing")
        with self.assertRaises(Crash):
            self.finalize(a, ref_a)
        finalize._STEP_HOOK = None
        self.assertFalse(store.exists("invoices/example/INV-2026-0001.pdf"))
        # The live data changes before the resume: the frozen content wins.
        cust = store.read_json("customers/acme.json")
        cust["name"] = "Renamed B.V."
        store.write_json("customers/acme.json", cust)
        self.assertEqual(finalize.resume_pending(), ["INV-2026-0001"])
        rec = self.assert_complete("example", "INV-2026-0001", a)
        self.assertEqual(rec["content"]["customer"]["name"], "Acme Biotech B.V.")

    def test_resume_refuses_a_different_invoice_under_the_claimed_number(self):
        a, ref_a = self.new_draft()
        self.crash_at("finalizing")
        with self.assertRaises(Crash):
            self.finalize(a, ref_a)
        finalize._STEP_HOOK = None
        store.write_json("invoices/example/INV-2026-0001.json",
                         {"invoice_number": "INV-2026-0001", "legacy": True,
                          "content": {"line_items": []}})
        with self.assertRaises(store.StoreError):
            finalize.resume_pending()
        self.assertEqual(self.files("finalizing/example"), ["INV-2026-0001.json"])
        self.assertTrue(store.exists(f"drafts/{a}.json"))

    def test_resume_refuses_the_same_content_issued_from_another_draft(self):
        a, ref_a = self.new_draft()
        self.crash_at("finalizing")
        with self.assertRaises(Crash):
            self.finalize(a, ref_a)
        finalize._STEP_HOOK = None
        claim = store.read_json("finalizing/example/INV-2026-0001.json")
        store.write_json("invoices/example/INV-2026-0001.json", {**claim, "source_draft": "ZZZZ"})
        with self.assertRaises(store.StoreError):
            finalize.resume_pending()
        self.assertEqual(self.files("finalizing/example"), ["INV-2026-0001.json"])
        self.assertTrue(store.exists(f"drafts/{a}.json"))

    def test_finalize_same_draft_twice_returns_same_package(self):
        draft_id, ref = self.new_draft()
        first = self.finalize(draft_id, ref)
        second = self.finalize(draft_id, ref)
        self.assert_same_package(first, second)
        self.assertEqual(self.files("invoices/example"), ["INV-2026-0001.json", "INV-2026-0001.pdf"])

    def test_reused_draft_id_with_different_content_refused(self):
        a, ref_a = self.new_draft()
        old = self.finalize(a, ref_a)
        # A new draft that drew the same id (e.g. Task 9 not excluding it).
        b, _ = self.new_draft(items=ITEMS[:1])
        d = store.read_json(f"drafts/{b}.json")
        store.delete(f"drafts/{b}.json")
        d["draft_id"] = a
        store.write_json(f"drafts/{a}.json", d)
        ref_new = self.ref(a)
        self.assertNotEqual(ref_new, ref_a)
        with self.assertRaises(finalize.RefMismatch) as cm:
            self.finalize(a, ref_new)
        self.assertIn("already issued as example/INV-2026-0001 ", str(cm.exception))
        self.assertIn("new draft", str(cm.exception))
        self.assertEqual(self.files("invoices/example"), ["INV-2026-0001.json", "INV-2026-0001.pdf"])
        self.assertEqual(store.read_json(f"drafts/{a}.json"), d)
        self.assertEqual(len(os.listdir(os.path.join(self.handoff, "invoices"))), 1)
        # The genuine retry with the original Ref still returns the package.
        self.assert_same_package(old, self.finalize(a, ref_a))

    def test_resume_never_reuses_a_foreign_pdf(self):
        a, ref_a = self.new_draft()
        self.crash_at("finalizing")
        with self.assertRaises(Crash):
            self.finalize(a, ref_a)
        finalize._STEP_HOOK = None
        store.write_bytes("invoices/example/INV-2026-0001.pdf", b"%PDF-1.4 foreign")
        self.assertEqual(finalize.resume_pending(), ["INV-2026-0001"])
        self.assert_complete("example", "INV-2026-0001", a)   # bytes == render_invoice(content)

    def run_children(self, drafts):
        go = os.path.join(self.tmp, "go")
        env = dict(os.environ)
        children = [subprocess.Popen(
            [sys.executable, "-c", CHILD, str(SERVER), go, draft_id, ref, PLUGIN_ROOT],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            for draft_id, ref in drafts]
        try:
            for c in children:
                self.assertEqual(c.stdout.readline().strip(), "ready")
            pathlib.Path(go).touch()
            outs = [c.communicate(timeout=60) for c in children]
        finally:
            for c in children:
                if c.poll() is None:
                    c.kill()
                    c.wait()
        for c, (out, err) in zip(children, outs):
            self.assertEqual(c.returncode, 0, err)
        return [out.strip() for out, _ in outs]

    def test_two_processes_same_draft_one_invoice(self):
        draft = self.new_draft()
        numbers = self.run_children([draft, draft])
        self.assertEqual(numbers, ["INV-2026-0001", "INV-2026-0001"])
        self.assertEqual(self.files("invoices/example"), ["INV-2026-0001.json", "INV-2026-0001.pdf"])
        self.assertEqual(self.files("finalizing/example"), [])

    def test_two_processes_different_drafts_two_invoices(self):
        drafts = [self.new_draft(company="second"), self.new_draft(ITEMS[:1], company="second")]
        numbers = self.run_children(drafts)
        self.assertEqual(sorted(numbers), ["INV-2026-0001", "INV-2026-0002"])
        self.assertEqual(self.files("invoices/second"), [
            "INV-2026-0001.json", "INV-2026-0001.pdf",
            "INV-2026-0002.json", "INV-2026-0002.pdf"])
        for number, (draft_id, ref) in zip(numbers, drafts):
            rec = self.assert_complete("second", number, draft_id)
            self.assertEqual(invoice.compute_ref(rec["content"]), ref)
        self.assertEqual(self.files("finalizing/second"), [])

    def test_edit_refused_while_finalizing(self):
        a, ref_a = self.new_draft()
        b, _ = self.new_draft()
        self.assertFalse(finalize.is_draft_locked(a))
        self.crash_at("finalizing")
        with self.assertRaises(Crash):
            self.finalize(a, ref_a)
        self.assertTrue(finalize.is_draft_locked(a))
        self.assertFalse(finalize.is_draft_locked(b))
        finalize._STEP_HOOK = None
        finalize.resume_pending()
        self.assertFalse(finalize.is_draft_locked(a))

    def test_used_draft_ids_cover_issued_and_claimed(self):
        a, ref_a = self.new_draft()
        b, ref_b = self.new_draft()
        self.finalize(a, ref_a)
        self.crash_at("finalizing")
        with self.assertRaises(Crash):
            self.finalize(b, ref_b)
        self.assertEqual(finalize.used_draft_ids(), {a, b})

    def test_snapshot_survives_customer_change(self):
        draft_id, ref = self.new_draft()
        pkg = self.finalize(draft_id, ref)
        with open(pkg["pdf_path"], "rb") as f:
            first_pdf = f.read()
        cust = store.read_json("customers/acme.json")
        cust["address_lines"] = ["Somewhere Else 9", "1000 AA Amsterdam"]
        cust["email"] = {"to": ["new@example.com"], "cc": [], "bcc": []}
        cust["email_template"] = "Subject: changed\n\nchanged"
        store.write_json("customers/acme.json", cust)
        comp = store.read_json("companies/example.json")
        comp["iban"] = "NL00BANK0999999999"
        store.write_json("companies/example.json", comp)
        again = finalize.package("example", pkg["invoice_number"])
        self.assertNotEqual(again["pdf_path"], pkg["pdf_path"])   # a fresh handoff copy
        with open(again["pdf_path"], "rb") as f:
            self.assertEqual(f.read(), first_pdf)
        self.assertEqual(again["email"], pkg["email"])
        self.assertEqual(again["total"], pkg["total"])

    def test_package_refuses_legacy(self):
        store.write_json("invoices/example/INV-2026-0011.json",
                         {"invoice_number": "INV-2026-0011", "legacy": True})
        with self.assertRaises(model.ValidationError) as cm:
            finalize.package("example", "INV-2026-0011")
        self.assertIn("lesina-invoice", str(cm.exception))
        self.assertIn("Sent", str(cm.exception))
        self.assertEqual(os.listdir(self.handoff), [])

    def test_package_unknown_number(self):
        with self.assertRaises(model.ValidationError) as cm:
            finalize.package("example", "INV-2026-0099")
        self.assertIn("INV-2026-0099", str(cm.exception))

    def test_package_does_not_fall_back_to_another_company(self):
        self.finalize(*self.new_draft())
        with self.assertRaisesRegex(model.ValidationError, "INV-2026-0001"):
            finalize.package("second", "INV-2026-0001")
        with self.assertRaisesRegex(model.ValidationError, "example/"):
            finalize.package("example/", "INV-2026-0001")

    def test_retry_and_package_use_the_invoice_folder_as_company(self):
        draft_id, ref = self.new_draft(company="second")
        issued = self.finalize(draft_id, ref)
        path = "invoices/second/INV-2026-0001.json"
        rec = store.read_json(path)
        del rec["company_id"]
        rec["content"]["company"]["id"] = "example"
        ref = invoice.compute_ref(rec["content"])
        store.write_json(path, rec)
        self.assert_same_package(issued, finalize.package("second", "INV-2026-0001"))
        self.assert_same_package(issued, self.finalize(draft_id, ref))
        self.assertEqual(store.read_json(path), rec)
        store.write_json(path, {**rec, "company_id": "example"})
        with self.assertRaisesRegex(store.StoreError, f"^{path}: not a record of company second$"):
            self.finalize(draft_id, ref)

    def test_package_refuses_a_pdf_that_does_not_match(self):
        draft_id, ref = self.new_draft()
        pkg = self.finalize(draft_id, ref)
        store.write_bytes(f"invoices/example/{pkg['invoice_number']}.pdf", b"%PDF-1.4 other")
        with self.assertRaises(store.StoreError):
            finalize.package("example", pkg["invoice_number"])

    def test_publish_failure_keeps_invoice(self):
        draft_id, ref = self.new_draft()
        missing = os.path.join(self.tmp, "no-handoff")
        with mock.patch.dict(os.environ, {"CASA_HANDOFF_DIR": missing}):
            with self.assertRaises(finalize.PublishError) as cm:
                self.finalize(draft_id, ref)
        self.assertIn("invoice_package", str(cm.exception))
        self.assertIn("example/INV-2026-0001: the invoice is issued", str(cm.exception))
        self.assert_complete("example", "INV-2026-0001", draft_id)
        self.assertEqual(self.files("finalizing/example"), [])
        # Retrying finalize, or invoice_package, publishes it.
        self.assertEqual(self.finalize(draft_id, ref)["invoice_number"],
                         "INV-2026-0001")
        self.assertTrue(os.path.isfile(finalize.package("example", "INV-2026-0001")["pdf_path"]))

    def test_next_number_counts_finalizing_records(self):
        a, ref_a = self.new_draft()
        self.crash_at("finalizing")
        with self.assertRaises(Crash):
            self.finalize(a, ref_a)
        finalize._STEP_HOOK = None
        claim = store.read_json("finalizing/example/INV-2026-0001.json")
        # Even were the resume skipped, the claim holds its number.
        b, ref_b = self.new_draft(items=ITEMS[:1])
        with mock.patch.object(finalize, "resume_pending", return_value=[]):
            self.crash_at("finalizing")
            with self.assertRaises(Crash):
                self.finalize(b, ref_b)
        finalize._STEP_HOOK = None
        self.assertEqual(self.files("finalizing/example"), ["INV-2026-0001.json", "INV-2026-0002.json"])
        self.assertEqual(store.read_json("finalizing/example/INV-2026-0001.json"), claim)
        self.assertEqual(store.read_json("finalizing/example/INV-2026-0002.json")["source_draft"], b)

    def test_resume_uses_each_claims_folder_for_the_same_number(self):
        drafts = {c: self.new_draft(company=c) for c in ("example", "second")}
        self.crash_at("finalizing")
        # Leave both claims open together, without resuming the first one.
        with mock.patch.object(finalize, "resume_pending", return_value=[]):
            for company, draft in drafts.items():
                with self.assertRaises(Crash):
                    self.finalize(*draft)
                self.assertEqual(self.files(f"finalizing/{company}"), ["INV-2026-0001.json"])
        finalize._STEP_HOOK = None
        path = "finalizing/second/INV-2026-0001.json"
        claim = store.read_json(path)
        del claim["company_id"]
        claim["content"]["company"]["id"] = "example"
        store.write_json(path, claim)
        self.assertEqual(finalize.resume_pending(), ["INV-2026-0001", "INV-2026-0001"])
        for company, (draft_id, ref) in drafts.items():
            rec = self.assert_complete(company, "INV-2026-0001", draft_id)
            if company == "second":
                self.assertEqual(rec["content"], claim["content"])
            else:
                self.assertEqual(invoice.compute_ref(rec["content"]), ref)
            self.assertEqual(self.files(f"finalizing/{company}"), [])
        self.assertEqual(finalize.used_draft_ids(), {draft[0] for draft in drafts.values()})

    def test_already_claimed_draft_checks_ref_and_returns_its_package(self):
        draft_id, ref = self.new_draft(company="second")
        self.crash_at("invoice")
        with self.assertRaises(Crash):
            self.finalize(draft_id, ref)
        finalize._STEP_HOOK = None
        # Exercise the claim side of the lookup alone, with the PDF and record on disk.
        with mock.patch.object(finalize, "resume_pending", return_value=[]), \
                mock.patch.object(ledger, "invoices", return_value=[]):
            with self.assertRaises(finalize.RefMismatch):
                self.finalize(draft_id, "0" * 32)
            self.assertEqual(os.listdir(self.handoff), [])
            pkg = self.finalize(draft_id, ref)
        self.assertEqual(pkg["company_id"], "second")
        self.assertEqual(pkg["invoice_number"], "INV-2026-0001")
        self.assertEqual(self.files("invoices/second"), ["INV-2026-0001.json", "INV-2026-0001.pdf"])

    def test_numbering_floor_and_year(self):
        comp = store.read_json("companies/example.json")
        comp["numbering"] = {"pattern": "INV-{YYYY}-{seq:4}", "next_seq": 12, "seq_year": 2026}
        store.write_json("companies/example.json", comp)
        a, ref_a = self.new_draft()
        self.assertEqual(self.finalize(a, ref_a)["invoice_number"],
                         "INV-2026-0012")
        rec = self.assert_complete("example", "INV-2026-0012", a)
        self.assertEqual((rec.get("seq"), rec.get("seq_year")), (12, 2026))
        b, ref_b = self.new_draft(invoice_date="2027-01-04", period="2026-12")
        self.assertEqual(self.finalize(b, ref_b)["invoice_number"],
                         "INV-2027-0001")
        rec = self.assert_complete("example", "INV-2027-0001", b)
        self.assertEqual((rec.get("seq"), rec.get("seq_year")), (1, 2027))

    def test_data_dir_template_change_after_approval_refused(self):
        draft_id, ref = self.new_draft()
        os.makedirs(store.path("templates"), exist_ok=True)
        with open(store.path("templates/email.md"), "w", encoding="utf-8") as f:
            f.write("Subject: {invoice_number}\n\nChanged after approval.\n")
        with self.assertRaises(finalize.RefMismatch):
            self.finalize(draft_id, ref)
        self.assertEqual(self.files("invoices/example"), [])
        self.assertEqual(self.files("finalizing/example"), [])

    def test_email_rendered_from_frozen_template_not_reloaded(self):
        draft_id, ref = self.new_draft()
        content = invoice.frozen_content(
            store.read_json(f"drafts/{draft_id}.json"), COMPANY, CUSTOMER,
            email_template.load(CUSTOMER, PLUGIN_ROOT))
        self.assertIn("Subject: ", content["email_template"])
        with mock.patch.object(email_template, "load",
                               return_value=content["email_template"]) as load:
            pkg = self.finalize(draft_id, ref)
        rec = store.read_json(f"invoices/example/{pkg['invoice_number']}.json")
        self.assertEqual(rec["content"]["email_template"], content["email_template"])
        self.assertLessEqual(load.call_count, 1)    # only to freeze the content

    def test_email_from_template_at_finalize_time(self):
        os.makedirs(store.path("templates"), exist_ok=True)
        with open(store.path("templates/email.md"), "w", encoding="utf-8") as f:
            f.write("Subject: {invoice_number} for {customer_name}\n\nPay {total}.\n")
        draft_id, ref = self.new_draft()
        pkg = self.finalize(draft_id, ref)
        self.assertEqual(pkg["email"]["subject"], "INV-2026-0001 for Acme Biotech B.V.")
        self.assertEqual(pkg["email"]["body"], "Pay € 10.596,99.\n")
        os.unlink(store.path("templates/email.md"))
        self.assertEqual(finalize.package("example", "INV-2026-0001")["email"], pkg["email"])


if __name__ == "__main__":
    unittest.main()
