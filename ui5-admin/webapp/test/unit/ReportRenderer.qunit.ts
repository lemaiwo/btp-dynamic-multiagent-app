import ReportRenderer from "com/agent/admin/service/ReportRenderer";

// renderMarkdown() deliberately throws unless marked and DOMPurify are loaded,
// so the suite must load them once up front. Keeping the guard is correct — it
// catches a real misuse — which is why the test adapts rather than the code.
QUnit.module("ReportRenderer.renderMarkdown", {
    before: async function () {
        await ReportRenderer.ensureLibraries();
    }
});

QUnit.test("renders GitHub-flavoured markdown tables", function (assert) {
    const html = ReportRenderer.renderMarkdown("| a | b |\n|---|---|\n| 1 | 2 |");
    assert.ok(html.indexOf("<table") > -1, "produces a table");
    assert.ok(html.indexOf("<td>1</td>") > -1, "produces cells");
});

QUnit.test("strips script tags", function (assert) {
    const html = ReportRenderer.renderMarkdown("hello <script>alert(1)</script>");
    assert.strictEqual(html.indexOf("<script"), -1, "no script element survives");
});

QUnit.test("strips the forbidden interactive tags", function (assert) {
    const html = ReportRenderer.renderMarkdown(
        "<form><input name='x'><button>go</button><select></select><textarea></textarea></form>"
    );
    ["<form", "<input", "<button", "<select", "<textarea"].forEach((tag) => {
        assert.strictEqual(html.indexOf(tag), -1, `${tag} is removed`);
    });
});

QUnit.test("strips style attributes and style elements", function (assert) {
    const html = ReportRenderer.renderMarkdown("<p style='color:red'>x</p><style>p{}</style>");
    assert.strictEqual(html.indexOf("style="), -1, "no style attribute survives");
    assert.strictEqual(html.indexOf("<style"), -1, "no style element survives");
});

QUnit.test("strips inline event handlers", function (assert) {
    const html = ReportRenderer.renderMarkdown("<img src=x onerror='alert(1)'>");
    assert.strictEqual(html.indexOf("onerror"), -1, "no event handler survives");
});

QUnit.test("an empty report renders as empty, not as 'undefined'", function (assert) {
    assert.strictEqual(ReportRenderer.renderMarkdown(""), "");
});

/** The rendered HTML as a detached tree, to look at elements and attributes. */
function treeOf(html: string): HTMLElement {
    const holder = document.createElement("div");
    holder.innerHTML = html;
    return holder;
}

QUnit.test("removes a javascript: href from a link and keeps its text", function (assert) {
    const tree = treeOf(ReportRenderer.renderMarkdown("[click](javascript:alert(1)) and <a href=\"javascript:alert(2)\">two</a>"));
    assert.strictEqual(tree.innerHTML.toLowerCase().indexOf("javascript:"), -1, "no javascript: URL survives");
    tree.querySelectorAll("a").forEach((link) => {
        assert.notOk((link.getAttribute("href") ?? "").toLowerCase().startsWith("javascript:"), "the link has no javascript: href");
    });
    assert.ok(tree.textContent?.indexOf("two") !== -1, "the link text stays");
});

QUnit.test("keeps the href of an https:// link", function (assert) {
    const tree = treeOf(ReportRenderer.renderMarkdown("[docs](https://example.com/guide)"));
    const link = tree.querySelector("a");
    assert.ok(link, "the link is rendered");
    assert.strictEqual(link?.getAttribute("href"), "https://example.com/guide", "with its href");
});

QUnit.test("a mermaid fence keeps the code.language-mermaid the diagram renderer looks for", function (assert) {
    const tree = treeOf(ReportRenderer.renderMarkdown("```mermaid\ngraph TD; A-->B\n```"));
    const fence = tree.querySelector("pre > code.language-mermaid");
    assert.ok(fence, "pre > code.language-mermaid is there");
    assert.strictEqual(fence?.textContent?.trim(), "graph TD; A-->B", "with the diagram's text");
});
