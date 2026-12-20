/**
 * What the poller needs from the page: whether it is visible, whether a
 * decision is being sent, the refresh itself, the clock, timers and the
 * visibility and input events. Injected so the rules are unit-tested without
 * a clock.
 */
export interface PollerHost {
    visible(): boolean;
    busy(): boolean;
    tick(): Promise<void>;
    now(): number;
    setTimer(fn: () => void, ms: number): unknown;
    clearTimer(id: unknown): void;
    /** Subscribes to visibility changes; answers the unsubscribe. */
    onVisibilityChange(fn: () => void): () => void;
    /** Subscribes to pointer and key input; answers the unsubscribe. */
    onInput(fn: () => void): () => void;
}

/**
 * Refreshes the inbox every `intervalMs` while the page is visible AND in use:
 * there was pointer or key input in the last `idleMs` (the rule of the
 * ui5-admin notification poll). Otherwise every poll would keep the
 * approuter session alive for as long as the tab is open.
 *
 * - A beat that falls while a decision is sent is skipped (the decision
 *   refreshes the list itself); the chain goes on.
 * - A beat that falls when the page is hidden or idle polls nothing and arms
 *   no timer: the chain stops.
 * - A stopped chain starts again with one poll on the next input, or when
 *   the tab becomes visible while the last input is recent.
 * - `stop()` is for good: after a 401 or 403 nothing would succeed.
 *
 * `start()` does not refresh: the first load is the page's own. It counts as
 * input (the page was just opened).
 */
export default class Poller {

    private timer: unknown = null;
    private polling = false;
    private stopped = false;
    private started = false;
    private lastInputAt = 0;
    private unsubscribe: (() => void)[] = [];

    public constructor(
        private readonly host: PollerHost,
        private readonly intervalMs = 15000,
        private readonly idleMs = 600000
    ) {}

    public start(): void {
        if (this.stopped || this.started) {
            return;
        }
        this.started = true;
        this.lastInputAt = this.host.now();
        this.unsubscribe = [
            this.host.onVisibilityChange(() => this.onVisibility()),
            this.host.onInput(() => this.onInput())
        ];
        this.schedule();
    }

    public stop(): void {
        this.stopped = true;
        this.clear();
        this.unsubscribe.forEach((off) => off());
        this.unsubscribe = [];
    }

    public isStopped(): boolean {
        return this.stopped;
    }

    /** The one rule for "should the chain run". */
    private mayPoll(): boolean {
        return !this.stopped
            && this.host.visible()
            && this.host.now() - this.lastInputAt < this.idleMs;
    }

    private clear(): void {
        if (this.timer !== null) {
            this.host.clearTimer(this.timer);
            this.timer = null;
        }
    }

    /** Arms the next beat, or none: a stopped chain has no timer at all. */
    private schedule(): void {
        this.clear();
        if (!this.mayPoll()) {
            return;
        }
        this.timer = this.host.setTimer(() => {
            this.timer = null;
            // The idle limit may have passed while the timer ran.
            if (this.mayPoll()) {
                void this.beat();
            }
        }, this.intervalMs);
    }

    /** One beat; the next timer is armed only after the poll answered. */
    private async beat(): Promise<void> {
        this.polling = true;
        try {
            if (!this.host.busy()) {
                await this.host.tick();
            }
        } finally {
            this.polling = false;
        }
        this.schedule();
    }

    /** Starts a stopped chain with one poll; nothing while one runs. */
    private resume(): void {
        if (this.timer !== null || this.polling || !this.mayPoll()) {
            return;
        }
        void this.beat();
    }

    private onVisibility(): void {
        if (this.host.visible()) {
            this.resume();
        } else {
            this.clear();
        }
    }

    private onInput(): void {
        this.lastInputAt = this.host.now();
        this.resume();
    }
}
