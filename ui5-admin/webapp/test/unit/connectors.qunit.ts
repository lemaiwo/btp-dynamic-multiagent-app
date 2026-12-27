import ResourceBundle from "sap/base/i18n/ResourceBundle";
import connectors, {
    emptyForm, enableTexts, fieldOfRefusal, wideningTexts, scopesFor, formOf, identityChanged, kindOf, listItems, needsSecret, rowsOf,
    toConfig, toCreate, toUpdate, validate, TYPE_ORDER
} from "com/agent/admin/model/connectors";
import type { ConnectorForm, ConnectorErrors } from "com/agent/admin/model/connectors";
import type { ConnectorDetail, ConnectorTypeInfo } from "com/agent/admin/service/connectorTypes";

const TENANT = "00000000-0000-0000-0000-000000000000";
const CLIENT = "11111111-2222-3333-4444-555555555555";

const TYPES: ConnectorTypeInfo[] = [
    { type: "mcp", label: "MCP server", kind_by_auth: {}, fields: [{ key: "url", kind: "url", required: true, secret: false }], scopes: [] },
    { type: "outlook_mail", label: "Outlook mail", kind_by_auth: {}, fields: [
        { key: "tenant", kind: "text", required: true, secret: false },
        { key: "client_secret", kind: "text", required: true, secret: true }], scopes: [] }
];

function mail(extra: Partial<ConnectorForm> = {}): ConnectorForm {
    return {
        ...emptyForm("outlook_mail"), slug: "work_mail", name: "Work mail", tenant: TENANT, client_id: CLIENT,
        secret: "s3cret", ...extra
    };
}

function detail(extra: Partial<ConnectorDetail> = {}): ConnectorDetail {
    return {
        id: "c-1", slug: "work_mail", type: "outlook_mail", name: "Work mail", description: "", enabled: true,
        audience: "everyone", users_enabled: 2, updated_at: "2026-12-01T00:00:00Z", problems: [],
        config: { tenant: TENANT, client_id: CLIENT, allow_send: true, recipient_domains: ["example.com"] },
        has_secret: true, created_by: null, updated_by: null, created_at: null,
        redirect_uri: "https://agents.example.com/oauth/callback", ...extra
    };
}

function errorsOf(form: ConnectorForm, creating = true, hasSecret = false,
    stored: Record<string, unknown> | null = null): ConnectorErrors {
    return validate(form, { creating, hasSecret, stored });
}

QUnit.module("connectors: rows and forms");

QUnit.test("a row per entry, the type by its label, the flags only as true", function (assert) {
    const rows = rowsOf([
        { id: "a", slug: "tools", type: "mcp", name: "Tools", description: "", enabled: true, audience: "advanced",
            users_enabled: 3, updated_at: null, problems: ["no client secret is stored"] },
        { id: "b", slug: "x", type: "gmail", name: "X", description: "", enabled: "yes" as unknown as boolean,
            audience: "odd", users_enabled: 0, updated_at: null, problems: [] }
    ], TYPES);
    assert.deepEqual(rows.map((r) => [r.typeLabel, r.enabled, r.audience, r.usersEnabled]),
        [["MCP server", true, "advanced", 3], ["gmail", false, "everyone", 0]]);
    assert.deepEqual(rows[0].problems, ["no client secret is stored"]);
});

QUnit.test("a stored entry reads back into the form and out again unchanged", function (assert) {
    const stored = detail();
    const form = formOf(stored);
    assert.strictEqual(form.recipient_domains, "example.com");
    assert.deepEqual(toConfig(form), stored.config, "the configuration round-trips");
    const mcp = formOf(detail({ type: "mcp", config: {
        url: "https://tools.example.com/mcp", auth_mode: "oauth2",
        oauth: { authorize_url: "https://idp.example.com/a", token_url: "https://idp.example.com/t", client_id: "c", scope: "x y" },
        direct_tools: ["search"], hidden_tools: ["drop_all"] } }));
    assert.strictEqual(mcp.oauth_mode, "manual");
    assert.deepEqual(toConfig(mcp), {
        url: "https://tools.example.com/mcp", auth_mode: "oauth2",
        oauth: { authorize_url: "https://idp.example.com/a", token_url: "https://idp.example.com/t", client_id: "c", scope: "x y" },
        direct_tools: ["search"], hidden_tools: ["drop_all"] });
});

QUnit.test("each type sends exactly its own keys", function (assert) {
    assert.deepEqual(Object.keys(toConfig(mail())), ["tenant", "client_id", "allow_send"]);
    assert.deepEqual(toConfig({ ...emptyForm("gmail"), client_id: "abc.apps" }), { client_id: "abc.apps", allow_send: false });
    assert.deepEqual(toConfig({ ...emptyForm("outlook_calendar"), tenant: TENANT, client_id: CLIENT, attendee_domains: "a.example, b.example" }),
        { tenant: TENANT, client_id: CLIENT, allow_write: false, attendee_domains: ["a.example", "b.example"], max_window_days: 31 });
    assert.deepEqual(toConfig({ ...emptyForm("agent_tools"), agent: "Lender" }), { agent: "Lender" });
    assert.deepEqual(toConfig({ ...emptyForm("mcp"), url: "https://t.example.com", auth_mode: "oauth2" }),
        { url: "https://t.example.com", auth_mode: "oauth2", oauth: { dcr: true } });
    assert.deepEqual(toConfig({ ...emptyForm("mcp"), url: "https://t.example.com", auth_mode: "destination", destination: "TOOLS" }),
        { url: "https://t.example.com", auth_mode: "destination", destination: "TOOLS", user_context: false });
    assert.deepEqual(listItems(" a,b  c,,"), ["a", "b", "c"]);
});

