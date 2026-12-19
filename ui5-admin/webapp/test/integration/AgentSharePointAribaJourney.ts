import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import Press from "sap/ui/test/actions/Press";
import EnterText from "sap/ui/test/actions/EnterText";
import HashChanger from "sap/ui/core/routing/HashChanger";
import Element from "sap/ui/core/Element";
import type Button from "sap/m/Button";
import type ColumnListItem from "sap/m/ColumnListItem";
import type Dialog from "sap/m/Dialog";
import type HBox from "sap/m/HBox";
import type Input from "sap/m/Input";
import type Select from "sap/m/Select";
import type Switch from "sap/m/Switch";
import type Table from "sap/m/Table";
import type Text from "sap/m/Text";
import type TextArea from "sap/m/TextArea";
import type UI5Element from "sap/ui/core/Element";
import type { McpServer } from "../../service/types";
import Common, { backend } from "./pages/Common";
import { messageOf } from "./pages/ODataList";

// The upload folder, documents folder and register of a builtin:sharepoint
// entry (agents/sharepoint_views.py, `upload_config`, `documents_folder_of`,
// `register_config`) and the event pins of a builtin:ariba entry
// (agents/ariba_filter.py) in the server dialog. Fixtures (FakeBackend.reset):
// gmail-agent (101) has two other servers, so a new one is the third.
// Placeholders only: no tenant, site, folder or destination of a landscape.

Opa5.extendConfig({ viewNamespace: "com.agent.admin.view.", autoWait: true });

QUnit.module("Agent journey: SharePoint upload folder and Ariba event pins");

const VIEW = "AgentDetail";
const PUT_101 = "PUT agents/101";
const SITE = "example.sharepoint.com:/sites/team";
const VIEWS = { team: { kind: "table", table: "TeamMembers", columns: ["Name", "ID"] } };

function sibling<T extends UI5Element>(anchor: UI5Element, anchorId: string, id: string): T {
    return Element.getElementById(anchor.getId().replace(new RegExp(`${anchorId}$`), id)) as T;
}

function iPickTheToolset(Given: Common, When: Common, key: string): void {
    Given.iStartTheApp("agents/101");
    When.waitFor({ id: "addServerButton", viewName: VIEW, actions: new Press() });
    When.waitFor({
        id: "serverKind",
        viewName: VIEW,
        searchOpenDialogs: true,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            select.setSelectedKey(key);
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
}

/** Starts the app with `server` stored as gmail-agent's third server and opens it. */
function iOpenAStoredServer(Given: Common, When: Common, server: McpServer): void {
    Given.iStartTheApp("agents");
    // reset() runs when the app starts, so add the stored server after it.
    When.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const agent = backend.agents.find((a) => a.id === 101)!;
            agent.mcp_servers = agent.mcp_servers.concat([JSON.parse(JSON.stringify(server)) as McpServer]);
            HashChanger.getInstance().setHash("agents/101");
        }
    });
    When.waitFor({
        id: "serversTable",
        viewName: VIEW,
        matchers: function (element: UI5Element) {
            return ((element as Table).getItems() as ColumnListItem[]).length === 3;
        },
        actions: function (element: UI5Element | null) {
            const row = (element as Table).getItems()[2] as ColumnListItem;
            ((row.getCells()[2] as HBox).getItems()[0] as Button).firePress();
        }
    });
}

function iType(When: Common, id: string, text: string): void {
    When.waitFor({ id, viewName: VIEW, searchOpenDialogs: true, actions: new EnterText({ text, clearTextFirst: true }) });
}

function iPressOkAndSave(When: Common): void {
    When.waitFor({ id: "serverConfirm", viewName: VIEW, searchOpenDialogs: true, actions: new Press() });
    When.waitFor({ id: "saveAgentButton", viewName: VIEW, actions: new Press() });
}

function iSeeTheSentServer(Then: Common, expected: McpServer, what: string): void {
    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        check: () => backend.countRequests(PUT_101) === 1,
        success: function () {
            const sent = (backend.bodies[PUT_101]?.mcp_servers ?? []) as McpServer[];
            Opa5.assert.deepEqual(sent[2], expected, what);
        },
        errorMessage: `Not saved: ${what}`
    });
}

