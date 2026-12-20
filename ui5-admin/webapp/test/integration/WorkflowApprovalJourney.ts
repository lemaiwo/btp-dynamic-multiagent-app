import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import Press from "sap/ui/test/actions/Press";
import EnterText from "sap/ui/test/actions/EnterText";
import type JSONModel from "sap/ui/model/json/JSONModel";
import type Table from "sap/m/Table";
import type ColumnListItem from "sap/m/ColumnListItem";
import type Button from "sap/m/Button";
import type Dialog from "sap/m/Dialog";
import type Input from "sap/m/Input";
import type ObjectStatus from "sap/m/ObjectStatus";
import type Select from "sap/m/Select";
import type Text from "sap/m/Text";
import type TextArea from "sap/m/TextArea";
import type UI5Element from "sap/ui/core/Element";
import type ProcessFlow from "sap/suite/ui/commons/ProcessFlow";
import type { WorkflowStep } from "com/agent/admin/service/types";
import Common, { backend } from "./pages/Common";
import {
    APPROVAL_RUN_ID, APPROVAL_TEXT, INPUT_QUESTION, INPUT_RUN_ID, INPUT_TEXT, WAITING_APPROVAL_ID, WAITING_INPUT_ID
} from "./FakeWorkflowApprovals";

Opa5.extendConfig({ viewNamespace: "com.agent.admin.view.", autoWait: true });

QUnit.module("Workflow approval journey");

// The seeded workflow (FakeBackend.reset): id 102, its first step the
// fan-out agent step, then two branches.
const WORKFLOW_ID = 102;

/** Cells of a row of the approvals table: title, kind, item, status,
 * waiting since, expires, decided. */
const CELL_KIND = 1;
const CELL_ITEM = 2;
const CELL_STATUS = 3;
const CELL_DECIDED = 6;

/** A control of the approval dialog by the tail of its id: the dialog is a
 * dependent of the run detail view, so its ids carry the view prefix. */
function inDialog(suffix: string): (element: UI5Element) => boolean {
    return (element: UI5Element) => element.getId().endsWith(`--${suffix}`);
}

function iSetTheKindOfTheSelectedStep(When: Common, kind: string): void {
    When.waitFor({
        id: "stepKind",
        viewName: "WorkflowDetail",
        success: function (element: UI5Element) {
            const select = element as Select;
            select.setSelectedKey(kind);
            select.fireChange({ selectedItem: select.getSelectedItem() ?? undefined });
        }
    });
}

/** The open error box carries `needle`; then it is dismissed. */
function iSeeAndCloseTheError(Then: Common, When: Common, needle: string, what: string): void {
    Then.waitFor({
        controlType: "sap.m.Dialog",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) {
            const dialog = element as Dialog;
            return dialog.getTitle() === "Error"
                && (dialog.getDomRef()?.textContent ?? "").indexOf(needle) !== -1;
        },
        success: function () {
            Opa5.assert.ok(true, what);
        },
        errorMessage: `No 'Error' dialog containing "${needle}" appeared`
    });
    When.waitFor({
        controlType: "sap.m.Button",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) {
            const button = element as Button;
            return button.getVisible() && (button.getParent() as Dialog | undefined)?.getTitle?.() === "Error";
        },
        actions: new Press()
    });
}

function iPressTheDialogButton(When: Common, suffix: string): void {
    When.waitFor({
        controlType: "sap.m.Button",
        searchOpenDialogs: true,
        matchers: inDialog(suffix),
        actions: new Press()
    });
}

/** Opens the row of the approvals table whose title cell is in row `row`. */
function iOpenTheApproval(When: Common, row: number): void {
    When.waitFor({
        id: "approvalsTable",
        viewName: "WorkflowRunDetail",
        check: function (element: UI5Element) { return !!(element as Table).getItems()[row]; },
        success: function (element: UI5Element) {
            ((element as Table).getItems()[row] as ColumnListItem).firePress();
        }
    });
}

