/**
 * The inbox's wording and checks, pure: no view, no HTTP. Every function
 * answers an i18n key (the controllers look the text up), never English.
 *
 * The checks mirror the server's rules (agents/workflow_approval_routes.py,
 * agents/step_input.py) and add none: the server stays the judge. Lengths
 * count code points, as the server does (a browser's maxlength counts UTF-16
 * units, which is why no TextArea of the app sets one).
 */

export type Kind = "approval" | "input";
export type Status = "waiting" | "approved" | "rejected" | "expired";
export type Decision = "approve" | "reject" | "answer";
export type Tab = "waiting" | "decided";

/** One row of `GET items` (exactly the server's keys). */
export interface InboxItem {
    id: string;
    kind: string;
    title: string;
    workflow_name: string | null;
    item_title: string | null;
    status: string;
    created_at: string | null;
    expires_at: string | null;
    decided_by: string | null;
    /** The decider's name from their token at decision time; null before 2.63.0 and on expiry. */
    decided_by_name?: string | null;
    decided_at: string | null;
    resume_status: string | null;
}

/** `GET items/{id}` and the decision answer: the row plus what to decide on. */
export interface InboxItemDetail extends InboxItem {
    text: string;
    question: string | null;
    note: string | null;
    answer: string | null;
}

export interface DecisionBody {
    decision: Decision;
    note?: string;
    answer?: string;
}

export const LIMITS = Object.freeze({ note: 2000, answer: 20000 });

export function kindKey(kind: unknown): string {
    if (kind === "approval") {
        return "kindApproval";
    }
    return kind === "input" ? "kindInput" : "kindUnknown";
}

/** An answered input is stored as `approved`, a declined one as `rejected`. */
export function statusKey(status: unknown, kind: unknown): string {
    const input = kind === "input";
    switch (status) {
        case "waiting": return "statusWaiting";
        case "approved": return input ? "statusAnswered" : "statusApproved";
        case "rejected": return input ? "statusDeclined" : "statusRejected";
        case "expired": return "statusExpired";
        default: return "statusUnknown";
    }
}

/** A `sap.ui.core.ValueState` name for the status. */
export function statusState(status: unknown): string {
    switch (status) {
        case "waiting": return "Information";
        case "approved": return "Success";
        case "rejected": return "Error";
        case "expired": return "Warning";
        default: return "None";
    }
}

/** The toast after a decision the server accepted. */
export function doneKey(decision: Decision, kind: unknown): string {
    if (decision === "approve") {
        return "doneApproved";
    }
    if (decision === "answer") {
        return "doneAnswered";
    }
    return kind === "input" ? "doneDeclined" : "doneRejected";
}

const codePoints = (s: string): number => [...s].length;
// Cc other than line feed and tab (a carriage return included), and lone surrogates.
const NOTE_BAD = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F]|\p{Cs}/u;
// ... plus format characters and the line and paragraph separators.
const ANSWER_BAD = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F]|\p{Cs}|\p{Cf}|\p{Zl}|\p{Zp}/u;

/** "" when the note may be sent, else the i18n key of the refusal. A blank note is no note. */
export function checkNote(note: unknown): string {
    const s = typeof note === "string" ? note : "";
    if (!s.trim()) {
        return "";
    }
    if (codePoints(s) > LIMITS.note) {
        return "noteTooLong";
    }
    return NOTE_BAD.test(s) ? "noteControl" : "";
}

/** The answer is trimmed first (the server refuses edge whitespace and never trims). */
export function checkAnswer(answer: unknown): string {
    const s = typeof answer === "string" ? answer.trim() : "";
    if (!s) {
        return "answerEmpty";
    }
    if (codePoints(s) > LIMITS.answer) {
        return "answerTooLong";
    }
    return ANSWER_BAD.test(s) ? "answerControl" : "";
}

/** Exactly `{decision, note?, answer?}`: a blank note left out, the answer (trimmed) only with `answer`. */
export function decisionBody(decision: Decision, values: { note?: string; answer?: string } = {}): DecisionBody {
    const body: DecisionBody = { decision };
    if (typeof values.note === "string" && values.note.trim()) {
        body.note = values.note;
    }
    if (decision === "answer") {
        body.answer = typeof values.answer === "string" ? values.answer.trim() : "";
    }
    return body;
}

/** The field a 422 refusal names (`note: ...`, `answer: ...`), or null for a refusal of the whole decision. */
export function refusedField(detail: string): "note" | "answer" | null {
    if (detail.startsWith("note:")) {
        return "note";
    }
    return detail.startsWith("answer:") ? "answer" : null;
}

/** What a refused decision leads to. */
export type DecisionFailure =
    | { action: "session" }
    | { action: "reread"; text: string }
    | { action: "field"; field: "note" | "answer"; text: string }
    | { action: "form"; text: string };

/**
 * The one reading of a refused decision. A 401 is the expired session (the
 * app shell's box). A 409 or 404 (decided elsewhere, expired, gone) is shown
 * with the server's text and the item read again. A 422 that names `note:` or
 * `answer:` goes to that field. Everything else (a 403 of the backend's
 * origin check, a 413, a 422 of the whole body, a 5xx) is a form error with
 * the server's text; `text` empty means "could not be sent". A 403 here is
 * NOT the missing role: the list and `me` answer that one.
 */
export function decisionFailure(status: number, detail: string): DecisionFailure {
    if (status === 401) {
        return { action: "session" };
    }
    if (status === 409 || status === 404) {
        return { action: "reread", text: detail };
    }
    const field = status === 422 && detail ? refusedField(detail) : null;
    if (field) {
        return { action: "field", field, text: detail };
    }
    return { action: "form", text: detail };
}

/**
 * Where an item comes from, as an i18n phrase: "workflow · item", the
 * workflow's main line, or the item alone. Without a workflow there is no
 * " · Main line" (null: nothing to show).
 */
export function wherePhrase(workflow: unknown, itemTitle: unknown): { key: string; args: string[] } | null {
    const wf = typeof workflow === "string" ? workflow : "";
    const item = typeof itemTitle === "string" ? itemTitle : "";
    if (wf) {
        return item ? { key: "whereText", args: [wf, item] } : { key: "whereMainLine", args: [wf] };
    }
    return item ? { key: "plainText", args: [item] } : null;
}

/** What an input item received after its question, or an approval's whole text. */
export function contextOf(item: Pick<InboxItemDetail, "kind" | "text" | "question">): string {
    const text = typeof item.text === "string" ? item.text : "";
    const question = typeof item.question === "string" ? item.question : "";
    if (item.kind === "input" && question && text.startsWith(question)) {
        return text.slice(question.length).trim();
    }
    return text;
}

/**
 * The item to select after `decidedId` was decided: the one that took its
 * place in the refreshed list, the last one when it was at the end, null when
 * nothing is left. The decided item is never chosen again.
 */
export function nextSelection(before: string[], decidedId: string, after: string[]): string | null {
    const rest = after.filter((id) => id !== decidedId);
    if (rest.length === 0) {
        return null;
    }
    const at = Math.max(before.indexOf(decidedId), 0);
    return rest[Math.min(at, rest.length - 1)];
}
