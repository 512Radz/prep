package com.neobank.earlypay;

import static com.neobank.earlypay.TestWorld.JANE_START;
import static com.neobank.earlypay.TestWorld.NOBODY_ACCT;
import static com.neobank.earlypay.TestWorld.PAT_ACCT;
import static com.neobank.earlypay.TestWorld.SAM_ACCT;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.neobank.bank.FakeCobaltBank.NewEntry;
import com.neobank.bank.Fault;
import com.neobank.bank.RecordedCall;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.Collections;
import java.util.List;
import java.util.NoSuchElementException;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Nested;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

/** Acceptance tests for Early Pay. All of these should pass when you are done. */
class EarlyPayTest {
    private TestWorld w;

    @BeforeEach
    void setUp() {
        w = new TestWorld();
    }

    @Nested
    class Part1Decisions {
        @Test
        void payrollDepositIsCreditedEarly() {
            String id = w.bank.addEntry(w.jane().amount("1500.00").companyName("ACME CORP"));
            w.service.sync();
            Deposit d = w.service.getDeposit(id);
            assertEquals(DepositStatus.EARLY, d.status());
            assertEquals("jane", d.memberId());
            assertEquals(150_000, d.amountCents());
            assertEquals(JANE_START + 150_000, w.janeBalance());
            var entries = w.ledger.entries("acct_jane");
            assertTrue(entries.get(entries.size() - 1).description().contains("ACME CORP"));
            assertEquals(1, w.notifier.ofKind("early_pay").size());
        }

        @Test
        void amountIsParsedExactly() {
            String id = w.payJane("1234.56");
            w.service.sync();
            assertEquals(123_456, w.service.getDeposit(id).amountCents());
            assertEquals(JANE_START + 123_456, w.janeBalance());
        }

        @ParameterizedTest
        @ValueSource(strings = {"JANE DOE", "Jane A. Doe", "JANE M DOE"})
        void nameFormatsThatMatch(String name) {
            String id = w.bank.addEntry(w.jane().receiverName(name));
            w.service.sync();
            assertEquals(DepositStatus.EARLY, w.status(id), name);
        }

        @Test
        void nameMismatchIsHeld() {
            String id = w.bank.addEntry(w.jane().receiverName("JOHN SMITH"));
            w.service.sync();
            Deposit d = w.service.getDeposit(id);
            assertEquals(DepositStatus.HELD, d.status());
            assertEquals("name_mismatch", d.holdReason());
            assertEquals(JANE_START, w.janeBalance());
            assertEquals(List.of(), w.notifier.sent());
        }

        @Test
        void nonPayrollIsHeld() {
            String venmo = w.bank.addEntry(w.jane().description("VENMO"));
            String ccd = w.bank.addEntry(w.jane().secCode("CCD"));
            w.service.sync();
            for (String id : List.of(venmo, ccd)) {
                assertEquals(DepositStatus.HELD, w.status(id));
                assertEquals("not_payroll", w.service.getDeposit(id).holdReason());
            }
            assertEquals(JANE_START, w.janeBalance());
        }

        @Test
        void payrollDescriptionsAreCaseAndSpaceInsensitive() {
            String id = w.bank.addEntry(w.jane().description(" dir dep "));
            w.service.sync();
            assertEquals(DepositStatus.EARLY, w.status(id));
        }

        @Test
        void optedOutMemberIsHeld() {
            String id = w.bank.addEntry(new NewEntry(SAM_ACCT, "SAMUEL OKAFOR"));
            w.service.sync();
            assertEquals(DepositStatus.HELD, w.status(id));
            assertEquals("opted_out", w.service.getDeposit(id).holdReason());
        }

        @Test
        void earlyPayLimit() {
            String a = w.payJane("3000.00");
            String b = w.payJane("2000.00"); // exactly $5,000 outstanding: allowed
            String c = w.payJane("0.01"); // one cent over
            w.service.sync();
            assertEquals(DepositStatus.EARLY, w.status(a));
            assertEquals(DepositStatus.EARLY, w.status(b));
            assertEquals(DepositStatus.HELD, w.status(c));
            assertEquals("over_limit", w.service.getDeposit(c).holdReason());
            assertEquals(JANE_START + 500_000, w.janeBalance());
        }

