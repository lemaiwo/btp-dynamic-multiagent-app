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
import type UI5Element from "sap/ui/core/Element";
import Common, { backend } from "./pages/Common";
import { iPressInDialog, iSeeADialog } from "./pages/Dialogs";
import { REDIRECT_URI, SECRET_FOR_NEW_SIGN_IN, SLUG_TAKEN } from "./FakeConnectors";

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
