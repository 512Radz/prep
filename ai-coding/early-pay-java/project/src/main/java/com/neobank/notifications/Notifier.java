package com.neobank.notifications;

import java.util.ArrayList;
import java.util.List;

/** Push notifications to the mobile app. In tests this just records what was sent. */
public class Notifier {
    private final List<Notification> sent = new ArrayList<>();

    public synchronized void send(String memberId, String kind, String text) {
        sent.add(new Notification(memberId, kind, text));
    }

    public synchronized List<Notification> sent() {
        return List.copyOf(sent);
    }

    public synchronized List<Notification> ofKind(String kind) {
        return sent.stream().filter(n -> n.kind().equals(kind)).toList();
    }
}
