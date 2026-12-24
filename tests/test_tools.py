# tests/test_tools.py
"""The tools through the JSON-RPC dispatcher, on a temp data dir."""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
sys.path.insert(0, str(SERVER))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import finalize  # noqa: E402
import invoices_server  # noqa: E402
import ledger  # noqa: E402
import pdfparse  # noqa: E402
import store  # noqa: E402
import tools  # noqa: E402,F401

COMPANY = {
    "name": "Example Holding B.V.",
    "address_lines": ["Keizersgracht 1", "1015 CJ Amsterdam"],
    "country": "Netherlands",
    "vat_id": "NL123456789B01",
    "email": "invoices@example.com",
    "iban": "NL00BANK0417164300",
    "bank": "ABN AMRO",
    "tax_name": "BTW",
}
CUSTOMER = {
    "name": "Acme Biotech B.V.",
    "address_lines": ["Testlaan 2", "5678 CD Utrecht"],
    "country": "Netherlands",
    "email": {"to": ["ap@example.com"], "cc": ["books@example.com"]},
}
ITEMS = [
    {"description": "Management fee", "qty": "1", "unit_price": "8400.00"},
    {"description": "Travel expenses", "qty": "2", "unit_price": "178.92"},
]
LEGACY = {
    "invoice_number": "INV-2026-0011", "legacy": True, "customer_id": "acme",
    "period": "2026-11", "invoice_date": "2026-11-28", "due_date": "2026-12-13",
    "line_items": [{"id": "mgmt-fee", "description": "Management fee", "detail": "",
                    "qty": "1", "unit_price": "8400.00"}],
}


class ToolsTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data = os.path.join(self.tmp, "data")
        self.handoff = os.path.join(self.tmp, "handoff")
        self.outbox = os.path.join(self.tmp, "outbox")
        os.mkdir(self.handoff)
        os.mkdir(self.outbox)
        patcher = mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_DATA": self.data,
                                               "CASA_HANDOFF_DIR": self.handoff,
                                               "CASA_PLUGIN_OUTBOX_DIR": self.outbox})
        patcher.start()
        self.addCleanup(patcher.stop)
        self._id = 0

    # helpers ------------------------------------------------------------
    def rpc(self, name, args=None):
        self._id += 1
        resp = invoices_server.handle({"jsonrpc": "2.0", "id": self._id,
                                       "method": "tools/call",
                                       "params": {"name": name, "arguments": args or {}}})
        result = resp["result"]
        self.assertEqual(len(result["content"]), 1)
        return result["content"][0]["text"], bool(result.get("isError"))

    def ok(self, name, args=None):
        text, err = self.rpc(name, args)
        self.assertFalse(err, f"{name}: {text}")
        return text

    def ok_json(self, name, args=None):
        return json.loads(self.ok(name, args))

    def fails(self, name, args=None):
        text, err = self.rpc(name, args)
        self.assertTrue(err, f"{name} should fail: {text}")
        self.assertTrue(text.startswith("error: "), text)
        return text

    def setup_company(self, cid="example", **extra):
        return self.ok_json("invoice_company_set",
                            {"company": cid, "fields": COMPANY, **extra})

    def setup_second(self, **fields):
        return self.ok_json("invoice_company_set", {
            "company": "second",
            "fields": {**COMPANY, "name": "Second Co B.V.", **fields}})

    def setup_customer(self, cid="acme", **fields):
        return self.ok_json("invoice_customer_set",
                            {"customer": cid, "fields": {**CUSTOMER, **fields}})

    @staticmethod
    def draft_and_ref(summary):
        draft = re.search(r"^Draft: (\S+)$", summary, re.M).group(1)
        ref = re.search(r"^Ref: (\S+)$", summary, re.M).group(1)
        return draft, ref

    def new(self, **args):
        return self.draft_and_ref(self.ok("invoice_new", {"customer": "acme", **args}))

    def finalize(self, draft, ref):
        return self.ok_json("invoice_finalize",
                            {"draft_id": draft, "customer": "Acme Biotech B.V.", "approval_ref": ref})

    def interrupt(self, step, draft, ref):
        """A finalize of the draft that stops right after `step`."""
        def stop(at):
            if at == step:
                raise RuntimeError("interrupted")
        with mock.patch.object(finalize, "_STEP_HOOK", stop):
            self.assertEqual(self.fails("invoice_finalize", {
                "draft_id": draft, "customer": "acme", "approval_ref": ref}),
                "error: RuntimeError: interrupted")
        self.assertTrue(store.exists(f"drafts/{draft}.json"))


class TestFlow(ToolsTestBase):
    def test_setup_then_like_last_time_flow(self):
        self.setup_company()
        self.setup_customer()
        summary = self.ok("invoice_new", {"customer": "acme", "from": "none",
                                          "items": ITEMS, "period": "2026-10",
                                          "invoice_date": "2026-10-31"})
        self.assertNotIn("Copied from", summary)
        draft, ref = self.draft_and_ref(summary)
        pkg = self.finalize(draft, ref)
        self.assertEqual(pkg["invoice_number"], "INV-2026-0001")
        self.assertTrue(pkg["pdf_path"].startswith(self.handoff + os.sep))
        self.assertEqual(pkg["total"], "10596.99")
        self.assertEqual(pkg["email"]["to"], "ap@example.com")

        # "like last time": no from -> the previous invoice, lines copied, period advanced
        summary2 = self.ok("invoice_new", {"customer": "acme", "invoice_date": "2026-11-30"})
        self.assertIn("Copied from: INV-2026-0001", summary2)
        self.assertIn("November 2026", summary2)
        draft2, ref2 = self.draft_and_ref(summary2)
        got = self.ok_json("invoice_get", {"id": "INV-2026-0001"})
        self.assertEqual(got["invoice_number"], "INV-2026-0001")
        self.assertEqual(self.finalize(draft2, ref2)["invoice_number"], "INV-2026-0002")

    def test_finalize_ref_mismatch_is_tool_error_with_new_summary(self):
        self.setup_company()
        self.setup_customer()
        draft, ref = self.new(items=ITEMS, invoice_date="2026-11-30")
        self.ok("invoice_edit", {"draft_id": draft, "operations": [
            {"op": "remove_item", "id": "L2"}]})
        text = self.fails("invoice_finalize", {"draft_id": draft, "customer": "ACME",
                                               "approval_ref": ref})
        self.assertIn("approval", text)
        new_ref = re.search(r"^Ref: (\S+)$", text, re.M).group(1)
        self.assertNotEqual(new_ref, ref)
        self.assertEqual(self.finalize(draft, new_ref)["total"], "10164.00")

    def test_template_change_after_summary_voids_approval(self):
        self.setup_company()
        self.setup_customer()
        draft, ref = self.new(items=ITEMS, invoice_date="2026-11-30")
        self.ok("invoice_customer_set", {"customer": "acme", "fields": {
            "email_template": "Subject: {invoice_number}\n\nPay to another account.\n"}})
        text = self.fails("invoice_finalize", {"draft_id": draft, "customer": "acme",
                                               "approval_ref": ref})
        self.assertIn("Nothing was issued", text)
        self.assertEqual(store.listdir("invoices/example"), [])
        self.assertEqual(store.listdir("finalizing/example"), [])
        self.assertTrue(store.exists(f"drafts/{draft}.json"))
        new_ref = re.search(r"^Ref: (\S+)$", text, re.M).group(1)
        pkg = self.finalize(draft, new_ref)
        self.assertEqual(pkg["email"]["body"], "Pay to another account.\n")

    def test_finalize_refuses_another_customer(self):
        self.setup_company()
        self.setup_customer()
        self.setup_customer("globex", name="Globex")
        draft, ref = self.new(items=ITEMS, invoice_date="2026-11-30")
        for wrong in ("Globex", "globex", "Acme Biotech", ""):
            text = self.fails("invoice_finalize", {"draft_id": draft, "customer": wrong,
                                                   "approval_ref": ref})
            self.assertTrue(text.endswith("it is for Acme Biotech B.V. (acme). Nothing was issued."), text)
            self.assertEqual(store.listdir("invoices/example"), [])
            self.assertEqual(store.listdir("finalizing/example"), [])
        pkg = self.ok_json("invoice_finalize", {"draft_id": draft,
                                                "customer": "  acme biotech b.v. ",
                                                "approval_ref": ref})
        # A retry of the issued draft is checked against the issued invoice.
        text = self.fails("invoice_finalize", {"draft_id": draft, "customer": "Globex",
                                               "approval_ref": ref})
        self.assertTrue(text.endswith("it is for Acme Biotech B.V. (acme). It already has number "
                                      "INV-2026-0001; finalize it again with that customer."), text)
        again = self.ok_json("invoice_finalize", {"draft_id": draft, "customer": "ACME",
                                                  "approval_ref": ref})
        self.assertEqual(again["invoice_number"], pkg["invoice_number"])

    def test_a_retry_after_a_rename_returns_the_invoice_already_numbered(self):
        self.setup_company()
        for n, step in enumerate(("finalizing", "invoice"), start=1):
            with self.subTest(step):
                self.setup_customer()
                draft, ref = self.new(items=ITEMS, invoice_date="2026-11-30")
                self.interrupt(step, draft, ref)
                self.setup_customer(name="Renamed B.V.")
                pkg = self.finalize(draft, ref)             # under the name approved
                self.assertEqual(pkg["invoice_number"], f"INV-2026-000{n}")
                self.assertEqual(pkg["total"], "10596.99")
                self.assertEqual([name for name in store.listdir("invoices/example")
                                  if name.endswith(".json")],
                                 [f"INV-2026-000{i}.json" for i in range(1, n + 1)])
                self.assertEqual(store.listdir("finalizing/example"), [])
                self.assertFalse(store.exists(f"drafts/{draft}.json"))

    def test_a_retry_after_a_rename_refuses_a_customer_that_was_not_approved(self):
        self.setup_company()
        for n, step in enumerate(("finalizing", "invoice"), start=1):
            with self.subTest(step):
                self.setup_customer()
                draft, ref = self.new(items=ITEMS, invoice_date="2026-11-30")
                self.interrupt(step, draft, ref)
                self.setup_customer(name="Renamed B.V.")
                for wrong in ("Renamed B.V.", "Globex", ""):
                    text = self.fails("invoice_finalize", {
                        "draft_id": draft, "customer": wrong, "approval_ref": ref})
                    self.assertTrue(text.endswith(
                        f"it is for Acme Biotech B.V. (acme). It already has number "
                        f"INV-2026-000{n}; finalize it again with that customer."), text)
                self.ok("invoice_finalize",
                        {"draft_id": draft, "customer": "ACME", "approval_ref": ref})

    def test_finalize_of_an_unknown_draft_says_so(self):
        self.setup_company()
        self.assertEqual(self.fails("invoice_finalize", {
            "draft_id": "ZZZZ", "customer": "acme", "approval_ref": "0" * 32}),
            "error: no draft ZZZZ")

    def test_finalize_is_idempotent(self):
        self.setup_company()
        self.setup_customer()
        draft, ref = self.new(items=ITEMS, invoice_date="2026-11-30")
        first = self.finalize(draft, ref)
        again = self.finalize(draft, ref)
        self.assertEqual(again["invoice_number"], first["invoice_number"])


