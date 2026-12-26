import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import Press from "sap/ui/test/actions/Press";
import EnterText from "sap/ui/test/actions/EnterText";
import HashChanger from "sap/ui/core/routing/HashChanger";
import Element from "sap/ui/core/Element";
import type Button from "sap/m/Button";
import type ColumnListItem from "sap/m/ColumnListItem";
import type Dialog from "sap/m/Dialog";
import type Input from "sap/m/Input";
import type MessageStrip from "sap/m/MessageStrip";
import type ObjectIdentifier from "sap/m/ObjectIdentifier";
import type Page from "sap/m/Page";
import type SegmentedButton from "sap/m/SegmentedButton";
import type Select from "sap/m/Select";
import type SideNavigation from "sap/tnt/SideNavigation";
import type NavigationList from "sap/tnt/NavigationList";
import type Switch from "sap/m/Switch";
import type Table from "sap/m/Table";
import type Text from "sap/m/Text";
import type TextArea from "sap/m/TextArea";
import type UI5Element from "sap/ui/core/Element";
import Common, { backend } from "./pages/Common";
import { iPressInDialog, iSeeADialog } from "./pages/Dialogs";
import PropertyStrictEquals from "sap/ui/test/matchers/PropertyStrictEquals";
import {
    PROBLEM_AGENT_TIER, REDIRECT_URI, SECRET_FOR_NEW_SIGN_IN, SECRET_NOT_STORED, SITE_URL_RULE, SLUG_TAKEN
} from "./FakeConnectors";

const PROBLEM_HOLDS = "an agent offered as a connector may not hold a builtin:bitbucket entry that approves";

Opa5.extendConfig({ viewNamespace: "com.agent.admin.view.", autoWait: true });

QUnit.module("Connectors journey");

const LIST = "Connectors";
const DETAIL = "ConnectorDetail";

function hash(): string {
    return HashChanger.getInstance().getHash();
}

function slugsIn(table: UI5Element): string[] {
    return ((table as Table).getItems() as ColumnListItem[])
        .map((item) => (item.getCells()[0] as ObjectIdentifier).getText());
}

/** Waits for the detail page of `title`. */
function iSeeTheConnector(Then: Common, title: string): void {
    Then.waitFor({
        id: "connectorDetailPage",
        viewName: DETAIL,
        check: function (page: UI5Element) { return (page as Page).getTitle() === title; },
        success: function () { Opa5.assert.ok(true, `the page shows ${title}`); },
        errorMessage: `The page of ${title} did not show`
    });
}

function iType(When: Common, id: string, text: string): void {
    When.waitFor({ id, viewName: DETAIL, actions: new EnterText({ text, pressEnterKey: false }) });
}

function iPress(When: Common, id: string): void {
    When.waitFor({ id, viewName: DETAIL, actions: new Press() });
}

/** Turns the switch `id` to `state` as a user does: the change event fires. */
function iFlip(When: Common, id: string, state: boolean): void {
    When.waitFor({
        id,
        viewName: DETAIL,
        actions: function (element: UI5Element | null) {
            const toggle = element as Switch;
            toggle.setState(state);
            toggle.fireChange({ state });
        }
    });
}

/** The texts of every control in `root` that has one. */
function textsIn(root: UI5Element): string {
    return (root.findAggregatedObjects(true) as UI5Element[])
        .map((control) => (control as unknown as { getText?: () => string }).getText?.() ?? "")
        .join("\n");
}

opaTest("the list shows each connector and its nav item follows Analytical queries", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors");

    Then.waitFor({
        id: "connectorsTable",
        viewName: LIST,
        check: function (table: UI5Element) { return slugsIn(table).length === 3; },
        success: function (table: UI5Element) {
            Opa5.assert.deepEqual(slugsIn(table), ["helpdesk_tools", "team_tools", "work_mail"], "by slug");
            const mail = ((table as Table).getItems() as ColumnListItem[])[2].getCells();
            Opa5.assert.strictEqual((mail[1] as Text).getText(false), "Outlook mail", "the type by its label");
            Opa5.assert.strictEqual((mail[2] as Text).getText(false), "Everyone", "the audience");
            Opa5.assert.strictEqual((mail[3] as Text).getText(false), "4", "how many users enabled it");
        }
    });
    Then.waitFor({
        id: "sideNavigation",
        viewName: "App",
        success: function (element: UI5Element) {
            const navigation = element as SideNavigation;
            const keys = (navigation.getItem() as NavigationList).getItems().map((item) => item.getKey());
            Opa5.assert.strictEqual(keys[keys.indexOf("connectors") - 1], "inaQueries", "after Analytical queries");
            Opa5.assert.strictEqual(navigation.getSelectedKey(), "connectors", "selected");
        }
    });

    Then.iStopTheApp();
});