function iSeeTheApprovalRow(Then: Common, row: number, status: string, what: string, extra?: (item: ColumnListItem) => void): void {
    Then.waitFor({
        id: "approvalsTable",
        viewName: "WorkflowRunDetail",
        check: function (element: UI5Element) {
            const item = (element as Table).getItems()[row] as ColumnListItem | undefined;
            return !!item && (item.getCells()[CELL_STATUS] as ObjectStatus).getText() === status;
        },
        success: function (element: UI5Element) {
            const item = (element as Table).getItems()[row] as ColumnListItem;
            Opa5.assert.ok(true, what);
            extra?.(item);
        },
        errorMessage: `Approval row ${row} never showed status ${status}`
    });
}

// --- the step editor ---

opaTest(
    "an approval step is added with a title and an expiry, checked before the save, and saved without an agent",
    function (Given: Common, When: Common, Then: Common) {
        Given.iStartTheApp(`workflows/${WORKFLOW_ID}`);

        // The editor opens on the fan-out step: Approval is not offered there.
        Then.waitFor({
            id: "stepKind",
            viewName: "WorkflowDetail",
            check: function (element: UI5Element) {
                return !!(element as Select).getBindingContext("workflow")?.getProperty("fan_out");
            },
            success: function (element: UI5Element) {
                const item = (element as Select).getItems().filter((i) => i.getKey() === "approval")[0];
                Opa5.assert.ok(item, "the kind list has Approval");
                Opa5.assert.strictEqual(item.getText(), "Approval", "worded from the i18n bundle");
                Opa5.assert.notOk(item.getEnabled(), "but not for the fan-out step");
            }
        });

        // A new main-line row after the fan-out step, switched to Approval.
        When.waitFor({ id: "addStepButton", viewName: "WorkflowDetail", actions: new Press() });
        Then.waitFor({
            id: "stepsTable",
            viewName: "WorkflowDetail",
            check: function (element: UI5Element) { return (element as Table).getItems().length === 5; },
            success: function () {
                Opa5.assert.ok(true, "the new row is added");
            }
        });
        iSetTheKindOfTheSelectedStep(When, "approval");
        Then.waitFor({
            id: "stepApprovalTitle",
            viewName: "WorkflowDetail",
            check: function (element: UI5Element) { return (element as Input).getVisible(); },
            success: function (element: UI5Element) {
                const input = element as Input;
                const model = input.getModel("workflow") as JSONModel;
                Opa5.assert.strictEqual(model.getProperty("/data/steps/4/kind"), "approval", "the row is an approval step");
                Opa5.assert.strictEqual(
                    model.getProperty("/data/steps/4/cfg/approval_hours"), 168, "the expiry starts at the server's default, a week"
                );
            }
        });
        Then.waitFor({
            id: "stepAgent",
            viewName: "WorkflowDetail",
            visible: false,
            check: function (element: UI5Element) { return !(element as Select).getVisible(); },
            success: function () {
                Opa5.assert.ok(true, "an approval step names no agent");
            }
        });

        // Edge whitespace is refused, as the server refuses it (never trimmed).
        When.waitFor({
            id: "stepApprovalTitle",
            viewName: "WorkflowDetail",
            actions: new EnterText({ text: " Send the reply?", clearTextFirst: true })
        });
        When.waitFor({ id: "saveWorkflowButton", viewName: "WorkflowDetail", actions: new Press() });
        iSeeAndCloseTheError(Then, When, "must not begin or end with whitespace", "a title with edge whitespace is refused in the UI");

        // An expiry past 30 days is refused with the rule, not the value.
        When.waitFor({
            id: "stepApprovalTitle",
            viewName: "WorkflowDetail",
            actions: new EnterText({ text: "Send the reply?", clearTextFirst: true })
        });
        When.waitFor({
            id: "stepApprovalHours",
            viewName: "WorkflowDetail",
            success: function (element: UI5Element) {
                (element.getModel("workflow") as JSONModel).setProperty("/data/steps/4/cfg/approval_hours", 800);
            }
        });
        When.waitFor({ id: "saveWorkflowButton", viewName: "WorkflowDetail", actions: new Press() });
        iSeeAndCloseTheError(Then, When, "from 1 to 720", "an expiry over 720 hours is refused in the UI");
        Then.waitFor({
            success: function () {
                Opa5.assert.strictEqual(
                    backend.requests.indexOf(`PUT workflows/${WORKFLOW_ID}`), -1, "nothing was sent"
                );
            }
        });

        When.waitFor({
            id: "stepApprovalHours",
            viewName: "WorkflowDetail",
            success: function (element: UI5Element) {
                (element.getModel("workflow") as JSONModel).setProperty("/data/steps/4/cfg/approval_hours", 48);
            }
        });
        // The list row says what the step is.
        Then.waitFor({
            id: "stepsTable",
            viewName: "WorkflowDetail",
            check: function (element: UI5Element) {
                const row = (element as Table).getItems()[4] as ColumnListItem;
                return (row.getCells()[3] as Text).getText(false) === "Send the reply?";
            },
            success: function () {
                Opa5.assert.ok(true, "the step list summarises the approval step by its title");
            }
        });
        When.waitFor({ id: "saveWorkflowButton", viewName: "WorkflowDetail", actions: new Press() });
        Then.waitFor({
            check: function () { return !!backend.bodies[`PUT workflows/${WORKFLOW_ID}`]; },
            success: function () {
                const sent = backend.bodies[`PUT workflows/${WORKFLOW_ID}`] as unknown as { steps: WorkflowStep[] };
                const approval = sent.steps.filter((s) => s.kind === "approval")[0];
                Opa5.assert.deepEqual(
                    approval,
                    {
                        branch_key: null, position: 2, agent_name: "", instructions: "",
                        fan_out: false, step_timeout_seconds: 600, kind: "approval",
                        config: { title: "Send the reply?", expires_after_hours: 48 }
                    },
                    "sent with exactly title and expiry, no agent, after the fan-out step on the main line"
                );
            }
        });

        Then.iStopTheApp();
    }
);