        @Test
        void unknownAccountIsReturnedR03() {
            String id = w.bank.addEntry(new NewEntry(NOBODY_ACCT, "NO ONE"));
            w.service.sync();
            Deposit d = w.service.getDeposit(id);
            assertEquals(DepositStatus.RETURNED, d.status());
            assertEquals("R03", d.returnCode());
            assertNull(d.memberId());
            assertEquals("R03", w.bank.returns().get(id).get("reason_code"));
        }

        @Test
        void closedAccountIsReturnedR02() {
            String id = w.bank.addEntry(new NewEntry(PAT_ACCT, "PAT LEE"));
            w.service.sync();
            Deposit d = w.service.getDeposit(id);
            assertEquals(DepositStatus.RETURNED, d.status());
            assertEquals("R02", d.returnCode());
            assertEquals("R02", w.bank.returns().get(id).get("reason_code"));
            assertEquals(0, w.ledger.balance("acct_pat"));
        }

        @Test
        void unknownDepositThrows() {
            assertThrows(NoSuchElementException.class, () -> w.service.getDeposit("ach_nope"));
        }

        @Test
        void depositsForMember() {
            String a = w.payJane();
            w.bank.addEntry(new NewEntry(SAM_ACCT, "SAMUEL OKAFOR"));
            String b = w.bank.addEntry(w.jane().description("VENMO"));
            w.service.sync();
            assertEquals(List.of(a, b), w.service.depositsFor("jane").stream().map(Deposit::entryId).toList());
        }
    }

    @Nested
    class Part2FeedAndSettlement {
        @Test
        void readsEveryPage() {
            List<String> ids = new java.util.ArrayList<>();
            for (int i = 0; i < 7; i++) {
                ids.add(w.payJane("100.00")); // the bank serves 3 events per page
            }
            w.service.sync();
            for (String id : ids) {
                assertEquals(DepositStatus.EARLY, w.status(id));
            }
            assertEquals(JANE_START + 70_000, w.janeBalance());
        }

        @Test
        void nextSyncContinuesFromCursor() {
            w.payJane("100.00");
            w.service.sync();
            int before = w.bank.feedGets().size();
            String id = w.payJane("200.00");
            w.service.sync();
            RecordedCall first = w.bank.feedGets().get(before);
            assertTrue(first.path().contains("cursor="), first.path());
            assertEquals(DepositStatus.EARLY, w.status(id));
            assertEquals(JANE_START + 30_000, w.janeBalance());
        }

        @Test
        void syncWithNothingNewChangesNothing() {
            w.payJane();
            w.service.sync();
            w.service.sync();
            w.service.sync();
            assertEquals(JANE_START + 150_000, w.janeBalance());
        }

        @Test
        void duplicateEventCreditsOnce() {
            String id = w.payJane();
            w.bank.redeliver(w.bank.lastEventId(id));
            w.service.sync();
            assertEquals(JANE_START + 150_000, w.janeBalance());
            assertEquals(1, w.notifier.ofKind("early_pay").size());
        }

        @Test
        void settlingAnEarlyDepositMovesNoMoney() {
            String id = w.payJane();
            w.service.sync();
            w.bank.settle(id);
            w.service.sync();
            assertEquals(DepositStatus.SETTLED, w.status(id));
            assertEquals(JANE_START + 150_000, w.janeBalance());
            assertEquals(2, w.ledger.entries("acct_jane").size());
        }

        @Test
        void settlingAHeldDepositCreditsIt() {
            String id = w.bank.addEntry(w.jane().receiverName("JOHN SMITH"));
            w.service.sync();
            w.bank.settle(id);
            w.service.sync();
            assertEquals(DepositStatus.SETTLED, w.status(id));
            assertEquals(JANE_START + 150_000, w.janeBalance());
            assertEquals(1, w.notifier.ofKind("deposit_received").size());
        }

        @Test
        void settledEventForAnEntryWeNeverSaw() {
            String id = w.bank.addEntry(w.jane().emitCreated(false));
            w.bank.settle(id);
            w.service.sync();
            assertEquals(DepositStatus.SETTLED, w.status(id));
            assertEquals(JANE_START + 150_000, w.janeBalance());
        }

