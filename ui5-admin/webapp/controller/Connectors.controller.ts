import JSONModel from "sap/ui/model/json/JSONModel";
import Filter from "sap/ui/model/Filter";
import FilterOperator from "sap/ui/model/FilterOperator";
import BaseController from "./BaseController";
import ErrorHandler from "../service/ErrorHandler";
import connectors, { NEW_SLUG, type ConnectorRow } from "../model/connectors";
import type Event from "sap/ui/base/Event";
import type ColumnListItem from "sap/m/ColumnListItem";
import type Control from "sap/ui/core/Control";
import type SearchField from "sap/m/SearchField";
import type Table from "sap/m/Table";
import type ListBinding from "sap/ui/model/ListBinding";

/**
 * The connector catalogue (`/admin/api/connectors`): what web chat users
 * can enable on their Connectors page. A row opens the entry; Create opens
 * an empty one (`connectorDetail` with `NEW_SLUG`).
 *
 * @namespace com.agent.admin.controller
 */
export default class Connectors extends BaseController {

    public onInit(): void {
        this.setModel(new JSONModel({ items: [] }), "con");
        this.setModel(new JSONModel({ loadFailed: false, loadError: "", query: "" }), "view");
        this.getRouter().getRoute("connectors")?.attachPatternMatched(() => {
            void this.load();
        });
    }

    /** Reads the types and the list. A failure empties the table and is said
     *  on the page with a retry; a lapsed session or a missing scope also
     *  gets the central dialog. */
    private load(): Promise<void> {
        const view = this.getModel("view") as JSONModel;
        return this.withBusy(async () => {
            try {
                const service = this.getAdminService();
                const [types, list] = await Promise.all([service.connectorTypes(), service.listConnectors()]);
                (this.getModel("con") as JSONModel).setProperty("/items", connectors.rowsOf(list, types));
                view.setProperty("/loadFailed", false);
                view.setProperty("/loadError", "");
            } catch (error) {
                (this.getModel("con") as JSONModel).setProperty("/items", []);
                const reason = ErrorHandler.messageFor(error, "");
                view.setProperty("/loadError", reason
                    ? this.text("conLoadFailedReason", [reason]) : this.text("conLoadFailed"));
                view.setProperty("/loadFailed", true);
                const kind = ErrorHandler.classify(error);
                if (kind === "session" || kind === "forbidden") {
                    ErrorHandler.handle(error);
                }
            }
        });
    }

    public onRetry(): void {
        void this.load();
    }

    /** "None", or the number of problems; the texts are the tooltip. */
    /** The first problem's text (all are on the detail page), or "None". */
    public formatFirstProblem(problems: string[] | undefined): string {
        return problems?.length ? problems[0] : this.text("conProblemsNone");
    }

    /** "+n more" under the first problem, a link to the detail page. */
    public formatMoreProblems(problems: string[] | undefined): string {
        const more = (problems?.length ?? 0) - 1;
        return more > 0 ? this.text("conProblemsMore", [more]) : "";
    }

    public formatNoData(loadFailed: boolean | undefined, query: string | undefined): string {
        if (loadFailed) {
            return this.text("conLoadFailedNoData");
        }
        return this.text(query ? "conNoMatches" : "conNoConnectors");
    }

    /** Filters on name, slug and type. */
    public onSearch(event: Event): void {
        const query = (event.getSource() as SearchField).getValue().trim();
        const filters = query
            ? [new Filter({
                filters: ["name", "slug", "typeLabel"].map((path) => new Filter(path, FilterOperator.Contains, query)),
                and: false
            })]
            : [];
        (this.getModel("view") as JSONModel).setProperty("/query", query);
        ((this.byId("connectorsTable") as Table).getBinding("items") as ListBinding).filter(filters);
    }

    public onOpen(event: Event): void {
        const row = (event.getSource() as ColumnListItem).getBindingContext("con")?.getObject() as ConnectorRow;
        this.getRouter().navTo("connectorDetail", { slug: row.slug });
    }

    /** The "+n more" link of a row opens that connector. */
    public onOpenProblems(event: Event): void {
        const row = (event.getSource() as Control).getBindingContext("con")?.getObject() as ConnectorRow;
        this.getRouter().navTo("connectorDetail", { slug: row.slug });
    }

    public onCreate(): void {
        this.getRouter().navTo("connectorDetail", { slug: NEW_SLUG });
    }
}
