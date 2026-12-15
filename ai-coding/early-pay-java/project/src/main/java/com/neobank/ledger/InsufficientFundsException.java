package com.neobank.ledger;

public class InsufficientFundsException extends LedgerException {
    public InsufficientFundsException(String accountId) {
        super("insufficient funds in " + accountId);
    }
}