class TestErrors(ToolsTestBase):
    def test_error_is_tool_error(self):
        self.setup_company()
        self.setup_customer()
        text = self.fails("invoice_new", {"customer": "acme", "items": [
            {"description": "Fee", "qty": "1", "unit_price": "13.000,00"}]})
        self.assertIn("13000.00", text)            # names the accepted format
        self.assertEqual(store.listdir("drafts"), [])

    def test_unexpected_exception_names_its_type(self):
        self.setup_company()
        with mock.patch.object(store, "listdir", side_effect=RuntimeError("boom")):
            text = self.fails("invoice_list")
        self.assertEqual(text, "error: RuntimeError: boom")

    def test_tools_refuse_before_setup(self):
        for name, args in (("invoice_new", {"customer": "acme", "items": ITEMS}),
                           ("invoice_list", {}), ("invoice_get", {"id": "X"}),
                           ("invoice_preview", {"draft_id": "X"}),
                           ("invoice_package", {"invoice_number": "INV-2026-0001"}),
                           ("invoice_discard", {"draft_id": "X"}),
                           ("invoice_edit", {"draft_id": "X", "operations": []}),
                           ("invoice_finalize", {"draft_id": "X", "customer": "c",
                                                 "approval_ref": "r"})):
            self.assertIn("Set up a company first (invoice_company_set)",
                          self.fails(name, args), name)
        # company/customer tools work before setup
        self.ok("invoice_company_get")
        self.ok("invoice_customer_list")
        self.setup_customer()
        self.ok("invoice_customer_get", {"customer": "acme"})

    def test_unknown_tool_and_method(self):
        resp = invoices_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                       "params": {"name": "nope", "arguments": {}}})
        self.assertEqual(resp["error"]["code"], -32601)
        resp = invoices_server.handle({"jsonrpc": "2.0", "id": 2, "method": "bogus"})
        self.assertEqual(resp["error"]["code"], -32601)
        self.assertIsNone(invoices_server.handle(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_server_survives_odd_input(self):
        lines = [
            '{"jsonrpc": "2.0", "id": ' + "9" * 5000 + ', "method": "tools/list"}',
            '{"jsonrpc": "2.0", "id": 5, "x": ' + "[" * 1100 + "]" * 1100 + "}",
            "not json",
            "[1, 2]",
            '{"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": [1]}',
            '{"jsonrpc": "2.0", "method": "tools/call", "params": [1]}',
            '{"jsonrpc": "2.0", "method": "bogus/notification"}',
            '{"jsonrpc": "2.0", "id": 8, "method": "tools/list"}',
        ]
        proc = subprocess.run([sys.executable, str(SERVER / "invoices_server.py")],
                              input="\n".join(lines) + "\n", capture_output=True,
                              text=True, timeout=30,
                              env={**os.environ, "CLAUDE_PLUGIN_DATA": self.data})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([r["id"] for r in out], [7, 8], out)
        self.assertEqual(out[0]["error"]["code"], -32603)
        self.assertEqual(len(out[1]["result"]["tools"]), 16)

    def test_read_tools_skip_a_record_deleted_while_listing(self):
        self.setup_company()
        self.setup_customer()
        draft, _ref = self.new(items=ITEMS, invoice_date="2026-11-30")
        real = store.read_json

        def gone(rel):
            return None if rel == f"drafts/{draft}.json" else real(rel)
        with mock.patch.object(store, "read_json", side_effect=gone):
            self.assertEqual(self.ok_json("invoice_list")["drafts"], [])
            self.ok_json("invoice_customer_list")

    def test_tools_list(self):
        resp = invoices_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        listed = resp["result"]["tools"]
        self.assertEqual(len(listed), 16)
        for t in listed:
            self.assertEqual(t["inputSchema"]["type"], "object", t["name"])
            self.assertTrue(t["description"], t["name"])

    def test_writes_take_the_lock_reads_do_not(self):
        self.setup_company()
        self.setup_customer()
        self.addCleanup(setattr, store, "LOCK_WAIT_S", store.LOCK_WAIT_S)
        store.LOCK_WAIT_S = 0.1
        with store.write_lock():
            self.assertIn("busy", self.fails("invoice_customer_set",
                                             {"customer": "x", "fields": CUSTOMER}))
            self.ok("invoice_customer_list")
        self.assertFalse(store.exists("customers/x.json"))


class TestCompanies(ToolsTestBase):
    """The company tools, with one company and with two."""

    def setUp(self):
        super().setUp()
        self.year = int(tools.model.today("Europe/Amsterdam")[:4])

    def claim(self, cid, number):
        """An interrupted finalize: the claim is there, the invoice is not."""
        store.write_json(f"finalizing/{cid}/{number}.json", {"invoice_number": number})

    def issue(self, cid, number):
        store.write_json(f"invoices/{cid}/{number}.json", {"invoice_number": number})

    def test_two_companies_are_listed(self):
        self.assertEqual(self.ok_json("invoice_company_list"), {"companies": []})
        self.setup_second()
        self.setup_company()
        self.assertEqual(self.ok_json("invoice_company_list"),
                         {"companies": [{"id": "example", "name": "Example Holding B.V."},
                                        {"id": "second", "name": "Second Co B.V."}]})

    def test_get_needs_the_company_once_there_are_two(self):
        self.setup_company()
        self.assertEqual(self.ok_json("invoice_company_get")["company"]["id"], "example")
        self.setup_second()
        self.assertEqual(self.fails("invoice_company_get"),
                         "error: company: say which one (example, second)")
        self.assertEqual(self.ok_json("invoice_company_get", {"company": "second"})["company"],
                         store.read_json("companies/second.json"))
        self.assertEqual(self.ok_json("invoice_company_get", {"company": "example"})["company"],
                         store.read_json("companies/example.json"))

    def test_get_says_the_next_number_not_the_starting_number(self):
        year = self.year
        self.setup_company(last_invoice_number=f"INV-{year}-0011")
        self.setup_customer()
        issued = [self.finalize(*self.new(items=ITEMS, invoice_date=f"{year}-01-15"))
                  ["invoice_number"] for _ in range(4)]
        self.assertEqual(issued, [f"INV-{year}-{seq:04}" for seq in range(12, 16)])
        out = self.ok_json("invoice_company_get")
        self.assertEqual(out, {"company": store.read_json("companies/example.json"),
                               "next_invoice_number": f"INV-{year}-0016"})
        self.assertEqual(out["company"]["numbering"]["next_seq"], 12)
        self.assertEqual(self.ok_json("invoice_company_set", {"company": "example", "fields": {}}),
                         out)

    def test_get_takes_the_year_from_the_companys_time_zone(self):
        self.ok("invoice_company_set", {"company": "example", "fields": {
            **COMPANY, "timezone": "Pacific/Auckland"}})
        self.setup_second()
        self.issue("example", "INV-2026-0003")
        self.issue("second", "INV-2026-0003")
        with mock.patch.object(tools.model, "today", lambda zone: (
                "2027-01-01" if zone == "Pacific/Auckland" else "2026-12-31")):
            for cid, number in (("example", "INV-2027-0001"), ("second", "INV-2026-0004")):
                self.assertEqual(self.ok_json("invoice_company_get", {"company": cid})
                                 ["next_invoice_number"], number)

    def test_the_descriptions_tell_the_starting_number_from_the_next_one(self):
        for name in ("invoice_company_get", "invoice_company_set"):
            text = invoices_server.TOOLS[name]["description"]
            self.assertIn("next_seq is a starting number", text, name)
            self.assertIn("next_invoice_number is what the next invoice gets", text, name)

    def test_get_before_setup_and_of_an_unknown_company(self):
        self.assertEqual(self.ok("invoice_company_get"),
                         "No company is set up yet. Set up a company first "
                         "(invoice_company_set).")
        self.setup_company()
        for unknown in ("second", "", "../companies/example"):
            self.assertEqual(self.fails("invoice_company_get", {"company": unknown}),
                             f"error: no company {unknown} (see invoice_company_list)")

    def test_the_company_helpers(self):
        with self.assertRaises(tools.ValidationError) as caught:
            tools._the_company(None)
        self.assertEqual(str(caught.exception), tools.SETUP_FIRST)
        self.setup_company()
        self.assertEqual(tools._the_company(None)["id"], "example")
        self.setup_second()
        with self.assertRaises(tools.ValidationError) as caught:
            tools._the_company(None)
        self.assertEqual(str(caught.exception), "company: say which one (example, second)")
        self.assertEqual(tools._the_company("second")["name"], "Second Co B.V.")
        self.assertEqual(tools._company("second")["name"], "Second Co B.V.")
        for helper in (tools._company, tools._the_company):
            with self.assertRaises(tools.ValidationError) as caught:
                helper("third")
            self.assertEqual(str(caught.exception),
                             "no company third (see invoice_company_list)")

    def test_set_changes_the_named_company_only(self):
        self.setup_company()
        self.setup_second(bank="Second Bank")
        first = store.read_json("companies/example.json")
        out = self.ok_json("invoice_company_set",
                           {"company": "second", "fields": {"country": "Belgium"}})
        self.assertEqual({k: out["company"][k] for k in ("id", "name", "bank", "country")},
                         {"id": "second", "name": "Second Co B.V.", "bank": "Second Bank",
                          "country": "Belgium"})
        self.assertEqual(store.read_json("companies/second.json"), out["company"])
        self.assertEqual(store.read_json("companies/example.json"), first)
        self.assertEqual(store.listdir("companies"), ["example.json", "second.json"])

    def test_currency_change_waits_for_this_companys_open_drafts(self):
        self.setup_company()
        self.setup_second()
        self.setup_customer()
        drafts = [self.new(company="example", items=ITEMS)[0] for _ in range(2)]
        other, _ = self.new(company="second", items=ITEMS)
        self.ok("invoice_company_set", {"company": "example", "fields": {"currency": "eur"}})
        before = store.read_json("companies/example.json")
        change = {"company": "example", "fields": {"currency": "USD"}}
        text = self.fails("invoice_company_set", change)
        self.assertIn("currency", text)
        self.assertIn("first, or discard those not yet being finalized", text)
        self.assertNotIn(other, text)
        self.assertEqual(store.read_json("companies/example.json"), before)
        for draft in drafts:
            self.assertIn(draft, text)
            self.ok("invoice_discard", {"draft_id": draft})
        self.assertEqual(self.ok_json("invoice_company_set", change)["company"]["currency"], "USD")

    def test_a_new_company_takes_nothing_from_the_first(self):
        self.setup_company()
        text = self.fails("invoice_company_set",
                          {"company": "second", "fields": {"name": "Second Co B.V."}})
        self.assertEqual(text, "error: company address_lines: is required")
        self.assertEqual(store.listdir("companies"), ["example.json"])

    def test_set_requires_the_company(self):
        self.setup_company()
        self.assertEqual(self.fails("invoice_company_set", {"fields": {"bank": "Other"}}),
                         "error: company: is required")
        self.assertEqual(self.ok_json("invoice_company_get")["company"]["bank"], COMPANY["bank"])

    def test_set_refuses_another_id_in_the_fields(self):
        self.assertIn("company id: cannot be changed", self.fails(
            "invoice_company_set", {"company": "example", "fields": {**COMPANY, "id": "second"}}))
        self.assertFalse(store.exists("companies"))

    def test_each_company_continues_its_own_series(self):
        year = self.year
        self.setup_company(last_invoice_number=f"INV-{year}-0041")
        r = self.ok_json("invoice_company_set", {
            "company": "second", "fields": {**COMPANY, "name": "Second Co B.V."},
            "last_invoice_number": f"INV-{year}-0007"})
        self.assertEqual(r["next_invoice_number"], f"INV-{year}-0008")
        r = self.ok_json("invoice_company_set", {"company": "example", "fields": {}})
        self.assertEqual(r["next_invoice_number"], f"INV-{year}-0042")

    def test_the_next_number_counts_the_companys_own_invoices(self):
        year = self.year
        self.setup_company()
        self.setup_second()
        self.issue("example", f"INV-{year}-0011")
        self.claim("example", f"INV-{year}-0012")
        self.issue("second", f"INV-{year}-0003")
        for cid, seq in (("example", 13), ("second", 4)):
            r = self.ok_json("invoice_company_set", {"company": cid, "fields": {}})
            self.assertEqual(r["next_invoice_number"], f"INV-{year}-{seq:04}")

    def test_invalid_issued_sequence_blocks_company_update_before_writing(self):
        self.setup_company()
        before = store.read_json("companies/example.json")
        store.write_json("invoices/example/N1.json", {"seq": 1})
        text = self.fails("invoice_company_set", {"company": "example", "fields": {"bank": "Other"}})
        self.assertIn("invoices/example/N1.json", text)
        self.assertEqual(store.read_json("companies/example.json"), before)

    def set_pattern(self, pattern):
        return self.ok_json("invoice_company_set", {
            "company": "example", "fields": {"numbering": {"pattern": pattern}}})

    def issue_number(self, year):
        draft = self.new(items=ITEMS, invoice_date=f"{year}-01-15", **{"from": "none"})
        return self.finalize(*draft)["invoice_number"]

    def test_pattern_change_does_not_count_a_literal_digit_as_sequence(self):
        self.setup_company()
        self.setup_customer()
        self.set_pattern("{YYYY}-1{seq:1}")
        self.assertEqual(self.issue_number(self.year), f"{self.year}-11")
        self.set_pattern("{YYYY}-{seq:1}")
        self.assertEqual(self.issue_number(self.year), f"{self.year}-2")

    def test_pattern_change_continues_each_invoice_year(self):
        self.setup_company()
        self.setup_customer()
        self.assertEqual(self.issue_number(2025), "INV-2025-0001")
        self.assertEqual(self.issue_number(self.year), f"INV-{self.year}-0001")
        self.set_pattern("B{YYYY}-{seq:4}")
        self.assertEqual(self.issue_number(2025), "B2025-0002")
        self.assertEqual(self.issue_number(self.year), f"B{self.year}-0002")

    def test_pattern_change_skips_a_clash_without_overwriting_files(self):
        self.setup_company()
        self.setup_customer()
        self.set_pattern("{YYYY}-{seq:1}2")
        first = self.issue_number(self.year)
        self.assertEqual(first, f"{self.year}-12")
        paths = [pathlib.Path(store.path(f"invoices/example/{first}.{ext}")) for ext in ("json", "pdf")]
        before = [path.read_bytes() for path in paths]
        out = self.set_pattern("{YYYY}-1{seq:1}")
        self.assertEqual(out["next_invoice_number"], f"{self.year}-13")
        second = self.issue_number(self.year)
        self.assertEqual(second, f"{self.year}-13")
        self.assertEqual([path.read_bytes() for path in paths], before)
        self.assertEqual(store.read_json(f"invoices/example/{second}.json").get("seq"), 3)

    def test_pattern_change_does_not_carry_over_a_clash(self):
        self.setup_company()
        self.setup_customer()
        self.set_pattern("{YYYY}-{seq:1}2")
        self.assertEqual(self.issue_number(self.year), f"{self.year}-12")
        self.set_pattern("{YYYY}-1{seq:1}")
        self.set_pattern("B{YYYY}-{seq:1}")
        self.assertEqual(self.issue_number(self.year), f"B{self.year}-2")

    def test_a_pattern_change_counts_an_open_claim(self):
        self.setup_company()
        self.claim("example", f"INV-{self.year}-0001")
        out = self.ok_json("invoice_company_set", {
            "company": "example", "fields": {"numbering": {"pattern": "F{YYYY}.{seq:3}"}}})
        self.assertEqual(out["next_invoice_number"], f"F{self.year}.002")
        self.assertEqual(out["company"]["numbering"]["next_seq"], 2)

    def test_a_pattern_change_ignores_the_other_companys_numbers(self):
        self.setup_company(last_invoice_number=f"INV-{self.year}-0041")
        self.setup_second()
        self.issue("example", f"INV-{self.year}-0042")
        self.issue("second", f"INV-{self.year}-0001")
        out = self.ok_json("invoice_company_set", {
            "company": "second", "fields": {"numbering": {"pattern": "F{YYYY}.{seq:3}"}}})
        self.assertEqual(out["next_invoice_number"], f"F{self.year}.002")
        self.assertEqual(out["company"]["numbering"],
                         {"pattern": "F{YYYY}.{seq:3}", "next_seq": 2, "seq_year": self.year})

    def change_pattern(self, cid):
        return "invoice_company_set", {
            "company": cid, "fields": {"numbering": {"pattern": "F{YYYY}.{seq:3}"}}}

    def test_a_pattern_change_continues_from_the_companys_own_old_pattern(self):
        self.setup_company()
        self.setup_second(numbering={"pattern": "S{YYYY}-{seq:4}"})
        self.issue("second", f"S{self.year}-0005")
        out = self.ok_json(*self.change_pattern("second"))
        self.assertEqual(out["next_invoice_number"], f"F{self.year}.006")
        self.assertEqual(store.read_json("companies/second.json")["numbering"],
                         {"pattern": "F{YYYY}.{seq:3}", "next_seq": 6, "seq_year": self.year})

    def test_another_years_floor_blocks_a_pattern_change_of_that_company_only(self):
        self.setup_company(last_invoice_number=f"INV-{self.year - 1}-0041")
        self.setup_second()
        before = store.read_json("companies/example.json")
        out = self.ok_json(*self.change_pattern("second"))
        self.assertEqual(out["next_invoice_number"], f"F{self.year}.001")
        self.assertIn(f"numbering.pattern: a starting number for {self.year - 1} is set",
                      self.fails(*self.change_pattern("example")))
        self.assertEqual(store.read_json("companies/example.json"), before)

    def test_a_pattern_change_keeps_the_companys_own_floor(self):
        self.setup_company()
        self.setup_second()
        self.ok("invoice_company_set", {"company": "second", "fields": {},
                                        "last_invoice_number": f"INV-{self.year}-0041"})
        out = self.ok_json(*self.change_pattern("second"))
        self.assertEqual(out["next_invoice_number"], f"F{self.year}.042")
        self.assertEqual(store.read_json("companies/second.json")["numbering"],
                         {"pattern": "F{YYYY}.{seq:3}", "next_seq": 42, "seq_year": self.year})

    def test_a_company_argument_that_is_no_id_writes_nothing(self):
        for bad in ("Example", "a/b", "..", "", "-a", "a" * 41, 5):
            text = self.fails("invoice_company_set", {"company": bad, "fields": COMPANY})
            self.assertEqual(text, f"error: company: {bad!r} is not a company id "
                                   "(1-40 lowercase letters, digits or '-')")
        self.assertFalse(store.exists("companies"))

    def test_numbering_cannot_be_cleared_through_the_tool(self):
        self.setup_company(last_invoice_number=f"INV-{self.year}-0041")
        self.assertIn("numbering: cannot be cleared", self.fails(
            "invoice_company_set", {"company": "example", "fields": {"numbering": None}}))
        self.assertEqual(
            self.ok_json("invoice_company_get")["company"]["numbering"]["next_seq"], 42)

    def test_a_starting_year_cannot_be_cleared_through_the_tool(self):
        self.setup_company(last_invoice_number=f"INV-{self.year}-0041")
        before = store.read_json("companies/example.json")
        for patch in ({"seq_year": None}, {"next_seq": 1, "seq_year": None}):
            self.assertEqual(self.fails("invoice_company_set", {
                "company": "example", "fields": {"numbering": patch}}),
                "error: numbering.seq_year: cannot be cleared; set last_invoice_number or "
                "next_seq with its year")
        self.assertEqual(store.read_json("companies/example.json"), before)
        out = self.ok_json("invoice_company_set", {"company": "example", "fields": {}})
        self.assertEqual(out["next_invoice_number"], f"INV-{self.year}-0042")

    def test_next_seq_with_null_year_defaults_to_this_year_without_a_stored_year(self):
        self.setup_company()
        for cid, fields in (("example", {}), ("second", COMPANY)):
            with self.subTest(company=cid):
                out = self.ok_json("invoice_company_set", {"company": cid, "fields": {
                    **fields, "numbering": {"next_seq": 42, "seq_year": None}}})
                self.assertEqual(out["company"]["numbering"]["seq_year"], self.year)
                self.assertEqual(out["next_invoice_number"], f"INV-{self.year}-0042")

    def test_null_year_with_next_seq_preserves_another_years_starting_number(self):
        self.setup_company(last_invoice_number=f"INV-{self.year - 1}-0007")
        before = store.read_json("companies/example.json")
        text = self.fails("invoice_company_set", {"company": "example", "fields": {
            "numbering": {"next_seq": 42, "seq_year": None}}})
        self.assertIn("numbering.seq_year: cannot be cleared", text)
        self.assertEqual(store.read_json("companies/example.json"), before)

    def test_the_setup_gate_needs_a_company(self):
        refused = "error: Set up a company first (invoice_company_set)"
        store.write_json("company.json", COMPANY)           # not where companies live
        store.write_json("companies/Not An Id.json", COMPANY)
        self.assertEqual(self.fails("invoice_discard", {"draft_id": "X"}), refused)
        self.setup_second()                                 # any company will do
        self.assertEqual(self.fails("invoice_discard", {"draft_id": "X"}), "error: no draft X")

    def test_company_tools_schemas_and_lock(self):
        schemas = {n: invoices_server.TOOLS[f"invoice_company_{n}"]
                   for n in ("list", "get", "set")}
        self.assertEqual({n: (sorted(t["schema"]["properties"]), t["schema"]["required"],
                              t["writes"]) for n, t in schemas.items()},
                         {"list": ([], [], False), "get": (["company"], [], True),
                          "set": (["company", "fields", "last_invoice_number"],
                                  ["company", "fields"], True)})


class TestCompany(ToolsTestBase):
    def test_last_invoice_number_sets_floor(self):
        out = self.setup_company(last_invoice_number="INV-2026-0041")
        self.assertEqual(out["company"]["numbering"]["next_seq"], 42)
        self.assertEqual(out["company"]["numbering"]["seq_year"], 2026)
        self.setup_customer()
        draft, ref = self.new(items=ITEMS, invoice_date="2026-11-30")
        self.assertEqual(self.finalize(draft, ref)["invoice_number"], "INV-2026-0042")

    def test_last_invoice_number_must_parse(self):
        text = self.fails("invoice_company_set", {"company": "example", "fields": COMPANY,
                                                  "last_invoice_number": "2026/41"})
        self.assertIn("2026/41", text)
        self.assertFalse(store.exists("companies/example.json"))

    def test_bad_pattern_refused(self):
        text = self.fails("invoice_company_set",
                          {"company": "example", "fields": {**COMPANY, "numbering": {"pattern": "INV-{seq:4}"}}})
        self.assertIn("numbering.pattern", text)

    def test_pattern_with_slash_refused_and_nothing_written(self):
        text = self.fails("invoice_company_set", {"company": "example", "fields": {
            **COMPANY, "numbering": {"pattern": "{YYYY}/{seq:3}"}}})
        self.assertIn("numbering.pattern", text)
        self.assertFalse(store.exists("companies/example.json"))
        self.setup_company()
        before = store.read_json("companies/example.json")
        self.fails("invoice_company_set",
                   {"company": "example", "fields": {"numbering": {"pattern": "{YYYY}/{seq:3}"}}})
        self.assertEqual(store.read_json("companies/example.json"), before)

    def test_overlong_tax_name_refused_on_set_only(self):
        text = self.fails("invoice_company_set", {"company": "example", "fields": {**COMPANY, "tax_name": "X" * 31}})
        self.assertIn("tax_name: at most 30", text)
        self.setup_company()
        stored = store.read_json("companies/example.json")
        stored["tax_name"] = "X" * 31                    # stored before the limit
        store.write_json("companies/example.json", stored)
        self.ok("invoice_company_set", {"company": "example", "fields": {"bank": "Other Bank"}})
        self.assertEqual(store.read_json("companies/example.json")["bank"], "Other Bank")

    def test_overlong_pattern_refused(self):
        text = self.fails("invoice_company_set", {"company": "example", "fields": {
            **COMPANY, "numbering": {"pattern": "X" * 21 + "-{YYYY}-{seq:4}"}}})
        self.assertIn("at most 20 characters", text)
        self.assertFalse(store.exists("companies/example.json"))

    def test_pattern_spaces_refused_only_when_set(self):
        self.setup_company()
        self.setup_customer()
        for pattern in (" {YYYY}-{seq:1}", "{YYYY}-{seq:1} ", "{YYYY}  {seq:1}"):
            with self.subTest(pattern=pattern):
                text = self.fails("invoice_company_set", {
                    "company": "example", "fields": {"numbering": {"pattern": pattern}}})
                self.assertIn("numbering.pattern", text)
                self.assertIn("start or end with a space", text)
                self.assertIn("two spaces in a row", text)
        self.ok("invoice_company_set", {
            "company": "example", "fields": {"numbering": {"pattern": "{YYYY} {seq:1}"}}})
        draft = self.new(items=ITEMS, invoice_date="2025-01-15")
        self.assertEqual(self.finalize(*draft)["invoice_number"], "2025 1")
        company = store.read_json("companies/example.json")
        company["numbering"]["pattern"] = " {YYYY}  {seq:1} "
        store.write_json("companies/example.json", company)
        self.ok("invoice_company_set", {"company": "example", "fields": {"bank": "Other Bank"}})
        draft = self.new(items=ITEMS, invoice_date="2026-01-15")
        self.assertEqual(self.finalize(*draft)["invoice_number"], " 2026  1 ")

    def test_pattern_change_carries_series_forward(self):
        self.setup_company()
        self.setup_customer()
        year = int(tools.model.today("Europe/Amsterdam")[:4])
        for _ in range(2):
            draft, ref = self.new(items=ITEMS, invoice_date=f"{year}-01-15")
            self.finalize(draft, ref)
        out = self.ok_json("invoice_company_set",
                           {"company": "example", "fields": {"numbering": {"pattern": "F{YYYY}.{seq:3}"}}})
        self.assertEqual(out["company"]["numbering"]["next_seq"], 3)
        self.assertEqual(out["company"]["numbering"]["seq_year"], year)
        self.assertEqual(out["next_invoice_number"], f"F{year}.003")
        draft, ref = self.new(items=ITEMS, invoice_date=f"{year}-02-15")
        self.assertEqual(self.finalize(draft, ref)["invoice_number"], f"F{year}.003")

    def test_pattern_change_refused_while_a_floor_for_another_year_is_set(self):
        year = int(tools.model.today("Europe/Amsterdam")[:4])
        self.setup_company(last_invoice_number=f"INV-{year - 1}-0041")
        self.setup_customer()
        before = store.read_json("companies/example.json")
        text = self.fails("invoice_company_set",
                          {"company": "example", "fields": {"numbering": {"pattern": "F{YYYY}.{seq:3}"}}})
        self.assertIn(f"starting number for {year - 1}", text)
        self.assertEqual(store.read_json("companies/example.json"), before)
        # The floor still holds: a draft dated in that year continues after 0041.
        draft, ref = self.new(items=ITEMS, invoice_date=f"{year - 1}-12-15")
        self.assertEqual(self.finalize(draft, ref)["invoice_number"], f"INV-{year - 1}-0042")
        # A floor for the current year lifts the refusal.
        self.ok("invoice_company_set", {"company": "example", "fields": {}, "last_invoice_number": f"INV-{year}-0003"})
        out = self.ok_json("invoice_company_set",
                           {"company": "example", "fields": {"numbering": {"pattern": "F{YYYY}.{seq:3}"}}})
        self.assertEqual(out["next_invoice_number"], f"F{year}.004")

    def test_next_seq_without_seq_year_applies_to_this_year(self):
        year = int(tools.model.today("Europe/Amsterdam")[:4])
        out = self.ok_json("invoice_company_set",
                           {"company": "example", "fields": {**COMPANY, "numbering": {"next_seq": 42}}})
        self.assertEqual(out["company"]["numbering"]["seq_year"], year)
        self.assertEqual(out["next_invoice_number"], f"INV-{year}-0042")

    def test_next_seq_for_last_year_starts_that_years_series_only(self):
        year = int(tools.model.today("Europe/Amsterdam")[:4])
        out = self.ok_json("invoice_company_set", {"company": "example", "fields": {
            **COMPANY, "numbering": {"next_seq": 5, "seq_year": year - 1}}})
        self.assertEqual(out["company"]["numbering"],
                         {"pattern": "INV-{YYYY}-{seq:4}", "next_seq": 5, "seq_year": year - 1})
        self.assertEqual(out["next_invoice_number"], f"INV-{year}-0001")
        self.setup_customer()
        draft, ref = self.new(items=ITEMS, invoice_date=f"{year - 1}-12-15")
        self.assertEqual(self.finalize(draft, ref)["invoice_number"], f"INV-{year - 1}-0005")

    def test_the_stored_pattern_sent_again_keeps_another_years_starting_number(self):
        year = int(tools.model.today("Europe/Amsterdam")[:4])
        numbering = self.setup_company(
            last_invoice_number=f"INV-{year - 1}-0041")["company"]["numbering"]
        self.assertEqual((numbering["next_seq"], numbering["seq_year"]), (42, year - 1))
        out = self.ok_json("invoice_company_set", {"company": "example", "fields": {
            "numbering": {"pattern": numbering["pattern"]}}})
        self.assertEqual(out["company"]["numbering"], numbering)
        self.assertEqual(out["next_invoice_number"], f"INV-{year}-0001")

    def test_pattern_change_with_explicit_next_seq(self):
        self.setup_company()
        out = self.ok_json("invoice_company_set", {"company": "example", "fields": {"numbering": {
            "pattern": "F{YYYY}.{seq:3}", "next_seq": 7}}})
        self.assertEqual(out["company"]["numbering"]["next_seq"], 7)

    def test_a_starting_number_with_a_new_pattern_never_lowers_the_series(self):
        year = int(tools.model.today("Europe/Amsterdam")[:4])
        self.setup_company()
        self.setup_second()
        self.setup_customer()
        new = {"pattern": "B{YYYY}-{seq:4}"}

        def issue(cid):
            return self.finalize(*self.new(company=cid, items=ITEMS, invoice_date=f"{year}-01-15"))
        for cid, change in (
                ("example", {"fields": {"numbering": {**new, "next_seq": 1}}}),
                ("second", {"fields": {"numbering": new}, "last_invoice_number": f"B{year}-0001"})):
            with self.subTest(cid):
                for _ in range(3):
                    issue(cid)
                out = self.ok_json("invoice_company_set", {"company": cid, **change})
                self.assertEqual(out["next_invoice_number"], f"B{year}-0004")
                self.assertEqual(issue(cid)["invoice_number"], f"B{year}-0004")

    def test_company_get_and_partial_update(self):
        self.assertIn("invoice_company_set", self.ok("invoice_company_get"))
        self.setup_company()
        self.ok("invoice_company_set", {"company": "example", "fields": {"bank": "ING"}})
        got = self.ok_json("invoice_company_get")["company"]
        self.assertEqual(got["bank"], "ING")
        self.assertEqual(got["name"], COMPANY["name"])


class TestCustomers(ToolsTestBase):
    def test_customer_crud(self):
        self.setup_customer()
        self.setup_customer("globex", name="Globex")
        listed = self.ok_json("invoice_customer_list")["customers"]
        self.assertEqual([c["id"] for c in listed], ["acme", "globex"])
        self.ok("invoice_customer_set", {"customer": "globex",
                                         "fields": {"email": {"cc": ["x@example.com"]}}})
        got = self.ok_json("invoice_customer_get", {"customer": "globex"})
        self.assertEqual(got["email"]["to"], ["ap@example.com"])
        self.assertEqual(got["email"]["cc"], ["x@example.com"])
        self.ok("invoice_customer_remove", {"customer": "globex"})
        self.fails("invoice_customer_get", {"customer": "globex"})
        self.fails("invoice_customer_remove", {"customer": "globex"})

    def test_customer_id_cannot_differ(self):
        self.fails("invoice_customer_set", {"customer": "acme",
                                            "fields": {**CUSTOMER, "id": "other"}})

    def test_bad_email_template_refused(self):
        text = self.fails("invoice_customer_set", {"customer": "acme", "fields": {
            **CUSTOMER, "email_template": "Subject: {nope}\n\nHi"}})
        self.assertIn("nope", text)

    def test_remove_refused_with_open_drafts(self):
        self.setup_company()
        self.setup_customer()
        self.new(items=ITEMS)
        text = self.fails("invoice_customer_remove", {"customer": "acme"})
        self.assertIn("draft", text)
        self.assertTrue(store.exists("customers/acme.json"))


class TestDrafts(ToolsTestBase):
    def setUp(self):
        super().setUp()
        self.setup_company()
        self.setup_customer()

    def test_new_without_prior_invoice_needs_items(self):
        self.assertIn("items", self.fails("invoice_new", {"customer": "acme"}))
        self.fails("invoice_new", {"customer": "acme", "from": "last"})

    def test_new_from_explicit_number_of_other_customer_refused(self):
        self.setup_customer("globex", name="Globex")
        draft, ref = self.new(items=ITEMS, invoice_date="2026-10-31")
        number = self.finalize(draft, ref)["invoice_number"]
        self.fails("invoice_new", {"customer": "globex", "from": number})
        self.fails("invoice_new", {"customer": "acme", "from": "INV-2099-0001"})
        summary = self.ok("invoice_new", {"customer": "acme", "from": number})
        self.assertIn(f"Copied from: {number}", summary)

    def test_last_picks_latest_invoice_date_including_legacy(self):
        store.write_json(f"invoices/example/{LEGACY['invoice_number']}.json", LEGACY)
        draft, ref = self.new(items=ITEMS, invoice_date="2026-10-31", period="2026-10")
        self.finalize(draft, ref)
        summary = self.ok("invoice_new", {"customer": "acme"})
        self.assertIn("Copied from: INV-2026-0011", summary)   # legacy, newer date
        self.assertIn("December 2026", summary)

    def test_new_with_unknown_customer(self):
        self.fails("invoice_new", {"customer": "ghost", "items": ITEMS})

    def test_edit_and_get_draft(self):
        draft, _ = self.new(items=ITEMS)
        summary = self.ok("invoice_edit", {"draft_id": draft, "operations": [
            {"op": "change_item", "id": "L1", "field": "unit_price", "value": "13000.00"},
            {"op": "add_item", "item": {"description": "Extra", "qty": "1",
                                        "unit_price": "10.00"}},
            {"op": "set", "field": "notes", "value": "Thanks"}]})
        self.assertIn("Notes: Thanks", summary)
        self.assertEqual(self.ok("invoice_get", {"id": draft}), summary)
        bad = self.fails("invoice_edit", {"draft_id": draft, "operations": [
            {"op": "remove_item", "id": "nope"}]})
        self.assertIn("nope", bad)

    def test_get_shows_what_was_approved_once_a_finalize_has_started(self):
        for step in ("finalizing", "invoice"):
            with self.subTest(step):
                self.setup_company()
                summary = self.ok("invoice_new", {"customer": "acme", "items": ITEMS,
                                                  "invoice_date": "2026-11-30"})
                draft, ref = self.draft_and_ref(summary)
                self.interrupt(step, draft, ref)
                self.ok("invoice_company_set", {"company": "example",
                                                "fields": {"name": "Renamed B.V."}})
                shown = self.ok("invoice_get", {"id": draft})
                self.assertIn("From: Example Holding B.V. (example)", shown)
                self.assertEqual(shown, summary)
                self.assertEqual(self.finalize(*self.draft_and_ref(shown))["total"], "10596.99")

    def test_a_record_without_content_is_not_a_started_finalize(self):
        summary = self.ok("invoice_new", {"customer": "acme", "items": ITEMS})
        draft, _ = self.draft_and_ref(summary)
        store.write_json("invoices/example/INV-2026-0011.json", {**LEGACY, "source_draft": draft})
        self.assertEqual(self.ok("invoice_get", {"id": draft}), summary)

    def test_a_draft_not_started_follows_the_profile_while_another_is_interrupted(self):
        started, started_ref = self.new(items=ITEMS, invoice_date="2026-11-30")
        draft, old_ref = self.new(items=ITEMS, invoice_date="2026-11-30")
        self.interrupt("invoice", started, started_ref)
        self.ok("invoice_company_set", {"company": "example", "fields": {"name": "Renamed B.V."}})
        self.setup_customer(name="New Name B.V.")
        shown = self.ok("invoice_get", {"id": draft})
        self.assertIn("From: Renamed B.V. (example)", shown)
        self.assertIn("New Name B.V.", shown)
        texts = self.preview_texts(draft)
        self.assertIn("New Name B.V.", texts)
        self.assertNotIn("Acme Biotech B.V.", texts)
        ref = self.draft_and_ref(shown)[1]
        self.assertNotEqual(ref, old_ref)
        call = {"draft_id": draft, "customer": "New Name B.V.", "approval_ref": ref}
        lines = self.ok_json("describe_call", {"tool": "invoice_finalize", "arguments": call})["lines"]
        self.assertEqual([row["value"] for row in lines], [
            "Renamed B.V. (example)", "New Name B.V. (acme)", "€ 10.596,99"])
        self.assertIn("it is for New Name B.V. (acme)", self.fails(
            "invoice_finalize", {**call, "customer": "Acme Biotech B.V."}))
        self.assertEqual(self.ok_json("invoice_finalize", call)["invoice_number"], "INV-2026-0002")

    def test_edit_and_discard_refuse_locked_draft(self):
        draft, _ = self.new(items=ITEMS)
        with mock.patch.object(finalize, "is_draft_locked", return_value=True):
            self.fails("invoice_edit", {"draft_id": draft, "operations": [
                {"op": "set", "field": "notes", "value": "x"}]})
            self.fails("invoice_discard", {"draft_id": draft})
        self.assertTrue(store.exists(f"drafts/{draft}.json"))

    def test_discard(self):
        draft, _ = self.new(items=ITEMS)
        self.ok("invoice_discard", {"draft_id": draft})
        self.assertFalse(store.exists(f"drafts/{draft}.json"))
        self.fails("invoice_discard", {"draft_id": draft})

    def test_preview_writes_pdf_to_outbox(self):
        draft, _ = self.new(items=ITEMS)
        text = self.ok("invoice_preview", {"draft_id": draft})
        path = text.removeprefix("Path: ")
        self.assertTrue(text.startswith("Path: "))
        self.assertEqual(os.path.dirname(path), self.outbox)
        self.assertRegex(os.path.basename(path), rf"^invoice-draft-{draft}-[0-9a-f]{{6}}\.pdf$")
        with open(path, "rb") as f:
            self.assertTrue(f.read().startswith(b"%PDF"))
        self.assertEqual([n for n in os.listdir(self.outbox) if n.endswith(".part")], [])

    def preview_texts(self, draft):
        path = self.ok("invoice_preview", {"draft_id": draft}).removeprefix("Path: ")
        with open(path, "rb") as f:
            return [t["text"] for t in pdfparse.texts(f.read())]

    def test_preview_shows_what_was_approved_once_a_finalize_has_started(self):
        for step in ("finalizing", "invoice"):
            with self.subTest(step):
                self.setup_customer()
                draft, ref = self.new(items=ITEMS, invoice_date="2026-11-30")
                approved = self.preview_texts(draft)
                self.assertIn("Acme Biotech B.V.", approved)
                self.interrupt(step, draft, ref)
                self.setup_customer(name="Renamed B.V.")
                self.assertEqual(self.preview_texts(draft), approved)
                self.finalize(draft, ref)       # or the next round would stop in this claim

    def test_preview_shows_what_was_approved_when_the_finalize_completes_meanwhile(self):
        # A reader without the lock (the approval card uses the same lookup): another
        # call may complete the claim between its reads.
        draft, ref = self.new(items=ITEMS, invoice_date="2026-11-30")
        approved = self.preview_texts(draft)
        self.interrupt("finalizing", draft, ref)
        self.setup_customer(name="Renamed B.V.")
        meanwhile = [finalize.resume_pending]

        def then_complete(read):
            def run(*args):
                found = read(*args)
                if meanwhile:
                    meanwhile.pop()()
                return found
            return run
        with (mock.patch.object(ledger, "claims", then_complete(ledger.claims)),
              mock.patch.object(ledger, "invoices", then_complete(ledger.invoices))):
            self.assertEqual(self.preview_texts(draft), approved)
        self.assertEqual(store.listdir("finalizing/example"), [])       # it did complete

    def test_list_and_get_with_legacy(self):
        store.write_json(f"invoices/example/{LEGACY['invoice_number']}.json", LEGACY)
        draft, ref = self.new(items=ITEMS, invoice_date="2026-12-31", period="2026-12")
        issued = self.finalize(draft, ref)["invoice_number"]
        open_draft, _ = self.new(items=ITEMS, invoice_date="2027-01-05")
        out = self.ok_json("invoice_list")
        self.assertEqual([d["draft_id"] for d in out["drafts"]], [open_draft])
        self.assertEqual([i["invoice_number"] for i in out["invoices"]],
                         [issued, "INV-2026-0011"])
        self.assertTrue(out["invoices"][1]["legacy"])
        self.assertEqual(out["invoices"][0]["total"], "€ 10.596,99")
        self.assertEqual(self.ok_json("invoice_list", {"year": 2027})["invoices"], [])
        self.assertEqual(self.ok_json("invoice_list", {"customer": "globex"})["drafts"], [])
        legacy = self.ok_json("invoice_get", {"id": "INV-2026-0011"})
        self.assertTrue(legacy["legacy"])
        self.assertEqual(legacy["line_items"][0]["unit_price"], "8400.00")
        full = self.ok_json("invoice_get", {"id": issued})
        self.assertEqual(full["totals"]["total"], "€ 10.596,99")
        self.fails("invoice_get", {"id": "NOPE"})

    def test_package_reissues_and_refuses_legacy(self):
        store.write_json(f"invoices/example/{LEGACY['invoice_number']}.json", LEGACY)
        draft, ref = self.new(items=ITEMS, invoice_date="2026-12-31")
        first = self.finalize(draft, ref)
        again = self.ok_json("invoice_package", {"invoice_number": first["invoice_number"]})
        self.assertEqual(again["email"], first["email"])
        self.assertNotEqual(again["pdf_path"], first["pdf_path"])
        self.assertIn("Gmail", self.fails("invoice_package",
                                          {"invoice_number": "INV-2026-0011"}))


class TestSenders(ToolsTestBase):
    LICENCE = [{"description": "Licence", "qty": "1", "unit_price": "500.00"}]
    BOTH = ("error: company: acme was invoiced by example, second; the last invoice "
            "(second/INV-2026-0001) was from second. Say which company sends this one.")

    def setUp(self):
        super().setUp()
        self.setup_customer()

    def both(self, **fields):
        self.setup_company()
        self.setup_second(**fields)

    def issue(self, company, **new_args):
        args = {"from": "none", "items": ITEMS, "invoice_date": "2026-10-31", **new_args}
        return self.finalize(*self.new(company=company, **args))

    def issue_both(self):
        self.both()
        self.issue("example")
        self.issue("second", invoice_date="2026-11-30", items=self.LICENCE)

    def test_case_2_a_customer_one_company_bills_needs_no_company(self):
        self.both()
        self.issue("example")
        summary = self.ok("invoice_new", {"customer": "acme"})
        self.assertEqual(summary.splitlines()[1], "From: Example Holding B.V. (example)")
        self.assertIn("Copied from: INV-2026-0001", summary)

    def test_case_2_only_this_customers_history_counts(self):
        self.both()
        self.issue("second", items=self.LICENCE)
        self.setup_customer("other", name="Other")
        draft, ref = self.new(customer="other", company="example", items=ITEMS,
                              invoice_date="2026-12-01")
        self.ok("invoice_finalize", {"draft_id": draft, "customer": "other", "approval_ref": ref})
        for extra in ({}, {"from": "last"}, {"from": "none", "items": ITEMS}):
            summary = self.ok("invoice_new", {"customer": "acme", **extra})
            self.assertEqual(summary.splitlines()[1], "From: Second Co B.V. (second)")
            if extra.get("from") == "none":
                self.assertNotIn("Copied from", summary)
            else:
                self.assertIn("Licence", summary)

    def test_case_3_a_customer_both_bill_is_asked_about(self):
        self.issue_both()
        for extra in ({}, {"from": "last"}):
            self.assertEqual(self.fails("invoice_new", {"customer": "acme", **extra}), self.BOTH)
        self.setup_company("third")
        self.issue("third")
        self.assertEqual(self.fails("invoice_new", {"customer": "acme"}),
                         self.BOTH.replace("example, second;", "example, second, third;"))
        self.assertEqual(store.listdir("drafts"), [])

    def test_case_1_a_named_company_copies_its_own_last_invoice(self):
        self.both()
        self.issue("second")
        self.issue("second", items=self.LICENCE)
        self.issue("example", invoice_date="2026-11-30")
        for extra in ({}, {"from": "last"}):
            summary = self.ok("invoice_new", {"customer": "acme", "company": "second", **extra})
            self.assertEqual(summary.splitlines()[1], "From: Second Co B.V. (second)")
            self.assertIn("Copied from: INV-2026-0002", summary)
            self.assertIn("Licence", summary)
            self.assertNotIn("Management fee", summary)
        summary = self.ok("invoice_new", {"customer": "acme", "company": "second",
                                          "from": "none", "items": ITEMS})
        self.assertNotIn("Copied from", summary)
        self.assertIn("Management fee", summary)

    def test_case_1_a_named_company_that_never_billed_copies_the_customers_last(self):
        self.both()
        self.issue("example")
        summary = self.ok("invoice_new", {"customer": "acme", "company": "second"})
        self.assertEqual(summary.splitlines()[1], "From: Second Co B.V. (second)")
        self.assertIn("Management fee", summary)
        self.assertIn("Copied from: INV-2026-0001 (example)", summary)
        self.setup_company("third")
        self.issue("third", items=self.LICENCE, invoice_date="2026-11-30")
        summary = self.ok("invoice_new", {"customer": "acme", "company": "second", "from": "last"})
        self.assertIn("Copied from: INV-2026-0001 (third)", summary)
        self.assertIn("Licence", summary)

    def same_day(self, first, last):
        """Both companies issue INV-2026-0001 on one date, `last` an hour after `first`."""
        self.both()
        for cid, items, hour in ((first, ITEMS, "10"), (last, self.LICENCE, "11")):
            self.issue(cid, items=items)
            path = f"invoices/{cid}/INV-2026-0001.json"
            store.write_json(path, {**store.read_json(path),
                                    "finalized_at": f"2026-10-31T{hour}:00:00+00:00"})

    def test_the_last_of_two_invoices_of_one_date_is_the_one_finalized_last(self):
        for first, last in (("example", "second"), ("second", "example")):
            with self.subTest(last=last):
                self.setUp()
                self.same_day(first, last)
                self.assertEqual(self.fails("invoice_new", {"customer": "acme"}),
                                 self.BOTH.replace("(second/", f"({last}/")
                                          .replace("from second.", f"from {last}."))
                self.setup_company("third")
                summary = self.ok("invoice_new", {"customer": "acme", "company": "third"})
                self.assertIn(f"Copied from: INV-2026-0001 ({last})", summary)
                self.assertIn("Licence", summary)
                self.assertNotIn("Management fee", summary)

    def test_the_list_puts_the_invoice_finalized_last_first(self):
        number = "INV-2026-0001"
        for first, last in (("second", "example"), ("example", "second")):
            with self.subTest(last=last):
                self.setUp()
                self.same_day(first, last)
                self.issue(first, invoice_date="2026-10-30")      # an earlier date, finalized later
                self.issue(first, invoice_date="2026-11-30")
                rows = self.ok_json("invoice_list")["invoices"]
                self.assertEqual([(r["company_id"], r["invoice_number"]) for r in rows],
                                 [(first, "INV-2026-0003"), (last, number), (first, number),
                                  (first, "INV-2026-0002")])

    def test_the_invoice_date_goes_before_the_moment_of_finalize(self):
        self.same_day("example", "second")
        path = "invoices/example/INV-2026-0001.json"
        record = store.read_json(path)
        record["content"]["invoice_date"] = "2026-11-01"
        store.write_json(path, record)
        self.assertIn("the last invoice (example/INV-2026-0001) was from example",
                      self.fails("invoice_new", {"customer": "acme"}))

    def test_case_1_no_history(self):
        self.both()
        args = {"customer": "acme", "company": "second"}
        self.assertEqual(self.fails("invoice_new", {**args, "from": "last"}),
                         'error: customer acme has no previous invoice; give items (from: "none")')
        self.assertIn("items: a new invoice needs", self.fails("invoice_new", args))
        summary = self.ok("invoice_new", {**args, "items": ITEMS})
        self.assertEqual(summary.splitlines()[1], "From: Second Co B.V. (second)")
        self.assertNotIn("Copied from", summary)

    def test_case_0_a_named_invoice_gives_the_sender(self):
        self.issue_both()
        args = {"customer": "acme", "from": "second/INV-2026-0001"}
        summary = self.ok("invoice_new", args)
        self.assertEqual(summary.splitlines()[1], "From: Second Co B.V. (second)")
        summary = self.ok("invoice_new", {**args, "company": "example"})
        self.assertEqual(summary.splitlines()[1], "From: Example Holding B.V. (example)")
        self.assertIn("Licence", summary)
        self.assertIn("Copied from: INV-2026-0001 (second)", summary)
        self.assertEqual(self.fails("invoice_new", {**args, "from": "INV-2026-0001"}),
                         "error: ambiguous invoice INV-2026-0001: use one of "
                         "example/INV-2026-0001, second/INV-2026-0001")

    def test_the_view_of_a_copied_invoice_names_the_source_and_its_company(self):
        self.both()
        self.issue("example")
        self.issue("second", items=self.LICENCE)
        self.issue("second", **{"from": "example/INV-2026-0001"}, items=None)
        view = self.ok_json("invoice_get", {"id": "second/INV-2026-0002"})
        self.assertEqual((view["source_company"], view["source_invoice"]),
                         ("example", "INV-2026-0001"))
        view = self.ok_json("invoice_get", {"id": "second/INV-2026-0001"})
        self.assertNotIn("source_company", view)
        self.assertNotIn("source_invoice", view)

    def copy_issued(self, source, target):
        """The issued JSON and PDF of `source` (<company>/<number>) placed as `target`."""
        for ext in ("json", "pdf"):
            with open(store.path(f"invoices/{source}.{ext}"), "rb") as f:
                store.write_bytes(f"invoices/{target}.{ext}", f.read())

    def test_an_invoice_copied_to_another_company_is_refused_by_reference(self):
        self.both()
        number = "INV-2026-0001"
        draft, ref = self.new(company="second", items=self.LICENCE, invoice_date="2026-10-31",
                              **{"from": "none"})
        pkg = self.finalize(draft, ref)
        view = self.ok_json("invoice_get", {"id": f"second/{number}"})
        self.copy_issued(f"second/{number}", f"example/{number}")
        refused = f"error: invoices/example/{number}.json: not a record of company example"
        for tool, args in (("invoice_get", {"id": f"example/{number}"}),
                           ("invoice_package", {"invoice_number": f"example/{number}"}),
                           ("invoice_new", {"customer": "acme", "from": f"example/{number}"}),
                           ("invoice_finalize", {"draft_id": draft, "customer": "acme",
                                                 "approval_ref": ref})):
            self.assertEqual(self.fails(tool, args), refused, tool)
        self.assertEqual(self.ok_json("describe_call", {"tool": "invoice_finalize", "arguments": {
            "draft_id": draft, "customer": "acme", "approval_ref": ref}}), {"lines": []})
        self.assertEqual(self.ok_json("invoice_get", {"id": f"second/{number}"}), view)
        again = self.ok_json("invoice_package", {"invoice_number": f"second/{number}"})
        self.assertEqual({**again, "pdf_path": None}, {**pkg, "pdf_path": None})

    def test_an_invoice_stored_under_another_number_is_refused_by_reference(self):
        self.setup_company()
        self.issue("example")
        self.copy_issued("example/INV-2026-0001", "example/INV-2026-0007")
        for tool, key in (("invoice_get", "id"), ("invoice_package", "invoice_number")):
            for ref in ("INV-2026-0007", "example/INV-2026-0007"):
                self.assertEqual(self.fails(tool, {key: ref}),
                                 "error: invoices/example/INV-2026-0007.json: "
                                 "not the record of INV-2026-0007")
            self.ok(tool, {key: "INV-2026-0001"})

    def test_a_key_nothing_has_says_what_was_looked_for(self):
        self.issue_both()
        for key, text in (("ZZZZ", "no draft or invoice ZZZZ"),
                          ("second/ZZZZ", "no invoice second/ZZZZ"),
                          ("INV-2026-0001", "ambiguous invoice INV-2026-0001: use one of "
                                            "example/INV-2026-0001, second/INV-2026-0001")):
            self.assertEqual(self.fails("invoice_get", {"id": key}), f"error: {text}")
        store.write_json("finalizing/second/INV-2026-0002.json",
                         {"invoice_number": "INV-2026-0002"})
        self.assertEqual(self.fails("invoice_get", {"id": "INV-2026-0002"}),
                         "error: invoice second/INV-2026-0002: that finalize is not complete; "
                         "finalize the draft again")

    def test_a_unique_bare_number_uses_its_folder_whatever_id_the_content_holds(self):
        self.both()
        number = self.issue("second", items=self.LICENCE)["invoice_number"]
        path = f"invoices/second/{number}.json"
        record = store.read_json(path)
        del record["company_id"]
        record["content"]["company"]["id"] = "example"
        store.write_json(path, record)
        self.assertEqual(self.ok_json("invoice_get", {"id": number})["company_id"], "second")
        self.assertEqual(self.ok_json("invoice_package", {"invoice_number": number})["company_id"],
                         "second")
        draft, _ = self.new(**{"from": number})
        saved = store.read_json(f"drafts/{draft}.json")
        self.assertEqual((saved["company_id"], saved["source_company"]), ("second", "second"))
        self.assertEqual(store.read_json(path), record)
        store.write_json(path, {**record, "company_id": "example"})
        for tool, args in (("invoice_new", {"customer": "acme", "from": number}), ("invoice_list", {})):
            self.assertEqual(self.fails(tool, args), f"error: {path}: not a record of company second")

    def test_a_draft_id_takes_precedence_over_an_invoice_number(self):
        self.issue_both()
        with mock.patch.object(tools.invoice, "_draw_id", return_value="INV-2026-0001"):
            summary = self.ok("invoice_new", {"company": "second", "customer": "acme"})
        self.assertEqual(self.ok("invoice_get", {"id": "INV-2026-0001"}), summary)

    def test_a_missing_inferred_sender_never_creates_a_draft(self):
        self.setup_company()
        store.write_json("invoices/ghost/INV-2026-0011.json", LEGACY)
        for extra in ({}, {"from": "ghost/INV-2026-0011"}, {"from": "none", "items": ITEMS}):
            self.assertEqual(self.fails("invoice_new", {"customer": "acme", **extra}),
                             "error: no company ghost (see invoice_company_list)")
        self.assertEqual(store.listdir("drafts"), [])

    def test_unknown_sender_never_creates_a_draft(self):
        self.setup_company()
        self.issue("example")
        for extra in ({}, {"from": "none", "items": ITEMS}, {"from": "example/INV-2026-0001"}):
            self.assertEqual(self.fails("invoice_new", {"customer": "acme", "company": "ghost",
                                                        **extra}),
                             "error: no company ghost (see invoice_company_list)")
        self.assertEqual(store.listdir("drafts"), [])

    def test_case_4_a_new_customer_needs_the_company_once_there_are_two(self):
        self.setup_second()
        args = {"customer": "acme", "from": "none", "items": ITEMS}
        self.assertEqual(self.ok("invoice_new", args).splitlines()[1], "From: Second Co B.V. (second)")
        self.setup_company()
        for extra in (args, {"customer": "acme", "items": ITEMS}):
            self.assertEqual(self.fails("invoice_new", extra),
                             "error: company: say which company sends this one (example, second)")

    def test_from_none_follows_cases_2_to_4(self):
        self.issue_both()
        self.assertEqual(self.fails("invoice_new", {"customer": "acme", "from": "none",
                                                    "items": ITEMS}), self.BOTH)
        self.assertEqual(store.listdir("drafts"), [])

    def test_lines_are_not_copied_from_another_currency(self):
        self.both(currency="USD")
        self.issue("example")
        args = {"customer": "acme", "company": "second"}
        for extra in ({}, {"from": "example/INV-2026-0001"}):
            self.assertEqual(self.fails("invoice_new", {**args, **extra}),
                             "error: invoice INV-2026-0001 is in EUR and Second Co B.V. "
                             "invoices in USD; give the items")
        self.assertEqual(store.listdir("drafts"), [])
        self.assertIn("Licence", self.ok("invoice_new", {**args, "items": self.LICENCE}))

    def test_the_copied_invoices_currency_is_the_one_it_was_issued_in(self):
        self.both()
        self.issue("example")
        self.ok("invoice_company_set", {"company": "example", "fields": {"currency": "USD"}})
        self.assertIn("Management fee", self.ok("invoice_new", {"customer": "acme",
                                                                "company": "second"}))
        self.assertIn("invoices in USD; give the items",
                      self.fails("invoice_new", {"customer": "acme", "company": "example"}))

    def test_a_pattern_change_carries_only_this_companys_series(self):
        self.both()
        year = int(tools.model.today("Europe/Amsterdam")[:4])
        for cid in ("example", "second", "second"):
            self.issue(cid, invoice_date=f"{year}-01-15")
        out = self.ok_json("invoice_company_set", {"company": "example",
                           "fields": {"numbering": {"pattern": "F{YYYY}.{seq:3}"}}})
        self.assertEqual(out["next_invoice_number"], f"F{year}.002")
        pkg = self.issue("example", invoice_date=f"{year}-02-15")
        self.assertEqual(pkg["invoice_number"], f"F{year}.002")

    def switch(self, draft, value):
        return {"draft_id": draft, "operations": [{"op": "set", "field": "company", "value": value}]}

    def test_invalid_company_edits_leave_the_draft_unchanged(self):
        self.setup_company()
        draft, _ = self.new(items=ITEMS)
        before = store.read_json(f"drafts/{draft}.json")
        for value in (None, [], 42, "ghost"):
            self.assertEqual(self.fails("invoice_edit", self.switch(draft, value)),
                             f"error: no company {value} (see invoice_company_list)")
            self.assertEqual(store.read_json(f"drafts/{draft}.json"), before)

    def test_an_old_ref_is_refused_after_a_switch_between_twin_companies(self):
        self.setup_company()
        self.setup_company("twin")
        draft, ref = self.new(company="example", items=ITEMS)
        summary = self.ok("invoice_edit", self.switch(draft, "twin"))
        self.assertEqual(summary.splitlines()[1], "From: Example Holding B.V. (twin)")
        error = self.fails("invoice_finalize", {"draft_id": draft, "customer": "acme",
                                                "approval_ref": ref})
        self.assertIn("Nothing was issued", error)
        self.assertTrue(error.endswith(summary))
        for sub in ("invoices/example", "invoices/twin", "finalizing/example", "finalizing/twin"):
            self.assertEqual(store.listdir(sub), [], sub)

    def test_a_draft_being_finalized_in_any_company_cannot_change(self):
        self.both()
        draft, ref = self.new(company="second", items=ITEMS, invoice_date="2026-10-31")

        def crash(step):
            if step == "finalizing":
                raise RuntimeError("interrupted")

        with mock.patch.object(finalize, "_STEP_HOOK", crash):
            self.assertEqual(self.fails("invoice_finalize", {"draft_id": draft, "customer": "acme",
                                                             "approval_ref": ref}),
                             "error: RuntimeError: interrupted")
        self.assertTrue(store.exists("finalizing/second/INV-2026-0001.json"))
        before = store.read_json(f"drafts/{draft}.json")
        self.assertIn("is being finalized", self.fails("invoice_edit", self.switch(draft, "example")))
        self.assertIn("is being finalized", self.fails("invoice_discard", {"draft_id": draft}))
        self.assertEqual(store.read_json(f"drafts/{draft}.json"), before)

    def test_the_sender_of_a_draft_is_switched_by_an_edit(self):
        self.both()
        draft, ref = self.new(company="example", items=ITEMS, invoice_date="2026-10-31")
        summary = self.ok("invoice_edit", self.switch(draft, "second"))
        self.assertEqual(summary.splitlines()[1], "From: Second Co B.V. (second)")
        self.assertEqual(self.ok("invoice_get", {"id": draft}), summary)
        self.assertNotEqual(self.draft_and_ref(summary)[1], ref)
        self.assertIn("Nothing was issued", self.fails("invoice_finalize", {
            "draft_id": draft, "customer": "acme", "approval_ref": ref}))
        with mock.patch.object(tools.invoice_pdf, "render_invoice", return_value=b"preview") as render:
            self.ok("invoice_preview", {"draft_id": draft})
            self.assertEqual(render.call_args.args[0]["company"]["id"], "second")
        pkg = self.finalize(*self.draft_and_ref(summary))
        self.assertEqual((pkg["company_id"], pkg["invoice_number"]), ("second", "INV-2026-0001"))

    def test_a_bare_number_two_companies_have_is_refused_and_each_qualified_one_works(self):
        self.issue_both()
        number = "INV-2026-0001"
        for tool, key in (("invoice_get", "id"), ("invoice_package", "invoice_number")):
            self.assertEqual(self.fails(tool, {key: number}),
                             f"error: ambiguous invoice {number}: use one of "
                             f"example/{number}, second/{number}")
        for cid, name, line, other, total in (
                ("example", COMPANY["name"], "Management fee", "Licence", "10596.99"),
                ("second", "Second Co B.V.", "Licence", "Management fee", "605.00")):
            ref = f"{cid}/{number}"
            view = self.ok_json("invoice_get", {"id": ref})
            self.assertEqual((view["company_id"], view["company_name"], view["invoice_number"]),
                             (cid, name, number))
            self.assertEqual(view["line_items"][0]["description"], line)
            pkg = self.ok_json("invoice_package", {"invoice_number": ref})
            self.assertEqual((pkg["company_id"], pkg["invoice_number"], pkg["request_id"], pkg["total"]),
                             (cid, number, f"invoice:{cid}:{number}", total))
            summary = self.ok("invoice_new", {"customer": "acme", "from": ref})
            self.assertEqual(summary.splitlines()[1], f"From: {name} ({cid})")
            self.assertIn(line, summary)
            self.assertNotIn(other, summary)

    def test_tools_work_once_any_company_exists(self):
        self.assertIn("Set up a company first", self.fails("invoice_list"))
        self.setup_second()
        self.assertEqual(self.ok_json("invoice_list"), {"drafts": [], "invoices": []})

    def test_get_and_package_run_under_the_store_lock(self):
        for name in ("invoice_get", "invoice_package", "invoice_new"):
            self.assertTrue(invoices_server.TOOLS[name]["writes"], name)

    def test_sender_parameters_are_advertised(self):
        for name in ("invoice_new", "invoice_list"):
            schema = invoices_server.TOOLS[name]["schema"]
            self.assertEqual(schema["properties"]["company"]["type"], "string")
            self.assertNotIn("company", schema["required"])
        self.assertIn('"company"', invoices_server.TOOLS["invoice_edit"]["description"])
        new = invoices_server.TOOLS["invoice_new"]["schema"]["properties"]
        self.assertIn("<number> or <company>/<number>", new["from"]["description"])
        self.assertIn("Needed when more than one company has billed this customer, or there are "
                      "several companies and no history", new["company"]["description"])

    def test_the_list_of_an_unknown_company_is_refused(self):
        self.issue_both()
        for given in ("Second Co", "ghost", ""):
            self.assertEqual(self.fails("invoice_list", {"company": given}),
                             f"error: no company {given} (see invoice_company_list)")
        self.setup_company("third")             # known, with nothing issued
        self.assertEqual(self.ok_json("invoice_list", {"company": "third"}),
                         {"drafts": [], "invoices": []})

    def test_the_list_names_each_rows_company_and_formats_with_it(self):
        self.both(locale="en-US", currency="USD")
        for cid in ("example", "second"):
            self.issue(cid)
            self.new(company=cid)
        out = self.ok_json("invoice_list")
        for kind in ("drafts", "invoices"):
            self.assertCountEqual([(r["company_id"], r["total"]) for r in out[kind]],
                                  [("example", "€ 10.596,99"), ("second", "$10,596.99")])
            for cid in ("example", "second"):
                rows = self.ok_json("invoice_list", {"company": cid})[kind]
                self.assertEqual(rows, [r for r in out[kind] if r["company_id"] == cid])
        draft = next(d for d in out["drafts"] if d["company_id"] == "example")
        self.ok("invoice_discard", {"draft_id": draft["draft_id"]})
        self.ok("invoice_company_set", {"company": "example",
                                        "fields": {"currency": "USD", "name": "Changed"}})
        row = self.ok_json("invoice_list", {"company": "example"})["invoices"][0]
        self.assertEqual(row["total"], "€ 10.596,99")
        view = self.ok_json("invoice_get", {"id": "example/INV-2026-0001"})
        self.assertEqual(view["company_name"], COMPANY["name"])

    def test_a_record_laid_out_as_the_production_move_leaves_it_lists_shows_and_copies(self):
        self.setup_company(last_invoice_number="INV-2026-0011")
        self.issue("example", invoice_date="2026-11-30", items=self.LICENCE)
        path = "invoices/example/INV-2026-0012.json"
        rec = store.read_json(path)
        del rec["content"]["company"]["id"]
        del rec["content"]["source_company"]
        rec["request_id"] = "invoice-INV-2026-0012"
        store.write_json(path, rec)
        store.write_json("invoices/example/INV-2026-0011.json", {**LEGACY, "company_id": "example"})
        rows = self.ok_json("invoice_list")["invoices"]
        self.assertEqual([(r["company_id"], r["invoice_number"]) for r in rows],
                         [("example", "INV-2026-0012"), ("example", "INV-2026-0011")])
        legacy = self.ok_json("invoice_get", {"id": "INV-2026-0011"})
        self.assertEqual(legacy["company_id"], "example")
        self.assertNotIn("company_name", legacy)
        view = self.ok_json("invoice_get", {"id": "INV-2026-0012"})
        self.assertEqual((view["company_id"], view["company_name"]), ("example", COMPANY["name"]))
        summary = self.ok("invoice_new", {"customer": "acme"})
        self.assertIn("Copied from: INV-2026-0012", summary)
        self.assertIn("Licence", summary)
        pkg = self.ok_json("invoice_package", {"invoice_number": "INV-2026-0012"})
        self.assertEqual(pkg["request_id"], "invoice-INV-2026-0012")
        self.assertIn("Gmail", self.fails("invoice_package", {"invoice_number": "INV-2026-0011"}))
        self.assertEqual(store.read_json(path), rec)
        self.setup_second(currency="USD")
        self.assertIn("is in EUR", self.fails("invoice_new", {"customer": "acme",
                      "company": "second", "from": "INV-2026-0011"}))


class TestLikeLastTimeAfterSetup(ToolsTestBase):
    def test_floor_then_like_last_time_continues_the_series(self):
        # an existing series taken over at setup, then "like last time" from the first
        # invoice issued here: lines copied, period advanced, numbering continues
        out = self.setup_company(last_invoice_number="INV-2026-0011")
        self.assertEqual(out["company"]["numbering"]["next_seq"], 12)
        self.setup_customer()
        draft, ref = self.new(**{"from": "none"}, items=ITEMS, period="2026-11",
                              invoice_date="2026-11-28")
        self.assertEqual(self.finalize(draft, ref)["invoice_number"], "INV-2026-0012")

        summary = self.ok("invoice_new", {"customer": "acme", "invoice_date": "2026-12-03"})
        self.assertIn("Copied from: INV-2026-0012", summary)
        self.assertIn("December 2026", summary)
        draft2, ref2 = self.draft_and_ref(summary)
        pkg = self.finalize(draft2, ref2)
        self.assertEqual(pkg["invoice_number"], "INV-2026-0013")
        self.assertEqual(pkg["total"], "10596.99")
        self.assertEqual(pkg["email"]["to"], "ap@example.com")
        first = self.ok_json("invoice_get", {"id": "INV-2026-0012"})
        second = self.ok_json("invoice_get", {"id": "INV-2026-0013"})
        self.assertEqual(second["period"], "2026-12")
        self.assertEqual(second["line_items"], first["line_items"])
        listed = [r["invoice_number"] for r in self.ok_json("invoice_list")["invoices"]]
        self.assertEqual(sorted(listed), ["INV-2026-0012", "INV-2026-0013"])


if __name__ == "__main__":
    unittest.main()
