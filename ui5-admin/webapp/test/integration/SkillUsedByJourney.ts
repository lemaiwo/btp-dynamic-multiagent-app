import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import Press from "sap/ui/test/actions/Press";
import type Table from "sap/m/Table";
import type ColumnListItem from "sap/m/ColumnListItem";
import type Text from "sap/m/Text";
import type UI5Element from "sap/ui/core/Element";
import Element from "sap/ui/core/Element";
import Common, { backend } from "./pages/Common";
import type { FailNext } from "./FakeBackend";

Opa5.extendConfig({ viewNamespace: "com.agent.admin.view.", autoWait: true });

QUnit.module("Skill used-by journey");

/** Starts the app on `hash` with the seeded skill attached to `users`
 *  (agents of those names, made for the journey) and one more skill that
 *  no agent attaches. */
function iStartWithUsers(Given: Common, hash: string, users: string[], failNext?: FailNext): void {
    Given.waitFor({
        success: function () {
            backend.reset();
            backend.skills.push({
                id: 2, name: "unused-skill", description: "Nobody attaches it",
                content: "Text.", created_at: null, updated_at: null
            });
            backend.agents = backend.agents.map((agent) => ({ ...agent, skills: ["other"] }));
            users.forEach((name, index) => {
                backend.agents.push({ ...backend.agents[0], id: 900 + index, name, skills: ["x", "sap-notes"] });
            });
            if (failNext) {
                backend.failNext = failNext;
            }
            backend.install();
        }
    });
    Given.iStartMyUIComponent({ componentConfig: { name: "com.agent.admin", async: true }, hash });
}

/** The "Used by" cell of the row of `skill` on the Skills list. */
function usedByCell(table: Table, skill: string): Text | undefined {
    const row = table.getItems().find((item) => (
        (item as ColumnListItem).getBindingContext("skills")?.getProperty("name") === skill
    )) as ColumnListItem | undefined;
    return row?.getCells()[2] as Text | undefined;
}

opaTest("the Skills list names the agents that attach each skill", function (Given: Common, When: Common, Then: Common) {
    iStartWithUsers(Given, "skills", ["alpha-agent", "beta-agent"]);

    Then.waitFor({
        id: "skillsTable",
        viewName: "Skills",
        matchers: function (element: UI5Element) { return (element as Table).getItems().length === 2; },
        success: function (element: UI5Element) {
            const table = element as Table;
            Opa5.assert.strictEqual(usedByCell(table, "sap-notes")?.getText(false), "alpha-agent, beta-agent", "both users by name");
            Opa5.assert.strictEqual(usedByCell(table, "sap-notes")?.getTooltip_AsString(), "alpha-agent, beta-agent", "and in the tooltip");
            Opa5.assert.strictEqual(usedByCell(table, "unused-skill")?.getText(false), "not used", "an unattached skill");
        },
        errorMessage: "The Skills list did not show who uses each skill"
    });

    Then.iStopTheApp();
});

opaTest("many users: three names and how many more, every name in the tooltip", function (Given: Common, When: Common, Then: Common) {
    iStartWithUsers(Given, "skills", ["a1", "a2", "a3", "a4", "a5"]);

    Then.waitFor({
        id: "skillsTable",
        viewName: "Skills",
        matchers: function (element: UI5Element) { return (element as Table).getItems().length === 2; },
        success: function (element: UI5Element) {
            const cell = usedByCell(element as Table, "sap-notes");
            Opa5.assert.strictEqual(cell?.getText(false), "a1, a2, a3 and 2 more", "three names and a count");
            Opa5.assert.strictEqual(cell?.getTooltip_AsString(), "a1, a2, a3, a4, a5", "every name in the tooltip");
        }
    });

    Then.iStopTheApp();
});

opaTest("agents that cannot be read: the skills are listed, the column says so", function (Given: Common, When: Common, Then: Common) {
    iStartWithUsers(Given, "skills", ["alpha-agent"], { path: "agents", method: "GET", status: 500, body: { detail: "boom" } });

    Then.waitFor({
        id: "skillsTable",
        viewName: "Skills",
        matchers: function (element: UI5Element) { return (element as Table).getItems().length === 2; },
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual(usedByCell(element as Table, "sap-notes")?.getText(false), "could not be read", "the column says it");
        }
    });

    Then.iStopTheApp();
});

opaTest("the skill page names every agent that attaches it; a new skill shows no line", function (Given: Common, When: Common, Then: Common) {
    iStartWithUsers(Given, "skills/1", ["a1", "a2", "a3", "a4"]);

    Then.waitFor({
        id: "skillUsedBy",
        viewName: "SkillDetail",
        matchers: function (element: UI5Element) { return (element as Text).getText(false) !== ""; },
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Text).getText(false), "a1, a2, a3, a4", "no names counted away");
        }
    });

    When.waitFor({ id: "cancelSkillButton", viewName: "SkillDetail", actions: new Press() });
    When.waitFor({ id: "addSkillButton", viewName: "Skills", actions: new Press() });
    Then.waitFor({
        id: "skillName",
        viewName: "SkillDetail",
        matchers: function (element: UI5Element) {
            return element.getModel("skill")?.getProperty("/title") === "New skill";
        },
        success: function (element: UI5Element) {
            // Hidden controls have no DOM, which OPA cannot match: read the
            // line through its neighbour (the Name input of the same form).
            const line = Element.getElementById(element.getId().replace(/skillName$/, "skillUsedBy"));
            Opa5.assert.ok(line, "the line exists");
            Opa5.assert.strictEqual(line?.getDomRef() ?? null, null, "and is not shown for a new skill");
        },
        errorMessage: "The new skill page did not open"
    });

    Then.iStopTheApp();
});
