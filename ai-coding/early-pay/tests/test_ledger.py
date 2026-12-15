import unittest

from neobank.ledger import InsufficientFunds, Ledger, LedgerError


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger()
        self.ledger.open_account("a", 10_000)

    def test_credit_and_debit(self):
        self.ledger.post("a", 2_500, "Paycheck", "p1")
        self.ledger.post("a", -1_000, "Coffee", "c1")
        self.assertEqual(self.ledger.balance("a"), 11_500)

    def test_debit_needs_funds(self):
        with self.assertRaises(InsufficientFunds):
            self.ledger.post("a", -10_001, "Too much", "x")
        self.assertEqual(self.ledger.balance("a"), 10_000)

    def test_system_debit_can_go_negative(self):
        self.ledger.post("a", -12_000, "Reversal", "r1", allow_negative=True)
        self.assertEqual(self.ledger.balance("a"), -2_000)

    def test_rejects_zero_and_floats(self):
        for bad in (0, 10.5, True):
            with self.assertRaises(LedgerError):
                self.ledger.post("a", bad, "bad", "x")

    def test_find_by_reference(self):
        self.ledger.post("a", 100, "one", "ref-1")
        self.ledger.post("a", 200, "two", "ref-2")
        self.assertEqual([e.amount_cents for e in self.ledger.find("ref-2")], [200])


if __name__ == "__main__":
    unittest.main()
