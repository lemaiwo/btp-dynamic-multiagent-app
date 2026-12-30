import { chatUrl } from "com/agent/admin/model/chatLink";

QUnit.module("chatLink: the web chat's address");

QUnit.test("the root path of the page's own origin", function (assert) {
    assert.strictEqual(chatUrl("https://agents.example.test"), "https://agents.example.test/");
    assert.strictEqual(chatUrl("http://localhost:8080"), "http://localhost:8080/");
});

QUnit.test("an origin with a trailing slash gets no second one", function (assert) {
    assert.strictEqual(chatUrl("https://agents.example.test/"), "https://agents.example.test/");
});