// --- sharepoint ---
opaTest("an upload-only SharePoint entry is saved with exactly its keys", function (Given: Common, When: Common, Then: Common) {
    iPickTheToolset(Given, When, "builtin:sharepoint");
    Then.waitFor({
        id: "oauthSharePointAllowUpload",
        viewName: VIEW,
        searchOpenDialogs: true,
        visible: false,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Switch).getEnabled(), false, "Allow upload is off limits without a folder");
            Opa5.assert.ok(sibling<Input>(element, "oauthSharePointAllowUpload", "oauthSharePointUploadFolder").getVisible(),
                "the upload folder is shown");
        }
    });
    iType(When, "oauthDestination", "GRAPH");
    iType(When, "oauthSharePointSite", SITE);
    iType(When, "oauthSharePointLibrary", "Documents");
    iType(When, "oauthSharePointUploadFolder", "Reports/Out");
    When.waitFor({
        id: "oauthSharePointAllowUpload",
        viewName: VIEW,
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) { return (element as Switch).getEnabled(); },
        actions: function (element: UI5Element | null) {
            const control = element as Switch;
            control.setState(true);
            control.fireChange({ state: true });
        }
    });
    iPressOkAndSave(When);
    iSeeTheSentServer(Then, {
        url: "builtin:sharepoint", auth_mode: "destination",
        oauth: { destination: "GRAPH", site: SITE, library: "Documents", upload_folder: "Reports/Out", allow_upload: true }
    }, "no path, no views, the folder as typed and the switch as true");
    Then.iStopTheApp();
});

opaTest("a stored SharePoint workbook entry with a folder round-trips unchanged", function (Given: Common, When: Common, Then: Common) {
    const stored: McpServer = {
        url: "builtin:sharepoint", auth_mode: "destination",
        oauth: { destination: "GRAPH", site: SITE, library: "Documents", path: "Team/Book.xlsx",
            views: VIEWS, upload_folder: "Team/Out", allow_upload: true }
    };
    iOpenAStoredServer(Given, When, stored);
    Then.waitFor({
        id: "oauthSharePointUploadFolder",
        viewName: VIEW,
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Input).getValue(), "Team/Out", "the folder is shown as stored");
            Opa5.assert.strictEqual(sibling<Switch>(element, "oauthSharePointUploadFolder", "oauthSharePointAllowUpload")
                .getState(), true, "Allow upload is on");
        }
    });
    iPressOkAndSave(When);
    iSeeTheSentServer(Then, stored, "the stored entry comes back unchanged");
    Then.iStopTheApp();
});

opaTest("Allow upload cannot stay on without a folder", function (Given: Common, When: Common, Then: Common) {
    iOpenAStoredServer(Given, When, {
        url: "builtin:sharepoint", auth_mode: "destination",
        oauth: { destination: "GRAPH", site: SITE, library: "Documents", path: "Team/Book.xlsx",
            views: VIEWS, upload_folder: "Team/Out", allow_upload: true }
    });
    iType(When, "oauthSharePointUploadFolder", "");
    Then.waitFor({
        id: "oauthSharePointAllowUpload",
        viewName: VIEW,
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            Opa5.assert.ok((element as Switch).getEnabled(), "a switch that is on can still be switched off");
        }
    });
    When.waitFor({ id: "serverConfirm", viewName: VIEW, searchOpenDialogs: true, actions: new Press() });
    Then.waitFor({
        controlType: "sap.m.Dialog",
        searchOpenDialogs: true,
        matchers: function (dialog: UI5Element) { return (dialog as Dialog).getType() === "Message"; },
        success: function (dialogs: UI5Element[]) {
            Opa5.assert.ok(messageOf(dialogs[0]).indexOf("Allow upload requires an upload folder") > -1,
                "the dialog says why, in a fixed text");
            new Press().executeOn((dialogs[0] as Dialog).getButtons()[0]);
        }
    });
    Then.iStopTheApp();
});

