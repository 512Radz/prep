package com.neobank.earlypay;

/** The bank couldn't be reached (or refused us) after retries. Safe to call sync() again later. */
public class SyncException extends RuntimeException {
    public SyncException(String message) {
        super(message);
    }

    public SyncException(String message, Throwable cause) {
        super(message, cause);
    }
}