// --- the run detail ---

opaTest(
    "a waiting approval shows its text as plain text and is approved with a note checked by the server's rules",
    function (Given: Common, When: Common, Then: Common) {
        Given.iStartTheApp(`workflow-runs/${APPROVAL_RUN_ID}`);

        Then.waitFor({
            id: "runStatus",
            viewName: "WorkflowRunDetail",
            check: function (element: UI5Element) { return (element as ObjectStatus).getText() === "waiting"; },
            success: function (element: UI5Element) {
                Opa5.assert.strictEqual((element as ObjectStatus).getState(), "Information", "a waiting run is coloured as in flight");
            }
        });
        iSeeTheApprovalRow(Then, 0, "waiting", "the waiting approval is listed first", function (item) {
            Opa5.assert.strictEqual((item.getCells()[0] as Text).getText(false), "Send the reply to the customer?", "by its title");
            Opa5.assert.strictEqual((item.getCells()[CELL_KIND] as Text).getText(false), "Approval", "of kind Approval");
            Opa5.assert.strictEqual((item.getCells()[CELL_ITEM] as Text).getText(false), "Invoice 4711", "with its item");
            Opa5.assert.strictEqual((item.getCells()[CELL_DECIDED] as Text).getText(false), "", "not decided yet");
        });
        iSeeTheApprovalRow(Then, 1, "approved", "the earlier decision is listed too", function (item) {
            const decided = (item.getCells()[CELL_DECIDED] as Text).getText(false);
            Opa5.assert.ok(decided.indexOf("Other Admin (other-admin@example.com), ") === 0,
                `with who decided, name and user id: ${decided}`);
            Opa5.assert.ok(decided.length > "Other Admin (other-admin@example.com), ".length, "and when");
        });
        Then.waitFor({
            id: "runFlow",
            viewName: "WorkflowRunDetail",
            check: function (element: UI5Element) {
                const node = (element as ProcessFlow).getNodes().filter((n) => n.getNodeId() === "support-1")[0];
                return !!node && node.getState() === "Critical";
            },
            success: function () {
                Opa5.assert.ok(true, "the flow draws the waiting approval step as in flight");
            }
        });

        iOpenTheApproval(When, 0);
        Then.waitFor({
            controlType: "sap.m.TextArea",
            searchOpenDialogs: true,
            matchers: inDialog("approvalText"),
            success: function (elements: UI5Element[]) {
                const area = elements[0] as TextArea;
                Opa5.assert.strictEqual(area.getValue(), APPROVAL_TEXT, "the text, exactly as the server sent it");
                Opa5.assert.notOk(area.getEditable(), "read-only");
                const dialog = document.querySelector("[id$='--approvalDialog']");
                Opa5.assert.notOk(dialog?.querySelector("b, script"), "nothing of it was rendered as markup");
            }
        });
        Then.waitFor({
            controlType: "sap.m.Button",
            searchOpenDialogs: true,
            matchers: inDialog("approvalApprove"),
            success: function (elements: UI5Element[]) {
                const approve = elements[0] as Button;
                Opa5.assert.notStrictEqual(approve.getType(), "Emphasized", "Approve is no default action");
                const dialog = approve.getParent() as Dialog;
                Opa5.assert.ok(String(dialog.getInitialFocus()).endsWith("--approvalNote"), "the focus starts in the note");
            }
        });

        // A control character is refused before anything is sent. (Not a
        // carriage return: a browser's textarea turns that into a line feed.)
        When.waitFor({
            controlType: "sap.m.TextArea",
            searchOpenDialogs: true,
            matchers: inDialog("approvalNote"),
            success: function (elements: UI5Element[]) {
                const note = elements[0] as TextArea;
                (note.getModel("approval") as JSONModel).setProperty("/note", "Checked\u0007OK");
            }
        });
        iPressTheDialogButton(When, "approvalApprove");
        Then.waitFor({
            controlType: "sap.m.TextArea",
            searchOpenDialogs: true,
            matchers: inDialog("approvalNote"),
            check: function (elements: UI5Element[]) { return (elements[0] as TextArea).getValueState() === "Error"; },
            success: function (elements: UI5Element[]) {
                const note = elements[0] as TextArea;
                Opa5.assert.ok(note.getValueStateText().indexOf("control characters") !== -1, "the note says which rule");
                Opa5.assert.strictEqual(backend.workflowApprovals.lastDecision, undefined, "nothing was sent");
            }
        });

        When.waitFor({
            controlType: "sap.m.TextArea",
            searchOpenDialogs: true,
            matchers: inDialog("approvalNote"),
            actions: new EnterText({ text: "Checked with finance.", clearTextFirst: true })
        });
        iPressTheDialogButton(When, "approvalApprove");
        iSeeTheApprovalRow(Then, 0, "approved", "the run was reloaded after the decision", function (item) {
            Opa5.assert.ok(
                (item.getCells()[CELL_DECIDED] as Text).getText(false).indexOf("Tess Tester (tester@example.com), ") === 0,
                "decided by the signed-in admin"
            );
            Opa5.assert.deepEqual(
                backend.workflowApprovals.lastDecision,
                { decision: "approve", note: "Checked with finance." },
                "exactly decision and note were sent"
            );
        });
        Then.waitFor({
            id: "runStatus",
            viewName: "WorkflowRunDetail",
            check: function (element: UI5Element) { return (element as ObjectStatus).getText() === "success"; },
            success: function () {
                Opa5.assert.strictEqual(
                    backend.countRequests(`POST workflow-approvals/${WAITING_APPROVAL_ID}/decision`), 1,
                    "one decision call: the refused note never reached the server"
                );
            }
        });

        Then.iStopTheApp();
    }
);