opaTest("a stored secret is never shown; Save keeps it by leaving it out and sends the stamp", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/work_mail");

    iSeeTheConnector(Then, "Work mail");
    Then.waitFor({
        id: "conSecretStored",
        viewName: DETAIL,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Text).getText(false), "Stored, not shown", "the secret is not shown");
        }
    });
    Then.waitFor({
        id: "conSecret",
        viewName: DETAIL,
        visible: false,
        success: function (element: UI5Element) {
            Opa5.assert.notOk(document.getElementById(element.getId()), "no secret field while the stored one is kept");
            Opa5.assert.strictEqual((element as Input).getValue(), "", "the field holds nothing");
        }
    });
    Then.waitFor({
        id: "conRedirectUri",
        viewName: DETAIL,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Text).getText(false), REDIRECT_URI, "the redirect URI to register");
        }
    });
    iType(When, "conName", "Work mailbox");
    iPress(When, "conSaveButton");
    iSeeTheConnector(Then, "Work mailbox");
    Then.waitFor({
        id: "connectorDetailPage",
        viewName: DETAIL,
        success: function () {
            const sent = backend.bodies["PUT connectors/c-1"] ?? {};
            Opa5.assert.notOk("secret" in sent, "no secret key: the server keeps the stored one");
            Opa5.assert.notOk("slug" in sent || "type" in sent, "slug and type are never sent");
            Opa5.assert.strictEqual(sent.expected_updated_at, "2026-12-01T08:00:01Z", "the stamp the page loaded");
            Opa5.assert.strictEqual(backend.connectors.secrets["c-1"], "stored-secret", "the secret stayed");
        }
    });

    Then.iStopTheApp();
});

opaTest("Replace opens a secret field; Keep closes it; a new tenant needs a new secret", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/work_mail");

    iSeeTheConnector(Then, "Work mail");
    iPress(When, "conSecretReplace");
    Then.waitFor({ id: "conSecret", viewName: DETAIL, success: function () { Opa5.assert.ok(true, "Replace shows the field"); } });
    iPress(When, "conSecretKeep");
    Then.waitFor({ id: "conSecretStored", viewName: DETAIL, success: function () { Opa5.assert.ok(true, "Keep goes back"); } });

    iType(When, "conTenant", "fabrikam.example");
    Then.waitFor({
        id: "conNewSignIn",
        viewName: DETAIL,
        success: function (strip: UI5Element) {
            Opa5.assert.ok((strip as MessageStrip).getVisible(), "the page says the stored secret belongs to the old sign-in");
        }
    });
    iPress(When, "conSaveButton");
    Then.waitFor({
        id: "conSecret",
        viewName: DETAIL,
        check: function (field: UI5Element) { return (field as Input).getValueState() === "Error"; },
        success: function (field: UI5Element) {
            Opa5.assert.strictEqual((field as Input).getValueStateText(),
                "The sign-in settings changed: enter the client secret that belongs to them.", "refused before sending");
            Opa5.assert.strictEqual(backend.countRequests("PUT connectors/c-1"), 0, "nothing was sent");
        }
    });
    iType(When, "conSecret", "new-secret-value");
    iPress(When, "conSaveButton");
    Then.waitFor({
        id: "conSecretStored",
        viewName: DETAIL,
        check: function () { return backend.countRequests("PUT connectors/c-1") === 1; },
        success: function () {
            Opa5.assert.deepEqual((backend.bodies["PUT connectors/c-1"] ?? {}).secret, { client_secret: "new-secret-value" },
                "the new secret is sent with the new tenant");
            Opa5.assert.strictEqual(backend.connectors.secrets["c-1"], "new-secret-value", "and stored");
        }
    });

    Then.iStopTheApp();
});