// --- sharepoint: documents folder and register ---
// Keys of the register in an order of their own: a stored entry nobody edits
// goes back in exactly that order.
const REGISTER = { sheet: "Suppliers", path: "General/Register.xlsx", columns: ["Event id", "Supplier", "Status"],
    key: ["Event id", "Supplier"], manual_columns: ["Comment"] };
const SP_REGISTERED: McpServer = {
    url: "builtin:sharepoint", auth_mode: "destination",
    oauth: { destination: "GRAPH", site: SITE, library: "Documents", upload_folder: "Team/Out", allow_upload: true,
        documents_folder: "Team/Documents", register: REGISTER }
};

function iSeeAMessageBox(Then: Common, part: string, what: string): void {
    Then.waitFor({
        controlType: "sap.m.Dialog",
        searchOpenDialogs: true,
        matchers: function (dialog: UI5Element) { return (dialog as Dialog).getType() === "Message"; },
        success: function (dialogs: UI5Element[]) {
            Opa5.assert.ok(messageOf(dialogs[0]).indexOf(part) > -1, what);
            new Press().executeOn((dialogs[0] as Dialog).getButtons()[0]);
        }
    });
}

function iSwitchAllowUpload(When: Common, state: boolean): void {
    When.waitFor({
        id: "oauthSharePointAllowUpload",
        viewName: VIEW,
        searchOpenDialogs: true,
        actions: function (element: UI5Element | null) {
            const control = element as Switch;
            control.setState(state);
            control.fireChange({ state });
        }
    });
}

opaTest("a stored SharePoint entry with a documents folder and a register round-trips unchanged", function (Given: Common, When: Common, Then: Common) {
    iOpenAStoredServer(Given, When, SP_REGISTERED);
    Then.waitFor({
        id: "oauthSharePointDocumentsFolder",
        viewName: VIEW,
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Input).getValue(), "Team/Documents", "the documents folder is shown as stored");
            const register = sibling<TextArea>(element, "oauthSharePointDocumentsFolder", "oauthSharePointRegister");
            Opa5.assert.deepEqual(JSON.parse(register.getValue()), REGISTER, "the register is shown as JSON");
            Opa5.assert.ok(register.getEnabled(), "and can be edited while Allow upload is on");
            const hint = sibling<Text>(element, "oauthSharePointDocumentsFolder", "oauthSharePointRegisterHint").getText(false);
            Opa5.assert.ok(hint.indexOf("People add comments only in the manual columns. An Excel note or comment, "
                + "an extra sheet or a changed header stops the updates until it is removed.") > -1,
            "the hint says where comments go and what stops the updates");
        }
    });
    iPressOkAndSave(When);
    iSeeTheSentServer(Then, SP_REGISTERED, "the stored entry comes back unchanged");
    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const sent = (backend.bodies[PUT_101]?.mcp_servers ?? []) as McpServer[];
            Opa5.assert.strictEqual(JSON.stringify((sent[2].oauth as { register?: unknown } | undefined)?.register), JSON.stringify(REGISTER),
                "the register keeps its key order");
        }
    });
    Then.iStopTheApp();
});

opaTest("the documents folder is sent as typed and the register as the JSON object typed", function (Given: Common, When: Common, Then: Common) {
    iPickTheToolset(Given, When, "builtin:sharepoint");
    Then.waitFor({
        id: "oauthSharePointDocumentsFolder",
        viewName: VIEW,
        searchOpenDialogs: true,
        visible: false,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Input).getEnabled(), false, "off limits while Allow upload is off");
            Opa5.assert.strictEqual(sibling<TextArea>(element, "oauthSharePointDocumentsFolder", "oauthSharePointRegister")
                .getEnabled(), false, "the register likewise");
        }
    });
    iType(When, "oauthDestination", "GRAPH");
    iType(When, "oauthSharePointSite", SITE);
    iType(When, "oauthSharePointLibrary", "Documents");
    iType(When, "oauthSharePointUploadFolder", "Reports/Out");
    iSwitchAllowUpload(When, true);
    iType(When, "oauthSharePointDocumentsFolder", "Reports/Documents");
    iType(When, "oauthSharePointRegister", JSON.stringify(REGISTER));
    iPressOkAndSave(When);
    iSeeTheSentServer(Then, {
        url: "builtin:sharepoint", auth_mode: "destination",
        oauth: { destination: "GRAPH", site: SITE, library: "Documents", upload_folder: "Reports/Out", allow_upload: true,
            documents_folder: "Reports/Documents", register: REGISTER }
    }, "the folder and the register as typed");
    Then.iStopTheApp();
});

