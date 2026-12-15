package com.neobank.clock;

import java.time.Duration;
import java.time.Instant;

/** Clock abstraction so time and sleeping can be controlled in tests. */
public interface Clock {
    Instant now();

    void sleep(Duration duration);

    /** The real wall clock. */
    static Clock system() {
        return new Clock() {
            @Override
            public Instant now() {
                return Instant.now();
            }

            @Override
            public void sleep(Duration duration) {
                try {
                    Thread.sleep(duration.toMillis());
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    throw new IllegalStateException("interrupted", e);
                }
            }
        };
    }
}
