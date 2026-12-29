import MessageToast from "sap/m/MessageToast";
import formatMessage from "sap/base/strings/formatMessage";

/**
 * Two read-only lines of the agent page that the views reach through
 * `core:require` (so AgentDetail.controller.ts, already past the size limit,
 * does not grow):
 *
 * - the scheduler endpoint under the API slug of Job settings,
 *   `POST /api/agents/<slug>/run` (the scheduler route of app.py), as the
 *   workflow page shows its own;
 * - the OAuth redirect URI of an `oauth2` server with a manual client, the
 *   address the admin registers at the provider (`/oauth/callback`,
 *   agents/oauth_routes.py).
 */

/** Where the sign-in comes back: the app's public base URL when the server
 * names one (`GET /admin/api/config`), else the address this page runs on. */
export function redirectUri(publicBaseUrl: string | undefined | null, origin: string): string {
    const base = (typeof publicBaseUrl === "string" && publicBaseUrl.trim() !== "" ? publicBaseUrl.trim() : origin)
        .replace(/\/+$/, "");
    return base + "/oauth/callback";
}

/** The slug as the hint shows it: trimmed, "" when none is typed. */
export function slugOf(apiSlug: unknown): string {
    return typeof apiSlug === "string" ? apiSlug.trim() : "";
}

/** Formatter of the hint's visibility: shown once a slug is typed. */
export function hasSlug(apiSlug: unknown): boolean {
    return slugOf(apiSlug) !== "";
}

/**
 * Formatter of the hint under the agent's API slug: "The scheduler posts to
 * POST /api/agents/<slug>/run.". `template` is the i18n text `agentRunHint`
 * (a binding part), filled by `formatMessage`, which is what the bundle's
 * `getText(key, [value])` does with it (a `$&` or a quote in the slug stays
 * as typed). "" while no slug is typed (the line is hidden then).
 */
export function agentRunHint(template: unknown, apiSlug: unknown): string {
    const slug = slugOf(apiSlug);
    if (slug === "" || typeof template !== "string") {
        return "";
    }
    return formatMessage(template, [slug]);
}

/** The Copy button next to the redirect URI; the two texts come from the
 * view's i18n binding. */
export function copyText(text: string, copied: string, failed: string): void {
    const clipboard = navigator.clipboard;
    if (!text || !clipboard) {
        MessageToast.show(failed);
        return;
    }
    clipboard.writeText(text).then(
        () => MessageToast.show(copied),
        () => MessageToast.show(failed));
}

export default { redirectUri, slugOf, hasSlug, agentRunHint, copyText };
