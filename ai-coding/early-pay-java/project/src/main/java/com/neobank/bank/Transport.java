package com.neobank.bank;

import java.time.Duration;
import java.util.Map;

/**
 * How the service talks to Cobalt Bank. In production this is an HTTPS client; in tests it is
 * {@link FakeCobaltBank}.
 *
 * @param path    path plus query string, e.g. "/v2/ach/events?limit=100"
 * @param body    request body bytes, or null
 * @param timeout how long to wait for a response; null means wait forever (don't)
 */
public interface Transport {
    HttpResponse request(String method, String path, Map<String, String> headers, byte[] body, Duration timeout)
            throws TransportTimeoutException;
}
