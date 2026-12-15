package com.neobank.earlypay;

import com.neobank.bank.Transport;
import com.neobank.clock.Clock;
import com.neobank.ledger.Ledger;
import com.neobank.members.MemberDirectory;
import com.neobank.notifications.Notifier;
import java.util.List;
import java.util.NoSuchElementException;

/**
 * Early Pay: credit members' paychecks as soon as the bank tells us they're coming.
 *
 * <p>THIS IS THE CLASS YOU IMPLEMENT. See README.md for the requirements and docs/cobalt_ach_api.md
 * for the bank's API. You may add classes, methods and fields, but keep the constructor and the
 * public methods below because the tests use them.
 */
public class EarlyPayService {
    private final Ledger ledger;
    private final MemberDirectory members;
    private final Notifier notifier;
    private final Transport transport;
    private final String apiKey;
    private final Clock clock;

    /**
     * @param transport how to reach Cobalt Bank; may throw
     *                  {@link com.neobank.bank.TransportTimeoutException}
     */
    public EarlyPayService(Ledger ledger, MemberDirectory members, Notifier notifier, Transport transport,
                           String apiKey, Clock clock) {
        this.ledger = ledger;
        this.members = members;
        this.notifier = notifier;
        this.transport = transport;
        this.apiKey = apiKey;
        this.clock = clock;
    }

    /** Pull every new event from the bank's feed and apply it. A scheduler calls this every minute. */
    public void sync() {
        throw new UnsupportedOperationException("TODO");
    }

    /** @throws NoSuchElementException if we've never seen this entry */
    public Deposit getDeposit(String entryId) {
        throw new UnsupportedOperationException("TODO");
    }

    /** This member's deposits, in the order we first saw them. */
    public List<Deposit> depositsFor(String memberId) {
        throw new UnsupportedOperationException("TODO");
    }
}
