import {
    LIMITS, checkAnswer, checkNote, contextOf, decisionBody, decisionFailure, doneKey, kindKey, nextSelection,
    refusedField, statusKey, statusState, wherePhrase, type InboxItemDetail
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

QUnit.module("inbox: a refused decision");

QUnit.test("a 401 is the expired session, for the app shell", function (assert) {
    assert.deepEqual(decisionFailure(401, ""), { action: "session" });
});

QUnit.test("a 409 or 404 is shown with the server's text, then the item is read again", function (assert) {
    assert.deepEqual(decisionFailure(409, "This approval was already decided."),
        { action: "reread", text: "This approval was already decided." });
    assert.deepEqual(decisionFailure(404, "Approval not found"), { action: "reread", text: "Approval not found" });
});

QUnit.test("a 422 that names a field goes to that field", function (assert) {
    assert.deepEqual(decisionFailure(422, "note: must be at most 2,000 characters"),
        { action: "field", field: "note", text: "note: must be at most 2,000 characters" });
    assert.deepEqual(decisionFailure(422, "answer: must not contain control characters"),
        { action: "field", field: "answer", text: "answer: must not contain control characters" });
});

QUnit.test("a 403 of a decision is a form error with the server's text, not the role message", function (assert) {
    assert.deepEqual(decisionFailure(403, "Cross-site request refused"),
        { action: "form", text: "Cross-site request refused" });
});

QUnit.test("a 413 and a 422 of the whole decision show the server's text in the form", function (assert) {
    assert.deepEqual(decisionFailure(413, "The request body is larger than 64 KB"),
        { action: "form", text: "The request body is larger than 64 KB" });
    assert.deepEqual(decisionFailure(422, "The body must hold decision and nothing else"),
        { action: "form", text: "The body must hold decision and nothing else" });
});

QUnit.test("no server text: the form says the decision could not be sent", function (assert) {
    assert.deepEqual(decisionFailure(0, ""), { action: "form", text: "" });
    assert.deepEqual(decisionFailure(500, ""), { action: "form", text: "" });
    assert.deepEqual(decisionFailure(403, ""), { action: "form", text: "" });
});

QUnit.module("inbox: where an item comes from");

QUnit.test("workflow and item, or the main line", function (assert) {
    assert.deepEqual(wherePhrase("Invoice run", "Batch 7"), { key: "whereText", args: ["Invoice run", "Batch 7"] });
    assert.deepEqual(wherePhrase("Onboarding", null), { key: "whereMainLine", args: ["Onboarding"] });
});

QUnit.test("no workflow: never a dangling \" \u00b7 Main line\"", function (assert) {
    assert.deepEqual(wherePhrase(null, "Batch 7"), { key: "plainText", args: ["Batch 7"] });
    assert.strictEqual(wherePhrase(null, null), null);
    assert.strictEqual(wherePhrase("", ""), null);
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