QUnit.module("connectors: the secret");

QUnit.test("the secret is sent only when typed; a stored one is kept by leaving it out", function (assert) {
    assert.deepEqual(toCreate(mail()).secret, { client_secret: "s3cret" });
    const update = toUpdate(formOf(detail()), true, "2026-12-01T00:00:00Z");
    assert.notOk("secret" in update, "kept: no secret key");
    assert.notOk("slug" in update || "type" in update, "slug and type are never sent on a save");
    assert.strictEqual(update.expected_updated_at, "2026-12-01T00:00:00Z");
    const replaced = toUpdate({ ...formOf(detail()), replaceSecret: true, secret: "new" }, true, "t");
    assert.deepEqual(replaced.secret, { client_secret: "new" });
    assert.notOk(toCreate({ ...emptyForm("agent_tools"), agent: "A" }).secret, "a type without a secret sends none");
});

QUnit.test("which configurations sign in with a secret of their own", function (assert) {
    assert.ok(needsSecret(mail()));
    assert.ok(needsSecret(emptyForm("gmail")));
    assert.notOk(needsSecret(emptyForm("agent_tools")));
    assert.notOk(needsSecret({ ...emptyForm("mcp"), auth_mode: "oauth2", oauth_mode: "dcr" }));
    assert.ok(needsSecret({ ...emptyForm("mcp"), auth_mode: "oauth2", oauth_mode: "manual" }));
});

QUnit.test("a new tenant, client id or URL needs a new secret; the scope does not", function (assert) {
    const stored = detail().config;
    assert.notOk(identityChanged(stored, formOf(detail())));
    assert.ok(identityChanged(stored, { ...formOf(detail()), tenant: "contoso.example" }));
    assert.ok(identityChanged(stored, { ...formOf(detail()), client_id: "99999999-2222-3333-4444-555555555555" }));
    assert.notOk(identityChanged(stored, { ...formOf(detail()), allow_send: false }), "a switch is no new sign-in");
    const mcpStored = { url: "https://t.example.com", auth_mode: "oauth2",
        oauth: { authorize_url: "https://i.example.com/a", token_url: "https://i.example.com/t", client_id: "c", scope: "a" } };
    const mcp = formOf(detail({ type: "mcp", config: mcpStored }));
    assert.notOk(identityChanged(mcpStored, { ...mcp, scope: "a b" }), "the scope does not move the secret");
    assert.ok(identityChanged(mcpStored, { ...mcp, token_url: "https://i.example.com/t2" }));
    const errors = errorsOf({ ...formOf(detail()), tenant: "contoso.example" }, false, true, stored);
    assert.strictEqual(errors.secret?.key, "conErrSecretNewSignIn", "kept over a new sign-in is refused before sending");
    const fixed = errorsOf({ ...formOf(detail()), tenant: "contoso.example", replaceSecret: true, secret: "new" },
        false, true, stored);
    assert.notOk(fixed.secret, "with a new secret it passes");
});

QUnit.test("per type: the Gmail client id, the calendar's tenant and client id, an MCP destination and auth mode", function (assert) {
    const gmailStored = { client_id: "app.example", allow_send: false };
    const gmail = formOf(detail({ type: "gmail", config: gmailStored }));
    assert.notOk(identityChanged(gmailStored, gmail));
    assert.ok(identityChanged(gmailStored, { ...gmail, client_id: "other.example" }), "a Gmail client id");
    assert.notOk(identityChanged(gmailStored, { ...gmail, allow_send: true, recipient_domains: "a.example" }),
        "Gmail switches and domains are no new sign-in");
    const calStored = { tenant: TENANT, client_id: CLIENT, allow_write: false, max_window_days: 31 };
    const cal = formOf(detail({ type: "outlook_calendar", config: calStored }));
    assert.notOk(identityChanged(calStored, cal));
    assert.ok(identityChanged(calStored, { ...cal, tenant: "contoso.example" }), "a calendar tenant");
    assert.ok(identityChanged(calStored, { ...cal, client_id: "99999999-2222-3333-4444-555555555555" }), "a calendar client id");
    assert.notOk(identityChanged(calStored, { ...cal, allow_write: true, max_window_days: "62" }), "calendar switches");
    const destStored = { url: "https://t.example.com", auth_mode: "destination", destination: "TOOLS", user_context: false };
    const dest = formOf(detail({ type: "mcp", config: destStored }));
    assert.notOk(identityChanged(destStored, dest));
    assert.ok(identityChanged(destStored, { ...dest, destination: "OTHER" }), "an MCP destination");
    assert.ok(identityChanged(destStored, { ...dest, auth_mode: "jwt" }), "an MCP auth mode");
    assert.notOk(identityChanged(destStored, { ...dest, direct_tools: "search" }), "the tool lists are no sign-in");
});

QUnit.test("switching on without a secret, or Replace with nothing typed, is refused", function (assert) {
    assert.strictEqual(errorsOf(mail({ secret: "", enabled: true })).secret?.key, "conErrSecretRequired");
    assert.notOk(errorsOf(mail({ secret: "", enabled: false })).secret, "a switched-off entry may wait for its secret");
    assert.strictEqual(errorsOf({ ...formOf(detail()), replaceSecret: true, secret: "" }, false, true, detail().config)
        .secret?.key, "conErrSecretReplaceEmpty");
    assert.strictEqual(errorsOf(mail({ secret: "a b" })).secret?.key, "conErrSecretInvalid", "no blanks");
    assert.strictEqual(errorsOf(mail({ secret: "x".repeat(2049) })).secret?.key, "conErrSecretInvalid");
});

QUnit.module("connectors: the checks");

