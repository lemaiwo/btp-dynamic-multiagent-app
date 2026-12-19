import { kindOf, wireConfigFromUi } from "./stepKinds";
import type { UiStepConfig } from "./stepKinds";
import { parseMaxNewItems } from "./validators";
import type { WorkflowBranch, WorkflowInput, WorkflowStep } from "../service/types";

/**
 * The workflow editor's rows and how they become the save payload: the
 * per-row editor state (`UiStep`) and the two collectors that turn the
 * branch and step tables into `branches` / `steps` with per-group positions.
 *
 * Moved out of controller/WorkflowDetail.controller.ts unchanged, so the
 * controller stays under the size limit and the collection is testable
 * without a view.
 */

/** One entry of a row `<Select>`'s items: a real choice, or a disabled
 * placeholder carrying a stored value the row's own list no longer offers. */
export interface RowOption {
    key: string;
    text: string;
    enabled: boolean;
}

/** A step as held in the `/data/steps` model array: the wire shape plus the
 * two per-row option lists its Selects bind to. Recomputed by
 * `refreshStepOptions()` whenever the agent list is fetched or the branch
 * rows change, so a step whose stored agent/branch is no longer valid stays
 * visible and selected -- never silently swapped for whatever a `<Select>`
 * with no matching key would otherwise fall back to. Stripped back out to a
 * plain `WorkflowStep` by `collectSteps()` before every save. */
export interface UiStep extends WorkflowStep {
    agentOptions: RowOption[];
    branchOptions: RowOption[];
    // --- step kinds ---
    /** Flat editor copy of `config` for the per-kind forms; see
     * model/stepKinds.ts. Mapped back to `config` by `collectSteps()`. */
    cfg?: UiStepConfig;
    /** Editor copy of the fan-out step's `config.max_new_items` ("" = no
     * cap), as the number field holds it; mapped back by `collectSteps()`. */
    max_new_items_text?: string;
    /** Set when the save refused `max_new_items_text`; shows the field's
     * error state until the field is edited again. Not part of the payload. */
    max_new_items_invalid?: boolean;
    /** Whether the move buttons are live for this row; see `workflowOrder`.
     * Precomputed per row because the table binding has no row index to
     * hand a formatter. */
    canUp?: boolean;
    canDown?: boolean;
    /** 1-based row number shown in the step list; also what the
     * validation messages call "Step N". Set by `applyMoveFlags`. */
    rowNo?: number;
}

export interface UiWorkflowData extends Omit<WorkflowInput, "steps"> {
    steps: UiStep[];
}

/** Branch rows in table order, positioned 1..n within that one group --
 * never globally: `validate_workflow_parts` requires branch positions to
 * be contiguous from 1 on their own.
 *
 * Blank-keyed rows (added, then abandoned before being named) are dropped
 * rather than submitted, matching the classic admin's collect step. Left
 * in, one would reach `validate_workflow_parts`, which 400s on "A branch
 * key must not be empty." -- an operator who adds a row and changes their
 * mind would have to find and delete it themselves instead of the save
 * just working. That server-side rule stays as the backstop for a blank
 * key that reaches it some other way. */
export function collectBranches(branches: WorkflowBranch[]): WorkflowBranch[] {
    return branches
        .filter((b) => (b.key || "").trim())
        .map((b, index) => ({
            key: b.key.trim(),
            description: b.description || "",
            position: index + 1
        }));
}

/**
 * Step rows in table order, positioned 1..n *within each group* -- the
 * main line and each branch counted separately. This is the single most
 * important rule in `validate_workflow_parts`: computing a position
 * globally instead of per group rejects every save for a reason the
 * operator did nothing to cause.
 *
 * Strict (the save) throws `Error("<row>\u0000<message>")` for a field
 * that cannot be sent; lenient (the preview, the dirty check) keeps going.
 */
export function collectSteps(steps: UiStep[], strict = false, capInvalid = ""): WorkflowStep[] {
    const counters: Record<string, number> = {};
    return steps.map((s, index) => {
        const branchKey = (s.branch_key || "").trim() || null;
        const groupKey = branchKey ?? "";
        counters[groupKey] = (counters[groupKey] || 0) + 1;
        // --- step kinds --- a non-agent step names no agent and cannot
        // be the fan-out step; its settings travel in `config`, mapped
        // back from the flat editor copy. In lenient mode (the preview)
        // a JSON field that does not parse yet is simply left empty; the
        // save is strict and reports it with the row number.
        const kind = kindOf(s);
        let config: WorkflowStep["config"] = {};
        if (kind === "agent" && s.fan_out) {
            // The fan-out step's item cap: blank is no cap ({}), a whole
            // number 1..500 goes out as a JSON number. Anything else
            // stops a strict collection; the lenient one keeps the text
            // so the dirty check still sees the edit.
            const cap = parseMaxNewItems(s.max_new_items_text);
            if (cap === null) {
                if (strict) {
                    throw new Error(`${index + 1}\u0000${capInvalid}`);
                }
                config = { max_new_items_text: s.max_new_items_text };
            } else if (cap !== undefined) {
                config = { max_new_items: cap };
            }
        } else if (kind !== "agent") {
            try {
                config = wireConfigFromUi(kind, s.cfg);
            } catch (error) {
                if (strict) {
                    throw new Error(`${index + 1}\u0000${(error as Error).message}`);
                }
            }
        }
        return {
            branch_key: branchKey,
            position: counters[groupKey],
            agent_name: kind === "agent" ? s.agent_name : "",
            instructions: kind === "agent" ? s.instructions : "",
            fan_out: kind === "agent" && s.fan_out,
            step_timeout_seconds: s.step_timeout_seconds,
            kind,
            config
        };
    });
}

/** The fan-out step's stored cap as the number field's text; "" for
 * none, or for any step that is not the fan-out agent step. */
export function capText(step: WorkflowStep): string {
    const cap = kindOf(step) === "agent" && step.fan_out ? step.config?.max_new_items : undefined;
    return cap === undefined || cap === null ? "" : String(cap);
}
