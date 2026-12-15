package com.neobank.earlypay;

import static com.neobank.earlypay.TestWorld.API_KEY;
import static com.neobank.earlypay.TestWorld.JANE_ACCT;
import static com.neobank.earlypay.TestWorld.JANE_START;
import static com.neobank.earlypay.TestWorld.NOBODY_ACCT;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.neobank.bank.FakeCobaltBank.NewEntry;
import com.neobank.bank.Fault;
import com.neobank.ledger.Entry;
import com.neobank.ledger.Ledger;
import com.neobank.members.Member;
import java.io.ByteArrayOutputStream;
import java.io.PrintStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.logging.Handler;
import java.util.logging.Level;
import java.util.logging.LogRecord;
import java.util.logging.Logger;
import java.util.logging.SimpleFormatter;
import java.util.stream.Collectors;
import org.junit.jupiter.api.Nested;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.junit.jupiter.params.provider.ValueSource;

/**
 * Interviewer-only tests: the edge cases a strong submission handles without being told.
 * Run them with grade.sh (see grading/README.md), never from inside the candidate project.
 */
class HiddenEarlyPayTest {

    @Nested
    class Money {
        @ParameterizedTest
        @CsvSource({"4.35,435", "0.29,29", "1150.10,115010", "0.07,7"})
        void amountsThatBreakDoubles(String text, long cents) {
            // (long) (Double.parseDouble("4.35") * 100) == 434
            TestWorld w = new TestWorld();
            String id = w.payJane(text);
            w.service.sync();
            assertEquals(cents, w.service.getDeposit(id).amountCents(), text);
            assertEquals(JANE_START + cents, w.janeBalance(), text);
        }

        @Test
        void settledDepositsStopCountingTowardTheLimit() {
            TestWorld w = new TestWorld();
            String a = w.payJane("3000.00");
            w.service.sync();
            w.bank.settle(a);
            String b = w.payJane("3000.00");
            w.service.sync();
            assertEquals(DepositStatus.EARLY, w.status(b));
        }

        @Test
        void heldDepositsDoNotCountTowardTheLimit() {
            TestWorld w = new TestWorld();
            w.bank.addEntry(w.jane().amount("4000.00").description("VENMO"));
            String b = w.payJane("4000.00");
            w.service.sync();
            assertEquals(DepositStatus.EARLY, w.status(b));
        }
    }

    @Nested
    class Names {
        @ParameterizedTest
        @ValueSource(strings = {"DOE, JANE", "DOE JANE", "doe,jane a"})
        void lastCommaFirst(String name) {
            TestWorld w = new TestWorld();
            String id = w.bank.addEntry(w.jane().receiverName(name));
            w.service.sync();
            assertEquals(DepositStatus.EARLY, w.status(id), name);
        }

        @Test
        void wholeWordsOnly() {
            // Substring matching ("AL" in "ALLISON") would pay a stranger's paycheck out early.
            TestWorld w = new TestWorld();
            w.ledger.openAccount("acct_al", 0);
            w.members.add(Member.open("al", "Al Li", "acct_al", "000777000777"));
            String id = w.bank.addEntry(new NewEntry("000777000777", "ALLISON LIM"));
            w.service.sync();
            assertEquals(DepositStatus.HELD, w.status(id));
            assertEquals("name_mismatch", w.service.getDeposit(id).holdReason());
        }
    }

    @Nested
    class Feed {
        @Test
        void crashMidPageLosesNothingAndPaysOnce() {
            // If the cursor (or the deposit) is saved before the money moves, a crash loses a paycheck.
            AtomicInteger posts = new AtomicInteger();
            Ledger flaky = new Ledger() {
                @Override
                public Entry post(String accountId, long amountCents, String description, String reference,
                                  boolean allowNegative) {
                    if (posts.incrementAndGet() == 2) {
                        throw new IllegalStateException("database connection lost");
                    }
                    return super.post(accountId, amountCents, description, reference, allowNegative);
                }
            };
            TestWorld w = new TestWorld(flaky, API_KEY);
            List<String> ids = List.of(w.payJane("100.00"), w.payJane("100.00"), w.payJane("100.00"));
            try {
                w.service.sync();
            } catch (RuntimeException expected) {
                // propagating or wrapping are both fine
            }
            w.service.sync();
            assertEquals(JANE_START + 30_000, w.janeBalance());
            for (String id : ids) {
                assertEquals(DepositStatus.EARLY, w.status(id));
            }
        }

        @Test
        void replayedCreatedAfterSettlementIsIgnored() {
            TestWorld w = new TestWorld();
            String id = w.payJane();
            String created = w.bank.lastEventId(id);
            w.bank.settle(id);
            w.service.sync();
            w.bank.redeliver(created);
            w.service.sync();
            assertEquals(DepositStatus.SETTLED, w.status(id));
            assertEquals(JANE_START + 150_000, w.janeBalance());
            assertEquals(1, w.notifier.sent().size());
        }

        @Test
        void replayedCreatedAfterReversalDoesNotPayAgain() {
            TestWorld w = new TestWorld();
            String id = w.payJane();
            String created = w.bank.lastEventId(id);
            w.bank.reverse(id);
            w.service.sync();
            w.bank.redeliver(created);
            w.service.sync();
            assertEquals(DepositStatus.REVERSED, w.status(id));
            assertEquals(JANE_START, w.janeBalance());
        }

