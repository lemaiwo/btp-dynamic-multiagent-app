import Poller, { type PollerHost } from "com/agent/inbox/model/Poller";

/** A host with a hand-driven clock and visibility. */
class FakeHost implements PollerHost {
    public shown = true;
    public sending = false;
    public ticks = 0;
    public timers = new Map<number, () => void>();
    public lastMs = 0;
    /** The clock; `elapse` moves it by the pending timer's delay. */
    public t = 1000000;
    private nextId = 1;
    private listener?: () => void;
    private inputListener?: () => void;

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
        this.t += this.lastMs;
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
    public now(): number { return this.t; }
    public onInput(fn: () => void): () => void {
        this.inputListener = fn;
        return () => { this.inputListener = undefined; };
    }
    /** Pointer or key input. */
    public async input(): Promise<void> {
        this.inputListener?.();
        await Promise.resolve();
        await Promise.resolve();
    }
    public get subscribed(): boolean { return this.listener !== undefined || this.inputListener !== undefined; }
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

const TEN_MINUTES = 600000;

QUnit.test("no input for the idle time: the chain stops, no poll and no timer", async function (assert) {
    const host = new FakeHost();
    new Poller(host, 15000, TEN_MINUTES).start();
    host.t += TEN_MINUTES - 15000;
    await host.elapse();
    assert.strictEqual(host.ticks, 0, "the beat that falls after the idle time does not poll");
    assert.strictEqual(host.timers.size, 0, "and arms no timer: nothing keeps the session alive");
});

QUnit.test("input within the idle time keeps the chain going", async function (assert) {
    const host = new FakeHost();
    new Poller(host, 15000, TEN_MINUTES).start();
    host.t += TEN_MINUTES - 20000;
    await host.input();
    assert.strictEqual(host.ticks, 0, "input on a running chain adds no poll");
    assert.strictEqual(host.timers.size, 1, "and no second timer");
    await host.elapse();
    assert.strictEqual(host.ticks, 1, "the beat polls: the input was recent");
});

QUnit.test("input restarts a stopped chain with one poll, then the timer", async function (assert) {
    const host = new FakeHost();
    new Poller(host, 15000, TEN_MINUTES).start();
    host.t += TEN_MINUTES;
    await host.elapse();
    assert.strictEqual(host.timers.size, 0, "idle: stopped");
    await host.input();
    assert.strictEqual(host.ticks, 1, "one poll at once");
    assert.strictEqual(host.timers.size, 1, "then the timer again");
    await host.input();
    assert.strictEqual(host.ticks, 1, "a second input polls nothing more");
});

QUnit.test("visible again restarts the chain only while the page is in use", async function (assert) {
    const host = new FakeHost();
    new Poller(host, 15000, TEN_MINUTES).start();
    await host.change(false);
    host.t += TEN_MINUTES;
    await host.change(true);
    assert.strictEqual(host.ticks, 0, "idle while hidden: showing the tab does not poll");
    assert.strictEqual(host.timers.size, 0);
    await host.input();
    assert.strictEqual(host.ticks, 1, "the next input does");
    await host.change(false);
    await host.change(true);
    assert.strictEqual(host.ticks, 2, "visible again with recent input: one poll at once");
    assert.strictEqual(host.timers.size, 1);
});

QUnit.test("input while hidden does not poll", async function (assert) {
    const host = new FakeHost();
    new Poller(host, 15000, TEN_MINUTES).start();
    await host.change(false);
    await host.input();
    assert.strictEqual(host.ticks, 0);
    assert.strictEqual(host.timers.size, 0);
});

QUnit.test("input after a stop (401 / 403) polls nothing", async function (assert) {
    const host = new FakeHost();
    const poller = new Poller(host, 15000, TEN_MINUTES);
    poller.start();
    poller.stop();
    await host.input();
    assert.strictEqual(host.ticks, 0);
    assert.strictEqual(host.timers.size, 0);
});

QUnit.test("input during a poll does not start a second one", async function (assert) {
    const host = new FakeHost();
    let release: () => void = () => undefined;
    host.tick = (): Promise<void> => { host.ticks++; return new Promise((r) => { release = r; }); };
    new Poller(host, 15000, TEN_MINUTES).start();
    host.t += TEN_MINUTES;
    await host.elapse();
    await host.input();
    assert.strictEqual(host.ticks, 1, "the restart poll is out");
    await host.input();
    assert.strictEqual(host.ticks, 1, "no second poll while it is out");
    release();
    await Promise.resolve(); await Promise.resolve();
    assert.strictEqual(host.timers.size, 1, "the timer once it answered");
});