opaTest(
    "a waiting approval is rejected without a note; a decided one opens read-only",
    function (Given: Common, When: Common, Then: Common) {
        Given.iStartTheApp(`workflow-runs/${APPROVAL_RUN_ID}`);

        iSeeTheApprovalRow(Then, 0, "waiting", "the approval waits");
        iSeeTheApprovalRow(Then, 2, "expired", "an approval nobody decided in time", function (item) {
            Opa5.assert.strictEqual((item.getCells()[CELL_ITEM] as Text).getText(false), "Main line", "on the main line");
            Opa5.assert.ok(
                (item.getCells()[CELL_DECIDED] as Text).getText(false).indexOf("Expired on ") === 0,
                "the Decided cell says when it expired"
            );
        });
        iOpenTheApproval(When, 0);
        iPressTheDialogButton(When, "approvalReject");
        iSeeTheApprovalRow(Then, 0, "rejected", "the rejection is shown after the reload", function () {
            Opa5.assert.deepEqual(backend.workflowApprovals.lastDecision, { decision: "reject" }, "no note key without a note");
        });
        Then.waitFor({
            id: "itemsList",
            viewName: "WorkflowRunDetail",
            check: function (element: UI5Element) {
                return (element.getModel("run") as JSONModel).getProperty("/items/0/status") === "rejected";
            },
            success: function () {
                Opa5.assert.ok(true, "the item stopped as rejected");
            }
        });

        // A decided approval: who decided and the note, no decision buttons.
        iOpenTheApproval(When, 1);
        Then.waitFor({
            controlType: "sap.m.Text",
            searchOpenDialogs: true,
            matchers: inDialog("approvalDecided"),
            success: function (elements: UI5Element[]) {
                const decided = (elements[0] as Text).getText(false);
                Opa5.assert.ok(decided.indexOf("Other Admin (other-admin@example.com), ") === 0,
                    `the dialog names the decider and the user id: ${decided}`);
            }
        });
        Then.waitFor({
            controlType: "sap.m.Text",
            searchOpenDialogs: true,
            matchers: inDialog("approvalDecidedNote"),
            success: function (elements: UI5Element[]) {
                Opa5.assert.strictEqual((elements[0] as Text).getText(false), "Fine.", "the decider's note");
            }
        });
        Then.waitFor({
            controlType: "sap.m.Dialog",
            searchOpenDialogs: true,
            matchers: inDialog("approvalDialog"),
            success: function (elements: UI5Element[]) {
                // An invisible button is not rendered, so it is read off the dialog.
                const shown = (elements[0] as Dialog).getButtons()
                    .filter((b) => b.getVisible()).map((b) => b.getId().split("--").pop());
                Opa5.assert.deepEqual(shown, ["approvalClose"], "no Approve or Reject on a decided approval");
            }
        });
        iPressTheDialogButton(When, "approvalClose");

        Then.iStopTheApp();
    }
);

