package com.neobank.statements;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.neobank.ledger.Ledger;
import java.util.List;
import org.junit.jupiter.api.Test;

class StatementsTest {
    @Test
    void positive() {
        assertEquals("$0.00", Statements.formatUsd(0));
        assertEquals("$0.05", Statements.formatUsd(5));
        assertEquals("$12,345.67", Statements.formatUsd(1_234_567));
    }

    @Test
    void negative() {
        // Support ticket: "my statement says I owe $-1.95 but the app says I'm 5 cents overdrawn"
        assertEquals("-$0.05", Statements.formatUsd(-5));
        assertEquals("-$1.00", Statements.formatUsd(-100));
        assertEquals("-$12,345.67", Statements.formatUsd(-1_234_567));
    }

    @Test
    void statementShowsNegativeBalance() {
        Ledger ledger = new Ledger();
        ledger.openAccount("a", 100);
        ledger.post("a", -150, "Reversal: ACME CORP", "r", true);
        List<String> lines = Statements.statementLines(ledger, "a");
        assertTrue(lines.get(lines.size() - 1).endsWith("-$0.50"), lines.get(lines.size() - 1));
    }
}
