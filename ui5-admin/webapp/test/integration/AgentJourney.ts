import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import Press from "sap/ui/test/actions/Press";
import EnterText from "sap/ui/test/actions/EnterText";
import HashChanger from "sap/ui/core/routing/HashChanger";
import Element from "sap/ui/core/Element";
import type Button from "sap/m/Button";
import type CheckBox from "sap/m/CheckBox";
import type ColumnListItem from "sap/m/ColumnListItem";
import type CustomListItem from "sap/m/CustomListItem";
import type HBox from "sap/m/HBox";
import type Input from "sap/m/Input";
import type Item from "sap/ui/core/Item";
import type Link from "sap/m/Link";
import type List from "sap/m/List";
import type JSONModel from "sap/ui/model/json/JSONModel";
import type MultiComboBox from "sap/m/MultiComboBox";
import type MessageStrip from "sap/m/MessageStrip";
import type ObjectStatus from "sap/m/ObjectStatus";
import type Panel from "sap/m/Panel";
import type Select from "sap/m/Select";
import type Table from "sap/m/Table";
import type Text from "sap/m/Text";
import type TextArea from "sap/m/TextArea";
import type Title from "sap/m/Title";
import type UI5Element from "sap/ui/core/Element";
import type StepInput from "sap/m/StepInput";
import type Switch from "sap/m/Switch";
import Common, { backend } from "./pages/Common";
import type { McpServer } from "../../service/types";

Opa5.extendConfig({ viewNamespace: "com.agent.admin.view.", autoWait: true });

QUnit.module("Agent journey");

opaTest("creating an agent with two toolsets adds it to the list", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents");

    When.waitFor({ id: "addAgentButton", viewName: "Agents", actions: new Press() });

    When.waitFor({ id: "agentName", viewName: "AgentDetail", actions: new EnterText({ text: "new-agent" }) });
    When.waitFor({ id: "agentDescription", viewName: "AgentDetail", actions: new EnterText({ text: "A new agent" }) });
    When.waitFor({ id: "agentInstructions", viewName: "AgentDetail", actions: new EnterText({ text: "Do the thing." }) });

    // First toolset. The MCP server dialog is a Fragment added as a
    // *dependent* of the AgentDetail view (not a named view of its own), so
    // OPA5's "searchOpenDialogs" id matcher can only strip the view-id prefix
    // (and so match a bare id like "serverUrl") when it is also told which
    // view to walk up the dialog's parent chain to -- without viewName it
    // falls back to comparing the *full* prefixed id, which never matches.
    When.waitFor({ id: "addServerButton", viewName: "AgentDetail", actions: new Press() });
    When.waitFor({ id: "serverUrl", viewName: "AgentDetail", searchOpenDialogs: true, actions: new EnterText({ text: "https://a.hana.ondemand.com/mcp" }) });
    When.waitFor({ id: "serverConfirm", viewName: "AgentDetail", searchOpenDialogs: true, actions: new Press() });

    // Second toolset: a built-in typed by hand. sapnotes is the one that
    // needs no credential -- the catalog narrows every built-in to the modes
    // its factory can build with, so gmail here would flip to oauth2 and OK
    // would (correctly) refuse the dialog for want of a client id.
    When.waitFor({ id: "addServerButton", viewName: "AgentDetail", actions: new Press() });
    When.waitFor({ id: "serverUrl", viewName: "AgentDetail", searchOpenDialogs: true, actions: new EnterText({ text: "builtin:sapnotes" }) });
    When.waitFor({ id: "serverConfirm", viewName: "AgentDetail", searchOpenDialogs: true, actions: new Press() });

    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            Opa5.assert.ok(
                backend.agents.some((a) => a.name === "new-agent" && a.mcp_servers.length === 2),
                "the agent reached the backend with both toolsets"
            );
            Opa5.assert.strictEqual((backend.bodies["POST agents"] ?? {}).tier, "basic",
                "a new agent is sent with tier basic");
        }
    });

    Then.iStopTheApp();
});

// FakeBackend.reset() fixtures btp-agent (id 100) with peers ["gmail-agent"]
// and model_name "gpt-4o" (present in the fake GET /model list), and
// gmail-agent (id 101) with model_name "retired-model" (deliberately absent
// from that list) -- see FakeBackend.ts.

opaTest("editing an existing agent shows its peers and model override populated, and excludes itself as a peer", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "agentPeers",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            const multiComboBox = element as MultiComboBox;
            Opa5.assert.deepEqual(
                multiComboBox.getSelectedKeys(), ["gmail-agent"],
                "the stored peer is preselected, not left blank"
            );
            Opa5.assert.ok(
                multiComboBox.getItems().every((item) => item.getKey() !== "btp-agent"),
                "the agent being edited is not offered as its own peer"
            );
        }
    });

    Then.waitFor({
        id: "agentModelName",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            const select = element as Select;
            Opa5.assert.strictEqual(
                select.getSelectedKey(), "gpt-4o",
                "the stored model override is preselected"
            );
        }
    });

    Then.iStopTheApp();
});

opaTest("saving an untouched agent resends its peers and model override rather than wiping them", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    // Confirms the fields actually round-trip through the save payload: if
    // AgentDetail.controller.ts's load() ever stopped copying peers/model_name
    // into "/data" (the regression this task exists to prevent), the form
    // would still render fine from "/availableAgents" and "/availableModels"
    // but this save would silently blank both on the backend.
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const saved = backend.agents.find((a) => a.id === 100);
            Opa5.assert.deepEqual(
                saved?.peers, ["gmail-agent"],
                "the peer survived an unrelated save"
            );
            Opa5.assert.strictEqual(
                saved?.model_name, "gpt-4o",
                "the model override survived an unrelated save"
            );
        }
    });

    Then.iStopTheApp();
});

opaTest("a stored model override missing from the available list stays selected and is resent unchanged on save", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/101");

    Then.waitFor({
        id: "agentModelName",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            const select = element as Select;
            Opa5.assert.strictEqual(
                select.getSelectedKey(), "retired-model",
                "an override the model fetch didn't return stays selected instead of falling back to blank"
            );
        }
    });

    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const saved = backend.agents.find((a) => a.id === 101);
            Opa5.assert.strictEqual(
                saved?.model_name, "retired-model",
                "the unavailable override reached the backend unchanged, not blanked out"
            );
        }
    });

    Then.iStopTheApp();
});

opaTest("every OAuth2 server offers sign-in, including one that is already connected", function (Given: Common, When: Common, Then: Common) {
    // The button used to be hidden once a token existed, which left no way to
    // connect as yourself when the run-as identity was someone else, and no way
    // to re-connect a revoked token before it failed a scheduled run.
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "credentialsTable",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            const rows = (element as Table).getItems() as ColumnListItem[];
            const signInVisible = rows.map(
                (row) => (row.getCells()[3] as Button).getVisible()
            );
            Opa5.assert.deepEqual(
                signInVisible, [true, true, false],
                "both oauth2 servers offer sign-in; the destination server, which needs no user token, does not"
            );
        }
    });

    Then.iStopTheApp();
});

opaTest("the credential column reports validity, not just presence", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "credentialsTable",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            const rows = (element as Table).getItems() as ColumnListItem[];
            const states = rows.map((row) => (row.getCells()[1] as ObjectStatus).getState());
            Opa5.assert.deepEqual(
                states, ["Success", "Error", "None"],
                "a live token reads as success, an expired one as an error, and a server needing none stays neutral"
            );
            Opa5.assert.ok(
                (rows[0].getCells()[2] as Text).getText(false).length > 0,
                "the live token shows when it expires"
            );
            Opa5.assert.strictEqual(
                (rows[2].getCells()[2] as Text).getText(false), "—",
                "a server with no expiry shows an em dash rather than a bogus date"
            );
        }
    });

    Then.iStopTheApp();
});

