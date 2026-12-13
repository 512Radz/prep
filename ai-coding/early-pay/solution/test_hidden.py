"""Interviewer-only tests: the edge cases a strong submission handles without being told.

Run against the candidate's code:   python3 -m unittest discover -s solution -t .
Run against the reference solution: EARLY_PAY_IMPL=solution.early_pay python3 -m unittest discover -s solution -t .
"""
import logging
import threading
import unittest

from neobank.cobalt_fake import Fault
from neobank.members import Member
from tests.support import JANE_ACCT, JANE_START, NOBODY_ACCT, make_world, pay_jane


class HiddenMoney(unittest.TestCase):
    def test_amounts_that_break_floats(self):
        # float("4.35") * 100 == 434.99999999999994 -> int() gives 434
        for text, cents in (("4.35", 435), ("0.29", 29), ("1150.10", 115_010), ("0.07", 7)):
            w = make_world()
            eid = pay_jane(w, text)
            w.service.sync()
            self.assertEqual(w.service.get_deposit(eid).amount_cents, cents, text)
            self.assertEqual(w.ledger.balance("acct_jane"), JANE_START + cents, text)

    def test_settled_deposits_stop_counting_toward_the_limit(self):
        w = make_world()
        a = pay_jane(w, "3000.00")
        w.service.sync()
        w.bank.settle(a)
        b = pay_jane(w, "3000.00")
        w.service.sync()
        self.assertEqual(w.service.get_deposit(b).status, w.Status.EARLY)

    def test_held_deposits_do_not_count_toward_the_limit(self):
        w = make_world()
        pay_jane(w, "4000.00", description="VENMO")
        b = pay_jane(w, "4000.00")
        w.service.sync()
        self.assertEqual(w.service.get_deposit(b).status, w.Status.EARLY)


class HiddenNames(unittest.TestCase):
    def test_last_comma_first(self):
        for name in ("DOE, JANE", "DOE JANE", "doe,jane a"):
            w = make_world()
            eid = pay_jane(w, receiver_name=name)
            w.service.sync()
            self.assertEqual(w.service.get_deposit(eid).status, w.Status.EARLY, name)

    def test_whole_words_only(self):
        # Substring matching ("AL" in "ALLISON") would pay a stranger's paycheck out early.
        w = make_world()
        w.ledger.open_account("acct_al", 0)
        w.members.add(Member("al", "Al Li", "acct_al", "000777000777"))
        eid = w.bank.add_entry(account_number="000777000777", receiver_name="ALLISON LIM")
        w.service.sync()
        d = w.service.get_deposit(eid)
        self.assertEqual((d.status, d.hold_reason), (w.Status.HELD, "name_mismatch"))


