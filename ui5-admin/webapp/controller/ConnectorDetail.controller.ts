import JSONModel from "sap/ui/model/json/JSONModel";
import MessageBox from "sap/m/MessageBox";
import MessageToast from "sap/m/MessageToast";
import { ValueState } from "sap/ui/core/library";
import BaseController from "./BaseController";
import LeaveGuard from "./LeaveGuard";
import Questions from "./connectors/Questions";
import ErrorHandler from "../service/ErrorHandler";
import { AdminError } from "../service/AdminService";
import connectors, {
    NEW_SLUG, type ConnectorErrors, type ConnectorField, type ConnectorForm
} from "../model/connectors";
import type Event from "sap/ui/base/Event";
import type Control from "sap/ui/core/Control";
import type Input from "sap/m/Input";
import type Switch from "sap/m/Switch";
import type { Route$PatternMatchedEvent } from "sap/ui/core/routing/Route";
import type { Agent } from "../service/types";
import type { ConnectorDetail as Detail, ConnectorSaved, ConnectorTypeInfo } from "../service/connectorTypes";

const ROUTE = "connectorDetail";
/** The server's 409 of a create whose slug is taken (agents/connectors/store.py). */
const SLUG_TAKEN = "a connector of this slug exists";
/** The fields in the order of the page, with the id of each: the first
 *  refused one gets the focus. */
const FIELD_IDS: readonly [ConnectorField, string][] = [
    ["slug", "conSlug"], ["name", "conName"], ["description", "conDescription"], ["tenant", "conTenant"],
    ["client_id", "conClientId"], ["recipient_domains", "conRecipientDomains"], ["attendee_domains", "conAttendeeDomains"],
    ["max_window_days", "conMaxWindowDays"], ["allow_chat_send", "conAllowChatSend"], ["teams", "conTeams"],
    ["sites", "conSites"], ["url", "conUrl"], ["authorize_url", "conAuthorizeUrl"],
    ["token_url", "conTokenUrl"], ["oauth_client_id", "conOAuthClientId"], ["scope", "conScope"],
    ["destination", "conDestination"], ["direct_tools", "conDirectTools"], ["hidden_tools", "conHiddenTools"],
    ["agent", "conAgent"], ["secret", "conSecret"]
];

/** The page's model when nothing is shown. */
function blank(): Record<string, unknown> {
    return {
        loaded: false, exists: false, creating: false, busy: false, asking: false, loadFailed: false, loadError: "",
        changedElsewhere: false, deletedElsewhere: false, saveError: "", title: "", id: "",
        data: connectors.emptyForm(), stored: connectors.emptyForm(), storedConfig: null, hasSecret: false,
        updated_at: null, usersEnabled: 0, problems: [], redirectUri: "", typeLabel: "", typeOptions: [],
        agents: [], errors: {}, fields: {}, scopes: [], needsSecret: false, manualOAuth: false, kindText: "",
        identityNotice: false, adminConsent: false,
        secretRequired: false
    };
}

/**
 * One connector of the catalogue, or a new one (`NEW_SLUG`): its type,
 * slug, name, audience and switch, the configuration of its type (the
 * fields `GET /types` lists), and the OAuth client it signs in with.
 *
 * A save is a GET and a PUT with `expected_updated_at`, so an entry saved
 * elsewhere is never overwritten. The client secret is never shown: a
 * stored one is kept by leaving it out of the save, Replace sends a new
 * one, and a change of the sign-in settings needs a new one. Switching an
 * entry on asks first, naming what its users can then do.
 *
 * @namespace com.agent.admin.controller
 */
export default class ConnectorDetail extends BaseController {

    private slug?: string;
    private loadCount = 0;
    private types: ConnectorTypeInfo[] = [];
    private leaveGuard!: LeaveGuard;
    private questions!: Questions;
    /** The form the admin last agreed to as switched on: the stored entry
     *  when it is on, or the form when the switch was turned on. A save of an
     *  entry that is on asks again for what it adds beyond this. */
    private agreed: ConnectorForm | null = null;

