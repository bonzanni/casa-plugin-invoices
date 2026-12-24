# tests/test_describe.py
"""describe_call: the lines Casa puts first on the approval card of a protected call."""
import json
import os
import sys
import unittest
from unittest import mock

import test_tools
from test_tools import ITEMS, LEGACY

sys.path.insert(0, str(test_tools.SERVER))
import finalize  # noqa: E402
import store  # noqa: E402
import tools  # noqa: E402

SENDER = "Example Holding B.V. (example)"
SECOND = "Second Co B.V. (second)"
NAMED = "Acme Biotech B.V. (acme)"
TOTAL = "€ 10.596,99"                 # ITEMS: 8400.00 + 2 x 178.92, plus 21% BTW


def line(label, value):
    return {"label": label, "value": value}


class DescribeBase(test_tools.ToolsTestBase):
    def setUp(self):
        super().setUp()
        self.setup_company()
        self.setup_customer()

    def describe(self, tool, arguments):
        """The answer's lines, after checking the answer is one Casa can show whole."""
        text, err = self.rpc("describe_call", {"tool": tool, "arguments": arguments})
        self.assertFalse(err, text)
        answer = json.loads(text)
        self.assertEqual(list(answer), ["lines"])
        self.assertLessEqual(len(answer["lines"]), 3)
        for row in answer["lines"]:
            self.assertEqual(sorted(row), ["label", "value"])
            self.assertTrue(1 <= len(row["label"]) <= 32, row)
            self.assertTrue(1 <= len(row["value"]) <= 120, row)
            self.assertTrue(row["value"].isprintable(), row)
            self.assertEqual(row["value"], " ".join(row["value"].split()), row)
        return answer["lines"]

    def files(self):
        """Every file under the data directory with its bytes."""
        out = {}
        for folder, _dirs, names in os.walk(self.data):
            for name in names:
                path = os.path.join(folder, name)
                with open(path, "rb") as f:
                    out[os.path.relpath(path, self.data)] = f.read()
        return out


    def args(self, draft, ref, customer="Acme Biotech B.V."):
        return {"draft_id": draft, "customer": customer, "approval_ref": ref}

    def switch(self, draft, company):
        """Move the draft to another sender; its new Ref."""
        return self.draft_and_ref(self.ok("invoice_edit", {"draft_id": draft, "operations": [
            {"op": "set", "field": "company", "value": company}]}))[1]


