import {
    ANSWER_MAX, NOTE_MAX, answerProblem, approvalStatusState, canDecide, decidedText, deciderText, decisionBody, isInput,
    isRunLive, itemLabel, kindTextKey, noteProblem, statusTextKey
} from "com/agent/admin/model/workflowApprovals";

QUnit.module("workflowApprovals: the decision note");

QUnit.test("an empty note is no note, and a note goes as typed", function (assert) {
    assert.deepEqual(decisionBody("approve", ""), { decision: "approve" }, "no note key for an empty note");
    assert.deepEqual(decisionBody("reject", undefined), { decision: "reject" });
    assert.deepEqual(decisionBody("reject", null), { decision: "reject" });
    assert.deepEqual(
        decisionBody("approve", "  Checked with finance.\n\tOK to book.  "),
        { decision: "approve", note: "  Checked with finance.\n\tOK to book.  " },
        "nothing trimmed: the server stores the note as given"
    );
});

QUnit.test("the note rules are the server's: 2,000 characters, line feeds and tabs only", function (assert) {
    assert.strictEqual(noteProblem(""), "");
    assert.strictEqual(noteProblem(undefined), "");
    assert.strictEqual(noteProblem("Line one\nline two\ttabbed"), "", "line feed and tab are allowed");
    assert.strictEqual(noteProblem("x".repeat(NOTE_MAX)), "", "exactly 2,000 is allowed");
    assert.strictEqual(noteProblem("x".repeat(NOTE_MAX + 1)), "approvalNoteTooLong");
    assert.strictEqual(
        noteProblem("\u{1F600}".repeat(NOTE_MAX)), "",
        "counted in code points, as Python counts them: 2,000 emoji are 2,000 characters"
    );
    assert.strictEqual(noteProblem("a\rb"), "approvalNoteControl", "a carriage return is refused");
    assert.strictEqual(noteProblem("a\u0000b"), "approvalNoteControl", "NUL is refused");
    assert.strictEqual(noteProblem("a\u007fb"), "approvalNoteControl", "DEL is refused");
    assert.strictEqual(noteProblem("a\ud800b"), "approvalNoteControl", "a lone surrogate is refused");
    assert.strictEqual(noteProblem("a\u200bb"), "", "a format character is not a control character: the server takes it");
});

QUnit.module("workflowApprovals: the run detail");

QUnit.test("only a waiting approval takes a decision", function (assert) {
    assert.ok(canDecide({ status: "waiting" }));
    assert.notOk(canDecide({ status: "approved" }));
    assert.notOk(canDecide({ status: "rejected" }));
    assert.notOk(canDecide({ status: "expired" }));
    assert.notOk(canDecide(undefined));
});

QUnit.test("each approval status has its colour; an unknown one stays neutral", function (assert) {
    assert.strictEqual(approvalStatusState("waiting"), "Information");
    assert.strictEqual(approvalStatusState("approved"), "Success");
    assert.strictEqual(approvalStatusState("rejected"), "Warning");
    assert.strictEqual(approvalStatusState("expired"), "Warning");
    assert.strictEqual(approvalStatusState("bogus"), "None");
    assert.strictEqual(approvalStatusState(null), "None");
});

QUnit.test("the item of an approval: its title, else its key; null on the main line", function (assert) {
    const items = [
        { id: "item-1", title: "Invoice 4711", item_key: "msg-1" },
        { id: "item-2", title: "", item_key: "msg-2" }
    ];
    assert.strictEqual(itemLabel({ item_run_id: null }, items), null, "main line");
    assert.strictEqual(itemLabel({ item_run_id: "item-1" }, items), "Invoice 4711");
    assert.strictEqual(itemLabel({ item_run_id: "item-2" }, items), "msg-2", "no title: the key");
    assert.strictEqual(
        itemLabel({ item_run_id: "gone", item_title: "From the list" }, items), "From the list",
        "an item the run detail does not list: the title the approval carries"
    );
    assert.strictEqual(itemLabel({ item_run_id: "gone" }, items), "");
});

