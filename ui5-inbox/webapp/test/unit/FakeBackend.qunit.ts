import FakeBackend from "com/agent/inbox/test/integration/FakeBackend";

/** The fake's decision refusals mirror agents/workflow_approval_routes.py and step_input.check_answer. */
async function decide(id: string, body: unknown): Promise<{ status: number; detail: unknown }> {
    const fake = new FakeBackend();
    fake.reset();
    fake.install();
    try {
        const raw = typeof body === "string" ? body : JSON.stringify(body);
        const response = await fetch(`backend/items/${id}/decision`, { method: "POST", body: raw });
        const json = await response.json() as { detail?: unknown };
        return { status: response.status, detail: json.detail };
    } finally {
        fake.restore();
    }
}

QUnit.module("FakeBackend: decision refusals");

QUnit.test("a body over 96 KB is a 413 with the server's text", async function (assert) {
    const answer = await decide("a1", JSON.stringify({ decision: "approve", note: "x".repeat(100 * 1024) }));
    assert.deepEqual(answer, { status: 413, detail: "The request body is larger than 96 KB" });
});

QUnit.test("a 20,000-character answer fits the body limit", async function (assert) {
    const answer = await decide("a2", { decision: "answer", answer: "\u{1F600}".repeat(20000) });
    assert.strictEqual(answer.status, 200, "four bytes a character still fits");
});

QUnit.test("a note with a control character other than line feed and tab", async function (assert) {
    assert.deepEqual(await decide("a1", { decision: "approve", note: "a\rb" }),
        { status: 422, detail: "note: must not hold control characters other than line feeds and tabs" });
    assert.strictEqual((await decide("a1", { decision: "approve", note: "a\nb\tc" })).status, 200, "line feed and tab pass");
});

QUnit.test("an answer: length, then edges, then control and format characters", async function (assert) {
    assert.deepEqual(await decide("a2", { decision: "answer", answer: "" }),
        { status: 422, detail: "answer: must be 1 to 20,000 characters" });
    assert.deepEqual(await decide("a2", { decision: "answer", answer: "x".repeat(20001) }),
        { status: 422, detail: "answer: must be 1 to 20,000 characters" });
    assert.deepEqual(await decide("a2", { decision: "answer", answer: 4711 }),
        { status: 422, detail: "answer: must be text" });
    assert.deepEqual(await decide("a2", { decision: "answer", answer: " 4711" }),
        { status: 422, detail: "answer: must not begin or end with whitespace" });
    assert.deepEqual(await decide("a2", { decision: "answer", answer: "47\u200B11" }),
        { status: 422, detail: "answer: must not hold control or format characters other than line feeds and tabs" });
});
