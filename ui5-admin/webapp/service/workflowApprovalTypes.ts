/**
 * The wire shapes of the workflow approval routes (`agents/workflow_approval_routes.py`):
 * `GET workflow-approvals?status=`, `GET workflow-approvals/{id}`,
 * `POST workflow-approvals/{id}/decision`, and the `approvals` of
 * `GET workflow-runs/{run_id}`.
 */

/** `waiting` until somebody decides; `expired` when nobody did in time. */
export type WorkflowApprovalStatus = "waiting" | "approved" | "rejected" | "expired";

/** What the status filter of `GET workflow-approvals` accepts. */
export type WorkflowApprovalFilter = WorkflowApprovalStatus | "all";

/** The decisions the route takes: an approval step takes `approve` or
 * `reject`, an input step `answer` (with the answer) or `reject` (decline). */
export type WorkflowApprovalDecision = "approve" | "reject" | "answer";

/** What waits: an approval step (approve / reject) or an input step (a
 * question a person answers or declines). */
export type WorkflowApprovalKind = "approval" | "input";

/**
 * One pause of a workflow run for a person (step kind `approval`).
 *
 * The run detail answers it without `workflow_name`, `item_title`, `text`
 * and `note`; the list adds the two names; the single GET and the decision
 * answer add `text` and `note`. Timestamps are ISO 8601, aware UTC.
 */
export interface WorkflowApproval {
    id: string;
    workflow_run_id: string;
    workflow_id: number;
    /** null: an approval on the main line, before the fan-out step. */
    item_run_id: string | null;
    step_run_id: string;
    /** null on the main line and in the join. */
    branch_key: string | null;
    position: number;
    /** `approval` or `input`; an answer of a version before the input step
     * carries none and is an approval. */
    kind?: WorkflowApprovalKind;
    /** The step's configured title, one line. */
    title: string;
    status: WorkflowApprovalStatus;
    /** The continuation after an approve: running, then finished. */
    resume_status: "running" | "finished" | null;
    /** The principal who decided; null while waiting and for `expired`. */
    decided_by: string | null;
    /** The decider's name, from their token at decision time (2.63.0); null
     * when none was given, for `expired` and for rows decided before. */
    decided_by_name?: string | null;
    decided_at: string | null;
    /** "Waiting since". */
    created_at: string;
    expires_at: string | null;
    workflow_name?: string | null;
    item_title?: string | null;
    /** What the approver reads: model and SAP output, shown as plain text
     * only, never as HTML. */
    text?: string | null;
    note?: string | null;
    /** An input step's answer once answered (single GET and decision answer
     * only); plain text, never HTML. */
    answer?: string | null;
}

/** The body of `POST workflow-approvals/{id}/decision`: exactly these keys,
 * `note` left out when there is none, `answer` only with the decision
 * `answer`. */
export interface WorkflowApprovalDecisionBody {
    decision: WorkflowApprovalDecision;
    note?: string;
    answer?: string;
}
