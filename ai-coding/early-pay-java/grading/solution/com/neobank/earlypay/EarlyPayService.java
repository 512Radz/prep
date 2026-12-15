package com.neobank.earlypay;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.neobank.bank.HttpResponse;
import com.neobank.bank.Transport;
import com.neobank.bank.TransportTimeoutException;
import com.neobank.clock.Clock;
import com.neobank.ledger.Ledger;
import com.neobank.members.Member;
import com.neobank.members.MemberDirectory;
import com.neobank.notifications.Notifier;
import java.io.IOException;
import java.math.BigDecimal;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.NoSuchElementException;
import java.util.Set;
import java.util.concurrent.locks.ReentrantLock;
import java.util.logging.Logger;
import java.util.regex.Pattern;

/** Reference solution for the Early Pay exercise. Spoilers. */
public class EarlyPayService {
    private static final Logger LOG = Logger.getLogger(EarlyPayService.class.getName());
    private static final ObjectMapper JSON = new ObjectMapper();

    static final long EARLY_PAY_LIMIT_CENTS = 500_000; // outstanding (credited early, not settled) per member
    static final Set<String> PAYROLL_DESCRIPTIONS = Set.of("PAYROLL", "SALARY", "DIR DEP", "DIRECT DEP");
    static final int MAX_ATTEMPTS = 3;
    static final Duration BASE_BACKOFF = Duration.ofMillis(500);
    static final Duration MAX_RETRY_AFTER = Duration.ofSeconds(30); // background job, not a member's request
    static final Duration REQUEST_TIMEOUT = Duration.ofSeconds(10);
    static final int PAGE_LIMIT = 100;
    private static final Pattern AMOUNT = Pattern.compile("\\d{1,9}\\.\\d{2}");

    private final Ledger ledger;
    private final MemberDirectory members;
    private final Notifier notifier;
    private final Transport transport;
    private final String apiKey;
    private final Clock clock;

    // Production: a deposits table (PK entry_id) and a cursor row, updated in one transaction per page.
    private final Map<String, Deposit> deposits = new LinkedHashMap<>();
    private final Map<String, Long> credited = new LinkedHashMap<>(); // entry id -> cents currently credited
    private String cursor;
    private final ReentrantLock syncLock = new ReentrantLock(); // production: advisory lock / single consumer

    public EarlyPayService(Ledger ledger, MemberDirectory members, Notifier notifier, Transport transport,
                           String apiKey, Clock clock) {
        this.ledger = ledger;
        this.members = members;
        this.notifier = notifier;
        this.transport = transport;
        this.apiKey = apiKey;
        this.clock = clock;
    }

    // ------------------------------------------------------------------ public

    public void sync() {
        syncLock.lock();
        try {
            while (true) {
                JsonNode page = fetchPage(cursor);
                for (JsonNode event : page.get("data")) {
                    apply(event);
                }
                // Move the cursor only once every event on the page has been applied. If anything above
                // threw, the next sync re-reads this page; apply() is idempotent.
                cursor = page.get("next_cursor").asText();
                if (!page.get("has_more").asBoolean()) {
                    return;
                }
            }
        } finally {
            syncLock.unlock();
        }
    }

    public Deposit getDeposit(String entryId) {
        syncLock.lock();
        try {
            Deposit d = deposits.get(entryId);
            if (d == null) {
                throw new NoSuchElementException(entryId);
            }
            return d;
        } finally {
            syncLock.unlock();
        }
    }

    public List<Deposit> depositsFor(String memberId) {
        syncLock.lock();
        try {
            return deposits.values().stream().filter(d -> memberId.equals(d.memberId())).toList();
        } finally {
            syncLock.unlock();
        }
    }

    // ------------------------------------------------------------------ event handling (state machine)

    private void apply(JsonNode event) {
        JsonNode entry = event.get("entry");
        Deposit dep = deposits.get(entry.get("id").asText());
        switch (event.get("type").asText()) {
            case "entry.created" -> onCreated(entry, dep);
            case "entry.settled" -> onSettled(entry, dep);
            case "entry.reversed" -> onReversed(entry, dep);
            case "entry.returned" -> onReturned(entry, dep);
            default -> LOG.warning("ignoring unknown event type " + event.get("type").asText());
        }
    }

    private void onCreated(JsonNode entry, Deposit dep) {
        if (dep != null) {
            return; // duplicate, or a replay arriving after newer events: created is never news
        }
        long amount = parseAmount(entry.get("amount").asText());
        Member member = route(entry, amount);
        if (member == null) {
            return;
        }
        String reason = holdReason(member, entry, amount);
        if (reason != null) {
            save(entry, member, amount, DepositStatus.HELD, reason, null);
            LOG.info(() -> "deposit " + text(entry, "id") + " held: " + reason);
            return;
        }
        credit(text(entry, "id"), member, amount, "Early Pay: " + text(entry, "company_name"));
        save(entry, member, amount, DepositStatus.EARLY, null, null);
        notifier.send(member.id(), "early_pay", "You got paid early! " + usd(amount) + " from "
                + text(entry, "company_name") + " is in your account.");
    }

