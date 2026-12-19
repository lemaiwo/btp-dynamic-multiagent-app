import JSONModel from "sap/ui/model/json/JSONModel";
import Fragment from "sap/ui/core/Fragment";
import MessageToast from "sap/m/MessageToast";
import { ValueState } from "sap/ui/core/library";
import ErrorHandler from "../../service/ErrorHandler";
import { AdminError } from "../../service/AdminService";
import formatter from "../../model/formatter";
import {
    answerProblem, approvalStatusState, canDecide, decisionBody, isInput, kindTextKey, noteProblem, statusTextKey
} from "../../model/workflowApprovals";
import type AdminService from "../../service/AdminService";
import type View from "sap/ui/core/mvc/View";
import type Dialog from "sap/m/Dialog";
import type Control from "sap/ui/core/Control";
import type { WorkflowApprovalDecision } from "../../service/workflowApprovalTypes";

/** What the dialog needs from the run detail that opens it. */
export interface ApprovalDialogContext {
    service: AdminService;
    text: (key: string, args?: (string | number)[]) => string;
    /** How the run detail names the approval's item ("Main line" for none). */
    itemText: string;
    /** "Decided by ..." as the run detail words it. */
    decidedText: string;
    /** Called once the dialog has closed (or could not open), with what
     * became of it. A callback, not a promise: OPA's auto-wait counts a
     * pending promise as work in progress, and this one would be pending for
     * as long as the dialog is open. */
    onDone: (outcome: ApprovalOutcome) => void;
}

/**
 * What became of the dialog: a decision was recorded, the server refused it
 * because the approval was decided or expired meanwhile (409) or is gone
 * (404), or it was closed without one. The run detail reloads the run after
 * the first two: either way the run has changed.
 */
export type ApprovalOutcome = "decided" | "stale" | "closed";

/**
 * The dialog of one workflow approval on the run detail: the text the
 * approver reads (fetched with `GET workflow-approvals/{id}`, plain text in
 * a read-only TextArea), a note, and separate Approve and Reject buttons
 * (only while the approval waits). An input step's item (`kind` `input`)
 * shows its text (the question, then what the step received), an answer
 * and the buttons Send answer and Decline in their place; once decided it
 * shows the answer read-only. The answer is checked like the note. The note is checked by the server's
 * rules before anything is sent; a 409 shows the server's own text through
 * ErrorHandler (a MessageBox) and closes the dialog, any other refusal keeps
 * it open.
 *
 * A plain class, not a controller: it is the controller object of its
 * fragment only (the pattern of controller/dataCatalog/LinkDialog.ts).
 */
export default class ApprovalDialog {

    private dialog?: Dialog;
    private readonly model = new JSONModel();
    private context!: ApprovalDialogContext;
    private approvalId = "";
    private viewId = "";
    private outcome: ApprovalOutcome = "closed";

    /** Fragment formatters (the fragment's controller is this object). */
    public statusState = approvalStatusState;
    public timestamp = formatter.timestamp;

    /** The status as the run detail words it: "Answered" / "Declined" for
     * a decided input item, else the status as it is. */
    public statusText(status: string | null | undefined, kind: string | null | undefined): string {
        const key = statusTextKey(status, kind);
        return key ? this.context.text(key) : (status ?? "");
    }

