import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import Press from "sap/ui/test/actions/Press";
import HashChanger from "sap/ui/core/routing/HashChanger";
import type Select from "sap/m/Select";
import type Text from "sap/m/Text";
import type UI5Element from "sap/ui/core/Element";
import Common, { backend } from "./pages/Common";

Opa5.extendConfig({ viewNamespace: "com.agent.admin.view.", autoWait: true });

QUnit.module("Settings: the active LLM model");

const VIEW = "Settings";

/** Opens Settings once the fake answers `GET model` with `model`. */
function iOpenSettingsWith(Given: Common, model: { model_name: string; available: string[]; default: string }): void {
    Given.iStartTheApp("");
    Given.waitFor({
        success: function () {
            backend.llmModel = model;
            HashChanger.getInstance().setHash("settings");
        }
    });
}

function iSeeTheModel(Then: Common, what: string, key: string, items: string[], line: string): void {
    Then.waitFor({
        id: "modelSelect",
        viewName: VIEW,
        check: (element: UI5Element) => {
            const select = element as Select;
            return select.getItems().length === items.length && select.getSelectedKey() === key;
        },
        success: function (element: UI5Element) {
            const select = element as Select;
            Opa5.assert.deepEqual(select.getItems().map((item) => item.getText()), items, `the items: ${what}`);
            Opa5.assert.strictEqual(select.getSelectedKey(), key, `the model in effect is selected: ${what}`);
        },
        errorMessage: `The model Select does not show: ${what}`
    });
    Then.waitFor({
        id: "modelActiveLine",
        viewName: VIEW,
        check: (element: UI5Element) => (element as Text).getText(false) === line,
        success: (element: UI5Element) => Opa5.assert.strictEqual((element as Text).getText(false), line, "the line under it"),
        errorMessage: `The line under the model Select does not read: ${line}`
    });
}

opaTest("a model on offer is selected, with the model in effect and the default under it", function (Given: Common, When: Common, Then: Common) {
    iOpenSettingsWith(Given, { model_name: "claude-opus-5", available: ["gpt-4o", "claude-opus-5"], default: "gpt-4o" });

    iSeeTheModel(Then, "on offer", "claude-opus-5", ["gpt-4o", "claude-opus-5"], "Active: claude-opus-5 · default: gpt-4o");

    Then.iStopTheApp();
});

opaTest("a model in effect that is not on offer is shown as custom, and a Save nobody touched sends it unchanged", function (Given: Common, When: Common, Then: Common) {
    iOpenSettingsWith(Given, { model_name: "my-deployment", available: ["gpt-4o", "claude-opus-5"], default: "gpt-4o" });

    iSeeTheModel(Then, "not on offer", "my-deployment",
        ["my-deployment (custom)", "gpt-4o", "claude-opus-5"], "Active: my-deployment · default: gpt-4o");

    When.waitFor({ id: "saveModelButton", viewName: VIEW, actions: new Press() });

    Then.waitFor({
        check: () => backend.countRequests("PUT model") === 1,
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT model"] ?? {}).model_name, "my-deployment",
                "the model in effect is sent, not the first model on offer");
            Opa5.assert.strictEqual(backend.llmModel.model_name, "my-deployment",
                "the model in effect did not change (the server refuses a name outside its list)");
        },
        errorMessage: "No PUT model was sent"
    });

    Then.iStopTheApp();
});

opaTest("choosing a model on offer saves it, and the custom item goes", function (Given: Common, When: Common, Then: Common) {
    iOpenSettingsWith(Given, { model_name: "my-deployment", available: ["gpt-4o", "claude-opus-5"], default: "gpt-4o" });

    iSeeTheModel(Then, "not on offer", "my-deployment",
        ["my-deployment (custom)", "gpt-4o", "claude-opus-5"], "Active: my-deployment · default: gpt-4o");

    When.waitFor({
        id: "modelSelect",
        viewName: VIEW,
        actions: function (element: UI5Element | null) {
            const select = element as Select;
            select.setSelectedKey("claude-opus-5");
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
    When.waitFor({ id: "saveModelButton", viewName: VIEW, actions: new Press() });

    Then.waitFor({
        check: () => backend.countRequests("PUT model") === 1,
        success: function () {
            Opa5.assert.strictEqual((backend.bodies["PUT model"] ?? {}).model_name, "claude-opus-5", "the model chosen is sent");
        },
        errorMessage: "No PUT model was sent"
    });
    iSeeTheModel(Then, "after the save", "claude-opus-5", ["gpt-4o", "claude-opus-5"], "Active: claude-opus-5 · default: gpt-4o");

    Then.iStopTheApp();
});