class TestFinalize(DescribeBase):
    def test_the_sender_the_customer_the_period_and_the_total_of_the_draft(self):
        draft, ref = self.new(items=ITEMS, period="2026-12", invoice_date="2026-12-31")
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref)), [
            line("From", SENDER), line("Customer", NAMED),
            line("Total", f"December 2026, {TOTAL}")])

    def test_a_draft_with_no_period_still_shows_its_total(self):
        draft, ref = self.new(items=ITEMS, **{"from": "none"})
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref)), [
            line("From", SENDER), line("Customer", NAMED), line("Total", TOTAL)])

    def test_the_customer_may_be_given_by_id_or_by_name_in_any_case(self):
        draft, ref = self.new(items=ITEMS)
        for given in ("acme", " ACME biotech b.v. "):
            self.assertEqual(len(self.describe("invoice_finalize",
                                               self.args(draft, ref, given))), 3, given)

    def test_no_line_for_a_reference_the_draft_no_longer_has(self):
        draft, ref = self.new(items=ITEMS)
        self.ok("invoice_edit", {"draft_id": draft, "operations": [
            {"op": "change_item", "id": "L1", "field": "unit_price", "value": "9000.00"}]})
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref)), [])
        self.fails("invoice_finalize", self.args(draft, ref))      # the tool refuses it too

    def test_no_line_when_the_customer_shown_is_not_the_drafts(self):
        self.setup_customer("globex", name="Globex N.V.")
        draft, ref = self.new(items=ITEMS)
        for given in ("Globex N.V.", "globex", "", None, 7):
            self.assertEqual(self.describe("invoice_finalize",
                                           self.args(draft, ref, given)), [], given)
        self.fails("invoice_finalize", self.args(draft, ref, "Globex N.V."))

    def test_a_draft_already_issued_is_named_by_its_number(self):
        draft, ref = self.new(items=ITEMS, period="2026-12", invoice_date="2026-12-31")
        number = self.finalize(draft, ref)["invoice_number"]
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref)), [
            line("From", SENDER), line("Customer", NAMED),
            line("Invoice", f"{number} (number already assigned), December 2026, {TOTAL}")])
        self.assertEqual(self.finalize(draft, ref)["invoice_number"], number)   # as the tool does

    def test_no_line_for_an_issued_draft_under_another_reference(self):
        draft, ref = self.new(items=ITEMS)
        self.finalize(draft, ref)
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, "0" * 32)), [])

    def test_an_open_claim_is_described_and_left_open(self):
        draft, ref = self.new(items=ITEMS)

        def stop(step):
            if step == "finalizing":
                raise RuntimeError("stopped after the claim")
        with mock.patch.object(finalize, "_STEP_HOOK", stop):
            self.fails("invoice_finalize", self.args(draft, ref))
        [claim] = store.listdir("finalizing/example")
        self.ok("invoice_company_set", {"company": "example", "fields": {"name": "Renamed B.V."}})
        before = self.files()
        lines = self.describe("invoice_finalize", self.args(draft, ref))
        self.assertEqual(lines, [               # the sender as the claim froze it
            line("From", SENDER), line("Customer", NAMED),
            line("Invoice", f"{claim[:-5]} (number already assigned), {TOTAL}")])
        self.assertEqual(self.files(), before)

    def test_a_retry_after_a_rename_is_described_with_the_customer_approved(self):
        for n, step in enumerate(("finalizing", "invoice"), start=1):
            with self.subTest(step):
                self.setup_customer()
                draft, ref = self.new(items=ITEMS)
                self.interrupt(step, draft, ref)
                self.setup_customer(name="Renamed B.V.")
                self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref)), [
                    line("From", SENDER), line("Customer", NAMED),
                    line("Invoice", f"INV-2026-000{n} (number already assigned), {TOTAL}")])
                self.assertEqual(self.describe("invoice_finalize",
                                               self.args(draft, ref, "Renamed B.V.")), [])
                self.finalize(draft, ref)

    def test_the_customer_is_checked_against_the_content_the_card_shows(self):
        # The card reads without the lock. A claim that appears after it chose the live
        # draft must not be what the customer is checked against: one reading for both.
        draft, ref = self.new(items=ITEMS)
        claim = {"invoice_number": "INV-2026-0001", "company_id": "example",
                 "content": {"customer_id": "acme", "customer": {"name": "Other B.V."}}}
        with mock.patch.object(tools, "_started", side_effect=[None, claim, claim]):
            self.assertEqual(self.describe("invoice_finalize",
                                           self.args(draft, ref, "Other B.V.")), [])

    def test_an_open_claim_of_another_company_is_described(self):
        self.setup_second()
        draft, ref = self.new(items=ITEMS, company="second")
        with mock.patch.object(finalize, "_STEP_HOOK", side_effect=RuntimeError("stopped")):
            self.fails("invoice_finalize", self.args(draft, ref))
        [claim] = store.listdir("finalizing/second")
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref)), [
            line("From", SECOND), line("Customer", NAMED),
            line("Invoice", f"{claim[:-5]} (number already assigned), {TOTAL}")])

    def test_no_line_without_a_company(self):
        draft, ref = self.new(items=ITEMS)
        store.delete("companies/example.json")
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref)), [])

    def test_the_sender_is_the_drafts_company(self):
        self.setup_second(currency="USD", locale="en-US")
        draft, ref = self.new(items=ITEMS, company="second")
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref)), [
            line("From", SECOND), line("Customer", NAMED), line("Total", "$10,596.99")])

    def test_a_switched_draft_shows_its_new_sender(self):
        self.setup_second()
        draft, old = self.new(items=ITEMS, company="example")
        ref = self.switch(draft, "second")
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref)), [
            line("From", SECOND), line("Customer", NAMED), line("Total", TOTAL)])
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, old)), [])

    def test_no_line_for_the_old_reference_after_a_switch_between_twins(self):
        self.setup_company("twin")
        draft, old = self.new(items=ITEMS, company="example")
        ref = self.switch(draft, "twin")
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, old)), [])
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref))[0],
                         line("From", "Example Holding B.V. (twin)"))

    def test_the_other_companys_invoice_of_the_same_number_is_not_described(self):
        self.setup_second()
        licence = [{"description": "Licence", "qty": "1", "unit_price": "500.00"}]
        issued = {}
        for cid, items in (("example", ITEMS), ("second", licence)):
            issued[cid] = self.new(items=items, company=cid, invoice_date="2026-12-31",
                                   **{"from": "none"})
            self.assertEqual(self.finalize(*issued[cid])["invoice_number"], "INV-2026-0001")
        for cid, sender, total in (("example", SENDER, TOTAL), ("second", SECOND, "€ 605,00")):
            self.assertEqual(self.describe("invoice_finalize", self.args(*issued[cid])), [
                line("From", sender), line("Customer", NAMED),
                line("Invoice", f"INV-2026-0001 (number already assigned), {total}")])

    def test_an_issued_invoice_shows_the_name_it_was_issued_under(self):
        draft, ref = self.new(items=ITEMS)
        self.finalize(draft, ref)
        self.ok("invoice_company_set", {"company": "example", "fields": {"name": "Renamed B.V."}})
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref))[0],
                         line("From", SENDER))

    def test_the_company_id_of_an_issued_invoice_is_its_folders(self):
        draft, ref = self.new(items=ITEMS)
        number = self.finalize(draft, ref)["invoice_number"]
        path = f"invoices/example/{number}.json"
        record = store.read_json(path)
        del record["company_id"]                # as a record moved in by hand may be
        for inside in ("second", None):         # None: a record moved in without one
            record["content"]["company"].pop("id", None)
            if inside:
                record["content"]["company"]["id"] = inside
            store.write_json(path, record)
            ref = finalize.invoice.compute_ref(record["content"])
            self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref))[0],
                             line("From", SENDER), inside)
        store.write_json(path, {**record, "company_id": "second"})
        self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref)), [])