    public onInit(): void {
        this.setModel(new JSONModel(blank()), "con");
        this.questions = new Questions({
            text: (key, args) => this.text(key, args),
            service: () => this.getAdminService(),
            busy: (work) => this.callBusy(work),
            warnIfNotLive: (outcome, leadKey) => this.warnIfNotLive(outcome, leadKey)
        });
        this.leaveGuard = new LeaveGuard(this.getOwnerComponentTyped(), this.getRouter(), ROUTE, {
            isDirty: () => this.con().getProperty("/loaded") === true && this.isDirty(),
            askDiscard: () => this.askDiscard(),
            left: () => {
                this.loadCount++;
                this.slug = undefined;
                this.agreed = null;
                this.con().setData(blank());
            }
        });
        this.getRouter().getRoute(ROUTE)?.attachPatternMatched((event: Route$PatternMatchedEvent) => {
            if (!this.leaveGuard.matched()) {
                return;
            }
            void this.load((event.getParameter("arguments") as { slug: string }).slug);
        });
    }

    public onExit(): void {
        this.leaveGuard.destroy();
    }

    private con(): JSONModel {
        return this.getModel("con") as JSONModel;
    }

    private data(): ConnectorForm {
        return this.con().getProperty("/data") as ConnectorForm;
    }

    private isDirty(): boolean {
        return !connectors.sameForm(this.data(), this.con().getProperty("/stored") as ConnectorForm);
    }

    private async callBusy<T>(work: () => Promise<T>): Promise<T> {
        this.con().setProperty("/busy", true);
        try {
            return await this.withBusy(work);
        } finally {
            this.con().setProperty("/busy", false);
        }
    }

    // --- loading ------------------------------------------------------------

    /** Shows the entry `slug`, or an empty one for `NEW_SLUG`. A failure is
     *  said on the page with a retry. */
    private async load(slug: string, keep = false): Promise<void> {
        const count = ++this.loadCount;
        this.slug = slug;
        if (!keep) {
            this.con().setData(blank());
        }
        const service = this.getAdminService();
        try {
            const [types, agents] = await this.withBusy(() => Promise.all([
                this.types.length ? Promise.resolve(this.types) : service.connectorTypes(),
                service.listAgents()
            ]));
            this.types = types;
            if (slug === NEW_SLUG) {
                if (count === this.loadCount) {
                    this.showNew(agents);
                }
                return;
            }
            const row = (await this.withBusy(() => service.listConnectors())).filter((c) => c.slug === slug)[0];
            if (!row) {
                throw new AdminError(404, this.text("conNotFound"));
            }
            const detail = await this.withBusy(() => service.getConnector(row.id));
            if (count === this.loadCount) {
                this.show(detail, agents);
            }
        } catch (error) {
            if (count !== this.loadCount) {
                return;
            }
            const reason = ErrorHandler.messageFor(error, "");
            this.con().setData({
                ...blank(), loadFailed: true,
                loadError: reason ? this.text("conDetailLoadFailedReason", [slug, reason])
                    : this.text("conDetailLoadFailed", [slug])
            });
            const kind = ErrorHandler.classify(error);
            if (kind === "session" || kind === "forbidden") {
                ErrorHandler.handle(error);
            }
        }
    }

    private agentOptions(agents: readonly Agent[], current: string): { name: string; label: string }[] {
        const options = agents.map((agent) => ({
            name: agent.name,
            label: agent.tier === "advanced" ? this.text("conAgentAdvanced", [agent.name]) : agent.name
        }));
        if (current && !options.some((option) => option.name === current)) {
            options.unshift({ name: current, label: this.text("conAgentGone", [current]) });
        }
        return options;
    }

    private typeOptions(): { key: string; text: string }[] {
        return this.types.map((type) => ({ key: type.type, text: type.label }));
    }

    private showNew(agents: readonly Agent[]): void {
        const first = this.types.some((type) => type.type === "outlook_mail") ? "outlook_mail"
            : (this.types[0]?.type ?? "mcp");
        const form = connectors.emptyForm(first);
        this.agreed = null;
        this.con().setData({
            ...blank(), loaded: true, creating: true, title: this.text("conNewTitle"),
            data: form, stored: { ...form }, typeOptions: this.typeOptions(),
            agents: this.agentOptions(agents, "")
        });
        this.refresh();
    }