opaTest("picking a built-in from the toolset dropdown fills in its url and auth mode", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents");

    When.waitFor({ id: "addAgentButton", viewName: "Agents", actions: new Press() });
    When.waitFor({ id: "addServerButton", viewName: "AgentDetail", actions: new Press() });
    When.waitFor({
        id: "serverKind",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            select.setSelectedKey("builtin:jira");
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });

    Then.waitFor({
        id: "serverAuthMode",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            const select = element as Select;
            Opa5.assert.strictEqual(select.getSelectedKey(), "destination", "Jira's only auth mode is selected");
            Opa5.assert.strictEqual(select.getItems().length, 1, "no other auth mode is offered");
            const server = select.getModel("server") as JSONModel;
            Opa5.assert.strictEqual(server.getProperty("/url"), "builtin:jira", "the url is the built-in's");
        }
    });
    Then.iStopTheApp();
});

opaTest("an invalid server url is refused inline and the dialog stays open", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents");

    When.waitFor({ id: "addAgentButton", viewName: "Agents", actions: new Press() });
    When.waitFor({ id: "addServerButton", viewName: "AgentDetail", actions: new Press() });
    When.waitFor({ id: "serverUrl", viewName: "AgentDetail", searchOpenDialogs: true, actions: new EnterText({ text: "http://insecure.example.com/mcp" }) });
    When.waitFor({ id: "serverConfirm", viewName: "AgentDetail", searchOpenDialogs: true, actions: new Press() });

    Then.waitFor({
        id: "serverUrl",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            const input = element as Input;
            Opa5.assert.strictEqual(input.getValueState(), "Error", "the url field is flagged");
        }
    });

    Then.iStopTheApp();
});

// --- destinations: user_context default ---
opaTest("a new remote destination server starts acting as the signed-in user and posts user_context true", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/101");

    When.waitFor({ id: "addServerButton", viewName: "AgentDetail", actions: new Press() });
    When.waitFor({ id: "serverUrl", viewName: "AgentDetail", searchOpenDialogs: true, actions: new EnterText({ text: "https://new.example.com/mcp" }) });
    When.waitFor({
        id: "serverAuthMode",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            select.setSelectedKey("destination");
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
    Then.waitFor({
        id: "oauthUserContext",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as CheckBox).getSelected(), true, "on by default for a new remote server");
        }
    });
    When.waitFor({ id: "oauthDestination", viewName: "AgentDetail", searchOpenDialogs: true, actions: new EnterText({ text: "NEWDEST" }) });
    When.waitFor({ id: "serverConfirm", viewName: "AgentDetail", searchOpenDialogs: true, actions: new Press() });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });
    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const saved = backend.agents.find((a) => a.id === 101);
            Opa5.assert.deepEqual(
                saved?.mcp_servers[2],
                { url: "https://new.example.com/mcp", auth_mode: "destination", oauth: { destination: "NEWDEST", user_context: true } },
                "posted user_context true"
            );
        }
    });
    Then.iStopTheApp();
});

opaTest("an existing remote destination server stored with user_context false stays false", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents");
    // reset() runs when the app starts, so change the stored server after it.
    When.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const stored = backend.agents.find((a) => a.id === 101)!.mcp_servers[1];
            (stored.oauth as Record<string, unknown>).user_context = false;
            HashChanger.getInstance().setHash("agents/101");
        }
    });

    When.waitFor({
        id: "serversTable",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return ((element as Table).getItems() as ColumnListItem[]).length === 2;
        },
        actions: function (element: UI5Element | null) {
            const row = (element as Table).getItems()[1] as ColumnListItem;
            ((row.getCells()[2] as HBox).getItems()[0] as Button).firePress();
        }
    });
    Then.waitFor({
        id: "oauthUserContext",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as CheckBox).getSelected(), false, "the stored false is kept");
        }
    });
    Then.iStopTheApp();
});

// --- where used ---
// gmail-agent (id 101) runs triage-inbox's main-line fan-out step and is the
// one peer btp-agent lists; btp-agent (id 100) runs the three branch steps
// and is nobody's peer -- see FakeBackend.reset().

opaTest("the where-used panel lists the workflows and peers that refer to the agent, and its workflow link navigates there", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/101");

    Then.waitFor({
        id: "whereUsedWorkflows",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            const items = (element as List).getItems() as CustomListItem[];
            Opa5.assert.strictEqual(items.length, 1, "the one workflow with a step running this agent is listed");
            const row = items[0].getContent()[0] as HBox;
            Opa5.assert.strictEqual((row.getItems()[0] as Link).getText(), "triage-inbox", "named by a link");
            Opa5.assert.strictEqual(
                (row.getItems()[2] as Text).getText(false), "Steps: main #1",
                "with the position of the step that runs it"
            );
        }
    });

    Then.waitFor({
        id: "whereUsedPeers",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            const items = (element as List).getItems() as CustomListItem[];
            Opa5.assert.strictEqual(items.length, 1, "the one agent listing this one as a peer is listed");
            const row = items[0].getContent()[0] as HBox;
            Opa5.assert.strictEqual((row.getItems()[0] as Link).getText(), "btp-agent", "named by a link");
        }
    });

    When.waitFor({
        id: "whereUsedWorkflows",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return (((element as List).getItems()[0] as CustomListItem).getContent()[0] as HBox).getItems()[0];
        },
        actions: new Press()
    });

    Then.waitFor({
        id: "workflowName",
        viewName: "WorkflowDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Input).getValue(), "triage-inbox", "the workflow detail page opened on that workflow");
        }
    });

    Then.iStopTheApp();
});

opaTest("the where-used panel lists per-branch step positions and hides an empty peer list", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "whereUsedWorkflows",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            const items = (element as List).getItems() as CustomListItem[];
            Opa5.assert.strictEqual(items.length, 1, "triage-inbox is listed once, not once per step");
            const row = items[0].getContent()[0] as HBox;
            Opa5.assert.strictEqual(
                (row.getItems()[2] as Text).getText(false), "Steps: billing #1, support #1, support #2",
                "every step that runs the agent is listed by branch and position"
            );
        }
    });

    Then.waitFor({
        id: "whereUsedPeers",
        viewName: "AgentDetail",
        visible: false,
        success: function (element: UI5Element) {
            Opa5.assert.notOk((element as List).getVisible(), "no agent lists btp-agent as a peer, so the peer list is not shown");
        }
    });

    Then.iStopTheApp();
});

// --- deep agents -------------------------------------------------------------
// FakeBackend.reset() gives btp-agent (id 100) deep = { enabled, scratchpad
// off, 3 sub-agents, depth 2, "Be brief." }; gmail-agent (id 101) has the
// defaults (disabled).

opaTest("the deep agent panel shows the stored config and resends it changed on save", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "agentDeepEnabled",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Switch).getState(), true, "the stored config is shown as enabled");
        }
    });
    Then.waitFor({
        id: "agentDeepMaxSubagents",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as StepInput).getValue(), 3, "the stored sub-agent cap is shown");
        }
    });

    // Raise the cap through the control, then save.
    When.waitFor({
        id: "agentDeepMaxSubagents",
        viewName: "AgentDetail",
        actions: function (element: UI5Element | null) {
            const input = element as StepInput;
            input.setValue(4);
            input.fireChange({ value: "4" });
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const saved = backend.agents.find((a) => a.id === 100);
            Opa5.assert.deepEqual(
                saved?.deep,
                {
                    enabled: true, planning: true, scratchpad: false, subagents: true,
                    max_subagents: 4, subagent_max_depth: 2, subagent_instructions: "Be brief."
                },
                "the whole deep config reached the backend, with only the cap changed"
            );
        }
    });

    Then.iStopTheApp();
});

opaTest("an agent without a deep config saves the defaults, not nothing", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/101");

    Then.waitFor({
        id: "agentDeepEnabled",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Switch).getState(), false, "the panel starts disabled");
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const saved = backend.agents.find((a) => a.id === 101);
            Opa5.assert.deepEqual(
                saved?.deep,
                {
                    enabled: false, planning: true, scratchpad: true, subagents: true,
                    max_subagents: 5, subagent_max_depth: 1, subagent_instructions: ""
                },
                "the defaults are sent explicitly, so the backend can tell 'off' from 'not sent'"
            );
        }
    });

    Then.iStopTheApp();
});

