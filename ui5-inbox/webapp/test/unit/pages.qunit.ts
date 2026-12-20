/**
 * The two HTML pages that start the app. ComponentSupport builds the
 * ComponentContainer from the component div's data-* attributes; without
 * data-height="100%" the container gets no height, the FlexibleColumnLayout
 * inside it is a few pixels tall and the inbox shows nothing (seen on a
 * landscape: the div's own style="height: 100%" does not reach the container).
 * The fake backend page must start the app the same way, so a local look
 * matches the deployed page.
 */

QUnit.module("pages");

async function componentDiv(path: string): Promise<Element | null> {
    const url = sap.ui.require.toUrl(`com/agent/inbox/${path}`);
    const response = await fetch(url);
    const html = await response.text();
    const doc = new DOMParser().parseFromString(html, "text/html");
    return doc.querySelector("[data-sap-ui-component]");
}

const ATTRIBUTES = ["data-name", "data-id", "data-settings", "data-height"];

QUnit.test("index.html gives the component container the full height", async function (assert) {
    const div = await componentDiv("index.html");
    assert.ok(div, "index.html has a component div");
    assert.strictEqual(div?.getAttribute("data-height"), "100%",
        "data-height=\"100%\" (ComponentSupport passes it to the container)");
});

QUnit.test("the fake backend page starts the app as index.html does", async function (assert) {
    const deployed = await componentDiv("index.html");
    const fake = await componentDiv("test/fakeBackend.html");
    assert.ok(fake, "test/fakeBackend.html has a component div");
    for (const name of ATTRIBUTES) {
        assert.strictEqual(fake?.getAttribute(name), deployed?.getAttribute(name), name);
    }
});
