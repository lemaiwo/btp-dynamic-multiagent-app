import JSONModel from "sap/ui/model/json/JSONModel";
import Filter from "sap/ui/model/Filter";
import FilterOperator from "sap/ui/model/FilterOperator";
import type List from "sap/m/List";
import type ListBinding from "sap/ui/model/ListBinding";
import type Binding from "sap/ui/model/Binding";
import type SegmentedButton from "sap/m/SegmentedButton";
import type { ListBase$SelectionChangeEvent } from "sap/m/ListBase";
import type { SearchField$LiveChangeEvent, SearchField$SearchEvent } from "sap/m/SearchField";
import BaseController from "./BaseController";
import { expiresPhrase } from "../model/when";
import { statusState, type Tab } from "../model/inbox";

/**
 * The begin column: Waiting (count) / Decided, the search and the list.
 *
 * The rows are the store's `inbox>/items`; a row is selected when its id is
 * the route's (`inbox>/selectedId`), so a refresh keeps the selection. The
 * search filters the binding on title and workflow, case-insensitively, and
 * stays applied through refreshes.
 *
 * @namespace com.agent.inbox.controller
 */
export default class ListController extends BaseController {

    private selection?: Binding;

    public onInit(): void {
        this.setModel(new JSONModel({ search: "" }), "listView");
        // The route sets inbox>/selectedId (also before the rows arrive): follow it.
        this.selection = this.store().getModel().bindProperty("/selectedId");
        this.selection.attachChange(() => this.syncSelection());
        // The detail picks the next item among the rows shown (a search hides some).
        this.store().visibleIds = () => this.visibleIds();
    }

    public onExit(): void {
        this.selection?.destroy();
        this.store().visibleIds = undefined;
    }

    /** The ids of the rows the list shows, in its order, after the search. */
    private visibleIds(): string[] {
        const binding = (this.byId("itemList") as List | undefined)?.getBinding("items") as ListBinding | undefined;
        return (binding?.getCurrentContexts() ?? [])
            .map((context) => context?.getProperty("id") as unknown)
            .filter((id): id is string => typeof id === "string");
    }

    /**
     * Selects the row of `inbox>/selectedId`, none when it is not in the list.
     * Done in code, not by binding `selected`: a list item ignores a selected
     * value it gets before it is in the list.
     */
    public syncSelection(): void {
        const list = this.byId("itemList") as List | undefined;
        if (!list) {
            return;
        }
        const id = this.store().getModel().getProperty("/selectedId") as string | null;
        const row = list.getItems().find((item) => item.getBindingContext("inbox")?.getProperty("id") === id);
        if (row) {
            list.setSelectedItem(row, true);
        } else {
            list.removeSelections(true);
        }
    }

    public onRefresh(): void {
        void this.store().refresh();
    }

    /** Reads the key from the control, so a test can set it and fire the event. */
    public onTab(): void {
        const tab = (this.byId("tabs") as SegmentedButton).getSelectedKey() as Tab;
        this.getRouter().navTo("list");
        void this.store().setTab(tab);
    }

    public onSearch(event: SearchField$LiveChangeEvent | SearchField$SearchEvent): void {
        const raw = (event as SearchField$LiveChangeEvent).getParameter("newValue")
            ?? (event as SearchField$SearchEvent).getParameter("query") ?? "";
        const query = raw.trim();
        (this.getView()!.getModel("listView") as JSONModel).setProperty("/search", query);
        const filters = query ? [new Filter({
            filters: [
                new Filter({ path: "title", operator: FilterOperator.Contains, value1: query, caseSensitive: false }),
                new Filter({ path: "workflow_name", operator: FilterOperator.Contains, value1: query, caseSensitive: false })
            ],
            and: false
        })] : [];
        ((this.byId("itemList") as List).getBinding("items") as ListBinding).filter(filters, "Application");
    }

    public onSelect(event: ListBase$SelectionChangeEvent): void {
        const id = event.getParameter("listItem")?.getBindingContext("inbox")?.getProperty("id") as string | undefined;
        if (id) {
            this.getRouter().navTo("item", { id });
        }
    }

    // --- Formatters ----------------------------------------------------------

    public fmtWaitingTab(count: unknown): string {
        return typeof count === "number" ? this.text("tabWaitingCount", [String(count)]) : this.text("tabWaiting");
    }

    public fmtNoData(tab: Tab, loaded: boolean, search: string): string {
        if (!loaded) {
            return "";
        }
        if (search) {
            return this.text("emptySearch");
        }
        return this.text(tab === "decided" ? "emptyDecided" : "emptyWaiting");
    }

    /** Waiting: when it expires; decided: the status. */
    public fmtListStatus(status: string, kind: string, expiresAt: string | null): string {
        return status === "waiting" ? this.fmtExpires(expiresAt) : this.fmtStatus(status, kind);
    }

    public fmtListState(status: string, expiresAt: string | null): string {
        if (status === "waiting") {
            const phrase = expiresPhrase({ expires_at: expiresAt }, new Date());
            return phrase?.key === "expiredWhen" ? "Warning" : "None";
        }
        return statusState(status);
    }

    /** Waiting: since when; decided: by whom and when. */
    public fmtListWhen(status: string, kind: string, createdAt: string | null, decidedBy: string | null,
        decidedByName: string | null, decidedAt: string | null): string {
        return status === "waiting"
            ? this.fmtWaiting(createdAt)
            : this.fmtDecided(status, kind, decidedBy, decidedByName, decidedAt);
    }
}
