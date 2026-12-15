package com.neobank.earlypay;

public enum DepositStatus {
    /** Belongs to a member, not eligible for Early Pay: credit it when it settles. */
    HELD,
    /** Credited to the member before settlement. */
    EARLY,
    /** Credited to the member, and the bank has settled it. */
    SETTLED,
    /** The payer pulled it back; any money we credited has been taken back. */
    REVERSED,
    /** We sent it back to the payer (no such account, account closed). */
    RETURNED
}