    /** Opens the approval `id`; `context.onDone` hears once the dialog has
     * closed. A read that fails is reported and ends without a dialog. */
    public async open(view: View, id: string, context: ApprovalDialogContext): Promise<void> {
        this.context = context;
        this.viewId = view.getId();
        this.approvalId = id;
        this.outcome = "closed";
        let approval;
        try {
            approval = await context.service.getWorkflowApproval(id);
        } catch (error) {
            ErrorHandler.handle(error, context.text("approvalLoadFailed"));
            context.onDone((error instanceof AdminError && error.status === 404) ? "stale" : "closed");
            return;
        }
        const input = isInput(approval);
        this.model.setData({
            data: approval,
            isInput: input,
            kindText: context.text(kindTextKey(approval.kind)),
            textLabel: context.text(input ? "inputDialogText" : "approvalDialogText"),
            notePlaceholder: context.text(input ? "inputDialogNotePlaceholder" : "approvalDialogNotePlaceholder"),
            itemText: context.itemText,
            decidedText: context.decidedText,
            canDecide: canDecide(approval),
            answer: "",
            answerState: ValueState.None,
            answerStateText: "",
            note: "",
            noteState: ValueState.None,
            noteStateText: "",
            busy: false
        });
        if (!this.dialog) {
            this.dialog = await Fragment.load({
                id: view.getId(), name: "com.agent.admin.fragment.WorkflowApprovalDialog", controller: this
            }) as Dialog;
            view.addDependent(this.dialog);
            this.dialog.setModel(this.model, "approval");
            // Escape is Close, which waits while a decision is on its way.
            this.dialog.setEscapeHandler((escape: { resolve: Function; reject: Function }) => {
                escape.reject();
                this.onClose();
            });
            this.dialog.attachAfterClose(() => {
                this.context.onDone(this.outcome);
            });
        }
        const focus = !canDecide(approval) ? "approvalClose" : input ? "approvalAnswer" : "approvalNote";
        this.dialog.setInitialFocus(`${view.getId()}--${focus}`);
        this.dialog.open();
    }

    public onNoteChange(): void {
        this.model.setProperty("/noteState", ValueState.None);
        this.model.setProperty("/noteStateText", "");
    }

    public onAnswerChange(): void {
        this.model.setProperty("/answerState", ValueState.None);
        this.model.setProperty("/answerStateText", "");
    }

    /** An input step: send the answer. */
    public onAnswer(): void {
        void this.decide("answer");
    }

    public onApprove(): void {
        void this.decide("approve");
    }

    public onReject(): void {
        void this.decide("reject");
    }

    public onClose(): void {
        if (!this.model.getProperty("/busy")) {
            this.dialog?.close();
        }
    }

    private static toastKey(decision: WorkflowApprovalDecision, input: boolean): string {
        if (decision === "answer") {
            return "inputAnsweredToast";
        }
        if (decision === "approve") {
            return "approvalApprovedToast";
        }
        return input ? "inputDeclinedToast" : "approvalRejectedToast";
    }

    private async decide(decision: WorkflowApprovalDecision): Promise<void> {
        if (this.model.getProperty("/busy")) {
            return;
        }
        const answer = String(this.model.getProperty("/answer") ?? "");
        const answerRefused = decision === "answer" ? answerProblem(answer) : "";
        if (answerRefused) {
            this.model.setProperty("/answerState", ValueState.Error);
            this.model.setProperty("/answerStateText", this.context.text(answerRefused));
            (Fragment.byId(this.viewId, "approvalAnswer") as Control | undefined)?.focus();
            return;
        }
        const note = String(this.model.getProperty("/note") ?? "");
        const problem = noteProblem(note);
        if (problem) {
            this.model.setProperty("/noteState", ValueState.Error);
            this.model.setProperty("/noteStateText", this.context.text(problem));
            (Fragment.byId(this.viewId, "approvalNote") as Control | undefined)?.focus();
            return;
        }
        this.model.setProperty("/busy", true);
        try {
            await this.context.service.decideWorkflowApproval(this.approvalId, decisionBody(decision, note, answer));
            this.outcome = "decided";
            this.model.setProperty("/busy", false);
            MessageToast.show(this.context.text(ApprovalDialog.toastKey(decision, !!this.model.getProperty("/isInput"))));
            this.dialog?.close();
        } catch (error) {
            this.model.setProperty("/busy", false);
            // The server's own text (`This approval was already decided.`,
            // `This approval has expired.`, `Approval not found`) as a
            // MessageBox; the run is reloaded once the dialog is closed.
            ErrorHandler.handle(error, this.context.text("approvalDecideFailed"));
            if (error instanceof AdminError && (error.status === 409 || error.status === 404)) {
                this.outcome = "stale";
                this.dialog?.close();
            }
        }
    }
}
