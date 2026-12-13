import unittest

from neobank.ledger import Ledger
from neobank.p2p import P2PService


class P2PTest(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger()
        self.ledger.open_account("acct_alice", 10_000)
        self.ledger.open_account("acct_bob", 10_000)
        self.p2p = P2PService(self.ledger, {"alice": "acct_alice", "bob": "acct_bob"})

    def test_send(self):
        self.p2p.send("alice", "bob", 2_500, "pizza")
        self.assertEqual(self.ledger.posted_balance("acct_alice"), 7_500)
        self.assertEqual(self.ledger.posted_balance("acct_bob"), 12_500)

    def test_rejects_non_positive_amounts(self):
        # Warm-up bug report: "a member pulled money out of a friend's account with Pay Anyone"
        for amount in (0, -500):
            with self.subTest(amount=amount):
                with self.assertRaises(ValueError):
                    self.p2p.send("alice", "bob", amount)
        self.assertEqual(self.ledger.posted_balance("acct_alice"), 10_000)
        self.assertEqual(self.ledger.posted_balance("acct_bob"), 10_000)


if __name__ == "__main__":
    unittest.main()
