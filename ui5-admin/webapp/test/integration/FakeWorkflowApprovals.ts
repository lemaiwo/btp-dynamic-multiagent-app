import type { WorkflowRunDetail } from "com/agent/admin/service/types";
import type { WorkflowApproval } from "com/agent/admin/service/workflowApprovalTypes";
import { answerProblem } from "com/agent/admin/model/workflowApprovals";

type Json = (body: unknown, status?: number, headers?: Record<string, string>) => Promise<Response>;

/** The run of the approval journeys: answered by its detail route only, never
 * listed in `GET workflow-runs`, so the other run journeys see the two runs
 * they always did. */
export const APPROVAL_RUN_ID = "wf-run-appr";
export const WAITING_APPROVAL_ID = "0f3c2a5e-1b7d-4c1e-9a77-2f1d4b9e8c01";
export const DECIDED_APPROVAL_ID = "1a2b3c4d-0000-4c1e-9a77-2f1d4b9e8c02";
export const EXPIRED_APPROVAL_ID = "2b3c4d5e-0000-4c1e-9a77-2f1d4b9e8c03";

/** What the approver reads: model output that looks like markup, so a
 * journey can tell plain text from HTML. */
export const APPROVAL_TEXT = "## From btp-agent\n<b>Draft</b> reply: we refund 120 EUR.\n<script>alert(1)</script>";

/** The run of the input journeys: its first main-line step asked a question
 * (answered), then the fan-out step listed one item, which waits at an input
 * step of its branch. */
export const INPUT_RUN_ID = "wf-run-input";
export const WAITING_INPUT_ID = "3c4d5e6f-0000-4c1e-9a77-2f1d4b9e8c04";
export const ANSWERED_INPUT_ID = "4d5e6f70-0000-4c1e-9a77-2f1d4b9e8c05";
/** What the person reads: the question, then what the step received. */
export const INPUT_TEXT = "By when must the parts be delivered?\nGive a date.\n\n## From btp-agent\n<b>Order</b> 4711 needs 3 pumps.";
export const INPUT_QUESTION = "By when must the parts be delivered?\nGive a date.";

const DECISION_KEYS = ["decision", "note", "answer"];

/** The server's answer texts (agents/step_input.py `check_answer`), by the
 * reason `answerProblem` gives. */
const ANSWER_TEXTS: Record<string, string> = {
    inputAnswerRequired: "answer: must be 1 to 20,000 characters",
    inputAnswerTooLong: "answer: must be 1 to 20,000 characters",
    inputAnswerEdge: "answer: must not begin or end with whitespace",
    inputAnswerControl: "answer: must not hold control or format characters other than line feeds and tabs"
};

/**
 * The workflow approval routes of the fake backend (`agents/workflow_approval_routes.py`),
 * apart from `FakeBackend` so neither file grows, plus the detail of the one
 * run they belong to. The run waits: item "Invoice 4711" stopped at the
 * approval step in the support branch (position 2); item "Refund 815" was
 * approved earlier by another admin. A second run (`INPUT_RUN_ID`) holds
 * two input steps: one answered on the main line, one waiting in a branch.
 * A decision answers as the server does (its refusals in the server's order
 * and texts), and changes the run the way settling it would.
 *
 * `conflictNext` makes the next decision lose a race: another admin decides
 * first, the answer is the server's 409.
 */
export default class FakeWorkflowApprovals {

    public conflictNext = false;
    /** The body of the last decision POST, as parsed. */
    public lastDecision: Record<string, unknown> | undefined;
    public detail!: WorkflowRunDetail;
    public inputDetail!: WorkflowRunDetail;
    public approvals: WorkflowApproval[] = [];

