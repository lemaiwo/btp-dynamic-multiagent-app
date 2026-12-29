import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import Press from "sap/ui/test/actions/Press";
import { URLHelper } from "sap/m/library";
import type Button from "sap/m/Button";
import type JSONModel from "sap/ui/model/json/JSONModel";
import type UI5Element from "sap/ui/core/Element";
import Common from "./pages/Common";

Opa5.extendConfig({ viewNamespace: "com.agent.admin.view.", autoWait: true });

QUnit.module("Chat link journey");

opaTest("the header's Chat button opens the web chat at the root of this host", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("skills");

    // The real redirect would leave the test page: the one call is caught.
    const redirect = URLHelper.redirect;
    const opened: { url: string; newWindow: boolean | undefined }[] = [];
    When.waitFor({
        success: function () {
            URLHelper.redirect = function (url: string, newWindow?: boolean): void {
                opened.push({ url, newWindow });
            };
        }
    });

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
            URLHelper.redirect = redirect;
            Opa5.assert.deepEqual(opened, [{ url: `${window.location.origin}/`, newWindow: false }],
                "the root path of this origin, in this tab");
        },
        error: function () {
            URLHelper.redirect = redirect;
        },
        errorMessage: "The Chat button opened nothing"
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