    /** Puts `detail` on the page as it is stored. */
    private show(detail: Detail, agents?: readonly Agent[]): void {
        const form = connectors.formOf(detail);
        this.agreed = detail.enabled === true ? { ...form } : null;
        const shownAgents = agents ? this.agentOptions(agents, form.agent)
            : this.con().getProperty("/agents") as unknown[];
        this.con().setData({
            ...blank(), loaded: true, exists: true, id: detail.id, title: detail.name,
            data: form, stored: { ...form }, storedConfig: detail.config ?? {}, hasSecret: detail.has_secret === true,
            updated_at: detail.updated_at ?? null, usersEnabled: detail.users_enabled ?? 0,
            problems: Array.isArray(detail.problems) ? detail.problems : [], redirectUri: detail.redirect_uri ?? "",
            typeLabel: connectors.typeLabel(this.types, detail.type), typeOptions: this.typeOptions(),
            agents: shownAgents
        });
        this.refresh();
    }

    /** What the page derives from the form: the fields of its type, the
     *  sign-in block, and whether the sign-in settings left a stored secret. */
    private refresh(): void {
        const model = this.con();
        const form = this.data();
        const info = this.types.filter((type) => type.type === form.type)[0];
        const needsSecret = connectors.needsSecret(form);
        const storedConfig = model.getProperty("/storedConfig") as Record<string, unknown> | null;
        model.setProperty("/fields", connectors.fieldsOf(this.types, form.type));
        model.setProperty("/scopes", connectors.scopesFor(form, info?.scopes ?? []));
        model.setProperty("/needsSecret", needsSecret);
        model.setProperty("/manualOAuth", form.type === "mcp" && form.auth_mode === "oauth2" && form.oauth_mode === "manual");
        model.setProperty("/kindText", form.type === "mcp" ? this.text(`conKind_${connectors.kindOf(form)}`) : "");
        // ChannelMessage.Read.All, the one scope that needs the tenant
        // administrator's consent.
        model.setProperty("/adminConsent", form.type === "teams" && form.allow_channel_read === true);
        const identityNotice = needsSecret && model.getProperty("/hasSecret") === true
            && !!storedConfig && connectors.identityChanged(storedConfig, form);
        model.setProperty("/identityNotice", identityNotice && !form.replaceSecret);
        // What the server requires (store.py): a secret to switch on a type
        // that signs in with one when none is stored, and a new one when the
        // sign-in settings change.
        model.setProperty("/secretRequired", needsSecret
            && ((form.enabled && model.getProperty("/hasSecret") !== true) || identityNotice));
        if (!model.getProperty("/creating")) {
            model.setProperty("/typeLabel", connectors.typeLabel(this.types, form.type));
        }
    }

    public onRetry(): void {
        if (this.slug) {
            void this.load(this.slug);
        }
    }

    public onReload(): void {
        if (this.slug && this.con().getProperty("/busy") !== true) {
            void this.load(this.slug, true);
        }
    }

    public async onBack(): Promise<void> {
        if (await this.leaveGuard.confirm()) {
            this.getRouter().navTo("connectors");
        }
    }

    private askDiscard(): Promise<boolean> {
        const discard = this.text("odataDiscard");
        return new Promise<boolean>((resolve) => {
            MessageBox.warning(this.text("conUnsavedLeave"), {
                title: this.text("odataUnsavedTitle"),
                actions: [discard, MessageBox.Action.CANCEL],
                emphasizedAction: discard,
                initialFocus: MessageBox.Action.CANCEL,
                onClose: (action: string | null) => {
                    if (action === discard) {
                        const model = this.con();
                        model.setProperty("/data", { ...(model.getProperty("/stored") as ConnectorForm) });
                        model.setProperty("/errors", {});
                        model.setProperty("/saveError", "");
                    }
                    resolve(action === discard);
                }
            });
        });
    }

    // --- formatters ---------------------------------------------------------

    public formatErrorState(message: string | undefined): ValueState {
        return message ? ValueState.Error : ValueState.None;
    }

    public formatProblems(problems: string[] | undefined): string {
        return problems?.length ? this.text("conProblemsLead", [problems.join("; ")]) : "";
    }

    public formatScopes(scopes: string[] | undefined): string {
        return (scopes ?? []).join(" ");
    }

    // --- editing ------------------------------------------------------------

    private clearError(field: string): void {
        this.con().setProperty(`/errors/${field}`, "");
        this.con().setProperty("/saveError", "");
    }

    public onFieldEdit(event: Event): void {
        this.clearError(String((event.getSource() as Control).data("field")));
        this.refresh();
    }