opaTest("the server's refusal of the secret marks the secret field", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/work_mail");

    iSeeTheConnector(Then, "Work mail");
    When.waitFor({
        id: "connectorDetailPage",
        viewName: DETAIL,
        success: function () {
            backend.failNext = { path: "connectors/c-1", method: "PUT", status: 422, body: { detail: SECRET_FOR_NEW_SIGN_IN } };
        }
    });
    iPress(When, "conSaveButton");
    Then.waitFor({
        id: "conSecret",
        viewName: DETAIL,
        check: function (field: UI5Element) { return (field as Input).getValueState() === "Error"; },
        success: function (field: UI5Element) {
            Opa5.assert.strictEqual((field as Input).getValueStateText(), SECRET_FOR_NEW_SIGN_IN, "the server's text at the field");
        },
        errorMessage: "The secret field does not show the refusal"
    });

    Then.iStopTheApp();
});

opaTest("switching on asks first, naming who can then do what; Cancel is the default and leaves it off", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/team_tools");

    iSeeTheConnector(Then, "Team tools");
    iFlip(When, "conEnabledSwitch", true);
    iSeeADialog(Then, function (dialog: UI5Element) {
        const box = dialog as Dialog;
        Opa5.assert.strictEqual(box.getTitle(), "Switch the connector on?", "the question");
        const text = textsIn(box);
        Opa5.assert.ok(text.indexOf("Users with advanced access can then enable Team tools (MCP server)") !== -1, "who");
        Opa5.assert.ok(text.indexOf("waits for the user to confirm it on a card") !== -1, "what waits for a confirmation");
        const focus = Element.getElementById(String(box.getInitialFocus())) as Button | undefined;
        Opa5.assert.strictEqual(focus?.getText(), "Cancel", "Cancel has the focus");
    }, "the enable question");
    iPressInDialog(When, "Cancel");
    Then.waitFor({
        id: "conEnabledSwitch",
        viewName: DETAIL,
        check: function (toggle: UI5Element) { return !(toggle as Switch).getState(); },
        success: function () { Opa5.assert.ok(true, "Cancel leaves it off"); }
    });
    iFlip(When, "conEnabledSwitch", true);
    iPressInDialog(When, "Switch on");
    iPress(When, "conSaveButton");
    Then.waitFor({
        id: "conTagEnabled",
        viewName: DETAIL,
        check: function () { return backend.countRequests("PUT connectors/c-3") === 1; },
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT connectors/c-3"] ?? {}).enabled, true, "saved on");
        }
    });

    Then.iStopTheApp();
});