// --- run now / refresh / last runs ------------------------------------------
// FakeBackend.reset() seeds run-1 (success) and run-2 (running) for btp-agent
// (id 100, exposed as a job API) and run-3 for gmail-agent (id 101). POST
// agents/{id}/run records the call in backend.runNowCalls and prepends a
// running run, which the panel's delayed reload then picks up.

opaTest("an existing agent shows Run now, Refresh and its own last runs, and a run row opens the run", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "runAgentNowButton",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            const button = element as Button;
            Opa5.assert.ok(button.getVisible(), "Run now is in the header");
            Opa5.assert.ok(button.getEnabled(), "and enabled, since the agent is exposed as a job API");
        }
    });
    Then.waitFor({
        id: "refreshAgentButton",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.ok((element as Button).getVisible(), "Refresh is in the header");
        }
    });
    Then.waitFor({
        id: "agentRunsTable",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            const rows = (element as Table).getItems() as ColumnListItem[];
            Opa5.assert.strictEqual(rows.length, 2, "only this agent's runs are listed, not the other agent's");
            Opa5.assert.deepEqual(
                rows.map((row) => (row.getCells()[0] as ObjectStatus).getText()),
                ["success", "running"],
                "newest first, with the status of each"
            );
            Opa5.assert.strictEqual(
                (rows[0].getCells()[3] as Text).getText(false), "1m 30s",
                "a finished run shows its duration"
            );
        }
    });
    Then.waitFor({
        id: "agentRunsCount",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Title).getText(), "2 runs", "the panel header counts them");
        }
    });

    When.waitFor({
        id: "agentRunsTable",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) { return (element as Table).getItems()[0]; },
        actions: new Press()
    });
    Then.waitFor({
        check: function () { return HashChanger.getInstance().getHash() === "runs/run-1"; },
        success: function () {
            Opa5.assert.ok(true, "pressing a run row opens that run's detail");
        }
    });

    Then.iStopTheApp();
});

opaTest("Run now on the detail page posts to the run endpoint and the last-runs panel picks up the new run", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    When.waitFor({ id: "runAgentNowButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        check: function () { return backend.runNowCalls.indexOf("agents/100/run") !== -1; },
        success: function () {
            Opa5.assert.deepEqual(backend.runNowCalls, ["agents/100/run"], "exactly one run was requested, for this agent");
        }
    });
    Then.waitFor({
        id: "agentRunsTable",
        viewName: "AgentDetail",
        // The panel reloads itself about a second after the run started;
        // polled rather than asserted once.
        check: function (element: UI5Element) { return (element as Table).getItems().length === 3; },
        success: function (element: UI5Element) {
            const first = (element as Table).getItems()[0] as ColumnListItem;
            Opa5.assert.strictEqual(
                (first.getCells()[0] as ObjectStatus).getText(), "running",
                "the new run appears at the top as running without pressing Refresh"
            );
        }
    });

    Then.iStopTheApp();
});

opaTest("Refresh on a dirty agent form asks first, then reloads everything from the server", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    // Make the form dirty, then change the record behind it: a reload that
    // just restored the snapshot would not show the new description.
    When.waitFor({ id: "agentName", viewName: "AgentDetail", actions: new EnterText({ text: "renamed-locally" }) });
    When.waitFor({
        id: "agentDescription",
        viewName: "AgentDetail",
        success: function () {
            const agent = backend.agents.find((a) => a.id === 100);
            if (agent) {
                agent.description = "changed on the server";
            }
        }
    });
    When.waitFor({ id: "refreshAgentButton", viewName: "AgentDetail", actions: new Press() });

    // The confirm is a MessageBox in the static area.
    When.waitFor({
        controlType: "sap.m.Button",
        searchOpenDialogs: true,
        matchers: { properties: { text: "OK" } },
        actions: new Press(),
        errorMessage: "no discard confirmation was shown for the dirty form"
    });

    Then.waitFor({
        id: "agentName",
        viewName: "AgentDetail",
        check: function (element: UI5Element) { return (element as Input).getValue() === "btp-agent"; },
        success: function () {
            Opa5.assert.ok(true, "the local rename was discarded");
        }
    });
    Then.waitFor({
        id: "agentDescription",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual(
                (element as TextArea).getValue(), "changed on the server",
                "the form shows what the server has now, not the snapshot it was loaded with"
            );
        }
    });

    Then.iStopTheApp();
});

opaTest("a new agent has neither the header buttons nor the last-runs panel", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/new");

    Then.waitFor({
        id: "runAgentNowButton",
        viewName: "AgentDetail",
        visible: false,
        success: function (element: UI5Element) {
            Opa5.assert.notOk((element as Button).getVisible(), "nothing to run yet");
        }
    });
    Then.waitFor({
        id: "refreshAgentButton",
        viewName: "AgentDetail",
        visible: false,
        success: function (element: UI5Element) {
            Opa5.assert.notOk((element as Button).getVisible(), "nothing to reload yet");
        }
    });
    Then.waitFor({
        id: "agentRunsPanel",
        viewName: "AgentDetail",
        visible: false,
        success: function (element: UI5Element) {
            Opa5.assert.notOk((element as Panel).getVisible(), "no runs to list yet");
        }
    });

    Then.iStopTheApp();
});

// --- destinations: a remote MCP server ---
// gmail-agent's second server (FakeBackend.reset) is a remote MCP url behind a
// user-propagating destination. Opening it and pressing OK must not turn it
// into an app-level destination: that would swap every caller's identity for
// the destination's technical credential without a word.
opaTest("a remote server on a user-context destination keeps acting as the user across an edit", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/101");

    When.waitFor({
        id: "serversTable",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            const rows = (element as Table).getItems() as ColumnListItem[];
            return rows.length === 2;
        },
        actions: function (element: UI5Element | null) {
            const row = (element as Table).getItems()[1] as ColumnListItem;
            ((row.getCells()[2] as HBox).getItems()[0] as Button).firePress();
        }
    });

    Then.waitFor({
        id: "oauthUserContext",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            const box = element as CheckBox;
            Opa5.assert.ok(box.getVisible(), "the switch is shown for a remote url");
            Opa5.assert.strictEqual(box.getSelected(), true, "and loaded from the stored server");
            // Whatever the dialog shows is kept by cleanOAuth; the window is not.
            const lookback = Element.getElementById(
                box.getId().replace(/oauthUserContext$/, "oauthLookback")) as Input | undefined;
            Opa5.assert.ok(lookback, "the lookback field exists");
            Opa5.assert.notOk(lookback?.getVisible(), "but is hidden for a remote destination");
        }
    });
    When.waitFor({ id: "serverConfirm", viewName: "AgentDetail", searchOpenDialogs: true, actions: new Press() });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const saved = backend.agents.find((a) => a.id === 101);
            Opa5.assert.deepEqual(
                saved?.mcp_servers[1],
                {
                    url: "https://arc1.example.com/mcp", auth_mode: "destination",
                    oauth: { destination: "arc1-abap-readonly", user_context: true }
                },
                "posted exactly {destination, user_context}"
            );
        }
    });

    Then.iStopTheApp();
});

// --- sharepoint ---
// One pinned workbook: site, library, path and the views (typed as JSON).
// Generic placeholders only; a calendar view with a kind label carries `kinds`.
const SHAREPOINT_VIEWS = {
    team: { kind: "table", table: "TeamMembers", columns: ["Name", "Team", "ID"] },
    planning: {
        kind: "calendar", sheet: "{year}", date_row: 8, first_row: 10, first_date_column: "D",
        labels: { member: "A", team: "B", kind: "C" },
        kinds: ["Presence", "Guard"],
        codes: { H: "unavailable", T: "available" }
    }
};

