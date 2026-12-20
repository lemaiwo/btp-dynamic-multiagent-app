/**
 * What the poller needs from the page: whether it is visible, whether a
 * decision is being sent, the refresh itself, timers and the visibility event.
 * Injected so the rules are unit-tested without a clock.
 */
export interface PollerHost {
    visible(): boolean;
    busy(): boolean;
    tick(): Promise<void>;
    setTimer(fn: () => void, ms: number): unknown;
    clearTimer(id: unknown): void;
    /** Subscribes to visibility changes; answers the unsubscribe. */
    onVisibilityChange(fn: () => void): () => void;
}

/**
 * Refreshes the inbox every `intervalMs` while the page is visible. A beat
 * that falls while a decision is sent is skipped (the decision refreshes the
 * list itself). A hidden page has no timer; showing it again refreshes at
 * once. `stop()` is for good: after a 401 or 403 nothing would succeed.
 *
 * `start()` does not refresh: the first load is the page's own.
 */
export default class Poller {

    private timer: unknown = null;
    private stopped = false;
    private started = false;
    private unsubscribe?: () => void;

    public constructor(private readonly host: PollerHost, private readonly intervalMs = 15000) {}

    public start(): void {
        if (this.stopped || this.started) {
            return;
        }
        this.started = true;
        this.unsubscribe = this.host.onVisibilityChange(() => this.onVisibility());
        this.schedule();
    }

    public stop(): void {
        this.stopped = true;
        this.clear();
        this.unsubscribe?.();
        this.unsubscribe = undefined;
    }

    public isStopped(): boolean {
        return this.stopped;
    }

    private clear(): void {
        if (this.timer !== null) {
            this.host.clearTimer(this.timer);
            this.timer = null;
        }
    }

    private schedule(): void {
        this.clear();
        if (this.stopped || !this.host.visible()) {
            return;
        }
        this.timer = this.host.setTimer(() => {
            this.timer = null;
            void this.beat();
        }, this.intervalMs);
    }

    private async beat(): Promise<void> {
        if (!this.host.busy()) {
            await this.host.tick();
        }
        this.schedule();
    }

    private onVisibility(): void {
        if (this.stopped) {
            return;
        }
        this.clear();
        if (this.host.visible()) {
            void this.beat();
        }
    }
}
