package com.neobank.bank;

public enum Fault {
    /** The request never reached the bank. */
    TIMEOUT,
    /** The bank did the work, the response was lost. */
    TIMEOUT_AFTER_PROCESSING,
    /** 503, nothing was processed. */
    SERVER_ERROR,
    /** 429 with Retry-After, nothing was processed. */
    RATE_LIMITED
}