/** Opens the server dialog of gmail-agent and picks the SharePoint toolset. */
function iAddASharePointServer(Given: Common, When: Common): void {
    Given.iStartTheApp("agents/101");
    When.waitFor({ id: "addServerButton", viewName: "AgentDetail", actions: new Press() });
    When.waitFor({
        id: "serverKind",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            const item = select.getItems().find((i) => i.getText() === "SharePoint workbook (Excel, read-only)");
            Opa5.assert.ok(item, "the toolset is offered under its name");
            select.setSelectedKey("builtin:sharepoint");
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
}

function iTypeInTheServerDialog(When: Common, id: string, text: string): void {
    When.waitFor({ id, viewName: "AgentDetail", searchOpenDialogs: true, actions: new EnterText({ text }) });
}

/** Sibling control of the server dialog, visible or not (OPA only finds visible ones). */
function dialogControl<T extends UI5Element>(anchor: UI5Element, anchorId: string, id: string): T | undefined {
    return Element.getElementById(anchor.getId().replace(new RegExp(`${anchorId}$`), id)) as T | undefined;
}

opaTest("a SharePoint server stores the pins and the views", function (Given: Common, When: Common, Then: Common) {
    iAddASharePointServer(Given, When);

    Then.waitFor({
        id: "serverAuthMode",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            const select = element as Select;
            Opa5.assert.strictEqual(select.getSelectedKey(), "destination", "BTP destination is selected");
            Opa5.assert.deepEqual(
                select.getItems().map((i) => i.getKey()), ["app_only", "destination"],
                "the two modes the built-in runs on are offered");
        }
    });
    iTypeInTheServerDialog(When, "oauthDestination", "GRAPH");
    iTypeInTheServerDialog(When, "oauthSharePointSite", "example.sharepoint.com:/sites/planning");
    iTypeInTheServerDialog(When, "oauthSharePointLibrary", "Documents");
    iTypeInTheServerDialog(When, "oauthSharePointPath", "Planning/Planning.xlsx");
    iTypeInTheServerDialog(When, "oauthSharePointViews", JSON.stringify(SHAREPOINT_VIEWS));
    When.waitFor({ id: "serverConfirm", viewName: "AgentDetail", searchOpenDialogs: true, actions: new Press() });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const saved = backend.agents.find((a) => a.id === 101);
            Opa5.assert.deepEqual(
                saved?.mcp_servers[2],
                {
                    url: "builtin:sharepoint", auth_mode: "destination",
                    oauth: {
                        destination: "GRAPH",
                        site: "example.sharepoint.com:/sites/planning",
                        library: "Documents",
                        path: "Planning/Planning.xlsx",
                        views: SHAREPOINT_VIEWS
                    }
                },
                "posted exactly {destination, site, library, path, views}"
            );
        }
    });
    Then.iStopTheApp();
});

// --- git ---
opaTest("a Git server stores exactly the cleaned block and is read back into the dialog", function (Given: Common, When: Common, Then: Common) {
    const expected = {
        destination: "GITLAB_API", provider: "gitlab" as const, repositories: ["grp/web", "grp/sub/api"],
        branch_prefix: "bot/", allow_push: true
    };
    Given.iStartTheApp("agents/101");
    When.waitFor({ id: "addServerButton", viewName: "AgentDetail", actions: new Press() });
    When.waitFor({
        id: "serverKind",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            const item = select.getItems().find((i) => i.getText() === "Git repositories (GitHub, Bitbucket, GitLab)");
            Opa5.assert.ok(item, "the toolset is offered under its name");
            select.setSelectedKey("builtin:git");
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
    Then.waitFor({
        id: "serverAuthMode",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            const select = element as Select;
            Opa5.assert.deepEqual(select.getItems().map((i) => i.getKey()), ["destination"], "destination mode only");
            Opa5.assert.strictEqual(
                dialogControl<Select>(element, "serverAuthMode", "oauthGitProvider")?.getSelectedKey(), "github",
                "a new entry starts on GitHub");
            Opa5.assert.notOk(dialogControl<Input>(element, "serverAuthMode", "oauthLookback")?.getVisible(),
                "no look-back window");
            Opa5.assert.notOk(dialogControl<CheckBox>(element, "serverAuthMode", "oauthUserContext")?.getVisible(),
                "no signed-in-user switch");
        }
    });
    When.waitFor({
        id: "oauthGitProvider",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            select.setSelectedKey("gitlab");
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
    iTypeInTheServerDialog(When, "oauthDestination", "GITLAB_API");
    iTypeInTheServerDialog(When, "oauthGitRepositories", " grp/web, ,grp/sub/api ");
    iTypeInTheServerDialog(When, "oauthGitBranchPrefix", "bot/");
    When.waitFor({ id: "oauthGitAllowPush", viewName: "AgentDetail", searchOpenDialogs: true, actions: new Press() });
    When.waitFor({ id: "serverConfirm", viewName: "AgentDetail", searchOpenDialogs: true, actions: new Press() });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const sent = ((backend.bodies["PUT agents/101"] ?? {}).mcp_servers ?? []) as McpServer[];
            Opa5.assert.deepEqual(sent[2], { url: "builtin:git", auth_mode: "destination", oauth: expected },
                "posted exactly the cleaned block: no default base branch, no switch that is off");
            HashChanger.getInstance().setHash("agents/101");
        }
    });

    When.waitFor({
        id: "serversTable",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return ((element as Table).getItems() as ColumnListItem[]).length === 3;
        },
        actions: function (element: UI5Element | null) {
            const row = (element as Table).getItems()[2] as ColumnListItem;
            ((row.getCells()[2] as HBox).getItems()[0] as Button).firePress();
        }
    });
    Then.waitFor({
        id: "oauthGitRepositories",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            const control = function <T extends UI5Element>(id: string): T | undefined {
                return dialogControl<T>(element, "oauthGitRepositories", id);
            };
            Opa5.assert.strictEqual((element as Input).getValue(), "grp/web, grp/sub/api", "the repositories are read back");
            Opa5.assert.strictEqual(control<Select>("oauthGitProvider")?.getSelectedKey(), "gitlab", "the provider");
            Opa5.assert.strictEqual(control<Input>("oauthDestination")?.getValue(), "GITLAB_API", "the destination");
            Opa5.assert.strictEqual(control<Input>("oauthGitBaseBranch")?.getValue(), "", "no base branch: the default");
            Opa5.assert.strictEqual(control<Input>("oauthGitBranchPrefix")?.getValue(), "bot/", "the prefix");
            Opa5.assert.strictEqual(control<CheckBox>("oauthGitAllowPush")?.getSelected(), true, "pushing is on");
            Opa5.assert.strictEqual(control<CheckBox>("oauthGitAllowPullRequest")?.getSelected(), false,
                "pull requests are off");
        }
    });
    Then.iStopTheApp();
});

opaTest("invalid JSON in the SharePoint views field is refused inline and the dialog stays open", function (Given: Common, When: Common, Then: Common) {
    iAddASharePointServer(Given, When);

    iTypeInTheServerDialog(When, "oauthDestination", "GRAPH");
    iTypeInTheServerDialog(When, "oauthSharePointSite", "example.sharepoint.com:/sites/planning");
    iTypeInTheServerDialog(When, "oauthSharePointLibrary", "Documents");
    iTypeInTheServerDialog(When, "oauthSharePointPath", "Planning/Planning.xlsx");
    // No message may echo what the admin typed: the text carries a marker.
    iTypeInTheServerDialog(When, "oauthSharePointViews", "{ team: SECRETVALUE }");
    When.waitFor({ id: "serverConfirm", viewName: "AgentDetail", searchOpenDialogs: true, actions: new Press() });

    Then.waitFor({
        id: "oauthSharePointViews",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            const area = element as TextArea;
            Opa5.assert.strictEqual(area.getValueState(), "Error", "the views field is flagged");
            Opa5.assert.strictEqual(area.getValueStateText(), "Views is not valid JSON.", "and says why, in a fixed text");
            Opa5.assert.strictEqual(area.getValueStateText().indexOf("SECRETVALUE"), -1, "the typed text is not echoed");
            const errors = JSON.stringify((area.getModel("server") as JSONModel).getProperty("/errors"));
            Opa5.assert.strictEqual(errors.indexOf("SECRETVALUE"), -1, "nor held in the dialog's errors");
            const agent = area.getModel("agent") as JSONModel;
            Opa5.assert.strictEqual(
                (agent.getProperty("/data/mcp_servers") as unknown[]).length, 2, "no server was added");
        }
    });
    Then.iStopTheApp();
});