QUnit.test("slug, name and description as agents/connectors/config.py reads them", function (assert) {
    assert.notOk(errorsOf(mail()).slug);
    ["Work", "1mail", "a-b", "a".repeat(25), ""].forEach((slug) => {
        assert.strictEqual(errorsOf(mail({ slug })).slug?.key, "conErrSlug", `slug refused: ${slug.length} chars`);
    });
    assert.notOk(errorsOf(mail({ slug: "Bad" }), false).slug, "the slug of a stored entry is not checked again");
    assert.strictEqual(errorsOf(mail({ name: " " })).name?.key, "conErrNameRequired");
    assert.strictEqual(errorsOf(mail({ name: " a" })).name?.key, "conErrNameEdge");
    assert.strictEqual(errorsOf(mail({ name: "a\nb" })).name?.key, "conErrNameOneLine");
    assert.strictEqual(errorsOf(mail({ name: "n".repeat(121) })).name?.key, "conErrNameTooLong");
    assert.notOk(errorsOf(mail({ description: "two\nlines\twith a tab" })).description);
    assert.strictEqual(errorsOf(mail({ description: "x " })).description?.key, "conErrDescriptionEdge");
    assert.strictEqual(errorsOf(mail({ description: "a\u200bb" })).description?.key, "conErrDescriptionChars");
    assert.strictEqual(errorsOf(mail({ description: "d".repeat(501) })).description?.key, "conErrDescriptionTooLong");
});

QUnit.test("tenant, client ids, domains and the window", function (assert) {
    ["common", "Consumers", "ORGANIZATIONS", "9188040D-6C67-4C5B-B112-36A304B66DAD", "not a tenant", ""].forEach((tenant) => {
        assert.strictEqual(errorsOf(mail({ tenant })).tenant?.key, "conErrTenant", "tenant refused");
    });
    assert.notOk(errorsOf(mail({ tenant: "contoso.example" })).tenant, "a verified domain");
    assert.strictEqual(errorsOf(mail({ client_id: "abc" })).client_id?.key, "conErrMicrosoftClientId");
    assert.strictEqual(errorsOf({ ...emptyForm("gmail"), slug: "g", name: "G", client_id: "a b", secret: "s" }).client_id?.key,
        "conErrGoogleClientId");
    assert.deepEqual(errorsOf(mail({ recipient_domains: "example.com, Example.org" })).recipient_domains,
        { key: "conErrDomainInvalid", args: ["2"] }, "lower case only, named by position");
    assert.deepEqual(errorsOf(mail({ recipient_domains: "a.example a.example" })).recipient_domains,
        { key: "conErrDomainTwice", args: ["2"] });
    const calendar = { ...emptyForm("outlook_calendar"), slug: "cal", name: "Cal", tenant: TENANT, client_id: CLIENT, secret: "s" };
    assert.notOk(errorsOf(calendar).max_window_days);
    ["0", "63", "1.5", "x"].forEach((days) => {
        assert.strictEqual(errorsOf({ ...calendar, max_window_days: days }).max_window_days?.key, "conErrWindowDays");
    });
});

QUnit.test("an MCP server: URL, auth mode, OAuth client, destination and tool lists", function (assert) {
    const mcp = { ...emptyForm("mcp"), slug: "tools", name: "Tools", url: "https://t.example.com/mcp" };
    assert.deepEqual(errorsOf(mcp), {});
    assert.strictEqual(errorsOf({ ...mcp, url: " " }).url?.key, "conErrUrlRequired");
    assert.strictEqual(errorsOf({ ...mcp, url: "builtin:hana" }).url?.key, "conErrUrlBuiltin");
    const manual = { ...mcp, auth_mode: "oauth2", oauth_mode: "manual" as const, secret: "s" };
    assert.strictEqual(errorsOf(manual).authorize_url?.key, "conErrOAuth", "the manual client needs its endpoints");
    assert.strictEqual(errorsOf({ ...mcp, auth_mode: "destination", destination: "a b" }).destination?.key, "conErrDestination");
    assert.deepEqual(errorsOf({ ...mcp, direct_tools: "search, list", hidden_tools: "drop, search" }).hidden_tools,
        { key: "conErrHiddenAlsoDirect", args: ["2"] });
    assert.deepEqual(errorsOf({ ...mcp, direct_tools: "a/b" }).direct_tools, { key: "conErrToolInvalid", args: ["1"] });
});

QUnit.test("a server refusal goes to the field it names", function (assert) {
    assert.strictEqual(fieldOfRefusal("slug: must start with a lower-case letter"), "slug");
    assert.strictEqual(fieldOfRefusal("secret.client_secret: must be 1 to 2,048 characters"), "secret");
    assert.strictEqual(fieldOfRefusal("secret: required when the sign-in settings change"), "secret");
    assert.strictEqual(fieldOfRefusal("config.tenant: must be a tenant id"), "tenant");
    assert.strictEqual(fieldOfRefusal("config.recipient_domains[3]: listed twice"), "recipient_domains");
    assert.strictEqual(fieldOfRefusal("config.oauth: must be {\"dcr\": true}"), "authorize_url");
    assert.strictEqual(fieldOfRefusal("config.agent: an agent offered as a connector may not hold a builtin:ariba entry"), "agent");
    assert.strictEqual(fieldOfRefusal("audience: must be advanced: the agent is of tier advanced"), "audience");
    assert.strictEqual(fieldOfRefusal("config: the URL must use https"), "", "the gate's own text stays above the form");
    assert.strictEqual(fieldOfRefusal("body: holds a key a connector does not have"), "");
    assert.strictEqual(fieldOfRefusal("The connector was changed meanwhile: reload it"), "");
});

QUnit.module("connectors: switching on");

