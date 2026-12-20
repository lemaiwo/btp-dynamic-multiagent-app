import InboxService, { InboxError } from "com/agent/inbox/service/InboxService";

interface Call { url: string; init: RequestInit }

let calls: Call[] = [];
let answer: () => Response = () => json(200, {});
let original: typeof fetch;

function json(status: number, body: unknown): Response {
    return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

const header = (c: Call, name: string): string | null => new Headers(c.init.headers).get(name);

QUnit.module("InboxService", {
    beforeEach: function () {
        calls = [];
        answer = () => json(200, {});
        original = window.fetch;
        window.fetch = ((url: string, init: RequestInit) => {
            calls.push({ url: String(url), init });
            return Promise.resolve(answer());
        }) as unknown as typeof fetch;
    },
    afterEach: function () {
        window.fetch = original;
    }
});

QUnit.test("every call is relative to backend/ and marked as AJAX", async function (assert) {
    const service = new InboxService();
    answer = () => json(200, []);
    await service.listItems("decided");
    await service.getItem("ab-12");
    await service.getCount();
    await service.getMe();
    answer = () => json(200, { id: "ab-12" });
    await service.decide("ab-12", { decision: "approve" });
    assert.deepEqual(calls.map((c) => c.url), [
        "backend/items?status=decided", "backend/items/ab-12", "backend/count", "backend/me", "backend/items/ab-12/decision"
    ]);
    calls.forEach((c) => {
        assert.strictEqual(header(c, "X-Requested-With"), "XMLHttpRequest", `${c.url} carries X-Requested-With`);
        assert.strictEqual(c.init.redirect, "manual", `${c.url} follows no redirect`);
        assert.strictEqual(c.init.credentials, "same-origin");
    });
    const post = calls[4];
    assert.strictEqual(post.init.method, "POST");
    assert.strictEqual(post.init.body, JSON.stringify({ decision: "approve" }));
    assert.strictEqual(header(post, "Content-Type"), "application/json");
    assert.strictEqual(header(post, "X-CSRF-Token"), null, "no CSRF token: the route has csrfProtection off");
});

QUnit.test("an id goes into the path encoded", async function (assert) {
    answer = () => json(200, {});
    await new InboxService().getItem("a/b?c");
    assert.strictEqual(calls[0].url, "backend/items/a%2Fb%3Fc");
});

QUnit.test("a refusal carries the status and the server's text", async function (assert) {
    answer = () => json(409, { detail: "This approval was already decided." });
    try {
        await new InboxService().decide("x", { decision: "approve" });
        assert.ok(false, "should throw");
    } catch (e) {
        assert.ok(e instanceof InboxError);
        const err = e as InboxError;
        assert.strictEqual(err.status, 409);
        assert.strictEqual(err.detail, "This approval was already decided.");
        assert.notOk(err.isAuth);
    }
});

QUnit.test("a 422 list of field errors is read as its messages", async function (assert) {
    answer = () => json(422, { detail: [{ loc: ["body", "x"], msg: "Field required", type: "missing" }] });
    try {
        await new InboxService().listItems("waiting");
        assert.ok(false);
    } catch (e) {
        assert.strictEqual((e as InboxError).detail, "Field required");
    }
});

QUnit.test("401 and 403 are auth errors; a redirect or an HTML page is an expired session", async function (assert) {
    const service = new InboxService();
    const cases: [() => Response, number, boolean][] = [
        [() => json(401, { detail: "Missing bearer token" }), 401, false],
        [() => json(403, { detail: "Approver scope required" }), 403, false],
        [() => new Response("", { status: 302, headers: { Location: "https://idp/" } }), 401, true],
        [() => new Response("<html>login</html>", { status: 200, headers: { "Content-Type": "text/html" } }), 401, true]
    ];
    for (const [make, status, expired] of cases) {
        answer = make;
        try {
            await service.getCount();
            assert.ok(false, "should throw");
        } catch (e) {
            const err = e as InboxError;
            assert.strictEqual(err.status, status, `status ${status}`);
            assert.ok(err.isAuth, "an auth error");
            assert.strictEqual(err.sessionExpired, status === 401, "401 reads as an expired session");
            assert.strictEqual(err.code === "session_expired", expired);
        }
    }
});

QUnit.test("a network failure is status 0", async function (assert) {
    window.fetch = (() => Promise.reject(new TypeError("Failed to fetch"))) as unknown as typeof fetch;
    try {
        await new InboxService().getCount();
        assert.ok(false);
    } catch (e) {
        assert.strictEqual((e as InboxError).status, 0);
        assert.notOk((e as InboxError).isAuth);
    }
});
