package com.neobank.earlypay;

import com.neobank.bank.FakeCobaltBank;
import com.neobank.clock.FakeClock;
import com.neobank.ledger.Ledger;
import com.neobank.members.Member;
import com.neobank.members.MemberDirectory;
import com.neobank.notifications.Notifier;

/** Shared test setup: three members, a fake bank and the service under test. */
public class TestWorld {
    public static final String API_KEY = "sk_test_cobalt_7f3a";
    public static final String JANE_ACCT = "000123456789"; // Jane Doe: opted in
    public static final String SAM_ACCT = "000987654321"; // Samuel Okafor: opted out of Early Pay
    public static final String PAT_ACCT = "000555000111"; // Pat Lee: account closed
    public static final String NOBODY_ACCT = "000999999999"; // no such member
    public static final long JANE_START = 10_000; // $100.00

    public final FakeClock clock = new FakeClock();
    public final Ledger ledger;
    public final MemberDirectory members = new MemberDirectory();
    public final Notifier notifier = new Notifier();
    public final FakeCobaltBank bank;
    public final EarlyPayService service;

    public TestWorld() {
        this(new Ledger(), API_KEY);
    }

    /** Pass your own Ledger (e.g. one that fails on purpose) or a wrong API key. */
    public TestWorld(Ledger ledger, String apiKey) {
        this.ledger = ledger;
        ledger.openAccount("acct_jane", JANE_START);
        ledger.openAccount("acct_sam", 0);
        ledger.openAccount("acct_pat", 0);
        members.add(Member.open("jane", "Jane Doe", "acct_jane", JANE_ACCT));
        members.add(new Member("sam", "Samuel Okafor", "acct_sam", SAM_ACCT, "open", false));
        members.add(new Member("pat", "Pat Lee", "acct_pat", PAT_ACCT, "closed", true));
        bank = new FakeCobaltBank(API_KEY, clock);
        service = new EarlyPayService(ledger, members, notifier, bank, apiKey, clock);
    }

    /** A payroll deposit to Jane. Defaults: $1,500.00 from ACME CORP, receiver "JANE DOE". */
    public FakeCobaltBank.NewEntry jane() {
        return new FakeCobaltBank.NewEntry(JANE_ACCT, "JANE DOE");
    }

    public String payJane(String amount) {
        return bank.addEntry(jane().amount(amount));
    }

    public String payJane() {
        return payJane("1500.00");
    }

    public DepositStatus status(String entryId) {
        return service.getDeposit(entryId).status();
    }

    public long janeBalance() {
        return ledger.balance("acct_jane");
    }
}
