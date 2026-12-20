import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import type UI5Element from "sap/ui/core/Element";
import PropertyStrictEquals from "sap/ui/test/matchers/PropertyStrictEquals";
import type ObjectAttribute from "sap/m/ObjectAttribute";
import type SegmentedButton from "sap/m/SegmentedButton";
import type TextArea from "sap/m/TextArea";
import type Common from "./pages/Common";
import { backend } from "./pages/Common";
import {
    DETAIL, LIST, iPress, iSearch, iSelect, iShowTab, theControlIsVisible, theDetailShows, theFieldIs, theHashIs,
    theLayoutIs, theListShows
} from "./pages/Inbox";

QUnit.module("List journey");

const WAITING = ["Approve the invoice batch", "Cost centre", "Release the purchase order"];

opaTest("the inbox opens in two columns, the detail the larger, nothing selected", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp();

    theLayoutIs(Then, "TwoColumnsMidExpanded");
    theListShows(Then, WAITING, (rows) => {
        Opa5.assert.deepEqual(rows.map((r) => r.kind), ["Approval", "Input", "Approval"], "the kind of each row");
        Opa5.assert.strictEqual(rows[0].where, "Invoice run \u00b7 Batch 7", "workflow and item");
        Opa5.assert.strictEqual(rows[1].where, "Onboarding \u00b7 Main line", "no item: the main line");
        Opa5.assert.ok(/^Waiting since (today|yesterday) at \d\d:\d\d$/.test(rows[0].when), `waiting since, local time: ${rows[0].when}`);
        Opa5.assert.ok(/^Expires (today|tomorrow) at \d\d:\d\d$/.test(rows[0].status), `expires: ${rows[0].status}`);
        Opa5.assert.strictEqual(rows[2].status, "Does not expire");
        Opa5.assert.notOk(rows.some((r) => r.selected), "nothing is selected");
    });
    Then.waitFor({
        id: "tabs",
        ...LIST,
        success: function (found: UI5Element | UI5Element[]) {
            const tabs = found as unknown as SegmentedButton;
            Opa5.assert.strictEqual(tabs.getItems()[0].getText(), "Waiting (3)", "the count is on the Waiting tab");
            Opa5.assert.strictEqual(tabs.getSelectedKey(), "waiting");
        }
    });
    Then.waitFor({
        id: "noItem",
        viewName: "NoItem",
        matchers: new PropertyStrictEquals({ name: "title", value: "Select an item" }),
        success: function () {
            Opa5.assert.ok(true, "the mid column asks to select an item");
        }
    });

    Then.iStopTheApp();
});

opaTest("selecting an item opens it in the mid column and puts it in the hash", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp();

    iSelect(When, "Cost centre");
    theDetailShows(Then, "Cost centre");
    theHashIs(Then, "items/a2");
    theLayoutIs(Then, "TwoColumnsMidExpanded");
    Then.waitFor({
        id: "questionText",
        ...DETAIL,
        success: function (found: UI5Element | UI5Element[]) {
            const area = found as unknown as TextArea;
            Opa5.assert.strictEqual(area.getValue(), "Which cost centre?\nGive the number only.", "the question");
            Opa5.assert.notOk(area.getEditable(), "read-only");
        }
    });
    Then.waitFor({
        id: "contextText",
        ...DETAIL,
        success: function (found: UI5Element | UI5Element[]) {
            const area = found as unknown as TextArea;
            Opa5.assert.strictEqual(area.getValue(), "## From lookup\nCandidates: 4711, 4712", "what the workflow sent");
        }
    });
    theControlIsVisible(Then, "answerButton", true);
    theControlIsVisible(Then, "declineButton", true);
    theControlIsVisible(Then, "approveButton", false);
    theControlIsVisible(Then, "closeButton", true);
    theControlIsVisible(Then, "backButton", false);
    theListShows(Then, WAITING, (rows) => {
        Opa5.assert.deepEqual(rows.map((r) => r.selected), [false, true, false], "the row is selected");
    });

    iSelect(When, "Approve the invoice batch");
    theDetailShows(Then, "Approve the invoice batch");
    Then.waitFor({
        id: "contextText",
        ...DETAIL,
        success: function (found: UI5Element | UI5Element[]) {
            const area = found as unknown as TextArea;
            Opa5.assert.strictEqual(area.getValue(), "## From draft\nThree invoices over 10,000 EUR.\n<b>not markup</b>",
                "the text to approve, as text");
        }
    });
    theControlIsVisible(Then, "approveButton", true);
    theControlIsVisible(Then, "rejectButton", true);
    theControlIsVisible(Then, "answerInput", false);

    Then.iStopTheApp();
});

opaTest("a deep link opens two columns with the item selected", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a3");

    theDetailShows(Then, "Release the purchase order");
    theLayoutIs(Then, "TwoColumnsMidExpanded");
    theListShows(Then, WAITING, (rows) => {
        Opa5.assert.deepEqual(rows.map((r) => r.selected), [false, false, true], "the linked item is selected");
    });

    iPress(When, "closeButton");
    theHashIs(Then, "");
    theListShows(Then, WAITING, (rows) => {
        Opa5.assert.notOk(rows.some((r) => r.selected), "Close clears the selection");
    });

    Then.iStopTheApp();
});