QUnit.test("the question names who, what they can do and what waits for a confirmation", function (assert) {
    assert.deepEqual(enableTexts(mail({ allow_send: true }), "Outlook mail").map((t) => t.key),
        ["conEnableWhoEveryone", "conEnableMailRead", "conEnableMailSend"]);
    assert.deepEqual(enableTexts({ ...mail(), audience: "advanced" }, "Outlook mail")[0],
        { key: "conEnableWhoAdvanced", args: ["Work mail", "Outlook mail"] });
    assert.deepEqual(enableTexts({ ...emptyForm("agent_tools"), name: "Lender tools", agent: "Lender" }, "Tools")[1],
        { key: "conEnableAgentTools", args: ["Lender"] });
    const mcp = { ...emptyForm("mcp"), name: "Tools", auth_mode: "destination", destination: "T" };
    assert.deepEqual(enableTexts(mcp, "MCP").map((t) => t.key), ["conEnableWhoEveryone", "conEnableMcpKind_shared", "conEnableMcpConfirm"]);
    assert.strictEqual(kindOf({ ...mcp, user_context: true }), "single_sign_on");
    assert.strictEqual(kindOf({ ...mcp, auth_mode: "oauth2" }), "personal");
    assert.strictEqual(enableTexts({ ...mcp, direct_tools: "search" }, "MCP")[2].key, "conEnableMcpDirect");
});

QUnit.test("the scopes a sign-in asks follow the switches, as types.py scopes() does", function (assert) {
    const base = ["offline_access", "openid", "profile", "User.Read"];
    const calendar = [...base, "Calendars.Read", "Calendars.Read.Shared"];
    const cal = emptyForm("outlook_calendar");
    assert.deepEqual(scopesFor({ ...cal, allow_write: false }, calendar), calendar, "read-only without allow_write");
    assert.deepEqual(scopesFor({ ...cal, allow_write: true }, calendar),
        [...base, "Calendars.ReadWrite", "Calendars.Read.Shared"], "Calendars.ReadWrite only with allow_write");
    const mailScopes = [...base, "Mail.ReadWrite"];
    assert.deepEqual(scopesFor(mail({ allow_send: false }), mailScopes), mailScopes, "no Mail.Send without allow_send");
    assert.deepEqual(scopesFor(mail({ allow_send: true }), mailScopes), [...mailScopes, "Mail.Send"], "Mail.Send with it");
    const gmail = ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.compose"];
    assert.deepEqual(scopesFor({ ...emptyForm("gmail"), allow_send: true }, gmail), gmail, "Gmail asks the same either way");
});

QUnit.test("a save that widens an entry names only what is new", function (assert) {
    const keys = (before: ConnectorForm, after: ConnectorForm) => wideningTexts(before, after).map((t: { key: string }) => t.key);
    const stored = mail({ allow_send: false, recipient_domains: "a.example", audience: "advanced", secret: "" });
    assert.deepEqual(keys(stored, { ...stored }), [], "nothing changed");
    assert.deepEqual(keys(stored, { ...stored, name: "Mail", description: "x" }), [], "texts widen nothing");
    assert.deepEqual(keys(stored, { ...stored, allow_send: true }), ["conEnableMailSend"], "sending allowed");
    assert.deepEqual(keys({ ...stored, allow_send: true }, stored), [], "sending switched off narrows");
    assert.deepEqual(wideningTexts(stored, { ...stored, audience: "everyone" })[0],
        { key: "conWidenAudience", args: ["Work mail"] }, "advanced -> everyone");
    assert.deepEqual(keys({ ...stored, audience: "everyone" }, stored), [], "everyone -> advanced narrows");
    assert.deepEqual(wideningTexts(stored, { ...stored, recipient_domains: "a.example, b.example" })[0],
        { key: "conWidenDomainsAdded", args: ["b.example"] }, "a domain added");
    assert.deepEqual(keys(stored, { ...stored, recipient_domains: "" }), ["conWidenDomainsAny"], "emptied = any domain");
    assert.deepEqual(keys({ ...stored, recipient_domains: "" }, { ...stored, recipient_domains: "a.example" }), [],
        "a list where there was none narrows");
    assert.deepEqual(keys({ ...stored, recipient_domains: "a.example, b.example" }, stored), [], "a domain removed narrows");
    const cal = { ...emptyForm("outlook_calendar"), name: "Cal", tenant: TENANT, client_id: CLIENT, attendee_domains: "a.example" };
    assert.deepEqual(keys(cal, { ...cal, allow_write: true }), ["conEnableCalendarWrite"]);
    assert.deepEqual(keys(cal, { ...cal, attendee_domains: "" }), ["conWidenDomainsAny"]);
    assert.deepEqual(wideningTexts(cal, { ...cal, max_window_days: "62" })[0],
        { key: "conWidenWindow", args: ["62"] }, "a longer window");
    assert.deepEqual(keys(cal, { ...cal, max_window_days: "7" }), [], "a shorter window narrows");
    const mcp = { ...emptyForm("mcp"), name: "Tools", url: "https://t.example.com", auth_mode: "jwt",
        direct_tools: "search", hidden_tools: "drop, purge" };
    assert.deepEqual(wideningTexts(mcp, { ...mcp, direct_tools: "search, write" })[0],
        { key: "conWidenDirectAdded", args: ["write"] }, "a direct tool added");
    assert.deepEqual(keys(mcp, { ...mcp, direct_tools: "" }), [], "direct tools removed narrows");
    assert.deepEqual(wideningTexts(mcp, { ...mcp, hidden_tools: "drop" })[0],
        { key: "conWidenHiddenRemoved", args: ["purge"] }, "a hidden tool shown");
    assert.deepEqual(keys(mcp, { ...mcp, url: "https://u.example.com" }), ["conWidenMcpUrl"], "another server");
    assert.deepEqual(keys(mcp, { ...mcp, auth_mode: "destination", destination: "T" }), ["conEnableMcpKind_shared"],
        "another identity");
    const tools = { ...emptyForm("agent_tools"), name: "T", agent: "a" };
    assert.deepEqual(wideningTexts(tools, { ...tools, agent: "b" })[0], { key: "conEnableAgentTools", args: ["b"] },
        "another agent's tools");
});