    public reset(): void {
        this.conflictNext = false;
        this.lastDecision = undefined;
        this.detail = {
            run: {
                id: APPROVAL_RUN_ID, workflow_id: 102, workflow_name: "triage-inbox",
                trigger: "manual", status: "waiting",
                started_at: "2026-12-19T08:00:00+00:00", finished_at: "2026-12-19T08:03:00+00:00",
                items_total: 2, items_succeeded: 1, items_failed: 0, items_skipped: 0,
                summary: "Processed 2 items, 1 waiting for approval.", error: null, created_by: "tester",
                usage: null, cost: null
            },
            items: [
                {
                    id: "item-31", workflow_run_id: APPROVAL_RUN_ID, item_key: "msg-31", title: "Invoice 4711",
                    branches: ["support"], status: "waiting", error: null,
                    started_at: "2026-12-19T08:00:05+00:00", finished_at: null
                },
                {
                    id: "item-32", workflow_run_id: APPROVAL_RUN_ID, item_key: "msg-32", title: "Refund 815",
                    branches: ["support"], status: "success", error: null,
                    started_at: "2026-12-19T08:00:05+00:00", finished_at: "2026-12-19T08:02:00+00:00"
                }
            ],
            steps: [
                {
                    id: "step-31", workflow_run_id: APPROVAL_RUN_ID, item_run_id: null, branch_key: null,
                    position: 1, agent_name: "gmail-agent", status: "success", output: "Found 2 items.",
                    error: null, started_at: "2026-12-19T08:00:00+00:00", finished_at: "2026-12-19T08:00:05+00:00"
                },
                {
                    id: "step-32", workflow_run_id: APPROVAL_RUN_ID, item_run_id: "item-31", branch_key: "support",
                    position: 1, agent_name: "btp-agent", status: "success", output: "Drafted a reply.",
                    error: null, started_at: "2026-12-19T08:00:05+00:00", finished_at: "2026-12-19T08:01:00+00:00"
                },
                {
                    id: "step-33", workflow_run_id: APPROVAL_RUN_ID, item_run_id: "item-31", branch_key: "support",
                    position: 2, agent_name: "approval", status: "waiting", output: null,
                    error: null, started_at: "2026-12-19T08:01:00+00:00", finished_at: null
                }
            ]
        };
        this.approvals = [
            {
                id: WAITING_APPROVAL_ID, workflow_run_id: APPROVAL_RUN_ID, workflow_id: 102,
                item_run_id: "item-31", step_run_id: "step-33", branch_key: "support", position: 2,
                kind: "approval", title: "Send the reply to the customer?", status: "waiting", resume_status: null,
                decided_by: null, decided_by_name: null, decided_at: null,
                created_at: "2026-12-19T08:01:00+00:00", expires_at: "2026-12-26T08:01:00+00:00",
                workflow_name: "triage-inbox", item_title: "Invoice 4711", text: APPROVAL_TEXT, note: null
            },
            {
                id: DECIDED_APPROVAL_ID, workflow_run_id: APPROVAL_RUN_ID, workflow_id: 102,
                item_run_id: "item-32", step_run_id: "step-34", branch_key: "support", position: 2,
                kind: "approval", title: "Send the reply to the customer?", status: "approved", resume_status: "finished",
                decided_by: "other-admin@example.com", decided_by_name: "Other Admin", decided_at: "2026-12-19T08:01:30+00:00",
                created_at: "2026-12-19T08:01:00+00:00", expires_at: "2026-12-26T08:01:00+00:00",
                workflow_name: "triage-inbox", item_title: "Refund 815", text: "## From btp-agent\nRefund it.",
                note: "Fine."
            },
            {
                // Nobody decided in time: a decided_at (the expiry), no decided_by.
                id: EXPIRED_APPROVAL_ID, workflow_run_id: APPROVAL_RUN_ID, workflow_id: 102,
                item_run_id: null, step_run_id: "step-35", branch_key: null, position: 2,
                kind: "approval", title: "Book the refunds?", status: "expired", resume_status: null,
                decided_by: null, decided_by_name: null, decided_at: "2026-12-18T08:00:00+00:00",
                created_at: "2026-12-11T08:00:00+00:00", expires_at: "2026-12-18T08:00:00+00:00",
                workflow_name: "triage-inbox", item_title: "", text: "## From gmail-agent\nTwo refunds.", note: null
            },
            {
                id: WAITING_INPUT_ID, workflow_run_id: INPUT_RUN_ID, workflow_id: 102,
                item_run_id: "item-41", step_run_id: "step-43", branch_key: "support", position: 2,
                kind: "input", title: "Delivery date", status: "waiting", resume_status: null,
                decided_by: null, decided_by_name: null, decided_at: null,
                created_at: "2026-12-19T10:01:00+00:00", expires_at: "2026-12-26T10:01:00+00:00",
                workflow_name: "order-parts", item_title: "Order 4711", text: INPUT_TEXT, note: null, answer: null
            },
            {
                id: ANSWERED_INPUT_ID, workflow_run_id: INPUT_RUN_ID, workflow_id: 102,
                item_run_id: null, step_run_id: "step-41", branch_key: null, position: 1,
                kind: "input", title: "Cost centre", status: "approved", resume_status: "finished",
                // Decided before 2.63.0 (or a token without a name): no name stored.
                decided_by: "other-admin@example.com", decided_by_name: null, decided_at: "2026-12-19T09:59:00+00:00",
                created_at: "2026-12-19T09:00:00+00:00", expires_at: "2026-12-26T09:00:00+00:00",
                workflow_name: "order-parts", item_title: null, text: "Which cost centre?",
                note: "From finance.", answer: "CC-4711\nplant Gent"
            }
        ];
        this.inputDetail = {
            run: {
                id: INPUT_RUN_ID, workflow_id: 102, workflow_name: "order-parts",
                trigger: "manual", status: "waiting",
                started_at: "2026-12-19T09:00:00+00:00", finished_at: "2026-12-19T10:01:00+00:00",
                items_total: 1, items_succeeded: 0, items_failed: 0, items_skipped: 0,
                summary: "1 item(s): 0 succeeded, 0 failed, 0 skipped, 1 waiting for input.", error: null,
                created_by: "tester", usage: null, cost: null
            },
            items: [
                {
                    id: "item-41", workflow_run_id: INPUT_RUN_ID, item_key: "order-4711", title: "Order 4711",
                    branches: ["support"], status: "waiting", error: null,
                    started_at: "2026-12-19T10:00:00+00:00", finished_at: null
                }
            ],
            steps: [
                {
                    id: "step-41", workflow_run_id: INPUT_RUN_ID, item_run_id: null, branch_key: null,
                    position: 1, agent_name: "input", status: "success", output: "CC-4711\nplant Gent",
                    error: null, started_at: "2026-12-19T09:00:00+00:00", finished_at: "2026-12-19T09:59:00+00:00"
                },
                {
                    id: "step-42", workflow_run_id: INPUT_RUN_ID, item_run_id: "item-41", branch_key: "support",
                    position: 1, agent_name: "btp-agent", status: "success", output: "Order 4711 needs 3 pumps.",
                    error: null, started_at: "2026-12-19T10:00:00+00:00", finished_at: "2026-12-19T10:01:00+00:00"
                },
                {
                    id: "step-43", workflow_run_id: INPUT_RUN_ID, item_run_id: "item-41", branch_key: "support",
                    position: 2, agent_name: "input", status: "waiting", output: null,
                    error: null, started_at: "2026-12-19T10:01:00+00:00", finished_at: null
                }
            ]
        };
    }

