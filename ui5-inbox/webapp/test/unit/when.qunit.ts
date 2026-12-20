import { decidedPhrase, deciderPhrase, expiresPhrase, waitingPhrase, whenPhrase } from "com/agent/inbox/model/when";

// Local times, so the tests hold in every time zone.
const NOW = new Date(2026, 11, 19, 10, 30);
const iso = (y: number, m: number, d: number, h: number, min: number): string => new Date(y, m, d, h, min).toISOString();

QUnit.module("when");

QUnit.test("today, tomorrow and yesterday say the local time", function (assert) {
    assert.deepEqual(whenPhrase(iso(2026, 11, 19, 9, 5), NOW), { key: "whenToday", args: ["09:05"] });
    assert.deepEqual(whenPhrase(iso(2026, 11, 20, 18, 0), NOW), { key: "whenTomorrow", args: ["18:00"] });
    assert.deepEqual(whenPhrase(iso(2026, 11, 18, 23, 59), NOW), { key: "whenYesterday", args: ["23:59"] });
});

QUnit.test("another day names the day, the year only when it differs", function (assert) {
    assert.deepEqual(whenPhrase(iso(2026, 11, 12, 7, 0), NOW), { key: "whenOtherDay", args: ["Sat 12 Dec", "07:00"] });
    assert.deepEqual(whenPhrase(iso(2025, 0, 2, 7, 0), NOW), { key: "whenOtherDay", args: ["Thu 2 Jan 2025", "07:00"] });
});

QUnit.test("no or an unreadable time is no phrase", function (assert) {
    assert.strictEqual(whenPhrase(null, NOW), null);
    assert.strictEqual(whenPhrase("", NOW), null);
    assert.strictEqual(whenPhrase("not a date", NOW), null);
});

QUnit.test("waiting since and expires", function (assert) {
    const created = iso(2026, 11, 19, 9, 5);
    assert.deepEqual(waitingPhrase({ created_at: created }, NOW),
        { key: "waitingSince", args: [{ key: "whenToday", args: ["09:05"] }] });
    assert.deepEqual(expiresPhrase({ expires_at: null }, NOW), { key: "doesNotExpire", args: [] });
    assert.deepEqual(expiresPhrase({ expires_at: iso(2026, 11, 20, 9, 0) }, NOW),
        { key: "expiresWhen", args: [{ key: "whenTomorrow", args: ["09:00"] }] });
    assert.deepEqual(expiresPhrase({ expires_at: iso(2026, 11, 19, 9, 0) }, NOW),
        { key: "expiredWhen", args: [{ key: "whenToday", args: ["09:00"] }] });
});

QUnit.test("decided: the status, by whom when known, when", function (assert) {
    const at = iso(2026, 11, 19, 10, 0);
    assert.deepEqual(decidedPhrase({ status: "approved", kind: "input", decided_by: "ann@example.com", decided_at: at }, NOW), {
        key: "decidedByWhen",
        args: [{ key: "statusAnswered", args: [] }, "ann@example.com", { key: "whenToday", args: ["10:00"] }]
    });
    assert.deepEqual(decidedPhrase({ status: "expired", kind: "approval", decided_by: null, decided_at: at }, NOW), {
        key: "decidedWhen", args: [{ key: "statusExpired", args: [] }, { key: "whenToday", args: ["10:00"] }]
    });
    assert.deepEqual(decidedPhrase({ status: "rejected", kind: "approval", decided_by: "", decided_at: null }, NOW), {
        key: "statusRejected", args: []
    });
});

QUnit.test("the decider: name and user id when a name is stored, else the user id", function (assert) {
    assert.deepEqual(deciderPhrase("ann@example.com", "Ann Peeters"),
        { key: "deciderNamed", args: ["Ann Peeters", "ann@example.com"] }, "Name (user id)");
    assert.strictEqual(deciderPhrase("bob@example.com", null), "bob@example.com", "no name: the user id alone");
    assert.strictEqual(deciderPhrase("bob@example.com", undefined), "bob@example.com", "an answer without the key");
    assert.strictEqual(deciderPhrase("bob@example.com", "  "), "bob@example.com", "a blank name is no name");
    assert.strictEqual(deciderPhrase("bob@example.com", 42 as unknown as string), "bob@example.com", "not text: no name");
    assert.strictEqual(deciderPhrase(null, "Ann Peeters"), "Ann Peeters", "a name without a user id: the name");
    assert.strictEqual(deciderPhrase(null, null), "", "nobody (an expiry)");
    assert.strictEqual(deciderPhrase("", null), "");
});

QUnit.test("decided: the decider's name goes with the user id", function (assert) {
    const at = iso(2026, 11, 19, 10, 0);
    assert.deepEqual(decidedPhrase({
        status: "rejected", kind: "approval", decided_by: "ann@example.com", decided_by_name: "Ann Peeters", decided_at: at
    }, NOW), {
        key: "decidedByWhen",
        args: [{ key: "statusRejected", args: [] }, { key: "deciderNamed", args: ["Ann Peeters", "ann@example.com"] },
            { key: "whenToday", args: ["10:00"] }]
    });
    assert.deepEqual(decidedPhrase({
        status: "approved", kind: "approval", decided_by: "ann@example.com", decided_by_name: "Ann Peeters", decided_at: null
    }, NOW), {
        key: "decidedBy",
        args: [{ key: "statusApproved", args: [] }, { key: "deciderNamed", args: ["Ann Peeters", "ann@example.com"] }]
    });
});
