import { activeLine, modelOptions } from "com/agent/admin/model/llmModel";

/** The bundle's texts, filled the way `getText(key, args)` fills them. */
const TEXTS: Record<string, string> = {
    modelCustom: "{0} (custom)",
    modelActiveLine: "Active: {0} · default: {1}",
    modelActiveLineNoDefault: "Active: {0}"
};

function text(key: string, args: string[] = []): string {
    return TEXTS[key].replace(/\{(\d)\}/g, (_all, index: string) => args[Number(index)]);
}

QUnit.module("llmModel: the items of the active model Select");

QUnit.test("a model on offer: the models on offer, nothing more", function (assert) {
    assert.deepEqual(
        modelOptions({ model_name: "gpt-4o", available: ["gpt-4o", "claude-opus-5"], default: "gpt-4o" }, text),
        [{ key: "gpt-4o", text: "gpt-4o" }, { key: "claude-opus-5", text: "claude-opus-5" }]);
});

QUnit.test("a model not on offer comes first, marked custom, under its own name", function (assert) {
    assert.deepEqual(
        modelOptions({ model_name: "my-deployment", available: ["gpt-4o"], default: "gpt-4o" }, text),
        [{ key: "my-deployment", text: "my-deployment (custom)" }, { key: "gpt-4o", text: "gpt-4o" }]);
});

QUnit.test("no list at all: the model in effect is the one item", function (assert) {
    assert.deepEqual(modelOptions({ model_name: "gpt-4o", available: [] }, text),
        [{ key: "gpt-4o", text: "gpt-4o (custom)" }]);
    assert.deepEqual(modelOptions({ model_name: "gpt-4o" }, text),
        [{ key: "gpt-4o", text: "gpt-4o (custom)" }], "an answer without `available`");
});

QUnit.test("what is no name is left out; a name twice is one item", function (assert) {
    assert.deepEqual(
        modelOptions({ model_name: "a", available: ["a", "", 3, null, "b", "a"] }, text),
        [{ key: "a", text: "a" }, { key: "b", text: "b" }]);
    assert.deepEqual(modelOptions({ model_name: 7, available: ["a"] }, text),
        [{ key: "a", text: "a" }], "a model name that is no string adds no item");
});

QUnit.module("llmModel: the line under the Select");

QUnit.test("the model in effect and the default", function (assert) {
    assert.strictEqual(activeLine({ model_name: "my-deployment", default: "gpt-4o" }, text),
        "Active: my-deployment · default: gpt-4o");
});

QUnit.test("no default in the answer: the model in effect only", function (assert) {
    assert.strictEqual(activeLine({ model_name: "gpt-4o" }, text), "Active: gpt-4o");
    assert.strictEqual(activeLine({ model_name: "gpt-4o", default: "" }, text), "Active: gpt-4o");
});

QUnit.test("no model in the answer: no line", function (assert) {
    assert.strictEqual(activeLine({ default: "gpt-4o" }, text), "");
});