opaTest(
    "a decision that lost the race shows the server's text and reloads the run",
    function (Given: Common, When: Common, Then: Common) {
        Given.iStartTheApp(`workflow-runs/${APPROVAL_RUN_ID}`);

        iSeeTheApprovalRow(Then, 0, "waiting", "the approval waits");
        When.waitFor({
            success: function () {
                // Another admin decides between the page's read and this one's click.
                backend.workflowApprovals.conflictNext = true;
            }
        });
        iOpenTheApproval(When, 0);
        iPressTheDialogButton(When, "approvalApprove");
        iSeeAndCloseTheError(Then, When, "This approval was already decided.", "the server's 409 text is shown");
        iSeeTheApprovalRow(Then, 0, "approved", "the run was reloaded: the other admin's decision", function (item) {
            Opa5.assert.ok(
                (item.getCells()[CELL_DECIDED] as Text).getText(false).indexOf("other-admin@example.com") === 0,
                "decided by the other admin"
            );
        });
        // The dialog is a dependent of the view: found by its id even closed.
        Then.waitFor({
            id: "approvalDialog",
            viewName: "WorkflowRunDetail",
            visible: false,
            success: function (element: UI5Element) {
                Opa5.assert.notOk((element as Dialog).isOpen(), "the approval dialog was closed");
            }
        });

        Then.iStopTheApp();
    }
);

// --- input steps ---

/** The buttons the open dialog shows, by the tail of their ids. An invisible
 * button is not rendered, so they are read off the dialog. */
function iSeeTheDialogButtons(Then: Common, expected: string[], what: string): void {
    Then.waitFor({
        controlType: "sap.m.Dialog",
        searchOpenDialogs: true,
        matchers: inDialog("approvalDialog"),
        success: function (elements: UI5Element[]) {
            const shown = (elements[0] as Dialog).getButtons()
                .filter((b) => b.getVisible()).map((b) => b.getId().split("--").pop());
            Opa5.assert.deepEqual(shown, expected, what);
        }
    });
}

function iSetTheAnswer(When: Common, answer: string): void {
    When.waitFor({
        controlType: "sap.m.TextArea",
        searchOpenDialogs: true,
        matchers: inDialog("approvalAnswer"),
        success: function (elements: UI5Element[]) {
            ((elements[0] as TextArea).getModel("approval") as JSONModel).setProperty("/answer", answer);
        }
    });
}

