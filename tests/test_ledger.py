"""Company folders, issued invoices, open claims and invoice references."""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

SERVER = pathlib.Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER))
import ledger  # noqa: E402
import model  # noqa: E402
import store  # noqa: E402


class TestLedger(unittest.TestCase):
    def setUp(self):
        data = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_DATA": data}))

    def test_each_company_lists_only_its_own_numbers(self):
        store.write_json("invoices/a/INV-2026-0001.json", {})
        store.write_json("invoices/b/INV-2026-0001.json", {})
        store.write_json("finalizing/b/INV-2026-0002.json", {})
        self.assertEqual(ledger.issued("a"), [("INV-2026-0001", None, None)])
        self.assertEqual(sorted(ledger.issued("b")), [("INV-2026-0001", None, None),
                                                     ("INV-2026-0002", None, None)])
        self.assertEqual(len(ledger.invoices()), 2)
        self.assertEqual(ledger.claims(), [{"company_id": "b"}])

    def test_issued_reads_the_sequence_of_invoices_and_claims(self):
        store.write_json("invoices/a/N1.json", {"seq_year": 1000, "seq": 1})
        store.write_json("finalizing/a/N2.json", {"seq_year": 9999, "seq": 42})
        self.assertCountEqual(ledger.issued("a"), [("N1", 1000, 1), ("N2", 9999, 42)])

    def test_a_missing_or_invalid_sequence_field_names_the_file(self):
        bad = [{"seq": 1}, {"seq_year": 2026}, {"seq": None, "seq_year": None}]
        bad += [{"seq": s, "seq_year": 2026} for s in (None, True, 0, -1, 1.0, "1")]
        bad += [{"seq": 1, "seq_year": y} for y in (None, True, 999, 10000, 2026.0, "2026")]
        for root in ("invoices", "finalizing"):
            rel = f"{root}/a/N1.json"
            for record in bad:
                with self.subTest(root=root, record=record):
                    store.write_json(rel, record)
                    with self.assertRaisesRegex(store.StoreError, f"^{rel}: .*seq"):
                        ledger.read(root, "a", "N1")
                    with self.assertRaisesRegex(store.StoreError, f"^{rel}: .*seq"):
                        ledger.issued("a")
            store.delete(rel)

    def test_a_record_is_attributed_by_its_folder(self):
        store.write_json("invoices/a/N1.json", {})
        inside = {"content": {"company": {"id": "b"}}}      # never read for the company
        store.write_json("invoices/a/N2.json", inside)
        records = ledger.invoices("a")
        self.assertEqual(len(records), 2)
        self.assertEqual({r["company_id"] for r in records}, {"a"})
        self.assertIsNone(store.read_json("invoices/a/N1.json").get("company_id"))
        self.assertEqual(store.read_json("invoices/a/N2.json"), inside)

    def test_a_file_that_is_not_an_invoice_record_is_named(self):
        for root, listing in (("invoices", ledger.invoices), ("finalizing", ledger.claims)):
            with self.subTest(root=root):
                store.write_json(f"{root}/a/N1.json", [])
                with self.assertRaisesRegex(store.StoreError,
                                            f"{root}/a/N1.json: not an invoice record"):
                    listing()

    def test_a_record_of_another_number_than_its_file_is_named(self):
        for root, listing in (("invoices", ledger.invoices), ("finalizing", ledger.claims)):
            for number in ("INV-2026-0001", None):
                with self.subTest(root=root, number=number):
                    rel = f"{root}/a/000-backup.json"
                    store.write_json(rel, {"invoice_number": number})
                    with self.assertRaisesRegex(store.StoreError, f"^{rel}: not the record of 000-backup$"):
                        listing()
                    store.delete(rel)

    def test_a_record_that_names_another_company_than_its_folder_is_refused(self):
        for root, listing in (("invoices", ledger.invoices), ("finalizing", ledger.claims)):
            for stored in ("b", None):
                with self.subTest(root=root, stored=stored):
                    rel = f"{root}/a/INV-2026-0001.json"
                    store.write_json(rel, {"invoice_number": "INV-2026-0001", "company_id": stored})
                    with self.assertRaisesRegex(store.StoreError, f"^{rel}: not a record of company a$"):
                        listing()
                    store.delete(rel)

    def test_a_bare_number_one_company_has_resolves(self):
        store.write_json("invoices/a/INV-2026-0007.json", {})
        self.assertEqual(ledger.resolve("INV-2026-0007"), ("a", "INV-2026-0007"))

    def test_a_bare_number_two_companies_have_is_refused_naming_both(self):
        store.write_json("invoices/a/INV-2026-0001.json", {})
        store.write_json("invoices/b/INV-2026-0001.json", {})
        with self.assertRaisesRegex(model.ValidationError, r"a/INV-2026-0001.*b/INV-2026-0001"):
            ledger.resolve("INV-2026-0001")
        self.assertEqual(ledger.resolve("a/INV-2026-0001"), ("a", "INV-2026-0001"))
        self.assertEqual(ledger.resolve("b/INV-2026-0001"), ("b", "INV-2026-0001"))

    def test_an_open_claim_counts_as_having_the_number(self):
        store.write_json("invoices/a/N.json", {})
        store.write_json("finalizing/b/N.json", {})
        with self.assertRaisesRegex(model.ValidationError, "a/N.*b/N"):
            ledger.resolve("N")
        with self.assertRaisesRegex(model.ValidationError, "not complete"):
            ledger.resolve("b/N")

    def test_a_lone_open_claim_is_never_answered_with_an_invoice(self):
        store.write_json("finalizing/b/N.json", {})
        with self.assertRaisesRegex(model.ValidationError, "not complete"):
            ledger.resolve("N")

    def test_a_reference_that_names_nothing_is_no_invoice(self):
        store.write_json("invoices/a/INV-2026-0001.json", {})
        for ref in ("nope/INV-2026-0001", "a/b/c", "a/", "/N", "", "../x", "a/.N", None, 7):
            with self.assertRaisesRegex(model.ValidationError, "no invoice"):
                ledger.resolve(ref)

    def test_a_company_with_no_invoice_yet_lists_nothing(self):
        store.write_json("companies/c.json", {"id": "c"})
        self.assertEqual((ledger.invoices("c"), ledger.claims("c"), ledger.issued("c")), ([], [], []))

    def test_company_ids_and_company(self):
        store.write_json("companies/b.json", {"id": "b"})
        store.write_json("companies/a.json", {"id": "a"})
        self.assertEqual(ledger.company_ids(), ["a", "b"])
        self.assertEqual(ledger.company("a"), {"id": "a"})
        self.assertEqual(ledger.companies(), [{"id": "a"}, {"id": "b"}])
        for company_id in ("zz", "A/b"):
            with self.assertRaisesRegex(model.ValidationError, "no company"):
                ledger.company(company_id)

    def test_a_company_record_that_is_not_the_companys_is_named(self):
        store.write_json("companies/b.json", {"id": "b"})
        for record in ({"id": "b"}, {"name": "Example B.V."}, {"id": None}, [], ["c"], "c"):
            with self.subTest(record=record):
                store.write_json("companies/c.json", record)
                for call in (lambda: ledger.company("c"), ledger.companies):
                    with self.assertRaisesRegex(
                            store.StoreError, r"^companies/c\.json: not the record of company c$"):
                        call()
        self.assertEqual(ledger.company("b"), {"id": "b"})

    def test_a_qualified_reference_stays_with_its_company(self):
        store.write_json("invoices/a/N1.json", {})
        store.write_json("invoices/b/N2.json", {})
        with self.assertRaisesRegex(model.ValidationError, r"^no invoice b/N1$"):
            ledger.resolve("b/N1")

    def test_one_company_is_listed_without_the_others(self):
        for root in ("invoices", "finalizing"):
            store.write_json(f"{root}/a/N1.json", {"n": 1})
            store.write_json(f"{root}/b/N2.json", {"n": 2})
        self.assertEqual(ledger.invoices("b"), [{"n": 2, "company_id": "b"}])
        self.assertEqual(ledger.claims("b"), [{"n": 2, "company_id": "b"}])

    def test_a_malformed_reference_is_refused_even_where_a_file_would_match(self):
        for rel in ("a/N1", "a/.N1", "a/", "A/N1"):
            store.write_json(f"invoices/{rel}.json", {})
        for ref in ("a/b/N1", "x/a/N1", "a/.N1", ".N1", "a/", "/N1", "A/N1", "", "N\x00"):
            with self.subTest(ref=ref):
                with self.assertRaises(model.ValidationError) as refused:
                    ledger.resolve(ref)
                self.assertEqual(str(refused.exception), f"no invoice {ref}")

    def test_stray_files_and_folders_are_ignored(self):
        for root in ("invoices", "finalizing"):
            for rel in ("a/N1.json", "a/N1.pdf", "a/.tmp.json", "Bad/N9.json"):
                store.write_json(f"{root}/{rel}", {})
        self.assertEqual(ledger.issued("a"), [("N1", None, None), ("N1", None, None)])
        self.assertEqual(ledger.invoices(), [{"company_id": "a"}])
        self.assertEqual(ledger.claims(), [{"company_id": "a"}])
        with self.assertRaisesRegex(model.ValidationError, r"^no invoice N9$"):
            ledger.resolve("N9")

    def test_a_file_whose_name_is_not_a_company_id_is_no_company(self):
        store.write_json("companies/Bad.json", {"id": "Bad"})
        self.assertEqual(ledger.company_ids(), [])
        with self.assertRaisesRegex(model.ValidationError, r"^no company Bad "):
            ledger.company("Bad")

    def test_an_invoice_path_carries_the_extension_asked_for(self):
        self.assertEqual(ledger.invoice_rel("a", "N", "pdf"), "invoices/a/N.pdf")
