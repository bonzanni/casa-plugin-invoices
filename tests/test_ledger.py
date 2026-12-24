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
        self.assertEqual(ledger.numbers("a"), ["INV-2026-0001"])
        self.assertEqual(sorted(ledger.numbers("b")), ["INV-2026-0001", "INV-2026-0002"])
        self.assertEqual(len(ledger.invoices()), 2)
        self.assertEqual(ledger.claims(), [{"company_id": "b"}])

    def test_a_record_is_attributed_by_its_folder(self):
        store.write_json("invoices/a/N1.json", {})
        store.write_json("invoices/a/N2.json", {"company_id": "b"})
        records = ledger.invoices("a")
        self.assertEqual(len(records), 2)
        self.assertEqual({r["company_id"] for r in records}, {"a"})
        self.assertIsNone(store.read_json("invoices/a/N1.json").get("company_id"))
        self.assertEqual(store.read_json("invoices/a/N2.json")["company_id"], "b")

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
        self.assertEqual((ledger.invoices("c"), ledger.claims("c"), ledger.numbers("c")), ([], [], []))

    def test_company_ids_and_company(self):
        store.write_json("companies/b.json", {"id": "b"})
        store.write_json("companies/a.json", {"id": "a"})
        self.assertEqual(ledger.company_ids(), ["a", "b"])
        self.assertEqual(ledger.company("a"), {"id": "a"})
        self.assertEqual(ledger.companies(), [{"id": "a"}, {"id": "b"}])
        for company_id in ("zz", "A/b"):
            with self.assertRaisesRegex(model.ValidationError, "no company"):
                ledger.company(company_id)
