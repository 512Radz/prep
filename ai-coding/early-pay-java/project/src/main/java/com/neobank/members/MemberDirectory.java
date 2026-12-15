package com.neobank.members;

import java.util.Map;
import java.util.Optional;
import java.util.concurrent.ConcurrentHashMap;

public class MemberDirectory {
    private final Map<String, Member> byId = new ConcurrentHashMap<>();
    private final Map<String, Member> byAccountNumber = new ConcurrentHashMap<>();

    public void add(Member member) {
        byId.put(member.id(), member);
        byAccountNumber.put(member.accountNumber(), member);
    }

    public Optional<Member> get(String memberId) {
        return Optional.ofNullable(byId.get(memberId));
    }

    public Optional<Member> byAccountNumber(String accountNumber) {
        return Optional.ofNullable(byAccountNumber.get(accountNumber));
    }
}
