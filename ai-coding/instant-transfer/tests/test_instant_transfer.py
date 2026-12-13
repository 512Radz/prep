"""Acceptance tests for Instant Transfer. All of these should pass when you are done."""
import json
import unittest

from neobank.railpay_fake import Fault, sign_webhook
from tests.support import ALICE_TOKEN, WEBHOOK_SECRET, deliver_all, make_world


class Part1_HappyPathAndValidation(unittest.TestCase):
    def setUp(self):
        self.w = make_world()

    def test_fee_quote(self):
        q = self.w.service.quote_fee
        self.assertEqual(q(100), 25)          # minimum fee
        self.assertEqual(q(5_000), 75)        # 1.5%
        self.assertEqual(q(10_033), 150)      # 150.495 rounds to 150
        self.assertEqual(q(10_300), 155)      # 154.5 rounds half up to 155 (round() gives 154)
        self.assertEqual(q(250_000), 1_500)   # capped at $15

    def test_happy_path(self):
        t = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(t.status, self.w.Status.COMPLETED)
        self.assertEqual(t.fee_cents, 75)
        self.assertIsNotNone(t.provider_payout_id)
        self.assertEqual(self.w.ledger.posted_balance("acct_alice"), 1_000_000 - 5_075)
        self.assertEqual(self.w.ledger.available_balance("acct_alice"), 1_000_000 - 5_075)
        lines = [e.amount_cents for e in self.w.ledger.entries("acct_alice")]
        self.assertEqual(lines[-2:], [-5_000, -75])  # transfer and fee are separate statement lines

        posts = self.w.provider.payout_posts()
        self.assertEqual(len(posts), 1)
        sent = json.loads(posts[0].body)
        self.assertEqual(sent["amount"], 5_000)  # the fee stays with us, only the amount is pushed
        self.assertEqual(sent["destination"], ALICE_TOKEN)
        self.assertTrue({k.lower() for k in posts[0].headers} >= {"idempotency-key", "authorization"})
        self.assertIsNotNone(posts[0].timeout, "always set a timeout on outbound calls")
        self.assertEqual(self.w.service.get_transfer(t.id).status, self.w.Status.COMPLETED)

    def assertRejected(self, code, *args):
        with self.assertRaises(self.w.TransferError) as ctx:
            self.w.service.create_transfer(*args)
        self.assertEqual(ctx.exception.code, code)
        self.assertEqual(self.w.provider.payout_posts(), [])
        self.assertEqual(self.w.ledger.available_balance("acct_alice"), self.w.ledger.posted_balance("acct_alice"))

    def test_amount_limits(self):
        self.assertRejected("invalid_amount", "alice", "card_alice", 99, "r1")
        self.assertRejected("invalid_amount", "alice", "card_alice", 250_001, "r2")
        self.assertRejected("invalid_amount", "alice", "card_alice", 50.0, "r3")

    def test_card_checks(self):
        self.assertRejected("card_not_found", "alice", "card_missing", 5_000, "r1")
        self.assertRejected("card_not_found", "alice", "card_bob", 5_000, "r2")  # someone else's card
        self.assertRejected("card_not_eligible", "alice", "card_alice_old", 5_000, "r3")

    def test_insufficient_funds_counts_the_fee(self):
        w = make_world(balance_cents=5_000)
        self.w = w
        self.assertRejected("insufficient_funds", "alice", "card_alice", 5_000, "r1")  # needs 5,075
        self.assertEqual(w.service.create_transfer("alice", "card_alice", 4_900, "r2").status, w.Status.COMPLETED)

    def test_daily_limit(self):
        self.w.service.create_transfer("alice", "card_alice", 250_000, "r1")
        self.w.service.create_transfer("alice", "card_alice", 250_000, "r2")
        self.assertRejected_after_posts("limit_exceeded", 2, "alice", "card_alice", 100, "r3")
        self.w.clock.advance(24 * 3600 + 1)  # rolling 24h window
        self.assertEqual(self.w.service.create_transfer("alice", "card_alice", 100, "r4").status,
                         self.w.Status.COMPLETED)

    def assertRejected_after_posts(self, code, expected_posts, *args):
        with self.assertRaises(self.w.TransferError) as ctx:
            self.w.service.create_transfer(*args)
        self.assertEqual(ctx.exception.code, code)
        self.assertEqual(len(self.w.provider.payout_posts()), expected_posts)


