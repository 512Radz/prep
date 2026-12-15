package com.neobank.bank;

/** No response arrived in time. The request may or may not have been processed. */
public class TransportTimeoutException extends Exception {
    public TransportTimeoutException(String message) {
        super(message);
    }
}
