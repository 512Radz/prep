package com.neobank.ledger;

/** One statement line. amountCents is negative for a debit, positive for a credit. */
public record Entry(String id, String accountId, long amountCents, String description, String reference) {
}