class TestDiscard(DescribeBase):
    def test_the_sender_the_customer_the_period_and_the_total_of_the_draft(self):
        draft, _ = self.new(items=ITEMS, period="2026-12")
        self.assertEqual(self.describe("invoice_discard", {"draft_id": draft}), [
            line("From", SENDER), line("Customer", NAMED),
            line("Total", f"December 2026, {TOTAL}")])

    def test_a_draft_with_no_period_still_shows_its_total(self):
        draft, _ = self.new(items=ITEMS)
        self.assertEqual(self.describe("invoice_discard", {"draft_id": draft}), [
            line("From", SENDER), line("Customer", NAMED), line("Total", TOTAL)])

    def test_the_sender_is_the_drafts_company(self):
        self.setup_second(currency="USD", locale="en-US")
        draft, _ = self.new(items=ITEMS, company="second")
        self.assertEqual(self.describe("invoice_discard", {"draft_id": draft}), [
            line("From", SECOND), line("Customer", NAMED), line("Total", "$10,596.99")])

    def test_no_line_for_a_draft_that_does_not_exist(self):
        self.assertEqual(self.describe("invoice_discard", {"draft_id": "ZZZZ"}), [])

    def test_no_line_for_a_draft_that_is_being_finalized(self):
        draft, _ = self.new(items=ITEMS)
        with mock.patch.object(finalize, "is_draft_locked", return_value=True):
            self.assertEqual(self.describe("invoice_discard", {"draft_id": draft}), [])

    def test_no_line_without_a_company(self):
        draft, _ = self.new(items=ITEMS)
        store.delete("companies/example.json")
        self.assertEqual(self.describe("invoice_discard", {"draft_id": draft}), [])
        self.fails("invoice_discard", {"draft_id": draft})