    public onEdited(): void {
        this.con().setProperty("/saveError", "");
        this.refresh();
    }

    /** Chats switched off take chat sending along: it needs them, and its
     *  switch is not editable without them. */
    public onChatsChange(): void {
        if (this.data().allow_chats !== true) {
            this.con().setProperty("/data/allow_chat_send", false);
        }
        this.clearError("allow_chat_send");
        this.refresh();
    }

    public onAudienceChange(): void {
        this.clearError("audience");
        this.refresh();
    }

    /** A new entry's type: the configuration starts over, the entry's own
     *  fields stay. */
    public onTypeChange(): void {
        const form = this.data();
        const fresh = connectors.emptyForm(form.type);
        this.con().setProperty("/data", {
            ...fresh, slug: form.slug, name: form.name, description: form.description, audience: form.audience,
            enabled: form.enabled
        });
        this.con().setProperty("/errors", {});
        this.refresh();
    }

    /** Switching on asks first what the users of the audience can then do;
     *  Cancel (the default) leaves it off. */
    public async onEnabledChange(event: Event): Promise<void> {
        const model = this.con();
        if (!(event.getSource() as Switch).getState()) {
            this.agreed = null;
            this.onEdited();
            return;
        }
        const form = this.data();
        model.setProperty("/asking", true);
        const typeName = connectors.typeLabel(this.types, form.type);
        const yes = await this.questions.askEnable(connectors.enableTexts(form, typeName));
        model.setProperty("/asking", false);
        if (!yes) {
            model.setProperty("/data/enabled", false);
        } else {
            this.agreed = { ...this.data() };
        }
        this.onEdited();
    }

    public onReplaceSecret(): void {
        this.con().setProperty("/data/replaceSecret", true);
        this.con().setProperty("/data/secret", "");
        this.refresh();
        setTimeout(() => (this.byId("conSecret") as Input | undefined)?.focus(), 0);
    }

    public onKeepSecret(): void {
        this.con().setProperty("/data/replaceSecret", false);
        this.con().setProperty("/data/secret", "");
        this.clearError("secret");
        this.refresh();
    }

    public onCopyRedirectUri(): void {
        const uri = String(this.con().getProperty("/redirectUri") ?? "");
        const clipboard = navigator.clipboard;
        if (!uri || !clipboard) {
            MessageToast.show(this.text("conCopyFailed"));
            return;
        }
        clipboard.writeText(uri).then(
            () => MessageToast.show(this.text("conCopied")),
            () => MessageToast.show(this.text("conCopyFailed")));
    }

    // --- save ---------------------------------------------------------------

    /** The refusals of `validate` as the page's texts; focuses the first. */
    private applyErrors(errors: ConnectorErrors): boolean {
        const shown: Record<string, string> = {};
        (Object.keys(errors) as ConnectorField[]).forEach((field) => {
            const text = errors[field]!;
            shown[field] = this.text(text.key, text.args);
        });
        this.con().setProperty("/errors", shown);
        if (shown.secret && this.con().getProperty("/hasSecret") === true) {
            // A new secret is asked for: its field must be there to take it.
            this.con().setProperty("/data/replaceSecret", true);
            this.refresh();
        }
        const first = FIELD_IDS.filter(([field]) => shown[field])[0];
        if (first) {
            setTimeout(() => (this.byId(first[1]) as Input | undefined)?.focus(), 0);
        }
        return Object.keys(shown).length > 0;
    }

    public async onSave(): Promise<void> {
        const model = this.con();
        if (model.getProperty("/busy") === true || model.getProperty("/asking") === true
            || model.getProperty("/loaded") !== true) {
            return;
        }
        model.setProperty("/saveError", "");
        const creating = model.getProperty("/creating") === true;
        const hasSecret = model.getProperty("/hasSecret") === true;
        const form = this.data();
        const errors = connectors.validate(form, {
            creating, hasSecret, stored: model.getProperty("/storedConfig") as Record<string, unknown> | null
        });
        if (this.applyErrors(errors)) {
            return;
        }
        if (!await this.agreesToWidening(form)) {
            return;
        }
        let saved: ConnectorSaved;
        try {
            if (creating) {
                saved = await this.callBusy(() => this.getAdminService().createConnector(connectors.toCreate(form)));
            } else {
                const expected = await this.freshStamp();
                if (!expected) {
                    return;
                }
                saved = await this.callBusy(() => this.getAdminService().updateConnector(
                    model.getProperty("/id") as string, connectors.toUpdate(form, hasSecret, expected)));
            }
        } catch (error) {
            this.showRefusal(error, creating);
            return;
        }
        this.show(saved);
        if (!this.warnIfNotLive(saved, "conReloadFailedSaved")) {
            MessageToast.show(this.text(creating ? "conCreated" : "conSaved", [saved.name]));
        }
        if (creating) {
            this.getRouter().navTo(ROUTE, { slug: saved.slug }, true);
        }
    }

