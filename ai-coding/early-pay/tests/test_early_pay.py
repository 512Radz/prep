"""Acceptance tests for Early Pay. All of these should pass when you are done."""
import json
import unittest
from urllib.parse import parse_qs, urlsplit

from neobank.cobalt_fake import Fault
from tests.support import (JANE_ACCT, JANE_START, NOBODY_ACCT, PAT_ACCT, SAM_ACCT, make_world,
                           pay_jane)


class Part1Decisions(unittest.TestCase):
    def setUp(self):
        self.w = make_world()

    def test_payroll_deposit_is_credited_early(self):
        eid = pay_jane(self.w, "1500.00", company_name="ACME CORP")
        self.w.service.sync()
        d = self.w.service.get_deposit(eid)
        self.assertEqual(d.status, self.w.Status.EARLY)
        self.assertEqual(d.member_id, "jane")
        self.assertEqual(d.amount_cents, 150_000)
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START + 150_000)
        self.assertIn("ACME CORP", self.w.ledger.entries("acct_jane")[-1].description)
        self.assertEqual(len(self.w.notifier.of_kind("early_pay")), 1)

    def test_amount_is_parsed_exactly(self):
        eid = pay_jane(self.w, "1234.56")
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).amount_cents, 123_456)
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START + 123_456)

    def test_name_formats_that_match(self):
        for name in ("JANE DOE", "Jane A. Doe", "JANE M DOE"):
            w = make_world()
            eid = pay_jane(w, receiver_name=name)
            w.service.sync()
            self.assertEqual(w.service.get_deposit(eid).status, w.Status.EARLY, name)

    def test_name_mismatch_is_held(self):
        eid = pay_jane(self.w, receiver_name="JOHN SMITH")
        self.w.service.sync()
        d = self.w.service.get_deposit(eid)
        self.assertEqual((d.status, d.hold_reason), (self.w.Status.HELD, "name_mismatch"))
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START)
        self.assertEqual(self.w.notifier.sent, [])

    def test_non_payroll_is_held(self):
        venmo = pay_jane(self.w, description="VENMO")
        ccd = pay_jane(self.w, sec_code="CCD")
        self.w.service.sync()
        for eid in (venmo, ccd):
            d = self.w.service.get_deposit(eid)
            self.assertEqual((d.status, d.hold_reason), (self.w.Status.HELD, "not_payroll"))
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START)

    def test_payroll_descriptions_are_case_and_space_insensitive(self):
        eid = pay_jane(self.w, description=" dir dep ")
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.EARLY)

    def test_opted_out_member_is_held(self):
        eid = self.w.bank.add_entry(account_number=SAM_ACCT, receiver_name="SAMUEL OKAFOR")
        self.w.service.sync()
        d = self.w.service.get_deposit(eid)
        self.assertEqual((d.status, d.hold_reason), (self.w.Status.HELD, "opted_out"))

    def test_early_pay_limit(self):
        a = pay_jane(self.w, "3000.00")
        b = pay_jane(self.w, "2000.00")  # exactly $5,000 outstanding: allowed
        c = pay_jane(self.w, "0.01")  # one cent over
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(a).status, self.w.Status.EARLY)
        self.assertEqual(self.w.service.get_deposit(b).status, self.w.Status.EARLY)
        d = self.w.service.get_deposit(c)
        self.assertEqual((d.status, d.hold_reason), (self.w.Status.HELD, "over_limit"))
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START + 500_000)

    def test_unknown_account_is_returned_r03(self):
        eid = self.w.bank.add_entry(account_number=NOBODY_ACCT, receiver_name="NO ONE")
        self.w.service.sync()
        d = self.w.service.get_deposit(eid)
        self.assertEqual((d.status, d.return_code, d.member_id), (self.w.Status.RETURNED, "R03", None))
        self.assertEqual(self.w.bank.returns[eid]["reason_code"], "R03")

    def test_closed_account_is_returned_r02(self):
        eid = self.w.bank.add_entry(account_number=PAT_ACCT, receiver_name="PAT LEE")
        self.w.service.sync()
        d = self.w.service.get_deposit(eid)
        self.assertEqual((d.status, d.return_code), (self.w.Status.RETURNED, "R02"))
        self.assertEqual(self.w.bank.returns[eid]["reason_code"], "R02")
        self.assertEqual(self.w.ledger.balance("acct_pat"), 0)

    def test_unknown_deposit_raises_key_error(self):
        with self.assertRaises(KeyError):
            self.w.service.get_deposit("ach_nope")

    def test_deposits_for_member(self):
        a = pay_jane(self.w)
        self.w.bank.add_entry(account_number=SAM_ACCT, receiver_name="SAMUEL OKAFOR")
        b = pay_jane(self.w, description="VENMO")
        self.w.service.sync()
        self.assertEqual([d.entry_id for d in self.w.service.deposits_for("jane")], [a, b])