class HiddenFeed(unittest.TestCase):
    def test_crash_mid_page_loses_nothing_and_pays_once(self):
        # If the cursor (or the deposit row) is saved before the money moves, a crash loses a paycheck.
        w = make_world()
        ids = [pay_jane(w, "100.00") for _ in range(3)]
        real_post, calls = w.ledger.post, []

        def flaky_post(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("database connection lost")
            return real_post(*args, **kwargs)

        w.ledger.post = flaky_post
        try:
            w.service.sync()
        except Exception:  # noqa: BLE001  either propagating or wrapping is fine
            pass
        w.ledger.post = real_post
        w.service.sync()
        self.assertEqual(w.ledger.balance("acct_jane"), JANE_START + 30_000)
        self.assertEqual({w.service.get_deposit(i).status for i in ids}, {w.Status.EARLY})

    def test_replayed_created_after_settlement_is_ignored(self):
        w = make_world()
        eid = pay_jane(w)
        created = w.bank.last_event_id(eid)
        w.bank.settle(eid)
        w.service.sync()
        w.bank.redeliver(created)
        w.service.sync()
        self.assertEqual(w.service.get_deposit(eid).status, w.Status.SETTLED)
        self.assertEqual(w.ledger.balance("acct_jane"), JANE_START + 150_000)
        self.assertEqual(len(w.notifier.sent), 1)

    def test_replayed_created_after_reversal_does_not_pay_again(self):
        w = make_world()
        eid = pay_jane(w)
        created = w.bank.last_event_id(eid)
        w.bank.reverse(eid)
        w.service.sync()
        w.bank.redeliver(created)
        w.service.sync()
        self.assertEqual(w.service.get_deposit(eid).status, w.Status.REVERSED)
        self.assertEqual(w.ledger.balance("acct_jane"), JANE_START)

    def test_reversal_for_an_entry_never_seen(self):
        w = make_world()
        eid = pay_jane(w, emit_created=False)
        w.bank.reverse(eid)
        w.service.sync()
        self.assertEqual(w.service.get_deposit(eid).status, w.Status.REVERSED)
        self.assertEqual(w.ledger.balance("acct_jane"), JANE_START)

    def test_backoff_grows(self):
        w = make_world()
        pay_jane(w)
        w.bank.fail_next(Fault.SERVER_ERROR, Fault.SERVER_ERROR)
        w.service.sync()
        self.assertEqual(len(w.clock.sleeps), 2)
        self.assertGreater(w.clock.sleeps[1], w.clock.sleeps[0])

    def test_401_is_not_retried(self):
        w = make_world(api_key="sk_wrong")
        pay_jane(w)
        with self.assertRaises(Exception):  # noqa: B017  SyncError, or anything loud
            w.service.sync()
        self.assertEqual(len(w.bank.feed_gets()), 1)
        self.assertEqual(w.ledger.balance("acct_jane"), JANE_START)


class HiddenReturns(unittest.TestCase):
    def test_return_lost_before_reaching_the_bank_is_retried_next_sync(self):
        # Marking it RETURNED (or moving the cursor) before the bank confirmed = a Nacha violation.
        w = make_world()
        eid = w.bank.add_entry(account_number=NOBODY_ACCT, receiver_name="NO ONE")
        w.bank.fail_next(Fault.TIMEOUT, Fault.TIMEOUT, Fault.TIMEOUT, method="POST")
        try:
            w.service.sync()
        except Exception:  # noqa: BLE001
            pass
        self.assertEqual(w.bank.returns, {})
        w.service.sync()
        self.assertEqual(w.service.get_deposit(eid).status, w.Status.RETURNED)
        self.assertEqual(len(w.bank.returns), 1)

    def test_return_that_went_through_but_timed_out(self):
        w = make_world()
        eid = w.bank.add_entry(account_number=NOBODY_ACCT, receiver_name="NO ONE")
        w.bank.fail_next(*[Fault.TIMEOUT_AFTER_PROCESSING] * 3, method="POST")
        try:
            w.service.sync()
        except Exception:  # noqa: BLE001
            pass
        w.service.sync()
        self.assertEqual(w.service.get_deposit(eid).status, w.Status.RETURNED)
        self.assertEqual(len(w.bank.returns), 1)

    def test_return_key_is_stable_across_retries(self):
        w = make_world()
        w.bank.add_entry(account_number=NOBODY_ACCT, receiver_name="NO ONE")
        w.bank.fail_next(Fault.TIMEOUT_AFTER_PROCESSING, method="POST")
        w.service.sync()
        keys = {next(v for k, v in c.headers.items() if k.lower() == "idempotency-key")
                for c in w.bank.return_posts()}
        self.assertEqual(len(keys), 1)


class HiddenSecurityAndConcurrency(unittest.TestCase):
    def test_full_account_number_never_logged(self):
        w = make_world()
        pay_jane(w, receiver_name="JOHN SMITH")
        w.bank.add_entry(account_number=NOBODY_ACCT, receiver_name="NO ONE")
        w.bank.fail_next(Fault.SERVER_ERROR)
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("probe").debug("start")
            w.service.sync()
        for acct in (JANE_ACCT, NOBODY_ACCT):
            self.assertFalse(any(acct in line for line in logs.output), acct)

    def test_concurrent_syncs_pay_once(self):
        w = make_world()
        for _ in range(5):
            pay_jane(w, "100.00")
        errors = []

        def go():
            try:
                w.service.sync()
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=go) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(w.ledger.balance("acct_jane"), JANE_START + 50_000)
        self.assertEqual(len(w.notifier.of_kind("early_pay")), 5)


if __name__ == "__main__":
    unittest.main()