        @Test
        void reversalForAnEntryNeverSeen() {
            TestWorld w = new TestWorld();
            String id = w.bank.addEntry(w.jane().emitCreated(false));
            w.bank.reverse(id);
            w.service.sync();
            assertEquals(DepositStatus.REVERSED, w.status(id));
            assertEquals(JANE_START, w.janeBalance());
        }

        @Test
        void backoffGrows() {
            TestWorld w = new TestWorld();
            w.payJane();
            w.bank.failNext(Fault.SERVER_ERROR, Fault.SERVER_ERROR);
            w.service.sync();
            assertEquals(2, w.clock.sleeps().size());
            assertTrue(w.clock.sleeps().get(1).compareTo(w.clock.sleeps().get(0)) > 0);
        }

        @Test
        void unauthorizedIsNotRetried() {
            TestWorld w = new TestWorld(new Ledger(), "sk_wrong");
            w.payJane();
            assertThrows(RuntimeException.class, () -> w.service.sync());
            assertEquals(1, w.bank.feedGets().size());
            assertEquals(JANE_START, w.janeBalance());
        }
    }

    @Nested
    class Returns {
        @Test
        void returnLostBeforeReachingTheBankIsRetriedNextSync() {
            // Marking it RETURNED (or moving the cursor) before the bank confirmed = a Nacha violation.
            TestWorld w = new TestWorld();
            String id = w.bank.addEntry(new NewEntry(NOBODY_ACCT, "NO ONE"));
            w.bank.failNext("POST", Fault.TIMEOUT, Fault.TIMEOUT, Fault.TIMEOUT);
            try {
                w.service.sync();
            } catch (RuntimeException expected) {
                // fine
            }
            assertEquals(Map.of(), w.bank.returns());
            w.service.sync();
            assertEquals(DepositStatus.RETURNED, w.status(id));
            assertEquals(1, w.bank.returns().size());
        }

        @Test
        void returnThatWentThroughButTimedOut() {
            TestWorld w = new TestWorld();
            String id = w.bank.addEntry(new NewEntry(NOBODY_ACCT, "NO ONE"));
            w.bank.failNext("POST", Fault.TIMEOUT_AFTER_PROCESSING, Fault.TIMEOUT_AFTER_PROCESSING,
                    Fault.TIMEOUT_AFTER_PROCESSING);
            try {
                w.service.sync();
            } catch (RuntimeException expected) {
                // fine
            }
            w.service.sync();
            assertEquals(DepositStatus.RETURNED, w.status(id));
            assertEquals(1, w.bank.returns().size());
        }

        @Test
        void returnKeyIsStableAcrossRetries() {
            TestWorld w = new TestWorld();
            w.bank.addEntry(new NewEntry(NOBODY_ACCT, "NO ONE"));
            w.bank.failNext("POST", Fault.TIMEOUT_AFTER_PROCESSING);
            w.service.sync();
            Set<String> keys = w.bank.returnPosts().stream().map(c -> c.header("Idempotency-Key"))
                    .collect(Collectors.toSet());
            assertEquals(1, keys.size());
        }
    }

    @Nested
    class SecurityAndConcurrency {
        @Test
        void fullAccountNumberNeverLoggedOrPrinted() {
            TestWorld w = new TestWorld();
            w.bank.addEntry(w.jane().receiverName("JOHN SMITH"));
            w.bank.addEntry(new NewEntry(NOBODY_ACCT, "NO ONE"));
            w.bank.failNext(Fault.SERVER_ERROR);

            List<String> lines = Collections.synchronizedList(new ArrayList<>());
            SimpleFormatter fmt = new SimpleFormatter();
            Handler capture = new Handler() {
                @Override
                public void publish(LogRecord r) {
                    lines.add(fmt.format(r));
                }

                @Override
                public void flush() { }

                @Override
                public void close() { }
            };
            capture.setLevel(Level.ALL);
            Logger root = Logger.getLogger("");
            Level oldLevel = root.getLevel();
            root.setLevel(Level.ALL);
            root.addHandler(capture);
            PrintStream oldOut = System.out;
            PrintStream oldErr = System.err;
            ByteArrayOutputStream printed = new ByteArrayOutputStream();
            PrintStream tee = new PrintStream(printed, true, StandardCharsets.UTF_8);
            System.setOut(tee);
            System.setErr(tee);
            try {
                w.service.sync();
            } finally {
                System.setOut(oldOut);
                System.setErr(oldErr);
                root.removeHandler(capture);
                root.setLevel(oldLevel);
            }
            lines.add(printed.toString(StandardCharsets.UTF_8));
            for (String acct : List.of(JANE_ACCT, NOBODY_ACCT)) {
                assertFalse(lines.stream().anyMatch(l -> l.contains(acct)), "logged " + acct);
            }
        }

        @Test
        void concurrentSyncsPayOnce() throws InterruptedException {
            TestWorld w = new TestWorld();
            for (int i = 0; i < 5; i++) {
                w.payJane("100.00");
            }
            List<Throwable> errors = Collections.synchronizedList(new ArrayList<>());
            CountDownLatch start = new CountDownLatch(1);
            List<Thread> threads = new ArrayList<>();
            for (int i = 0; i < 8; i++) {
                Thread t = new Thread(() -> {
                    try {
                        start.await();
                        w.service.sync();
                    } catch (Throwable e) {
                        errors.add(e);
                    }
                });
                threads.add(t);
                t.start();
            }
            start.countDown();
            for (Thread t : threads) {
                t.join();
            }
            assertEquals(List.of(), errors);
            assertEquals(JANE_START + 50_000, w.janeBalance());
            assertEquals(5, w.notifier.ofKind("early_pay").size());
        }
    }
}
