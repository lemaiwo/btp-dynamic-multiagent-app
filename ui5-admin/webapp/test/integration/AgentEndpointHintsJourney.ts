import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import Press from "sap/ui/test/actions/Press";
import EnterText from "sap/ui/test/actions/EnterText";
import Element from "sap/ui/core/Element";
import HashChanger from "sap/ui/core/routing/HashChanger";
import type Button from "sap/m/Button";
import type CheckBox from "sap/m/CheckBox";
import type Input from "sap/m/Input";
import type Select from "sap/m/Select";
import type Text from "sap/m/Text";
import type UI5Element from "sap/ui/core/Element";
import Common, { backend } from "./pages/Common";

Opa5.extendConfig({ viewNamespace: "com.agent.admin.view.", autoWait: true });

QUnit.module("Agent: the run endpoint and the OAuth redirect URI");

const VIEW = "AgentDetail";

/** The hint under the API slug reads `text` (and shows). */
function iSeeTheRunHint(Then: Common, text: string): void {
    Then.waitFor({
        id: "agentApiSlugHint",
        viewName: VIEW,
        check: (element: UI5Element) => (element as Text).getText(false) === text,
        success: (element: UI5Element) => Opa5.assert.strictEqual((element as Text).getText(false), text, "the run endpoint"),
        errorMessage: `The hint under the API slug does not read: ${text}`
    });
}

function iTypeTheSlug(When: Common, slug: string): void {
    When.waitFor({
        id: "agentApiSlug",
        viewName: VIEW,
        actions: function (element: UI5Element | null) {
            const input = element as Input;
            input.setValue(slug);
            input.fireLiveChange({ value: slug });
        }
    });
}

opaTest("the scheduler endpoint under the API slug follows the slug typed", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    iSeeTheRunHint(Then, "The scheduler posts to POST /api/agents/btp-agent/run.");

    When.waitFor({ id: "agentApiSlug", viewName: VIEW, actions: new EnterText({ text: "nightly-check", clearTextFirst: true }) });
    iSeeTheRunHint(Then, "The scheduler posts to POST /api/agents/nightly-check/run.");

    iTypeTheSlug(When, "  ");
    Then.waitFor({
        id: "agentApiSlugHint",
        viewName: VIEW,
        visible: false,
        check: (element: UI5Element) => !(element as Text).getVisible(),
        success: () => Opa5.assert.ok(true, "no slug: no hint"),
        errorMessage: "The hint shows without a slug"
    });

    Then.iStopTheApp();
});

/** Adds a remote MCP server on per-user OAuth2 in the open agent's dialog. */
function iAddAnOAuth2Server(When: Common): void {
    When.waitFor({ id: "addServerButton", viewName: VIEW, actions: new Press() });
    When.waitFor({
        id: "serverUrl", viewName: VIEW, searchOpenDialogs: true,
        actions: new EnterText({ text: "https://a.hana.ondemand.com/mcp" })
    });
    When.waitFor({
        id: "serverAuthMode",
        viewName: VIEW,
        searchOpenDialogs: true,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            select.setSelectedKey("oauth2");
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
}

function iSeeTheRedirectUri(Then: Common, uri: string): void {
    Then.waitFor({
        id: "oauthRedirectUri",
        viewName: VIEW,
        searchOpenDialogs: true,
        check: (element: UI5Element) => (element as Text).getText(false) === uri,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Text).getText(false), uri, "the redirect URI to register");
        },
        errorMessage: `The redirect URI does not show: ${uri}`
    });
    Then.waitFor({
        id: "oauthCopyRedirectUri",
        viewName: VIEW,
        searchOpenDialogs: true,
        success: () => Opa5.assert.ok(true, "with a Copy button"),
        errorMessage: "No Copy button next to the redirect URI"
    });
}

opaTest("an oauth2 server with a client of its own shows the redirect URI of the public base URL", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");

    iAddAnOAuth2Server(When);
    iSeeTheRedirectUri(Then, "https://backend.example.test/oauth/callback");

    // Dynamic registration registers it by itself: the line goes.
    When.waitFor({
        id: "oauthDcr",
        viewName: VIEW,
        searchOpenDialogs: true,
        actions: function (element: UI5Element | null) {
            const box = element as CheckBox;
            box.setSelected(true);
            box.fireSelect({ selected: true });
        }
    });
    // A control without DOM is not found in an open dialog: look it up from
    // the box next to it.
    Then.waitFor({
        id: "oauthDcr",
        viewName: VIEW,
        searchOpenDialogs: true,
        check: (element: UI5Element) => {
            const uri = Element.getElementById(element.getId().replace(/oauthDcr$/, "oauthRedirectUri"));
            return !!uri && !uri.getDomRef();
        },
        success: () => Opa5.assert.ok(true, "with dynamic registration the redirect URI is not shown"),
        errorMessage: "The redirect URI shows with dynamic registration"
    });

    Then.iStopTheApp();
});

opaTest("a new agent shows the redirect URI of the public base URL", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents");

    When.waitFor({ id: "addAgentButton", viewName: "Agents", actions: new Press() });
    iAddAnOAuth2Server(When);
    iSeeTheRedirectUri(Then, "https://backend.example.test/oauth/callback");

    Then.iStopTheApp();
});

/** The agent page shows `name` in its name field (the agent is loaded). */
function iSeeTheAgent(Then: Common, name: string): void {
    Then.waitFor({
        id: "agentName",
        viewName: VIEW,
        check: (element: UI5Element) => (element as Input).getValue() === name,
        success: () => Opa5.assert.ok(true, `agent ${name || "(new)"} is shown`),
        errorMessage: `The agent page does not show ${name || "a new agent"}`
    });
}

opaTest("a new agent opened after another reads the public base URL again, not the other agent's", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");
    iSeeTheAgent(Then, "btp-agent");

    // The base the server names changes between the two pages.
    When.waitFor({ success: () => { backend.publicBaseUrl = "https://moved.example.test"; } });
    When.waitFor({ success: () => { HashChanger.getInstance().setHash("agents/new"); } });
    iSeeTheAgent(Then, "");

    iAddAnOAuth2Server(When);
    iSeeTheRedirectUri(Then, "https://moved.example.test/oauth/callback");

    Then.iStopTheApp();
});

opaTest("a new agent whose public base URL cannot be read says so and shows no other agent's address", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("agents/100");
    iSeeTheAgent(Then, "btp-agent");

    When.waitFor({ success: () => { backend.publicBaseUrl = "https://moved.example.test"; } });
    When.waitFor({
        success: () => {
            backend.failNext = { path: "config", status: 500, body: {} };
            HashChanger.getInstance().setHash("agents/new");
        }
    });
    Then.waitFor({
        controlType: "sap.m.Dialog",
        searchOpenDialogs: true,
        success: function (dialogs: UI5Element[]) {
            const text = dialogs[0].getDomRef()?.textContent ?? "";
            Opa5.assert.ok(text.indexOf("Could not read the public base URL.") !== -1, "the failed read is said");
        },
        errorMessage: "No box for the failed read of the public base URL"
    });
    When.waitFor({
        controlType: "sap.m.Button",
        searchOpenDialogs: true,
        matchers: (element: UI5Element) => (element as Button).getText() === "Close",
        actions: new Press()
    });
    iSeeTheAgent(Then, "");

    iAddAnOAuth2Server(When);
    iSeeTheRedirectUri(Then, window.location.origin + "/oauth/callback");

    Then.iStopTheApp();
});
