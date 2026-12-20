import JSONModel from "sap/ui/model/json/JSONModel";
import { InboxError } from "../service/InboxService";
import type InboxService from "../service/InboxService";
import type { InboxItem, Tab } from "./inbox";

/**
 * The list side of the inbox, shared by the list and the detail page: the
 * `inbox` model (`/tab`, `/items`, `/count`, `/loaded`, `/loadFailed`,
 * `/forbidden`, `/selectedId`, `/sending`) and the one way it is loaded.
 *
 * A refresh replaces `/items` only: the detail page keeps its own model, so a
 * note or an answer being typed survives it, and the selection is the
 * `/selectedId` the route set, not a list position. An answer for a tab left
 * meanwhile is dropped (sequence number). A 401 or 403 goes to
 * {@link onAuthError}; any other failure sets `/loadFailed` and keeps the rows.
 */
export default class InboxStore {

    /** Called once per auth refusal (the app shell stops polling and tells the user). */
    public onAuthError?: (e: InboxError) => void;

    private readonly model: JSONModel;
    private seq = 0;

    public constructor(private readonly service: InboxService) {
        this.model = new JSONModel({
            tab: "waiting" as Tab, items: [] as InboxItem[], count: null as number | null, loaded: false,
            loadFailed: false, forbidden: false, selectedId: null as string | null, sending: false, busy: false
        });
        // The server answers at most 200; the default limit of 100 would cut the list silently.
        this.model.setSizeLimit(500);
    }

    public getModel(): JSONModel {
        return this.model;
    }

    /**
     * The rows the list shows, in its order, when the list says so (a search
     * hides rows); set by the list page.
     */
    public visibleIds?: () => string[];

    public ids(): string[] {
        return (this.model.getProperty("/items") as InboxItem[]).map((i) => i.id);
    }

    /** The ids the user sees: the list's filtered rows, else every row. */
    public shownIds(): string[] {
        return this.visibleIds?.() ?? this.ids();
    }

    public setTab(tab: Tab): Promise<void> {
        if (this.model.getProperty("/tab") === tab) {
            return this.refresh();
        }
        this.model.setProperty("/tab", tab);
        this.model.setProperty("/items", []);
        this.model.setProperty("/loaded", false);
        return this.refresh();
    }

    public setSelected(id: string | null): void {
        this.model.setProperty("/selectedId", id);
    }

    public async refresh(): Promise<void> {
        const seq = ++this.seq;
        const tab = this.model.getProperty("/tab") as Tab;
        this.model.setProperty("/busy", !this.model.getProperty("/loaded"));
        try {
            const [items, count] = await Promise.all([this.service.listItems(tab), this.service.getCount()]);
            if (seq !== this.seq) {
                return;
            }
            this.model.setProperty("/items",
                (Array.isArray(items) ? items : []).filter((i) => i !== null && typeof i === "object"));
            const waiting = Number(count?.waiting);
            this.model.setProperty("/count", Number.isInteger(waiting) && waiting >= 0 ? waiting : null);
            this.model.setProperty("/loaded", true);
            this.model.setProperty("/loadFailed", false);
        } catch (e) {
            if (seq !== this.seq) {
                return;
            }
            if (!this.handleAuth(e)) {
                this.model.setProperty("/loadFailed", true);
            }
        } finally {
            if (seq === this.seq) {
                this.model.setProperty("/busy", false);
            }
        }
    }

    /** True (and handled) for a 401 or 403: `/forbidden` for a 403, then {@link onAuthError}. */
    public handleAuth(e: unknown): boolean {
        if (!(e instanceof InboxError) || !e.isAuth) {
            return false;
        }
        if (e.status === 403) {
            this.model.setProperty("/forbidden", true);
        }
        this.onAuthError?.(e);
        return true;
    }
}