QUnit.test("every text the model names is in the bundle", async function (assert) {
    const bundle = await ResourceBundle.create({
        url: sap.ui.require.toUrl("com/agent/admin/i18n/i18n.properties"), async: true
    }) as ResourceBundle;
    const keys = new Set<string>();
    const add = (errors: ConnectorErrors) => Object.values(errors).forEach((text) => text && keys.add(text.key));
    add(errorsOf({ ...emptyForm("outlook_calendar"), enabled: true, max_window_days: "x", attendee_domains: "A" }));
    add(errorsOf({ ...emptyForm("gmail"), type: "nope", name: "", description: " x", recipient_domains: "a.example a.example" }));
    add(errorsOf({ ...emptyForm("mcp"), name: "a\nb", description: "a\u0007", url: "builtin:x", auth_mode: "oauth2",
        oauth_mode: "manual", secret: "a b", direct_tools: "a/b", hidden_tools: "x x" }));
    add(errorsOf({ ...emptyForm("mcp"), name: "n".repeat(130), description: "d".repeat(600), url: "", auth_mode: "x",
        direct_tools: Array.from({ length: 101 }, (_, i) => `t${i}`).join(",") }));
    add(errorsOf({ ...emptyForm("mcp"), url: "https://a.example", auth_mode: "destination", destination: "" }));
    add(errorsOf({ ...emptyForm("agent_tools"), agent: " x" }));
    add(errorsOf({ ...emptyForm("outlook_mail"), recipient_domains: Array.from({ length: 21 }, (_, i) => `d${i}.example`).join(",") }));
    add(errorsOf({ ...formOf(detail()), replaceSecret: true, secret: "" }, false, true, detail().config));
    add(errorsOf({ ...formOf(detail()), tenant: "x.example" }, false, true, detail().config));
    add(errorsOf({ ...formOf(detail()), client_id: "x" }, false, true, detail().config));
    add(errorsOf({ ...emptyForm("mcp"), url: "https://a.example", direct_tools: "a a" }));
    add(errorsOf({ ...emptyForm("mcp"), url: "x".repeat(2001) }));
    ["outlook_mail", "outlook_calendar", "gmail", "agent_tools", "mcp"].forEach((type) => {
        [false, true].forEach((flag) => {
            enableTexts({ ...emptyForm(type), allow_send: flag, allow_write: flag, audience: flag ? "advanced" : "everyone",
                direct_tools: flag ? "x" : "", auth_mode: flag ? "oauth2" : "jwt" }, type).forEach((t) => keys.add(t.key));
        });
    });
    enableTexts({ ...emptyForm("mcp"), auth_mode: "destination" }, "mcp").forEach((t) => keys.add(t.key));
    ["conWidenAudience", "conWidenDomainsAdded", "conWidenDomainsAny", "conWidenWindow", "conWidenDirectAdded",
        "conWidenHiddenRemoved", "conWidenMcpUrl", "conWidenTitle", "conWidenLead", "conWidenConfirm"].forEach((key) => keys.add(key));
    keys.forEach((key) => assert.ok(bundle.hasText(key), `${key} is in the bundle`));
    assert.ok(keys.size > 30, `${keys.size} keys checked`);
    assert.ok(connectors.sameForm(mail(), mail()) && !connectors.sameForm(mail(), mail({ secret: "" })));
});

QUnit.module("connectors: Microsoft Teams and SharePoint");

const TEAM_A = "aaaaaaaa-1111-2222-3333-444444444444";
const TEAM_B = "bbbbbbbb-1111-2222-3333-444444444444";
const SITE_A = "https://contoso.sharepoint.com/sites/finance";
const SITE_B = "https://contoso.sharepoint.com/teams/hr";

function teams(extra: Partial<ConnectorForm> = {}): ConnectorForm {
    return { ...emptyForm("teams"), slug: "teams", name: "Teams", tenant: TENANT, client_id: CLIENT, secret: "s", ...extra };
}

function files(extra: Partial<ConnectorForm> = {}): ConnectorForm {
    return { ...emptyForm("sharepoint"), slug: "files", name: "Files", tenant: TENANT, client_id: CLIENT, secret: "s", ...extra };
}

QUnit.test("both types are offered and sign in with a client secret of their own", function (assert) {
    assert.ok(TYPE_ORDER.indexOf("teams") !== -1 && TYPE_ORDER.indexOf("sharepoint") !== -1);
    assert.notOk(errorsOf(teams()).type);
    assert.ok(needsSecret(emptyForm("teams")));
    assert.ok(needsSecret(emptyForm("sharepoint")));
    assert.strictEqual(kindOf(emptyForm("teams")), "personal");
    assert.strictEqual(errorsOf(teams({ secret: "", enabled: true })).secret?.key, "conErrSecretRequired");
});