opaTest("the SharePoint server dialog shows its four fields and no mail or signed-in-user control, in both auth modes", function (Given: Common, When: Common, Then: Common) {
    iAddASharePointServer(Given, When);

    const HIDDEN = ["oauthMailbox", "oauthLookback", "oauthAllowSend", "oauthUserContext", "oauthTeam", "oauthMailTheme"];
    const SHOWN = ["oauthSharePointSite", "oauthSharePointLibrary", "oauthSharePointPath", "oauthSharePointViews"];
    const check = function (mode: string, alsoShown: string[], alsoHidden: string[]): void {
        Then.waitFor({
            id: "serverAuthMode",
            viewName: "AgentDetail",
            searchOpenDialogs: true,
            matchers: function (element: UI5Element) {
                return (element as Select).getSelectedKey() === mode;
            },
            success: function (element: UI5Element) {
                SHOWN.concat(alsoShown).forEach((id) => {
                    Opa5.assert.ok(
                        dialogControl<Input>(element, "serverAuthMode", id)?.getVisible(), `${mode}: ${id} is shown`);
                });
                HIDDEN.concat(alsoHidden).forEach((id) => {
                    const control = dialogControl<Input>(element, "serverAuthMode", id);
                    Opa5.assert.ok(control, `${id} exists`);
                    Opa5.assert.notOk(control?.getVisible(), `${mode}: ${id} is hidden`);
                });
            }
        });
    };

    check("destination", ["oauthDestination"], ["oauthClientId", "oauthClientSecret"]);
    When.waitFor({
        id: "serverAuthMode",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            select.setSelectedKey("app_only");
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
    check("app_only", ["oauthClientId", "oauthClientSecret", "oauthScope"], ["oauthDestination"]);
    Then.iStopTheApp();
});

// --- sharepoint: fix round 1 --- the edit round trip of a stored app-only entry
opaTest("editing a stored app-only SharePoint server shows pins and views unchanged, keeps the blank secret and refuses a cleared pin", function (Given: Common, When: Common, Then: Common) {
    const stored = {
        client_id: "client-1", has_client_secret: true,
        token_url: "https://login.example.com/tenant/oauth2/v2.0/token",
        scope: "https://graph.microsoft.com/.default",
        site: "example.sharepoint.com:/sites/planning", library: "Documents",
        path: "Planning/Planning.xlsx", views: SHAREPOINT_VIEWS
    };
    Given.iStartTheApp("agents");
    // reset() runs when the app starts, so add the stored server after it.
    When.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const agent = backend.agents.find((a) => a.id === 101)!;
            agent.mcp_servers = agent.mcp_servers.concat([{
                url: "builtin:sharepoint", auth_mode: "app_only",
                oauth: JSON.parse(JSON.stringify(stored)) as typeof stored
            }] as unknown as typeof agent.mcp_servers);
            HashChanger.getInstance().setHash("agents/101");
        }
    });
    When.waitFor({
        id: "serversTable",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return ((element as Table).getItems() as ColumnListItem[]).length === 3;
        },
        actions: function (element: UI5Element | null) {
            const row = (element as Table).getItems()[2] as ColumnListItem;
            ((row.getCells()[2] as HBox).getItems()[0] as Button).firePress();
        }
    });

    Then.waitFor({
        id: "oauthSharePointViews",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            const value = function (id: string): string | undefined {
                return dialogControl<Input>(element, "oauthSharePointViews", id)?.getValue();
            };
            Opa5.assert.strictEqual(value("oauthSharePointSite"), stored.site, "the site is shown as stored");
            Opa5.assert.strictEqual(value("oauthSharePointLibrary"), stored.library, "the library is shown as stored");
            Opa5.assert.strictEqual(value("oauthSharePointPath"), stored.path, "the path is shown as stored");
            Opa5.assert.strictEqual(
                (element as TextArea).getValue(), JSON.stringify(SHAREPOINT_VIEWS, null, 2), "the views are shown as stored");
            Opa5.assert.deepEqual(
                JSON.parse((element as TextArea).getValue()), SHAREPOINT_VIEWS, "and read back to the stored object");
            const secret = dialogControl<Input>(element, "oauthSharePointViews", "oauthClientSecret");
            Opa5.assert.strictEqual(secret?.getValue(), "", "the secret field is blank");
            Opa5.assert.ok(secret?.getPlaceholder(), "and says a secret is stored");
            Opa5.assert.strictEqual(
                dialogControl<Select>(element, "oauthSharePointViews", "serverAuthMode")?.getSelectedKey(),
                "app_only", "the stored mode is selected");
        }
    });

    // A cleared pin is refused and the dialog stays open.
    When.waitFor({
        id: "oauthSharePointPath",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        actions: function (element: UI5Element | null) {
            (element as Input).setValue("");
        }
    });
    When.waitFor({ id: "serverConfirm", viewName: "AgentDetail", searchOpenDialogs: true, actions: new Press() });
    Then.waitFor({
        controlType: "sap.m.Text",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) {
            return element.getProperty("text") === "Path must be the path of an .xlsx file below the library root.";
        },
        success: function () {
            Opa5.assert.ok(true, "the cleared path is refused by the model's rule");
        }
    });
    When.waitFor({
        controlType: "sap.m.Button",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) {
            return (element as Button).getText() === "Close";
        },
        actions: new Press()
    });
    Then.waitFor({
        id: "oauthSharePointPath",
        viewName: "AgentDetail",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            const agent = element.getModel("agent") as JSONModel;
            const servers = agent.getProperty("/data/mcp_servers") as { oauth?: { path?: string } }[];
            Opa5.assert.strictEqual(servers.length, 3, "the dialog is still open and no server was added");
        }
    });

    // A changed pin and an untouched secret: saved without client_secret.
    iTypeInTheServerDialog(When, "oauthSharePointPath", "Planning/Other.xlsx");
    When.waitFor({ id: "serverConfirm", viewName: "AgentDetail", searchOpenDialogs: true, actions: new Press() });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });
    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const saved = backend.agents.find((a) => a.id === 101)?.mcp_servers[2];
            const oauth = (saved?.oauth ?? {}) as Record<string, unknown>;
            Opa5.assert.strictEqual(saved?.url, "builtin:sharepoint");
            Opa5.assert.strictEqual(saved?.auth_mode, "app_only");
            Opa5.assert.notOk("client_secret" in oauth, "no client_secret is posted: the stored one is kept");
            const rest = Object.assign({}, oauth);
            delete rest.has_client_secret;
            Opa5.assert.deepEqual(rest, {
                client_id: stored.client_id, token_url: stored.token_url, scope: stored.scope,
                site: stored.site, library: stored.library, path: "Planning/Other.xlsx",
                views: SHAREPOINT_VIEWS
            }, "everything else is posted as stored, with the changed path");
        }
    });
    Then.iStopTheApp();
});

opaTest("a credential that scheduled runs depend on and that has expired is named in a strip above the list", function (Given: Common, When: Common, Then: Common) {
    Given.waitFor({
        success: function () {
            backend.reset();
            backend.credentialProblems = [{
                agent: "btp-agent", server_key: "https://mcp.example.test/mcp", principal: "uuid-1234",
                token_state: "expired", expires_at: "2026-08-20T08:00:00+00:00"
            }];
            backend.install();
        }
    });
    Given.iStartMyUIComponent({ componentConfig: { name: "com.agent.admin", async: true }, hash: "agents" });
    Then.waitFor({
        id: "credentialAlert",
        viewName: "Agents",
        matchers: function (element: UI5Element) {
            return (element as MessageStrip).getVisible();
        },
        success: function (strip: UI5Element) {
            const text = (strip as MessageStrip).getText();
            Opa5.assert.ok(text.indexOf("\"btp-agent\"") !== -1, "the strip names the agent");
            Opa5.assert.ok(text.indexOf("has expired") !== -1, "and says the credential has expired");
            Opa5.assert.ok(backend.requests.indexOf("GET credential-health") !== -1, "read from credential-health");
        },
        errorMessage: "The credential strip did not show the expired credential"
    });
    Then.iStopTheApp();
});