    private void onSettled(JsonNode entry, Deposit dep) {
        if (dep == null) {
            // Never saw it pending (missed, or replayed out of order). It's final money now.
            long amount = parseAmount(entry.get("amount").asText());
            Member member = route(entry, amount);
            if (member == null) {
                return;
            }
            dep = save(entry, member, amount, DepositStatus.HELD, "seen_at_settlement", null);
        }
        switch (dep.status()) {
            case EARLY -> update(dep, DepositStatus.SETTLED);
            case HELD -> {
                Member member = members.get(dep.memberId()).orElseThrow();
                credit(dep.entryId(), member, dep.amountCents(), "Direct deposit: " + dep.companyName());
                update(dep, DepositStatus.SETTLED);
                notifier.send(member.id(), "deposit_received",
                        usd(dep.amountCents()) + " from " + dep.companyName() + " is in your account.");
            }
            default -> { } // SETTLED / REVERSED / RETURNED: stale or duplicate
        }
    }

    private void onReversed(JsonNode entry, Deposit dep) {
        if (dep == null) {
            Member member = members.byAccountNumber(text(entry, "account_number")).orElse(null);
            save(entry, member, parseAmount(text(entry, "amount")), DepositStatus.REVERSED, null, null);
            return;
        }
        if (dep.status() == DepositStatus.REVERSED || dep.status() == DepositStatus.RETURNED) {
            return;
        }
        long amount = credited.getOrDefault(dep.entryId(), 0L);
        if (amount > 0) {
            Member member = members.get(dep.memberId()).orElseThrow();
            String ref = "ach:" + dep.entryId() + ":reversal";
            if (ledger.find(ref).isEmpty()) {
                // The member can't refuse this: the payer took the money back. Go negative if needed.
                ledger.post(member.accountId(), -amount, "Reversal: " + dep.companyName(), ref, true);
            }
            credited.put(dep.entryId(), 0L);
            notifier.send(member.id(), "deposit_reversed",
                    dep.companyName() + " reversed a deposit of " + usd(amount) + ".");
        }
        update(dep, DepositStatus.REVERSED);
    }

    private void onReturned(JsonNode entry, Deposit dep) {
        if (dep == null) { // returned by someone else (e.g. ops in the bank portal)
            Member member = members.byAccountNumber(text(entry, "account_number")).orElse(null);
            save(entry, member, parseAmount(text(entry, "amount")), DepositStatus.RETURNED, null, null);
        }
    }

    // ------------------------------------------------------------------ decisions

    /** The member, or null if the entry was returned to the payer (no account / closed). */
    private Member route(JsonNode entry, long amount) {
        Member member = members.byAccountNumber(text(entry, "account_number")).orElse(null);
        String code = member == null ? "R03" : (!"open".equals(member.status()) ? "R02" : null);
        if (code == null) {
            return member;
        }
        submitReturn(text(entry, "id"), code);
        save(entry, member, amount, DepositStatus.RETURNED, null, code);
        LOG.info(() -> "returned deposit " + text(entry, "id") + " to account " + mask(text(entry, "account_number"))
                + " with " + code);
        return null;
    }

    private String holdReason(Member member, JsonNode entry, long amount) {
        if (!member.earlyPayEnabled()) {
            return "opted_out";
        }
        String description = String.join(" ",
                text(entry, "company_entry_description").trim().toUpperCase(Locale.ROOT).split("\\s+"));
        if (!"PPD".equals(text(entry, "sec_code")) || !PAYROLL_DESCRIPTIONS.contains(description)) {
            return "not_payroll";
        }
        if (!namesMatch(member.legalName(), text(entry, "receiver_name"))) {
            return "name_mismatch";
        }
        long outstanding = deposits.values().stream()
                .filter(d -> member.id().equals(d.memberId()) && d.status() == DepositStatus.EARLY)
                .mapToLong(d -> credited.getOrDefault(d.entryId(), 0L))
                .sum();
        if (outstanding + amount > EARLY_PAY_LIMIT_CENTS) {
            return "over_limit";
        }
        return null;
    }

    // ------------------------------------------------------------------ money

    private void credit(String entryId, Member member, long amount, String description) {
        // The ledger reference is the idempotency key for money: even if we crash after posting and
        // before saving the deposit, a retry sees the entry and doesn't post twice.
        String ref = "ach:" + entryId + ":credit";
        if (ledger.find(ref).isEmpty()) {
            ledger.post(member.accountId(), amount, description, ref);
        }
        credited.put(entryId, amount);
    }

    private Deposit save(JsonNode entry, Member member, long amount, DepositStatus status, String holdReason,
                         String returnCode) {
        Deposit d = new Deposit(text(entry, "id"), member == null ? null : member.id(), amount,
                text(entry, "company_name"), status, holdReason, returnCode);
        deposits.put(d.entryId(), d);
        return d;
    }

    private void update(Deposit d, DepositStatus status) {
        deposits.put(d.entryId(), new Deposit(d.entryId(), d.memberId(), d.amountCents(), d.companyName(), status,
                d.holdReason(), d.returnCode()));
    }