        @Test
        void retriesFeedOn503And429() {
            String id = w.payJane();
            w.bank.failNext(Fault.SERVER_ERROR, Fault.RATE_LIMITED);
            w.service.sync();
            assertEquals(DepositStatus.EARLY, w.status(id));
            assertTrue(Collections.max(w.clock.sleeps()).compareTo(Duration.ofSeconds(2)) >= 0, "honour Retry-After");
        }

        @Test
        void retriesFeedOnTimeoutAndAlwaysSetsATimeout() {
            String id = w.payJane();
            w.bank.failNext(Fault.TIMEOUT, Fault.TIMEOUT);
            w.service.sync();
            assertEquals(DepositStatus.EARLY, w.status(id));
            for (RecordedCall c : w.bank.calls()) {
                assertNotNull(c.timeout(), "every request needs a timeout");
            }
        }

        @Test
        void givesUpAfterThreeAttemptsThenRecovers() {
            String id = w.payJane();
            w.bank.failNext(Fault.SERVER_ERROR, Fault.SERVER_ERROR, Fault.SERVER_ERROR);
            assertThrows(SyncException.class, () -> w.service.sync());
            assertEquals(3, w.bank.feedGets().size());
            w.service.sync();
            assertEquals(DepositStatus.EARLY, w.status(id));
        }

        @Test
        void returnSendsIdempotencyKeyAndReason() {
            w.bank.addEntry(new NewEntry(NOBODY_ACCT, "NO ONE"));
            w.service.sync();
            List<RecordedCall> posts = w.bank.returnPosts();
            assertEquals(1, posts.size());
            assertNotNull(posts.get(0).header("Idempotency-Key"));
            assertNotNull(posts.get(0).header("Authorization"));
            String body = new String(posts.get(0).body(), StandardCharsets.UTF_8).replace(" ", "");
            assertEquals("{\"reason_code\":\"R03\"}", body);
        }

        @Test
        void returnRetriedOn503() {
            String id = w.bank.addEntry(new NewEntry(NOBODY_ACCT, "NO ONE"));
            w.bank.failNext("POST", Fault.SERVER_ERROR);
            w.service.sync();
            assertEquals(DepositStatus.RETURNED, w.status(id));
            assertEquals(1, w.bank.returns().size());
        }
    }

    @Nested
    class Part3Reversals {
        @Test
        void reversalOfEarlyCreditTakesItBack() {
            String id = w.payJane();
            w.service.sync();
            w.bank.reverse(id);
            w.service.sync();
            assertEquals(DepositStatus.REVERSED, w.status(id));
            assertEquals(JANE_START, w.janeBalance());
            assertEquals(1, w.notifier.ofKind("deposit_reversed").size());
        }

        @Test
        void reversalCanTakeTheBalanceNegative() {
            String id = w.payJane();
            w.service.sync();
            w.ledger.post("acct_jane", -155_000, "Rent", "rent-dec"); // Jane spent her paycheck
            w.bank.reverse(id);
            w.service.sync();
            assertEquals(DepositStatus.REVERSED, w.status(id));
            assertEquals(JANE_START + 150_000 - 155_000 - 150_000, w.janeBalance());
        }

        @Test
        void reversalOfHeldDepositMovesNoMoney() {
            String id = w.bank.addEntry(w.jane().receiverName("JOHN SMITH"));
            w.service.sync();
            w.bank.reverse(id);
            w.service.sync();
            assertEquals(DepositStatus.REVERSED, w.status(id));
            assertEquals(JANE_START, w.janeBalance());
            assertEquals(1, w.ledger.entries("acct_jane").size());
        }

        @Test
        void duplicateReversalTakesMoneyBackOnce() {
            String id = w.payJane();
            w.bank.reverse(id);
            w.bank.redeliver(w.bank.lastEventId(id));
            w.service.sync();
            assertEquals(JANE_START, w.janeBalance());
        }

        @Test
        void reversalAfterSettlement() {
            String id = w.payJane();
            w.bank.settle(id);
            w.service.sync();
            w.bank.reverse(id);
            w.service.sync();
            assertEquals(DepositStatus.REVERSED, w.status(id));
            assertEquals(JANE_START, w.janeBalance());
        }

        @Test
        void reversedDepositFreesEarlyPayLimit() {
            String a = w.payJane("5000.00");
            w.service.sync();
            w.bank.reverse(a);
            String b = w.payJane("4000.00");
            w.service.sync();
            assertEquals(DepositStatus.EARLY, w.status(b));
        }
    }
}
