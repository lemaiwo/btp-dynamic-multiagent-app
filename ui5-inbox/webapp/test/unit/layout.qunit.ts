import { isSingleColumn, layoutFor } from "com/agent/inbox/model/layout";

QUnit.module("layout");

QUnit.test("a desktop opens two columns, the detail the larger one", function (assert) {
    assert.strictEqual(layoutFor("list", false), "TwoColumnsMidExpanded");
    assert.strictEqual(layoutFor("item", false), "TwoColumnsMidExpanded");
    assert.strictEqual(layoutFor("item", false, "TwoColumnsBeginExpanded"), "TwoColumnsBeginExpanded",
        "the semantic helper's two-column layout wins");
});

QUnit.test("a phone shows the list alone, the detail in full screen", function (assert) {
    assert.strictEqual(layoutFor("list", true), "OneColumn");
    assert.strictEqual(layoutFor("item", true), "MidColumnFullScreen");
});

QUnit.test("one column on a phone or where only one column fits", function (assert) {
    assert.ok(isSingleColumn(true, 3));
    assert.ok(isSingleColumn(false, 1));
    assert.ok(isSingleColumn(false, 0));
    assert.notOk(isSingleColumn(false, 2));
    assert.notOk(isSingleColumn(false, 3));
});
