import DateFormat from "sap/ui/core/format/DateFormat";
import { statusKey } from "./inbox";

/**
 * Times as phrases: an i18n key and its arguments, an argument being text or
 * another phrase (the controller resolves them inside out). Local time, as the
 * user's browser has it; "today", "tomorrow" and "yesterday" are decided on
 * the local calendar day.
 */
export interface Phrase {
    key: string;
    args: (string | Phrase)[];
}

const TIME = DateFormat.getDateTimeInstance({ pattern: "HH:mm" });
const DAY = DateFormat.getDateTimeInstance({ pattern: "EEE d MMM" });
const DAY_YEAR = DateFormat.getDateTimeInstance({ pattern: "EEE d MMM yyyy" });

function parse(iso: string | null | undefined): Date | null {
    if (typeof iso !== "string" || !iso) {
        return null;
    }
    const at = new Date(iso);
    return Number.isNaN(at.getTime()) ? null : at;
}

const dayNumber = (d: Date): number => Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()) / 86400000;

export function whenPhrase(iso: string | null | undefined, now: Date): Phrase | null {
    const at = parse(iso);
    if (!at) {
        return null;
    }
    const time = TIME.format(at);
    switch (dayNumber(at) - dayNumber(now)) {
        case 0: return { key: "whenToday", args: [time] };
        case 1: return { key: "whenTomorrow", args: [time] };
        case -1: return { key: "whenYesterday", args: [time] };
        default:
            return {
                key: "whenOtherDay",
                args: [(at.getFullYear() === now.getFullYear() ? DAY : DAY_YEAR).format(at), time]
            };
    }
}

export function waitingPhrase(item: { created_at: string | null }, now: Date): Phrase | null {
    const when = whenPhrase(item.created_at, now);
    return when ? { key: "waitingSince", args: [when] } : null;
}

export function expiresPhrase(item: { expires_at: string | null }, now: Date): Phrase | null {
    if (!item.expires_at) {
        return { key: "doesNotExpire", args: [] };
    }
    const when = whenPhrase(item.expires_at, now);
    if (!when) {
        return null;
    }
    const past = new Date(item.expires_at).getTime() <= now.getTime();
    return { key: past ? "expiredWhen" : "expiresWhen", args: [when] };
}

/**
 * Who decided: "Name (user id)" when a name is stored, else the user id alone
 * (a name without a user id: the name). Text only, never markup.
 */
export function deciderPhrase(by: string | null | undefined, name: string | null | undefined): string | Phrase {
    const id = typeof by === "string" ? by : "";
    const shown = typeof name === "string" ? name.trim() : "";
    if (id && shown) {
        return { key: "deciderNamed", args: [shown, id] };
    }
    return id || shown;
}

/** "Answered by Ann (ann) · today at 10:00": the status, by whom when known, when when known. */
export function decidedPhrase(
    item: {
        status: string; kind: string; decided_by: string | null; decided_by_name?: string | null;
        decided_at: string | null;
    }, now: Date
): Phrase {
    const status: Phrase = { key: statusKey(item.status, item.kind), args: [] };
    const by = deciderPhrase(item.decided_by, item.decided_by_name);
    const when = whenPhrase(item.decided_at, now);
    if (by && when) {
        return { key: "decidedByWhen", args: [status, by, when] };
    }
    if (by) {
        return { key: "decidedBy", args: [status, by] };
    }
    return when ? { key: "decidedWhen", args: [status, when] } : status;
}
