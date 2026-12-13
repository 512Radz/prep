import unittest

from neobank.ledger import InsufficientFunds, Ledger, LedgerError


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger()
        self.ledger.open_account("a", 10_000)

    def test_hold_reduces_available_not_posted(self):
        self.ledger.place_hold("a", 3_000, "ref")
        self.assertEqual(self.ledger.posted_balance("a"), 10_000)
        self.assertEqual(self.ledger.available_balance("a"), 7_000)

    def test_hold_needs_available_funds(self):
        self.ledger.place_hold("a", 9_000, "r1")
        with self.assertRaises(InsufficientFunds):
            self.ledger.place_hold("a", 2_000, "r2")

    def test_capture_posts_splits(self):
        hold = self.ledger.place_hold("a", 5_075, "ref")
        self.ledger.capture_hold(hold.id, [(5_000, "Transfer"), (75, "Fee")])
        self.assertEqual(self.ledger.posted_balance("a"), 4_925)
        self.assertEqual(self.ledger.available_balance("a"), 4_925)
        self.assertEqual([e.amount_cents for e in self.ledger.entries("a")][-2:], [-5_000, -75])

    def test_release_restores_available(self):
        hold = self.ledger.place_hold("a", 5_000, "ref")
        self.ledger.release_hold(hold.id)
        self.assertEqual(self.ledger.available_balance("a"), 10_000)

    def test_hold_can_only_end_once(self):
        hold = self.ledger.place_hold("a", 5_000, "ref")
        self.ledger.release_hold(hold.id)
        with self.assertRaises(LedgerError):
            self.ledger.release_hold(hold.id)
        with self.assertRaises(LedgerError):
            self.ledger.capture_hold(hold.id, [(5_000, "x")])


if __name__ == "__main__":
    unittest.main()
