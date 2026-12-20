import {
    LIMITS, checkAnswer, checkNote, contextOf, decisionBody, doneKey, kindKey, nextSelection, refusedField,
    statusKey, statusState, type InboxItemDetail
} from "com/agent/inbox/model/inbox";

QUnit.module("inbox: wording");

QUnit.test("the kind reads Approval or Input, anything else as an item", function (assert) {
    assert.strictEqual(kindKey("approval"), "kindApproval");
    assert.strictEqual(kindKey("input"), "kindInput");
    assert.strictEqual(kindKey("other"), "kindUnknown");
    assert.strictEqual(kindKey(undefined), "kindUnknown");
});

QUnit.test("an answered input reads Answered, a declined one Declined", function (assert) {
    assert.strictEqual(statusKey("waiting", "approval"), "statusWaiting");
    assert.strictEqual(statusKey("approved", "approval"), "statusApproved");
    assert.strictEqual(statusKey("rejected", "approval"), "statusRejected");
    assert.strictEqual(statusKey("approved", "input"), "statusAnswered");
    assert.strictEqual(statusKey("rejected", "input"), "statusDeclined");
    assert.strictEqual(statusKey("expired", "input"), "statusExpired");
    assert.strictEqual(statusKey("expired", "approval"), "statusExpired");
    assert.strictEqual(statusKey("weird", "approval"), "statusUnknown");
});

QUnit.test("the status colours", function (assert) {
    assert.strictEqual(statusState("waiting"), "Information");
    assert.strictEqual(statusState("approved"), "Success");
    assert.strictEqual(statusState("rejected"), "Error");
    assert.strictEqual(statusState("expired"), "Warning");
    assert.strictEqual(statusState("weird"), "None");
});

QUnit.test("the toast after a decision", function (assert) {
    assert.strictEqual(doneKey("approve", "approval"), "doneApproved");
    assert.strictEqual(doneKey("reject", "approval"), "doneRejected");
    assert.strictEqual(doneKey("answer", "input"), "doneAnswered");
    assert.strictEqual(doneKey("reject", "input"), "doneDeclined");
});

QUnit.module("inbox: checks");

QUnit.test("a blank note is no note; the note counts code points", function (assert) {
    assert.strictEqual(checkNote(""), "");
    assert.strictEqual(checkNote("   \n"), "");
    assert.strictEqual(checkNote(undefined), "");
    assert.strictEqual(checkNote("a".repeat(LIMITS.note)), "");
    assert.strictEqual(checkNote("a".repeat(LIMITS.note + 1)), "noteTooLong");
    // 2,000 emoji are 4,000 UTF-16 units but 2,000 characters for the server.
    assert.strictEqual(checkNote("\u{1F600}".repeat(LIMITS.note)), "");
    assert.strictEqual(checkNote("line one\nline two\ttab"), "");
    assert.strictEqual(checkNote("carriage\rreturn"), "noteControl");
    assert.strictEqual(checkNote("nul\u0000"), "noteControl");
    assert.strictEqual(checkNote("lone \uD800 surrogate"), "noteControl");
});

QUnit.test("the answer is trimmed before it is checked", function (assert) {
    assert.strictEqual(checkAnswer(""), "answerEmpty");
    assert.strictEqual(checkAnswer("  \n "), "answerEmpty");
    assert.strictEqual(checkAnswer(undefined), "answerEmpty");
    assert.strictEqual(checkAnswer("  4711  "), "");
    assert.strictEqual(checkAnswer(" " + "a".repeat(LIMITS.answer) + " "), "", "edge whitespace does not count");
    assert.strictEqual(checkAnswer("a".repeat(LIMITS.answer + 1)), "answerTooLong");
    assert.strictEqual(checkAnswer("zero\u200Bwidth"), "answerControl", "a format character is refused");
    assert.strictEqual(checkAnswer("line\u2028separator"), "answerControl");
    assert.strictEqual(checkAnswer("tab\tand\nfeed"), "");
});

QUnit.test("the body is exactly decision, note when given, answer only with answer", function (assert) {
    assert.deepEqual(decisionBody("approve", { note: "", answer: "x" }), { decision: "approve" });
    assert.deepEqual(decisionBody("approve", { note: "  " }), { decision: "approve" });
    assert.deepEqual(decisionBody("reject", { note: " fine " }), { decision: "reject", note: " fine " }, "the note goes as typed");
    assert.deepEqual(decisionBody("answer", { note: "", answer: "  4711 \n" }), { decision: "answer", answer: "4711" });
    assert.deepEqual(decisionBody("answer", { note: "n", answer: "a" }), { decision: "answer", note: "n", answer: "a" });
});

QUnit.test("a 422 names the field it refused", function (assert) {
    assert.strictEqual(refusedField("note: must be at most 2,000 characters"), "note");
    assert.strictEqual(refusedField("answer: must be 1 to 20,000 characters"), "answer");
    assert.strictEqual(refusedField("An input step takes the decision answer or reject"), null);
    assert.strictEqual(refusedField(""), null);
});

QUnit.module("inbox: the text block");

function detail(over: Partial<InboxItemDetail>): InboxItemDetail {
    return {
        id: "a", kind: "approval", title: "T", workflow_name: "W", item_title: null, status: "waiting",
        created_at: "2026-12-19T08:00:00+00:00", expires_at: null, decided_by: null, decided_at: null,
        resume_status: null, text: "", question: null, note: null, answer: null, ...over
    };
}

QUnit.test("an approval shows its whole text", function (assert) {
    assert.strictEqual(contextOf(detail({ text: "## From draft\nbody" })), "## From draft\nbody");
});

QUnit.test("an input shows what came after its question", function (assert) {
    const item = detail({ kind: "input", question: "Which cost centre?", text: "Which cost centre?\n\n## From step\nrows" });
    assert.strictEqual(contextOf(item), "## From step\nrows");
    assert.strictEqual(contextOf(detail({ kind: "input", question: "Q?", text: "Q?" })), "", "nothing received");
    assert.strictEqual(contextOf(detail({ kind: "input", question: null, text: "plain" })), "plain");
});

QUnit.module("inbox: the next item");

QUnit.test("after a decision the item that followed is selected", function (assert) {
    assert.strictEqual(nextSelection(["a", "b", "c"], "b", ["a", "c"]), "c");
    assert.strictEqual(nextSelection(["a", "b", "c"], "c", ["a", "b"]), "b", "the last one: the one before");
    assert.strictEqual(nextSelection(["a", "b", "c"], "a", ["b", "c", "d"]), "b");
    assert.strictEqual(nextSelection(["a"], "a", []), null, "nothing left");
    assert.strictEqual(nextSelection(["a", "b"], "b", ["a", "b"]), "a", "the decided one is never selected again");
    assert.strictEqual(nextSelection([], "x", ["a", "b"]), "a", "an item not in the list: the first");
});
