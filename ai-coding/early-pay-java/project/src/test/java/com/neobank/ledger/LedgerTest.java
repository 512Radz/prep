package com.neobank.ledger;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

class LedgerTest {
    private Ledger ledger;

    @BeforeEach
    void setUp() {
        ledger = new Ledger();
        ledger.openAccount("a", 10_000);
    }

    @Test
    void creditAndDebit() {
        ledger.post("a", 2_500, "Paycheck", "p1");
        ledger.post("a", -1_000, "Coffee", "c1");
        assertEquals(11_500, ledger.balance("a"));
    }

    @Test
    void debitNeedsFunds() {
        assertThrows(InsufficientFundsException.class, () -> ledger.post("a", -10_001, "Too much", "x"));
        assertEquals(10_000, ledger.balance("a"));
    }

    @Test
    void systemDebitCanGoNegative() {
        ledger.post("a", -12_000, "Reversal", "r1", true);
        assertEquals(-2_000, ledger.balance("a"));
    }

    @Test
    void rejectsZero() {
        assertThrows(LedgerException.class, () -> ledger.post("a", 0, "zero", "x"));
    }

    @Test
    void findByReference() {
        ledger.post("a", 100, "one", "ref-1");
        ledger.post("a", 200, "two", "ref-2");
        assertEquals(1, ledger.find("ref-2").size());
        assertEquals(200, ledger.find("ref-2").get(0).amountCents());
    }
}
