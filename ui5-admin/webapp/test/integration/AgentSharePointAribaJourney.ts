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
import type UI5Element from "sap/ui/core/Element";
import type { McpServer } from "../../service/types";
import Common, { backend } from "./pages/Common";
import { messageOf } from "./pages/ODataList";

// The upload folder of a builtin:sharepoint entry (agents/sharepoint_views.py,
// `upload_config`) and the event pins of a builtin:ariba entry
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
            oauth: { destination: "G", site: SITE, library: "Documents" } }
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
                "oauth.views: required with oauth.path", "oauth: needs a workbook (path and views) or an upload_folder"]
                .forEach((rule) => Opa5.assert.ok(all.indexOf(rule) > -1, rule));
        }
    });
    Then.iStopTheApp();
});