// --- invoke API --------------------------------------------------------------
// FakeBackend.reset() exposes btp-agent (id 100, slug "btp-agent") to the
// invoke API with a result schema and limits { media_types: [pdf],
// max_file_bytes: 2 MB }; gmail-agent (id 101) has no slug and no settings.

opaTest("the invoke panel shows the stored settings and an untouched save sends them back", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "agentExposeInvoke",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            const toggle = element as Switch;
            Opa5.assert.strictEqual(toggle.getState(), true, "the switch is on");
            Opa5.assert.strictEqual(toggle.getEnabled(), true, "and enabled: the agent has a slug");
        }
    });
    Then.waitFor({
        id: "agentResultSchema",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.deepEqual(
                JSON.parse((element as TextArea).getValue()),
                { type: "object", properties: { total: { type: "number" } }, required: ["total"] },
                "the stored schema is shown as JSON");
        }
    });
    Then.waitFor({
        id: "agentInvokeMediaTypes",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.deepEqual((element as MultiComboBox).getSelectedKeys(), ["application/pdf"], "the stored type is selected");
        }
    });
    Then.waitFor({
        id: "agentInvokeMaxFileMb",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Input).getValue(), "2", "the size is shown in MB");
        }
    });

    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const body = backend.bodies["PUT agents/100"] ?? {};
            Opa5.assert.strictEqual(body.expose_invoke, true, "expose_invoke is sent");
            Opa5.assert.deepEqual(
                body.result_schema,
                { type: "object", properties: { total: { type: "number" } }, required: ["total"] },
                "the schema is sent parsed, as an object");
            Opa5.assert.deepEqual(
                body.invoke_limits, { media_types: ["application/pdf"], max_file_bytes: 2 * 1024 * 1024 },
                "the limits are sent as an object, the size in bytes");
        }
    });

    Then.iStopTheApp();
});

opaTest("the agent list tags the agent that is exposed to the invoke API", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents");

    Then.waitFor({
        controlType: "sap.m.ObjectStatus",
        viewName: "Agents",
        matchers: function (element: UI5Element) {
            return (element as ObjectStatus).getText() === "Invoke API";
        },
        visible: false,
        success: function (tags: UI5Element[]) {
            const shown = tags.filter((tag) => (tag as ObjectStatus).getVisible())
                .map((tag) => ((tag.getBindingContext("agents")?.getObject() ?? {}) as { name?: string }).name);
            Opa5.assert.deepEqual(shown, ["btp-agent"], "only btp-agent carries the tag");
        }
    });

    Then.iStopTheApp();
});

opaTest("without an API slug the invoke switch is disabled and says why; a typed slug enables it", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/101");

    Then.waitFor({
        id: "agentExposeInvoke",
        viewName: "AgentDetail",
        // autoWait matches enabled controls only unless told otherwise.
        enabled: false,
        success: function (element: UI5Element) {
            const toggle = element as Switch;
            Opa5.assert.strictEqual(toggle.getEnabled(), false, "the switch is disabled");
            Opa5.assert.strictEqual(toggle.getTooltip_AsString(),
                "Enter an API slug under Job settings first: the invoke API calls the agent by that slug.",
                "its tooltip says why");
        }
    });
    Then.waitFor({
        id: "agentExposeInvokeNoSlug",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.ok((element as Text).getVisible(), "the reason is also shown as text");
        }
    });

    When.waitFor({ id: "agentApiSlug", viewName: "AgentDetail", actions: new EnterText({ text: "gmail-agent" }) });

    Then.waitFor({
        id: "agentExposeInvoke",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return (element as Switch).getEnabled();
        },
        success: function () {
            Opa5.assert.ok(true, "the switch is enabled once the agent has a slug");
        },
        errorMessage: "The invoke switch stayed disabled after a slug was typed"
    });

    Then.iStopTheApp();
});

opaTest("a schema with blank limits sends the parsed schema and invoke_limits null", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/101");

    When.waitFor({
        id: "agentResultSchema",
        viewName: "AgentDetail",
        actions: new EnterText({ text: "{\"type\": \"object\", \"required\": [\"a\"]}" })
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const body = backend.bodies["PUT agents/101"] ?? {};
            Opa5.assert.strictEqual(body.expose_invoke, false, "expose_invoke is sent as a real boolean");
            Opa5.assert.deepEqual(body.result_schema, { type: "object", required: ["a"] }, "the schema is parsed");
            Opa5.assert.strictEqual(body.invoke_limits, null, "blank limits are null: the server's defaults");
        }
    });

    Then.iStopTheApp();
});

opaTest("invalid JSON in the result schema is refused on the client, in a fixed text, and nothing is sent", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    // The text carries a marker: no message may echo what was typed.
    When.waitFor({
        id: "agentResultSchema",
        viewName: "AgentDetail",
        actions: new EnterText({ text: "{ total: SECRETVALUE }" })
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    // The box comes first: while it is open the field behind it is not
    // interactable for OPA.
    Then.waitFor({
        controlType: "sap.m.Dialog",
        searchOpenDialogs: true,
        success: function (dialogs: UI5Element[]) {
            const text = (dialogs[0].getDomRef()?.textContent ?? "");
            Opa5.assert.ok(text.indexOf("Result schema is not valid JSON.") !== -1, "the box says why");
            Opa5.assert.strictEqual(text.indexOf("SECRETVALUE"), -1, "and does not echo the text");
        },
        errorMessage: "No message box for the invalid schema"
    });
    When.waitFor({
        controlType: "sap.m.Button",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) {
            return (element as Button).getText() === "Close";
        },
        actions: new Press()
    });

    Then.waitFor({
        id: "agentResultSchema",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return (element as TextArea).getValueState() === "Error";
        },
        success: function (element: UI5Element) {
            const area = element as TextArea;
            Opa5.assert.strictEqual(area.getValueStateText(), "Result schema is not valid JSON.", "a fixed text");
            Opa5.assert.strictEqual(area.getValueStateText().indexOf("SECRETVALUE"), -1, "the typed text is not echoed");
            Opa5.assert.strictEqual(backend.countRequests("PUT agents/100"), 0, "nothing was sent");
        },
        errorMessage: "The invalid schema was not flagged"
    });

    Then.iStopTheApp();
});

opaTest("the server's refusal of the result schema lands on the schema field", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "agentResultSchema",
        viewName: "AgentDetail",
        success: function () {
            // A 422 of the payload gate: it names the field and the rule.
            backend.failNext = {
                path: "agents/100", method: "PUT", status: 422,
                body: { detail: [{ loc: ["body", "result_schema"], msg: "result_schema: $ref is not supported", type: "value_error" }] }
            };
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        controlType: "sap.m.Dialog",
        searchOpenDialogs: true,
        success: function (dialogs: UI5Element[]) {
            const text = (dialogs[0].getDomRef()?.textContent ?? "");
            Opa5.assert.ok(text.indexOf("$ref is not supported") !== -1, "the server's rule is shown in a box");
        },
        errorMessage: "No message box for the refused schema"
    });
    When.waitFor({
        controlType: "sap.m.Button",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) {
            return (element as Button).getText() === "Close";
        },
        actions: new Press()
    });
    Then.waitFor({
        id: "agentResultSchema",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return (element as TextArea).getValueState() === "Error";
        },
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as TextArea).getValueStateText(),
                "result_schema: $ref is not supported", "and on the field");
        },
        errorMessage: "The refused schema was not flagged on its field"
    });

    Then.iStopTheApp();
});

