"""Interviewer-only tests: the edge cases a strong submission handles without being told.

Run against the candidate's code:   python3 -m unittest discover -s solution -t .
Run against the reference solution: TRANSFERS_IMPL=solution.transfers python3 -m unittest discover -s solution -t .
"""
import json
import logging
import threading
import unittest

from neobank.railpay_fake import Fault, HttpResponse, sign_webhook
from tests.support import ALICE_TOKEN, WEBHOOK_SECRET, deliver_all, make_world


class HiddenFailureModes(unittest.TestCase):
    def test_all_attempts_time_out_keeps_the_hold(self):
        # The payout WAS created but every response was lost. Releasing the hold here lets the
        # member spend money that already left: the #1 bug in this exercise.
        w = make_world()
        w.provider.fail_next(*[Fault.TIMEOUT_AFTER_PROCESSING] * 3)
        t = w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(t.status, w.Status.PROCESSING)
        self.assertEqual(w.ledger.available_balance("acct_alice"), 1_000_000 - 5_075)
        self.assertEqual(len(w.provider.payouts), 1)
        # The webhook arrives; we never learned the payout id, so it must be matched by reference.
        self.assertEqual(deliver_all(w), [200])
        self.assertEqual(w.service.get_transfer(t.id).status, w.Status.COMPLETED)
        self.assertEqual(w.ledger.posted_balance("acct_alice"), 1_000_000 - 5_075)

    def test_timeouts_before_processing_then_reconcile(self):
        w = make_world()
        w.provider.fail_next(*[Fault.TIMEOUT_BEFORE_PROCESSING] * 3)
        t = w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(t.status, w.Status.PROCESSING)
        self.assertEqual(w.provider.payouts, {})
        try:
            w.service.reconcile_processing()
        except NotImplementedError:
            self.skipTest("stretch goal not attempted")
        self.assertEqual(w.service.get_transfer(t.id).status, w.Status.COMPLETED)
        self.assertEqual(len(w.provider.payouts), 1)

    def test_reconcile_finds_created_payout(self):
        w = make_world()
        w.provider.fail_next(*[Fault.TIMEOUT_AFTER_PROCESSING] * 3)
        t = w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        w.provider.drain_webhooks()  # the webhook got lost
        try:
            w.service.reconcile_processing()
        except NotImplementedError:
            self.skipTest("stretch goal not attempted")
        self.assertEqual(w.service.get_transfer(t.id).status, w.Status.COMPLETED)
        self.assertEqual(len(w.provider.payouts), 1)

    def test_400_is_not_retried(self):
        w = make_world()
        w.cards.add(type(w.cards.get("card_alice"))("card_x", "alice", "0000", "visa", ALICE_TOKEN, True))
        original = w.provider.request

        def broken(method, path, headers=None, body=None, timeout=None):
            if method == "POST":
                w.provider.calls.append(None)
                return HttpResponse(400, b'{"error":{"type":"invalid_request_error"}}')
            return original(method, path, headers, body, timeout)

        w.provider.request = broken
        t = w.service.create_transfer("alice", "card_x", 5_000, "req-1")
        self.assertEqual(len(w.provider.calls), 1)
        self.assertEqual(t.status, w.Status.FAILED)
        self.assertEqual(w.ledger.available_balance("acct_alice"), 1_000_000)

    def test_mixed_timeout_then_5xx_is_ambiguous(self):
        w = make_world()
        w.provider.fail_next(Fault.TIMEOUT_AFTER_PROCESSING, Fault.SERVER_ERROR, Fault.SERVER_ERROR)
        t = w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(len(w.provider.payouts), 1)
        self.assertNotEqual(t.status, w.Status.FAILED, "a timeout earlier in the loop means the payout may exist")

    def test_backoff_grows(self):
        w = make_world()
        w.provider.fail_next(Fault.SERVER_ERROR, Fault.SERVER_ERROR)
        w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(len(w.clock.sleeps), 2)
        self.assertGreater(w.clock.sleeps[1], w.clock.sleeps[0])

    def test_failed_transfers_do_not_count_toward_daily_limit(self):
        w = make_world()
        w.provider.decline(ALICE_TOKEN)
        w.service.create_transfer("alice", "card_alice", 250_000, "r1")
        w.service.create_transfer("alice", "card_alice", 250_000, "r2")
        w.provider.declined_destinations.clear()
        self.assertEqual(w.service.create_transfer("alice", "card_alice", 250_000, "r3").status, w.Status.COMPLETED)


