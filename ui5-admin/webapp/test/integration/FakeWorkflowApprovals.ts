import type { WorkflowRunDetail } from "com/agent/admin/service/types";
import type { WorkflowApproval } from "com/agent/admin/service/workflowApprovalTypes";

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

const DECISION_KEYS = ["decision", "note"];

/**
 * The workflow approval routes of the fake backend (`agents/workflow_approval_routes.py`),
 * apart from `FakeBackend` so neither file grows, plus the detail of the one
 * run they belong to. The run waits: item "Invoice 4711" stopped at the
 * approval step in the support branch (position 2); item "Refund 815" was
 * approved earlier by another admin. A decision answers as the server does,
 * and changes the run the way settling it would.
 *
 * `conflictNext` makes the next decision lose a race: another admin decides
 * first, the answer is the server's 409.
 */
export default class FakeWorkflowApprovals {

    public conflictNext = false;
    /** The body of the last decision POST, as parsed. */
    public lastDecision: Record<string, unknown> | undefined;
    public detail!: WorkflowRunDetail;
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
                title: "Send the reply to the customer?", status: "waiting", resume_status: null,
                decided_by: null, decided_at: null,
                created_at: "2026-12-19T08:01:00+00:00", expires_at: "2026-12-26T08:01:00+00:00",
                workflow_name: "triage-inbox", item_title: "Invoice 4711", text: APPROVAL_TEXT, note: null
            },
            {
                id: DECIDED_APPROVAL_ID, workflow_run_id: APPROVAL_RUN_ID, workflow_id: 102,
                item_run_id: "item-32", step_run_id: "step-34", branch_key: "support", position: 2,
                title: "Send the reply to the customer?", status: "approved", resume_status: "finished",
                decided_by: "other-admin@example.com", decided_at: "2026-12-19T08:01:30+00:00",
                created_at: "2026-12-19T08:01:00+00:00", expires_at: "2026-12-26T08:01:00+00:00",
                workflow_name: "triage-inbox", item_title: "Refund 815", text: "## From btp-agent\nRefund it.",
                note: "Fine."
            },
            {
                // Nobody decided in time: a decided_at (the expiry), no decided_by.
                id: EXPIRED_APPROVAL_ID, workflow_run_id: APPROVAL_RUN_ID, workflow_id: 102,
                item_run_id: null, step_run_id: "step-35", branch_key: null, position: 2,
                title: "Book the refunds?", status: "expired", resume_status: null,
                decided_by: null, decided_at: "2026-12-18T08:00:00+00:00",
                created_at: "2026-12-11T08:00:00+00:00", expires_at: "2026-12-18T08:00:00+00:00",
                workflow_name: "triage-inbox", item_title: "", text: "## From gmail-agent\nTwo refunds.", note: null
            }
        ];
    }

    /** The plain `to_dict()` the run detail carries: no names, no text. */
    private static plain(approval: WorkflowApproval): WorkflowApproval {
        const { workflow_name: _w, item_title: _i, text: _t, note: _n, ...rest } = approval;
        return rest as WorkflowApproval;
    }

    /** The list entry: `to_dict()` plus the two names, no text. */
    private static listed(approval: WorkflowApproval): WorkflowApproval {
        const { text: _t, note: _n, ...rest } = approval;
        return rest as WorkflowApproval;
    }

    /** Settles the run after a decision on the waiting approval. */
    private settle(approval: WorkflowApproval): void {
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
        if (path === `workflow-runs/${APPROVAL_RUN_ID}` && method === "GET") {
            return json({ ...this.detail, approvals: this.approvals.map(FakeWorkflowApprovals.plain) });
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
                return json({ detail: "The body must hold decision and, optionally, note, and nothing else" }, 422);
            }
            if (body.decision !== "approve" && body.decision !== "reject") {
                return json({ detail: "decision must be approve or reject" }, 422);
            }
            const approval = this.approvals.find((a) => a.id === decision[1]);
            if (!approval) {
                return json({ detail: "Approval not found" }, 404);
            }
            if (this.conflictNext && approval.status === "waiting") {
                this.conflictNext = false;
                approval.status = "approved";
                approval.resume_status = "finished";
                approval.decided_by = "other-admin@example.com";
                approval.decided_at = "2026-12-19T09:00:00+00:00";
                this.settle(approval);
            }
            if (approval.status !== "waiting") {
                return json({ detail: approval.status === "expired"
                    ? "This approval has expired." : "This approval was already decided." }, 409);
            }
            approval.status = body.decision === "approve" ? "approved" : "rejected";
            approval.resume_status = body.decision === "approve" ? "finished" : null;
            approval.decided_by = "tester@example.com";
            approval.decided_at = "2026-12-19T09:12:03+00:00";
            approval.note = typeof body.note === "string" && body.note !== "" ? body.note : null;
            this.settle(approval);
            return json(approval);
        }
        return undefined;
    }
}
