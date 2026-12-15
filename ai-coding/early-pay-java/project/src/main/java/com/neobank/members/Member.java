package com.neobank.members;

/**
 * A member and the deposit account they own.
 *
 * @param legalName        as verified at sign-up, e.g. "Jane Doe"
 * @param accountId        ledger account
 * @param accountNumber    what employers put on direct deposits. Sensitive: log only the last 4.
 * @param status           "open" or "closed"
 * @param earlyPayEnabled  the member opted in to getting paid early
 */
public record Member(String id, String legalName, String accountId, String accountNumber, String status,
                     boolean earlyPayEnabled) {

    public static Member open(String id, String legalName, String accountId, String accountNumber) {
        return new Member(id, legalName, accountId, accountNumber, "open", true);
    }
}