class Part2FeedAndSettlement(unittest.TestCase):
    def setUp(self):
        self.w = make_world()

    def test_reads_every_page(self):
        ids = [pay_jane(self.w, "100.00") for _ in range(7)]  # the bank serves 3 events per page
        self.w.service.sync()
        self.assertEqual({self.w.service.get_deposit(i).status for i in ids}, {self.w.Status.EARLY})
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START + 70_000)

    def test_next_sync_continues_from_cursor(self):
        pay_jane(self.w, "100.00")
        self.w.service.sync()
        gets_before = len(self.w.bank.feed_gets())
        eid = pay_jane(self.w, "200.00")
        self.w.service.sync()
        new_gets = self.w.bank.feed_gets()[gets_before:]
        self.assertIn("cursor", parse_qs(urlsplit(new_gets[0].path).query))
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.EARLY)
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START + 30_000)

    def test_sync_with_nothing_new_changes_nothing(self):
        pay_jane(self.w)
        self.w.service.sync()
        self.w.service.sync()
        self.w.service.sync()
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START + 150_000)

    def test_duplicate_event_credits_once(self):
        eid = pay_jane(self.w)
        self.w.bank.redeliver(self.w.bank.last_event_id(eid))
        self.w.service.sync()
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START + 150_000)
        self.assertEqual(len(self.w.notifier.of_kind("early_pay")), 1)

    def test_settling_an_early_deposit_moves_no_money(self):
        eid = pay_jane(self.w)
        self.w.service.sync()
        self.w.bank.settle(eid)
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.SETTLED)
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START + 150_000)
        self.assertEqual(len(self.w.ledger.entries("acct_jane")), 2)

    def test_settling_a_held_deposit_credits_it(self):
        eid = pay_jane(self.w, receiver_name="JOHN SMITH")
        self.w.service.sync()
        self.w.bank.settle(eid)
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.SETTLED)
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START + 150_000)
        self.assertEqual(len(self.w.notifier.of_kind("deposit_received")), 1)

    def test_settled_event_for_an_entry_we_never_saw(self):
        eid = pay_jane(self.w, emit_created=False)
        self.w.bank.settle(eid)
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.SETTLED)
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START + 150_000)

    def test_retries_feed_on_503_and_429(self):
        eid = pay_jane(self.w)
        self.w.bank.fail_next(Fault.SERVER_ERROR, Fault.RATE_LIMITED)
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.EARLY)
        self.assertGreaterEqual(max(self.w.clock.sleeps), 2, "honour Retry-After")

    def test_retries_feed_on_timeout_and_always_sets_a_timeout(self):
        eid = pay_jane(self.w)
        self.w.bank.fail_next(Fault.TIMEOUT, Fault.TIMEOUT)
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.EARLY)
        self.assertTrue(all(c.timeout for c in self.w.bank.calls))

    def test_gives_up_after_three_attempts_then_recovers(self):
        eid = pay_jane(self.w)
        self.w.bank.fail_next(Fault.SERVER_ERROR, Fault.SERVER_ERROR, Fault.SERVER_ERROR)
        with self.assertRaises(self.w.SyncError):
            self.w.service.sync()
        self.assertEqual(len(self.w.bank.feed_gets()), 3)
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.EARLY)

    def test_return_sends_idempotency_key_and_reason(self):
        self.w.bank.add_entry(account_number=NOBODY_ACCT, receiver_name="NO ONE")
        self.w.service.sync()
        [post] = self.w.bank.return_posts()
        self.assertTrue({k.lower() for k in post.headers} >= {"idempotency-key", "authorization"})
        self.assertEqual(json.loads(post.body), {"reason_code": "R03"})

    def test_return_retried_on_503(self):
        eid = self.w.bank.add_entry(account_number=NOBODY_ACCT, receiver_name="NO ONE")
        self.w.bank.fail_next(Fault.SERVER_ERROR, method="POST")
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.RETURNED)
        self.assertEqual(len(self.w.bank.returns), 1)


class Part3Reversals(unittest.TestCase):
    def setUp(self):
        self.w = make_world()

    def test_reversal_of_early_credit_takes_it_back(self):
        eid = pay_jane(self.w)
        self.w.service.sync()
        self.w.bank.reverse(eid)
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.REVERSED)
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START)
        self.assertEqual(len(self.w.notifier.of_kind("deposit_reversed")), 1)

    def test_reversal_can_take_the_balance_negative(self):
        eid = pay_jane(self.w)
        self.w.service.sync()
        self.w.ledger.post("acct_jane", -155_000, "Rent", "rent-dec")  # Jane spent her paycheck
        self.w.bank.reverse(eid)
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.REVERSED)
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START + 150_000 - 155_000 - 150_000)

    def test_reversal_of_held_deposit_moves_no_money(self):
        eid = pay_jane(self.w, receiver_name="JOHN SMITH")
        self.w.service.sync()
        self.w.bank.reverse(eid)
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.REVERSED)
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START)
        self.assertEqual(len(self.w.ledger.entries("acct_jane")), 1)

    def test_duplicate_reversal_takes_money_back_once(self):
        eid = pay_jane(self.w)
        self.w.bank.reverse(eid)
        self.w.bank.redeliver(self.w.bank.last_event_id(eid))
        self.w.service.sync()
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START)

    def test_reversal_after_settlement(self):
        eid = pay_jane(self.w)
        self.w.bank.settle(eid)
        self.w.service.sync()
        self.w.bank.reverse(eid)
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(eid).status, self.w.Status.REVERSED)
        self.assertEqual(self.w.ledger.balance("acct_jane"), JANE_START)

    def test_reversed_deposit_frees_early_pay_limit(self):
        a = pay_jane(self.w, "5000.00")
        self.w.service.sync()
        self.w.bank.reverse(a)
        b = pay_jane(self.w, "4000.00")
        self.w.service.sync()
        self.assertEqual(self.w.service.get_deposit(b).status, self.w.Status.EARLY)


if __name__ == "__main__":
    unittest.main()
