import type { ConnectorDetail, ConnectorTypeInfo } from "com/agent/admin/service/connectorTypes";

type Json = (body: unknown, status?: number, headers?: Record<string, string>) => Promise<Response>;
type Body = Record<string, unknown>;

/** The fixed texts of agents/connectors/store.py and admin_routes.py. */
export const SLUG_TAKEN = "a connector of this slug exists";
export const FIXED_FIELDS = "The slug and type of a connector cannot change";
export const STALE_TEXT = "The connector was changed meanwhile: reload it";
export const NOT_FOUND = "No such connector";
export const SECRET_FOR_NEW_SIGN_IN = "secret: required when the sign-in settings change";
export const SECRET_REQUIRED = "secret: required to enable this connector";
export const BODY_KEYS = "body: holds a key a connector does not have";
export const PROBLEM_SECRET = "no client secret is stored";
export const AGENT_TIER = "audience: must be advanced: the agent is of tier advanced";
export const REDIRECT_URI = "https://agents.example.com/oauth/callback";
export const SECRET_NOT_STORED = "the secret could not be stored";
export const PROBLEM_AGENT_TIER = "the agent it offers is of tier advanced; set the audience to advanced";
/** `config.agent_tools_problem` for the entries the journeys reach. */
const NEVER_URLS = ["builtin:hana", "builtin:ariba", "builtin:reconcile"];
const SENDING_URLS = ["builtin:outlook", "builtin:gmail", "builtin:teams", "builtin:slack", "builtin:smtp"];
/** `WRITE_SWITCHES` of config.py: every other built-in write switch. */
const WRITE_SWITCHES: Record<string, string[]> = {
    "builtin:git": ["allow_push", "allow_pull_request"],
    "builtin:jira": ["allow_comment"],
    "builtin:bitbucket": ["allow_comment"],
    "builtin:sharepoint": ["allow_upload"]
};

const SLUG_RE = /^[a-z][a-z0-9_]{0,23}$/;
const GUID_RE = /^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$/;
const TYPES_ORDER = ["mcp", "outlook_mail", "outlook_calendar", "gmail", "agent_tools"];
const CREATE_KEYS = ["slug", "type", "name", "description", "enabled", "audience", "config", "secret"];
const UPDATE_KEYS = ["name", "description", "enabled", "audience", "config", "secret"];
const IDENTITY: Record<string, string[]> = {
    mcp: ["url", "auth_mode", "oauth", "destination"],
    outlook_mail: ["tenant", "client_id"],
    outlook_calendar: ["tenant", "client_id"],
    gmail: ["client_id"]
};

function field(key: string, kind: string, required = false, secret = false) {
    return { key, kind, required, secret };
}