opaTest("the server's refusal of the invoke limits lands on the limit its message names", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "agentInvokeMaxFiles",
        viewName: "AgentDetail",
        success: function () {
            // The real shape: the validator checks the whole field, so the loc
            // is the field alone and the key is in the fixed message prefix.
            backend.failNext = {
                path: "agents/100", method: "PUT", status: 422,
                body: { detail: [{
                    loc: ["body", "invoke_limits"],
                    msg: "Value error, invoke_limits.max_files: must be an integer from 1 to 10",
                    type: "value_error"
                }] }
            };
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        controlType: "sap.m.Dialog",
        searchOpenDialogs: true,
        success: function (dialogs: UI5Element[]) {
            const text = (dialogs[0].getDomRef()?.textContent ?? "");
            Opa5.assert.ok(text.indexOf("must be an integer from 1 to 10") !== -1, "the server's rule is shown in a box");
        },
        errorMessage: "No message box for the refused limits"
    });
    When.waitFor({
        controlType: "sap.m.Button",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) {
            return (element as Button).getText() === "Close";
        },
        actions: new Press()
    });
    Then.waitFor({
        id: "agentInvokeMaxFiles",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return (element as Input).getValueState() === "Error";
        },
        success: function (element: UI5Element) {
            Opa5.assert.ok((element as Input).getValueStateText().indexOf("invoke_limits.max_files") !== -1,
                "the max-files field carries the message");
        },
        errorMessage: "The refused limit was not flagged on the max-files field"
    });
    Then.waitFor({
        id: "agentInvokeMaxPdfPages",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Input).getValueState(), "None", "the other limits are not marked");
        }
    });

    Then.iStopTheApp();
});

// --- tier ---------------------------------------------------------------------
// FakeBackend.reset() makes gmail-agent (id 101) advanced; btp-agent (id 100)
// keeps the default basic.

opaTest("an advanced agent shows Advanced in the tier select and an untouched save sends it back", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/101");

    Then.waitFor({
        id: "agentTier",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Select).getSelectedKey(), "advanced", "the stored tier is selected");
        }
    });
    Then.waitFor({
        id: "agentTierHint",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Text).getText(false),
                "Advanced agents are reachable only by users with the developer role (advanced access in the web chat)",
                "the hint explains who reaches an advanced agent");
        }
    });

    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/101"] ?? {}).tier, "advanced", "tier is sent as stored");
        }
    });

    Then.iStopTheApp();
});

opaTest("choosing Advanced for a basic agent sends tier advanced", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "agentTier",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Select).getSelectedKey(), "basic", "a basic agent shows Basic");
        }
    });
    When.waitFor({ id: "agentTier", viewName: "AgentDetail", actions: new Press() });
    When.waitFor({
        controlType: "sap.ui.core.Item",
        matchers: function (element: UI5Element) {
            return (element as Item).getKey() === "advanced";
        },
        searchOpenDialogs: true,
        actions: new Press()
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).tier, "advanced", "the chosen tier is sent");
        }
    });

    Then.iStopTheApp();
});

opaTest("the agent list tags the advanced agent", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents");

    Then.waitFor({
        controlType: "sap.m.ObjectStatus",
        viewName: "Agents",
        matchers: function (element: UI5Element) {
            return (element as ObjectStatus).getText() === "Advanced";
        },
        visible: false,
        success: function (tags: UI5Element[]) {
            const shown = tags.filter((tag) => (tag as ObjectStatus).getVisible())
                .map((tag) => ((tag.getBindingContext("agents")?.getObject() ?? {}) as { name?: string }).name);
            Opa5.assert.deepEqual(shown, ["gmail-agent"], "only gmail-agent carries the tag");
        }
    });

    Then.iStopTheApp();
});

// --- share_tools ----------------------------------------------------------------
// "Tools usable by personal agents" (addendum g of the web chat design).

opaTest("switching on Tools usable by personal agents is saved, read back and tagged in the list", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "agentShareToolsHint",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Text).getText(false),
                "A personal agent in the web chat may attach this agent's MCP servers and built-ins; not for an agent that approves pull requests",
                "the hint explains what sharing means");
        }
    });
    When.waitFor({
        id: "agentShareTools",
        viewName: "AgentDetail",
        actions: function (element: UI5Element | null) {
            const toggle = element as Switch;
            Opa5.assert.strictEqual(toggle.getState(), false, "an agent loaded without share_tools shows it off");
            toggle.setState(true);
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        controlType: "sap.m.ObjectStatus",
        viewName: "Agents",
        matchers: function (element: UI5Element) {
            return (element as ObjectStatus).getText() === "Shared tools";
        },
        visible: false,
        success: function (tags: UI5Element[]) {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).share_tools, true, "share_tools is sent");
            const shown = tags.filter((tag) => (tag as ObjectStatus).getVisible())
                .map((tag) => ((tag.getBindingContext("agents")?.getObject() ?? {}) as { name?: string }).name);
            Opa5.assert.deepEqual(shown, ["btp-agent"], "only btp-agent carries the tag");
            HashChanger.getInstance().setHash("agents/100");
        }
    });

    Then.waitFor({
        id: "agentShareTools",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return (element as Switch).getState() === true;
        },
        success: function () {
            Opa5.assert.ok(true, "the stored value is read back on the detail page");
        },
        errorMessage: "share_tools was not read back"
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });
    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).share_tools, true,
                "an untouched save sends it back");
        }
    });

    Then.iStopTheApp();
});

opaTest("the server's refusal of share_tools for an approving agent is shown under the switch", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents");
    // reset() runs when the app starts, so give the stored agent an approving
    // Bitbucket entry after it, then open it.
    When.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const agent = backend.agents.find((a) => a.id === 100)!;
            agent.mcp_servers = agent.mcp_servers.concat([{
                url: "builtin:bitbucket", auth_mode: "destination",
                oauth: { destination: "bitbucket", workspace: "acme", allow_comment: true, allow_approve: true }
            }]);
            agent.expose_chat = false;
            HashChanger.getInstance().setHash("agents/100");
        }
    });
    When.waitFor({
        id: "agentShareTools",
        viewName: "AgentDetail",
        actions: function (element: UI5Element | null) {
            (element as Switch).setState(true);
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentShareToolsError",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return (element as MessageStrip).getVisible();
        },
        success: function (element: UI5Element) {
            Opa5.assert.ok((element as MessageStrip).getText().indexOf("approves pull requests") !== -1,
                "the server's rule is shown at the field");
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).share_tools, true, "share_tools was sent");
            Opa5.assert.ok(backend.agents.find((a) => a.id === 100)!.share_tools !== true, "nothing was stored");
        },
        errorMessage: "The refusal of share_tools was not shown"
    });

    Then.iStopTheApp();
});

// --- channel_safe ---------------------------------------------------------------
// "Safe for channels" (team channels): answers in a channel without asking the
// person who mentioned the agent first. Always sent as a boolean.

opaTest("switching on Safe for channels is saved, read back and tagged in the list", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "agentChannelSafeHint",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Text).getText(false),
                "Answers in team channels without asking the person who mentioned it first. Turn on only for agents whose answers every channel member may see. It also applies to agents this agent delegates to.",
                "the hint explains what the switch skips");
        }
    });
    When.waitFor({
        id: "agentChannelSafe",
        viewName: "AgentDetail",
        actions: function (element: UI5Element | null) {
            const toggle = element as Switch;
            Opa5.assert.strictEqual(toggle.getState(), false, "an agent stored off shows it off");
            toggle.setState(true);
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        controlType: "sap.m.ObjectStatus",
        viewName: "Agents",
        matchers: function (element: UI5Element) {
            return (element as ObjectStatus).getText() === "Safe for channels";
        },
        visible: false,
        success: function (tags: UI5Element[]) {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).channel_safe, true, "channel_safe is sent");
            const shown = tags.filter((tag) => (tag as ObjectStatus).getVisible())
                .map((tag) => ((tag.getBindingContext("agents")?.getObject() ?? {}) as { name?: string }).name);
            Opa5.assert.deepEqual(shown, ["btp-agent"], "only btp-agent carries the tag");
            HashChanger.getInstance().setHash("agents/100");
        }
    });

    Then.waitFor({
        id: "agentChannelSafe",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return (element as Switch).getState() === true;
        },
        success: function () {
            Opa5.assert.ok(true, "the stored value is read back on the detail page");
        },
        errorMessage: "channel_safe was not read back"
    });
    When.waitFor({
        id: "agentChannelSafe",
        viewName: "AgentDetail",
        actions: function (element: UI5Element | null) {
            (element as Switch).setState(false);
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });
    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).channel_safe, false,
                "switching it off sends an explicit false, not an absent key");
        }
    });

    Then.iStopTheApp();
});