    /** The plain `to_dict()` the run detail carries: no names, no text,
     * no answer; `kind` included. */
    private static plain(approval: WorkflowApproval): WorkflowApproval {
        const { workflow_name: _w, item_title: _i, text: _t, note: _n, answer: _a, ...rest } = approval;
        return rest as WorkflowApproval;
    }

    /** The list entry: `to_dict()` plus the two names, no text. */
    private static listed(approval: WorkflowApproval): WorkflowApproval {
        const { text: _t, note: _n, answer: _a, ...rest } = approval;
        return rest as WorkflowApproval;
    }

    /** The run detail of `runId`, with its approvals. */
    private runDetail(runId: string): WorkflowRunDetail {
        const detail = runId === INPUT_RUN_ID ? this.inputDetail : this.detail;
        return {
            ...detail,
            approvals: this.approvals.filter((a) => a.workflow_run_id === runId).map(FakeWorkflowApprovals.plain)
        };
    }

    /** Settles the input run after a decision on its waiting input: its one
     * item goes on (answered) or stops (declined). */
    private settleInput(approval: WorkflowApproval): void {
        const step = this.inputDetail.steps.find((s) => s.id === approval.step_run_id);
        const item = this.inputDetail.items.find((i) => i.id === approval.item_run_id);
        const run = this.inputDetail.run;
        run.status = "success";
        if (approval.status === "approved") {
            if (step) {
                step.status = "success";
                step.output = approval.answer ?? "";
            }
            if (item) {
                item.status = "success";
            }
            run.items_succeeded = 1;
            run.summary = "1 item(s): 1 succeeded, 0 failed, 0 skipped.";
        } else {
            if (step) {
                step.status = "rejected";
                step.error = "Declined by a person.";
            }
            if (item) {
                item.status = "rejected";
            }
            run.items_skipped = 1;
            run.summary = "1 item(s): 0 succeeded, 0 failed, 1 skipped, 1 rejected.";
        }
    }

    /** Settles the run after a decision on the waiting approval. */
    private settle(approval: WorkflowApproval): void {
        if (approval.workflow_run_id === INPUT_RUN_ID) {
            this.settleInput(approval);
            return;
        }
        const step = this.detail.steps.find((s) => s.id === approval.step_run_id);
        const item = this.detail.items.find((i) => i.id === approval.item_run_id);
        const run = this.detail.run;
        run.status = "success";
        if (approval.status === "approved") {
            if (step) {
                step.status = "success";
                step.output = approval.text ?? "";
            }
            if (item) {
                item.status = "success";
            }
            run.items_succeeded = 2;
            run.summary = "Processed 2 items.";
        } else {
            if (step) {
                step.status = "rejected";
                step.error = "Rejected by an approver.";
            }
            if (item) {
                item.status = "rejected";
            }
            run.items_skipped = 1;
            run.summary = "Processed 2 items, 1 rejected.";
        }
    }

