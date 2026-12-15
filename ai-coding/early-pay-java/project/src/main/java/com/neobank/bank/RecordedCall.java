package com.neobank.bank;

import java.time.Duration;
import java.util.Map;

public record RecordedCall(String method, String path, Map<String, String> headers, byte[] body, Duration timeout) {

    /** Case-insensitive header lookup, or null. */
    public String header(String name) {
        return headers.entrySet().stream()
                .filter(e -> e.getKey().equalsIgnoreCase(name))
                .map(Map.Entry::getValue)
                .findFirst()
                .orElse(null);
    }
}