opaTest("a register text that is no JSON object is refused before the save, without quoting it", function (Given: Common, When: Common, Then: Common) {
    iOpenAStoredServer(Given, When, SP_REGISTERED);
    iType(When, "oauthSharePointRegister", "{ path: SECRETVALUE");
    When.waitFor({ id: "serverConfirm", viewName: VIEW, searchOpenDialogs: true, actions: new Press() });
    Then.waitFor({
        id: "oauthSharePointRegister",
        viewName: VIEW,
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) { return (element as TextArea).getValueState() === "Error"; },
        success: function (element: UI5Element) {
            const text = (element as TextArea).getValueStateText();
            Opa5.assert.strictEqual(text, "Register is not valid JSON.", "a fixed text");
            Opa5.assert.strictEqual(text.indexOf("SECRETVALUE"), -1, "the typed text is not quoted");
            Opa5.assert.strictEqual(backend.countRequests(PUT_101), 0, "nothing is saved");
        }
    });
    iType(When, "oauthSharePointRegister", "[1]");
    When.waitFor({ id: "serverConfirm", viewName: VIEW, searchOpenDialogs: true, actions: new Press() });
    Then.waitFor({
        id: "oauthSharePointRegister",
        viewName: VIEW,
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) {
            return (element as TextArea).getValueStateText().indexOf("Register must be a JSON object") === 0;
        },
        success: function () {
            Opa5.assert.ok(true, "an array is no register");
        }
    });
    When.waitFor({ id: "serverCancel", viewName: VIEW, searchOpenDialogs: true, actions: new Press() });
    Then.iStopTheApp();
});

opaTest("Allow upload switched off with a documents folder or register says to clear them or switch back", function (Given: Common, When: Common, Then: Common) {
    iOpenAStoredServer(Given, When, SP_REGISTERED);
    iSwitchAllowUpload(When, false);
    Then.waitFor({
        id: "oauthSharePointDocumentsFolder",
        viewName: VIEW,
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            const input = element as Input;
            Opa5.assert.ok(input.getEnabled(), "a filled field stays editable, so it can be cleared");
            Opa5.assert.strictEqual(input.getValueState(), "Error", "and says why the save is refused");
            Opa5.assert.ok(input.getValueStateText().indexOf("switch Allow upload back on") > -1);
        }
    });
    When.waitFor({ id: "serverConfirm", viewName: VIEW, searchOpenDialogs: true, actions: new Press() });
    iSeeAMessageBox(Then, "Documents folder needs Allow upload: clear it, or switch Allow upload back on",
        "the documents folder first, in a fixed text");
    iType(When, "oauthSharePointDocumentsFolder", "");
    When.waitFor({ id: "serverConfirm", viewName: VIEW, searchOpenDialogs: true, actions: new Press() });
    iSeeAMessageBox(Then, "Register needs Allow upload: clear it, or switch Allow upload back on",
        "then the register: nothing is dropped silently");
    iType(When, "oauthSharePointRegister", "");
    iPressOkAndSave(When);
    iSeeTheSentServer(Then, {
        url: "builtin:sharepoint", auth_mode: "destination",
        oauth: { destination: "GRAPH", site: SITE, library: "Documents", upload_folder: "Team/Out" }
    }, "both cleared and the switch off: neither key is sent");
    Then.iStopTheApp();
});

// --- ariba ---
opaTest("Ariba event pins are sent as lists and read back as text", function (Given: Common, When: Common, Then: Common) {
    iPickTheToolset(Given, When, "builtin:ariba");
    iType(When, "oauthDestination", "ARIBA_API");
    iType(When, "oauthAribaEventTypes", "RFP");
    iType(When, "oauthAribaEventStatuses", "Pending Selection, Completed");
    iPressOkAndSave(When);
    iSeeTheSentServer(Then, {
        url: "builtin:ariba", auth_mode: "destination",
        oauth: { destination: "ARIBA_API", event_types: ["RFP"], event_statuses: ["Pending Selection", "Completed"] }
    }, "both pins as lists");
    Then.iStopTheApp();
});