opaTest("an agent loaded without channel_safe shows it off and sends false", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents");
    // reset() runs when the app starts: drop the key after it (an older server).
    When.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            delete (backend.agents.find((a) => a.id === 100) as { channel_safe?: boolean }).channel_safe;
            HashChanger.getInstance().setHash("agents/100");
        }
    });
    Then.waitFor({
        id: "agentChannelSafe",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Switch).getState(), false, "shown off");
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });
    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).channel_safe, false,
                "an untouched save sends false");
        }
    });

    Then.iStopTheApp();
});

// --- chat_memory ----------------------------------------------------------------
// "Memory in the web chat": on by default, always sent as a boolean, tag in the
// list only when it is off.

opaTest("switching off Memory in the web chat is saved, read back and tagged in the list", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    Then.waitFor({
        id: "agentChatMemoryHint",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Text).getText(false),
                "Lets this agent remember notes per user between web chat conversations. Each user sees and deletes their own notes.",
                "the hint explains what the switch does");
        }
    });
    When.waitFor({
        id: "agentChatMemory",
        viewName: "AgentDetail",
        actions: function (element: UI5Element | null) {
            const toggle = element as Switch;
            Opa5.assert.strictEqual(toggle.getState(), true, "an agent stored on shows it on");
            toggle.setState(false);
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        controlType: "sap.m.ObjectStatus",
        viewName: "Agents",
        matchers: function (element: UI5Element) {
            return (element as ObjectStatus).getText() === "No memory";
        },
        visible: false,
        success: function (tags: UI5Element[]) {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).chat_memory, false, "chat_memory is sent");
            const shown = tags.filter((tag) => (tag as ObjectStatus).getVisible())
                .map((tag) => ((tag.getBindingContext("agents")?.getObject() ?? {}) as { name?: string }).name);
            Opa5.assert.deepEqual(shown, ["btp-agent"], "only btp-agent carries the tag");
            HashChanger.getInstance().setHash("agents/100");
        }
    });

    Then.waitFor({
        id: "agentChatMemory",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return (element as Switch).getState() === false;
        },
        success: function () {
            Opa5.assert.ok(true, "the stored value is read back on the detail page");
        },
        errorMessage: "chat_memory was not read back"
    });
    When.waitFor({
        id: "agentChatMemory",
        viewName: "AgentDetail",
        actions: function (element: UI5Element | null) {
            (element as Switch).setState(true);
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });
    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).chat_memory, true,
                "switching it on again sends an explicit true");
        }
    });

    Then.iStopTheApp();
});

opaTest("an agent loaded without chat_memory shows it on and sends true", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents");
    // reset() runs when the app starts: drop the key after it (an older server).
    When.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            delete (backend.agents.find((a) => a.id === 100) as { chat_memory?: boolean }).chat_memory;
            HashChanger.getInstance().setHash("agents/100");
        }
    });
    Then.waitFor({
        id: "agentChatMemory",
        viewName: "AgentDetail",
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Switch).getState(), true, "shown on");
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });
    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).chat_memory, true,
                "an untouched save sends true");
        }
    });

    Then.iStopTheApp();
});

// --- Available to Joule ------------------------------------------------------------
// The switch follows the invoke switch: it needs an API slug (enabled while on),
// is always sent as a boolean, and the server's refusal shows under it.

opaTest("without an API slug the Joule switch is disabled and says why; a typed slug enables it", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/101");

    Then.waitFor({
        id: "agentExposeJoule",
        viewName: "AgentDetail",
        enabled: false,
        success: function (element: UI5Element) {
            const toggle = element as Switch;
            Opa5.assert.strictEqual(toggle.getEnabled(), false, "the switch is disabled");
            Opa5.assert.strictEqual(toggle.getTooltip_AsString(),
                "Set an API slug first: Joule calls the agent by its slug", "its tooltip says why");
        }
    });

    When.waitFor({ id: "agentApiSlug", viewName: "AgentDetail", actions: new EnterText({ text: "gmail-agent" }) });

    Then.waitFor({
        id: "agentExposeJoule",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return (element as Switch).getEnabled();
        },
        success: function () {
            Opa5.assert.ok(true, "enabled once the agent has a slug");
        },
        errorMessage: "The Joule switch stayed disabled after a slug was typed"
    });

    Then.iStopTheApp();
});

opaTest("switched on and saved, the PUT carries expose_joule true; the list tags the agent", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    When.waitFor({
        id: "agentExposeJoule",
        viewName: "AgentDetail",
        actions: function (element: UI5Element | null) {
            const toggle = element as Switch;
            Opa5.assert.strictEqual(toggle.getState(), false, "off when the agent has no expose_joule");
            toggle.setState(true);
            toggle.fireChange({ state: true });
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).expose_joule, true, "expose_joule is sent");
        }
    });
    Then.waitFor({
        controlType: "sap.m.ObjectStatus",
        viewName: "Agents",
        matchers: function (element: UI5Element) {
            return (element as ObjectStatus).getText() === "Joule";
        },
        visible: false,
        success: function (tags: UI5Element[]) {
            const shown = tags.filter((tag) => (tag as ObjectStatus).getVisible())
                .map((tag) => ((tag.getBindingContext("agents")?.getObject() ?? {}) as { name?: string }).name);
            Opa5.assert.deepEqual(shown, ["btp-agent"], "only btp-agent carries the tag");
        },
        errorMessage: "The Joule tag was not shown"
    });

    Then.iStopTheApp();
});

opaTest("an untouched save sends expose_joule as a real boolean", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/101");

    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT agents/101"] ?? {}).expose_joule, false, "sent as false, not left out");
        }
    });

    Then.iStopTheApp();
});

opaTest("the server's refusal of expose_joule for a hana agent is shown under the switch", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents");
    When.waitFor({
        id: "agentsTable",
        viewName: "Agents",
        success: function () {
            const agent = backend.agents.find((a) => a.id === 100)!;
            agent.mcp_servers = agent.mcp_servers.concat([{
                url: "builtin:hana", auth_mode: "destination",
                oauth: { systems: [{ name: "sys", destination: "HANA_DEST" }] }
            }]);
            agent.expose_chat = false;
            HashChanger.getInstance().setHash("agents/100");
        }
    });
    When.waitFor({
        id: "agentExposeJoule",
        viewName: "AgentDetail",
        actions: function (element: UI5Element | null) {
            (element as Switch).setState(true);
            (element as Switch).fireChange({ state: true });
        }
    });
    When.waitFor({ id: "saveAgentButton", viewName: "AgentDetail", actions: new Press() });

    Then.waitFor({
        id: "agentExposeJouleError",
        viewName: "AgentDetail",
        matchers: function (element: UI5Element) {
            return (element as MessageStrip).getVisible();
        },
        success: function (element: UI5Element) {
            Opa5.assert.ok((element as MessageStrip).getText().indexOf("builtin:hana") !== -1, "the server's rule is shown at the field");
            Opa5.assert.strictEqual((backend.bodies["PUT agents/100"] ?? {}).expose_joule, true, "expose_joule was sent");
        },
        errorMessage: "The refusal of expose_joule was not shown"
    });

    Then.iStopTheApp();
});