function iSeeTheAnswerRefused(Then: Common, needle: string, what: string): void {
    Then.waitFor({
        controlType: "sap.m.TextArea",
        searchOpenDialogs: true,
        matchers: inDialog("approvalAnswer"),
        check: function (elements: UI5Element[]) {
            const area = elements[0] as TextArea;
            return area.getValueState() === "Error" && area.getValueStateText().indexOf(needle) !== -1;
        },
        success: function () {
            Opa5.assert.ok(true, what);
            Opa5.assert.strictEqual(backend.workflowApprovals.lastDecision, undefined, "nothing was sent");
        },
        errorMessage: `The answer never said "${needle}"`
    });
}

opaTest(
    "an input step is added with a title, a question and an expiry, checked before the save, and sent with exactly those",
    function (Given: Common, When: Common, Then: Common) {
        Given.iStartTheApp(`workflows/${WORKFLOW_ID}`);

        Then.waitFor({
            id: "stepKind",
            viewName: "WorkflowDetail",
            check: function (element: UI5Element) {
                return !!(element as Select).getBindingContext("workflow")?.getProperty("fan_out");
            },
            success: function (element: UI5Element) {
                const item = (element as Select).getItems().filter((i) => i.getKey() === "input")[0];
                Opa5.assert.ok(item, "the kind list has Input");
                Opa5.assert.strictEqual(item.getText(), "Input", "worded from the i18n bundle");
                Opa5.assert.notOk(item.getEnabled(), "but not for the fan-out step");
            }
        });

        When.waitFor({ id: "addStepButton", viewName: "WorkflowDetail", actions: new Press() });
        Then.waitFor({
            id: "stepsTable",
            viewName: "WorkflowDetail",
            check: function (element: UI5Element) { return (element as Table).getItems().length === 5; },
            success: function () {
                Opa5.assert.ok(true, "the new row is added");
            }
        });
        iSetTheKindOfTheSelectedStep(When, "input");
        Then.waitFor({
            id: "stepInputQuestion",
            viewName: "WorkflowDetail",
            check: function (element: UI5Element) { return (element as TextArea).getVisible(); },
            success: function (element: UI5Element) {
                const model = element.getModel("workflow") as JSONModel;
                Opa5.assert.strictEqual(model.getProperty("/data/steps/4/kind"), "input", "the row is an input step");
                Opa5.assert.strictEqual(model.getProperty("/data/steps/4/cfg/input_hours"), 168, "the expiry starts at a week");
                Opa5.assert.strictEqual(model.getProperty("/data/steps/4/agent_name"), "", "an input step names no agent");
            }
        });

        When.waitFor({
            id: "stepInputTitle",
            viewName: "WorkflowDetail",
            actions: new EnterText({ text: "Delivery date", clearTextFirst: true })
        });
        // A trailing line feed is refused, as the server refuses it (never trimmed).
        When.waitFor({
            id: "stepInputQuestion",
            viewName: "WorkflowDetail",
            success: function (element: UI5Element) {
                (element.getModel("workflow") as JSONModel).setProperty("/data/steps/4/cfg/input_question", "By when?\n");
            }
        });
        When.waitFor({ id: "saveWorkflowButton", viewName: "WorkflowDetail", actions: new Press() });
        iSeeAndCloseTheError(Then, When, "question must not begin or end with whitespace", "a question with edge whitespace is refused in the UI");
        Then.waitFor({
            success: function () {
                Opa5.assert.strictEqual(backend.requests.indexOf(`PUT workflows/${WORKFLOW_ID}`), -1, "nothing was sent");
            }
        });

        When.waitFor({
            id: "stepInputQuestion",
            viewName: "WorkflowDetail",
            success: function (element: UI5Element) {
                const model = element.getModel("workflow") as JSONModel;
                model.setProperty("/data/steps/4/cfg/input_question", "By when must the parts be delivered?\n\tA date.");
                model.setProperty("/data/steps/4/cfg/input_hours", 72);
            }
        });
        Then.waitFor({
            id: "stepsTable",
            viewName: "WorkflowDetail",
            check: function (element: UI5Element) {
                const row = (element as Table).getItems()[4] as ColumnListItem;
                return (row.getCells()[3] as Text).getText(false) === "Delivery date";
            },
            success: function () {
                Opa5.assert.ok(true, "the step list summarises the input step by its title");
            }
        });
        When.waitFor({ id: "saveWorkflowButton", viewName: "WorkflowDetail", actions: new Press() });
        Then.waitFor({
            check: function () { return !!backend.bodies[`PUT workflows/${WORKFLOW_ID}`]; },
            success: function () {
                const sent = backend.bodies[`PUT workflows/${WORKFLOW_ID}`] as unknown as { steps: WorkflowStep[] };
                const input = sent.steps.filter((s) => s.kind === "input")[0];
                Opa5.assert.deepEqual(
                    input,
                    {
                        branch_key: null, position: 2, agent_name: "", instructions: "",
                        fan_out: false, step_timeout_seconds: 600, kind: "input",
                        config: {
                            title: "Delivery date",
                            question: "By when must the parts be delivered?\n\tA date.",
                            expires_after_hours: 72
                        }
                    },
                    "sent with exactly title, question and expiry, the question as typed"
                );
            }
        });

        Then.iStopTheApp();
    }
);