class Part2_IdempotencyAndProviderFailures(unittest.TestCase):
    def setUp(self):
        self.w = make_world()

    def test_client_retry_is_idempotent(self):
        a = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        b = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(a.id, b.id)
        self.assertEqual(len(self.w.provider.payouts), 1)
        self.assertEqual(self.w.ledger.posted_balance("acct_alice"), 1_000_000 - 5_075)

    def test_reused_request_id_with_different_params(self):
        self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        with self.assertRaises(self.w.TransferError) as ctx:
            self.w.service.create_transfer("alice", "card_alice", 6_000, "req-1")
        self.assertEqual(ctx.exception.code, "idempotency_conflict")

    def test_request_ids_are_scoped_per_user(self):
        a = self.w.service.create_transfer("alice", "card_alice", 100, "req-1")
        self.w.ledger.post("acct_bob", 10_000, "top up", "t")
        b = self.w.service.create_transfer("bob", "card_bob", 100, "req-1")
        self.assertNotEqual(a.id, b.id)

    def test_decline_releases_hold_and_is_not_retried(self):
        self.w.provider.decline(ALICE_TOKEN, "do_not_honor")
        t = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(t.status, self.w.Status.FAILED)
        self.assertIn("do_not_honor", t.failure_reason)
        self.assertEqual(len(self.w.provider.payout_posts()), 1)
        self.assertEqual(self.w.ledger.available_balance("acct_alice"), 1_000_000)
        self.assertEqual(self.w.ledger.posted_balance("acct_alice"), 1_000_000)

    def test_retries_5xx_with_same_idempotency_key(self):
        self.w.provider.fail_next(Fault.SERVER_ERROR)
        t = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(t.status, self.w.Status.COMPLETED)
        posts = self.w.provider.payout_posts()
        self.assertEqual(len(posts), 2)
        keys = {next(v for k, v in p.headers.items() if k.lower() == "idempotency-key") for p in posts}
        self.assertEqual(len(keys), 1)
        self.assertEqual(len(self.w.clock.sleeps), 1, "back off before retrying")

    def test_honours_retry_after(self):
        self.w.provider.fail_next(Fault.RATE_LIMITED)
        t = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(t.status, self.w.Status.COMPLETED)
        self.assertGreaterEqual(self.w.clock.sleeps[0], self.w.provider.retry_after_seconds)

    def test_timeout_after_processing_does_not_double_pay(self):
        self.w.provider.fail_next(Fault.TIMEOUT_AFTER_PROCESSING)
        t = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(t.status, self.w.Status.COMPLETED)
        self.assertEqual(len(self.w.provider.payouts), 1)
        self.assertEqual(self.w.ledger.posted_balance("acct_alice"), 1_000_000 - 5_075)

    def test_gives_up_after_three_attempts(self):
        self.w.provider.fail_next(Fault.SERVER_ERROR, Fault.SERVER_ERROR, Fault.SERVER_ERROR, Fault.SERVER_ERROR)
        t = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(len(self.w.provider.payout_posts()), 3)
        self.assertEqual(t.status, self.w.Status.FAILED)  # 5xx guarantees nothing was processed
        self.assertEqual(self.w.ledger.available_balance("acct_alice"), 1_000_000)


class Part3_Webhooks(unittest.TestCase):
    def setUp(self):
        self.w = make_world(settlement="async")

    def test_pending_then_succeeded(self):
        t = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(t.status, self.w.Status.PROCESSING)
        self.assertEqual(self.w.ledger.available_balance("acct_alice"), 1_000_000 - 5_075)  # held
        self.assertEqual(self.w.ledger.posted_balance("acct_alice"), 1_000_000)             # not posted yet
        self.w.provider.complete(t.provider_payout_id, succeeded=True)
        self.assertEqual(deliver_all(self.w), [200])
        self.assertEqual(self.w.service.get_transfer(t.id).status, self.w.Status.COMPLETED)
        self.assertEqual(self.w.ledger.posted_balance("acct_alice"), 1_000_000 - 5_075)

    def test_pending_then_failed(self):
        t = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.w.provider.complete(t.provider_payout_id, succeeded=False, failure_code="account_closed")
        self.assertEqual(deliver_all(self.w), [200])
        got = self.w.service.get_transfer(t.id)
        self.assertEqual(got.status, self.w.Status.FAILED)
        self.assertIn("account_closed", got.failure_reason)
        self.assertEqual(self.w.ledger.available_balance("acct_alice"), 1_000_000)

    def test_rejects_bad_signature(self):
        t = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.w.provider.complete(t.provider_payout_id, succeeded=True)
        [hook] = self.w.provider.drain_webhooks()
        tampered = hook.body.replace(b'"succeeded"', b'"failed"')
        self.assertEqual(self.w.service.handle_webhook(hook.headers, tampered), 400)
        forged = {"RailPay-Signature": sign_webhook("whsec_wrong", hook.body, int(self.w.clock.now()))}
        self.assertEqual(self.w.service.handle_webhook(forged, hook.body), 400)
        self.assertEqual(self.w.service.handle_webhook({}, hook.body), 400)
        self.assertEqual(self.w.service.get_transfer(t.id).status, self.w.Status.PROCESSING)

    def test_duplicate_delivery_is_harmless(self):
        t = self.w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.w.provider.complete(t.provider_payout_id, succeeded=True)
        [hook] = self.w.provider.drain_webhooks()
        self.assertEqual(self.w.service.handle_webhook(hook.headers, hook.body), 200)
        self.assertEqual(self.w.service.handle_webhook(hook.headers, hook.body), 200)
        self.assertEqual(self.w.ledger.posted_balance("acct_alice"), 1_000_000 - 5_075)

    def test_webhook_for_already_completed_transfer(self):
        w = make_world(settlement="immediate")  # create returns succeeded AND a webhook follows
        t = w.service.create_transfer("alice", "card_alice", 5_000, "req-1")
        self.assertEqual(t.status, w.Status.COMPLETED)
        self.assertEqual(deliver_all(w), [200])
        self.assertEqual(w.ledger.posted_balance("acct_alice"), 1_000_000 - 5_075)


if __name__ == "__main__":
    unittest.main()
