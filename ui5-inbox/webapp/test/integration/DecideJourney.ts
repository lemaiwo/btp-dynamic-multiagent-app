import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import PropertyStrictEquals from "sap/ui/test/matchers/PropertyStrictEquals";
import type Common from "./pages/Common";
import { backend } from "./pages/Common";
import {
    DETAIL, LIST, iPress, iSearch, iType, theButtonsAre, theControlIsVisible, theDetailShows, theFieldIs,
    theHashIs, theListShows, theMessageBoxSays
} from "./pages/Inbox";

QUnit.module("Decide journey");

function theLastBodyIs(opa: Common, key: string, body: unknown, message: string): void {
    opa.waitFor({
        check: function () {
            return backend.bodies.some((b) => b.key === key);
        },
        success: function () {
            const sent = backend.bodies.filter((b) => b.key === key).pop()!.body;
            Opa5.assert.deepEqual(sent, body, message);
        },
        errorMessage: `Nothing was sent to ${key}`
    });
}

opaTest("approve with a note: the list is refreshed and the next item selected", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a1");

    theDetailShows(Then, "Approve the invoice batch");
    iType(When, "noteInput", "Looks right");
    iPress(When, "approveButton");

    theLastBodyIs(Then, "POST items/a1/decision", { decision: "approve", note: "Looks right" }, "approve with the note as typed");
    theDetailShows(Then, "Cost centre");
    theHashIs(Then, "items/a2");
    theListShows(Then, ["Cost centre", "Release the purchase order"], (rows) => {
        Opa5.assert.deepEqual(rows.map((r) => r.selected), [true, false], "the item that took its place is selected");
    });
    Then.waitFor({
        id: "noteInput",
        ...DETAIL,
        matchers: new PropertyStrictEquals({ name: "value", value: "" }),
        success: function () {
            Opa5.assert.ok(true, "the next item starts with an empty note");
        }
    });

    Then.iStopTheApp();
});

opaTest("reject without a note sends no note", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a3");

    theDetailShows(Then, "Release the purchase order");
    iType(When, "noteInput", "   ");
    iPress(When, "rejectButton");
    theLastBodyIs(Then, "POST items/a3/decision", { decision: "reject" }, "a blank note is left out");
    theDetailShows(Then, "Cost centre");
    theHashIs(Then, "items/a2");

    Then.iStopTheApp();
});

opaTest("an answer is required, then sent trimmed", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a2");

    theDetailShows(Then, "Cost centre");
    iPress(When, "answerButton");
    theFieldIs(Then, "answerInput", "valueState", "Error", "an empty answer is refused at the field");
    theFieldIs(Then, "answerInput", "valueStateText", "Type an answer, or decline.", "with the reason");
    Then.waitFor({
        check: function () {
            return !backend.bodies.some((b) => b.key === "POST items/a2/decision");
        },
        success: function () {
            Opa5.assert.ok(true, "nothing was sent");
        }
    });

    iType(When, "answerInput", "  4711 \n");
    theFieldIs(Then, "answerInput", "valueState", "None", "typing clears the refusal");
    iPress(When, "answerButton");
    theLastBodyIs(Then, "POST items/a2/decision", { decision: "answer", answer: "4711" }, "the answer goes trimmed");
    theDetailShows(Then, "Release the purchase order");

    Then.iStopTheApp();
});

opaTest("decline an input; the last waiting item leaves the empty page", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a2", {
        setup: (fake) => { fake.items = fake.items.filter((i) => i.id === "a2" || i.status !== "waiting"); }
    });

    theDetailShows(Then, "Cost centre");
    iType(When, "noteInput", "Not my area");
    iPress(When, "declineButton");
    theLastBodyIs(Then, "POST items/a2/decision", { decision: "reject", note: "Not my area" }, "decline is a reject");
    theHashIs(Then, "");
    theListShows(Then, []);
    Then.waitFor({
        id: "noItem",
        viewName: "NoItem",
        success: function () {
            Opa5.assert.ok(true, "nothing left: Select an item");
        }
    });

    Then.iStopTheApp();
});

opaTest("a note over 2,000 characters is refused before it is sent", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a1");

    theDetailShows(Then, "Approve the invoice batch");
    iType(When, "noteInput", "x".repeat(2001));
    iPress(When, "approveButton");
    theFieldIs(Then, "noteInput", "valueState", "Error", "the note is refused at the field");
    theFieldIs(Then, "noteInput", "valueStateText", "The note can hold at most 2,000 characters.", "with the reason");

    Then.iStopTheApp();
});

opaTest("a 422 of the server is shown at the field it names", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a1", {
        setup: (fake) => {
            fake.failNext = { key: "POST items/a1/decision", status: 422, body: { detail: "note: must not hold control characters other than line feeds and tabs" } };
        }
    });

    theDetailShows(Then, "Approve the invoice batch");
    iType(When, "noteInput", "fine");
    iPress(When, "approveButton");
    theFieldIs(Then, "noteInput", "valueStateText", "note: must not hold control characters other than line feeds and tabs",
        "the server's text at the note");
    theFieldIs(Then, "noteInput", "valueState", "Error", "in the error state");
    theButtonsAre(Then, ["approveButton", "rejectButton"], true);
    theHashIs(Then, "items/a1");

    Then.iStopTheApp();
});