/** `types.TYPES` described, in its order (agents/connectors/types.py). */
export const TYPES: ConnectorTypeInfo[] = [
    { type: "mcp", label: "MCP server", kind_by_auth: { jwt: "single_sign_on", oauth2: "personal", destination: "shared",
        "destination+user_context": "single_sign_on" },
    fields: [field("url", "url", true), field("auth_mode", "select", true), field("oauth", "object"),
        field("destination", "text"), field("user_context", "bool"), field("direct_tools", "names"),
        field("hidden_tools", "names"), field("client_secret", "text", false, true)], scopes: [] },
    { type: "outlook_mail", label: "Outlook mail", kind_by_auth: { oauth2: "personal" },
        fields: [field("tenant", "text", true), field("client_id", "guid", true), field("allow_send", "bool"),
            field("recipient_domains", "domains"), field("client_secret", "text", true, true)],
        scopes: ["offline_access", "openid", "profile", "User.Read", "Mail.ReadWrite"] },
    { type: "outlook_calendar", label: "Outlook calendar", kind_by_auth: { oauth2: "personal" },
        fields: [field("tenant", "text", true), field("client_id", "guid", true), field("allow_write", "bool"),
            field("attendee_domains", "domains"), field("max_window_days", "int"), field("client_secret", "text", true, true)],
        scopes: ["offline_access", "openid", "profile", "User.Read", "Calendars.Read", "Calendars.Read.Shared"] },
    { type: "gmail", label: "Gmail", kind_by_auth: { oauth2: "personal" },
        fields: [field("client_id", "text", true), field("allow_send", "bool"), field("recipient_domains", "domains"),
            field("client_secret", "text", true, true)],
        scopes: ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.compose"] },
    { type: "agent_tools", label: "Tools of an admin agent", kind_by_auth: { agent: "agent_tools" },
        fields: [field("agent", "select", true)], scopes: [] }
];

interface Entry {
    id: string;
    slug: string;
    type: string;
    name: string;
    description: string;
    enabled: boolean;
    audience: string;
    config: Body;
    secret: string | null;
    users_enabled: number;
    updated_at: string;
}

/** The agents the fake knows: name -> tier, enabled and MCP servers. */
export type AgentLookup = (name: string) => {
    tier: string; enabled: boolean; servers: { url: string; oauth?: Record<string, unknown> | null }[];
} | undefined;

/** A switch that holds anything but `false` / nothing (`_switch_on`). */
function switchOn(oauth: Record<string, unknown> | null | undefined, key: string): boolean {
    return !!oauth && oauth[key] !== undefined && oauth[key] !== null && oauth[key] !== false;
}

/** `agent_tools_problem` of config.py: the never-connectors, an approving
 *  Bitbucket entry, OData with allow_write, a sending entry and the
 *  further write switches of `WRITE_SWITCHES`, in the server's order. */
export function agentToolsProblem(servers: { url: string; oauth?: Record<string, unknown> | null }[]): string | null {
    for (const server of servers) {
        const url = String(server.url).trim().replace(/\/+$/, "").toLowerCase();
        const oauth = server.oauth;
        let rule: string | null = null;
        if (NEVER_URLS.indexOf(url) !== -1) {
            rule = `a ${url} entry`;
        } else if (url === "builtin:bitbucket" && switchOn(oauth, "allow_approve")) {
            rule = `a ${url} entry that approves`;
        } else if (url === "builtin:odata" && switchOn(oauth, "allow_write")) {
            rule = `a ${url} entry with allow_write`;
        } else if (SENDING_URLS.indexOf(url) !== -1 && switchOn(oauth, "allow_send")) {
            rule = `a ${url} entry with allow_send`;
        } else {
            const switched = (WRITE_SWITCHES[url] ?? []).filter((key) => switchOn(oauth, key))[0];
            if (switched) {
                rule = `a ${url} entry with ${switched}`;
            }
        }
        if (rule) {
            return `an agent offered as a connector may not hold ${rule}`;
        }
    }
    return null;
}

function needsSecret(type: string, config: Body): boolean {
    if (type === "outlook_mail" || type === "outlook_calendar" || type === "gmail") {
        return true;
    }
    const oauth = config.oauth as Body | undefined;
    return type === "mcp" && config.auth_mode === "oauth2" && !!oauth && oauth.dcr !== true;
}

function identityOf(type: string, config: Body): string {
    const out: Body = {};
    (IDENTITY[type] ?? []).forEach((key) => {
        let value = config[key];
        if (key === "oauth" && value && typeof value === "object") {
            const oauth = { ...(value as Body) };
            delete oauth.scope;
            value = Object.keys(oauth).sort().map((k) => [k, oauth[k]]);
        }
        out[key] = value ?? null;
    });
    return JSON.stringify(out);
}

/**
 * The `/admin/api/connectors` routes of the fake backend, a reading of
 * agents/connectors/admin_routes.py and store.py: the refusal texts, the
 * order of the checks, `expected_updated_at`, the kept / replaced / dropped
 * secret and `has_secret`. Of the type rules (agents/connectors/config.py)
 * it holds the ones the journeys reach: the tenant, a Microsoft client id,
 * an MCP URL, an `agent_tools` agent and its tier; the rest is the server's.
 *
 * Three entries: `work_mail` (Outlook mail, on, a stored secret, 4 users),
 * `helpdesk_tools` (the tools of btp-agent, on) and `team_tools` (an MCP
 * server, off, advanced).
 */
export default class FakeConnectors {

    public entries: Entry[] = [];
    /** What the last POST or PUT stored as the secret, by id (never answered). */
    public secrets: Record<string, string | null> = {};
    /** Scripted: the next save that carries a secret answers 503, as the
     *  route does when the secret store fails. */
    public failSecretStore = false;
    private stamp = 0;
    private nextId = 1;

    public reset(): void {
        this.failSecretStore = false;
        this.stamp = Date.parse("2026-12-01T08:00:00Z");
        this.nextId = 1;
        this.entries = [];
        this.add({ slug: "work_mail", type: "outlook_mail", name: "Work mail", description: "The user's own mailbox",
            enabled: true, audience: "everyone", users_enabled: 4, secret: "stored-secret",
            config: { tenant: "contoso.example", client_id: "11111111-2222-3333-4444-555555555555", allow_send: false } });
        this.add({ slug: "helpdesk_tools", type: "agent_tools", name: "Helpdesk tools", description: "",
            enabled: true, audience: "everyone", users_enabled: 1, secret: null, config: { agent: "btp-agent" } });
        this.add({ slug: "team_tools", type: "mcp", name: "Team tools", description: "", enabled: false,
            audience: "advanced", users_enabled: 0, secret: null,
            config: { url: "https://tools.example.com/mcp", auth_mode: "jwt" } });
    }

    private add(entry: Omit<Entry, "id" | "updated_at">): Entry {
        const stored = { ...entry, id: `c-${this.nextId++}`, updated_at: this.nextStamp() };
        this.entries.push(stored);
        this.secrets[stored.id] = stored.secret;
        return stored;
    }

    private nextStamp(): string {
        this.stamp += 1000;
        return new Date(this.stamp).toISOString().replace(".000Z", "Z");
    }

    /** The slugs of the enabled `agent_tools` entries naming `agent`. */
    public offeredAs(agent: string): string[] {
        return this.entries.filter((e) => e.type === "agent_tools" && e.enabled && e.config.agent === agent)
            .map((e) => e.slug).sort();
    }

    public bySlug(slug: string): Entry | undefined {
        return this.entries.filter((e) => e.slug === slug)[0];
    }

    private problems(entry: Entry, agents: AgentLookup): string[] {
        const problems: string[] = [];
        if (needsSecret(entry.type, entry.config) && !entry.secret) {
            problems.push(PROBLEM_SECRET);
        }
        if (entry.type === "agent_tools") {
            const agent = agents(String(entry.config.agent));
            if (!agent) {
                problems.push("the agent it offers no longer exists");
            } else {
                if (!agent.enabled) {
                    problems.push("the agent it offers is disabled");
                }
                const holds = agentToolsProblem(agent.servers);
                if (holds) {
                    problems.push(holds);
                }
                if (agent.tier === "advanced" && entry.audience === "everyone") {
                    problems.push(PROBLEM_AGENT_TIER);
                }
            }
        }
        return problems;
    }

    private summary(entry: Entry, agents: AgentLookup): Body {
        return {
            id: entry.id, slug: entry.slug, type: entry.type, name: entry.name, description: entry.description,
            enabled: entry.enabled, audience: entry.audience, users_enabled: entry.users_enabled,
            updated_at: entry.updated_at, problems: this.problems(entry, agents)
        };
    }

    private detail(entry: Entry, agents: AgentLookup): ConnectorDetail {
        return {
            ...this.summary(entry, agents), config: entry.config, has_secret: !!entry.secret,
            created_by: "tester", updated_by: "tester", created_at: "2026-12-01T08:00:00Z", redirect_uri: REDIRECT_URI
        } as unknown as ConnectorDetail;
    }

    /** `check_config` for the rules the journeys reach; a text naming the field. */
    private configProblem(type: string, config: unknown): string | null {
        if (typeof config !== "object" || config === null || Array.isArray(config)) {
            return "config: must be an object";
        }
        const c = config as Body;
        if (type === "outlook_mail" || type === "outlook_calendar") {
            const tenant = String(c.tenant ?? "");
            if (["common", "consumers", "organizations"].indexOf(tenant.toLowerCase()) !== -1
                || !(GUID_RE.test(tenant) || /^[a-z0-9-]+(\.[a-z0-9-]+)+$/.test(tenant))) {
                return "config.tenant: must be a tenant id (GUID) or a verified domain; common, consumers and organizations are refused";
            }
            if (!GUID_RE.test(String(c.client_id ?? ""))) {
                return "config.client_id: must be the application (client) id, a GUID";
            }
        }
        if (type === "mcp" && !/^https:\/\/[^/]/.test(String(c.url ?? ""))) {
            return "config: URL must use https";
        }
        return null;
    }

    /** `_clean` of store.py: keys, required fields, slug, type, then the config. */
    private clean(body: Body, keys: string[], type: string | null): string | null {
        if (Object.keys(body).some((key) => keys.indexOf(key) === -1)) {
            return BODY_KEYS;
        }
        const missing = keys.filter((key) => key !== "secret" && !(key in body))[0];
        if (missing) {
            return `${missing}: required`;
        }
        if (type === null) {
            if (typeof body.slug !== "string" || !SLUG_RE.test(body.slug)) {
                return "slug: must start with a lower-case letter and hold at most 24 lower-case letters, digits and underscores";
            }
            if (TYPES_ORDER.indexOf(String(body.type)) === -1) {
                return `type: must be one of ${TYPES_ORDER.join(", ")}`;
            }
        }
        const name = body.name;
        if (typeof name !== "string" || !name.trim()) {
            return "name: must not be empty";
        }
        if (typeof body.enabled !== "boolean") {
            return "enabled: must be true or false";
        }
        if (body.audience !== "everyone" && body.audience !== "advanced") {
            return "audience: must be everyone or advanced";
        }
        return this.configProblem(type ?? String(body.type), body.config);
    }

    private secretProblem(type: string, config: Body, secret: unknown): string | null {
        if (secret === undefined || secret === null) {
            return null;
        }
        if (!needsSecret(type, config)) {
            return "secret: this connector takes no secret";
        }
        const value = (secret as Body).client_secret;
        if (typeof value !== "string" || !value || /\s/.test(value)) {
            return "secret.client_secret: must be 1 to 2,048 characters without control characters or blanks";
        }
        return null;
    }

    /** `_check_agent_tools` of store.py. */
    private agentProblem(type: string, config: Body, audience: string, enabled: boolean,
        agents: AgentLookup): string | null {
        if (type !== "agent_tools") {
            return null;
        }
        const agent = agents(String(config.agent));
        if (!agent) {
            return "config.agent: no admin agent of this name";
        }
        const holds = enabled ? agentToolsProblem(agent.servers) : null;
        if (holds) {
            return `config.agent: ${holds}`;
        }
        return audience === "everyone" && agent.tier === "advanced" ? AGENT_TIER : null;
    }

    public handle(path: string, method: string, body: Body | undefined, json: Json, agents: AgentLookup,
        reload: { reloaded: boolean; reload_failed: boolean }): Promise<Response> | null {
        if (path !== "connectors" && !path.startsWith("connectors/")) {
            return null;
        }
        if (path === "connectors/types" && method === "GET") {
            return json(TYPES);
        }
        const keys = (type: string) => (type === "agent_tools" ? reload : { reloaded: false, reload_failed: false });
        if (path === "connectors" && method === "GET") {
            return json([...this.entries].sort((a, b) => (a.slug < b.slug ? -1 : 1))
                .map((entry) => this.summary(entry, agents)));
        }
        if (path === "connectors" && method === "POST") {
            const data = body ?? {};
            const refused = this.clean(data, CREATE_KEYS, null);
            if (refused) {
                return json({ detail: refused }, 422);
            }
            const type = String(data.type);
            const config = data.config as Body;
            const secret = this.secretProblem(type, config, data.secret);
            if (secret) {
                return json({ detail: secret }, 422);
            }
            if (data.enabled === true && needsSecret(type, config) && !data.secret) {
                return json({ detail: SECRET_REQUIRED }, 422);
            }
            const agent = this.agentProblem(type, config, String(data.audience), data.enabled === true, agents);
            if (agent) {
                return json({ detail: agent }, 422);
            }
            if (this.bySlug(String(data.slug))) {
                return json({ detail: SLUG_TAKEN }, 409);
            }
            if (data.secret && this.failSecretStore) {
                this.failSecretStore = false;
                return json({ detail: SECRET_NOT_STORED }, 503);
            }
            const entry = this.add({
                slug: String(data.slug), type, name: String(data.name), description: String(data.description),
                enabled: data.enabled === true, audience: String(data.audience), config, users_enabled: 0,
                secret: data.secret ? String((data.secret as Body).client_secret) : null
            });
            return json({ ...this.detail(entry, agents), ...keys(type) }, 201);
        }
        const id = decodeURIComponent(path.substring("connectors/".length));
        const entry = this.entries.filter((e) => e.id === id)[0];
        if (method === "GET") {
            return entry ? json(this.detail(entry, agents)) : json({ detail: NOT_FOUND }, 404);
        }
        if (method === "DELETE") {
            if (!entry) {
                return json({ detail: NOT_FOUND }, 404);
            }
            this.entries.splice(this.entries.indexOf(entry), 1);
            const outcome = keys(entry.type);
            return Promise.resolve(new Response(null, { status: 204, headers: {
                "X-OData-Reloaded": String(outcome.reloaded), "X-OData-Reload-Failed": String(outcome.reload_failed)
            } }));
        }
        if (method === "PUT") {
            const data = { ...(body ?? {}) };
            if ("slug" in data || "type" in data) {
                return json({ detail: FIXED_FIELDS }, 409);
            }
            const expected = data.expected_updated_at;
            delete data.expected_updated_at;
            if (expected === undefined || expected === null) {
                return json({ detail: STALE_TEXT }, 409);
            }
            if (!entry) {
                return json({ detail: NOT_FOUND }, 404);
            }
            if (Date.parse(String(expected)) !== Date.parse(entry.updated_at)) {
                return json({ detail: STALE_TEXT }, 409);
            }
            const refused = this.clean(data, UPDATE_KEYS, entry.type);
            if (refused) {
                return json({ detail: refused }, 422);
            }
            const config = data.config as Body;
            const secret = this.secretProblem(entry.type, config, data.secret);
            if (secret) {
                return json({ detail: secret }, 422);
            }
            const keeps = needsSecret(entry.type, config);
            const sent = data.secret ? String((data.secret as Body).client_secret) : null;
            if (keeps && entry.secret && !sent && identityOf(entry.type, entry.config) !== identityOf(entry.type, config)) {
                return json({ detail: SECRET_FOR_NEW_SIGN_IN }, 422);
            }
            if (data.enabled === true && keeps && !sent && !entry.secret) {
                return json({ detail: SECRET_REQUIRED }, 422);
            }
            const agent = this.agentProblem(entry.type, config, String(data.audience), data.enabled === true, agents);
            if (agent) {
                return json({ detail: agent }, 422);
            }
            if (sent && this.failSecretStore) {
                this.failSecretStore = false;
                return json({ detail: SECRET_NOT_STORED }, 503);
            }
            Object.assign(entry, {
                name: data.name, description: data.description, enabled: data.enabled, audience: data.audience, config,
                updated_at: this.nextStamp()
            });
            entry.secret = sent ?? (keeps ? entry.secret : null);
            this.secrets[entry.id] = entry.secret;
            return json({ ...this.detail(entry, agents), ...keys(entry.type) });
        }
        return null;
    }
}
