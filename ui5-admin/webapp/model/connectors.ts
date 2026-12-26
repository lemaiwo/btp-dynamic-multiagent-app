import type {
    ConnectorCreate, ConnectorDetail, ConnectorSecret, ConnectorSummary, ConnectorTypeInfo, ConnectorUpdate
} from "../service/connectorTypes";
import {
    microsoftConfig, microsoftEnableTexts, microsoftScopes, microsoftWidening, readMicrosoftConfig, sitesProblem, teamsProblem
} from "./connectorsMicrosoft";

/**
 * The logic of the "Connectors" pages (`/admin/api/connectors`), without a
 * view: the list rows, the form an entry is edited in and the bodies the
 * server takes, and what to ask before an entry is switched on.
 *
 * `validate` mirrors agents/connectors/config.py and the secret rules of
 * agents/connectors/store.py rule for rule and adds none: the server stays
 * the gate (the URL rules of an MCP server, `MCP_URL_ALLOWLIST`, whether an
 * agent may be offered, are its alone), and its 422 names the field
 * (`fieldOfRefusal`). A refusal here is an i18n key of a fixed text, never
 * a text that quotes what was typed.
 */

export const SLUG_RE = /^[a-z][a-z0-9_]{0,23}$/;
export const NAME_MAX = 120;
export const DESCRIPTION_MAX = 500;
const AGENT_NAME_RE = /^[a-zA-Z0-9_\- ]{1,64}$/;
const DESTINATION_NAME_RE = /^[A-Za-z0-9_.-]{1,200}$/;
const TOOL_NAME_RE = /^[A-Za-z0-9_.-]{1,64}$/;
export const MAX_TOOL_NAMES = 100;
const GUID_RE = /^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$/;
const GOOGLE_CLIENT_ID_RE = /^[A-Za-z0-9._-]{1,200}$/;
const LABEL = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?";
const DOMAIN_RE = new RegExp(`^${LABEL}(?:\\.${LABEL})+$`);
const TENANT_DOMAIN_MAX = 64;
const DOMAIN_MAX = 253;
export const MAX_DOMAINS = 20;
/** `RESERVED_TENANTS`: compared lower-cased. */
const RESERVED_TENANTS = ["common", "consumers", "organizations", "9188040d-6c67-4c5b-b112-36a304b66dad"];
export const WINDOW_DAYS_DEFAULT = 31;
export const WINDOW_DAYS_MAX = 62;
const URL_MAX = 2000;
const OAUTH_TEXT_MAX = 512;
const SECRET_MAX = 2048;
/** Control, format, surrogate and line / paragraph separator characters. */
const BAD_CHAR_RE = /[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u;
/** Python's `str.strip()`: Unicode White_Space (and the separators). */
const EDGE_RE = /^[\s\u0085\u001c-\u001f]|[\s\u0085\u001c-\u001f]$/;
const ANY_SPACE_RE = /[\s\u0085\u001c-\u001f]/;

/** The slug the detail route takes for a new entry: never a slug, which
 *  starts with a lower-case letter. */
export const NEW_SLUG = "_new";

export const TYPE_ORDER = ["mcp", "outlook_mail", "outlook_calendar", "gmail", "agent_tools", "teams", "sharepoint"];
/** The types that sign in at Microsoft Entra with a tenant and a client id. */
const MICROSOFT_TYPES = ["outlook_mail", "outlook_calendar", "teams", "sharepoint"];
export const MCP_AUTH_MODES = ["jwt", "oauth2", "destination"];

/** What the detail page edits: every field of every type, flat. Only the
 *  fields of the entry's type are sent (`toConfig`). */
export interface ConnectorForm {
    type: string;
    slug: string;
    name: string;
    description: string;
    enabled: boolean;
    audience: "everyone" | "advanced";
    // outlook_mail, outlook_calendar, gmail
    tenant: string;
    client_id: string;
    allow_send: boolean;
    recipient_domains: string;
    allow_write: boolean;
    attendee_domains: string;
    max_window_days: string;
    // teams (pins: one lower-case team id per line)
    allow_channel_read: boolean;
    allow_channel_post: boolean;
    allow_chats: boolean;
    allow_chat_send: boolean;
    teams: string;
    // sharepoint (pins: one site URL per line)
    allow_upload: boolean;
    sites: string;
    // mcp
    url: string;
    auth_mode: string;
    /** oauth2: `dcr` (the server registers itself) or `manual`. */
    oauth_mode: "dcr" | "manual";
    authorize_url: string;
    token_url: string;
    oauth_client_id: string;
    scope: string;
    destination: string;
    user_context: boolean;
    direct_tools: string;
    hidden_tools: string;
    // agent_tools
    agent: string;
    // the secret: what was typed, and whether it replaces a stored one
    secret: string;
    replaceSecret: boolean;
}

export type ConnectorField = keyof ConnectorForm;

/** A text of the page as an i18n key and its arguments. */
export interface ConnectorText {
    key: string;
    args?: string[];
}

export type ConnectorErrors = Partial<Record<ConnectorField, ConnectorText>>;

/** One row of the list. */
export interface ConnectorRow {
    id: string;
    slug: string;
    name: string;
    type: string;
    typeLabel: string;
    enabled: boolean;
    audience: string;
    usersEnabled: number;
    problems: string[];
}

function textOf(value: unknown): string {
    return typeof value === "string" ? value : "";
}

function listText(value: unknown): string {
    return Array.isArray(value) ? value.filter((item) => typeof item === "string").join(", ") : "";
}

/** The items of a list field: split at commas and whitespace (the
 *  separators of the field, not part of a value). */
export function listItems(text: string): string[] {
    return textOf(text).split(/[,\s]+/).filter((item) => item.length > 0);
}

/** The label of a type, as `GET /types` names it; the name itself without one. */
export function typeLabel(types: readonly ConnectorTypeInfo[], type: string): string {
    const info = types.filter((t) => t.type === type)[0];
    return info?.label || type;
}

/** `field -> true` of the fields `GET /types` lists for a type. */
export function fieldsOf(types: readonly ConnectorTypeInfo[], type: string): Record<string, boolean> {
    const fields: Record<string, boolean> = {};
    const info = types.filter((t) => t.type === type)[0];
    (info?.fields ?? []).forEach((field) => { fields[field.key] = true; });
    return fields;
}

export function rowsOf(summaries: readonly ConnectorSummary[] | null | undefined,
    types: readonly ConnectorTypeInfo[]): ConnectorRow[] {
    return (summaries ?? []).map((summary) => ({
        id: summary.id,
        slug: textOf(summary.slug),
        name: textOf(summary.name),
        type: textOf(summary.type),
        typeLabel: typeLabel(types, textOf(summary.type)),
        enabled: summary.enabled === true,
        audience: summary.audience === "advanced" ? "advanced" : "everyone",
        usersEnabled: typeof summary.users_enabled === "number" ? summary.users_enabled : 0,
        problems: Array.isArray(summary.problems) ? summary.problems.filter((p) => typeof p === "string") : []
    }));
}

/** A new entry's form: switched off (switching it on asks), for everyone; a
 *  Teams entry reads channel messages unless switched off. */
export function emptyForm(type = "outlook_mail"): ConnectorForm {
    return {
        type, slug: "", name: "", description: "", enabled: false, audience: "everyone",
        tenant: "", client_id: "", allow_send: false, recipient_domains: "", allow_write: false,
        attendee_domains: "", max_window_days: String(WINDOW_DAYS_DEFAULT),
        allow_channel_read: type === "teams", allow_channel_post: false, allow_chats: false, allow_chat_send: false,
        teams: "", allow_upload: false, sites: "",
        url: "", auth_mode: "jwt", oauth_mode: "dcr", authorize_url: "", token_url: "", oauth_client_id: "",
        scope: "", destination: "", user_context: false, direct_tools: "", hidden_tools: "",
        agent: "", secret: "", replaceSecret: false
    };
}

/** A stored entry as the form it is edited in. */
export function formOf(detail: ConnectorDetail): ConnectorForm {
    const form = emptyForm(textOf(detail.type));
    const config = detail.config ?? {};
    form.slug = textOf(detail.slug);
    form.name = textOf(detail.name);
    form.description = textOf(detail.description);
    form.enabled = detail.enabled === true;
    form.audience = detail.audience === "advanced" ? "advanced" : "everyone";
    if (form.type === "mcp") {
        form.url = textOf(config.url);
        form.auth_mode = textOf(config.auth_mode) || "jwt";
        const oauth = (config.oauth ?? {}) as Record<string, unknown>;
        form.oauth_mode = oauth.dcr === true || !("authorize_url" in oauth) ? "dcr" : "manual";
        form.authorize_url = textOf(oauth.authorize_url);
        form.token_url = textOf(oauth.token_url);
        form.oauth_client_id = textOf(oauth.client_id);
        form.scope = textOf(oauth.scope);
        form.destination = textOf(config.destination);
        form.user_context = config.user_context === true;
        form.direct_tools = listText(config.direct_tools);
        form.hidden_tools = listText(config.hidden_tools);
    } else if (form.type === "agent_tools") {
        form.agent = textOf(config.agent);
    } else if (form.type === "teams" || form.type === "sharepoint") {
        form.tenant = textOf(config.tenant);
        form.client_id = textOf(config.client_id);
        readMicrosoftConfig(form, config);
    } else {
        form.tenant = textOf(config.tenant);
        form.client_id = textOf(config.client_id);
        form.allow_send = config.allow_send === true;
        form.allow_write = config.allow_write === true;
        form.recipient_domains = listText(config.recipient_domains);
        form.attendee_domains = listText(config.attendee_domains);
        form.max_window_days = typeof config.max_window_days === "number"
            ? String(config.max_window_days) : String(WINDOW_DAYS_DEFAULT);
    }
    return form;
}

/** The configuration block of `form`'s type, exactly the keys the server's
 *  check of that type takes; values as typed. */
export function toConfig(form: ConnectorForm): Record<string, unknown> {
    switch (form.type) {
        case "outlook_mail":
        case "gmail": {
            const config: Record<string, unknown> = form.type === "gmail"
                ? { client_id: form.client_id, allow_send: form.allow_send === true }
                : { tenant: form.tenant, client_id: form.client_id, allow_send: form.allow_send === true };
            const domains = listItems(form.recipient_domains);
            if (domains.length) {
                config.recipient_domains = domains;
            }
            return config;
        }
        case "outlook_calendar": {
            const config: Record<string, unknown> = {
                tenant: form.tenant, client_id: form.client_id, allow_write: form.allow_write === true
            };
            const domains = listItems(form.attendee_domains);
            if (domains.length) {
                config.attendee_domains = domains;
            }
            const days = textOf(form.max_window_days).trim();
            config.max_window_days = /^\d+$/.test(days) ? Number(days) : days;
            return config;
        }
        case "agent_tools":
            return { agent: form.agent };
        case "teams":
        case "sharepoint":
            return microsoftConfig(form);
        case "mcp": {
            const config: Record<string, unknown> = { url: form.url, auth_mode: form.auth_mode };
            if (form.auth_mode === "oauth2") {
                if (form.oauth_mode === "dcr") {
                    config.oauth = { dcr: true };
                } else {
                    const oauth: Record<string, unknown> = {
                        authorize_url: form.authorize_url, token_url: form.token_url, client_id: form.oauth_client_id
                    };
                    if (form.scope.trim()) {
                        oauth.scope = form.scope;
                    }
                    config.oauth = oauth;
                }
            } else if (form.auth_mode === "destination") {
                config.destination = form.destination;
                config.user_context = form.user_context === true;
            }
            const direct = listItems(form.direct_tools);
            const hidden = listItems(form.hidden_tools);
            if (direct.length) {
                config.direct_tools = direct;
            }
            if (hidden.length) {
                config.hidden_tools = hidden;
            }
            return config;
        }
        default:
            return {};
    }
}

/** `needs_secret`: whether an entry of this configuration signs in with a
 *  client secret of its own. */
export function needsSecret(form: ConnectorForm): boolean {
    if (MICROSOFT_TYPES.indexOf(form.type) !== -1 || form.type === "gmail") {
        return true;
    }
    return form.type === "mcp" && form.auth_mode === "oauth2" && form.oauth_mode === "manual";
}

/** `sign_in_identity` of agents/connectors/store.py: the part of a
 *  configuration a stored secret belongs to (the OAuth scope is not). */
function signInIdentity(type: string, config: Record<string, unknown>): string {
    const keys: Record<string, string[]> = {
        mcp: ["url", "auth_mode", "oauth", "destination"],
        outlook_mail: ["tenant", "client_id"],
        outlook_calendar: ["tenant", "client_id"],
        teams: ["tenant", "client_id"],
        sharepoint: ["tenant", "client_id"],
        gmail: ["client_id"]
    };
    const identity: Record<string, unknown> = {};
    (keys[type] ?? []).forEach((key) => {
        let value = config[key];
        if (key === "oauth" && value && typeof value === "object") {
            const oauth = { ...(value as Record<string, unknown>) };
            delete oauth.scope;
            value = Object.keys(oauth).sort().map((k) => [k, oauth[k]]);
        }
        identity[key] = value === undefined ? null : value;
    });
    return JSON.stringify(identity);
}

/** Whether `form` points a stored secret at another sign-in than the one
 *  it was entered for (`stored`: the configuration as loaded). The server
 *  then needs a new secret in the same save. */
export function identityChanged(stored: Record<string, unknown>, form: ConnectorForm): boolean {
    return signInIdentity(form.type, stored) !== signInIdentity(form.type, toConfig(form));
}

/** The secret of a save, or undefined: absent keeps the stored one. */
export function secretOf(form: ConnectorForm, hasSecret: boolean): ConnectorSecret | undefined {
    if (!needsSecret(form)) {
        return undefined;
    }
    if (hasSecret && !form.replaceSecret) {
        return undefined; // absent: the server keeps it
    }
    return form.secret ? { client_secret: form.secret } : undefined;
}

export function toCreate(form: ConnectorForm): ConnectorCreate {
    const body: ConnectorCreate = {
        slug: form.slug, type: form.type, name: form.name, description: form.description,
        enabled: form.enabled === true, audience: form.audience, config: toConfig(form)
    };
    const secret = secretOf(form, false);
    if (secret) {
        body.secret = secret;
    }
    return body;
}

export function toUpdate(form: ConnectorForm, hasSecret: boolean, expected: string): ConnectorUpdate {
    const body: ConnectorUpdate = {
        name: form.name, description: form.description, enabled: form.enabled === true,
        audience: form.audience, config: toConfig(form), expected_updated_at: expected
    };
    const secret = secretOf(form, hasSecret);
    if (secret) {
        body.secret = secret;
    }
    return body;
}

// --- the checks, in the server's order -------------------------------------

function nameProblem(value: string): string {
    if (!value.trim()) {
        return "conErrNameRequired";
    }
    if (EDGE_RE.test(value)) {
        return "conErrNameEdge";
    }
    if (BAD_CHAR_RE.test(value)) {
        return "conErrNameOneLine";
    }
    return value.length > NAME_MAX ? "conErrNameTooLong" : "";
}

function descriptionProblem(value: string): string {
    if (value && EDGE_RE.test(value)) {
        return "conErrDescriptionEdge";
    }
    if (BAD_CHAR_RE.test(value.replace(/[\n\t]/g, ""))) {
        return "conErrDescriptionChars";
    }
    return value.length > DESCRIPTION_MAX ? "conErrDescriptionTooLong" : "";
}

function isDomain(value: string, max: number): boolean {
    return value.length > 0 && value.length <= max && DOMAIN_RE.test(value);
}

function domainsProblem(text: string): ConnectorText | undefined {
    const items = listItems(text);
    if (items.length > MAX_DOMAINS) {
        return { key: "conErrDomainsTooMany", args: [String(MAX_DOMAINS)] };
    }
    for (let i = 0; i < items.length; i++) {
        if (!isDomain(items[i], DOMAIN_MAX)) {
            return { key: "conErrDomainInvalid", args: [String(i + 1)] };
        }
        if (items.indexOf(items[i]) !== i) {
            return { key: "conErrDomainTwice", args: [String(i + 1)] };
        }
    }
    return undefined;
}

function toolsProblem(text: string): ConnectorText | undefined {
    const items = listItems(text);
    if (items.length > MAX_TOOL_NAMES) {
        return { key: "conErrToolsTooMany", args: [String(MAX_TOOL_NAMES)] };
    }
    for (let i = 0; i < items.length; i++) {
        if (!TOOL_NAME_RE.test(items[i])) {
            return { key: "conErrToolInvalid", args: [String(i + 1)] };
        }
        if (items.indexOf(items[i]) !== i) {
            return { key: "conErrToolTwice", args: [String(i + 1)] };
        }
    }
    return undefined;
}

function oauthTextOk(value: string): boolean {
    return value.length > 0 && value.length <= OAUTH_TEXT_MAX && !EDGE_RE.test(value) && !BAD_CHAR_RE.test(value);
}

function configProblems(form: ConnectorForm, errors: ConnectorErrors): void {
    const set = (field: ConnectorField, text: ConnectorText | string | undefined): void => {
        if (text && !errors[field]) {
            errors[field] = typeof text === "string" ? { key: text } : text;
        }
    };
    if (MICROSOFT_TYPES.indexOf(form.type) !== -1) {
        const tenant = textOf(form.tenant);
        const tenantOk = RESERVED_TENANTS.indexOf(tenant.toLowerCase()) === -1
            && (GUID_RE.test(tenant) || isDomain(tenant, TENANT_DOMAIN_MAX));
        set("tenant", tenantOk ? "" : "conErrTenant");
        set("client_id", GUID_RE.test(textOf(form.client_id)) ? "" : "conErrMicrosoftClientId");
    }
    if (form.type === "gmail") {
        set("client_id", GOOGLE_CLIENT_ID_RE.test(textOf(form.client_id)) ? "" : "conErrGoogleClientId");
    }
    if (form.type === "outlook_mail" || form.type === "gmail") {
        set("recipient_domains", domainsProblem(form.recipient_domains));
    }
    if (form.type === "outlook_calendar") {
        const days = textOf(form.max_window_days).trim();
        const number = /^\d+$/.test(days) ? Number(days) : NaN;
        set("max_window_days", number >= 1 && number <= WINDOW_DAYS_MAX
            ? "" : { key: "conErrWindowDays", args: [String(WINDOW_DAYS_MAX)] });
        set("attendee_domains", domainsProblem(form.attendee_domains));
    }
    if (form.type === "teams") {
        set("allow_chat_send", form.allow_chat_send && !form.allow_chats ? "conErrChatSendNeedsChats" : "");
        set("teams", teamsProblem(form.teams));
    }
    if (form.type === "sharepoint") {
        set("sites", sitesProblem(form.sites));
    }
    if (form.type === "agent_tools") {
        const agent = textOf(form.agent);
        set("agent", AGENT_NAME_RE.test(agent) && agent === agent.trim() ? "" : "conErrAgent");
    }
    if (form.type === "mcp") {
        const url = textOf(form.url);
        if (!url.trim()) {
            set("url", "conErrUrlRequired");
        } else if (url.length > URL_MAX) {
            set("url", "conErrUrlTooLong");
        } else if (url.trim().toLowerCase().startsWith("builtin")) {
            set("url", "conErrUrlBuiltin");
        }
        set("auth_mode", MCP_AUTH_MODES.indexOf(form.auth_mode) === -1 ? "conErrAuthMode" : "");
        if (form.auth_mode === "oauth2" && form.oauth_mode === "manual") {
            set("authorize_url", oauthTextOk(textOf(form.authorize_url)) ? "" : "conErrOAuth");
            set("token_url", oauthTextOk(textOf(form.token_url)) ? "" : "conErrOAuth");
            set("oauth_client_id", oauthTextOk(textOf(form.oauth_client_id)) ? "" : "conErrOAuth");
            const scope = textOf(form.scope);
            set("scope", scope.length > OAUTH_TEXT_MAX || BAD_CHAR_RE.test(scope) ? "conErrOAuth" : "");
        }
        if (form.auth_mode === "destination") {
            set("destination", DESTINATION_NAME_RE.test(textOf(form.destination)) ? "" : "conErrDestination");
        }
        set("direct_tools", toolsProblem(form.direct_tools));
        set("hidden_tools", toolsProblem(form.hidden_tools));
        const direct = listItems(form.direct_tools);
        const both = listItems(form.hidden_tools).findIndex((name) => direct.indexOf(name) !== -1);
        set("hidden_tools", both === -1 ? undefined : { key: "conErrHiddenAlsoDirect", args: [String(both + 1)] });
    }
}

function secretProblem(form: ConnectorForm, hasSecret: boolean, stored: Record<string, unknown> | null): string {
    if (!needsSecret(form)) {
        return "";
    }
    const secret = textOf(form.secret);
    if (!hasSecret || form.replaceSecret) {
        if (secret) {
            return secret.length > SECRET_MAX || ANY_SPACE_RE.test(secret) || BAD_CHAR_RE.test(secret)
                ? "conErrSecretInvalid" : "";
        }
        // Replace pressed and nothing typed: not a silent keep.
        if (hasSecret) {
            return "conErrSecretReplaceEmpty";
        }
        return form.enabled ? "conErrSecretRequired" : "";
    }
    // The stored secret is kept: only for the sign-in it was entered for.
    return stored && identityChanged(stored, form) ? "conErrSecretNewSignIn" : "";
}

/**
 * What the server would refuse in `form`, field by field, before it is
 * sent: the first problem of each field. `creating`: the slug is checked
 * (it cannot change afterwards). `hasSecret` and `stored` (the stored
 * configuration): whether the secret may be kept as it is.
 */
export function validate(form: ConnectorForm, options: {
    creating: boolean; hasSecret: boolean; stored: Record<string, unknown> | null;
}): ConnectorErrors {
    const errors: ConnectorErrors = {};
    if (options.creating && !SLUG_RE.test(textOf(form.slug))) {
        errors.slug = { key: "conErrSlug" };
    }
    if (TYPE_ORDER.indexOf(form.type) === -1) {
        errors.type = { key: "conErrType" };
    }
    const name = nameProblem(textOf(form.name));
    if (name) {
        errors.name = { key: name, args: [String(NAME_MAX)] };
    }
    const description = descriptionProblem(textOf(form.description));
    if (description) {
        errors.description = { key: description, args: [String(DESCRIPTION_MAX)] };
    }
    configProblems(form, errors);
    const secret = secretProblem(form, options.hasSecret, options.stored);
    if (secret) {
        errors.secret = { key: secret };
    }
    return errors;
}

/** The form field a server refusal names (`<field>: <rule>`, the field of
 *  agents/connectors/config.py and store.py), or "" for one the page shows
 *  above the form (`body:`, `config:`, a 409). */
export function fieldOfRefusal(detail: string): ConnectorField | "" {
    const match = /^([a-z_]+)(?:\.([a-z_]+))?(?:\[\d+\])?:/.exec(textOf(detail));
    if (!match) {
        return "";
    }
    const [, head, sub] = match;
    if (head === "secret") {
        return "secret";
    }
    if (head !== "config") {
        return ["slug", "type", "name", "description", "enabled", "audience"].indexOf(head) === -1
            ? "" : head as ConnectorField;
    }
    if (sub === "oauth") {
        return "authorize_url";
    }
    const known: ConnectorField[] = [
        "tenant", "client_id", "allow_send", "recipient_domains", "allow_write", "attendee_domains",
        "max_window_days", "url", "auth_mode", "destination", "user_context", "direct_tools", "hidden_tools", "agent",
        "allow_channel_read", "allow_channel_post", "allow_chats", "allow_chat_send", "teams", "allow_upload", "sites"
    ];
    return sub && known.indexOf(sub as ConnectorField) !== -1 ? sub as ConnectorField : "";
}

/** The sign-in an entry of this configuration uses (`ConnectorType.kind`):
 *  `personal` (each user signs in), `single_sign_on` (the user's own
 *  token), `shared` (one technical user), `agent_tools`. */
export function kindOf(form: ConnectorForm): string {
    if (form.type === "agent_tools") {
        return "agent_tools";
    }
    if (form.type !== "mcp") {
        return "personal";
    }
    if (form.auth_mode === "oauth2") {
        return "personal";
    }
    return form.auth_mode === "destination" && form.user_context !== true ? "shared" : "single_sign_on";
}

/**
 * What switching `form` on lets the users of its audience do, as i18n
 * texts in their order: who, what they can then use, and what waits for
 * their confirmation. The question before the switch is these lines.
 */
export function enableTexts(form: ConnectorForm, typeName: string): ConnectorText[] {
    const texts: ConnectorText[] = [{
        key: form.audience === "advanced" ? "conEnableWhoAdvanced" : "conEnableWhoEveryone",
        args: [form.name || form.slug, typeName]
    }];
    switch (form.type) {
        case "outlook_mail":
            texts.push({ key: "conEnableMailRead" });
            texts.push({ key: form.allow_send ? "conEnableMailSend" : "conEnableMailNoSend" });
            break;
        case "gmail":
            texts.push({ key: "conEnableGmailRead" });
            texts.push({ key: form.allow_send ? "conEnableMailSend" : "conEnableMailNoSend" });
            break;
        case "outlook_calendar":
            texts.push({ key: "conEnableCalendarRead" });
            texts.push({ key: form.allow_write ? "conEnableCalendarWrite" : "conEnableCalendarNoWrite" });
            break;
        case "agent_tools":
            texts.push({ key: "conEnableAgentTools", args: [form.agent] });
            break;
        case "mcp":
            texts.push({ key: `conEnableMcpKind_${kindOf(form)}` });
            texts.push({ key: listItems(form.direct_tools).length ? "conEnableMcpDirect" : "conEnableMcpConfirm" });
            break;
        case "teams":
        case "sharepoint":
            texts.push(...microsoftEnableTexts(form));
            break;
        default:
            break;
    }
    return texts;
}

/** The scopes a sign-in of `form` asks for, from what `GET /types` answers
 *  for its type (the least set, every switch off): the `scopes()` rule of
 *  agents/connectors/types.py. Outlook mail adds `Mail.Send` with
 *  `allow_send`; the calendar asks `Calendars.ReadWrite` in place of
 *  `Calendars.Read` with `allow_write`; Teams adds one scope per switch
 *  (`ChannelMessage.Read.All` only with channel reads), SharePoint asks
 *  `Files.ReadWrite.All` in place of `Files.Read.All` with `allow_upload`;
 *  the other types ask the same. */
export function scopesFor(form: ConnectorForm, described: readonly string[]): string[] {
    if (form.type === "teams" || form.type === "sharepoint") {
        return microsoftScopes(form, described);
    }
    if (form.type === "outlook_mail" && form.allow_send && described.indexOf("Mail.Send") === -1) {
        return [...described, "Mail.Send"];
    }
    if (form.type === "outlook_calendar" && form.allow_write) {
        return described.map((scope) => (scope === "Calendars.Read" ? "Calendars.ReadWrite" : scope));
    }
    return [...described];
}

function windowDays(value: string): number {
    const days = Number(value);
    return Number.isInteger(days) && value.trim() !== "" ? days : WINDOW_DAYS_DEFAULT;
}

/** What `after` lets users of a switched-on entry do that `before` did not:
 *  a wider audience, sending or calendar writes allowed, a domain list that
 *  gains a domain or is emptied (an empty list restricts nothing), a longer
 *  calendar window, another MCP server or identity, a tool that runs without
 *  a confirmation or is no longer hidden, another agent's tools, a Teams or
 *  SharePoint switch turned on or pin list emptied or extended. Empty when
 *  the save only narrows or changes texts. */
export function wideningTexts(before: ConnectorForm, after: ConnectorForm): ConnectorText[] {
    const texts: ConnectorText[] = [];
    if (before.audience === "advanced" && after.audience === "everyone") {
        texts.push({ key: "conWidenAudience", args: [after.name || after.slug] });
    }
    const added = (was: string, now: string) => {
        const old = new Set(listItems(was));
        return listItems(now).filter((item) => !old.has(item));
    };
    const domains = (was: string, now: string) => {
        if (!listItems(was).length) {
            return;
        }
        if (!listItems(now).length) {
            texts.push({ key: "conWidenDomainsAny" });
            return;
        }
        const more = added(was, now);
        if (more.length) {
            texts.push({ key: "conWidenDomainsAdded", args: [more.join(", ")] });
        }
    };
    switch (after.type) {
        case "outlook_mail":
        case "gmail":
            if (!before.allow_send && after.allow_send) {
                texts.push({ key: "conEnableMailSend" });
            }
            domains(before.recipient_domains, after.recipient_domains);
            break;
        case "outlook_calendar":
            if (!before.allow_write && after.allow_write) {
                texts.push({ key: "conEnableCalendarWrite" });
            }
            domains(before.attendee_domains, after.attendee_domains);
            if (windowDays(after.max_window_days) > windowDays(before.max_window_days)) {
                texts.push({ key: "conWidenWindow", args: [String(windowDays(after.max_window_days))] });
            }
            break;
        case "agent_tools":
            if (before.agent !== after.agent) {
                texts.push({ key: "conEnableAgentTools", args: [after.agent] });
            }
            break;
        case "teams":
        case "sharepoint":
            texts.push(...microsoftWidening(before, after));
            break;
        case "mcp": {
            if (before.url.trim() !== after.url.trim()) {
                texts.push({ key: "conWidenMcpUrl", args: [after.url.trim()] });
            }
            if (kindOf(before) !== kindOf(after)) {
                texts.push({ key: `conEnableMcpKind_${kindOf(after)}` });
            }
            const direct = added(before.direct_tools, after.direct_tools);
            if (direct.length) {
                texts.push({ key: "conWidenDirectAdded", args: [direct.join(", ")] });
            }
            const shown = added(after.hidden_tools, before.hidden_tools);
            if (shown.length) {
                texts.push({ key: "conWidenHiddenRemoved", args: [shown.join(", ")] });
            }
            break;
        }
        default:
            break;
    }
    return texts;
}

/** Whether two forms hold the same values, field by field (the secret
 *  typed counts: it is unsaved input). */
export function sameForm(a: ConnectorForm, b: ConnectorForm): boolean {
    return (Object.keys(emptyForm()) as ConnectorField[]).every((field) => a[field] === b[field]);
}

export default {
    rowsOf, typeLabel, fieldsOf, emptyForm, formOf, toConfig, needsSecret, identityChanged, secretOf, toCreate,
    toUpdate, validate, fieldOfRefusal, kindOf, enableTexts, wideningTexts, scopesFor, sameForm, listItems
};