opaTest("a 422 of the whole decision goes to the strip under the form", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a1", {
        setup: (fake) => {
            fake.failNext = { key: "POST items/a1/decision", status: 422, body: { detail: "An approval step takes the decision approve or reject" } };
        }
    });

    theDetailShows(Then, "Approve the invoice batch");
    iPress(When, "approveButton");
    theFieldIs(Then, "formError", "text", "An approval step takes the decision approve or reject", "the server's text");
    theControlIsVisible(Then, "formError", true);

    Then.iStopTheApp();
});

opaTest("decided elsewhere: a 409 with the server's text, then the item read-only", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a2");

    theDetailShows(Then, "Cost centre");
    When.waitFor({ success: function () { backend.decideElsewhere("a2"); } });
    iType(When, "answerInput", "4711");
    iPress(When, "answerButton");
    theMessageBoxSays(Then, "This request was already answered or declined.");
    Then.waitFor({
        id: "statusAttr",
        ...DETAIL,
        matchers: new PropertyStrictEquals({ name: "text", value: "Answered" }),
        success: function () {
            Opa5.assert.ok(true, "the item is read again and shown as decided");
        }
    });
    theControlIsVisible(Then, "decideForm", false);
    theListShows(Then, ["Approve the invoice batch", "Release the purchase order"], undefined, "the list is refreshed");

    Then.iStopTheApp();
});

opaTest("an approval decided elsewhere says so in the approval's words", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a1");

    theDetailShows(Then, "Approve the invoice batch");
    When.waitFor({ success: function () { backend.decideElsewhere("a1"); } });
    iPress(When, "rejectButton");
    theMessageBoxSays(Then, "This approval was already decided.");

    Then.iStopTheApp();
});

opaTest("an item that is gone: a 404 with the server's text", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a1");

    theDetailShows(Then, "Approve the invoice batch");
    When.waitFor({ success: function () { backend.items = backend.items.filter((i) => i.id !== "a1"); } });
    iPress(When, "approveButton");
    theMessageBoxSays(Then, "Approval not found");
    theFieldIs(Then, "detailError", "text", "Approval not found", "the detail says it is gone");

    Then.iStopTheApp();
});

opaTest("the buttons are disabled while a decision is sent", function (Given: Common, When: Common, Then: Common) {
    let release: () => void = () => undefined;
    Given.iStartTheApp("items/a1", { setup: (fake) => { release = fake.hold("POST items/a1/decision"); } });

    theDetailShows(Then, "Approve the invoice batch");
    iPress(When, "approveButton");
    theButtonsAre(Then, ["approveButton", "rejectButton"], false);
    When.waitFor({ success: function () { release(); } });
    theDetailShows(Then, "Cost centre");
    theButtonsAre(Then, ["answerButton", "declineButton"], true);

    Then.iStopTheApp();
});

opaTest("a 403 of a decision is a form error with the server's text; polling goes on", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a1", {
        pollMs: 1500,
        setup: (fake) => {
            fake.failNext = { key: "POST items/a1/decision", status: 403, body: { detail: "Cross-site request refused" } };
        }
    });

    theDetailShows(Then, "Approve the invoice batch");
    iType(When, "noteInput", "fine");
    iPress(When, "approveButton");
    theFieldIs(Then, "formError", "text", "Cross-site request refused", "the server's text under the form");
    theControlIsVisible(Then, "formError", true);
    theControlIsVisible(Then, "forbiddenStrip", false, LIST);
    theFieldIs(Then, "noteInput", "value", "fine", "the note is kept for another try");
    theButtonsAre(Then, ["approveButton", "rejectButton"], true);
    When.waitFor({ success: function () { backend.add({ id: "b3", title: "Still polled" }); } });
    theListShows(Then, ["Still polled", "Approve the invoice batch", "Cost centre", "Release the purchase order"], undefined,
        "the poll still runs: a 403 of a decision is not the missing role");

    Then.iStopTheApp();
});

opaTest("a 413 of a decision shows the server's text under the form", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a2", {
        setup: (fake) => {
            fake.failNext = { key: "POST items/a2/decision", status: 413, body: { detail: "The request body is larger than 96 KB" } };
        }
    });

    theDetailShows(Then, "Cost centre");
    iType(When, "answerInput", "4711");
    iPress(When, "answerButton");
    theFieldIs(Then, "formError", "text", "The request body is larger than 96 KB", "the server's text, not a retry hint");
    theControlIsVisible(Then, "formError", true);

    Then.iStopTheApp();
});

opaTest("with a search, the next item comes from the rows the search shows", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a1");

    theDetailShows(Then, "Approve the invoice batch");
    iSearch(When, "the");
    theListShows(Then, ["Approve the invoice batch", "Release the purchase order"], undefined,
        "the search hides Cost centre, which comes next in the whole list");
    iPress(When, "approveButton");
    theLastBodyIs(Then, "POST items/a1/decision", { decision: "approve" }, "approved");
    theDetailShows(Then, "Release the purchase order");
    theHashIs(Then, "items/a3");

    Then.iStopTheApp();
});
