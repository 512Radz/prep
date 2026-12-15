import unittest

from neobank.ledger import Ledger
from neobank.statements import format_usd, statement_lines


class FormatUsdTest(unittest.TestCase):
    def test_positive(self):
        self.assertEqual(format_usd(0), "$0.00")
        self.assertEqual(format_usd(5), "$0.05")
        self.assertEqual(format_usd(1_234_567), "$12,345.67")

    def test_negative(self):
        # Support ticket: "my statement says I owe $-1.95 but the app says I'm 5 cents overdrawn"
        self.assertEqual(format_usd(-5), "-$0.05")
        self.assertEqual(format_usd(-100), "-$1.00")
        self.assertEqual(format_usd(-1_234_567), "-$12,345.67")

    def test_statement_shows_negative_balance(self):
        ledger = Ledger()
        ledger.open_account("a", 100)
        ledger.post("a", -150, "Reversal: ACME CORP", "r", allow_negative=True)
        self.assertTrue(statement_lines(ledger, "a")[-1].endswith("-$0.50"))


if __name__ == "__main__":
    unittest.main()