opaTest("a new connector of the agent tools type is created with exactly its fields", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors");

    When.waitFor({ id: "conCreateButton", viewName: LIST, actions: new Press() });
    iSeeTheConnector(Then, "New connector");
    When.waitFor({
        id: "conTypeSelect",
        viewName: DETAIL,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            select.setSelectedKey("agent_tools");
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
    iType(When, "conSlug", "work_mail");
    iType(When, "conName", "Mail helper tools");
    When.waitFor({
        id: "conAgent",
        viewName: DETAIL,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            select.setSelectedKey("gmail-agent");
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
    // gmail-agent is of tier advanced in the fake: the connector must be too.
    When.waitFor({
        id: "conAudience",
        viewName: DETAIL,
        actions: function (element: UI5Element | null) {
            const buttons = element as SegmentedButton;
            buttons.setSelectedKey("advanced");
            buttons.fireSelectionChange({ item: buttons.getItems().filter((item) => item.getKey() === "advanced")[0] });
        }
    });
    iPress(When, "conSaveButton");
    Then.waitFor({
        id: "conSlug",
        viewName: DETAIL,
        check: function (field: UI5Element) { return (field as Input).getValueState() === "Error"; },
        success: function (field: UI5Element) {
            Opa5.assert.strictEqual((field as Input).getValueStateText(), SLUG_TAKEN, "a taken slug is refused at the slug");
        }
    });
    iType(When, "conSlug", "mail_helper");
    iPress(When, "conSaveButton");
    iSeeTheConnector(Then, "Mail helper tools");
    Then.waitFor({
        id: "connectorDetailPage",
        viewName: DETAIL,
        check: function () { return hash() === "connectors/mail_helper"; },
        success: function () {
            const sent = backend.bodies["POST connectors"] ?? {};
            Opa5.assert.deepEqual(Object.keys(sent).sort(),
                ["audience", "config", "description", "enabled", "name", "slug", "type"], "every field, no secret");
            Opa5.assert.deepEqual(sent.config, { agent: "gmail-agent" }, "the type's configuration only");
            Opa5.assert.strictEqual(sent.enabled, false, "a new connector starts switched off");
            Opa5.assert.strictEqual(sent.audience, "advanced", "the audience the agent's tier needs");
        }
    });

    Then.iStopTheApp();
});

opaTest("a connector changed elsewhere is not saved over", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/work_mail");

    iSeeTheConnector(Then, "Work mail");
    When.waitFor({
        id: "connectorDetailPage",
        viewName: DETAIL,
        success: function () { backend.connectors.bySlug("work_mail")!.updated_at = "2026-12-02T09:00:00Z"; }
    });
    iType(When, "conName", "Other");
    iPress(When, "conSaveButton");
    Then.waitFor({
        id: "conChangedElsewhere",
        viewName: DETAIL,
        check: function (strip: UI5Element) { return (strip as MessageStrip).getVisible(); },
        success: function () {
            Opa5.assert.strictEqual(backend.countRequests("PUT connectors/c-1"), 0, "nothing was sent over it");
        }
    });

    Then.iStopTheApp();
});

opaTest("delete asks, with Cancel the default, then removes the connector", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/work_mail");

    iSeeTheConnector(Then, "Work mail");
    iPress(When, "conDeleteButton");
    iSeeADialog(Then, function (dialog: UI5Element) {
        Opa5.assert.ok(textsIn(dialog).indexOf("4 user(s) enabled it") !== -1, "the question names the users");
        const focus = Element.getElementById(String((dialog as Dialog).getInitialFocus())) as Button | undefined;
        Opa5.assert.strictEqual(focus?.getText(), "Cancel", "Cancel has the focus");
    }, "the delete question");
    iPressInDialog(When, "Delete");
    Then.waitFor({
        id: "connectorsTable",
        viewName: LIST,
        check: function (table: UI5Element) { return slugsIn(table).length === 2; },
        success: function (table: UI5Element) {
            Opa5.assert.deepEqual(slugsIn(table), ["helpdesk_tools", "team_tools"], "work_mail is gone");
            Opa5.assert.strictEqual(backend.countRequests("DELETE connectors/c-1"), 1, "one DELETE");
        }
    });

    Then.iStopTheApp();
});

opaTest("a save that widens an entry that is on asks what is new; Cancel sends nothing, Save sends it", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/work_mail");

    iSeeTheConnector(Then, "Work mail");
    iFlip(When, "conAllowSend", true);
    iPress(When, "conSaveButton");
    iSeeADialog(Then, function (dialog: UI5Element) {
        const box = dialog as Dialog;
        Opa5.assert.strictEqual(box.getTitle(), "Widen what the connector allows?", "the question");
        const text = textsIn(box);
        Opa5.assert.ok(text.indexOf("Work mail is switched on.") !== -1, "names the entry");
        Opa5.assert.ok(text.indexOf("each mail is sent only after the user confirms it on a card") !== -1, "names sending");
        Opa5.assert.ok(text.indexOf("Each user signs in with their own mailbox") === -1, "only what is new");
        const focus = Element.getElementById(String(box.getInitialFocus())) as Button | undefined;
        Opa5.assert.strictEqual(focus?.getText(), "Cancel", "Cancel has the focus");
    }, "the widening question");
    iPressInDialog(When, "Cancel");
    Then.waitFor({
        id: "conAllowSend",
        viewName: DETAIL,
        success: function (toggle: UI5Element) {
            Opa5.assert.strictEqual(backend.countRequests("PUT connectors/c-1"), 0, "Cancel sends nothing");
            Opa5.assert.ok((toggle as Switch).getState(), "the input stays");
        }
    });
    iPress(When, "conSaveButton");
    iPressInDialog(When, "Save");
    Then.waitFor({
        id: "connectorDetailPage",
        viewName: DETAIL,
        check: function () { return backend.countRequests("PUT connectors/c-1") === 1; },
        success: function () {
            const config = (backend.bodies["PUT connectors/c-1"] ?? {}).config as Record<string, unknown>;
            Opa5.assert.strictEqual(config.allow_send, true, "Save in the question sends the PUT");
        }
    });
    // Saved, the stored entry is what was agreed: saving it again asks nothing.
    iType(When, "conName", "Work mailbox");
    iPress(When, "conSaveButton");
    iSeeTheConnector(Then, "Work mailbox");

    Then.iStopTheApp();
});

