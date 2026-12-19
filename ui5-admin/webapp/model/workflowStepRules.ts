import type { WorkflowStep } from "../service/types";
import { APPROVAL_HOURS_MAX, APPROVAL_TITLE_MAX, INPUT_QUESTION_MAX } from "./stepKinds";

/**
 * The per-step rules of a workflow definition, as the workflow editor checks
 * them before a save: a mirror of `validate_workflow_parts` (agents/db.py)
 * and the config models of agents/step_kinds.py and agents/step_input.py,
 * nothing added. Split out of validators.ts (which re-exports every name
 * here) to keep each file under the size limit.
 */
// --- step kinds ---
/** The highest `max_new_items` the server accepts on the fan-out step. */
export const MAX_NEW_ITEMS_CEILING = 500;

/**
 * The fan-out step's "Max new items per run" field as the wire value:
 * `undefined` for a blank field (no cap), the number for a whole number
 * 1..500 written in digits only, `null` for anything else (0, 501, 2.5,
 * text). The rule is the server's (`FanOutConfig`), nothing added.
 */
export function parseMaxNewItems(value: string | number | null | undefined): number | null | undefined {
    if (value === null || value === undefined) {
        return undefined;
    }
    const text = String(value).trim();
    if (!text) {
        return undefined;
    }
    if (!/^[0-9]+$/.test(text)) {
        return null;
    }
    const n = Number(text);
    return n >= 1 && n <= MAX_NEW_ITEMS_CEILING ? n : null;
}

/** `one_line_text(..., refuse_format=True)` of agents/loc_fields.py: control,
 * format, line and paragraph separator characters (the rule of
 * `model/inaQueries.ts`). */
const APPROVAL_TITLE_REFUSED_RE = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u;
/** Python's `str.isspace()` at either end, as `ApprovalConfig` judges it. */
const EDGE_WHITESPACE_RE = /^\s|\s$/u;
/** What `multiline_problem` of agents/step_input.py refuses in a text of
 * several lines: control (a line feed and a tab excepted), format,
 * surrogate, line and paragraph separator characters. */
const MULTILINE_REFUSED_RE = /[\p{Cf}\p{Cs}\p{Zl}\p{Zp}]|(?![\n\t])\p{Cc}/u;

/**
 * `multiline_problem` of agents/step_input.py, for an input step's question
 * and its answer: `"edge"` for whitespace at either end (refused, never
 * trimmed), `"control"` for a refused character, `""` when the server
 * takes it. The length is the caller's.
 */
export function multilineProblem(text: string): "" | "edge" | "control" {
    if (EDGE_WHITESPACE_RE.test(text)) {
        return "edge";
    }
    return MULTILINE_REFUSED_RE.test(text) ? "control" : "";
}

/** The title and expiry rules an approval and an input step share
 * (`ApprovalConfig`, `InputConfig`), worded for `noun`. */
function titleProblem(title: unknown, noun: string): string {
    if (typeof title !== "string" || !title.length) {
        return `${noun} needs a title.`;
    }
    if (Array.from(title).length > APPROVAL_TITLE_MAX) {
        return `${noun}'s title must be at most ${APPROVAL_TITLE_MAX} characters.`;
    }
    if (EDGE_WHITESPACE_RE.test(title)) {
        return `${noun}'s title must not begin or end with whitespace.`;
    }
    if (APPROVAL_TITLE_REFUSED_RE.test(title)) {
        return `${noun}'s title must be one line without control or format characters.`;
    }
    return "";
}

function expiryProblem(hours: unknown, noun: string): string {
    if (!(typeof hours === "number" && Number.isInteger(hours) && hours >= 1 && hours <= APPROVAL_HOURS_MAX)) {
        return `${noun}'s expiry must be a whole number of hours from 1 to ${APPROVAL_HOURS_MAX}.`;
    }
    return "";
}

/**
 * What the server refuses in an approval step (agents/step_kinds.py
 * `ApprovalConfig`, agents/db.py `validate_workflow_parts`): it is never the
 * fan-out step and never the first step of the main line; its title is one
 * line of 1..200 characters without edge whitespace; it expires after a
 * whole number of 1..720 hours. `step.position` is the per-group position
 * `collectSteps` computed. "" when the server would take it.
 */
export function approvalStepProblem(step: WorkflowStep): string {
    if (step.fan_out) {
        return "An approval cannot be the fan-out step: an approval waits for a person and lists no items.";
    }
    if (!step.branch_key && step.position === 1) {
        return "An approval cannot be the first step of the main line: there is nothing to approve yet.";
    }
    const c = (step.config || {}) as Record<string, unknown>;
    return titleProblem(c.title, "An approval step") || expiryProblem(c.expires_after_hours, "An approval step");
}

/**
 * What the server refuses in an input step (agents/step_input.py
 * `InputConfig`, agents/db.py `validate_workflow_parts`): it is never the
 * fan-out step (it may be the first step of the main line); its title has
 * the approval's rules; its question is 1..2,000 characters, line feeds and
 * tabs allowed, without edge whitespace or any other control, format,
 * surrogate, line or paragraph separator character; its expiry is the
 * approval's. "" when the server would take it. Never quotes a value.
 */
