# Early Pay service (Java 17, Maven)

A small slice of a neobank backend. The task brief is in `README.md`; the sponsor bank's API
contract is in `docs/cobalt_ach_api.md`. Read both before changing code.

## Commands

```bash
./mvnw -q test                                   # all tests (Maven is downloaded on first run)
./mvnw -q test -Dtest='EarlyPayTest$Part1*'      # one part of the feature
./mvnw -q test -Dtest=StatementsTest             # the warm-up bug
```

Use `mvn` instead of `./mvnw` if Maven 3.9+ is installed.

## Layout

```
src/main/java/com/neobank/
  ledger/         Ledger, Entry: accounts and balances, money is long cents
  members/        Member, MemberDirectory
  notifications/  Notifier (records pushes in tests)
  statements/     Statements.formatUsd
  clock/          Clock, FakeClock (sleep is instant in tests)
  bank/           Transport, HttpResponse, FakeCobaltBank   <- the bank: read-only
  earlypay/       EarlyPayService (the feature), Deposit, DepositStatus, SyncException
src/test/java/com/neobank/...  JUnit 5 tests; TestWorld builds the fixtures
```

## Rules

- Do not edit anything in `bank/`. `FakeCobaltBank` stands in for the real bank; production code
  talks to it only through `Transport.request(...)` and never calls its test-control methods.
- Do not change existing tests to make them pass. Add new tests next to them instead.
- Keep the public constructor and methods of `EarlyPayService` and the `Deposit`/`DepositStatus`
  types: the tests depend on them.
- Jackson (`com.fasterxml.jackson.databind`) is available for JSON. Add no other dependencies.
- Logging: `java.util.logging`.

## Working style

This is a timed, AI-assisted interview exercise. Work in small steps, run the relevant tests after
each change, and explain what changed and why in a sentence or two. When the brief is ambiguous,
say which reading you chose.
