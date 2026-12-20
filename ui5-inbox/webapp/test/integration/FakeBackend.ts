/**
 * An in-memory stand-in for /inbox/api, installed over `window.fetch`.
 *
 * At the network boundary, the pattern of ui5-ide's and ui5-admin's fakes:
 * the real InboxService, its error mapping and every controller run
 * unchanged. Only `backend/*` URLs are intercepted; UI5's own resource
 * loading goes through to the real fetch().
 *
 * The answers follow agents/inbox_routes.py and the refusal order of
 * agents/workflow_approval_routes.py (read_decision_body, decide_or_refuse):
 * list rows carry exactly the server's keys, one item adds text, question,
 * note and answer; the 409 texts depend on the item's kind. It is a reading
 * of the server, not a recording.
 */

import type { InboxItem, InboxItemDetail } from "com/agent/inbox/model/inbox";

/** The next call to `key` ("METHOD path") answers `status`/`body` instead. */
export interface FailNext { key: string; status: number; body: unknown }

const NOT_FOUND = "Approval not found";
const KEYS_REFUSED = "The body must hold decision and, optionally, note and answer, and nothing else";
const DECISION_REFUSED = "decision must be approve, reject or answer";
const ID_RE = /^[0-9a-f-]{1,36}$/;
// agents/workflow_approval_routes.py BODY_MAX / TOO_LARGE (raised to fit a 20,000-character answer).
const BODY_MAX = 96 * 1024;
const TOO_LARGE = "The request body is larger than 96 KB";
// check_note: Cc other than line feed and tab, and lone surrogates.
const NOTE_BAD = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F]|\p{Cs}/u;
const NOTE_CONTROL = "note: must not hold control characters other than line feeds and tabs";
// step_input.check_answer: Cc (but line feed and tab), Cf, Cs, Zl, Zp; 1 to 20,000 characters.
const ANSWER_BAD = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F]|\p{Cf}|\p{Cs}|\p{Zl}|\p{Zp}/u;
const ANSWER_CONTROL = "answer: must not hold control or format characters other than line feeds and tabs";
const ANSWER_LENGTH = "answer: must be 1 to 20,000 characters";

function iso(hoursFromNow: number): string {
    return new Date(Date.now() + hoursFromNow * 3600000).toISOString().replace("Z", "+00:00");
}