opaTest("leaving with unsaved changes asks; Cancel stays with the input, Discard goes", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/work_mail");

    iSeeTheConnector(Then, "Work mail");
    iType(When, "conName", "Changed");
    When.waitFor({ id: "connectorDetailPage-navButton", viewName: DETAIL, actions: new Press() });
    iSeeADialog(Then, function (dialog: UI5Element) {
        Opa5.assert.ok(textsIn(dialog).indexOf("This connector has changes that are not saved. Discard them?") !== -1,
            "the question");
    }, "the leave question");
    iPressInDialog(When, "Cancel");
    Then.waitFor({
        id: "conName",
        viewName: DETAIL,
        success: function (field: UI5Element) {
            Opa5.assert.strictEqual((field as Input).getValue(), "Changed", "Cancel keeps the input");
            Opa5.assert.strictEqual(hash(), "connectors/work_mail", "and the page");
        }
    });
    When.waitFor({ id: "connectorDetailPage-navButton", viewName: DETAIL, actions: new Press() });
    iPressInDialog(When, "Discard");
    Then.waitFor({
        id: "connectorsTable",
        viewName: LIST,
        check: function () { return hash() === "connectors"; },
        success: function () {
            Opa5.assert.strictEqual(backend.countRequests("PUT connectors/c-1"), 0, "nothing was saved");
        }
    });

    Then.iStopTheApp();
});

opaTest("a secret the server could not store is said above the form; the input stays", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/work_mail");

    iSeeTheConnector(Then, "Work mail");
    When.waitFor({
        id: "connectorDetailPage",
        viewName: DETAIL,
        success: function () { backend.connectors.failSecretStore = true; }
    });
    iPress(When, "conSecretReplace");
    iType(When, "conSecret", "another-secret");
    iPress(When, "conSaveButton");
    Then.waitFor({
        id: "conSaveError",
        viewName: DETAIL,
        check: function (strip: UI5Element) { return (strip as MessageStrip).getVisible(); },
        success: function (strip: UI5Element) {
            Opa5.assert.strictEqual((strip as MessageStrip).getText(), `Not saved: ${SECRET_NOT_STORED}`, "the server's text");
            Opa5.assert.strictEqual(backend.connectors.secrets["c-1"], "stored-secret", "the stored secret is unchanged");
        },
        errorMessage: "The 503 was not shown"
    });
    Then.waitFor({
        id: "conSecret",
        viewName: DETAIL,
        success: function (field: UI5Element) {
            Opa5.assert.strictEqual((field as Input).getValue(), "another-secret", "the typed secret stays for a retry");
        }
    });

    Then.iStopTheApp();
});

opaTest("a refusal of the agent goes to the agent field; the list shows the first problem with a link to the rest", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors");

    // btp-agent, which helpdesk_tools offers, gets an approving Bitbucket
    // entry and the tier advanced: two problems on the list.
    When.waitFor({
        id: "connectorsTable",
        viewName: LIST,
        success: function () {
            const agent = backend.agents.find((a) => a.name === "btp-agent")!;
            agent.mcp_servers = agent.mcp_servers.concat([{ url: "builtin:bitbucket", auth_mode: "destination",
                oauth: { destination: "bitbucket", workspace: "team", allow_comment: true, allow_approve: true } }]);
            agent.tier = "advanced";
        }
    });
    When.waitFor({
        id: "connectorsPage",
        viewName: LIST,
        success: function () { HashChanger.getInstance().setHash("connectors/work_mail"); }
    });
    iSeeTheConnector(Then, "Work mail");
    When.waitFor({ id: "connectorDetailPage-navButton", viewName: DETAIL, actions: new Press() });
    Then.waitFor({
        id: "connectorsTable",
        viewName: LIST,
        check: function (table: UI5Element) { return slugsIn(table).length === 3; },
        success: function (table: UI5Element) {
            const row = ((table as Table).getItems() as ColumnListItem[])[0];
            const cell = row.getCells()[5];
            Opa5.assert.ok(textsIn(cell).indexOf(PROBLEM_HOLDS) !== -1, "the first problem's text is in the cell");
            Opa5.assert.ok(textsIn(cell).indexOf("+1 more") !== -1, "and how many more");
        }
    });
    When.waitFor({
        controlType: "sap.m.Link",
        viewName: LIST,
        matchers: new PropertyStrictEquals({ name: "text", value: "+1 more" }),
        actions: new Press()
    });
    iSeeTheConnector(Then, "Helpdesk tools");
    Then.waitFor({
        id: "conProblems",
        viewName: DETAIL,
        success: function (strip: UI5Element) {
            const text = (strip as MessageStrip).getText();
            Opa5.assert.ok(text.indexOf(PROBLEM_HOLDS) !== -1 && text.indexOf(PROBLEM_AGENT_TIER) !== -1,
                "the detail page lists every problem");
        }
    });
    When.waitFor({
        id: "conAudience",
        viewName: DETAIL,
        actions: function (element: UI5Element | null) {
            const buttons = element as SegmentedButton;
            buttons.setSelectedKey("advanced");
            buttons.fireSelectionChange({ item: buttons.getItems().filter((item) => item.getKey() === "advanced")[0] });
        }
    });
    iPress(When, "conSaveButton");
    Then.waitFor({
        id: "conAgent",
        viewName: DETAIL,
        check: function (select: UI5Element) { return (select as Select).getValueState() === "Error"; },
        success: function (select: UI5Element) {
            Opa5.assert.strictEqual((select as Select).getValueStateText(), `config.agent: ${PROBLEM_HOLDS}`,
                "the server's text at the agent field");
            Opa5.assert.strictEqual(backend.countRequests("PUT connectors/c-2"), 1, "it was the server's refusal");
        },
        errorMessage: "The agent field does not show the refusal"
    });

    Then.iStopTheApp();
});

