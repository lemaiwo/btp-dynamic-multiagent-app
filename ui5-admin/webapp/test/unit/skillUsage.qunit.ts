import { usedBy, usedByFull, usedByShort, usedByTooltip } from "com/agent/admin/model/skillUsage";

/** The bundle's texts, filled the way `getText(key, args)` fills them. */
const TEXTS: Record<string, string> = {
    skillUsedByNone: "not used",
    skillUsedByUnknown: "could not be read",
    skillUsedByMore: "{0} and {1} more"
};

function text(key: string, args: (string | number)[] = []): string {
    return TEXTS[key].replace(/\{(\d)\}/g, (_all, index: string) => String(args[Number(index)]));
}

const AGENTS = [
    { name: "btp-agent", skills: ["sap-notes", "abap"] },
    { name: "gmail-agent", skills: ["mail"] },
    { name: "notes-agent", skills: ["sap-notes"] }
];

QUnit.module("skillUsage: which agents attach a skill");

QUnit.test("the agents whose skills name it, in the order of the agents list", function (assert) {
    assert.deepEqual(usedBy("sap-notes", AGENTS), ["btp-agent", "notes-agent"]);
    assert.deepEqual(usedBy("mail", AGENTS), ["gmail-agent"]);
});

QUnit.test("an unattached skill is used by nobody", function (assert) {
    assert.deepEqual(usedBy("unused", AGENTS), []);
});

QUnit.test("the name is compared as the server stores it: exactly", function (assert) {
    assert.deepEqual(usedBy("SAP-NOTES", AGENTS), [], "no case folding");
    assert.deepEqual(usedBy("sap-notes ", AGENTS), [], "no trimming");
});

QUnit.test("agents without a readable skill list or name are skipped, a name only once", function (assert) {
    const agents = [
        { name: "a", skills: ["s"] },
        { name: "b" },
        { name: "c", skills: "s" },
        { skills: ["s"] },
        null,
        { name: "a", skills: ["s"] },
        { name: "d", skills: [1, "s"] }
    ];
    assert.deepEqual(usedBy("s", agents), ["a", "d"]);
});

QUnit.test("an agents answer that is not a list cannot tell", function (assert) {
    assert.strictEqual(usedBy("s", undefined), null);
    assert.strictEqual(usedBy("s", { items: [] }), null);
});

QUnit.module("skillUsage: the texts");

QUnit.test("the list's short text: none, up to three names, or three and a count", function (assert) {
    assert.strictEqual(usedByShort([], text), "not used");
    assert.strictEqual(usedByShort(["a"], text), "a");
    assert.strictEqual(usedByShort(["a", "b", "c"], text), "a, b, c");
    assert.strictEqual(usedByShort(["a", "b", "c", "d", "e"], text), "a, b, c and 2 more");
    assert.strictEqual(usedByShort(null, text), "could not be read");
});

QUnit.test("the detail's full text names every agent", function (assert) {
    assert.strictEqual(usedByFull([], text), "not used");
    assert.strictEqual(usedByFull(["a", "b", "c", "d", "e"], text), "a, b, c, d, e");
    assert.strictEqual(usedByFull(null, text), "could not be read");
});

QUnit.test("the tooltip names every agent, or nothing", function (assert) {
    assert.strictEqual(usedByTooltip(["a", "b", "c", "d"]), "a, b, c, d");
    assert.strictEqual(usedByTooltip([]), "");
    assert.strictEqual(usedByTooltip(null), "");
});