    /** An entry that is on and that this save widens asks first, naming
     *  only what is new; Cancel (the default) saves nothing. */
    private async agreesToWidening(form: ConnectorForm): Promise<boolean> {
        if (!form.enabled || !this.agreed) {
            return true;
        }
        const added = connectors.wideningTexts(this.agreed, form);
        if (!added.length) {
            return true;
        }
        const model = this.con();
        model.setProperty("/asking", true);
        const yes = await this.questions.askWiden([{ key: "conWidenLead", args: [form.name || form.slug] }, ...added]);
        model.setProperty("/asking", false);
        return yes;
    }

    /** The stamp the save is checked against, when the entry is still the
     *  version the form was loaded from; otherwise the page says what happened. */
    private async freshStamp(): Promise<string | undefined> {
        const model = this.con();
        let fresh: Detail;
        try {
            fresh = await this.callBusy(() => this.getAdminService().getConnector(model.getProperty("/id") as string));
        } catch (error) {
            if (error instanceof AdminError && error.status === 404) {
                model.setProperty("/deletedElsewhere", true);
                return undefined;
            }
            throw error;
        }
        if (!fresh.updated_at || fresh.updated_at !== model.getProperty("/updated_at")) {
            model.setProperty("/changedElsewhere", true);
            return undefined;
        }
        return fresh.updated_at;
    }

    /** A 422 goes to the field it names, the rest above the form; a 404 and
     *  a 409 get their strip; the input stays. */
    private showRefusal(error: unknown, creating: boolean): void {
        const model = this.con();
        if (!(error instanceof AdminError)) {
            ErrorHandler.handle(error, this.text("conSaveFailed"));
            return;
        }
        const detail = error.detail;
        if (error.status === 422 && detail) {
            const field = connectors.fieldOfRefusal(detail);
            if (field) {
                model.setProperty("/errors", { [field]: detail });
                if (field === "secret" && model.getProperty("/hasSecret") === true) {
                    model.setProperty("/data/replaceSecret", true);
                    this.refresh();
                }
                const id = FIELD_IDS.filter(([name]) => name === field)[0];
                if (id) {
                    setTimeout(() => (this.byId(id[1]) as Input | undefined)?.focus(), 0);
                }
            } else {
                model.setProperty("/saveError", this.text("conSaveRefused", [detail]));
            }
            return;
        }
        if (error.status === 409 && creating && detail === SLUG_TAKEN) {
            model.setProperty("/errors", { slug: detail });
            return;
        }
        if (error.status === 409) {
            model.setProperty("/changedElsewhere", true);
            model.setProperty("/saveError", detail ? this.text("conSaveRefused", [detail]) : this.text("conSaveFailed"));
            return;
        }
        if (error.status === 404) {
            model.setProperty("/deletedElsewhere", true);
            return;
        }
        if (error.status === 503 && detail) {
            model.setProperty("/saveError", this.text("conSaveRefused", [detail]));
            return;
        }
        ErrorHandler.handle(error, this.text("conSaveFailed"));
    }

    // --- delete -------------------------------------------------------------

    public async onDelete(): Promise<void> {
        const model = this.con();
        if (model.getProperty("/busy") === true || model.getProperty("/exists") !== true) {
            return;
        }
        const stored = model.getProperty("/stored") as ConnectorForm;
        const deleted = await this.questions.askDelete({
            id: model.getProperty("/id") as string, name: stored.name, slug: stored.slug,
            usersEnabled: model.getProperty("/usersEnabled") as number
        });
        if (deleted) {
            model.setData(blank());
            this.getRouter().navTo("connectors");
        }
    }
}
