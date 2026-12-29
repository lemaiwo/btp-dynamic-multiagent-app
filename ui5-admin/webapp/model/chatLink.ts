/**
 * The web chat's address for the header's "Chat" button.
 *
 * The web chat lives at the root path of the same host, while this app is
 * served below it (`/admin/`, `/ui5admin/`), so the address is built from
 * the page's origin rather than as a relative path.
 */
export function chatUrl(origin: string): string {
    return `${origin.replace(/\/+$/, "")}/`;
}
