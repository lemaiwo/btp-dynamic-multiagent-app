import { agentRunHint, hasSlug, redirectUri } from "com/agent/admin/controller/agent/endpointHints";

const RUN_HINT = "The scheduler posts to POST /api/agents/{0}/run.";

QUnit.module("endpointHints: the OAuth redirect URI");

QUnit.test("the public base URL when the server names one", function (assert) {
    assert.strictEqual(redirectUri("https://app.example.test", "https://admin.example.test"),
        "https://app.example.test/oauth/callback");
    assert.strictEqual(redirectUri("https://app.example.test/", "https://admin.example.test"),
        "https://app.example.test/oauth/callback", "a trailing slash is not doubled");
});

QUnit.test("else the address this page runs on", function (assert) {
    assert.strictEqual(redirectUri("", "https://admin.example.test"), "https://admin.example.test/oauth/callback");
    assert.strictEqual(redirectUri("  ", "https://admin.example.test"), "https://admin.example.test/oauth/callback");
    assert.strictEqual(redirectUri(undefined, "http://localhost:8080"), "http://localhost:8080/oauth/callback");
    assert.strictEqual(redirectUri(null, "http://localhost:8080"), "http://localhost:8080/oauth/callback");
});

QUnit.module("endpointHints: the scheduler endpoint of the agent");

QUnit.test("the slug typed, trimmed", function (assert) {
    assert.strictEqual(agentRunHint(RUN_HINT, "daily-check"), "The scheduler posts to POST /api/agents/daily-check/run.");
    assert.strictEqual(agentRunHint(RUN_HINT, "  daily-check "), "The scheduler posts to POST /api/agents/daily-check/run.");
    assert.strictEqual(hasSlug("daily-check"), true);
});

QUnit.test("no slug: no hint, and the line is hidden", function (assert) {
    assert.strictEqual(agentRunHint(RUN_HINT, ""), "");
    assert.strictEqual(agentRunHint(RUN_HINT, "   "), "");
    assert.strictEqual(agentRunHint(RUN_HINT, null), "");
    assert.strictEqual(hasSlug(""), false);
    assert.strictEqual(hasSlug("  "), false);
    assert.strictEqual(hasSlug(undefined), false);
});

QUnit.test("the slug goes in as a value, never as a pattern", function (assert) {
    assert.strictEqual(agentRunHint(RUN_HINT, "a$&b"), "The scheduler posts to POST /api/agents/a$&b/run.");
    assert.strictEqual(agentRunHint(undefined, "a"), "", "no text from the bundle: nothing");
});