QUnit.test("channel reads are on for a new Teams entry and for a stored one without the key; always sent", function (assert) {
    assert.strictEqual(emptyForm("teams").allow_channel_read, true, "a new entry reads channels");
    assert.strictEqual(formOf(detail({ type: "teams", config: { tenant: TENANT, client_id: CLIENT } })).allow_channel_read,
        true, "absent reads as on");
    assert.strictEqual(formOf(detail({ type: "teams", config: { tenant: TENANT, client_id: CLIENT, allow_channel_read: false } }))
        .allow_channel_read, false);
    assert.deepEqual(toConfig(teams()), {
        tenant: TENANT, client_id: CLIENT, allow_channel_read: true, allow_channel_post: false, allow_chats: false,
        allow_chat_send: false
    }, "every switch written out, no pin list when empty");
    assert.strictEqual(toConfig(teams({ allow_channel_read: false })).allow_channel_read, false, "off is sent as false");
});

QUnit.test("a stored Teams or SharePoint entry reads back one item per line and out again unchanged", function (assert) {
    const teamsConfig = { tenant: TENANT, client_id: CLIENT, allow_channel_read: true, allow_channel_post: true,
        allow_chats: true, allow_chat_send: true, teams: [TEAM_A, TEAM_B] };
    const form = formOf(detail({ type: "teams", config: teamsConfig }));
    assert.strictEqual(form.teams, `${TEAM_A}\n${TEAM_B}`, "one team id per line");
    assert.deepEqual(toConfig(form), teamsConfig);
    const filesConfig = { tenant: TENANT, client_id: CLIENT, allow_upload: true, sites: [SITE_A, SITE_B] };
    const sp = formOf(detail({ type: "sharepoint", config: filesConfig }));
    assert.strictEqual(sp.sites, `${SITE_A}\n${SITE_B}`, "one site per line");
    assert.deepEqual(toConfig(sp), filesConfig);
    assert.deepEqual(toConfig(files()), { tenant: TENANT, client_id: CLIENT, allow_upload: false }, "no site list when empty");
});

QUnit.test("the pin lists are split at line breaks only; each line is sent as typed", function (assert) {
    assert.deepEqual(toConfig(teams({ teams: `${TEAM_A}\r\n\n  \n${TEAM_B.toUpperCase()} ` })).teams,
        [TEAM_A, `${TEAM_B.toUpperCase()} `], "blank lines dropped, nothing trimmed or lower-cased");
    assert.deepEqual(toConfig(files({ sites: `${SITE_A}/\nHTTPS://Contoso.sharepoint.com` })).sites,
        [`${SITE_A}/`, "HTTPS://Contoso.sharepoint.com"]);
});

QUnit.test("the Teams rules of config.py: tenant, client id, chat sending, team ids", function (assert) {
    assert.deepEqual(errorsOf(teams()), {});
    assert.strictEqual(errorsOf(teams({ tenant: "common" })).tenant?.key, "conErrTenant");
    assert.strictEqual(errorsOf(teams({ client_id: "x" })).client_id?.key, "conErrMicrosoftClientId");
    assert.strictEqual(errorsOf(teams({ allow_chat_send: true })).allow_chat_send?.key, "conErrChatSendNeedsChats");
    assert.notOk(errorsOf(teams({ allow_chat_send: true, allow_chats: true })).allow_chat_send);
    assert.notOk(errorsOf(teams({ teams: `${TEAM_A}\n${TEAM_B}` })).teams);
    assert.deepEqual(errorsOf(teams({ teams: `${TEAM_A}\n${TEAM_B.toUpperCase()}` })).teams,
        { key: "conErrTeamId", args: ["2"] }, "a lower-case GUID only, named by position");
    assert.deepEqual(errorsOf(teams({ teams: `${TEAM_A} ` })).teams, { key: "conErrTeamId", args: ["1"] }, "not trimmed");
    assert.deepEqual(errorsOf(teams({ teams: "not-a-guid" })).teams, { key: "conErrTeamId", args: ["1"] });
    assert.deepEqual(errorsOf(teams({ teams: `${TEAM_A}\n${TEAM_A}` })).teams, { key: "conErrTeamTwice", args: ["2"] });
    const many = Array.from({ length: 51 }, (_, i) => `aaaaaaaa-1111-2222-3333-${String(i).padStart(12, "0")}`).join("\n");
    assert.deepEqual(errorsOf(teams({ teams: many })).teams, { key: "conErrTeamsTooMany", args: ["50"] });
});

QUnit.test("the SharePoint rules of config.py: the site URL form and distinct sites", function (assert) {
    assert.deepEqual(errorsOf(files({ sites: `${SITE_A}\n${SITE_B}\nhttps://contoso.sharepoint.com` })), {});
    assert.notOk(errorsOf(files({ sites: "https://a-b.sharepoint.com/sites/x.y_z-1" })).sites);
    [
        "http://contoso.sharepoint.com/sites/a", "https://contoso.sharepoint.com/sites/a/", "https://Contoso.sharepoint.com",
        "https://contoso-my.sharepoint.com", "https://contoso.sharepoint.com:443/sites/a", "https://u@contoso.sharepoint.com",
        "https://contoso.sharepoint.com/sites/a?x=1", "https://contoso.sharepoint.com/sites/a#x",
        "https://contoso.sharepoint.com/pages/a", "https://contoso.sharepoint.com/sites/..", "https://contoso.example.com",
        "https://-contoso.sharepoint.com", `https://contoso.sharepoint.com/sites/${"a".repeat(129)}`,
        "https://contoso.sharepoint.com/sites/a b"
    ].forEach((site) => {
        assert.deepEqual(errorsOf(files({ sites: site })).sites, { key: "conErrSiteInvalid", args: ["1"] }, `refused: ${site}`);
    });
    assert.deepEqual(errorsOf(files({ sites: `${SITE_A}\nhttps://contoso.sharepoint.com/sites/FINANCE` })).sites,
        { key: "conErrSiteTwice", args: ["2"] }, "distinct case-insensitively");
    const many = Array.from({ length: 21 }, (_, i) => `https://contoso.sharepoint.com/sites/s${i}`).join("\n");
    assert.deepEqual(errorsOf(files({ sites: many })).sites, { key: "conErrSitesTooMany", args: ["20"] });
    assert.strictEqual(errorsOf(files({ tenant: "organizations" })).tenant?.key, "conErrTenant");
});

