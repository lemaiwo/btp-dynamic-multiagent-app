import Poller, { type PollerHost } from "com/agent/inbox/model/Poller";

/** A host with a hand-driven clock and visibility. */
class FakeHost implements PollerHost {
    public shown = true;
    public sending = false;
    public ticks = 0;
    public timers = new Map<number, () => void>();
    public lastMs = 0;
    private nextId = 1;
    private listener?: () => void;

    public visible(): boolean { return this.shown; }
    public busy(): boolean { return this.sending; }
    public tick(): Promise<void> { this.ticks++; return Promise.resolve(); }
    public setTimer(fn: () => void, ms: number): number {
        const id = this.nextId++;
        this.lastMs = ms;
        this.timers.set(id, fn);
        return id;
    }
    public clearTimer(id: unknown): void { this.timers.delete(id as number); }
    public onVisibilityChange(fn: () => void): () => void {
        this.listener = fn;
        return () => { this.listener = undefined; };
    }
    /** Runs every pending timer once (the clock moves one interval). */
    public async elapse(): Promise<void> {
        const due = [...this.timers.entries()];
        this.timers.clear();
        for (const [, fn] of due) {
            fn();
        }
        await Promise.resolve();
        await Promise.resolve();
    }
    public async change(shown: boolean): Promise<void> {
        this.shown = shown;
        this.listener?.();
        await Promise.resolve();
        await Promise.resolve();
    }
    public get subscribed(): boolean { return this.listener !== undefined; }
}

QUnit.module("Poller");

QUnit.test("polls every interval while the page is visible", async function (assert) {
    const host = new FakeHost();
    const poller = new Poller(host, 15000);
    poller.start();
    assert.strictEqual(host.timers.size, 1, "one timer");
    assert.strictEqual(host.lastMs, 15000);
    assert.strictEqual(host.ticks, 0, "start does not poll at once (the first load is the page's)");
    await host.elapse();
    assert.strictEqual(host.ticks, 1);
    assert.strictEqual(host.timers.size, 1, "the next one is scheduled");
    await host.elapse();
    assert.strictEqual(host.ticks, 2);
});

QUnit.test("skips a beat while a decision is sent", async function (assert) {
    const host = new FakeHost();
    new Poller(host, 15000).start();
    host.sending = true;
    await host.elapse();
    assert.strictEqual(host.ticks, 0, "no refresh during a decision");
    assert.strictEqual(host.timers.size, 1, "still scheduled");
    host.sending = false;
    await host.elapse();
    assert.strictEqual(host.ticks, 1);
});

QUnit.test("a hidden page has no timer; showing it again refreshes at once", async function (assert) {
    const host = new FakeHost();
    new Poller(host, 15000).start();
    await host.change(false);
    assert.strictEqual(host.timers.size, 0, "hidden: no timer");
    await host.change(true);
    assert.strictEqual(host.ticks, 1, "visible again: one refresh");
    assert.strictEqual(host.timers.size, 1, "and the next one scheduled");
});

QUnit.test("stop is for good", async function (assert) {
    const host = new FakeHost();
    const poller = new Poller(host, 15000);
    poller.start();
    poller.stop();
    assert.strictEqual(host.timers.size, 0);
    assert.notOk(host.subscribed, "no visibility listener left");
    assert.ok(poller.isStopped());
    poller.start();
    assert.strictEqual(host.timers.size, 0, "a stopped poller does not start again");
});

QUnit.test("a stop during a refresh schedules nothing after it", async function (assert) {
    const host = new FakeHost();
    const poller = new Poller(host, 15000);
    host.tick = (): Promise<void> => { host.ticks++; poller.stop(); return Promise.resolve(); };
    poller.start();
    await host.elapse();
    assert.strictEqual(host.ticks, 1);
    assert.strictEqual(host.timers.size, 0);
});
