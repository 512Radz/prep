package com.neobank.statements;

import com.neobank.ledger.Entry;
import com.neobank.ledger.Ledger;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/** Formatting for the monthly statement PDF and the activity feed in the app. */
public final class Statements {
    private Statements() {
    }

    /** 1234567 -> "$12,345.67", -5 -> "-$0.05". */
    public static String formatUsd(long cents) {
        String sign = cents < 0 ? "-" : "";
        long abs = Math.abs(cents); // fine for any real balance; Long.MIN_VALUE is not one
        return String.format(Locale.US, "%s$%,d.%02d", sign, abs / 100, abs % 100);
    }

    public static List<String> statementLines(Ledger ledger, String accountId) {
        List<String> lines = new ArrayList<>();
        for (Entry e : ledger.entries(accountId)) {
            lines.add(String.format("%-40s%16s", e.description(), formatUsd(e.amountCents())));
        }
        lines.add(String.format("%-40s%16s", "Balance", formatUsd(ledger.balance(accountId))));
        return lines;
    }
}
