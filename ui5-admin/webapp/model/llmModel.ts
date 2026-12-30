/**
 * The "LLM model" panel of the Settings page: the items of its Select and the
 * line under it, from `GET /admin/api/model` (`{model_name, available,
 * default}`, agents/admin.py `api_get_model`). Pure: the texts come from the
 * caller's `text(key, args)`.
 *
 * The model in effect need not be one of `available` (a deployment that went
 * away, a name set before the list changed). It is then offered as an item of
 * its own, "<name> (custom)", so the Select shows what is in effect instead of
 * picking another item, and a Save that nobody touched sends it unchanged
 * (the server judges it: with a non-empty list it refuses a name outside it).
 */

/** A text of the i18n bundle with its values. */
export type TextOf = (key: string, args?: string[]) => string;

export interface ModelOption {
    key: string;
    text: string;
}

/** What `GET model` answers, read by positive recognition. */
export interface ModelAnswer {
    model_name?: unknown;
    available?: unknown;
    default?: unknown;
}

function names(value: unknown): string[] {
    if (!Array.isArray(value)) {
        return [];
    }
    const seen: string[] = [];
    value.forEach((name) => {
        if (typeof name === "string" && name !== "" && seen.indexOf(name) === -1) {
            seen.push(name);
        }
    });
    return seen;
}

function nameOf(value: unknown): string {
    return typeof value === "string" ? value : "";
}

/** The Select's items: the model in effect first when it is not on offer
 * (as the classic admin put it), then every model on offer. */
export function modelOptions(answer: ModelAnswer, text: TextOf): ModelOption[] {
    const available = names(answer.available);
    const active = nameOf(answer.model_name);
    const options = available.map((name) => ({ key: name, text: name }));
    if (active !== "" && available.indexOf(active) === -1) {
        options.unshift({ key: active, text: text("modelCustom", [active]) });
    }
    return options;
}

/** "Active: X · default: Y", or "Active: X" when the answer names no default. */
export function activeLine(answer: ModelAnswer, text: TextOf): string {
    const active = nameOf(answer.model_name);
    if (active === "") {
        return "";
    }
    const fallback = nameOf(answer.default);
    return fallback !== ""
        ? text("modelActiveLine", [active, fallback])
        : text("modelActiveLineNoDefault", [active]);
}

export default { modelOptions, activeLine };