function json(status: number, body: unknown): Response {
    return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

export default class FakeBackend {

    public items: InboxItemDetail[] = [];
    /** Every call as "METHOD path?query", in order. */
    public requests: string[] = [];
    /** The JSON bodies of the POSTs, in order. */
    public bodies: { key: string; body: unknown }[] = [];
    public failNext?: FailNext;
    /** Every call answers this status (401 / 403), as the approuter or require_approver would. */
    public authStatus?: number;
    private holds: { key: string; gate: Promise<void> }[] = [];
    private originalFetch?: typeof fetch;

    public reset(): void {
        this.items = FakeBackend.seed();
        this.requests = [];
        this.bodies = [];
        this.failNext = undefined;
        this.authStatus = undefined;
        this.holds = [];
    }

    /** Ids are hex and dashes, as the server's uuids (`ID_RE`). */
    public static seed(): InboxItemDetail[] {
        const base = { decided_by: null, decided_by_name: null, decided_at: null, resume_status: null, note: null, answer: null };
        return [
            {
                ...base, id: "a1", kind: "approval", title: "Approve the invoice batch", workflow_name: "Invoice run",
                item_title: "Batch 7", status: "waiting", created_at: iso(-1), expires_at: iso(20),
                text: "## From draft\nThree invoices over 10,000 EUR.\n<b>not markup</b>", question: null
            },
            {
                ...base, id: "a2", kind: "input", title: "Cost centre", workflow_name: "Onboarding",
                item_title: null, status: "waiting", created_at: iso(-2), expires_at: iso(48),
                question: "Which cost centre?\nGive the number only.",
                text: "Which cost centre?\nGive the number only.\n\n## From lookup\nCandidates: 4711, 4712"
            },
            {
                ...base, id: "a3", kind: "approval", title: "Release the purchase order", workflow_name: "Purchasing",
                item_title: "PO 4500001", status: "waiting", created_at: iso(-3), expires_at: null,
                text: "## From check\nAll lines priced.", question: null
            },
            {
                ...base, id: "d1", kind: "input", title: "Delivery date", workflow_name: "Onboarding",
                item_title: "Laptop", status: "approved", created_at: iso(-30), expires_at: iso(100),
                decided_by: "ann@example.com", decided_by_name: "Ann Peeters", decided_at: iso(-20), resume_status: "finished",
                question: "When?", text: "When?", answer: "Monday", note: "Checked with IT"
            },
            {
                ...base, id: "d2", kind: "approval", title: "Approve the refund", workflow_name: "Refunds",
                item_title: null, status: "rejected", created_at: iso(-40), expires_at: null,
                decided_by: "bob@example.com", decided_at: iso(-35), text: "Refund 120 EUR.", question: null
            }
        ];
    }

    public add(item: Partial<InboxItemDetail> & { id: string; title: string }): void {
        this.items.unshift({
            kind: "approval", workflow_name: "Late run", item_title: null, status: "waiting", created_at: iso(0),
            expires_at: null, decided_by: null, decided_by_name: null, decided_at: null, resume_status: null, text: "late",
            question: null, note: null, answer: null, ...item
        });
    }

    /** Somebody else decided the item meanwhile (the next decision answers 409). */
    public decideElsewhere(id: string): void {
        const item = this.find(id)!;
        item.status = "approved";
        item.decided_by = "someone@example.com";
        item.decided_by_name = "Some One";
        item.decided_at = iso(0);
        if (item.kind === "input") {
            item.answer = "Given elsewhere";
        }
    }

    /** Holds the next "METHOD path" call until the returned function runs. */
    public hold(key: string): () => void {
        let release!: () => void;
        this.holds.push({ key, gate: new Promise<void>((resolve) => { release = resolve; }) });
        return () => release();
    }

    public install(): void {
        this.originalFetch = window.fetch;
        const original = this.originalFetch;
        window.fetch = ((input: string, init?: RequestInit) => {
            if (/^backend\//.test(String(input))) {
                return this.handle(String(input), init);
            }
            return original(input, init);
        }) as unknown as typeof fetch;
    }

    public restore(): void {
        if (this.originalFetch) {
            window.fetch = this.originalFetch;
        }
    }

    public find(id: string): InboxItemDetail | undefined {
        return this.items.find((i) => i.id === id);
    }

    private async handle(url: string, init?: RequestInit): Promise<Response> {
        const method = (init?.method || "GET").toUpperCase();
        const rest = url.replace(/^backend\//, "");
        const [path, query = ""] = rest.split("?");
        const key = `${method} ${path}`;
        this.requests.push(query ? `${key}?${query}` : key);
        if (typeof init?.body === "string") {
            try {
                this.bodies.push({ key, body: JSON.parse(init.body) });
            } catch {
                this.bodies.push({ key, body: init.body });
            }
        }
        const held = this.holds.findIndex((h) => h.key === key);
        if (held >= 0) {
            const { gate } = this.holds.splice(held, 1)[0];
            await gate;
        }
        if (this.authStatus) {
            return json(this.authStatus, { detail: this.authStatus === 403 ? "Approver scope required" : "Missing bearer token" });
        }
        if (this.failNext && this.failNext.key === key) {
            const fail = this.failNext;
            this.failNext = undefined;
            return json(fail.status, fail.body);
        }
        return this.route(method, path, new URLSearchParams(query), init?.body);
    }

    private route(method: string, path: string, params: URLSearchParams, body: unknown): Response {
        if (method === "GET" && path === "me") {
            return json(200, { principal: "local-dev", admin: true });
        }
        if (method === "GET" && path === "count") {
            return json(200, { waiting: this.items.filter((i) => i.status === "waiting").length });
        }
        if (method === "GET" && path === "items") {
            const wanted = params.get("status") ?? "waiting";
            const pick = wanted === "waiting" ? (i: InboxItem) => i.status === "waiting"
                : wanted === "decided" ? (i: InboxItem) => i.status !== "waiting"
                    : wanted === "all" ? () => true : null;
            if (!pick) {
                return json(422, { detail: "status must be waiting, decided or all" });
            }
            const rows = this.items.filter(pick)
                .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)))
                .map(FakeBackend.row);
            return json(200, rows);
        }
        const one = /^items\/([^/]+)$/.exec(path);
        if (method === "GET" && one) {
            const id = decodeURIComponent(one[1]);
            const item = ID_RE.test(id) ? this.find(id) : undefined;
            return item ? json(200, { ...item }) : json(404, { detail: NOT_FOUND });
        }
        const decision = /^items\/([^/]+)\/decision$/.exec(path);
        if (method === "POST" && decision) {
            return this.decide(decodeURIComponent(decision[1]), body);
        }
        return json(404, { detail: "Not Found" });
    }

    private static row(item: InboxItemDetail): InboxItem {
        const { id, kind, title, workflow_name, item_title, status, created_at, expires_at, decided_by,
            decided_by_name, decided_at, resume_status } = item;
        return { id, kind, title, workflow_name, item_title, status, created_at, expires_at, decided_by,
            decided_by_name, decided_at, resume_status };
    }

    /** The refusal order of read_decision_body and decide_or_refuse. */
    private decide(id: string, raw: unknown): Response {
        if (!ID_RE.test(id)) {
            return json(404, { detail: NOT_FOUND });
        }
        if (new TextEncoder().encode(String(raw)).length > BODY_MAX) {
            return json(413, { detail: TOO_LARGE });
        }
        let body: Record<string, unknown>;
        try {
            body = JSON.parse(String(raw)) as Record<string, unknown>;
        } catch {
            return json(422, { detail: "The body must be a JSON object" });
        }
        if (body === null || typeof body !== "object" || Array.isArray(body)) {
            return json(422, { detail: "The body must be a JSON object" });
        }
        if (!("decision" in body) || Object.keys(body).some((k) => !["decision", "note", "answer"].includes(k))) {
            return json(422, { detail: KEYS_REFUSED });
        }
        const decision = body.decision;
        if (decision !== "approve" && decision !== "reject" && decision !== "answer") {
            return json(422, { detail: DECISION_REFUSED });
        }
        const note = body.note ?? null;
        if (note !== null && typeof note !== "string") {
            return json(422, { detail: "note: must be text" });
        }
        if (typeof note === "string" && [...note].length > 2000) {
            return json(422, { detail: "note: must be at most 2,000 characters" });
        }
        if (typeof note === "string" && NOTE_BAD.test(note)) {
            return json(422, { detail: NOTE_CONTROL });
        }
        const answer = body.answer ?? null;
        if (decision === "answer" && answer === null) {
            return json(422, { detail: "answer: required with the decision answer" });
        }
        if (decision !== "answer" && answer !== null) {
            return json(422, { detail: "answer: only with the decision answer" });
        }
        if (answer !== null && typeof answer !== "string") {
            return json(422, { detail: "answer: must be text" });
        }
        if (typeof answer === "string" && (answer === "" || [...answer].length > 20000)) {
            return json(422, { detail: ANSWER_LENGTH });
        }
        if (typeof answer === "string" && answer !== answer.trim()) {
            return json(422, { detail: "answer: must not begin or end with whitespace" });
        }
        if (typeof answer === "string" && ANSWER_BAD.test(answer)) {
            return json(422, { detail: ANSWER_CONTROL });
        }
        const item = this.find(id);
        if (!item) {
            return json(404, { detail: NOT_FOUND });
        }
        if (item.kind === "input" && decision === "approve") {
            return json(422, { detail: "An input step takes the decision answer or reject" });
        }
        if (item.kind !== "input" && decision === "answer") {
            return json(422, { detail: "An approval step takes the decision approve or reject" });
        }
        if (item.status === "expired") {
            return json(409, { detail: item.kind === "input" ? "This request has expired." : "This approval has expired." });
        }
        if (item.status !== "waiting") {
            return json(409, {
                detail: item.kind === "input" ? "This request was already answered or declined." : "This approval was already decided."
            });
        }
        item.status = decision === "reject" ? "rejected" : "approved";
        // As the server: the user id, and the name its token gives (local dev: none).
        item.decided_by = "local-dev";
        item.decided_by_name = null;
        item.decided_at = iso(0);
        item.note = typeof note === "string" && note ? note : null;
        item.answer = decision === "answer" ? String(answer) : null;
        item.resume_status = decision === "reject" ? null : "running";
        return json(200, { ...item });
    }
}
