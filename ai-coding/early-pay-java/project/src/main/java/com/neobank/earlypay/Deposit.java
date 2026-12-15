package com.neobank.earlypay;

/**
 * What we know about one ACH entry. Records are immutable: build a new one to change state
 * (e.g. {@code new Deposit(d.entryId(), ..., DepositStatus.SETTLED, ...)}) or add "wither" methods.
 *
 * @param entryId      the bank's ACH entry id
 * @param memberId     null if the account number matched no member
 * @param holdReason   why a HELD deposit wasn't paid early: opted_out, not_payroll, name_mismatch,
 *                     over_limit (see README); null otherwise
 * @param returnCode   R02 / R03 for RETURNED deposits; null otherwise
 */
public record Deposit(String entryId, String memberId, long amountCents, String companyName, DepositStatus status,
                      String holdReason, String returnCode) {
}
