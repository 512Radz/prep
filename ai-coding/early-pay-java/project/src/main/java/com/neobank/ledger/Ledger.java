package com.neobank.ledger;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;

/**
 * A minimal account ledger. All money is integer cents (long).
 *
 * <p>balance = sum of posted entries. Entries are never edited or deleted: a mistake or a reversal
 * is corrected by posting a new entry.
 *
 * <p>Debits normally can't take a balance below zero. System-initiated debits that the member can't
 * refuse (for example taking back a deposit the payer reversed) pass allowNegative = true: the
 * balance goes negative and the Collections team recovers it.
 */
public class Ledger {
    private final Map<String, Long> balances = new HashMap<>();
    private final List<Entry> entries = new ArrayList<>();
    private final AtomicLong ids = new AtomicLong();

    public synchronized void openAccount(String accountId, long openingBalanceCents) {
        if (balances.containsKey(accountId)) {
            throw new LedgerException("account " + accountId + " already exists");
        }
        balances.put(accountId, 0L);
        if (openingBalanceCents != 0) {
            append(accountId, openingBalanceCents, "Opening balance", "opening");
        }
    }

    public synchronized long balance(String accountId) {
        require(accountId);
        return balances.get(accountId);
    }

    public synchronized List<Entry> entries(String accountId) {
        return entries.stream().filter(e -> e.accountId().equals(accountId)).toList();
    }

    /** All entries posted with this reference, oldest first. */
    public synchronized List<Entry> find(String reference) {
        return entries.stream().filter(e -> e.reference().equals(reference)).toList();
    }

    public Entry post(String accountId, long amountCents, String description, String reference) {
        return post(accountId, amountCents, description, reference, false);
    }

    /** Post a credit (positive) or a debit (negative). */
    public synchronized Entry post(String accountId, long amountCents, String description, String reference,
                                   boolean allowNegative) {
        if (amountCents == 0) {
            throw new LedgerException("amount must be non-zero");
        }
        require(accountId);
        if (amountCents < 0 && !allowNegative && balances.get(accountId) + amountCents < 0) {
            throw new InsufficientFundsException(accountId);
        }
        return append(accountId, amountCents, description, reference);
    }

    private Entry append(String accountId, long amountCents, String description, String reference) {
        Entry entry = new Entry("ent_" + ids.incrementAndGet(), accountId, amountCents, description, reference);
        entries.add(entry);
        balances.merge(accountId, amountCents, Long::sum);
        return entry;
    }

    private void require(String accountId) {
        if (!balances.containsKey(accountId)) {
            throw new LedgerException("unknown account " + accountId);
        }
    }
}
