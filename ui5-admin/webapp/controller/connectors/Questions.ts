import MessageBox from "sap/m/MessageBox";
import MessageToast from "sap/m/MessageToast";
import type AdminService from "../../service/AdminService";
import ErrorHandler from "../../service/ErrorHandler";
import type { ReloadOutcome } from "../../service/types";
import type { ConnectorText } from "../../model/connectors";

/** What the questions need of their page. */
export interface QuestionsHost {
    text(key: string, args?: (string | number)[]): string;
    service(): AdminService;
    busy<T>(work: () => Promise<T>): Promise<T>;
    warnIfNotLive(outcome: ReloadOutcome | undefined, leadKey: string): boolean;
}

/**
 * The questions of the connector page: before an entry is switched on (what
 * the users of its audience can then do), before a save widens an entry that
 * is on (what is new), and before it is deleted. Cancel is the default of all.
 */
export default class Questions {

    public constructor(private readonly host: QuestionsHost) {}

    /** Resolves true when the admin switches the entry on. */
    public askEnable(texts: ConnectorText[]): Promise<boolean> {
        return this.ask(texts, "conEnableTitle", "conEnableConfirm");
    }

    /** Resolves true when the admin saves a change that widens an entry that
     *  is on; `texts` name only what is new. */
    public askWiden(texts: ConnectorText[]): Promise<boolean> {
        return this.ask(texts, "conWidenTitle", "conWidenConfirm");
    }

    private ask(texts: ConnectorText[], titleKey: string, confirmKey: string): Promise<boolean> {
        const host = this.host;
        const confirm = host.text(confirmKey);
        return new Promise<boolean>((resolve) => {
            MessageBox.warning(texts.map((part) => host.text(part.key, part.args)).join("\n\n"), {
                title: host.text(titleKey),
                actions: [confirm, MessageBox.Action.CANCEL],
                initialFocus: MessageBox.Action.CANCEL,
                onClose: (action: string | null) => resolve(action === confirm)
            });
        });
    }

    /**
     * Asks, naming the entry and how many users enabled it, then deletes.
     * Resolves true when it was deleted (`done` was called).
     */
    public askDelete(entry: { id: string; name: string; slug: string; usersEnabled: number }): Promise<boolean> {
        const host = this.host;
        const remove = host.text("delete");
        return new Promise<boolean>((resolve) => {
            MessageBox.warning(host.text("conDeleteText", [entry.name, entry.slug, entry.usersEnabled]), {
                title: host.text("conDeleteTitle"),
                actions: [remove, MessageBox.Action.CANCEL],
                initialFocus: MessageBox.Action.CANCEL,
                onClose: (action: string | null) => {
                    if (action !== remove) {
                        resolve(false);
                        return;
                    }
                    void this.remove(entry).then(resolve);
                }
            });
        });
    }

    private async remove(entry: { id: string; name: string }): Promise<boolean> {
        let outcome: ReloadOutcome;
        try {
            outcome = await this.host.busy(() => this.host.service().deleteConnector(entry.id));
        } catch (error) {
            ErrorHandler.handle(error, this.host.text("conDeleteFailed"));
            return false;
        }
        if (!this.host.warnIfNotLive(outcome, "conReloadFailedDeleted")) {
            MessageToast.show(this.host.text("conDeleted", [entry.name]));
        }
        return true;
    }
}