    // ------------------------------------------------------------------ the bank

    private JsonNode fetchPage(String cursor) {
        String path = "/v2/ach/events?limit=" + PAGE_LIMIT;
        if (cursor != null) {
            path += "&cursor=" + URLEncoder.encode(cursor, StandardCharsets.UTF_8);
        }
        HttpResponse resp = call("GET", path, null, null);
        if (resp.status() != 200) {
            throw new SyncException("listing events failed with HTTP " + resp.status());
        }
        return readJson(resp);
    }

    private void submitReturn(String entryId, String code) {
        // Stable key: a retry after a timeout replays the first attempt instead of returning twice.
        HttpResponse resp = call("POST", "/v2/ach/entries/" + entryId + "/returns",
                Map.of("reason_code", code), "return-" + entryId);
        if (resp.status() == 201) {
            return;
        }
        String error = readJson(resp).path("error").path("type").asText();
        if (resp.status() == 409 && "already_returned".equals(error)) {
            return;
        }
        // 422 (reversed meanwhile) or a 4xx bug: stop so the cursor doesn't move past this entry.
        // Production: after N failures, dead-letter the event and page someone (Nacha deadline).
        throw new SyncException("returning " + entryId + " failed with HTTP " + resp.status() + " " + error);
    }

    private HttpResponse call(String method, String path, Object body, String idempotencyKey) {
        Map<String, String> headers = new LinkedHashMap<>();
        headers.put("Authorization", "Bearer " + apiKey);
        byte[] data = null;
        if (body != null) {
            headers.put("Content-Type", "application/json");
            try {
                data = JSON.writeValueAsBytes(body);
            } catch (IOException e) {
                throw new IllegalStateException(e);
            }
        }
        if (idempotencyKey != null) {
            headers.put("Idempotency-Key", idempotencyKey);
        }
        String what = method + " " + path.split("\\?")[0];
        String last = "no attempts";
        for (int attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
            HttpResponse resp = null;
            try {
                resp = transport.request(method, path, headers, data, REQUEST_TIMEOUT);
            } catch (TransportTimeoutException e) {
                last = "timeout";
            }
            if (resp != null && resp.status() != 429 && resp.status() < 500) {
                return resp;
            }
            if (resp != null) {
                last = "HTTP " + resp.status();
            }
            if (attempt == MAX_ATTEMPTS) {
                break;
            }
            Duration delay = BASE_BACKOFF.multipliedBy(1L << (attempt - 1));
            if (resp != null && resp.status() == 429) {
                delay = max(delay, min(retryAfter(resp), MAX_RETRY_AFTER));
            }
            String reason = last;
            Duration d = delay;
            LOG.info(() -> what + " failed (" + reason + "), retrying in " + d.toMillis() + "ms");
            clock.sleep(delay);
        }
        throw new SyncException(what + " failed after " + MAX_ATTEMPTS + " attempts: " + last);
    }

    // ------------------------------------------------------------------ helpers

    /** "1234.56" -> 123456. BigDecimal, never double: 4.35 * 100 == 434.99999999999994. */
    static long parseAmount(String text) {
        if (text == null || !AMOUNT.matcher(text).matches()) {
            throw new IllegalArgumentException("bad ACH amount " + text);
        }
        return new BigDecimal(text).movePointRight(2).longValueExact();
    }

    /** First and last legal name both appear as whole words; case, punctuation, initials ignored. */
    static boolean namesMatch(String legalName, String receiverName) {
        List<String> legal = tokens(legalName);
        Set<String> receiver = new LinkedHashSet<>(tokens(receiverName));
        return legal.size() >= 2 && receiver.contains(legal.get(0)) && receiver.contains(legal.get(legal.size() - 1));
    }

    private static List<String> tokens(String name) {
        return Arrays.stream(name.toUpperCase(Locale.ROOT).replaceAll("[^A-Z]+", " ").trim().split(" "))
                .filter(t -> t.length() > 1)
                .toList();
    }

    private static Duration retryAfter(HttpResponse resp) {
        try {
            return Duration.ofSeconds(Long.parseLong(resp.header("Retry-After").trim()));
        } catch (RuntimeException e) {
            return Duration.ZERO;
        }
    }

    private static JsonNode readJson(HttpResponse resp) {
        try {
            return JSON.readTree(resp.body());
        } catch (IOException e) {
            throw new SyncException("bank sent invalid JSON (HTTP " + resp.status() + ")", e);
        }
    }

    private static String text(JsonNode node, String field) {
        return node.get(field).asText();
    }

    private static String mask(String accountNumber) {
        return "****" + accountNumber.substring(Math.max(0, accountNumber.length() - 4));
    }

    private static String usd(long cents) {
        return String.format(Locale.US, "$%,d.%02d", cents / 100, cents % 100);
    }

    private static Duration max(Duration a, Duration b) {
        return a.compareTo(b) >= 0 ? a : b;
    }

    private static Duration min(Duration a, Duration b) {
        return a.compareTo(b) <= 0 ? a : b;
    }
}
