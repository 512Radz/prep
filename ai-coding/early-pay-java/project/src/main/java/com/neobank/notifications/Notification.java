package com.neobank.notifications;

/** kind is one of: early_pay, deposit_received, deposit_reversed. */
public record Notification(String memberId, String kind, String text) {
}