opaTest("the calendar's scopes follow Allow write, as the server's sign-in asks them", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/_new");

    iSeeTheConnector(Then, "New connector");
    When.waitFor({
        id: "conTypeSelect",
        viewName: DETAIL,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            select.setSelectedKey("outlook_calendar");
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
    Then.waitFor({
        id: "conScopes",
        viewName: DETAIL,
        check: function (text: UI5Element) { return (text as Text).getText(false).indexOf("Calendars") !== -1; },
        success: function (text: UI5Element) {
            const scopes = (text as Text).getText(false).split(" ");
            Opa5.assert.ok(scopes.indexOf("Calendars.Read") !== -1, "read-only without Allow write");
            Opa5.assert.ok(scopes.indexOf("Calendars.ReadWrite") === -1, "no write permission asked");
        }
    });
    iFlip(When, "conAllowWrite", true);
    Then.waitFor({
        id: "conScopes",
        viewName: DETAIL,
        check: function (text: UI5Element) { return (text as Text).getText(false).indexOf("Calendars.ReadWrite") !== -1; },
        success: function (text: UI5Element) {
            const scopes = (text as Text).getText(false).split(" ");
            Opa5.assert.ok(scopes.indexOf("Calendars.Read") === -1, "Calendars.ReadWrite in its place");
            Opa5.assert.ok(scopes.indexOf("Calendars.Read.Shared") !== -1, "the shared read stays");
        }
    });

    Then.iStopTheApp();
});

opaTest("an agent with a further write switch is refused at the agent field", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/helpdesk_tools");

    iSeeTheConnector(Then, "Helpdesk tools");
    When.waitFor({
        id: "connectorDetailPage",
        viewName: DETAIL,
        success: function () {
            const agent = backend.agents.find((a) => a.name === "btp-agent")!;
            agent.mcp_servers = agent.mcp_servers.concat([{ url: "builtin:git", auth_mode: "destination",
                oauth: { destination: "git", provider: "github", repositories: ["team/app"], allow_push: true } }]);
        }
    });
    iType(When, "conName", "Helpdesk tools v2");
    iPress(When, "conSaveButton");
    Then.waitFor({
        id: "conAgent",
        viewName: DETAIL,
        check: function (select: UI5Element) { return (select as Select).getValueState() === "Error"; },
        success: function (select: UI5Element) {
            Opa5.assert.strictEqual((select as Select).getValueStateText(),
                "config.agent: an agent offered as a connector may not hold a builtin:git entry with allow_push",
                "the server's rule for a git push switch");
        },
        errorMessage: "The write switch was not refused"
    });

    Then.iStopTheApp();
});

const TENANT = "00000000-0000-0000-0000-000000000000";
const CLIENT = "11111111-2222-3333-4444-555555555555";
const TEAM = "aaaaaaaa-1111-2222-3333-444444444444";
const CONSENT = "needs a tenant administrator's consent";

