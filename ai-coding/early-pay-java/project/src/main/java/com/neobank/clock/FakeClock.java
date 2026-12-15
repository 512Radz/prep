package com.neobank.clock;

import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;

/** Deterministic clock. sleep() advances time instantly and records the duration. */
public class FakeClock implements Clock {
    private Instant now;
    private final List<Duration> sleeps = new ArrayList<>();

    public FakeClock() {
        this(Instant.ofEpochSecond(1_765_000_000L));
    }

    public FakeClock(Instant start) {
        this.now = start;
    }

    @Override
    public synchronized Instant now() {
        return now;
    }

    @Override
    public synchronized void sleep(Duration duration) {
        sleeps.add(duration);
        now = now.plus(duration);
    }

    public synchronized void advance(Duration duration) {
        now = now.plus(duration);
    }

    public synchronized List<Duration> sleeps() {
        return List.copyOf(sleeps);
    }
}
