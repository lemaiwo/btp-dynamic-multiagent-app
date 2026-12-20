import type { DecisionBody, InboxItem, InboxItemDetail, Tab } from "../model/inbox";

/**
 * A refused call: `status` (0 when the network failed) and the server's
 * `detail` text, shown as it is (the inbox API's refusals are fixed texts
 * that echo nothing). `code` is `session_expired` when the approuter answered
 * an expired session with a redirect or its HTML login page instead of JSON;
 * that is reported as status 401.
 */
export class InboxError extends Error {
    public readonly status: number;
    public readonly detail: string;
    public readonly code?: string;

    public constructor(status: number, detail: string, code?: string) {
        super(detail || `Request failed with status ${status}`);
        this.name = "InboxError";
        this.status = status;
        this.detail = detail;
        this.code = code;
    }

    public get isAuth(): boolean {
        return this.status === 401 || this.status === 403;
    }

    public get sessionExpired(): boolean {
        return this.status === 401;
    }
}

export interface Me { principal: string; admin: boolean }

interface ValidationItem { msg?: string }

/**
 * The only class of the app that performs HTTP: `/inbox/api` through the
 * app's own route `backend/` (relative, so the build runs behind the
 * standalone approuter and inside a launchpad site alike).
 *
 * Every request carries `X-Requested-With: XMLHttpRequest`: the approuter
 * answers an expired session with 401 only for a request it recognises as
 * AJAX; a plain GET would get a redirect to the identity provider, which a
 * `fetch` cannot follow. Redirects are not followed (one is read as an
 * expired session). No CSRF token: the route has csrfProtection off, the
 * backend's Origin check is the defence, and the browser sends the Origin.
 */
export default class InboxService {

    private static readonly PREFIX = "backend/";

    public getMe(): Promise<Me> {
        return this.request<Me>("me");
    }

    public getCount(): Promise<{ waiting: number }> {
        return this.request<{ waiting: number }>("count");
    }

    public listItems(status: Tab | "all"): Promise<InboxItem[]> {
        return this.request<InboxItem[]>(`items?status=${encodeURIComponent(status)}`);
    }

    public getItem(id: string): Promise<InboxItemDetail> {
        return this.request<InboxItemDetail>(`items/${encodeURIComponent(id)}`);
    }

    public decide(id: string, body: DecisionBody): Promise<InboxItemDetail> {
        return this.request<InboxItemDetail>(`items/${encodeURIComponent(id)}/decision`, {
            method: "POST", body: JSON.stringify(body)
        });
    }

    private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
        const headers: Record<string, string> = {
            Accept: "application/json",
            "X-Requested-With": "XMLHttpRequest"
        };
        if (init.body) {
            headers["Content-Type"] = "application/json";
        }
        let response: Response;
        try {
            response = await fetch(InboxService.PREFIX + path, {
                ...init, headers, credentials: "same-origin", redirect: "manual"
            });
        } catch (e) {
            throw new InboxError(0, (e as Error).message || "Network error", "network");
        }
        if (response.type === "opaqueredirect" || (response.status >= 300 && response.status < 400)
            || InboxService.isHtml(response)) {
            throw new InboxError(401, "", "session_expired");
        }
        if (!response.ok) {
            throw new InboxError(response.status, await InboxService.detailOf(response));
        }
        try {
            return await response.json() as T;
        } catch {
            throw new InboxError(response.status, "", "invalid_response");
        }
    }

    private static isHtml(response: Response): boolean {
        return (response.headers.get("Content-Type") ?? "").toLowerCase().includes("text/html");
    }

    private static async detailOf(response: Response): Promise<string> {
        try {
            const body = await response.json() as { detail?: string | ValidationItem[] };
            if (typeof body.detail === "string") {
                return body.detail;
            }
            if (Array.isArray(body.detail)) {
                return body.detail.map((i) => i.msg).filter(Boolean).join("; ");
            }
        } catch {
            // not JSON: no text of the server's to show
        }
        return "";
    }
}
