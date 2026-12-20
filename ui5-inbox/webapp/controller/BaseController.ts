import Controller from "sap/ui/core/mvc/Controller";
import type UIComponent from "sap/ui/core/UIComponent";
import type Router from "sap/f/routing/Router";
import type Model from "sap/ui/model/Model";
import type Component from "../Component";
import type InboxService from "../service/InboxService";
import type InboxStore from "../model/InboxStore";
import { kindKey, statusKey, statusState, wherePhrase } from "../model/inbox";
import { decidedPhrase, expiresPhrase, waitingPhrase, type Phrase } from "../model/when";

/**
 * Shared plumbing of the three controllers: the router, the service, the
 * store, the i18n lookup and the formatters the list and the detail share.
 * Every formatter answers text from the i18n bundle, with server values only
 * as arguments (`text(key, [value])`), and the view binds it as plain text.
 *
 * @namespace com.agent.inbox.controller
 */
export default abstract class BaseController extends Controller {

    public getOwnerComponentTyped(): Component {
        return this.getOwnerComponent() as Component;
    }

    public getRouter(): Router {
        return (this.getOwnerComponent() as UIComponent).getRouter() as Router;
    }

    protected service(): InboxService {
        return this.getOwnerComponentTyped().getInboxService();
    }

    protected store(): InboxStore {
        return this.getOwnerComponentTyped().getInboxStore();
    }

    public setModel(model: Model, name?: string): void {
        this.getView()!.setModel(model, name);
    }

    /** A text of the `i18n` bundle; values go in as arguments, never into the key or the pattern. */
    protected text(key: string, args?: string[]): string {
        const model = this.getOwnerComponentTyped().getModel("i18n") as unknown as {
            getResourceBundle(): { getText(k: string, a?: string[]): string };
        };
        // Formatted only with arguments: an empty list would run the text through MessageFormat.
        return model.getResourceBundle().getText(key, args?.length ? args : undefined);
    }

    /** A phrase of model/when, resolved inside out. */
    protected say(phrase: Phrase | null): string {
        if (!phrase) {
            return "";
        }
        return this.text(phrase.key, phrase.args.map((a) => typeof a === "string" ? a : this.say(a)));
    }

    // --- Formatters shared by the list and the detail ------------------------

    public fmtKind(kind: unknown): string {
        return this.text(kindKey(kind));
    }

    public fmtKindIcon(kind: unknown): string {
        return kind === "input" ? "sap-icon://edit" : "sap-icon://approvals";
    }

    public fmtPlace(itemTitle: unknown): string {
        return typeof itemTitle === "string" && itemTitle ? itemTitle : this.text("mainLine");
    }

    public fmtWhere(workflow: unknown, itemTitle: unknown): string {
        const phrase = wherePhrase(workflow, itemTitle);
        return phrase ? this.text(phrase.key, phrase.args) : "";
    }

    public fmtStatus(status: unknown, kind: unknown): string {
        return this.text(statusKey(status, kind));
    }

    public fmtStatusState(status: unknown): string {
        return statusState(status);
    }

    public fmtWaiting(createdAt: string | null): string {
        return this.say(waitingPhrase({ created_at: createdAt }, new Date()));
    }

    public fmtExpires(expiresAt: string | null): string {
        return this.say(expiresPhrase({ expires_at: expiresAt }, new Date()));
    }

    public fmtDecided(status: string, kind: string, decidedBy: string | null, decidedByName: string | null,
        decidedAt: string | null): string {
        if (!status) {
            return "";
        }
        return this.say(decidedPhrase({
            status, kind, decided_by: decidedBy, decided_by_name: decidedByName, decided_at: decidedAt
        }, new Date()));
    }
}