class TestCustomerRemove(DescribeBase):
    def test_a_customer_with_no_invoice(self):
        self.assertEqual(self.describe("invoice_customer_remove", {"customer": "acme"}), [
            line("Customer", NAMED), line("Invoices", "none issued")])

    def test_the_issued_invoices_are_counted_with_the_latest_date(self):
        store.write_json(f"invoices/example/{LEGACY['invoice_number']}.json", LEGACY)
        draft, ref = self.new(items=ITEMS, invoice_date="2026-12-31", **{"from": "none"})
        number = self.finalize(draft, ref)["invoice_number"]
        self.setup_customer("globex", name="Globex N.V.")
        self.assertEqual(self.describe("invoice_customer_remove", {"customer": "acme"}), [
            line("Customer", NAMED),
            line("Invoices", "2 issued, the latest dated 2026-12-31")])
        self.assertNotEqual(number, LEGACY["invoice_number"])
        self.assertEqual(self.describe("invoice_customer_remove", {"customer": "globex"}), [
            line("Customer", "Globex N.V. (globex)"), line("Invoices", "none issued")])

    def test_the_invoices_of_every_company_are_counted(self):
        self.setup_second()
        for cid, date in (("example", "2026-10-31"), ("second", "2026-11-30")):
            draft, ref = self.new(items=ITEMS, company=cid, invoice_date=date, **{"from": "none"})
            self.assertEqual(self.finalize(draft, ref)["invoice_number"], "INV-2026-0001")
        self.assertEqual(self.describe("invoice_customer_remove", {"customer": "acme"}), [
            line("Customer", NAMED), line("Invoices", "2 issued, the latest dated 2026-11-30")])

    def test_an_invoice_whose_claim_is_still_open_is_counted_once(self):
        draft, ref = self.new(items=ITEMS, invoice_date="2026-12-31")

        def stop(step):
            if step == "draft_deleted":
                raise RuntimeError("stopped before the claim was deleted")
        with mock.patch.object(finalize, "_STEP_HOOK", stop):
            self.fails("invoice_finalize", self.args(draft, ref))
        self.assertEqual(store.listdir("drafts"), [])
        for records in (finalize.ledger.invoices(), finalize.ledger.claims()):
            self.assertEqual([r["content"]["customer_id"] for r in records], ["acme"])
        self.assertEqual(self.describe("invoice_customer_remove", {"customer": "acme"}), [
            line("Customer", NAMED), line("Invoices", "1 issued, the latest dated 2026-12-31")])

    def test_an_invoice_with_no_date_is_counted_without_one(self):
        undated = {k: v for k, v in LEGACY.items() if k != "invoice_date"}
        store.write_json(f"invoices/example/{LEGACY['invoice_number']}.json", undated)
        self.assertEqual(self.describe("invoice_customer_remove", {"customer": "acme"})[1],
                         line("Invoices", "1 issued"))

    def test_two_customers_of_one_name_are_told_apart_by_their_ids(self):
        self.setup_customer("acme-de")
        a = self.describe("invoice_customer_remove", {"customer": "acme"})
        b = self.describe("invoice_customer_remove", {"customer": "acme-de"})
        self.assertEqual(b[0], line("Customer", "Acme Biotech B.V. (acme-de)"))
        self.assertNotEqual(a[0], b[0])

    def test_no_line_for_a_customer_with_an_open_draft(self):
        self.new(items=ITEMS)
        self.assertEqual(self.describe("invoice_customer_remove", {"customer": "acme"}), [])
        self.fails("invoice_customer_remove", {"customer": "acme"})

    def test_no_line_for_a_customer_that_does_not_exist(self):
        self.assertEqual(self.describe("invoice_customer_remove", {"customer": "nobody"}), [])