    /** Answers an approval route or this run's detail; `undefined` for any other path. */
    public handle(
        path: string, method: string, body: Record<string, unknown> | undefined, query: URLSearchParams, json: Json
    ): Promise<Response> | undefined {
        if ((path === `workflow-runs/${APPROVAL_RUN_ID}` || path === `workflow-runs/${INPUT_RUN_ID}`) && method === "GET") {
            return json(this.runDetail(path.substring("workflow-runs/".length)));
        }
        if (path === "workflow-approvals" && method === "GET") {
            const status = query.get("status") ?? "waiting";
            if (["waiting", "approved", "rejected", "expired", "all"].indexOf(status) === -1) {
                return json({ detail: "status must be waiting, approved, rejected, expired or all" }, 422);
            }
            return json(this.approvals
                .filter((a) => status === "all" || a.status === status)
                .map(FakeWorkflowApprovals.listed));
        }
        const one = /^workflow-approvals\/([^/]+)$/.exec(path);
        if (one && method === "GET") {
            const approval = this.approvals.find((a) => a.id === one[1]);
            return approval ? json(approval) : json({ detail: "Approval not found" }, 404);
        }
        const decision = /^workflow-approvals\/([^/]+)\/decision$/.exec(path);
        if (decision && method === "POST") {
            this.lastDecision = body;
            if (!body || typeof body !== "object" || Array.isArray(body)) {
                return json({ detail: "The body must be a JSON object" }, 422);
            }
            if (!("decision" in body) || Object.keys(body).some((k) => DECISION_KEYS.indexOf(k) === -1)) {
                return json({ detail: "The body must hold decision and, optionally, note and answer, and nothing else" }, 422);
            }
            if (body.decision !== "approve" && body.decision !== "reject" && body.decision !== "answer") {
                return json({ detail: "decision must be approve, reject or answer" }, 422);
            }
            const answerRefusal = FakeWorkflowApprovals.answerRefusal(body.decision, body.answer);
            if (answerRefusal) {
                return json({ detail: answerRefusal }, 422);
            }
            const approval = this.approvals.find((a) => a.id === decision[1]);
            if (!approval) {
                return json({ detail: "Approval not found" }, 404);
            }
            const input = approval.kind === "input";
            if (input && body.decision === "approve") {
                return json({ detail: "An input step takes the decision answer or reject" }, 422);
            }
            if (!input && body.decision === "answer") {
                return json({ detail: "An approval step takes the decision approve or reject" }, 422);
            }
            if (this.conflictNext && approval.status === "waiting") {
                this.conflictNext = false;
                approval.status = "approved";
                approval.resume_status = "finished";
                approval.decided_by = "other-admin@example.com";
                approval.decided_by_name = null; // a token without a name: the user id alone
                approval.decided_at = "2026-12-19T09:00:00+00:00";
                this.settle(approval);
            }
            if (approval.status !== "waiting") {
                // An input item has texts of its own (the inbox's wording).
                const expired = approval.status === "expired";
                const detail = input
                    ? (expired ? "This request has expired." : "This request was already answered or declined.")
                    : (expired ? "This approval has expired." : "This approval was already decided.");
                return json({ detail }, 409);
            }
            const goesOn = body.decision === "approve" || body.decision === "answer";
            approval.status = goesOn ? "approved" : "rejected";
            approval.resume_status = goesOn ? "finished" : null;
            if (body.decision === "answer") {
                approval.answer = body.answer as string;
            }
            // As the server: the user id and the name the deciding token gives.
            approval.decided_by = "tester@example.com";
            approval.decided_by_name = "Tess Tester";
            approval.decided_at = "2026-12-19T09:12:03+00:00";
            approval.note = typeof body.note === "string" && body.note !== "" ? body.note : null;
            this.settle(approval);
            return json(approval);
        }
        return undefined;
    }

    /** `check_answer` and the "only with answer" rule of the decision body
     * (agents/workflow_approval_routes.py `read_decision_body`), in its
     * texts; "" when the body's answer is fine. */
    private static answerRefusal(decision: unknown, answer: unknown): string {
        if (decision !== "answer") {
            return answer === undefined || answer === null ? "" : "answer: only with the decision answer";
        }
        if (answer === undefined || answer === null) {
            return "answer: required with the decision answer";
        }
        if (typeof answer !== "string") {
            return "answer: must be text";
        }
        const problem = answerProblem(answer);
        return problem ? ANSWER_TEXTS[problem] : "";
    }
}