QUnit.test("a new tenant or client id needs a new secret; the switches and pins do not", function (assert) {
    const stored = { tenant: TENANT, client_id: CLIENT, allow_channel_read: true, allow_channel_post: false,
        allow_chats: false, allow_chat_send: false };
    const form = formOf(detail({ type: "teams", config: stored }));
    assert.notOk(identityChanged(stored, form));
    assert.ok(identityChanged(stored, { ...form, tenant: "contoso.example" }));
    assert.ok(identityChanged(stored, { ...form, client_id: "99999999-2222-3333-4444-555555555555" }));
    assert.notOk(identityChanged(stored, { ...form, allow_chats: true, teams: TEAM_A }));
    const spStored = { tenant: TENANT, client_id: CLIENT, allow_upload: false };
    const sp = formOf(detail({ type: "sharepoint", config: spStored }));
    assert.ok(identityChanged(spStored, { ...sp, client_id: "99999999-2222-3333-4444-555555555555" }));
    assert.notOk(identityChanged(spStored, { ...sp, allow_upload: true, sites: SITE_A }));
});

QUnit.test("a server refusal of a Teams or SharePoint key goes to its field", function (assert) {
    assert.strictEqual(fieldOfRefusal("config.sites[0]: must be a SharePoint site URL (https://<tenant>.sharepoint.com/sites/<name>)"), "sites");
    assert.strictEqual(fieldOfRefusal("config.teams[3]: listed twice"), "teams");
    assert.strictEqual(fieldOfRefusal("config.allow_chat_send: requires config.allow_chats"), "allow_chat_send");
    assert.strictEqual(fieldOfRefusal("config.allow_upload: must be true or false"), "allow_upload");
});

QUnit.test("the Teams question: what users see, read and post, and the admin consent only with channel reads", function (assert) {
    const keys = (form: ConnectorForm) => enableTexts(form, "Microsoft Teams").map((t) => t.key);
    assert.deepEqual(keys(teams()), ["conEnableWhoEveryone", "conEnableTeamsList", "conEnableTeamsChannelRead",
        "conEnableTeamsNoChats", "conEnableTeamsNoPost", "conEnableAdminConsent"], "the defaults");
    assert.deepEqual(keys(teams({ allow_channel_read: false })), ["conEnableWhoEveryone", "conEnableTeamsList",
        "conEnableTeamsNoChannelRead", "conEnableTeamsNoChats", "conEnableTeamsNoPost"], "no consent without channel reads");
    assert.deepEqual(keys(teams({ allow_channel_post: true, allow_chats: true, allow_chat_send: true })),
        ["conEnableWhoEveryone", "conEnableTeamsList", "conEnableTeamsChannelRead", "conEnableTeamsChats",
            "conEnableTeamsChatSend", "conEnableTeamsPost", "conEnableAdminConsent"], "everything on");
    assert.deepEqual(keys(teams({ allow_chats: true })).slice(3, 5), ["conEnableTeamsChats", "conEnableTeamsNoChatSend"]);
    assert.ok(keys(teams({ allow_channel_read: false, allow_channel_post: true })).indexOf("conEnableTeamsPostNoReplies") !== -1,
        "posting without channel reads offers no replies");
    assert.deepEqual(enableTexts(teams({ teams: `${TEAM_A}\n${TEAM_B}` }), "Microsoft Teams")[1],
        { key: "conEnableTeamsListOnly", args: ["2"] }, "only the listed teams");
});

QUnit.test("the SharePoint question: OneDrive with no site list, PDFs to the model, uploads", function (assert) {
    const keys = (form: ConnectorForm) => enableTexts(form, "SharePoint").map((t) => t.key);
    assert.deepEqual(keys(files()), ["conEnableWhoEveryone", "conEnableFilesRead", "conEnableFilesPdf", "conEnableFilesNoUpload"]);
    assert.deepEqual(enableTexts(files({ sites: SITE_A, allow_upload: true }), "SharePoint").slice(1),
        [{ key: "conEnableFilesReadSites", args: ["1"] }, { key: "conEnableFilesPdf" }, { key: "conEnableFilesUpload" }],
        "only the listed sites, OneDrive out");
});

QUnit.test("the scopes follow each switch; ChannelMessage.Read.All only with channel reads", function (assert) {
    const base = ["offline_access", "openid", "profile", "User.Read"];
    const leastTeams = [...base, "Team.ReadBasic.All", "Channel.ReadBasic.All"];
    assert.deepEqual(scopesFor(teams({ allow_channel_read: false }), leastTeams), leastTeams, "the least set");
    assert.deepEqual(scopesFor(teams(), leastTeams), [...leastTeams, "ChannelMessage.Read.All"]);
    assert.deepEqual(scopesFor(teams({ allow_channel_read: false, allow_channel_post: true }), leastTeams),
        [...leastTeams, "ChannelMessage.Send"]);
    assert.deepEqual(scopesFor(teams({ allow_chats: true, allow_chat_send: true }), leastTeams),
        [...leastTeams, "ChannelMessage.Read.All", "Chat.Read", "ChatMessage.Send"]);
    assert.deepEqual(scopesFor(teams({ allow_chat_send: true }), leastTeams), [...leastTeams, "ChannelMessage.Read.All"],
        "no chat sending without chats");
    const leastFiles = [...base, "Sites.Read.All", "Files.Read.All"];
    assert.deepEqual(scopesFor(files(), leastFiles), leastFiles);
    assert.deepEqual(scopesFor(files({ allow_upload: true }), leastFiles), [...base, "Sites.Read.All", "Files.ReadWrite.All"]);
});