opaTest("a blank Ariba pin field sends no key", function (Given: Common, When: Common, Then: Common) {
    iOpenAStoredServer(Given, When, {
        url: "builtin:ariba", auth_mode: "destination",
        oauth: { destination: "ARIBA_API", event_types: ["RFP"], event_statuses: ["Pending Selection", "Completed"] }
    });
    Then.waitFor({
        id: "oauthAribaEventStatuses",
        viewName: VIEW,
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Input).getValue(), "Pending Selection, Completed", "the statuses are shown");
            Opa5.assert.strictEqual(sibling<Input>(element, "oauthAribaEventStatuses", "oauthAribaEventTypes").getValue(),
                "RFP", "the types are shown");
        }
    });
    iType(When, "oauthAribaEventTypes", "");
    iPressOkAndSave(When);
    iSeeTheSentServer(Then, {
        url: "builtin:ariba", auth_mode: "destination",
        oauth: { destination: "ARIBA_API", event_statuses: ["Pending Selection", "Completed"] }
    }, "no event_types key, no empty list");
    Then.iStopTheApp();
});

// --- the fake ---
opaTest("the fake backend refuses what the server's gate refuses", function (Given: Common, When: Common, Then: Common) {
    const answers: { status: number; detail: string }[] = [];
    const bodies: McpServer[] = [
        { url: "builtin:ariba", auth_mode: "destination", oauth: { destination: "A", event_types: [] } },
        { url: "builtin:ariba", auth_mode: "destination", oauth: { destination: "A", event_statuses: ["X", "X"] } },
        { url: "builtin:sharepoint", auth_mode: "destination",
            oauth: { destination: "G", site: SITE, library: "Documents", allow_upload: true, path: "a.xlsx", views: VIEWS } },
        { url: "builtin:sharepoint", auth_mode: "destination",
            oauth: { destination: "G", site: SITE, library: "Documents", upload_folder: "Out/Book.xlsx" } },
        { url: "builtin:sharepoint", auth_mode: "destination",
            oauth: { destination: "G", site: SITE, library: "Documents", path: "a.xlsx" } },
        { url: "builtin:sharepoint", auth_mode: "destination",
            oauth: { destination: "G", site: SITE, library: "Documents" } },
        { url: "builtin:sharepoint", auth_mode: "destination",
            oauth: { destination: "G", site: SITE, library: "Documents", upload_folder: "Out", documents_folder: "Docs" } },
        { url: "builtin:sharepoint", auth_mode: "destination",
            oauth: { destination: "G", site: SITE, library: "Documents", upload_folder: "Out", register: REGISTER } }
    ];
    Given.iStartTheApp("agents");
    When.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            bodies.forEach((server) => {
                void window.fetch("backend/agents/101", {
                    method: "PUT", body: JSON.stringify({ mcp_servers: [server] })
                }).then(async (response) => {
                    answers.push({ status: response.status, detail: JSON.stringify(await response.json()) });
                });
            });
        }
    });
    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        check: () => answers.length === bodies.length,
        success: function () {
            Opa5.assert.deepEqual(answers.map((a) => a.status), bodies.map(() => 422), "every one is a 422");
            const all = answers.map((a) => a.detail).join(" ");
            ["oauth.event_types: a list of 1 to 10 texts", "oauth.event_statuses: the texts must be distinct",
                "oauth.allow_upload: requires oauth.upload_folder", "oauth.upload_folder: must be the path of a folder",
                "oauth.views: required with oauth.path", "oauth: needs a workbook (path and views) or an upload_folder",
                "oauth.documents_folder: requires oauth.allow_upload", "oauth.register: requires oauth.allow_upload"]
                .forEach((rule) => Opa5.assert.ok(all.indexOf(rule) > -1, rule));
        }
    });
    Then.iStopTheApp();
});