QUnit.test("a waiting run is polled only while an approved continuation runs", function (assert) {
    assert.ok(isRunLive("running", []), "a running run is live");
    assert.notOk(isRunLive("waiting", []), "a waiting run alone is not polled: a decision may take days");
    assert.notOk(isRunLive("waiting", [{ resume_status: null }, { resume_status: "finished" }]));
    assert.ok(isRunLive("waiting", [{ resume_status: "running" }]), "the continuation is running");
    assert.notOk(isRunLive("success", undefined));
});

QUnit.module("workflowApprovals: the decided text");

QUnit.test("who decided and when, or when it expired, or nothing while it waits", function (assert) {
    assert.deepEqual(
        decidedText({ status: "approved", decided_by: "a@example.com", decided_at: "2026-12-19T09:00:00Z", expires_at: "x" }),
        { key: "approvalDecidedBy", by: "a@example.com", name: null, at: "2026-12-19T09:00:00Z" }
    );
    assert.deepEqual(
        decidedText({ status: "rejected", decided_by: "b@example.com", decided_at: "2026-12-19T10:00:00Z", expires_at: "x" }),
        { key: "approvalDecidedBy", by: "b@example.com", name: null, at: "2026-12-19T10:00:00Z" }
    );
    assert.deepEqual(
        decidedText({ status: "expired", decided_by: null, decided_at: "2026-12-26T08:01:00Z", expires_at: "2026-12-26T08:00:00Z" }),
        { key: "approvalExpiredOn", at: "2026-12-26T08:01:00Z" },
        "an expired approval has a date but nobody who decided"
    );
    assert.deepEqual(
        decidedText({ status: "expired", decided_by: null, decided_at: null, expires_at: "2026-12-26T08:00:00Z" }),
        { key: "approvalExpiredOn", at: "2026-12-26T08:00:00Z" },
        "without a decided_at the expiry date stands in"
    );
    assert.strictEqual(
        decidedText({ status: "waiting", decided_by: null, decided_at: null, expires_at: "2026-12-26T08:00:00Z" }), null
    );
});

QUnit.test("the decider's name goes with the user id when one is stored", function (assert) {
    const decided = { status: "approved" as const, decided_by: "a@example.com", decided_at: "2026-12-19T09:00:00Z", expires_at: null };
    const nameOf = (line: ReturnType<typeof decidedText>): string | null =>
        line?.key === "approvalDecidedBy" ? line.name : "not a decision";
    assert.deepEqual(decidedText({ ...decided, decided_by_name: "Ann Peeters" }),
        { key: "approvalDecidedBy", by: "a@example.com", name: "Ann Peeters", at: "2026-12-19T09:00:00Z" });
    assert.strictEqual(nameOf(decidedText({ ...decided, decided_by_name: null })), null,
        "no name stored (before 2.63.0, a token without a name)");
    assert.strictEqual(nameOf(decidedText({ ...decided, decided_by_name: "   " })), null,
        "a blank name is no name");
    assert.strictEqual(nameOf(decidedText({ ...decided, decided_by_name: 7 as unknown as string })), null,
        "not text: no name");
    assert.strictEqual(nameOf(decidedText({ ...decided, decided_by_name: " Ann Peeters " })), "Ann Peeters", "trimmed");
    assert.deepEqual(
        decidedText({ status: "expired", decided_by: null, decided_by_name: null, decided_at: "2026-12-26T08:01:00Z", expires_at: null }),
        { key: "approvalExpiredOn", at: "2026-12-26T08:01:00Z" }, "an expiry names nobody"
    );
});