export function inputStepProblem(step: WorkflowStep): string {
    const noun = "An input step";
    if (step.fan_out) {
        return "An input step cannot be the fan-out step: an input step waits for a person and lists no items.";
    }
    const c = (step.config || {}) as Record<string, unknown>;
    const title = titleProblem(c.title, noun);
    if (title) {
        return title;
    }
    const question = c.question;
    if (typeof question !== "string" || !question.length) {
        return "An input step needs a question.";
    }
    if (Array.from(question).length > INPUT_QUESTION_MAX) {
        return "An input step's question must be at most 2,000 characters.";
    }
    const problem = multilineProblem(question);
    if (problem === "edge") {
        return "An input step's question must not begin or end with whitespace.";
    }
    if (problem === "control") {
        return "An input step's question must not hold control or format characters other than line feeds and tabs.";
    }
    return expiryProblem(c.expires_after_hours, noun);
}

/**
 * Client-side mirror of the per-step rules in `validate_workflow_parts`
 * (agents/db.py) and the config models in agents/step_kinds.py, for the
 * workflow editor: an agent is required only for kind "agent", the fan-out
 * step must be an agent, timeouts have the server's bounds, a python step
 * needs code, an http step needs a destination and a confined relative path.
 *
 * Keyed by step index in the submitted list; the message is what the server
 * would say, minus the position prefix the caller adds. The server remains
 * authoritative -- python code, say, is only compiled there.
 */
export function validateWorkflowSteps(steps: WorkflowStep[]): Record<number, string> {
    const errors: Record<number, string> = {};
    const kinds: string[] = ["agent", "condition", "transform", "http", "python", "approval", "input"];
    const ops: string[] = [
        "contains", "not_contains", "equals", "not_equals", "matches",
        "not_matches", "gt", "lt", "is_empty", "not_empty"
    ];
    steps.forEach((step, index) => {
        const kind = step.kind || "agent";
        const timeout = Number(step.step_timeout_seconds);
        if (kinds.indexOf(kind) === -1) {
            errors[index] = `Unknown step kind '${kind}'.`;
            return;
        }
        if (!(timeout >= 10 && timeout <= 1800)) {
            errors[index] = "The step timeout must be between 10 and 1800 seconds.";
            return;
        }
        if (kind === "agent") {
            if (!(step.agent_name || "").trim()) {
                errors[index] = "An agent step must name an agent.";
                return;
            }
            // Only the fan-out step has a config; another agent step's is
            // ignored by the server.
            const cap = step.fan_out ? (step.config || {}).max_new_items : undefined;
            if (cap !== undefined && cap !== null && !(
                typeof cap === "number" && Number.isInteger(cap) && cap >= 1 && cap <= MAX_NEW_ITEMS_CEILING
            )) {
                errors[index] = `The fan-out step has an invalid config: max_new_items must be a whole number from 1 to ${MAX_NEW_ITEMS_CEILING}.`;
            }
            return;
        }
        if (kind === "approval" || kind === "input") {
            const problem = kind === "approval" ? approvalStepProblem(step) : inputStepProblem(step);
            if (problem) {
                errors[index] = problem;
            }
            return;
        }
        if (step.fan_out) {
            errors[index] = `The fan-out step must be an agent step; this is a ${kind} step.`;
            return;
        }
        const c = (step.config || {}) as Record<string, unknown>;
        if (kind === "python") {
            if (!String(c.code || "").trim()) {
                errors[index] = "A python step needs code that assigns `output`.";
                return;
            }
            const t = Number(c.timeout_seconds);
            if (!(t >= 1 && t <= 60)) {
                errors[index] = "A python step's timeout must be between 1 and 60 seconds.";
            }
            return;
        }
        if (kind === "http") {
            if (!String(c.destination || "").trim()) {
                errors[index] = "An http step needs a destination name.";
                return;
            }
            const path = String(c.path || "").trim();
            // Templates are rendered before the request; probe the static
            // shape with placeholders blanked, as agents/step_kinds.py does.
            const probe = path.replace(/\{\{[^}]*\}\}/g, "x");
            if (probe.includes("://") || probe.startsWith("//") || probe.includes("\\")) {
                errors[index] = "The http path is a path, not a URL: the host comes from the destination.";
                return;
            }
            if (!probe.startsWith("/")) {
                errors[index] = "The http path must start with '/'.";
                return;
            }
            if (probe.includes("?") || probe.includes("#")) {
                errors[index] = "Put query parameters in the query field, not in the path.";
                return;
            }
            if (probe.split("/").some((s) => s === ".." || s === ".")) {
                errors[index] = "The http path must not contain '.' or '..' segments.";
                return;
            }
            const t = Number(c.timeout_seconds);
            if (!(t >= 1 && t <= 600)) {
                errors[index] = "An http step's timeout must be between 1 and 600 seconds.";
            }
            return;
        }
        if (kind === "transform") {
            const truncate = c.truncate;
            if (truncate !== null && truncate !== undefined && !(Number(truncate) >= 1)) {
                errors[index] = "Truncate must be a positive number of characters.";
                return;
            }
            const regex = c.regex as { pattern?: string; flags?: string } | null | undefined;
            if (regex && !(regex.pattern || "").length) {
                errors[index] = "A regex needs a pattern.";
                return;
            }
            if (regex && /[^imsx]/.test(regex.flags || "")) {
                errors[index] = "Regex flags may only be i, m, s or x.";
            }
            return;
        }
        // condition
        const rules = Array.isArray(c.rules) ? (c.rules as { when?: { op?: string } }[]) : [];
        const bad = rules.findIndex((r) => ops.indexOf(String(r.when?.op || "")) === -1);
        if (bad > -1) {
            errors[index] = `Rule ${bad + 1} has an unknown operator.`;
        }
    });
    return errors;
}