class HiddenWebhooks(unittest.TestCase):
    def setUp(self):
        self.w = make_world(settlement="async")
        self.t = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")

    def test_stale_timestamp_rejected(self):
        self.w.provider.complete(self.t.provider_payout_id)
        [hook] = self.w.provider.drain_webhooks()
        self.w.clock.advance(301)
        self.assertEqual(self.w.service.handle_webhook(hook.headers, hook.body), 400)
        fresh = {"RailPay-Signature": sign_webhook(WEBHOOK_SECRET, hook.body, int(self.w.clock.now()))}
        self.assertEqual(self.w.service.handle_webhook(fresh, hook.body), 200)

    def test_header_name_is_case_insensitive(self):
        self.w.provider.complete(self.t.provider_payout_id)
        [hook] = self.w.provider.drain_webhooks()
        lower = {k.lower(): v for k, v in hook.headers.items()}
        self.assertEqual(self.w.service.handle_webhook(lower, hook.body), 200)

    def test_unknown_reference_is_acknowledged(self):
        event = {"id": "evt_x", "type": "payout.succeeded", "created": 0,
                 "data": {"object": {"id": "po_x", "amount": 1, "reference": "nope", "status": "succeeded"}}}
        body = json.dumps(event).encode()
        headers = {"RailPay-Signature": sign_webhook(WEBHOOK_SECRET, body, int(self.w.clock.now()))}
        self.assertEqual(self.w.service.handle_webhook(headers, body), 200)  # 4xx/5xx = retries for 3 days

    def test_late_failed_event_after_success_is_ignored(self):
        self.w.provider.complete(self.t.provider_payout_id, succeeded=True)
        self.w.provider.complete(self.t.provider_payout_id, succeeded=False)
        hooks = self.w.provider.drain_webhooks()
        for h in hooks:
            self.assertEqual(self.w.service.handle_webhook(h.headers, h.body), 200)
        self.assertEqual(self.w.service.get_transfer(self.t.id).status, self.w.Status.COMPLETED)
        self.assertEqual(self.w.ledger.posted_balance("acct_alice"), 1_000_000 - 5_075)

    def test_malformed_signed_body(self):
        body = b"not json"
        headers = {"RailPay-Signature": sign_webhook(WEBHOOK_SECRET, body, int(self.w.clock.now()))}
        self.assertIn(self.w.service.handle_webhook(headers, body), (400, 422))


class HiddenSecurityAndConcurrency(unittest.TestCase):
    def test_card_token_never_logged_or_exposed(self):
        w = make_world()
        w.provider.decline(ALICE_TOKEN)
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("probe").debug("start")
            t = w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertFalse(any(ALICE_TOKEN in line for line in logs.output))
        self.assertNotIn(ALICE_TOKEN, repr(t))

    def test_concurrent_duplicate_requests_pay_once(self):
        w = make_world()
        results, errors = [], []

        def go():
            try:
                results.append(w.service.create_transfer("alice", "card_alice", 5_000, "req-1").id)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=go) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(len(w.provider.payouts), 1)
        self.assertEqual(w.ledger.available_balance("acct_alice"), 1_000_000 - 5_075)

    def test_concurrent_transfers_cannot_overdraw(self):
        w = make_world(balance_cents=10_000)
        done = []
        threads = [threading.Thread(target=lambda i=i: done.append(
            _try(w, "alice", "card_alice", 4_000, f"req-{i}"))) for i in range(5)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertGreaterEqual(w.ledger.posted_balance("acct_alice"), 0)
        self.assertEqual(sum(1 for d in done if d == "ok"), 2)


def _try(w, *args):
    try:
        w.service.create_transfer(*args)
        return "ok"
    except w.TransferError as e:
        return e.code


if __name__ == "__main__":
    unittest.main()
