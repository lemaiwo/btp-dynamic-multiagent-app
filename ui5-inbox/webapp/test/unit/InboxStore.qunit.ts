import InboxStore from "com/agent/inbox/model/InboxStore";
import { InboxError } from "com/agent/inbox/service/InboxService";
import type InboxService from "com/agent/inbox/service/InboxService";
import type { InboxItem } from "com/agent/inbox/model/inbox";

function item(id: string, status = "waiting"): InboxItem {
    return {
        id, kind: "approval", title: `T ${id}`, workflow_name: "W", item_title: null, status,
        created_at: "2026-12-19T08:00:00+00:00", expires_at: null, decided_by: null, decided_at: null, resume_status: null
    };
}

/** A service double: answers what the test puts in, records the status asked for. */
class FakeService {
    public items: Record<string, InboxItem[]> = { waiting: [item("a"), item("b")], decided: [item("c", "approved")] };
    public count = 2;
    public asked: string[] = [];
    public fail?: InboxError;
    public listItems(status: string): Promise<InboxItem[]> {
        this.asked.push(status);
        return this.fail ? Promise.reject(this.fail) : Promise.resolve(this.items[status] ?? []);
    }
    public getCount(): Promise<{ waiting: number }> {
        return this.fail ? Promise.reject(this.fail) : Promise.resolve({ waiting: this.count });
    }
}

function store(service: FakeService): InboxStore {
    return new InboxStore(service as unknown as InboxService);
}

QUnit.module("InboxStore");

QUnit.test("refresh reads the tab's items and the count", async function (assert) {
    const service = new FakeService();
    const s = store(service);
    await s.refresh();
    const m = s.getModel();
    assert.deepEqual(m.getProperty("/items").map((i: InboxItem) => i.id), ["a", "b"]);
    assert.strictEqual(m.getProperty("/count"), 2);
    assert.ok(m.getProperty("/loaded"));
    assert.deepEqual(s.ids(), ["a", "b"]);
});

QUnit.test("a tab switch reads that tab and clears the list first", async function (assert) {
    const service = new FakeService();
    const s = store(service);
    await s.refresh();
    const done = s.setTab("decided");
    assert.deepEqual(s.getModel().getProperty("/items"), [], "no stale rows while it loads");
    await done;
    assert.deepEqual(service.asked, ["waiting", "decided"]);
    assert.deepEqual(s.ids(), ["c"]);
    assert.strictEqual(s.getModel().getProperty("/tab"), "decided");
});

QUnit.test("an answer for a tab left meanwhile is dropped", async function (assert) {
    const service = new FakeService();
    const s = store(service);
    const first = s.refresh();
    const second = s.setTab("decided");
    await Promise.all([first, second]);
    assert.deepEqual(s.ids(), ["c"], "the older waiting answer did not overwrite");
});

QUnit.test("a failed load says so and keeps the rows it had", async function (assert) {
    const service = new FakeService();
    const s = store(service);
    await s.refresh();
    service.fail = new InboxError(500, "boom");
    await s.refresh();
    assert.ok(s.getModel().getProperty("/loadFailed"));
    assert.deepEqual(s.ids(), ["a", "b"]);
    service.fail = undefined;
    await s.refresh();
    assert.notOk(s.getModel().getProperty("/loadFailed"), "cleared by the next good load");
});

QUnit.test("401 and 403 go to the auth handler, not to the load message", async function (assert) {
    const service = new FakeService();
    const s = store(service);
    const seen: number[] = [];
    s.onAuthError = (e) => seen.push(e.status);
    service.fail = new InboxError(403, "Approver scope required");
    await s.refresh();
    assert.deepEqual(seen, [403]);
    assert.notOk(s.getModel().getProperty("/loadFailed"));
    assert.ok(s.getModel().getProperty("/forbidden"));
    service.fail = new InboxError(401, "", "session_expired");
    assert.ok(s.handleAuth(service.fail), "handleAuth answers true for an auth error");
    assert.notOk(s.handleAuth(new InboxError(409, "x")));
});

QUnit.test("rows that are not objects are dropped", async function (assert) {
    const service = new FakeService();
    service.items.waiting = [item("a"), null as unknown as InboxItem, "x" as unknown as InboxItem];
    const s = store(service);
    await s.refresh();
    assert.deepEqual(s.ids(), ["a"]);
});

QUnit.test("shownIds: the rows the list shows when it says so, else every row", async function (assert) {
    const service = new FakeService();
    const store = new InboxStore(service as unknown as InboxService);
    await store.refresh();
    assert.deepEqual(store.shownIds(), store.ids(), "no list yet: every row");
    store.visibleIds = (): string[] => ["b"];
    assert.deepEqual(store.shownIds(), ["b"], "a filtered list: only what it shows");
});