opaTest("a deep link to a decided item shows it read-only on the Decided tab", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/d1");

    theDetailShows(Then, "Delivery date");
    Then.waitFor({
        id: "statusAttr",
        ...DETAIL,
        matchers: new PropertyStrictEquals({ name: "text", value: "Answered" }),
        success: function () {
            Opa5.assert.ok(true, "an answered input reads Answered");
        }
    });
    Then.waitFor({
        id: "decidedAttr",
        ...DETAIL,
        check: function (attr: UI5Element | UI5Element[]) {
            return /^Answered by Ann Peeters \(ann@example\.com\) \u00b7 /.test((attr as ObjectAttribute).getText());
        },
        success: function () {
            Opa5.assert.ok(true, "the Decided line names the decider and the user id");
        }
    });
    Then.waitFor({
        id: "answerView",
        ...DETAIL,
        matchers: new PropertyStrictEquals({ name: "text", value: "Monday" }),
        success: function () {
            Opa5.assert.ok(true, "the answer is shown");
        }
    });
    Then.waitFor({
        id: "noteView",
        ...DETAIL,
        matchers: new PropertyStrictEquals({ name: "text", value: "Checked with IT" }),
        success: function () {
            Opa5.assert.ok(true, "the note is shown");
        }
    });
    Then.waitFor({
        id: "detailPage",
        ...DETAIL,
        matchers: new PropertyStrictEquals({ name: "showFooter", value: false }),
        success: function () {
            Opa5.assert.ok(true, "no decision actions on a decided item");
        }
    });
    theControlIsVisible(Then, "decideForm", false);
    theListShows(Then, ["Delivery date", "Approve the refund"], (rows) => {
        Opa5.assert.ok(/^Answered by Ann Peeters \(ann@example\.com\) \u00b7 /.test(rows[0].when),
            `decided by name and user id, and when: ${rows[0].when}`);
        Opa5.assert.ok(/^Rejected by bob@example\.com \u00b7 /.test(rows[1].when),
            `no name stored: the user id alone: ${rows[1].when}`);
        Opa5.assert.strictEqual(rows[0].status, "Answered");
        Opa5.assert.strictEqual(rows[1].status, "Rejected");
        Opa5.assert.ok(rows[0].selected, "the linked item is selected");
    }, "the Decided tab is shown");

    Then.iStopTheApp();
});

opaTest("the tabs and the search filter the list", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp();

    theListShows(Then, WAITING);
    iSearch(When, "onboard");
    theListShows(Then, ["Cost centre"], undefined, "the search matches the workflow");
    iSearch(When, "PURCHASE");
    theListShows(Then, ["Release the purchase order"], undefined, "case-insensitive on the title");
    iSearch(When, "nothing like this");
    theListShows(Then, []);
    Then.waitFor({
        id: "itemList",
        ...LIST,
        matchers: new PropertyStrictEquals({ name: "noDataText", value: "No item matches the search." }),
        success: function () {
            Opa5.assert.ok(true, "an empty search result says so");
        }
    });
    iSearch(When, "");

    iShowTab(When, "decided");
    theListShows(Then, ["Delivery date", "Approve the refund"]);
    Then.waitFor({
        check: function () {
            return backend.requests.includes("GET items?status=decided");
        },
        success: function () {
            Opa5.assert.ok(true, "the Decided tab asks the server for decided items");
        }
    });
    iShowTab(When, "waiting");
    theListShows(Then, WAITING);

    Then.iStopTheApp();
});

opaTest("an empty inbox says nothing is waiting", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("", { setup: (fake) => { fake.items = fake.items.filter((i) => i.status !== "waiting"); } });

    Then.waitFor({
        id: "itemList",
        ...LIST,
        matchers: new PropertyStrictEquals({ name: "noDataText", value: "Nothing is waiting for you." }),
        success: function () {
            Opa5.assert.ok(true, "the empty list says so");
        }
    });
    Then.waitFor({
        id: "tabs",
        ...LIST,
        success: function (found: UI5Element | UI5Element[]) {
            const tabs = found as unknown as SegmentedButton;
            Opa5.assert.strictEqual(tabs.getItems()[0].getText(), "Waiting (0)");
        }
    });

    Then.iStopTheApp();
});

opaTest("closed, then pressed again: the item is read again (it may be decided elsewhere)", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a2");

    theDetailShows(Then, "Cost centre");
    iPress(When, "closeButton");
    theHashIs(Then, "");
    When.waitFor({ success: function () { backend.decideElsewhere("a2"); } });
    iSelect(When, "Cost centre");
    theHashIs(Then, "items/a2");
    theFieldIs(Then, "statusAttr", "text", "Answered", "the item as it is now, not as it was");
    theControlIsVisible(Then, "answerView", true);

    Then.iStopTheApp();
});

opaTest("an item without a workflow shows no dangling \"Main line\"", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("", {
        setup: (fake) => {
            fake.add({ id: "n1", title: "No workflow", workflow_name: null, item_title: null });
            fake.add({ id: "n2", title: "No workflow, an item", workflow_name: null, item_title: "Batch 9" });
        }
    });

    theListShows(Then, ["No workflow, an item", "No workflow", ...["Approve the invoice batch", "Cost centre", "Release the purchase order"]],
        (rows) => {
            Opa5.assert.strictEqual(rows[0].where, "Batch 9", "the item alone");
            Opa5.assert.strictEqual(rows[1].where, "", "nothing at all");
            Opa5.assert.strictEqual(rows[3].where, "Onboarding \u00b7 Main line", "a workflow's main line as before");
        });

    Then.iStopTheApp();
});
