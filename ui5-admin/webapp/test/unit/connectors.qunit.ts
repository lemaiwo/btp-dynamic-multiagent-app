import ResourceBundle from "sap/base/i18n/ResourceBundle";
import connectors, {
    emptyForm, enableTexts, fieldOfRefusal, wideningTexts, scopesFor, formOf, identityChanged, kindOf, listItems, needsSecret, rowsOf,
    toConfig, toCreate, toUpdate, validate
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
