package com.neobank.bank;

import java.nio.charset.StandardCharsets;
import java.util.Map;

/** headers keys are as the bank sent them; look them up case-insensitively. */
public record HttpResponse(int status, byte[] body, Map<String, String> headers) {

    public String bodyText() {
        return body == null ? "" : new String(body, StandardCharsets.UTF_8);
    }

    /** Case-insensitive header lookup, or null. */
    public String header(String name) {
        return headers.entrySet().stream()
                .filter(e -> e.getKey().equalsIgnoreCase(name))
                .map(Map.Entry::getValue)
                .findFirst()
                .orElse(null);
    }
}