opaTest(
    "a waiting input shows its question and is answered with an answer checked by the server's rules",
    function (Given: Common, When: Common, Then: Common) {
        Given.iStartTheApp(`workflow-runs/${INPUT_RUN_ID}`);

        iSeeTheApprovalRow(Then, 0, "waiting", "the waiting input is listed, its status as before", function (item) {
            Opa5.assert.strictEqual((item.getCells()[0] as Text).getText(false), "Delivery date", "by its title");
            Opa5.assert.strictEqual((item.getCells()[CELL_KIND] as Text).getText(false), "Input", "of kind Input");
            Opa5.assert.strictEqual((item.getCells()[CELL_ITEM] as Text).getText(false), "Order 4711", "with its item");
        });
        iSeeTheApprovalRow(Then, 1, "Answered", "the answered input on the main line reads Answered", function (item) {
            Opa5.assert.strictEqual((item.getCells()[CELL_KIND] as Text).getText(false), "Input");
            Opa5.assert.strictEqual((item.getCells()[CELL_ITEM] as Text).getText(false), "Main line");
        });

        iOpenTheApproval(When, 0);
        Then.waitFor({
            controlType: "sap.m.TextArea",
            searchOpenDialogs: true,
            matchers: inDialog("approvalText"),
            success: function (elements: UI5Element[]) {
                const area = elements[0] as TextArea;
                Opa5.assert.strictEqual(area.getValue(), INPUT_TEXT, "the question and what the step received, as sent");
                Opa5.assert.strictEqual(area.getValue().indexOf(INPUT_QUESTION), 0, "the question first");
                Opa5.assert.notOk(area.getEditable(), "read-only");
                const dialog = document.querySelector("[id$='--approvalDialog']");
                Opa5.assert.notOk(dialog?.querySelector("b"), "nothing of it was rendered as markup");
            }
        });
        Then.waitFor({
            controlType: "sap.m.Text",
            searchOpenDialogs: true,
            matchers: inDialog("approvalKind"),
            success: function (elements: UI5Element[]) {
                Opa5.assert.strictEqual((elements[0] as Text).getText(false), "Input", "the dialog names the kind");
            }
        });
        iSeeTheDialogButtons(Then, ["inputSendAnswer", "inputDecline", "approvalClose"], "Send answer and Decline in place of Approve and Reject");
        Then.waitFor({
            controlType: "sap.m.Button",
            searchOpenDialogs: true,
            matchers: inDialog("inputSendAnswer"),
            success: function (elements: UI5Element[]) {
                const send = elements[0] as Button;
                Opa5.assert.notStrictEqual(send.getType(), "Emphasized", "Send answer is no default action");
                Opa5.assert.ok(String((send.getParent() as Dialog).getInitialFocus()).endsWith("--approvalAnswer"),
                    "the focus starts in the answer");
            }
        });

        iPressTheDialogButton(When, "inputSendAnswer");
        iSeeTheAnswerRefused(Then, "Write an answer", "an empty answer is refused before anything is sent");
        iSetTheAnswer(When, "2027-01-04 ");
        iPressTheDialogButton(When, "inputSendAnswer");
        iSeeTheAnswerRefused(Then, "must not begin or end", "a trailing space is refused, never trimmed");

        When.waitFor({
            controlType: "sap.m.TextArea",
            searchOpenDialogs: true,
            matchers: inDialog("approvalAnswer"),
            actions: new EnterText({ text: "2027-01-04", clearTextFirst: true })
        });
        iPressTheDialogButton(When, "inputSendAnswer");
        iSeeTheApprovalRow(Then, 0, "Answered", "the run was reloaded after the answer", function (item) {
            Opa5.assert.ok(
                (item.getCells()[CELL_DECIDED] as Text).getText(false).indexOf("Tess Tester (tester@example.com), ") === 0,
                "answered by the signed-in admin"
            );
            Opa5.assert.deepEqual(
                backend.workflowApprovals.lastDecision, { decision: "answer", answer: "2027-01-04" },
                "exactly decision and answer were sent"
            );
            Opa5.assert.strictEqual(
                backend.countRequests(`POST workflow-approvals/${WAITING_INPUT_ID}/decision`), 1,
                "one decision call: the refused answers never reached the server"
            );
        });
        Then.waitFor({
            id: "runStatus",
            viewName: "WorkflowRunDetail",
            check: function (element: UI5Element) { return (element as ObjectStatus).getText() === "success"; },
            success: function () {
                Opa5.assert.ok(true, "the run went on");
            }
        });

        Then.iStopTheApp();
    }
);

