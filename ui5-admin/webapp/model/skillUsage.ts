/**
 * Which agents attach a skill: the "Used by" of the Skills list and of the
 * skill page.
 *
 * The server has no where-used route for skills: an agent names its skills
 * in `skills` (`AgentConfig.skills` of `GET /admin/api/agents`) and attaches
 * a skill by its exact name, so the answer is read from the agents list,
 * compared exactly as stored (no trimming, no case folding).
 */

export type TextFn = (key: string, args?: (string | number)[]) => string;

/** How many names the list shows before it counts the rest. */
export const SHOWN_NAMES = 3;

/**
 * The names of the agents whose `skills` list the skill, in the order of the
 * agents list, each once; `null` when the agents answer is not a list (the
 * agents could not be read, so nothing can be said).
 */
export function usedBy(skillName: string, agents: unknown): string[] | null {
    if (!Array.isArray(agents)) {
        return null;
    }
    const names: string[] = [];
    agents.forEach((agent: unknown) => {
        if (agent === null || typeof agent !== "object") {
            return;
        }
        const { name, skills } = agent as { name?: unknown; skills?: unknown };
        if (typeof name !== "string" || !Array.isArray(skills)) {
            return;
        }
        if (skills.includes(skillName) && !names.includes(name)) {
            names.push(name);
        }
    });
    return names;
}

/** The list's cell: "not used", up to three names, or three and how many more. */
export function usedByShort(names: string[] | null, text: TextFn): string {
    if (names === null) {
        return text("skillUsedByUnknown");
    }
    if (names.length === 0) {
        return text("skillUsedByNone");
    }
    if (names.length <= SHOWN_NAMES) {
        return names.join(", ");
    }
    return text("skillUsedByMore", [names.slice(0, SHOWN_NAMES).join(", "), names.length - SHOWN_NAMES]);
}

/** The skill page's line: every agent by name. */
export function usedByFull(names: string[] | null, text: TextFn): string {
    if (names === null) {
        return text("skillUsedByUnknown");
    }
    return names.length === 0 ? text("skillUsedByNone") : names.join(", ");
}

/** The list cell's tooltip: every agent by name, or nothing. */
export function usedByTooltip(names: string[] | null): string {
    return names?.join(", ") ?? "";
}