QUnit.test("a Teams or SharePoint save that widens an entry names what is new", function (assert) {
    const keys = (before: ConnectorForm, after: ConnectorForm) => wideningTexts(before, after).map((t) => t.key);
    const off = teams({ allow_channel_read: false, teams: TEAM_A });
    assert.deepEqual(keys(off, { ...off }), []);
    assert.deepEqual(keys(off, { ...off, allow_channel_read: true }), ["conEnableTeamsChannelRead", "conEnableAdminConsent"],
        "channel reads turned on, with the consent they need");
    assert.deepEqual(keys(teams(), { ...teams(), allow_channel_read: false }), [], "channel reads off narrows");
    assert.deepEqual(keys(off, { ...off, allow_channel_post: true }), ["conEnableTeamsPostNoReplies"]);
    assert.deepEqual(keys(teams(), teams({ allow_channel_post: true })), ["conEnableTeamsPost"]);
    const posting = { ...off, allow_channel_post: true };
    assert.deepEqual(keys(posting, { ...posting, allow_channel_read: true }),
        ["conEnableTeamsChannelRead", "conEnableAdminConsent", "conEnableTeamsPost"],
        "channel reads turned on while posting is on: replies are newly offered");
    assert.deepEqual(keys(off, { ...off, allow_channel_read: true, allow_channel_post: true }),
        ["conEnableTeamsChannelRead", "conEnableAdminConsent", "conEnableTeamsPost"], "both turned on: the post text once");
    assert.deepEqual(keys(teams({ allow_channel_post: true }), teams({ allow_channel_post: true, allow_chats: true })),
        ["conEnableTeamsChats"], "posting with channel reads unchanged: no post text");
    assert.deepEqual(keys(teams(), teams({ allow_chats: true })), ["conEnableTeamsChats"]);
    assert.deepEqual(keys(teams({ allow_chats: true }), teams({ allow_chats: true, allow_chat_send: true })),
        ["conEnableTeamsChatSend"]);
    assert.deepEqual(keys(off, { ...off, teams: "" }), ["conWidenTeamsAny"], "an emptied pin list reaches every team");
    assert.deepEqual(wideningTexts(off, { ...off, teams: `${TEAM_A}\n${TEAM_B}` })[0],
        { key: "conWidenTeamsAdded", args: [TEAM_B] }, "a team added");
    assert.deepEqual(keys({ ...off, teams: "" }, off), [], "a pin list where there was none narrows");
    const sp = files({ sites: SITE_A });
    assert.deepEqual(keys(sp, { ...sp, allow_upload: true }), ["conEnableFilesUpload"]);
    assert.deepEqual(keys(sp, { ...sp, sites: "" }), ["conWidenSitesAny"], "every site and OneDrive");
    assert.deepEqual(wideningTexts(sp, { ...sp, sites: `${SITE_A.toUpperCase()}\n${SITE_B}` })[0],
        { key: "conWidenSitesAdded", args: [SITE_B] }, "a site added, compared case-insensitively");
    assert.deepEqual(keys({ ...sp, sites: `${SITE_A}\n${SITE_B}` }, sp), [], "a site removed narrows");
});

QUnit.test("every Teams and SharePoint text is in the bundle", async function (assert) {
    const bundle = await ResourceBundle.create({
        url: sap.ui.require.toUrl("com/agent/admin/i18n/i18n.properties"), async: true
    }) as ResourceBundle;
    const keys = new Set<string>();
    const add = (errors: ConnectorErrors) => Object.values(errors).forEach((text) => text && keys.add(text.key));
    add(errorsOf(teams({ allow_chat_send: true, teams: "x" })));
    add(errorsOf(teams({ teams: `${TEAM_A}\n${TEAM_A}` })));
    add(errorsOf(teams({ teams: Array.from({ length: 51 }, () => TEAM_A).join("\n") })));
    add(errorsOf(files({ sites: "x" })));
    add(errorsOf(files({ sites: `${SITE_A}\n${SITE_A}` })));
    add(errorsOf(files({ sites: Array.from({ length: 21 }, () => SITE_A).join("\n") })));
    [false, true].forEach((a) => [false, true].forEach((b) => {
        enableTexts(teams({ allow_channel_read: a, allow_channel_post: b, allow_chats: b, allow_chat_send: a && b,
            teams: a ? TEAM_A : "" }), "Teams").forEach((t) => keys.add(t.key));
        enableTexts(teams({ allow_channel_read: a, allow_channel_post: b, allow_chats: true }), "Teams")
            .forEach((t) => keys.add(t.key));
        enableTexts(files({ allow_upload: a, sites: b ? SITE_A : "" }), "SharePoint").forEach((t) => keys.add(t.key));
    }));
    ["conWidenTeamsAny", "conWidenTeamsAdded", "conWidenSitesAny", "conWidenSitesAdded", "conAllowChannelRead",
        "conAllowChannelReadHint", "conAllowChannelPost", "conAllowChannelPostHint", "conAllowChats", "conAllowChatsHint",
        "conAllowChatSend", "conAllowChatSendHint", "conTeams", "conTeamsHint", "conAllowUpload", "conAllowUploadHint",
        "conSites", "conSitesHint", "conAdminConsentNotice"].forEach((key) => keys.add(key));
    keys.forEach((key) => assert.ok(bundle.hasText(key), `${key} is in the bundle`));
    assert.ok(keys.size > 35, `${keys.size} keys checked`);
});
