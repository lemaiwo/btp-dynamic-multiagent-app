import { ValueState } from "sap/ui/core/library";
import { isLiveStatus } from "./autoRefresh";
import { multilineProblem } from "./workflowStepRules";
import type { WorkflowItemRun } from "../service/types";
import type {
    WorkflowApproval, WorkflowApprovalDecision, WorkflowApprovalDecisionBody, WorkflowApprovalKind,
    WorkflowApprovalStatus
} from "../service/workflowApprovalTypes";

/**
 * The approvals of a workflow run, as the run detail shows and decides them.
 *
 * The note rules mirror `check_note` in agents/workflow_approvals.py and add
 * none: at most 2,000 characters (code points, as Python counts them), no
 * control character other than a line feed or a tab, no lone surrogate. An
 * empty note is no note. An input step's answer follows `check_answer` of
 * agents/step_input.py. Pure, so it is unit-testable without a view.
 */

/** The longest note the server stores. */
export const NOTE_MAX = 2000;

/** The i18n key of what is wrong with `note`, "" when the server would take it. */
export type NoteProblem = "" | "approvalNoteTooLong" | "approvalNoteControl";

export function noteProblem(note: string | null | undefined): NoteProblem {
    const text = note ?? "";
    const chars = Array.from(text);
    if (chars.length > NOTE_MAX) {
        return "approvalNoteTooLong";
    }
    const refused = chars.some((ch) =>
        /\p{Cs}/u.test(ch) || (/\p{Cc}/u.test(ch) && ch !== "\n" && ch !== "\t"));
    return refused ? "approvalNoteControl" : "";
}

/** The longest answer the server stores (`ANSWER_MAX`). */
export const ANSWER_MAX = 20000;

/** The i18n key of what is wrong with an input step's answer, "" when the
 * server would take it: `check_answer` of agents/step_input.py, in its
 * order (present, length, edges, characters). */
export type AnswerProblem = "" | "inputAnswerRequired" | "inputAnswerTooLong" | "inputAnswerEdge" | "inputAnswerControl";

export function answerProblem(answer: string | null | undefined): AnswerProblem {
    const text = answer ?? "";
    if (text === "") {
        return "inputAnswerRequired";
    }
    if (Array.from(text).length > ANSWER_MAX) {
        return "inputAnswerTooLong";
    }
    const problem = multilineProblem(text);
    return problem === "edge" ? "inputAnswerEdge" : problem === "control" ? "inputAnswerControl" : "";
}

/** The decision route's body: exactly `decision`, plus `note` when one was
 * written, plus `answer` with the decision `answer` only. Note and answer go
 * as typed: the server stores them as given. */
export function decisionBody(
    decision: WorkflowApprovalDecision, note: string | null | undefined, answer?: string | null
): WorkflowApprovalDecisionBody {
    const text = note ?? "";
    const body: WorkflowApprovalDecisionBody = text === "" ? { decision } : { decision, note: text };
    if (decision === "answer") {
        body.answer = answer ?? "";
    }
    return body;
}

/** Whether the item is an input step's (a question to answer); one without
 * a kind is an approval. */
export function isInput(approval: Pick<WorkflowApproval, "kind"> | null | undefined): boolean {
    return !!approval && approval.kind === "input";
}

/** The i18n key of the item's kind, for the Kind column. */
export function kindTextKey(kind: WorkflowApprovalKind | string | null | undefined): "approvalKindInput" | "approvalKindApproval" {
    return kind === "input" ? "approvalKindInput" : "approvalKindApproval";
}

const APPROVAL_STATES: Record<WorkflowApprovalStatus, ValueState> = {
    // Somebody has to act: the same colour as a run in flight.
    waiting: ValueState.Information,
    approved: ValueState.Success,
    // A decision, not a failure: the item stopped on purpose.
    rejected: ValueState.Warning,
    // Nobody decided in time; the item stopped as if rejected.
    expired: ValueState.Warning
};

export function approvalStatusState(status: string | null | undefined): ValueState {
    return APPROVAL_STATES[status as WorkflowApprovalStatus] ?? ValueState.None;
}

/** Only a waiting approval takes a decision. */
export function canDecide(approval: Pick<WorkflowApproval, "status"> | null | undefined): boolean {
    return !!approval && approval.status === "waiting";
}

/**
 * The item an approval belongs to: its title (else its key) from the run's
 * items, else the title the approval list carries; `null` for a main-line
 * approval (no item), which the view words as "Main line".
 */
export function itemLabel(
    approval: Pick<WorkflowApproval, "item_run_id" | "item_title">,
    items: Pick<WorkflowItemRun, "id" | "title" | "item_key">[]
): string | null {
    if (!approval.item_run_id) {
        return null;
    }
    const item = items.find((i) => i.id === approval.item_run_id);
    if (item) {
        return item.title || item.item_key;
    }
    return approval.item_title || "";
}

/**
 * Whether the run detail keeps polling: a run in flight, or a waiting run
 * whose approved continuation is still running (the run stays `waiting`
 * until the continuation settles it).
 */
export function isRunLive(
    status: string | null | undefined,
    approvals: Pick<WorkflowApproval, "resume_status">[] | null | undefined
): boolean {
    if (isLiveStatus(status)) {
        return true;
    }
    return (approvals ?? []).some((a) => a.resume_status === "running");
}

/** The "Decided" line of an approval: an i18n key and what fills it.
 * `name` is the decider's name when one is stored, else null. */
export type DecidedText =
    | { key: "approvalDecidedBy"; by: string; name: string | null; at: string | null }
    | { key: "approvalExpiredOn"; at: string | null };

/**
 * Who decided and when; for an expired approval, which nobody decided, when
 * it expired (`decided_at`, which the server stamps at expiry, else
 * `expires_at`). `null` while it waits.
 */
export function decidedText(
    approval: Pick<WorkflowApproval, "status" | "decided_by" | "decided_by_name" | "decided_at" | "expires_at">
): DecidedText | null {
    if (approval.decided_by) {
        const name = typeof approval.decided_by_name === "string" ? approval.decided_by_name.trim() : "";
        return { key: "approvalDecidedBy", by: approval.decided_by, name: name || null, at: approval.decided_at };
    }
    if (approval.status === "expired") {
        return { key: "approvalExpiredOn", at: approval.decided_at ?? approval.expires_at ?? null };
    }
    return null;
}

/** Who decided as shown: "Name (user id)" when a name is stored, else the
 * user id alone. Text only, never markup. */
export function deciderText(
    by: string, name: string | null, text: (key: string, args?: string[]) => string
): string {
    return name ? text("approvalDeciderNamed", [name, by]) : by;
}

/**
 * The i18n key of an item's status where its kind words it differently: an
 * input item that was answered (`approved`) reads "Answered", one that was
 * declined (`rejected`) "Declined", as the inbox says. `null` for every
 * other case, which shows the status as it is (waiting, expired, and every
 * status of an approval item).
 */
export function statusTextKey(
    status: string | null | undefined, kind: WorkflowApprovalKind | string | null | undefined
): "approvalStatusAnswered" | "approvalStatusDeclined" | null {
    if (kind !== "input") {
        return null;
    }
    if (status === "approved") {
        return "approvalStatusAnswered";
    }
    return status === "rejected" ? "approvalStatusDeclined" : null;
}
