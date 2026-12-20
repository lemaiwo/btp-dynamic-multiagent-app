import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import type UI5Element from "sap/ui/core/Element";
import type SegmentedButton from "sap/m/SegmentedButton";
import PropertyStrictEquals from "sap/ui/test/matchers/PropertyStrictEquals";
import type Common from "./pages/Common";
import { backend } from "./pages/Common";
import App from "com/agent/inbox/controller/App.controller";
import {
    APP, DETAIL, LIST, iPress, iSelect, iType, theControlIsVisible, theDetailShows, theHashIs, theLayoutIs,
    theListShows, theMessageBoxSays
} from "./pages/Inbox";

QUnit.module("Phone, polling and sign-in journeys");

const WAITING = ["Approve the invoice batch", "Cost centre", "Release the purchase order"];

opaTest("a phone shows the list alone, the detail in full screen with a way back", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("", { phone: true });

    theLayoutIs(Then, "OneColumn");
    iSelect(When, "Cost centre");
    theDetailShows(Then, "Cost centre");
    theLayoutIs(Then, "MidColumnFullScreen");
    theControlIsVisible(Then, "backButton", true);
    theControlIsVisible(Then, "closeButton", false);
    iPress(When, "backButton");
    theHashIs(Then, "");
    theLayoutIs(Then, "OneColumn");

    Then.iStopTheApp();
});

opaTest("a deep link on a phone opens the detail in full screen", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("items/a1", { phone: true });

    theDetailShows(Then, "Approve the invoice batch");
    theLayoutIs(Then, "MidColumnFullScreen");

    Then.iStopTheApp();
});

opaTest("polling refreshes the list; the typed note and the selection survive it", function (Given: Common, When: Common, Then: Common) {
    // Above the OPA auto-waiter's 1 s limit: a shorter timer counts as pending work
    // and holds every step back (seen: "Cannot type into answerInput").
    Given.iStartTheApp("items/a2", { pollMs: 1500 });

    theDetailShows(Then, "Cost centre");
    iType(When, "answerInput", "4711");
    iType(When, "noteInput", "half typed");
    When.waitFor({ success: function () { backend.add({ id: "b1", title: "A late approval" }); } });
    theListShows(Then, ["A late approval", ...WAITING], (rows) => {
        Opa5.assert.deepEqual(rows.map((r) => r.selected), [false, false, true, false], "the selection stays on the item");
    }, "the poll brought the new item");
    Then.waitFor({
        id: "noteInput",
        ...DETAIL,
        matchers: new PropertyStrictEquals({ name: "value", value: "half typed" }),
        success: function () {
            Opa5.assert.ok(true, "the note survived the refresh");
        }
    });
    Then.waitFor({
        id: "answerInput",
        ...DETAIL,
        matchers: new PropertyStrictEquals({ name: "value", value: "4711" }),
        success: function () {
            Opa5.assert.ok(true, "the answer survived the refresh");
        }
    });
    Then.waitFor({
        id: "tabs",
        ...LIST,
        check: function (found: UI5Element | UI5Element[]) {
            const tabs = found as unknown as SegmentedButton;
            return tabs.getItems()[0].getText() === "Waiting (4)";
        },
        success: function () {
            Opa5.assert.ok(true, "the count follows");
        }
    });

    Then.iStopTheApp();
});

opaTest("the refresh button reads the list again", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp();

    theListShows(Then, WAITING);
    When.waitFor({ success: function () { backend.add({ id: "b2", title: "Another one" }); } });
    iPress(When, "refreshButton", LIST);
    theListShows(Then, ["Another one", ...WAITING]);

    Then.iStopTheApp();
});

opaTest("without the role: the list says so and polling stops", function (Given: Common, When: Common, Then: Common) {
    Given.iStartTheApp("", { pollMs: 200, setup: (fake) => { fake.authStatus = 403; } });

    theControlIsVisible(Then, "forbiddenStrip", true, LIST);
    Then.waitFor({
        id: "forbiddenStrip",
        ...LIST,
        matchers: new PropertyStrictEquals({ name: "text", value: "You need the Agent Approver role to use the inbox." }),
        success: function () {
            Opa5.assert.ok(true, "the role is named");
        }
    });
    theControlIsVisible(Then, "itemList", false, LIST);
    Then.waitFor({
        success: function () {
            const before = backend.requests.length;
            return new Promise<void>((resolve) => setTimeout(resolve, 700)).then(() => {
                Opa5.assert.strictEqual(backend.requests.length, before, "no polling after a 403");
            });
        }
    });

    Then.iStopTheApp();
});

opaTest("an expired session: a box with Reload, and polling stops", function (Given: Common, When: Common, Then: Common) {
    let reloads = 0;
    const reload = App.reload;
    Given.iStartTheApp("", {
        pollMs: 200,
        setup: (fake) => {
            fake.authStatus = 401;
            App.reload = () => { reloads++; };
        }
    });

    theMessageBoxSays(Then, "Your session expired. Reload the page to sign in again.", "Reload");
    Then.waitFor({
        check: function () {
            return reloads === 1;
        },
        success: function () {
            Opa5.assert.strictEqual(reloads, 1, "Reload reloads the page");
            App.reload = reload;
        }
    });
    Then.waitFor({
        id: "fcl",
        ...APP,
        success: function () {
            const before = backend.requests.length;
            return new Promise<void>((resolve) => setTimeout(resolve, 700)).then(() => {
                Opa5.assert.strictEqual(backend.requests.length, before, "no polling after a 401");
            });
        }
    });

    Then.iStopTheApp();
});