class TestAnswer(DescribeBase):
    def test_a_long_name_is_cut_and_the_id_stays(self):
        self.setup_customer(name="A" * 300)
        [named, _] = self.describe("invoice_customer_remove", {"customer": "acme"})
        self.assertEqual(len(named["value"]), 120)
        self.assertTrue(named["value"].startswith("AAAA"))
        self.assertTrue(named["value"].endswith("… (acme)"), named)

    def test_a_long_company_name_is_cut_and_the_id_stays(self):
        self.setup_second(name="B" * 300)
        draft, _ = self.new(items=ITEMS, company="second")
        named = self.describe("invoice_discard", {"draft_id": draft})[0]
        self.assertEqual(named, line("From", "B" * 110 + "… (second)"))

    def test_no_line_for_a_company_record_that_carries_another_id(self):
        self.setup_second()
        draft, ref = self.new(items=ITEMS, company="example")
        record = store.read_json("companies/example.json")
        for other in ("second", "", None):
            store.write_json("companies/example.json", {**record, "id": other})
            self.assertEqual(self.describe("invoice_discard", {"draft_id": draft}), [], other)
            self.assertEqual(self.describe("invoice_finalize", self.args(draft, ref)), [], other)

    def test_no_line_for_an_id_this_plugin_would_not_store(self):
        record = store.read_json("customers/acme.json")
        for cid in ("acme ", "Acme", "a" * 41, "a" * 121, "acme\u202e"):
            store.write_json(f"customers/{cid}.json", {**record, "id": cid})
            self.assertEqual(self.describe("invoice_customer_remove", {"customer": cid}), [], cid)
            draft, ref = self.new(items=ITEMS)
            stored = store.read_json(f"drafts/{draft}.json")
            store.write_json(f"drafts/{draft}.json", {**stored, "customer_id": cid})
            self.assertEqual(self.describe("invoice_discard", {"draft_id": draft}), [], cid)
            self.assertEqual(self.describe("invoice_finalize", {
                "draft_id": draft, "customer": cid, "approval_ref": ref}), [], cid)
            store.delete(f"drafts/{draft}.json")

    def test_no_line_for_a_record_that_carries_another_id(self):
        self.setup_customer("globex", name="Globex N.V.")
        draft, _ = self.new(items=ITEMS)
        record = store.read_json("customers/acme.json")
        for other in ("globex", "", None):
            store.write_json("customers/acme.json", {**record, "id": other})
            self.assertEqual(self.describe("invoice_discard", {"draft_id": draft}), [], other)
            self.assertEqual(self.describe("invoice_customer_remove", {"customer": "acme"}), [])
        store.delete(f"drafts/{draft}.json")
        self.assertEqual(self.describe("invoice_customer_remove", {"customer": "acme"}), [])

    def test_a_value_is_shown_as_stored_or_not_at_all(self):
        draft, _ = self.new(items=ITEMS)
        stored = store.read_json(f"drafts/{draft}.json")
        huge = {**stored, "line_items": [{**stored["line_items"][0], "qty": "1" + "0" * 130}]}
        store.write_json(f"drafts/{draft}.json", huge)
        self.assertEqual(self.describe("invoice_discard", {"draft_id": draft}), [])
        store.delete(f"drafts/{draft}.json")
        for date in ("2026-11\u202e-28", "2" * 200):
            store.write_json("invoices/example/N1.json", {**LEGACY, "invoice_number": "N1",
                                                          "invoice_date": date})
            self.assertEqual(self.describe("invoice_customer_remove", {"customer": "acme"}), [])
            store.delete("invoices/example/N1.json")
        self.assertEqual(len(self.describe("invoice_customer_remove", {"customer": "acme"})), 2)

    def test_a_character_casa_would_spell_out_is_left_out(self):
        record = store.read_json("customers/acme.json")
        record["name"] = "Acme\u202e B.V.\u00a0 \n(test)"         # written by hand, not by a tool
        store.write_json("customers/acme.json", record)
        [named, _] = self.describe("invoice_customer_remove", {"customer": "acme"})
        self.assertEqual(named, line("Customer", "Acme B.V. (test) (acme)"))

    def test_nothing_to_say_is_an_empty_list_and_never_an_error(self):
        draft, ref = self.new(items=ITEMS)
        for tool, arguments in [
                ("invoice_edit", {"draft_id": draft, "operations": []}),
                ("invoice_new", {"customer": "acme"}),
                ("describe_call", {}), ("no_such_tool", {}), (None, {}), (7, {}),
                (["invoice_discard"], {"draft_id": draft}), ({}, {"draft_id": draft}),
                ("invoice_discard", "text"), ("invoice_customer_remove", 7),
                ("invoice_finalize", None), ("invoice_finalize", []), ("invoice_finalize", {}),
                ("invoice_finalize", {"draft_id": 7, "customer": "acme", "approval_ref": ref}),
                ("invoice_finalize", {"draft_id": draft, "customer": "acme", "approval_ref": 7}),
                ("invoice_discard", {"draft_id": "../customers/acme"}),
                ("invoice_discard", {"draft_id": ["x"]}),
                ("invoice_customer_remove", {"customer": "../company"}),
                ("invoice_customer_remove", {"customer": {}})]:
            self.assertEqual(self.describe(tool, arguments), [], (tool, arguments))
        for arguments in ({}, {"tool": "invoice_discard"}, {"arguments": {"draft_id": draft}}):
            text, err = self.rpc("describe_call", arguments)
            self.assertEqual((json.loads(text), err), ({"lines": []}, False))

    def test_a_stored_file_that_cannot_be_read_gives_no_line(self):
        draft, _ = self.new(items=ITEMS)
        with open(store.path(f"drafts/{draft}.json"), "wb") as f:
            f.write(b"{not json")
        self.assertEqual(self.describe("invoice_discard", {"draft_id": draft}), [])
        self.assertEqual(self.describe("invoice_customer_remove", {"customer": "acme"}), [])

    def test_it_writes_nothing(self):
        draft, ref = self.new(items=ITEMS, period="2026-12")
        other, other_ref = self.new(items=ITEMS)
        self.finalize(other, other_ref)
        before = self.files()
        self.assertEqual(len(self.describe("invoice_finalize", {
            "draft_id": draft, "customer": "acme", "approval_ref": ref})), 3)
        self.assertEqual(len(self.describe("invoice_discard", {"draft_id": draft})), 3)
        self.assertEqual(self.describe("invoice_customer_remove", {"customer": "acme"}), [])
        self.assertEqual(self.files(), before)

    def test_it_takes_no_write_lock(self):
        draft, _ = self.new(items=ITEMS)
        with store.write_lock(), mock.patch.object(store, "LOCK_WAIT_S", 0.0):
            self.assertEqual(len(self.describe("invoice_discard", {"draft_id": draft})), 3)


if __name__ == "__main__":
    unittest.main()
