import oauthConfig from "../../model/oauthConfig";
import validators from "../../model/validators";
import type { McpServer } from "../../service/types";

/** The two comma-separated fields under `server>/ariba`. */
export interface AribaEntryState {
    typesText: string;
    statusesText: string;
}

/**
 * The server dialog's event type and status pins of a `builtin:ariba` entry
 * (`agents/ariba_filter.py`). The fields are text under `server>/ariba`,
 * apart from `server>/oauth`, so that no list of another toolset's block is
 * bound to a text input; the rules are `model/validators.ts` and the server's.
 * Kept apart from `AgentDetail.controller.ts`, which only hands over.
 */
export default class AribaEntryPart {

    /** The fields a dialog opened for `server` starts from. */
    public begin(server: McpServer): AribaEntryState {
        const oauth = (validators.isAriba(server.url) ? server.oauth : undefined) as
            Record<string, unknown> | undefined;
        return {
            typesText: oauthConfig.formatEventPins(oauth?.event_types),
            statusesText: oauthConfig.formatEventPins(oauth?.event_statuses)
        };
    }

    /**
     * Puts what the two fields hold now into `oauthRaw` as lists, and drops
     * any stored list first: a blank field sends no key at all.
     */
    public apply(url: string, form: AribaEntryState | undefined, oauthRaw: Record<string, unknown>): void {
        delete oauthRaw.event_types;
        delete oauthRaw.event_statuses;
        if (!validators.isAriba(url) || !form) {
            return;
        }
        const types = oauthConfig.parseEventPins(form.typesText);
        const statuses = oauthConfig.parseEventPins(form.statusesText);
        if (types) {
            oauthRaw.event_types = types;
        }
        if (statuses) {
            oauthRaw.event_statuses = statuses;
        }
    }
}
