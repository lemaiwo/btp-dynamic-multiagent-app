import type { ConnectorForm, ConnectorText } from "./connectors";

/**
 * The connector types `teams` (Microsoft Teams) and `sharepoint` (SharePoint
 * and OneDrive files) of the "Connectors" pages: their pin lists, the checks
 * of `_check_teams` / `_check_sharepoint` (agents/connectors/config.py and
 * `files_contract.is_site_url`) rule for rule, adding none, what switching an
 * entry on lets its users do, what a save widens, and the scopes a sign-in
 * asks (`TeamsType.scopes`, `SharePointType.scopes` of types.py).
 *
 * A pin list is edited one item per line; each line is sent exactly as
 * typed (never trimmed or lower-cased): the server judges it. A blank line
 * is a separator, not a value.
 */

export const MAX_TEAMS_PINS = 50;
export const MAX_SITE_PINS = 20;
/** `TEAM_ID_RE` of config.py: a lower-case GUID. */
const TEAM_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
/** `SITE_URL_RE` of files_contract.py. */
const SITE_URL_RE = /^https:\/\/([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.sharepoint\.com(?:\/(?:sites|teams)\/([A-Za-z0-9_.-]{1,128}))?$/;

/** The items of a one-per-line list: split at line breaks, blank lines
 *  dropped, every other line as typed. */
export function lineItems(text: string): string[] {
    return (typeof text === "string" ? text : "").split(/\r\n|\r|\n/).filter((line) => line.trim().length > 0);
}

/** A stored list as the text it is edited in: one item per line. */
export function lineText(value: unknown): string {
    return Array.isArray(value) ? value.filter((item) => typeof item === "string").join("\n") : "";
}

/** `files_contract.is_site_url`: a lower-case host on sharepoint.com that is
 *  not a `-my` OneDrive host, optionally `/sites/<name>` or `/teams/<name>`,
 *  nothing else; a name of dots only is refused. */
export function isSiteUrl(value: string): boolean {
    const match = SITE_URL_RE.exec(value);
    if (!match) {
        return false;
    }
    if (match[1].endsWith("-my")) {
        return false;
    }
    return match[2] === undefined || match[2].replace(/^\.+|\.+$/g, "") !== "";
}

/** `_pin_list` and the item loop of `_check_teams` / `_check_sharepoint`,
 *  in the server's order: the count, then each item, then repeats. */
function pinsProblem(items: string[], max: number, keys: { many: string; bad: string; twice: string },
    valid: (item: string) => boolean, same: (item: string) => string): ConnectorText | undefined {
    if (items.length > max) {
        return { key: keys.many, args: [String(max)] };
    }
    const seen = new Set<string>();
    for (let i = 0; i < items.length; i++) {
        if (!valid(items[i])) {
            return { key: keys.bad, args: [String(i + 1)] };
        }
        if (seen.has(same(items[i]))) {
            return { key: keys.twice, args: [String(i + 1)] };
        }
        seen.add(same(items[i]));
    }
    return undefined;
}

export function teamsProblem(text: string): ConnectorText | undefined {
    return pinsProblem(lineItems(text), MAX_TEAMS_PINS,
        { many: "conErrTeamsTooMany", bad: "conErrTeamId", twice: "conErrTeamTwice" },
        (item) => TEAM_ID_RE.test(item), (item) => item);
}

export function sitesProblem(text: string): ConnectorText | undefined {
    return pinsProblem(lineItems(text), MAX_SITE_PINS,
        { many: "conErrSitesTooMany", bad: "conErrSiteInvalid", twice: "conErrSiteTwice" },
        isSiteUrl, (item) => item.toLowerCase());
}

/** The configuration block of a `teams` or `sharepoint` form. */
export function microsoftConfig(form: ConnectorForm): Record<string, unknown> {
    if (form.type === "teams") {
        const config: Record<string, unknown> = {
            tenant: form.tenant, client_id: form.client_id,
            allow_channel_read: form.allow_channel_read === true, allow_channel_post: form.allow_channel_post === true,
            allow_chats: form.allow_chats === true, allow_chat_send: form.allow_chat_send === true
        };
        const pins = lineItems(form.teams);
        if (pins.length) {
            config.teams = pins;
        }
        return config;
    }
    const config: Record<string, unknown> = {
        tenant: form.tenant, client_id: form.client_id, allow_upload: form.allow_upload === true
    };
    const sites = lineItems(form.sites);
    if (sites.length) {
        config.sites = sites;
    }
    return config;
}

/** Reads a stored `teams` or `sharepoint` configuration into `form`;
 *  channel reads are on unless stored as `false` (the gate writes them out,
 *  and absent reads as on). */
export function readMicrosoftConfig(form: ConnectorForm, config: Record<string, unknown>): void {
    if (form.type === "teams") {
        form.allow_channel_read = config.allow_channel_read !== false;
        form.allow_channel_post = config.allow_channel_post === true;
        form.allow_chats = config.allow_chats === true;
        form.allow_chat_send = config.allow_chat_send === true;
        form.teams = lineText(config.teams);
    } else {
        form.allow_upload = config.allow_upload === true;
        form.sites = lineText(config.sites);
    }
}

/** What switching a `teams` or `sharepoint` entry on lets its users do,
 *  after the line that says who. */
export function microsoftEnableTexts(form: ConnectorForm): ConnectorText[] {
    const texts: ConnectorText[] = [];
    if (form.type === "sharepoint") {
        const sites = lineItems(form.sites);
        texts.push(sites.length ? { key: "conEnableFilesReadSites", args: [String(sites.length)] } : { key: "conEnableFilesRead" });
        texts.push({ key: "conEnableFilesPdf" });
        texts.push({ key: form.allow_upload ? "conEnableFilesUpload" : "conEnableFilesNoUpload" });
        return texts;
    }
    const pins = lineItems(form.teams);
    texts.push(pins.length ? { key: "conEnableTeamsListOnly", args: [String(pins.length)] } : { key: "conEnableTeamsList" });
    texts.push({ key: form.allow_channel_read ? "conEnableTeamsChannelRead" : "conEnableTeamsNoChannelRead" });
    texts.push({ key: form.allow_chats ? "conEnableTeamsChats" : "conEnableTeamsNoChats" });
    if (form.allow_chats) {
        texts.push({ key: form.allow_chat_send ? "conEnableTeamsChatSend" : "conEnableTeamsNoChatSend" });
    }
    texts.push({ key: postKey(form) });
    if (form.allow_channel_read) {
        texts.push({ key: "conEnableAdminConsent" });
    }
    return texts;
}

function postKey(form: ConnectorForm): string {
    if (!form.allow_channel_post) {
        return "conEnableTeamsNoPost";
    }
    return form.allow_channel_read ? "conEnableTeamsPost" : "conEnableTeamsPostNoReplies";
}

/** The scopes of a `teams` or `sharepoint` sign-in, from the least set
 *  `GET /types` answers (Teams without channel reads). */
export function microsoftScopes(form: ConnectorForm, described: readonly string[]): string[] {
    if (form.type === "sharepoint") {
        return form.allow_upload
            ? described.map((scope) => (scope === "Files.Read.All" ? "Files.ReadWrite.All" : scope)) : [...described];
    }
    const scopes = [...described];
    const add = (scope: string, on: boolean) => {
        if (on && scopes.indexOf(scope) === -1) {
            scopes.push(scope);
        }
    };
    add("ChannelMessage.Read.All", form.allow_channel_read === true);
    add("ChannelMessage.Send", form.allow_channel_post === true);
    add("Chat.Read", form.allow_chats === true);
    add("ChatMessage.Send", form.allow_chats === true && form.allow_chat_send === true);
    return scopes;
}

/** A pin list widens when it is emptied (an empty list restricts nothing)
 *  or gains an item; `same` is how two items compare. */
function pinsWidening(was: string, now: string, keys: { any: string; added: string },
    same: (item: string) => string, texts: ConnectorText[]): void {
    const before = lineItems(was);
    if (!before.length) {
        return;
    }
    const after = lineItems(now);
    if (!after.length) {
        texts.push({ key: keys.any });
        return;
    }
    const old = new Set(before.map(same));
    const added = after.filter((item) => !old.has(same(item)));
    if (added.length) {
        texts.push({ key: keys.added, args: [added.join(", ")] });
    }
}

/** What a save of a switched-on `teams` or `sharepoint` entry lets its users
 *  do that it did not: a switch turned on (channel reads with the consent
 *  they need, and the replies they add to posting that was on already), a
 *  pin list emptied or extended. */
export function microsoftWidening(before: ConnectorForm, after: ConnectorForm): ConnectorText[] {
    const texts: ConnectorText[] = [];
    if (after.type === "sharepoint") {
        if (!before.allow_upload && after.allow_upload) {
            texts.push({ key: "conEnableFilesUpload" });
        }
        pinsWidening(before.sites, after.sites, { any: "conWidenSitesAny", added: "conWidenSitesAdded" },
            (item) => item.toLowerCase(), texts);
        return texts;
    }
    if (!before.allow_channel_read && after.allow_channel_read) {
        texts.push({ key: "conEnableTeamsChannelRead" }, { key: "conEnableAdminConsent" });
    }
    if (!before.allow_channel_post && after.allow_channel_post) {
        texts.push({ key: postKey(after) });
    } else if (after.allow_channel_post && !before.allow_channel_read && after.allow_channel_read) {
        // Posting was on already; channel reads now also offer replies.
        texts.push({ key: "conEnableTeamsPost" });
    }
    if (!before.allow_chats && after.allow_chats) {
        texts.push({ key: "conEnableTeamsChats" });
    }
    const sent = (form: ConnectorForm) => form.allow_chats && form.allow_chat_send;
    if (!sent(before) && sent(after)) {
        texts.push({ key: "conEnableTeamsChatSend" });
    }
    pinsWidening(before.teams, after.teams, { any: "conWidenTeamsAny", added: "conWidenTeamsAdded" }, (item) => item, texts);
    return texts;
}
