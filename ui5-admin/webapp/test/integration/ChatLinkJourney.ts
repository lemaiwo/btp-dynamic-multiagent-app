import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import Press from "sap/ui/test/actions/Press";
import EnterText from "sap/ui/test/actions/EnterText";
import HashChanger from "sap/ui/core/routing/HashChanger";
import { URLHelper } from "sap/m/library";
import type Button from "sap/m/Button";
import type Input from "sap/m/Input";
import type JSONModel from "sap/ui/model/json/JSONModel";
import type UI5Element from "sap/ui/core/Element";
import Common from "./pages/Common";
import { iPressInDialog, iSeeADialog } from "./pages/Dialogs";
import { buttonsOf, messageOf } from "./pages/ODataList";
import { DETAIL_VIEW, ID } from "./pages/InaQueryDetail";

Opa5.extendConfig({ viewNamespace: "com.agent.admin.view.", autoWait: true });

/** The real redirect would leave the test page: every call is caught here,
 *  and the real one is put back after each test, also after a failed one. */
const realRedirect = URLHelper.redirect;
let opened: { url: string; newWindow: boolean | undefined }[] = [];

QUnit.module("Chat link journey", {
    beforeEach: function () {
        opened = [];
        URLHelper.redirect = function (url: string, newWindow?: boolean): void {
            opened.push({ url, newWindow });
        };
    },
    afterEach: function () {
        URLHelper.redirect = realRedirect;
    }
});

const CHAT = { url: `${window.location.origin}/`, newWindow: false };

function iPressTheChatButton(When: Common): void {
    When.waitFor({ id: "chatLink", viewName: "App", actions: new Press() });
}

opaTest("the header's Chat button opens the web chat at the root of this host", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("skills");

    When.waitFor({
        id: "chatLink",
        viewName: "App",
        success: function (element: UI5Element) {
            const button = element as Button;
            Opa5.assert.strictEqual(button.getText(), "Chat");
            Opa5.assert.strictEqual(button.getTooltip_AsString(), "Open the web chat");
        },
        actions: new Press()
    });

    Then.waitFor({
        check: function () { return opened.length > 0; },
        success: function () {
            Opa5.assert.deepEqual(opened, [CHAT], "the root path of this origin, in this tab");
        },
        errorMessage: "The Chat button opened nothing"
    });

    Then.iStopTheApp();
});

opaTest("with unsaved changes the Chat button asks first; Cancel stays, Discard opens the chat", function (Given: Common, When: Common, Then: Common) {
    const query = "ina-queries/flight-revenue";
    Given.iStartTheApp(query);
    When.waitFor({
        id: ID.title,
        viewName: DETAIL_VIEW,
        check: (element: UI5Element) => (element as Input).getValue() === "Flight revenue",
        actions: new EnterText({ text: "Flight revenue (EUR)", pressEnterKey: false }),
        errorMessage: "The query did not load"
    });

    iPressTheChatButton(When);
    iSeeADialog(Then, function (dialog: UI5Element) {
        Opa5.assert.strictEqual(messageOf(dialog), "You have unsaved changes to this query. Discard them?");
        Opa5.assert.deepEqual(buttonsOf(dialog), ["Discard", "Cancel"]);
        Opa5.assert.strictEqual(opened.length, 0, "nothing opened while it asks");
    }, "the question");
    iPressInDialog(When, "Cancel");
    Then.waitFor({
        id: ID.title,
        viewName: DETAIL_VIEW,
        check: (element: UI5Element) => (element as Input).getValue() === "Flight revenue (EUR)",
        success: function () {
            Opa5.assert.strictEqual(opened.length, 0, "Cancel opens no chat");
            Opa5.assert.strictEqual(HashChanger.getInstance().getHash(), query, "still on the query");
        },
        errorMessage: "Cancel did not keep the page and the input"
    });

    iPressTheChatButton(When);
    iPressInDialog(When, "Discard");
    Then.waitFor({
        check: function () { return opened.length > 0; },
        success: function () {
            Opa5.assert.deepEqual(opened, [CHAT], "Discard opens the chat, in this tab");
        },
        errorMessage: "Discard did not open the chat"
    });

    Then.iStopTheApp();
});

opaTest("without the header (inside a host shell) there is no Chat button", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("skills");

    // The App controller decides `showHeader` from the host once; here it is
    // set as it is inside a launchpad shell.
    When.waitFor({
        id: "toolHeader",
        viewName: "App",
        success: function (element: UI5Element) {
            (element.getModel("appView") as JSONModel).setProperty("/showHeader", false);
        }
    });

    Then.waitFor({
        id: "toolPage",
        viewName: "App",
        success: function (element: UI5Element) {
            const header = element.getDomRef()?.querySelector("[id$='--chatLink']") ?? null;
            Opa5.assert.strictEqual(header, null, "the Chat button is not rendered");
        }
    });

    Then.iStopTheApp();
});