/** Picks the type of a new connector as a user does: the change event fires. */
function iPickTheType(When: Common, type: string): void {
    When.waitFor({
        id: "conTypeSelect",
        viewName: DETAIL,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            select.setSelectedKey(type);
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
}

/** Puts `text` (several lines) into the text area `id`, as typing does. */
function iFillLines(When: Common, id: string, text: string): void {
    When.waitFor({
        id,
        viewName: DETAIL,
        actions: function (element: UI5Element | null) {
            const area = element as TextArea;
            area.setValue(text);
            area.fireLiveChange({ value: text });
        }
    });
}

function iSeeTheScopes(Then: Common, has: string[], lacks: string[], what: string): void {
    Then.waitFor({
        id: "conScopes",
        viewName: DETAIL,
        check: function (text: UI5Element) {
            const scopes = (text as Text).getText(false).split(" ");
            return has.every((s) => scopes.indexOf(s) !== -1) && lacks.every((s) => scopes.indexOf(s) === -1);
        },
        success: function () { Opa5.assert.ok(true, what); },
        errorMessage: `The scopes are not right: ${what}`
    });
}

opaTest("a Teams connector: channel reads on by default, the admin consent named while they are on, a pin and chats sent as typed", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/_new");

    iSeeTheConnector(Then, "New connector");
    iPickTheType(When, "teams");
    Then.waitFor({
        id: "conAllowChannelRead",
        viewName: DETAIL,
        success: function (toggle: UI5Element) {
            Opa5.assert.ok((toggle as Switch).getState(), "a new Teams connector reads channel messages");
        }
    });
    Then.waitFor({
        id: "conAdminConsent",
        viewName: DETAIL,
        check: function (strip: UI5Element) { return (strip as MessageStrip).getVisible(); },
        success: function (strip: UI5Element) {
            Opa5.assert.ok((strip as MessageStrip).getText().indexOf("ChannelMessage.Read.All") !== -1, "the sign-in panel names the consent");
        }
    });
    iSeeTheScopes(Then, ["Team.ReadBasic.All", "ChannelMessage.Read.All"], ["Chat.Read"], "channel reads ask for their scope");
    iType(When, "conSlug", "team_chat");
    iType(When, "conName", "Team chat");
    iType(When, "conTenant", TENANT);
    iType(When, "conClientId", CLIENT);
    iFillLines(When, "conTeams", `${TEAM}\n`);
    Then.waitFor({
        id: "conAllowChatSend",
        viewName: DETAIL,
        enabled: false,
        success: function (toggle: UI5Element) {
            Opa5.assert.notOk((toggle as Switch).getEnabled(), "chat sending waits for chats");
        }
    });
    iFlip(When, "conAllowChats", true);
    Then.waitFor({
        id: "conAllowChatSend",
        viewName: DETAIL,
        check: function (toggle: UI5Element) { return (toggle as Switch).getEnabled(); },
        success: function () { Opa5.assert.ok(true, "chats on: chat sending can be switched"); }
    });
    iSeeTheScopes(Then, ["Chat.Read"], ["ChatMessage.Send"], "chats ask for Chat.Read only");
    iType(When, "conSecret", "team-secret");

    iFlip(When, "conEnabledSwitch", true);
    iSeeADialog(Then, function (dialog: UI5Element) {
        const box = dialog as Dialog;
        const text = textsIn(box);
        Opa5.assert.ok(text.indexOf("Team chat (Microsoft Teams)") !== -1, "who");
        Opa5.assert.ok(text.indexOf("only in the 1 listed team(s)") !== -1, "the pin");
        Opa5.assert.ok(text.indexOf("read the user's chats") !== -1, "chats");
        Opa5.assert.ok(text.indexOf(CONSENT) !== -1, "the admin consent");
        const focus = Element.getElementById(String(box.getInitialFocus())) as Button | undefined;
        Opa5.assert.strictEqual(focus?.getText(), "Cancel", "Cancel has the focus");
    }, "the enable question with channel reads");
    iPressInDialog(When, "Cancel");
    Then.waitFor({
        id: "conEnabledSwitch",
        viewName: DETAIL,
        check: function (toggle: UI5Element) { return !(toggle as Switch).getState(); },
        success: function () { Opa5.assert.ok(true, "Cancel leaves it off"); }
    });

    iFlip(When, "conAllowChannelRead", false);
    Then.waitFor({
        id: "conAdminConsent",
        viewName: DETAIL,
        visible: false,
        check: function (strip: UI5Element) { return !(strip as MessageStrip).getVisible(); },
        success: function () { Opa5.assert.ok(true, "no consent notice without channel reads"); }
    });
    iSeeTheScopes(Then, ["Chat.Read"], ["ChannelMessage.Read.All"], "no ChannelMessage.Read.All without channel reads");
    iFlip(When, "conEnabledSwitch", true);
    iSeeADialog(Then, function (dialog: UI5Element) {
        const text = textsIn(dialog);
        Opa5.assert.ok(text.indexOf(CONSENT) === -1, "the consent line is gone");
        Opa5.assert.ok(text.indexOf("Channel messages and replies are not read.") !== -1, "no channel reads");
    }, "the enable question without channel reads");
    iPressInDialog(When, "Cancel");

    iFlip(When, "conAllowChannelRead", true);
    iFlip(When, "conEnabledSwitch", true);
    iSeeADialog(Then, function (dialog: UI5Element) {
        Opa5.assert.ok(textsIn(dialog).indexOf(CONSENT) !== -1, "the consent line is back");
    }, "the enable question with channel reads again");
    iPressInDialog(When, "Switch on");
    iPress(When, "conSaveButton");
    iSeeTheConnector(Then, "Team chat");
    Then.waitFor({
        id: "connectorDetailPage",
        viewName: DETAIL,
        check: function () { return hash() === "connectors/team_chat"; },
        success: function () {
            const sent = backend.bodies["POST connectors"] ?? {};
            Opa5.assert.deepEqual(sent.config, {
                tenant: TENANT, client_id: CLIENT, allow_channel_read: true, allow_channel_post: false, allow_chats: true,
                allow_chat_send: false, teams: [TEAM]
            }, "every switch written out, the pin as typed, the blank line dropped");
            Opa5.assert.deepEqual(sent.secret, { client_secret: "team-secret" }, "the secret");
            Opa5.assert.strictEqual(sent.enabled, true, "switched on");
        }
    });

    Then.iStopTheApp();
});

opaTest("a SharePoint connector with a site list and uploads; a bad site and the server's refusal mark the site field", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("connectors/_new");

    iSeeTheConnector(Then, "New connector");
    iPickTheType(When, "sharepoint");
    iSeeTheScopes(Then, ["Sites.Read.All", "Files.Read.All"], ["Files.ReadWrite.All"], "reads only");
    iType(When, "conSlug", "files");
    iType(When, "conName", "Files");
    iType(When, "conTenant", TENANT);
    iType(When, "conClientId", CLIENT);
    iType(When, "conSecret", "files-secret");
    iFlip(When, "conAllowUpload", true);
    iSeeTheScopes(Then, ["Files.ReadWrite.All"], ["Files.Read.All"], "uploads ask for Files.ReadWrite.All in its place");
    iFillLines(When, "conSites", "https://contoso-my.sharepoint.com");
    iPress(When, "conSaveButton");
    Then.waitFor({
        id: "conSites",
        viewName: DETAIL,
        check: function (area: UI5Element) { return (area as TextArea).getValueState() === "Error"; },
        success: function (area: UI5Element) {
            Opa5.assert.ok((area as TextArea).getValueStateText().indexOf("Site 1 of the list is not a SharePoint site URL") === 0,
                "a OneDrive host is refused before sending");
            Opa5.assert.strictEqual(backend.countRequests("POST connectors"), 0, "nothing was sent");
        }
    });
    iFillLines(When, "conSites", "https://contoso.sharepoint.com/sites/finance\nhttps://contoso.sharepoint.com/teams/hr");
    When.waitFor({
        id: "connectorDetailPage",
        viewName: DETAIL,
        success: function () {
            backend.failNext = { path: "connectors", method: "POST", status: 422,
                body: { detail: `config.sites[0]: ${SITE_URL_RULE}` } };
        }
    });
    iPress(When, "conSaveButton");
    Then.waitFor({
        id: "conSites",
        viewName: DETAIL,
        check: function (area: UI5Element) { return (area as TextArea).getValueState() === "Error"; },
        success: function (area: UI5Element) {
            Opa5.assert.strictEqual((area as TextArea).getValueStateText(), `config.sites[0]: ${SITE_URL_RULE}`,
                "the server's text at the site field");
        },
        errorMessage: "The site field does not show the server's refusal"
    });
    iPress(When, "conSaveButton");
    iSeeTheConnector(Then, "Files");
    Then.waitFor({
        id: "connectorDetailPage",
        viewName: DETAIL,
        check: function () { return hash() === "connectors/files"; },
        success: function () {
            Opa5.assert.deepEqual((backend.bodies["POST connectors"] ?? {}).config, {
                tenant: TENANT, client_id: CLIENT, allow_upload: true,
                sites: ["https://contoso.sharepoint.com/sites/finance", "https://contoso.sharepoint.com/teams/hr"]
            }, "the sites one per line, as typed");
        }
    });

    Then.iStopTheApp();
});