opaTest(
    "a waiting input is declined; an answered one opens read-only with its answer and note",
    function (Given: Common, When: Common, Then: Common) {
        Given.iStartTheApp(`workflow-runs/${INPUT_RUN_ID}`);

        iSeeTheApprovalRow(Then, 0, "waiting", "the input waits");
        iOpenTheApproval(When, 0);
        iPressTheDialogButton(When, "inputDecline");
        iSeeTheApprovalRow(Then, 0, "Declined", "the decline is shown after the reload as Declined", function () {
            Opa5.assert.deepEqual(backend.workflowApprovals.lastDecision, { decision: "reject" }, "a decline is reject, no answer key");
        });

        iOpenTheApproval(When, 1);
        Then.waitFor({
            controlType: "sap.m.Text",
            searchOpenDialogs: true,
            matchers: inDialog("approvalDecidedAnswer"),
            success: function (elements: UI5Element[]) {
                Opa5.assert.strictEqual((elements[0] as Text).getText(false), "CC-4711\nplant Gent", "the answer, as given");
            }
        });
        Then.waitFor({
            controlType: "sap.m.Text",
            searchOpenDialogs: true,
            matchers: inDialog("approvalDecidedNote"),
            success: function (elements: UI5Element[]) {
                Opa5.assert.strictEqual((elements[0] as Text).getText(false), "From finance.", "and the note");
            }
        });
        Then.waitFor({
            controlType: "sap.m.ObjectStatus",
            searchOpenDialogs: true,
            matchers: inDialog("approvalStatus"),
            success: function (elements: UI5Element[]) {
                Opa5.assert.strictEqual((elements[0] as ObjectStatus).getText(), "Answered", "the dialog says Answered");
            }
        });
        iSeeTheDialogButtons(Then, ["approvalClose"], "no decision buttons on an answered input");
        iPressTheDialogButton(When, "approvalClose");

        Then.iStopTheApp();
    }
);

opaTest(
    "an answer that lost the race shows the server's text for an input and reloads the run",
    function (Given: Common, When: Common, Then: Common) {
        Given.iStartTheApp(`workflow-runs/${INPUT_RUN_ID}`);

        iSeeTheApprovalRow(Then, 0, "waiting", "the input waits");
        When.waitFor({
            success: function () {
                backend.workflowApprovals.conflictNext = true;
            }
        });
        iOpenTheApproval(When, 0);
        iSetTheAnswer(When, "2027-01-04");
        iPressTheDialogButton(When, "inputSendAnswer");
        iSeeAndCloseTheError(Then, When, "This request was already answered or declined.", "the server's 409 text for an input is shown");
        iSeeTheApprovalRow(Then, 0, "Answered", "the run was reloaded: the other person's answer", function (item) {
            Opa5.assert.ok(
                (item.getCells()[CELL_DECIDED] as Text).getText(false).indexOf("other-admin@example.com") === 0,
                "answered by the other person"
            );
        });

        Then.iStopTheApp();
    }
);