QUnit.test("the decider as shown: Name (user id), else the user id", function (assert) {
    const text = (key: string, args?: string[]): string => `${key}:${(args ?? []).join("|")}`;
    assert.strictEqual(deciderText("a@example.com", "Ann Peeters", text), "approvalDeciderNamed:Ann Peeters|a@example.com");
    assert.strictEqual(deciderText("a@example.com", null, text), "a@example.com");
});

QUnit.module("workflowApprovals: input steps");

QUnit.test("the kind: approval or input; an item without one is an approval", function (assert) {
    assert.ok(isInput({ kind: "input" }));
    assert.notOk(isInput({ kind: "approval" }));
    assert.notOk(isInput({}), "an older answer without kind");
    assert.notOk(isInput(undefined));
    assert.strictEqual(kindTextKey("input"), "approvalKindInput");
    assert.strictEqual(kindTextKey("approval"), "approvalKindApproval");
    assert.strictEqual(kindTextKey(undefined), "approvalKindApproval");
    assert.strictEqual(kindTextKey("bogus"), "approvalKindApproval");
});

QUnit.test("an answer goes as typed with the decision answer; the other decisions carry none", function (assert) {
    assert.deepEqual(
        decisionBody("answer", "", "4711\n\tcost centre"),
        { decision: "answer", answer: "4711\n\tcost centre" },
        "exactly decision and answer"
    );
    assert.deepEqual(
        decisionBody("answer", "Asked finance.", "4711"),
        { decision: "answer", note: "Asked finance.", answer: "4711" }
    );
    assert.deepEqual(decisionBody("reject", "", "typed but declined"), { decision: "reject" }, "a decline sends no answer");
    assert.deepEqual(decisionBody("approve", "ok", "x"), { decision: "approve", note: "ok" });
});

QUnit.test("the answer rules are the server's check_answer", function (assert) {
    assert.strictEqual(answerProblem("4711"), "");
    assert.strictEqual(answerProblem("Line one\nline two\ttabbed"), "", "line feed and tab are allowed");
    assert.strictEqual(answerProblem("x".repeat(ANSWER_MAX)), "", "exactly 20,000 is allowed");
    assert.strictEqual(answerProblem("\u{1F600}".repeat(ANSWER_MAX)), "", "counted in code points");
    assert.strictEqual(answerProblem(""), "inputAnswerRequired");
    assert.strictEqual(answerProblem(undefined), "inputAnswerRequired");
    assert.strictEqual(answerProblem(null), "inputAnswerRequired");
    assert.strictEqual(answerProblem("x".repeat(ANSWER_MAX + 1)), "inputAnswerTooLong");
    assert.strictEqual(answerProblem(" 4711"), "inputAnswerEdge", "a leading space is refused, never trimmed");
    assert.strictEqual(answerProblem("4711\n"), "inputAnswerEdge", "a trailing line feed too");
    ["a\rb", "a\u0000b", "a\u007fb", "a\ud800b", "a\u200bb", "a\u202eb", "a\u2028b", "a\u2029b"].forEach((answer) => {
        assert.strictEqual(answerProblem(answer), "inputAnswerControl", JSON.stringify(answer));
    });
    assert.strictEqual(answerProblem(" ".repeat(ANSWER_MAX + 1)), "inputAnswerTooLong", "length is judged first, as the server does");
});

QUnit.test("an input item reads Answered / Declined; everything else keeps its status", function (assert) {
    assert.strictEqual(statusTextKey("approved", "input"), "approvalStatusAnswered");
    assert.strictEqual(statusTextKey("rejected", "input"), "approvalStatusDeclined");
    assert.strictEqual(statusTextKey("waiting", "input"), null, "waiting as before");
    assert.strictEqual(statusTextKey("expired", "input"), null, "expired as before");
    assert.strictEqual(statusTextKey("approved", "approval"), null, "an approval reads as before");
    assert.strictEqual(statusTextKey("rejected", "approval"), null);
    assert.strictEqual(statusTextKey("approved", undefined), null, "no kind: an approval");
});
