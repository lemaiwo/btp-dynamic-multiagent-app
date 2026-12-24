"""Tests for the admin UI (templates/admin.html).

Covers three layers, since we don't have a real browser available:

1. **HTML structure** — parse the rendered /admin page and assert that
   every control the JS binds to is present with the correct id/attrs.
2. **JavaScript validity** — extract the inline <script> and run
   `node --check` to catch syntax errors in the admin UI logic.
3. **UI flow simulation** — discover every `api(...)` call in the JS,
   verify each targets a real backend endpoint, and then replay the
   exact request sequence that each user-visible button performs
   against the live ASGI app — so we can prove the UI contract
   (endpoint, method, payload shape, response shape) is consistent
   end-to-end.

Run:  python tests/test_admin_ui.py
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Isolated SQLite, no CF/XSUAA bindings
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)
# A developer .env may set this. Set it EMPTY rather than popping it: app.py
# calls load_dotenv(), which fills in vars that are absent but never overrides
# ones already present. Empty means "no allowlist", i.e. the default rule.
os.environ["MCP_URL_ALLOWLIST"] = ""

# ---------------------------------------------------------------------------
# Same stubs as the API test so the app can boot without AICORE/MCP
# ---------------------------------------------------------------------------
import agents.shared as shared  # noqa: E402


class _FakeModel:
    model_name = "fake"


shared.get_model = lambda name=None: _FakeModel()  # type: ignore[assignment]
_real_create_mcp_server = shared.create_mcp_server
shared.create_mcp_server = lambda name, base_url, *a, **k: object()  # type: ignore[assignment]
# Kept so tests/conftest.py can undo this stub for suites that need the real one.
shared.create_mcp_server._unpatched = _real_create_mcp_server  # type: ignore[attr-defined]

import pydantic_ai  # noqa: E402

_orig_init = pydantic_ai.Agent.__init__


def _patched_init(self, model=None, **kwargs):  # type: ignore[no-untyped-def]
    kwargs.pop("toolsets", None)
    _orig_init(self, model="test", **kwargs)


_patched_init._unpatched = _orig_init  # type: ignore[attr-defined]  # see tests/conftest.py
pydantic_ai.Agent.__init__ = _patched_init  # type: ignore[method-assign]


def _fake_to_web(self, *args, **kwargs):  # type: ignore[no-untyped-def]
    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"fake-chat"})

    return app


pydantic_ai.Agent.to_web = _fake_to_web  # type: ignore[method-assign]

from httpx import ASGITransport, AsyncClient  # noqa: E402

import app as app_module  # noqa: E402


# ---------------------------------------------------------------------------
# Mini HTML collector — gathers (tag, attrs, text) triples we care about
# ---------------------------------------------------------------------------
class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict, str]] = []
        self.scripts: list[str] = []
        self._in_script = False
        self._script_buf: list[str] = []
        self._current_tag: str | None = None
        self._text_buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        self.elements.append((tag, d, ""))
        if tag == "script":
            self._in_script = True
            self._script_buf = []
        self._current_tag = tag
        self._text_buf = []

    def handle_endtag(self, tag):
        if tag == "script" and self._in_script:
            self.scripts.append("".join(self._script_buf))
            self._in_script = False
        if self._text_buf and self.elements:
            # Attach accumulated text to the most recent element of this tag
            for i in range(len(self.elements) - 1, -1, -1):
                if self.elements[i][0] == tag:
                    t, a, _ = self.elements[i]
                    self.elements[i] = (t, a, "".join(self._text_buf).strip())
                    break
            self._text_buf = []

    def handle_data(self, data):
        if self._in_script:
            self._script_buf.append(data)
        else:
            self._text_buf.append(data)


def find(collector: _Collector, tag: str, **attrs) -> tuple[str, dict, str] | None:
    for el in collector.elements:
        if el[0] != tag:
            continue
        if all(el[1].get(k) == v for k, v in attrs.items()):
            return el
    return None


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------
PASSED = 0
FAILED = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  PASS  {label}")
    else:
        FAILED += 1
        print(f"  FAIL  {label}   {detail}")


async def _run_lifespan(app, received, state):
    await app({"type": "lifespan"}, received.pop_left, state.append)


async def main() -> None:
    transport = ASGITransport(app=app_module.app)

    # Manual lifespan management
    lifespan_messages: list[dict] = []
    lifespan_incoming: list[dict] = [{"type": "lifespan.startup"}]

    async def receive():
        while not lifespan_incoming:
            await asyncio.sleep(0.05)
        return lifespan_incoming.pop(0)

    async def send(msg):
        lifespan_messages.append(msg)

    lifespan_task = asyncio.create_task(
        app_module.app({"type": "lifespan"}, receive, send)
    )
    for _ in range(50):
        if any(m["type"] == "lifespan.startup.complete" for m in lifespan_messages):
            break
        await asyncio.sleep(0.05)
    else:
        raise RuntimeError("Lifespan did not complete")

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        print("\n== 1. HTML structure ==")
        r = await client.get("/admin")
        assert r.status_code == 200, r.status_code
        html = r.text

        coll = _Collector()
        coll.feed(html)

        # Page chrome
        title = find(coll, "title")
        check("has <title>", title is not None and "Administration" in (title[2] or ""))
        h1 = find(coll, "h1")
        check("has header h1", h1 is not None and "Administration" in (h1[2] or ""))

        # Main action buttons (discovered by onclick attribute)
        onclicks = {
            e[1].get("onclick") for e in coll.elements if e[0] == "button"
        }
        for required in [
            "openAgentModal()",
            "openSkillModal()",
            "reloadRegistry()",
            "restartApp()",
            "exportConfig()",
            "saveAgent()",
            "closeAgentModal()",
            "saveSkill()",
            "closeSkillModal()",
            "saveOrchestrator()",
        ]:
            check(
                f"button onclick={required}",
                required in onclicks,
                f"present: {sorted(o for o in onclicks if o)}",
            )

        # Table structure
        check("agents tbody present", find(coll, "tbody", id="agents-tbody") is not None)
        check("skills tbody present", find(coll, "tbody", id="skills-tbody") is not None)
        check("workflows tbody present",
              find(coll, "tbody", id="workflows-tbody") is not None)
        check("workflow runs tbody present",
              find(coll, "tbody", id="workflow-runs-tbody") is not None)
        check("orchestrator textarea", find(coll, "textarea", id="orch-instructions") is not None)
        # Run prompts carry multi-line content (e.g. mermaid syntax templates the
        # model must copy). A single-line <input> silently strips the newlines on
        # paste, so the tag itself is the requirement, not just the id.
        check("run prompt is a textarea, not an input",
              find(coll, "textarea", id="agent-run-prompt") is not None)

        # Modal form fields
        for fid in ("agent-id", "agent-name", "agent-description",
                    "agent-instructions", "agent-enabled", "agent-run-prompt",
                    "agent-model-name",
                    "skill-id", "skill-name", "skill-description", "skill-content"):
            found = any(
                e[1].get("id") == fid for e in coll.elements
                if e[0] in ("input", "textarea", "select")
            )
            check(f"form field #{fid}", found)

        # Container divs the JS renders into
        for did in ("agent-mcp-servers", "agent-skills", "agent-peers"):
            check(
                f"container #{did}",
                any(e[0] == "div" and e[1].get("id") == did for e in coll.elements),
            )

        check(
            "model override is a select, not a free-text input",
            any(e[0] == "select" and e[1].get("id") == "agent-model-name"
                for e in coll.elements),
        )

        # --- workflow step cards + large text editor ---
        # The step instructions used to be a two-row textarea squeezed into
        # one flex line with six other controls. Each step is now a card with
        # a full-width instructions field, and every long-text field has an
        # Expand button that opens it in a large modal editor.
        check("text editor modal present",
              find(coll, "div", id="text-editor-modal") is not None)
        check("text editor modal reuses the page's modal styling",
              (find(coll, "div", id="text-editor-modal") or ("", {}, ""))[1]
              .get("class") == "modal-backdrop")
        check("text editor textarea present",
              find(coll, "textarea", id="text-editor-textarea") is not None)
        check("text editor title present",
              find(coll, "h3", id="text-editor-title") is not None)
        check("text editor Done button applies",
              (find(coll, "button", id="text-editor-done") or ("", {}, ""))[1]
              .get("onclick") == "closeTextEditor(true)")
        check("text editor Cancel button discards",
              (find(coll, "button", id="text-editor-cancel") or ("", {}, ""))[1]
              .get("onclick") == "closeTextEditor(false)")
        check("clicking the backdrop cancels the text editor",
              "closeTextEditor(false)" in
              (find(coll, "div", id="text-editor-modal") or ("", {}, ""))[1]
              .get("onclick", ""))
        check("text editor counter present",
              find(coll, "span", id="text-editor-counter") is not None)
        css = html[html.find("<style>"): html.find("</style>")]
        check("step card style defined", ".wf-step {" in css)
        check("step instructions get a readable min-height and line-height",
              re.search(r"textarea\.wf-step-instructions\s*\{[^}]*min-height:\s*10rem", css)
              is not None
              and re.search(r"textarea\.wf-step-instructions\s*\{[^}]*line-height:\s*1\.5", css)
              is not None
              and re.search(r"textarea\.wf-step-instructions\s*\{[^}]*font-size:\s*14px", css)
              is not None)
        check("text editor textarea fills the modal",
              re.search(r"#text-editor-textarea\s*\{[^}]*height:\s*calc\(94vh", css) is not None)
        check("text editor stacks above the workflow modal",
              re.search(r"#text-editor-modal\s*\{[^}]*z-index:\s*20", css) is not None)
        check("per-kind config editors use a two-column grid",
              re.search(r"\.wf-cfg-grid\s*\{[^}]*grid-template-columns:\s*1fr 1fr", css)
              is not None)

        # Import file input
        file_input = next(
            (e for e in coll.elements
             if e[0] == "input" and e[1].get("id") == "import-file"),
            None,
        )
        check(
            "file import input",
            file_input is not None and file_input[1].get("accept") == ".json",
        )

        # Toast container
        check("toast container", find(coll, "div", id="toast") is not None)

        # Modal backdrops
        check("agent modal", find(coll, "div", id="agent-modal") is not None)
        check("skill modal", find(coll, "div", id="skill-modal") is not None)

        # Back-to-chat link
        links = [e for e in coll.elements if e[0] == "a" and e[1].get("href") == "/"]
        check("back-to-chat link", len(links) > 0)

        # ------------------------------------------------------------------
        print("\n== report rendering assets ==")
        for name in ("marked.min.js", "purify.min.js", "mermaid.min.js"):
            check(f"{name} vendored", (ROOT / "static" / "vendor" / name).exists())

        # ------------------------------------------------------------------
        print("\n== 2. JavaScript validity ==")
        inline = [s for s in coll.scripts if s.strip()]
        check("exactly one inline <script>", len(inline) == 1, f"got {len(inline)}")
        js = inline[0]

        check("peers are collected on save", "collectAgentPeers()" in js)
        check("peer checkboxes are rendered", "renderAgentPeerChecks" in js)
        check(
            "an agent is not offered itself as a peer",
            "a.name !== currentName" in js,
        )
        check("model options are rendered", "renderAgentModelOptions" in js)
        check("workflow steps are collected on save", "collectWorkflowSteps()" in js)
        check("workflow branches are collected on save",
              "collectWorkflowBranches()" in js)
        check("run-now posts to the workflow run endpoint",
              "/workflows/${id}/run" in js or "/workflows/' + id + '/run" in js)

        if shutil.which("node") is None:
            check("node available", False, "node not on PATH, skipping syntax check")
        else:
            with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as f:
                # Wrap in a function so top-level `await` / DOM references are legal
                f.write("function _wrapper() {\n" + js + "\n}\n")
                js_path = f.name
            try:
                result = subprocess.run(
                    ["node", "--check", js_path],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                check(
                    "node --check passes",
                    result.returncode == 0,
                    result.stderr.strip()[:300],
                )
            finally:
                os.unlink(js_path)

            # --------------------------------------------------------------
            # renderAgentModelOptions() behavioral check: an unrepresented
            # stored override (fetch failed, or the model was undeployed
            # since the config was saved) must stay selected rather than
            # silently reverting to "" ("use the active model"), since a
            # save at that point would delete the override. This actually
            # *executes* the shipped function under real <select>.value
            # semantics, rather than just asserting the source text exists.
            auto_invoke = re.search(
                r"^loadSkills\(\);\nloadAgents\(\);\nloadWhoami\(\);"
                r"\nloadOrchestrator\(\);\nloadModel\(\);\s*$",
                js,
                re.MULTILINE,
            )
            check("found the trailing auto-invoke block to strip", auto_invoke is not None)
            js_no_autoinvoke = js[: auto_invoke.start()] if auto_invoke else js

            harness = r"""
'use strict';
const assert = require('node:assert');

// A real <select>: .value only "sticks" if a matching <option value="...">
// is present in .innerHTML, otherwise the browser resets it to "" -- that
// reset-to-blank is exactly the failure mode under test, so it must be
// modeled faithfully rather than stubbed as a plain property.
function makeSelectStub() {
    let html = '';
    let val = '';
    const optionValues = () => [...html.matchAll(/<option value="([^"]*)"/g)].map(m => m[1]);
    return {
        get innerHTML() { return html; },
        set innerHTML(h) {
            html = h;
            if (!optionValues().includes(val)) val = '';
        },
        get value() { return val; },
        set value(v) { val = optionValues().includes(v) ? v : ''; },
    };
}

const modelSelect = makeSelectStub();
const toastEl = { textContent: '', className: '' };
global.document = {
    getElementById(id) {
        if (id === 'agent-model-name') return modelSelect;
        if (id === 'toast') return toastEl;
        throw new Error('unstubbed getElementById: ' + id);
    },
};

""" + js_no_autoinvoke + r"""

async function main() {
    // Scenario 1: GET /admin/api/model fails outright.
    global.fetch = async () => ({ ok: false, json: async () => ({}) });
    await renderAgentModelOptions('gpt-4o-mini');
    assert.strictEqual(modelSelect.value, 'gpt-4o-mini',
        'scenario 1: override must survive a failed model fetch');
    assert.ok(modelSelect.innerHTML.includes('not currently available'),
        'scenario 1: the unavailable state must be shown, not hidden');
    assert.ok(toastEl.className.includes('error'),
        'scenario 1: a failed fetch must surface via toast');

    // Scenario 2: fetch succeeds, but the stored model isn't in the list
    // (e.g. its deployment was removed after the agent was configured).
    toastEl.className = '';
    global.fetch = async () => ({
        ok: true,
        json: async () => ({ available: ['other-model'], model_name: null, default: null }),
    });
    await renderAgentModelOptions('gpt-4o-mini');
    assert.strictEqual(modelSelect.value, 'gpt-4o-mini',
        'scenario 2: override must survive an undeployed model');
    assert.ok(modelSelect.innerHTML.includes('not currently available'),
        'scenario 2: the unavailable state must be shown, not hidden');
    assert.strictEqual(toastEl.className, '',
        'scenario 2: a successful fetch must not toast an error');

    // Scenario 3 (regression guard): a model that IS available selects
    // normally and gets no synthetic "(not currently available)" option.
    global.fetch = async () => ({
        ok: true,
        json: async () => ({ available: ['gpt-4o-mini', 'other-model'], model_name: null, default: null }),
    });
    await renderAgentModelOptions('gpt-4o-mini');
    assert.strictEqual(modelSelect.value, 'gpt-4o-mini');
    assert.ok(!modelSelect.innerHTML.includes('not currently available'),
        'scenario 3: a deployed model must not be flagged unavailable');

    // Scenario 4 (regression guard): blank override stays blank and means
    // "use the active model" -- no sentinel value is introduced.
    global.fetch = async () => ({
        ok: true,
        json: async () => ({ available: ['gpt-4o-mini'], model_name: null, default: null }),
    });
    await renderAgentModelOptions('');
    assert.strictEqual(modelSelect.value, '');

    console.log('all renderAgentModelOptions scenarios passed');
}

main().catch(err => { console.error(err); process.exitCode = 1; });
"""

            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                f.write(harness)
                harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", harness_path],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                check(
                    "renderAgentModelOptions preserves an unrepresented "
                    "override instead of silently blanking it",
                    result.returncode == 0,
                    (result.stdout + result.stderr).strip()[:500],
                )
            finally:
                os.unlink(harness_path)

            # --------------------------------------------------------------
            # showWorkflowRun() must actually render what a step produced.
            # WorkflowStepRun carries `output`/`error`, and the API returns
            # them, but nothing forces the renderer to read them -- this
            # proves the rendered HTML contains the (escaped) step output,
            # not just that the function exists.
            wf_run_harness = r"""
'use strict';
const assert = require('node:assert');

const detailEl = { innerHTML: '' };
global.document = {
    getElementById(id) {
        if (id === 'workflow-run-detail') return detailEl;
        throw new Error('unstubbed getElementById: ' + id);
    },
};

""" + js_no_autoinvoke + r"""

async function main() {
    global.fetch = async () => ({
        ok: true,
        json: async () => ({
            run: {
                id: 'run-1', workflow_name: 'mail-triage', status: 'success',
                trigger: 'manual', started_at: null, finished_at: null,
                summary: null, error: null,
            },
            items: [],
            steps: [
                {
                    id: 'step-1', item_run_id: null, branch_key: null,
                    position: 1, agent_name: 'reader', status: 'success',
                    output: 'found 3 <urgent> mails', error: null,
                },
            ],
        }),
    });
    await showWorkflowRun('run-1');
    assert.ok(
        detailEl.innerHTML.includes('found 3 &lt;urgent&gt; mails'),
        'a step\'s output must reach the rendered run detail, HTML-escaped',
    );
    assert.ok(
        !detailEl.innerHTML.includes('found 3 <urgent> mails'),
        'step output must be escaped, not injected raw',
    );

    console.log('showWorkflowRun output-rendering scenario passed');
}

main().catch(err => { console.error(err); process.exitCode = 1; });
"""

            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                f.write(wf_run_harness)
                wf_run_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", wf_run_harness_path],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                check(
                    "showWorkflowRun() renders a step's output, escaped",
                    result.returncode == 0,
                    (result.stdout + result.stderr).strip()[:500],
                )
            finally:
                os.unlink(wf_run_harness_path)

            # --------------------------------------------------------------
            # The workflow editor round trip. Opening a saved workflow for
            # edit and saving it unchanged must produce the same definition:
            # branches, and every step's agent, branch and position.
            #
            # The regression this pins down: addWorkflowStepRow marked an
            # <option> selected only on an exact name match, so a step whose
            # agent no longer exists matched nothing and the browser selected
            # the FIRST option. collectWorkflowSteps submitted that
            # substitute, validation passed (a real, enabled agent) and the
            # save succeeded with a success toast -- leaving the step running
            # a different agent, unattended, under a different principal.
            #
            # Run under jsdom, not a hand-rolled stub: <select> selectedness
            # with a selected-but-disabled option is exactly the browser
            # behaviour the fix relies on, so it must not be modelled by hand.
            editor_harness = r"""
'use strict';
const assert = require('node:assert');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(`<!doctype html><html><body>
  <div id="toast"></div>
  <div id="workflow-modal"></div>
  <span id="workflow-modal-title"></span>
  <input id="workflow-id"><input id="workflow-name">
  <input id="workflow-description"><input id="workflow-api-slug">
  <input id="workflow-run-as"><input id="workflow-timeout">
  <input id="workflow-max-parallel">
  <select id="workflow-on-unknown-branch">
    <option value="fail">fail</option><option value="skip">skip</option>
  </select>
  <input type="checkbox" id="workflow-skip-seen">
  <input type="checkbox" id="workflow-enabled">
  <div id="workflow-branches"></div>
  <div id="workflow-steps"></div>
</body></html>`);
global.window = dom.window;
global.document = dom.window.document;

""" + js_no_autoinvoke + r"""

const DEF = {
    id: 7, name: 'mail-triage', description: 'triage', api_slug: 'mt',
    run_as_principal: 'svc@example.com', run_timeout_seconds: 1200,
    skip_seen_items: false, max_parallel_items: 2,
    on_unknown_branch: 'skip', enabled: true,
    branches: [
        {key: 'abap', description: 'ABAP dumps', position: 1},
        {key: 'fiori', description: 'UI issues', position: 2},
    ],
    steps: [
        {branch_key: null, position: 1, agent_name: 'reader',
         instructions: 'triage', fan_out: true, step_timeout_seconds: 300},
        {branch_key: null, position: 2, agent_name: 'drafter',
         instructions: 'draft', fan_out: false, step_timeout_seconds: 400},
        {branch_key: 'abap', position: 1, agent_name: 'abap',
         instructions: 'read the dump', fan_out: false, step_timeout_seconds: 500},
        {branch_key: 'abap', position: 2, agent_name: 'drafter',
         instructions: 'summarize', fan_out: false, step_timeout_seconds: 600},
        {branch_key: 'fiori', position: 1, agent_name: 'reader',
         instructions: 'check the UI', fan_out: false, step_timeout_seconds: 700},
    ],
};

let saved = null;
global.fetch = async (url, opts = {}) => {
    if ((opts.method || 'GET') === 'GET') {
        return { ok: true, json: async () => DEF };
    }
    saved = JSON.parse(opts.body);
    return { ok: true, json: async () => ({}) };
};
// The save's trailing refresh would re-fetch the list; nothing here needs it.
loadWorkflows = async () => {};

const shape = steps => steps.map(s => [
    s.branch_key, s.position, s.agent_name, s.instructions,
    s.fan_out, s.step_timeout_seconds,
]);

async function main() {
    // 1. Every agent still exists: an unchanged save must be a no-op.
    allAgents = [{name: 'reader'}, {name: 'abap'}, {name: 'drafter'}];
    saved = null;
    await editWorkflow(7);
    await saveWorkflow();
    assert.ok(saved, 'an unchanged save must post a body');
    assert.deepStrictEqual(
        saved.branches.map(b => [b.key, b.description, b.position]),
        DEF.branches.map(b => [b.key, b.description, b.position]),
        'branches must survive the edit round trip',
    );
    assert.deepStrictEqual(
        shape(saved.steps), shape(DEF.steps),
        'every step must survive with its agent, branch and position',
    );

    // 2. 'reader' and 'abap' have been deleted since the workflow was saved.
    //    Their steps must submit the missing names, so the server rejects the
    //    save -- never a silent substitution.
    allAgents = [{name: 'drafter'}, {name: 'zzz-other'}];
    saved = null;
    await editWorkflow(7);
    await saveWorkflow();
    assert.deepStrictEqual(
        saved.steps.map(s => s.agent_name),
        DEF.steps.map(s => s.agent_name),
        'a step whose agent no longer exists must keep naming it',
    );
    assert.ok(
        !saved.steps.some(s => s.agent_name === 'zzz-other'),
        'no step may be retargeted at whatever happens to be listed first',
    );

    console.log('workflow editor round-trip scenarios passed');
}

main().catch(err => { console.error(err); process.exitCode = 1; });
"""

            # dir=ROOT so `require('jsdom')` resolves against the repo's
            # node_modules; a system temp dir has none.
            with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False, dir=str(ROOT)
            ) as f:
                f.write(editor_harness)
                editor_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", editor_harness_path],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                check(
                    "the workflow editor round-trips steps, and never "
                    "silently retargets a deleted agent",
                    result.returncode == 0,
                    (result.stdout + result.stderr).strip()[:600],
                )
            finally:
                os.unlink(editor_harness_path)

            # --- step kinds ---
            # Non-agent steps (condition/transform/http/python) carry a kind
            # and a config instead of an agent. The editor must round-trip
            # each kind's config, build a config for a row whose kind was
            # switched in the UI, and refuse to submit a malformed headers
            # JSON rather than silently sending nothing.
            check("step kind selector is rendered per row", "wf-step-kind" in js)
            check("step kinds mirror the server's set",
                  "['agent', 'condition', 'transform', 'http', 'python', 'approval', 'input']" in js)
            kinds_harness = r"""
'use strict';
const assert = require('node:assert');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(`<!doctype html><html><body>
  <div id="toast"></div>
  <div id="workflow-modal"></div>
  <span id="workflow-modal-title"></span>
  <input id="workflow-id"><input id="workflow-name">
  <input id="workflow-description"><input id="workflow-api-slug">
  <input id="workflow-run-as"><input id="workflow-timeout">
  <input id="workflow-max-parallel">
  <select id="workflow-on-unknown-branch">
    <option value="fail">fail</option><option value="skip">skip</option>
  </select>
  <input type="checkbox" id="workflow-skip-seen">
  <input type="checkbox" id="workflow-enabled">
  <div id="workflow-branches"></div>
  <div id="workflow-steps"></div>
</body></html>`);
global.window = dom.window;
global.document = dom.window.document;

""" + js_no_autoinvoke + r"""

const COND = {rules: [{when: {source: 'json', field: 'issue.priority', op: 'equals',
                              value: 'High', case_sensitive: false},
                       then: {action: 'stop', output: 'Escalated {{item.id}}'}}],
              else: {action: 'continue', output: ''}};
const TF = {extract_json: 'issue.summary', regex: {pattern: 'a', replace: 'b', flags: 'i'},
            template: 'S: {{text}}', truncate: 200};
const HTTP = {destination: 'jira', method: 'POST', path: '/rest/api/2/issue/{{item.id}}/comment',
              query: {notify: 'false'}, headers: {'X-Trace': '1'}, body: '{"body": "{{text}}"}',
              content_type: 'application/json', timeout_seconds: 20, expect_status: [200, 201]};
const PY = {code: "output = text.upper()", timeout_seconds: 7};
const DEF = {
    id: 9, name: 'kinds', description: '', api_slug: '', run_as_principal: '',
    run_timeout_seconds: 1200, skip_seen_items: true, max_parallel_items: 1,
    on_unknown_branch: 'fail', enabled: true, branches: [],
    steps: [
        {branch_key: null, position: 1, kind: 'agent', agent_name: 'reader',
         instructions: 'read', fan_out: false, step_timeout_seconds: 300, config: {}},
        {branch_key: null, position: 2, kind: 'condition', agent_name: '',
         instructions: '', fan_out: false, step_timeout_seconds: 60, config: COND},
        {branch_key: null, position: 3, kind: 'transform', agent_name: '',
         instructions: '', fan_out: false, step_timeout_seconds: 60, config: TF},
        {branch_key: null, position: 4, kind: 'http', agent_name: '',
         instructions: '', fan_out: false, step_timeout_seconds: 60, config: HTTP},
        {branch_key: null, position: 5, kind: 'python', agent_name: '',
         instructions: '', fan_out: false, step_timeout_seconds: 60, config: PY},
    ],
};

let saved = null;
global.fetch = async (url, opts = {}) => {
    if ((opts.method || 'GET') === 'GET') {
        return { ok: true, json: async () => DEF };
    }
    saved = JSON.parse(opts.body);
    return { ok: true, json: async () => ({}) };
};
loadWorkflows = async () => {};

async function main() {
    allAgents = [{name: 'reader'}];

    // 1. Every kind's config survives open -> save unchanged.
    saved = null;
    await editWorkflow(9);
    await saveWorkflow();
    assert.ok(saved, 'save must post a body');
    assert.deepStrictEqual(saved.steps.map(s => s.kind),
        ['agent', 'condition', 'transform', 'http', 'python'], 'kinds round-trip');
    assert.deepStrictEqual(saved.steps[0].config, {}, 'an agent step sends an empty config');
    assert.strictEqual(saved.steps[0].agent_name, 'reader');
    assert.strictEqual(saved.steps[1].agent_name, '', 'a non-agent step sends no agent');
    assert.deepStrictEqual(saved.steps[1].config, COND, 'condition config round-trips');
    assert.deepStrictEqual(saved.steps[2].config, TF, 'transform config round-trips');
    assert.deepStrictEqual(saved.steps[3].config, HTTP, 'http config round-trips');
    assert.deepStrictEqual(saved.steps[4].config, PY, 'python config round-trips');
    assert.ok(saved.steps.every(s => s.position === saved.steps.indexOf(s) + 1),
        'positions are contiguous across kinds');

    // 2. The agent controls are hidden for a non-agent row, and shown for an agent row.
    const rows = Array.from(document.querySelectorAll('#workflow-steps .wf-step-row'));
    assert.strictEqual(rows[1].querySelector('.wf-step-agent').style.display, 'none',
        'the agent dropdown is hidden for a condition step');
    assert.strictEqual(rows[1].querySelector('.wf-step-config').style.display, '',
        'the config editor is shown for a condition step');
    assert.strictEqual(rows[0].querySelector('.wf-step-config').style.display, 'none',
        'the config editor is hidden for an agent step');

    // 3. Switching a fresh row to `python` builds its editor and collects its config.
    addWorkflowStepRow();
    const fresh = document.querySelectorAll('#workflow-steps .wf-step-row')[5];
    const kindSelect = fresh.querySelector('.wf-step-kind');
    kindSelect.value = 'python';
    onWorkflowStepKindChange(kindSelect);
    assert.ok(fresh.querySelector('.wf-py-code'), 'the python editor appears on kind change');
    assert.strictEqual(fresh.querySelector('.wf-step-agent').style.display, 'none');
    fresh.querySelector('.wf-py-code').value = 'output = len(text)';
    fresh.querySelector('.wf-py-timeout').value = '3';
    saved = null;
    await saveWorkflow();
    assert.deepStrictEqual(saved.steps[5],
        {branch_key: null, position: 6, kind: 'python', agent_name: '', instructions: '',
         fan_out: false, step_timeout_seconds: 600,
         config: {code: 'output = len(text)', timeout_seconds: 3}},
        'a row switched to python submits its code and timeout');

    // 4. Switching back to agent hides the editor and sends an agent step.
    kindSelect.value = 'agent';
    onWorkflowStepKindChange(kindSelect);
    assert.strictEqual(fresh.querySelector('.wf-step-config').style.display, 'none');
    saved = null;
    await saveWorkflow();
    assert.strictEqual(saved.steps[5].kind, 'agent');
    assert.deepStrictEqual(saved.steps[5].config, {});

    // 5. Malformed headers JSON on an http step is refused before the request.
    rows[3].querySelector('.wf-http-headers').value = '{not json';
    saved = null;
    let threw = false;
    try { await saveWorkflow(); } catch (e) { threw = true; }
    assert.ok(threw, 'a malformed headers JSON aborts the save');
    assert.strictEqual(saved, null, 'nothing was posted');
    assert.ok(document.getElementById('toast').textContent.includes('Step 4'),
        'the toast names the step');

    console.log('workflow step kinds editor scenarios passed');
}

main().catch(err => { console.error(err); process.exitCode = 1; });
"""
            with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False, dir=str(ROOT)
            ) as f:
                f.write(kinds_harness)
                kinds_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", kinds_harness_path],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                check(
                    "the workflow editor round-trips every step kind's config, "
                    "builds one on kind change, and refuses malformed JSON",
                    result.returncode == 0,
                    (result.stdout + result.stderr).strip()[:800],
                )
            finally:
                os.unlink(kinds_harness_path)

            # --- workflow step cards + text editor ---
            # Source-level contract first: the pieces the harness below
            # exercises must be the shipped ones, not lookalikes.
            step_row_src = re.search(
                r"function addWorkflowStepRow\(step\)\s*\{(.*?)\n\}", js, re.DOTALL)
            step_row_body = step_row_src.group(1) if step_row_src else ""
            check("step rows are cards", "'wf-step-row wf-step'" in step_row_body)
            check("step card has a header line and a body",
                  'class="wf-step-head"' in step_row_body
                  and 'class="wf-step-body"' in step_row_body)
            check("instructions are a full-width 8-row field",
                  re.search(r"textFieldHtml\('Instructions',\s*'wf-step-instructions'[^)]*rows:\s*8",
                            step_row_body, re.DOTALL) is not None)
            check("python code is a 12-row field with Expand",
                  re.search(r"textFieldHtml\('Code',\s*'wf-py-code'[^)]*rows:\s*12", js, re.DOTALL)
                  is not None)
            check("transform template is a 4-row field with Expand",
                  re.search(r"textFieldHtml\('Template',\s*'wf-tf-template'[^)]*rows:\s*4", js,
                            re.DOTALL) is not None)
            check("http body is a 4-row field with Expand",
                  re.search(r"textFieldHtml\('Body template',\s*'wf-http-body'[^)]*rows:\s*4", js,
                            re.DOTALL) is not None)
            check("autoGrow helper defined", "function autoGrow(textarea)" in js)
            check("openTextEditor is generic over its source textarea",
                  "function openTextEditor(sourceTextarea, title)" in js)
            check("Expand button opens the text editor",
                  'class="secondary small wf-expand-btn"' in js
                  and 'onclick="openTextEditorFor(this)"' in js)
            check("Esc cancels the text editor",
                  "event.key === 'Escape'" in js and "closeTextEditor(false)" in js)
            check("text editor wires and unwires its key handler",
                  "document.addEventListener('keydown', onTextEditorKeydown)" in js
                  and "document.removeEventListener('keydown', onTextEditorKeydown)" in js)
            check("editWorkflow re-measures textareas once the modal is visible",
                  re.search(r"function editWorkflow\(id\).*?classList\.add\('open'\);\s*(//[^\n]*\n\s*)*autoGrowAll\(",
                            js, re.DOTALL) is not None)
            check("step rows can be reordered",
                  "moveWorkflowStep(this, -1)" in step_row_body
                  and "moveWorkflowStep(this, 1)" in step_row_body)

            # Behavioural check under jsdom: the counter and autoGrow follow
            # the textarea, the Expand -> Done round trip writes back to the
            # source textarea and re-runs its listeners, Cancel and Esc do
            # not, and the reorder buttons change what collectWorkflowSteps
            # submits. jsdom does no layout, so scrollHeight is stubbed on
            # the element under test.
            cards_harness = r"""
'use strict';
const assert = require('node:assert');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(`<!doctype html><html><body>
  <div id="toast"></div>
  <div id="workflow-modal"></div>
  <span id="workflow-modal-title"></span>
  <input id="workflow-id"><input id="workflow-name">
  <input id="workflow-description"><input id="workflow-api-slug">
  <input id="workflow-run-as"><input id="workflow-timeout">
  <input id="workflow-max-parallel">
  <select id="workflow-on-unknown-branch">
    <option value="fail">fail</option><option value="skip">skip</option>
  </select>
  <input type="checkbox" id="workflow-skip-seen">
  <input type="checkbox" id="workflow-enabled">
  <div id="workflow-branches"></div>
  <div id="workflow-steps"></div>
  <div id="text-editor-modal" class="modal-backdrop">
    <h3 id="text-editor-title"></h3>
    <textarea id="text-editor-textarea"></textarea>
    <span id="text-editor-counter"></span>
  </div>
</body></html>`);
global.window = dom.window;
global.document = dom.window.document;

""" + js_no_autoinvoke + r"""

const DEF = {
    id: 3, name: 'cards', description: '', api_slug: '', run_as_principal: '',
    run_timeout_seconds: 1200, skip_seen_items: true, max_parallel_items: 1,
    on_unknown_branch: 'fail', enabled: true, branches: [],
    steps: [
        {branch_key: null, position: 1, kind: 'agent', agent_name: 'reader',
         instructions: 'line one\nline two\nline three', fan_out: true,
         step_timeout_seconds: 300, config: {}},
        {branch_key: null, position: 2, kind: 'agent', agent_name: 'drafter',
         instructions: 'draft it', fan_out: false, step_timeout_seconds: 400, config: {}},
        {branch_key: null, position: 3, kind: 'python', agent_name: '',
         instructions: '', fan_out: false, step_timeout_seconds: 60,
         config: {code: 'output = text', timeout_seconds: 5}},
    ],
};
let saved = null;
global.fetch = async (url, opts = {}) => {
    if ((opts.method || 'GET') === 'GET') return { ok: true, json: async () => DEF };
    saved = JSON.parse(opts.body);
    return { ok: true, json: async () => ({}) };
};
loadWorkflows = async () => {};

const modal = document.getElementById('text-editor-modal');
const modalTa = document.getElementById('text-editor-textarea');
const stubHeight = (el, h) => Object.defineProperty(el, 'scrollHeight', {configurable: true, get: () => h});
const fire = (el, type) => el.dispatchEvent(new window.Event(type, {bubbles: true}));
const key = (k, extra = {}) => document.dispatchEvent(
    new window.KeyboardEvent('keydown', Object.assign({key: k, bubbles: true}, extra)));
// jsdom runs no inline onclick= handlers, so the buttons are checked for
// the right wiring and their handlers are then invoked directly.
const expand = scope => {
    const btn = scope.querySelector('.wf-expand-btn');
    assert.strictEqual(btn.getAttribute('onclick'), 'openTextEditorFor(this)');
    openTextEditorFor(btn);
};
const press = (row, cls, fn) => {
    const btn = row.querySelector('.' + cls);
    assert.ok(btn.getAttribute('onclick').startsWith(fn + '('), cls + ' calls ' + fn);
    return btn;
};

async function main() {
    allAgents = [{id: 1, name: 'reader'}, {id: 2, name: 'drafter'}];
    await editWorkflow(3);
    const rows = () => Array.from(document.querySelectorAll('#workflow-steps .wf-step-row'));
    assert.strictEqual(rows().length, 3);

    // 1. Card layout: header + body, instructions in the body, counter filled.
    const card = rows()[0];
    assert.ok(card.classList.contains('wf-step'), 'row is a card');
    const head = card.querySelector('.wf-step-head');
    assert.ok(head.querySelector('.wf-step-agent'), 'agent select is in the header');
    assert.ok(head.querySelector('.wf-step-open-agent'), 'open-agent link is in the header');
    assert.ok(head.querySelector('.wf-step-timeout'), 'timeout is in the header');
    assert.strictEqual(head.querySelector('.wf-step-num').textContent, 'Step 1');
    assert.strictEqual(rows()[2].querySelector('.wf-step-num').textContent, 'Step 3');
    const ta = card.querySelector('.wf-step-body .wf-field textarea.wf-step-instructions');
    assert.ok(ta, 'instructions textarea lives in the card body as a text field');
    assert.strictEqual(ta.getAttribute('rows'), '8');
    assert.strictEqual(ta.value, 'line one\nline two\nline three');
    const counter = card.querySelector('.wf-field .wf-text-counter');
    assert.strictEqual(counter.textContent, '3 lines · 28 chars', 'counter reflects the loaded text');
    assert.ok(card.querySelector('.wf-field .wf-expand-btn'), 'Expand button next to the instructions');

    // 2. autoGrow follows the content on input, capped at 60vh (jsdom: 768px).
    stubHeight(ta, 300);
    ta.value = 'x';
    fire(ta, 'input');
    assert.strictEqual(ta.style.height, '302px', 'grows to scrollHeight');
    assert.strictEqual(counter.textContent, '1 line · 1 char', 'counter follows input');
    stubHeight(ta, 5000);
    fire(ta, 'input');
    assert.strictEqual(ta.style.height, Math.floor(768 * 0.6) + 'px', 'capped near 60vh');
    assert.strictEqual(ta.style.overflowY, 'auto', 'scrolls once capped');
    stubHeight(ta, 0);
    ta.value = 'kept';
    fire(ta, 'input');
    assert.strictEqual(ta.style.height, 'auto', 'no scrollHeight (hidden): left to CSS');

    // 3. Expand -> edit -> Done writes back and re-runs the source listeners.
    expand(card.querySelector('.wf-field'));
    assert.ok(modal.classList.contains('open'), 'text editor opens');
    assert.strictEqual(modalTa.value, 'kept', 'editor starts from the source text');
    assert.ok(document.getElementById('text-editor-title').textContent.includes('Instructions'));
    assert.ok(document.getElementById('text-editor-title').textContent.includes('Step 1'));
    modalTa.value = 'new\ntext';
    fire(modalTa, 'input');
    assert.strictEqual(document.getElementById('text-editor-counter').textContent, '2 lines · 8 chars');
    closeTextEditor(true);
    assert.ok(!modal.classList.contains('open'), 'Done closes the editor');
    assert.strictEqual(ta.value, 'new\ntext', 'Done writes back to the source textarea');
    assert.strictEqual(counter.textContent, '2 lines · 8 chars', 'source counter re-run');

    // 4. Expand -> edit -> Esc leaves the source untouched.
    expand(card.querySelector('.wf-field'));
    modalTa.value = 'discarded';
    key('Escape');
    assert.ok(!modal.classList.contains('open'), 'Esc closes the editor');
    assert.strictEqual(ta.value, 'new\ntext', 'Esc does not write back');
    // The key handler is gone once closed: Esc again must be a no-op.
    ta.value = 'after';
    key('Escape');
    assert.strictEqual(ta.value, 'after', 'no stale key handler');

    // 5. Expand -> edit -> Cancel leaves the source untouched too.
    expand(card.querySelector('.wf-field'));
    modalTa.value = 'also discarded';
    closeTextEditor(false);
    assert.strictEqual(ta.value, 'after', 'Cancel does not write back');
    // Ctrl+Enter applies.
    expand(card.querySelector('.wf-field'));
    modalTa.value = 'applied by key';
    key('Enter', {ctrlKey: true});
    assert.ok(!modal.classList.contains('open'));
    assert.strictEqual(ta.value, 'applied by key');

    // 6. Non-agent kinds: code/template/body are text fields with Expand,
    //    the agent body is hidden, and the Expand round trip reaches them.
    const py = rows()[2];
    assert.strictEqual(py.querySelector('.wf-step-agent-body').style.display, 'none');
    const code = py.querySelector('.wf-step-config .wf-field textarea.wf-py-code');
    assert.ok(code, 'python code is a text field');
    assert.strictEqual(code.getAttribute('rows'), '12');
    expand(py.querySelector('.wf-step-config'));
    assert.strictEqual(modalTa.value, 'output = text');
    modalTa.value = 'output = text.upper()';
    closeTextEditor(true);
    assert.strictEqual(code.value, 'output = text.upper()');
    const kindSelect = rows()[1].querySelector('.wf-step-kind');
    kindSelect.value = 'transform';
    onWorkflowStepKindChange(kindSelect);
    assert.strictEqual(rows()[1].querySelector('.wf-step-agent-body').style.display, 'none',
        'switching to a non-agent kind hides the instructions block');
    const tmpl = rows()[1].querySelector('.wf-field textarea.wf-tf-template');
    assert.ok(tmpl && tmpl.getAttribute('rows') === '4', 'transform template is a 4-row text field');
    assert.ok(tmpl.dataset.wired, 'a rebuilt editor is wired for autoGrow/counter');
    kindSelect.value = 'http';
    onWorkflowStepKindChange(kindSelect);
    const body = rows()[1].querySelector('.wf-field textarea.wf-http-body');
    assert.ok(body && body.getAttribute('rows') === '4', 'http body is a 4-row text field');
    assert.ok(rows()[1].querySelector('.wf-field textarea.wf-http-headers'), 'headers is a text field');
    kindSelect.value = 'agent';
    onWorkflowStepKindChange(kindSelect);
    assert.strictEqual(rows()[1].querySelector('.wf-step-agent-body').style.display, '',
        'switching back to agent shows the instructions block');

    // 7. Reordering: move step 3 up, then save; the submitted order follows.
    moveWorkflowStep(press(rows()[2], 'wf-step-up', 'moveWorkflowStep'), -1);
    assert.deepStrictEqual(rows().map(r => r.querySelector('.wf-step-num').textContent),
        ['Step 1', 'Step 2', 'Step 3'], 'renumbered after a move');
    assert.strictEqual(rows()[1].querySelector('.wf-step-kind').value, 'python');
    moveWorkflowStep(press(rows()[0], 'wf-step-up', 'moveWorkflowStep'), -1);  // no-op at the top
    assert.strictEqual(rows()[0].querySelector('.wf-step-agent').value, 'reader');
    saved = null;
    await saveWorkflow();
    assert.deepStrictEqual(saved.steps.map(s => [s.kind, s.position]),
        [['agent', 1], ['python', 2], ['agent', 3]], 'save reflects the new order');
    assert.strictEqual(saved.steps[0].instructions, 'applied by key',
        'the edited instructions are what gets saved');
    assert.strictEqual(saved.steps[1].config.code, 'output = text.upper()');
    removeWorkflowStep(press(rows()[1], 'wf-step-remove', 'removeWorkflowStep'));
    assert.deepStrictEqual(rows().map(r => r.querySelector('.wf-step-num').textContent),
        ['Step 1', 'Step 2'], 'renumbered after a remove');

    // 8. Fan-out cap: loaded, saved back, blank, disabled, refused.
    DEF.steps = [
        {branch_key: null, position: 1, kind: 'agent', agent_name: 'reader',
         instructions: 'x', fan_out: true, step_timeout_seconds: 300, config: {max_new_items: 8}},
        {branch_key: null, position: 2, kind: 'agent', agent_name: 'drafter',
         instructions: 'y', fan_out: false, step_timeout_seconds: 400, config: {}},
    ];
    await editWorkflow(3);
    const cap1 = rows()[0].querySelector('.wf-step-maxnew');
    const cap2 = rows()[1].querySelector('.wf-step-maxnew');
    assert.ok(cap1 && cap2, 'number input .wf-step-maxnew on agent rows');
    assert.strictEqual(cap1.value, '8');
    assert.strictEqual(cap1.disabled, false);
    assert.strictEqual(cap2.disabled, true, 'disabled unless fan-out is ticked');
    assert.ok(rows()[0].querySelector('.wf-step-maxnew-label').textContent.includes('max new items per run'));
    assert.strictEqual(cap1.title, 'Blank = no limit. Items beyond the limit wait for the next run.');
    saved = null;
    await saveWorkflow();
    assert.deepStrictEqual(saved.steps.map(s => s.config), [{max_new_items: 8}, {}]);
    cap1.value = '';
    saved = null;
    await saveWorkflow();
    assert.deepStrictEqual(saved.steps[0].config, {}, 'blank sends an empty config');
    const toastEl2 = document.getElementById('toast');
    for (const bad of ['0', '501', '2.5', '-3']) {
        cap1.value = bad;
        saved = null;
        await saveWorkflow();
        assert.strictEqual(saved, null, 'refused before the save: ' + bad);
        assert.strictEqual(toastEl2.textContent,
            'Max new items per run: a whole number from 1 to 500');
        toastEl2.textContent = '';
    }
    // Text a number input cannot parse ("8-", "1e") reads back as "" with
    // validity.badInput set. jsdom does not implement badInput, so it is
    // stubbed on the element: blank-with-bad-input is a refusal, not "no cap".
    cap1.value = '';
    Object.defineProperty(cap1, 'validity',
        {value: {badInput: true}, configurable: true});
    saved = null;
    await saveWorkflow();
    assert.strictEqual(saved, null, 'unparsable input is refused, not saved as no cap');
    assert.strictEqual(toastEl2.textContent,
        'Max new items per run: a whole number from 1 to 500');
    toastEl2.textContent = '';
    delete cap1.validity;
    cap1.value = '500';
    const fanBox = rows()[0].querySelector('.wf-step-fanout');
    fanBox.checked = false;
    onWorkflowFanOutChange(fanBox);
    assert.strictEqual(cap1.disabled, true);
    assert.strictEqual(cap1.value, '', 'unticking fan-out clears the cap');
    saved = null;
    await saveWorkflow();
    assert.deepStrictEqual(saved.steps[0].config, {});
    fanBox.checked = true;
    onWorkflowFanOutChange(fanBox);
    cap1.value = '500';
    await saveWorkflow();
    assert.deepStrictEqual(saved.steps[0].config, {max_new_items: 500});

    console.log('workflow step card / text editor scenarios passed');
}

main().catch(err => { console.error(err); process.exitCode = 1; });
"""
            with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False, dir=str(ROOT)
            ) as f:
                f.write(cards_harness)
                cards_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", cards_harness_path],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                check(
                    "step cards: counter and autoGrow follow the textarea, "
                    "Expand/Done writes back, Cancel/Esc do not, reorder is saved",
                    result.returncode == 0,
                    (result.stdout + result.stderr).strip()[:1200],
                )
            finally:
                os.unlink(cards_harness_path)

            # --------------------------------------------------------------
            # A name containing a quote and a parenthesis must round-trip
            # safely through the Delete buttons on all three tables. Before
            # this fix, the name was interpolated straight into an inline
            # onclick="...('...')" attribute: escapeHtml encodes `'` as
            # `&#39;`, but the browser HTML-decodes the attribute BEFORE
            # compiling it as JS, turning `&#39;` back into `'` -- so a
            # workflow/agent/skill named e.g. `x'); alert(1); //` broke out
            # of the string literal and ran arbitrary JS in anyone's admin
            # session who clicked Delete. This proves the real DOM wiring
            # (data-id/data-name read via addEventListener, not an inline
            # handler string) carries the name through intact and inert.
            xss_harness = r"""
'use strict';
const assert = require('node:assert');

// A minimal tbody stub: real enough to parse the <button ...> markup the
// shipped code writes via innerHTML and to let addEventListener/click work,
// without needing a full DOM. Entity decoding covers exactly the five
// entities escapeHtml() can produce, mirroring the browser's own
// attribute-value decoding that made the inline-onclick version exploitable.
function makeTbodyStub() {
    let buttons = [];
    function reparse(html) {
        buttons = [];
        const btnRe = /<button\b([^>]*)>/g;
        let m;
        while ((m = btnRe.exec(html))) {
            const attrs = m[1];
            const cls = (attrs.match(/class="([^"]*)"/) || [, ''])[1].split(/\s+/);
            const dataset = {};
            const dataRe = /data-([\w-]+)="([^"]*)"/g;
            let dm;
            while ((dm = dataRe.exec(attrs))) {
                const decoded = dm[2]
                    .replace(/&amp;/g, '&')
                    .replace(/&lt;/g, '<')
                    .replace(/&gt;/g, '>')
                    .replace(/&quot;/g, '"')
                    .replace(/&#39;/g, "'");
                const key = dm[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase());
                dataset[key] = decoded;
            }
            const listeners = {};
            buttons.push({
                classes: cls,
                dataset,
                addEventListener(type, cb) { listeners[type] = cb; },
                click() { if (listeners.click) listeners.click(); },
            });
        }
    }
    let html = '';
    return {
        get innerHTML() { return html; },
        set innerHTML(h) { html = h; reparse(h); },
        querySelectorAll(selector) {
            const cls = selector.replace('.', '');
            return buttons.filter(b => b.classes.includes(cls));
        },
    };
}

const wfTbody = makeTbodyStub();
const skillTbody = makeTbodyStub();
const agentTbody = makeTbodyStub();
global.document = {
    getElementById(id) {
        if (id === 'workflows-tbody') return wfTbody;
        if (id === 'skills-tbody') return skillTbody;
        if (id === 'agents-tbody') return agentTbody;
        throw new Error('unstubbed getElementById: ' + id);
    },
};

""" + js_no_autoinvoke + r"""

async function main() {
    const evilName = `o'Brien"'); alert(1); //`;
    let capturedMsg = null;
    global.confirm = (msg) => { capturedMsg = msg; return false; };

    // Workflows
    allWorkflows = [{id: 7, name: evilName, enabled: true, api_slug: '', _stepCount: 1}];
    renderWorkflows();
    const wfBtn = wfTbody.querySelectorAll('.delete-workflow-btn')[0];
    assert.strictEqual(wfBtn.dataset.name, evilName,
        'workflow name must round-trip through data-name intact');
    wfBtn.click();
    assert.ok(capturedMsg && capturedMsg.includes(evilName),
        'deleteWorkflow must receive the real name via dataset, not a mangled one');

    // Skills
    capturedMsg = null;
    allSkills = [{id: 3, name: evilName, description: 'x'}];
    renderSkillsTable();
    const skillBtn = skillTbody.querySelectorAll('.delete-skill-btn')[0];
    assert.strictEqual(skillBtn.dataset.name, evilName);
    skillBtn.click();
    assert.ok(capturedMsg && capturedMsg.includes(evilName));

    // Agents
    capturedMsg = null;
    global.fetch = async () => ({
        ok: true,
        json: async () => ([{
            id: 9, name: evilName, description: 'x',
            mcp_servers: [{url: 'https://x.example.com', auth_mode: 'jwt'}],
            skills: [], enabled: true, expose_api: false,
        }]),
    });
    await loadAgents();
    const agentBtn = agentTbody.querySelectorAll('.delete-agent-btn')[0];
    assert.strictEqual(agentBtn.dataset.name, evilName);
    agentBtn.click();
    assert.ok(capturedMsg && capturedMsg.includes(evilName));

    console.log('delete-button name round-trip scenario passed (no inline-onclick breakout)');
}

main().catch(err => { console.error(err); process.exitCode = 1; });
"""

            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                f.write(xss_harness)
                xss_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", xss_harness_path],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                check(
                    "delete buttons carry a quote-and-paren name safely "
                    "(no inline-onclick breakout)",
                    result.returncode == 0,
                    (result.stdout + result.stderr).strip()[:500],
                )
            finally:
                os.unlink(xss_harness_path)

        # ------------------------------------------------------------------
        print("\n== 3. fetch() call discovery ==")
        # The JS wraps every call in `api('/path', opts)` — extract paths
        api_call_re = re.compile(
            r"""api\s*\(\s*[`'"]([^`'"]+)[`'"]\s*(?:,\s*\{([^}]*)\})?""",
            re.DOTALL,
        )
        calls = api_call_re.findall(js)
        check("JS calls api(...) helper", len(calls) > 0, f"got {len(calls)}")

        # Substitute JS template literals (${...}) with a placeholder id
        def _normalize(path: str) -> tuple[str, str]:
            # method extraction from opts
            return path

        discovered: set[tuple[str, str]] = set()
        for path, opts in calls:
            method_match = re.search(r"method\s*:\s*['\"](\w+)['\"]", opts or "")
            method = (method_match.group(1) if method_match else "GET").upper()
            # Strip template placeholders
            norm = re.sub(r"\$\{[^}]+\}", "1", path)
            discovered.add((method, "/admin/api" + norm))

        print(f"     discovered {len(discovered)} (method, path) call sites:")
        for m, p in sorted(discovered):
            print(f"       {m:6} {p}")

        # Pre-create one agent so the id=1 endpoints return 200
        r = await client.post(
            "/admin/api/agents",
            json={
                "name": "uitest",
                "description": "UI-flow test agent.",
                "instructions": "You are a UI test agent.",
                "mcp_url": "https://uitest.cfapps.eu20-001.hana.ondemand.com",
                "enabled": True,
            },
        )
        assert r.status_code == 201
        uitest_id = r.json()["id"]

        # Pre-create one skill so the /skills/{id} endpoints return 200
        r = await client.post(
            "/admin/api/skills",
            json={
                "name": "uiskill",
                "description": "UI-flow test skill.",
                "content": "Follow the UI test procedure.",
            },
        )
        assert r.status_code == 201, r.text
        uiskill_id = r.json()["id"]

        # Pre-create one workflow (referencing the fixture agent above) and
        # trigger a run, so the id=1 endpoints -- including the run detail
        # view -- return 200 rather than 404.
        r = await client.post(
            "/admin/api/workflows",
            json={
                "name": "uiworkflow",
                "description": "UI-flow test workflow.",
                "api_slug": "uiworkflow",
                "steps": [
                    {"branch_key": None, "position": 1, "agent_name": "uitest",
                     "instructions": "do it", "fan_out": False,
                     "step_timeout_seconds": 600},
                ],
            },
        )
        assert r.status_code == 201, r.text
        uiworkflow_id = r.json()["id"]

        r = await client.post(f"/admin/api/workflows/{uiworkflow_id}/run")
        assert r.status_code in (200, 202), r.text
        uiworkflow_run_id = r.json()["run_id"]

        import agents.workflow_runner as _wr  # noqa: PLC0415

        await asyncio.gather(*[t for t in _wr._tasks if not t.done()],
                             return_exceptions=True)

        # A workflow whose second step is an approval, run until it waits, so
        # the approval routes the page calls are served for a real id.
        r = await client.post(
            "/admin/api/workflows",
            json={
                "name": "uiapproval",
                "description": "UI-flow approval workflow.",
                "api_slug": "uiapproval",
                "steps": [
                    {"branch_key": None, "position": 1, "kind": "transform",
                     "agent_name": "", "instructions": "", "fan_out": False,
                     "step_timeout_seconds": 600, "config": {"template": "to check"}},
                    {"branch_key": None, "position": 2, "kind": "approval",
                     "agent_name": "", "instructions": "", "fan_out": False,
                     "step_timeout_seconds": 600,
                     "config": {"title": "UI check", "expires_after_hours": 24}},
                ],
            },
        )
        assert r.status_code == 201, r.text
        r = await client.post(f"/admin/api/workflows/{r.json()['id']}/run")
        assert r.status_code in (200, 202), r.text
        uiapproval_run_id = r.json()["run_id"]
        await asyncio.gather(*[t for t in _wr._tasks if not t.done()],
                             return_exceptions=True)
        waiting = (await client.get("/admin/api/workflow-approvals")).json()
        run_state = (await client.get(f"/admin/api/workflow-runs/{uiapproval_run_id}")).text
        check("a run of the approval fixture workflow waits for an approval",
              len(waiting) == 1, run_state[:600])
        uiapproval_id = waiting[0]["id"] if waiting else "1"

        # We need the fixture agent to survive until the DELETE call, so
        # sort with DELETE last -- and the agent DELETE after the workflow
        # DELETE, because an agent a workflow step names cannot be deleted.
        def _order(item: tuple[str, str]) -> tuple[int, str, str]:
            method, path = item
            rank = 0
            if method == "DELETE":
                rank = 2 if "/agents/" in path else 1
            return (rank, method, path)

        for method, path in sorted(discovered, key=_order):
            test_path = path.replace("/agents/1", f"/agents/{uitest_id}")
            test_path = test_path.replace("/skills/1", f"/skills/{uiskill_id}")
            test_path = test_path.replace("/workflows/1", f"/workflows/{uiworkflow_id}")
            test_path = test_path.replace(
                "/workflow-runs/1", f"/workflow-runs/{uiworkflow_run_id}"
            )
            test_path = test_path.replace(
                "/workflow-approvals/1", f"/workflow-approvals/{uiapproval_id}"
            )
            body = None
            if method == "POST" and test_path.endswith("/decision"):
                body = {"decision": "approve"}
            elif method == "POST" and test_path.endswith("/skills"):
                body = {
                    "name": "flow-skill",
                    "description": "Created via UI flow test.",
                    "content": "Flow skill content.",
                }
            elif method == "PUT" and "/skills/" in test_path:
                body = {
                    "name": "uiskill",
                    "description": "Edited via UI flow test.",
                    "content": "Edited flow skill content.",
                }
            elif method == "PUT" and test_path.endswith("/model"):
                mr = await client.get("/admin/api/model")
                body = {"model_name": mr.json()["available"][0]}
            elif method == "POST" and test_path.endswith("/agents"):
                body = {
                    "name": f"flow_{uitest_id}_created",
                    "description": "Created via UI flow test.",
                    "instructions": "You are a flow test.",
                    "mcp_url": "https://flow.cfapps.eu20-001.hana.ondemand.com",
                    "enabled": True,
                }
            elif method == "PUT" and "/agents/" in test_path:
                body = {
                    "name": "uitest",
                    "description": "Edited via UI flow test.",
                    "instructions": "Edited.",
                    "mcp_url": "https://uitest.cfapps.eu20-001.hana.ondemand.com",
                    "enabled": True,
                }
            elif method == "PUT" and test_path.endswith("/orchestrator"):
                body = {"instructions": "UI flow orchestrator instructions."}
            elif method == "POST" and test_path.endswith("/workflows"):
                body = {
                    "name": "flow-workflow",
                    "description": "Created via UI flow test.",
                    "api_slug": "flow-workflow",
                    "steps": [
                        {"branch_key": None, "position": 1, "agent_name": "uitest",
                         "instructions": "do it", "fan_out": False,
                         "step_timeout_seconds": 600},
                    ],
                }
            elif method == "PUT" and "/workflows/" in test_path:
                body = {
                    "name": "uiworkflow",
                    "description": "Edited via UI flow test.",
                    "api_slug": "uiworkflow",
                    "steps": [
                        {"branch_key": None, "position": 1, "agent_name": "uitest",
                         "instructions": "edited", "fan_out": False,
                         "step_timeout_seconds": 600},
                    ],
                }
            elif method == "POST" and test_path.endswith("/import"):
                body = {
                    "orchestrator_instructions": "Imported.",
                    "agents": [
                        {
                            "name": "ui_import_1",
                            "description": "Imported UI test.",
                            "instructions": "Imported.",
                            "mcp_url": "https://ui-imp.cfapps.eu20-001.hana.ondemand.com",
                            "enabled": True,
                        }
                    ],
                    "replace": False,
                }

            if method == "DELETE" and "/agents/" in test_path:
                # Deleting an agent a workflow step names is refused (409)
                # by design, so the fixture workflows go first -- the same
                # order an operator has to follow.
                wr = await client.get("/admin/api/workflows")
                for w in wr.json():
                    await client.delete(f"/admin/api/workflows/{w['id']}")

            resp = await client.request(method, test_path, json=body)
            ok = resp.status_code in (200, 201, 204)
            check(
                f"{method} {test_path}",
                ok,
                f"status={resp.status_code} body={resp.text[:200]}",
            )

        # ------------------------------------------------------------------
        print("\n== 4. End-to-end UI flows ==")

        # 4a. "New agent" flow: openAgentModal() -> fill -> saveAgent() -> loadAgents()
        r = await client.post(
            "/admin/api/agents",
            json={
                "name": "ui_new_flow",
                "description": "Created by the UI new-agent flow.",
                "instructions": "You are the UI new flow.",
                "mcp_url": "https://uinew.cfapps.eu20-001.hana.ondemand.com",
                "enabled": True,
            },
        )
        check("flow: new agent created", r.status_code == 201)
        new_id = r.json()["id"]

        r = await client.get("/admin/api/agents")
        names_now = {a["name"] for a in r.json()}
        check("flow: new agent visible in table", "ui_new_flow" in names_now)

        # 4b. "Edit" flow: editAgent(id) -> PUT -> loadAgents()
        r = await client.get(f"/admin/api/agents/{new_id}")
        check("flow: edit loads current values", r.status_code == 200)
        payload = r.json()
        payload["description"] = "Edited via UI edit flow."
        r = await client.put(f"/admin/api/agents/{new_id}", json={
            "name": payload["name"],
            "description": payload["description"],
            "instructions": payload["instructions"],
            "mcp_url": payload["mcp_url"],
            "enabled": payload["enabled"],
        })
        check("flow: edit saves", r.status_code == 200)
        check("flow: edit persisted", r.json()["description"] == "Edited via UI edit flow.")

        # 4c. "Save orchestrator" flow
        r = await client.put("/admin/api/orchestrator",
                             json={"instructions": "Final orchestrator prompt."})
        check("flow: orchestrator save", r.status_code == 200)

        # 4d. "Reload agents" flow
        r = await client.post("/admin/api/reload")
        data = r.json() if r.status_code == 200 else {}
        check("flow: reload succeeds", r.status_code == 200 and data.get("status") == "reloaded")

        # 4e. "Export" flow — verifies the blob the UI turns into a download
        r = await client.get("/admin/api/export")
        check("flow: export status", r.status_code == 200)
        exp = r.json()
        check(
            "flow: export shape matches UI expectations",
            "version" in exp and "orchestrator_instructions" in exp and "agents" in exp,
            f"got keys={list(exp.keys())}",
        )

        # 4f. "Import merge" flow — same payload shape the JS builds
        r = await client.post("/admin/api/import", json={
            "orchestrator_instructions": exp["orchestrator_instructions"],
            "agents": [
                {
                    "name": "ui_merge_import",
                    "description": "Merged via UI import.",
                    "instructions": "Merged.",
                    "mcp_url": "https://ui-merge.cfapps.eu20-001.hana.ondemand.com",
                    "enabled": True,
                }
            ],
            "replace": False,
        })
        check("flow: import merge", r.status_code == 200 and r.json()["imported"] == 1)

        # 4g. "Delete" flow: confirm dialog -> DELETE -> loadAgents()
        r = await client.delete(f"/admin/api/agents/{new_id}")
        check("flow: delete 204", r.status_code == 204)
        r = await client.get("/admin/api/agents")
        names_after = {a["name"] for a in r.json()}
        check("flow: agent removed from table", "ui_new_flow" not in names_after)

        # 4h. "Restart app" flow — expects cf_restart.ok=false locally
        r = await client.post("/admin/api/restart")
        check(
            "flow: restart reports reload ok + cf fallback",
            r.status_code == 200
            and r.json().get("status") == "reloaded"
            and r.json().get("cf_restart", {}).get("ok") is False,
        )

        # 4i. Skill flows: create -> attach to agent -> reload -> delete detaches
        r = await client.post("/admin/api/skills", json={
            "name": "ui-skill-flow",
            "description": "Skill created by the UI flow test.",
            "content": "Follow the UI skill flow procedure.",
        })
        check("flow: skill created", r.status_code == 201, f"got {r.status_code}: {r.text}")
        flow_skill_id = r.json()["id"]

        r = await client.post("/admin/api/agents", json={
            "name": "ui_skill_agent",
            "description": "Agent with a skill.",
            "instructions": "You have a skill.",
            "mcp_url": "https://uiskill.cfapps.eu20-001.hana.ondemand.com",
            "skills": ["ui-skill-flow"],
            "enabled": True,
        })
        check("flow: agent with skill created", r.status_code == 201, f"got {r.status_code}: {r.text}")
        skill_agent_id = r.json()["id"]
        check("flow: agent lists skill", r.json()["skills"] == ["ui-skill-flow"])

        r = await client.post("/admin/api/reload")
        check("flow: reload with skill attached", r.status_code == 200)

        r = await client.delete(f"/admin/api/skills/{flow_skill_id}")
        check("flow: skill delete 204", r.status_code == 204)
        r = await client.get(f"/admin/api/agents/{skill_agent_id}")
        check("flow: skill detached from agent", r.json()["skills"] == [])
        r = await client.delete(f"/admin/api/agents/{skill_agent_id}")
        check("flow: skill agent cleanup", r.status_code == 204)

        # 4j. Validation — UI must surface backend validation as toast errors.
        # Non-BTP host must fail.
        r = await client.post("/admin/api/agents", json={
            "name": "bad_url",
            "description": "Non BTP host.",
            "instructions": "x",
            "mcp_url": "https://evil.example.com",
            "enabled": True,
        })
        check("flow: rejects non-BTP host", r.status_code == 422)
        err = r.json()
        check("flow: error body has detail for toast", "detail" in err)

        # ------------------------------------------------------------------
        print("\n== job runs UI ==")
        check("runs tab present", 'data-tab="runs"' in html)
        check("runs list container", 'id="runs-list"' in html)
        check("run-now button", "runAgentNow" in html)

        # run-as is an opaque XSUAA principal, so the UI must hand it over and
        # show whether that identity actually holds a token per OAuth2 server.
        check("whoami loaded on boot", "loadWhoami()" in html)
        check("use-my-identity button", 'id="agent-use-my-identity"' in html)
        check("whoami api used", "/admin/api/whoami" in html)
        check("credentials api used", "/credentials?principal=" in html)
        check("credentials panel", 'id="agent-credentials"' in html)
        check("connect button opens login", "function connectServer" in html)
        # Only ever open our own same-origin sign-in URL in a popup.
        check("connect guards the login url", "/^\\/oauth\\/login\\?/" in html)
        # The popup authorizes whoever is logged in — say so, or an admin
        # connects their own identity while believing they connected the
        # service account, which is the exact confusion this panel exists for.
        check("connect warns whose identity is used", "not as the id above" in html)
        check("runs api used", "/admin/api/runs" in html)
        check("exposure field expose_api", 'id="agent-expose-api"' in html)
        check("exposure field api_slug", 'id="agent-api-slug"' in html)
        check("run-as field", 'id="agent-run-as"' in html)
        check("expected-sections input removed", 'id="agent-expected-sections"' not in html)
        check("endpoint URL hint shown", "/api/agents/" in html)

        check("template loads marked", "/static/vendor/marked.min.js" in html)
        check("template loads purify", "/static/vendor/purify.min.js" in html)
        check("mermaid is NOT eagerly loaded",
              '<script src="/static/vendor/mermaid.min.js"' not in html)

        # An API-triggered run binds a technical principal and deliberately
        # never binds a user JWT, so an agent that is expose_api AND binds an
        # auth_mode="jwt" MCP server can only ever fail. The operator has no
        # way to know that from the form, so the hint must say it.
        hint = re.search(r"function updateEndpointHint\(\)\s*\{(.*?)\n\}", js, re.DOTALL)
        check("updateEndpointHint() found in JS", hint is not None)
        hint_body = hint.group(1) if hint else ""
        check(
            "hint inspects the auth modes",
            "mcp-auth-mode" in hint_body and "'jwt'" in hint_body,
            hint_body,
        )
        check(
            "hint gates the warning on expose_api",
            "agent-expose-api" in hint_body,
            hint_body,
        )
        check("hint warns about JWT forward", "Warning" in hint_body, hint_body)
        check(
            "auth mode change refreshes the hint",
            "toggleOauthFields(this); updateEndpointHint()" in html,
        )

        # --- destinations ---------------------------------------------------
        # Every built-in can run through a BTP destination. The server row
        # must offer the mode, carry the destination sub-form, and round-trip
        # each built-in's config block the way agents/db.py stores it.
        print("\n== destination servers ==")
        check("auth mode offers a BTP destination", '<option value="destination">' in html)
        check("destination name field", 'class="dest-destination"' in html)
        check("act-as-user switch", 'class="dest-user_context"' in html)
        check("destination config collected on save", "function collectDestinationConfig" in html)
        check("destination fields follow the built-in", "function syncDestinationFields" in html)
        check("collectMcpServers handles destination mode",
              "mode === 'destination'" in html and "collectDestinationConfig(r)" in html)

        # builtin:odata: the entry holds only the catalogue services the
        # agent may use and the write switch. This form decides both, so it
        # is checked as text, under jsdom, and against the live API.
        check("odata is a known destination built-in",
              "'builtin:odata':" in html and "['services', 'allow_write']" in html)
        check("odata services picker exists", 'class="dest-services"' in html)
        # A list box replaces the whole selection on one plain click or arrow
        # key; for a control that grants access that is a silent detach.
        check("the picker is a checkbox list, not a list box",
              "<select multiple" not in html and "dest-service-check" in html)
        check("the write switch is described as a standing grant", "standing grant" in html)
        check("odata write switch exists", 'class="dest-allow_write"' in html)
        check("the destination name can be hidden", "dest-field-destination" in html)
        check("write switch uses the approved wording",
              "Allow writes" in html
              and "Opens the write operations enabled in the catalogue for these services" in html
              and "this agent can only read" in html)
        check("the hint list names builtin:odata", "builtin:sapnotedetail, builtin:odata)" in html)
        # builtin:sharepoint: destination mode only on this page. Three pins
        # and the views as JSON; the server gate is the authority.
        check("sharepoint is a known destination built-in",
              "'builtin:sharepoint':" in html
              and "['site', 'library', 'path', 'views', 'upload_folder', 'allow_upload',\n"
                  "                              'documents_folder', 'register']," in html)
        check("sharepoint upload fields exist",
              'class="dest-upload_folder"' in html and 'class="dest-allow_upload"' in html)
        check("sharepoint documents folder and register fields exist",
              'class="dest-documents_folder"' in html and 'class="dest-register"' in html)
        register_hint = " ".join(html.split())
        check("the register hint says where comments go and what stops the updates",
              "People add comments only in the manual columns. An Excel note or comment, an extra "
              "sheet or a changed header stops the updates until it is removed." in register_hint)
        check("sharepoint views field exists", 'class="dest-views"' in html)
        check("the hint list names builtin:sharepoint", "builtin:smtp, builtin:sharepoint," in html)
        # The server refuses a pin with edge whitespace instead of repairing
        # it, so the page must send the three pins as typed.
        check("the sharepoint pins are collected apart from the trimmed text keys",
              "const DESTINATION_EXACT_KEYS = ['site', 'library', 'path', 'upload_folder', 'documents_folder', "
              "'workspace', 'branch'];"
              in html)
        # builtin:bitbucket: destination mode only, as a technical user. The
        # server refuses every other key and edge whitespace in a pin.
        check("bitbucket is a known destination built-in",
              "'builtin:bitbucket':" in html
              and "['workspace', 'repositories', 'branch', 'allow_comment', 'allow_approve', "
                  "'require_green_builds']" in html)
        check("bitbucket has its fields",
              all(f'class="dest-{k}"' in html for k in
                  ("workspace", "repositories", "branch", "allow_approve", "require_green_builds")))
        check("the hint list names builtin:bitbucket", "builtin:sharepoint, builtin:bitbucket," in html)
        # builtin:confluence: destination mode only, read-only, as a technical
        # user; a space pin and the REST prefix, no comment or user switch.
        check("confluence is a known destination built-in",
              "'builtin:confluence':" in html and "['spaces', 'api_base']" in html)
        check("confluence has its spaces field", 'class="dest-spaces"' in html)
        check("the hint list names builtin:confluence", "builtin:jira, builtin:confluence," in html)
        check("ariba is a destination built-in with its two event pins",
              "'builtin:ariba':         ['event_types', 'event_statuses']" in html)
        check("ariba has its pin fields",
              'class="dest-event_types"' in html and 'class="dest-event_statuses"' in html)
        check("the hint list names builtin:ariba", "builtin:confluence, builtin:ariba," in html)
        # builtin:git (addendum h of the web chat design): destination mode
        # only, as a technical user; provider, repositories, base branch,
        # prefix and two switches, collected by their own function.
        check("git is a known destination built-in",
              "'builtin:git':" in html
              and "['provider', 'repositories', 'base_branch', 'branch_prefix', 'allow_push', "
                  "'allow_pull_request']" in html)
        check("git is offered under its toolset name",
              "const GIT_TOOLSET_LABEL = 'Git repositories (GitHub, Bitbucket, GitLab)';" in html)
        check("git has its fields",
              all(f'class="dest-{k}"' in html for k in
                  ("provider", "base_branch", "branch_prefix", "allow_push", "allow_pull_request")))
        check("git provider select offers the three providers",
              '<option value="github">GitHub</option>' in html
              and '<option value="bitbucket">Bitbucket Cloud</option>' in html
              and '<option value="gitlab">GitLab</option>' in html)
        check("git switches use the approved wording",
              "Allow pushing to agent branches" in html and "Allow opening pull requests" in html)
        check("the hint list names builtin:git", "builtin:bitbucket, builtin:git, builtin:hana," in html)
        # builtin:hana: destination mode only, systems and one switch,
        # collected by their own function.
        check("hana is a known destination built-in",
              "'builtin:hana':" in html and "['systems', 'allow_select', 'allow_select_all']" in html
              and "const HANA_BUILTIN = 'builtin:hana';" in html
              and "function collectHanaConfig(row)" in html)
        check("hana is offered under its toolset name",
              "const HANA_TOOLSET_LABEL = 'SAP HANA (monitoring)';" in html)
        check("hana has its fields",
              'class="dest-systems"' in html and 'class="dest-allow_select"' in html
              and "Allow SELECT on monitoring views" in html
              and 'class="dest-allow_select_all"' in html
              and "Allow SELECT on all schemas (read-only)" in html
              and "const HANA_ALLOW_SELECT_ALL_CONFIRM = " in html)
        check("the hint list names builtin:hana", "builtin:git, builtin:hana, builtin:sapnotes," in html)
        check("the views placeholder shows a calendar view with its kinds",
              '"kinds": ["Presence", "Guard"]' in html)
        # A stored server on an auth mode this page does not offer (app_only,
        # made in the UI5 admin) is sent back as loaded, and the row says so.
        check("a server on a mode the page does not edit is kept as stored",
              "dataset.keptMode" in html and "It is saved as stored" in html)
        # builtin:ina (analytical queries): the entry is made in the UI5 admin.
        # This page knows the key so that a stored row is kept and marked, but
        # it does not offer the toolset: the hint list of what a new row can
        # be does not name it, and a row typed by hand is refused at save.
        check("ina is a known destination built-in, kept as stored",
              "'builtin:ina':" in html and "['queries']" in html
              and "Edited in the UI5 admin (Analytical queries)" in html)
        hint_line = next((ln for ln in js.splitlines()
                          if "A destination works with an https MCP server" in ln), "")
        check("a new row is not offered builtin:ina",
              "builtin:odata)" in js and hint_line != "" and "builtin:ina" not in hint_line
              and '<option value="builtin:ina"' not in html)
        # builtin:reconcile (migration reconciliation): auth mode none, its own
        # four keys, edited here as plain fields.
        check("reconcile's four keys are in the field map",
              re.search(r"'builtin:reconcile':\s+\['arc1_server', 'target', 'batch_size', "
                        r"'mismatch_cap'\]", html) is not None)
        for key in ("arc1_server", "target", "batch_size", "mismatch_cap"):
            check(f"reconcile field {key} is on the form",
                  f'dest-field-{key}"' in html and f'class="dest-{key}"' in html)
        check("the unknown-builtin hint does not carry a reconcile sentence",
              'builtin:reconcile runs on "None (public)" only.' not in js)
        check("api() call discovered: GET /admin/api/odata/services",
              ("GET", "/admin/api/odata/services") in discovered)
        for opener in ("openAgentModal", "editAgent"):
            m = re.search(rf"async function {opener}\([^)]*\)\s*\{{(.*?)\n\}}", js, re.DOTALL)
            check(f"{opener}() loads the OData catalogue",
                  m is not None and "loadODataCatalogue()" in m.group(1))
        # Catalogue text (titles, purposes) is admin-written: the picker is
        # built from DOM nodes, never from an HTML string.
        for fn in ("renderODataServiceChecks", "syncODataNotes", "syncODataRows"):
            m = re.search(rf"function {fn}\(.*?\n\}}", js, re.DOTALL)
            check(f"{fn}() builds no HTML from catalogue text",
                  m is not None and "innerHTML" not in m.group(0) and "textContent" in m.group(0))

        odata_agent_id = None
        odata_names = ["purchase-requisitions", "business-partners"]
        ina_agent_id = None
        ina_query_name = "ui-test-sales"
        reconcile_agent_id = None
        stored_reconcile = None
        try:
            # A stored entry, as GET /agents/{id} answers it, for the round trip
            # below: load it into the row, collect it, PUT it back unchanged.
            # odata_names is not in name order: the catalogue lists by name, so a
            # round trip that kept this order did not take it from the catalogue.
            for svc_name, as_user in zip(odata_names, (True, False)):
                r = await client.post("/admin/api/odata/services", json={
                    "name": svc_name, "title": svc_name.replace("-", " ").title(),
                    "purpose": "UI test service.",
                    "destination": "S4_ODATA_USER" if as_user else "S4_ODATA_TECH",
                    "user_context": as_user, "odata_version": "v2",
                    "service_path": "/sap/opu/odata/sap/ZUI_TEST_SRV",
                    "definition": {"entity_sets": [], "operations": []},
                })
                check(f"fixture OData service {svc_name} created",
                      r.status_code == 201, r.text[:300])
            odata_entry = {"url": "builtin:odata", "auth_mode": "destination",
                           "oauth": {"services": list(odata_names), "allow_write": True}}
            odata_agent = {
                "name": "uiodata", "description": "UI test agent with OData services.",
                "instructions": "You are a UI test agent.", "enabled": True,
                "mcp_servers": [odata_entry],
            }
            r = await client.post("/admin/api/agents", json=odata_agent)
            check("fixture agent with a builtin:odata entry created",
                  r.status_code == 201, r.text[:300])
            odata_agent_id = r.json().get("id") if r.status_code == 201 else None
            stored_odata = None
            if odata_agent_id is not None:
                r = await client.get(f"/admin/api/agents/{odata_agent_id}")
                stored_odata = r.json()["mcp_servers"]
                check("the stored entry holds the services in the saved order and the write switch",
                      len(stored_odata) == 1
                      and stored_odata[0]["oauth"].get("services") == odata_names
                      and stored_odata[0]["oauth"].get("allow_write") is True,
                      str(stored_odata))

            # builtin:ina: a registered query and an agent that names it, made
            # as the UI5 admin would. Its stored entry, as GET answers it, is
            # loaded into the row below and must come back unchanged.
            from agents.db import SessionLocal, create_ina_query
            async with SessionLocal() as s:
                await create_ina_query(s, {
                    "name": ina_query_name, "title": "UI test query", "purpose": "UI test query.",
                    "not_for": "Nothing else", "destination": "SIA_INA", "user_context": False,
                    "query": "ZQ_UI_TEST_01", "enabled": True,
                    "definition": {
                        "dimensions": [{"name": "0CALMONTH", "label": "Month",
                                        "key_field": "0CALMONTH.KEY"}],
                        "measures": [{"name": "0AMOUNT", "label": "Net amount", "unit": "EUR"}],
                        "variables": []},
                })
            ina_entry = {"url": "builtin:ina", "auth_mode": "destination",
                         "oauth": {"queries": [ina_query_name]}}
            ina_agent = {
                "name": "uiina", "description": "UI test agent with an analytical query.",
                "instructions": "You are a UI test agent.", "enabled": True,
                "mcp_servers": [ina_entry],
            }
            r = await client.post("/admin/api/agents", json=ina_agent)
            check("fixture agent with a builtin:ina entry created",
                  r.status_code == 201, r.text[:300])
            ina_agent_id = r.json().get("id") if r.status_code == 201 else None
            stored_ina = None
            if ina_agent_id is not None:
                r = await client.get(f"/admin/api/agents/{ina_agent_id}")
                stored_ina = r.json()["mcp_servers"]
                check("the stored entry is the url, the mode and the query names",
                      len(stored_ina) == 1 and stored_ina[0]["url"] == "builtin:ina"
                      and stored_ina[0]["auth_mode"] == "destination"
                      and stored_ina[0]["oauth"].get("queries") == [ina_query_name],
                      str(stored_ina))

            # builtin:reconcile: an agent with the entry and the ARC-1 server
            # entry it names, as the API stores it. Loaded into the rows below,
            # collected and saved again, it must come back unchanged.
            reconcile_entry = {"url": "builtin:reconcile", "auth_mode": "none",
                               "oauth": {"arc1_server": "https://arc1.example.hana.ondemand.com/mcp",
                                         "target": "SRC_1", "batch_size": "500",
                                         "mismatch_cap": "20000"}}
            reconcile_agent = {
                "name": "uirecon", "description": "UI test agent with a reconciliation entry.",
                "instructions": "You are a UI test agent.", "enabled": True,
                "mcp_servers": [reconcile_entry,
                                {"url": "https://arc1.example.hana.ondemand.com/mcp", "auth_mode": "oauth2",
                                 "oauth": {"dcr": True}}],
            }
            r = await client.post("/admin/api/agents", json=reconcile_agent)
            check("fixture agent with a builtin:reconcile entry created",
                  r.status_code == 201, r.text[:300])
            reconcile_agent_id = r.json().get("id") if r.status_code == 201 else None
            if reconcile_agent_id is not None:
                r = await client.get(f"/admin/api/agents/{reconcile_agent_id}")
                stored_reconcile = r.json()["mcp_servers"]
                check("the stored reconcile entry holds the four keys",
                      stored_reconcile[0]["url"] == "builtin:reconcile"
                      and stored_reconcile[0]["auth_mode"] == "none"
                      and {k: stored_reconcile[0]["oauth"].get(k)
                           for k in reconcile_entry["oauth"]} == reconcile_entry["oauth"],
                      str(stored_reconcile))

            if shutil.which("node") is not None:
                dest_harness = ("const STORED_ODATA = " + json.dumps(stored_odata) + ";\n"
                                + "const STORED_INA = " + json.dumps(stored_ina) + ";\n"
                                + "const STORED_RECONCILE = " + json.dumps(stored_reconcile) + ";\n") + r"""
'use strict';
const assert = require('node:assert');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(`<!doctype html><html><body>
  <div id="toast"></div>
  <div id="agent-mcp-servers"></div>
  <input id="agent-api-slug" value="">
  <input type="checkbox" id="agent-expose-api">
  <p id="agent-endpoint-hint"></p>
  <div id="agent-modal"></div>
  <input id="agent-id" value="7"><input id="agent-name" value="uiodata">
  <input id="agent-description" value="d"><textarea id="agent-instructions">i</textarea>
  <select id="agent-model-name"><option value="" selected></option></select>
  <input type="checkbox" id="agent-enabled" checked>
  <input type="checkbox" id="agent-expose-chat" checked>
  <select id="agent-tier"><option value="basic" selected>Basic</option><option value="advanced">Advanced</option></select>
  <input id="agent-run-as" value=""><input id="agent-run-prompt" value="">
  <input id="agent-run-timeout" value="1800">
  <div id="agent-skills"></div><div id="agent-peers"></div>
  <input type="checkbox" id="agent-deep-enabled"><input type="checkbox" id="agent-deep-planning">
  <input type="checkbox" id="agent-deep-scratchpad">
  <input type="checkbox" id="agent-deep-subagents">
  <input id="agent-deep-max-subagents" value="5"><input id="agent-deep-max-depth" value="1">
  <textarea id="agent-deep-instructions"></textarea>
  <input type="checkbox" id="agent-expose-invoke"><textarea id="agent-result-schema"></textarea>
  <input id="agent-invoke-media-types" value=""><input id="agent-invoke-max-mb" value="">
  <input id="agent-invoke-max-files" value=""><input id="agent-invoke-max-pages" value="">
</body></html>`, { url: 'https://admin.example/admin' });
global.window = dom.window;
global.document = dom.window.document;
global.location = dom.window.location;

""" + js_no_autoinvoke + r"""

const CATALOGUE = [
    { name: 'business-partners', title: 'Business partners', purpose: 'Look up suppliers',
      destination: 'S4_ODATA_TECH', user_context: false, odata_version: 'v2', enabled: true,
      has_write: false },
    { name: 'purchase-requisitions', title: 'Purchase requisitions', purpose: 'Read requisitions',
      destination: 'S4_ODATA_USER', user_context: true, odata_version: 'v2', enabled: true,
      has_write: true },
    { name: 'purchase-requisitions-v4', title: 'Purchase requisitions (V4)',
      purpose: 'Same over V4',
      destination: 'S4_ODATA_USER', user_context: true, odata_version: 'v4', enabled: false,
      has_write: true },
];

/** A row that is not collected: for entries the form refuses to post. */
function addRow(server, opts) {
    document.getElementById('agent-mcp-servers').innerHTML = '';
    if (opts && 'odataServices' in opts) setODataCatalogue(opts.odataServices);
    addMcpServerRow(server);
    return document.querySelector('.mcp-server-row');
}

function addAndCollect(server, opts) {
    document.getElementById('agent-mcp-servers').innerHTML = '';
    if (opts && 'odataServices' in opts) setODataCatalogue(opts.odataServices);
    addMcpServerRow(server);
    const row = document.querySelector('.mcp-server-row');
    return { row, out: collectMcpServers()[0] };
}

// 1. Outlook as the signed-in user: mailbox is dropped (/me), send kept.
let { row, out } = addAndCollect({
    url: 'builtin:outlook', auth_mode: 'destination',
    oauth: { destination: 'GRAPH', user_context: true, mailbox: 'svc@example.com',
             lookback: '2d', recipients: 'a@x, b@x', allow_send: true },
});
assert.strictEqual(row.querySelector('.mcp-destination').style.display, 'block',
    'the destination sub-form is shown for the mode');
assert.strictEqual(row.querySelector('.dest-field-mailbox').style.display, 'none',
    'no mailbox to name when acting as the user');
assert.deepStrictEqual(out, {
    url: 'builtin:outlook', auth_mode: 'destination',
    oauth: { destination: 'GRAPH', lookback: '2d', recipients: 'a@x, b@x',
             user_context: true, allow_send: true },
});

// 2. Outlook app-level: the mailbox is kept and user_context is absent.
({ row, out } = addAndCollect({
    url: 'builtin:outlook', auth_mode: 'destination',
    oauth: { destination: 'GRAPH', mailbox: 'svc@example.com' },
}));
assert.strictEqual(row.querySelector('.dest-field-mailbox').style.display, '');
assert.deepStrictEqual(out.oauth, { destination: 'GRAPH', mailbox: 'svc@example.com' });

// 3. Teams without user context: allow_send is neither shown nor sent.
({ row, out } = addAndCollect({
    url: 'builtin:teams', auth_mode: 'destination',
    oauth: { destination: 'GRAPH', team: 't1', channels: 'General', allow_send: true },
}));
assert.strictEqual(row.querySelector('.dest-field-allow_send').style.display, 'none');
assert.deepStrictEqual(out.oauth, { destination: 'GRAPH', team: 't1', channels: 'General' });
row.querySelector('.dest-user_context').checked = true;
syncDestinationFields(row);
assert.strictEqual(row.querySelector('.dest-field-allow_send').style.display, '',
    'as the signed-in user Teams may post');
assert.deepStrictEqual(collectMcpServers()[0].oauth,
    { destination: 'GRAPH', team: 't1', channels: 'General', user_context: true, allow_send: true });

// 4. Jira keeps its filters and ignores the user switch it never shows.
({ row, out } = addAndCollect({
    url: 'builtin:jira', auth_mode: 'destination',
    oauth: { destination: 'JIRA', project: 'ABC', status: 'Open', api_base: '/api/2',
             allow_comment: true, user_context: true },
}));
assert.strictEqual(row.querySelector('.dest-field-user_context').style.display, 'none');
assert.deepStrictEqual(out.oauth,
    { destination: 'JIRA', project: 'ABC', status: 'Open', api_base: '/api/2', allow_comment: true });

// 5. Gmail as the user, sapnotes and sapnotedetail: only what each stores.
({ out } = addAndCollect({ url: 'builtin:gmail', auth_mode: 'destination',
    oauth: { destination: 'G', user_context: true, mailbox: 'x@y', lookback: '1d' } }));
assert.deepStrictEqual(out.oauth, { destination: 'G', user_context: true });
({ out } = addAndCollect({ url: 'builtin:sapnotes', auth_mode: 'destination',
    oauth: { destination: 'NVD', min_score: '9.0', user_context: true } }));
assert.deepStrictEqual(out.oauth, { destination: 'NVD', min_score: '9.0' });
({ row, out } = addAndCollect({ url: 'builtin:sapnotedetail', auth_mode: 'destination',
    oauth: { destination: 'MESAP' } }));
assert.deepStrictEqual(out.oauth, { destination: 'MESAP' });
assert.ok(row.querySelector('.dest-hint').textContent.includes('URL.headers.Cookie'),
    'the sapnotedetail hint says where the cookie now lives');

// 6. Editing an oauth2 server is untouched: no destination block is sent.
({ row, out } = addAndCollect({ url: 'https://x.hana.ondemand.com/mcp', auth_mode: 'oauth2',
    oauth: { dcr: true } }));
assert.strictEqual(row.querySelector('.mcp-destination').style.display, 'none');
assert.deepStrictEqual(out.oauth, { dcr: true });

// 7. The mail built-ins carry an optional theme as JSON; bad JSON refuses.
({ row, out } = addAndCollect({ url: 'builtin:smtp', auth_mode: 'destination',
    oauth: { destination: 'MAIL', recipients: 'a@example.com', allow_send: true,
             theme: { band: '#102030', org_name: 'Example' } } }));
assert.strictEqual(row.querySelector('.dest-field-theme').style.display, '');
assert.deepStrictEqual(out.oauth, { destination: 'MAIL', recipients: 'a@example.com',
    allow_send: true, theme: { band: '#102030', org_name: 'Example' } });
row.querySelector('.dest-theme').value = '{ band: #102030 }';
assert.throws(() => collectMcpServers(), /Mail theme is not valid JSON/);
row.querySelector('.dest-theme').value = '[1]';
assert.throws(() => collectMcpServers(), /JSON object/);
({ row, out } = addAndCollect({ url: 'builtin:jira', auth_mode: 'destination',
    oauth: { destination: 'JIRA', theme: { band: '#102030' } } }));
assert.strictEqual(row.querySelector('.dest-field-theme').style.display, 'none');
assert.ok(!('theme' in out.oauth), 'jira sends no mail, so no theme');

// 7b. builtin:sharepoint: three pins and the views as JSON; bad JSON refuses.
const SP_VIEWS = {
    team: { kind: 'table', table: 'TeamMembers', columns: ['Name', 'Team', 'ID'] },
    planning: { kind: 'calendar', sheet: '{year}', date_row: 8, first_row: 10,
                first_date_column: 'D', labels: { member: 'A', team: 'B', kind: 'C' },
                kinds: ['Presence', 'Guard'], stop_at: 'Summary',
                codes: { H: 'unavailable', T: 'available', GDI: 'GDI' },
                lookup: { view: 'team', on: 'Name', add: ['ID'] },
                conflict: { kind: 'Guard', against: 'Presence', when: ['unavailable'] } },
};
const SP_OAUTH = { destination: 'GRAPH', site: 'example.sharepoint.com:/sites/planning',
    library: 'Documents', path: 'Team/Planning 2026.xlsx', views: SP_VIEWS };
// A stored user_context (the server never stores one) is neither shown nor sent.
({ row, out } = addAndCollect({ url: 'builtin:sharepoint', auth_mode: 'destination',
    oauth: { ...SP_OAUTH, user_context: true, allow_send: true, mailbox: 'x@example.com' } }));
assert.strictEqual(row.querySelector('.dest-field-views').style.display, '');
for (const k of ['site', 'library', 'path', 'destination']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, '', k + ' is shown');
}
assert.strictEqual(row.querySelector('.dest-field-user_context').style.display, 'none',
    'no signed-in-user option for sharepoint');
assert.strictEqual(row.querySelector('.dest-field-allow_send').style.display, 'none');
assert.deepStrictEqual(out,
    { url: 'builtin:sharepoint', auth_mode: 'destination', oauth: SP_OAUTH });
assert.deepStrictEqual(Object.keys(out.oauth), ['destination', 'site', 'library', 'path', 'views']);
assert.deepStrictEqual(JSON.parse(row.querySelector('.dest-views').value), SP_VIEWS,
    'the stored views are shown as JSON');
assert.ok(row.querySelector('.dest-hint').textContent.includes('Microsoft Graph'));
console.log('SHAREPOINT:' + JSON.stringify(out));
// The pins reach the server exactly as typed: nothing is trimmed here (the
// server refuses edge whitespace; repairing it would hide what is stored).
row.querySelector('.dest-site').value = ' example.sharepoint.com:/sites/planning';
row.querySelector('.dest-library').value = 'Documents ';
row.querySelector('.dest-path').value = '\tTeam/Planning 2026.xlsx ';
let spOut = collectMcpServers()[0].oauth;
assert.strictEqual(spOut.site, ' example.sharepoint.com:/sites/planning');
assert.strictEqual(spOut.library, 'Documents ');
assert.strictEqual(spOut.path, '\tTeam/Planning 2026.xlsx ');
// Whitespace only is still something that was typed: sent, for the server to refuse.
row.querySelector('.dest-library').value = ' ';
assert.strictEqual(collectMcpServers()[0].oauth.library, ' ');
// An empty pin is not sent (the server names the missing field).
row.querySelector('.dest-library').value = '';
assert.ok(!('library' in collectMcpServers()[0].oauth));
row.querySelector('.dest-library').value = 'Documents';
// Bad JSON: a fixed text, nothing of what was typed (a parser message quotes it).
row.querySelector('.dest-views').value = '{ team: SECRETVALUE }';
assert.throws(() => collectMcpServers(), e => {
    assert.strictEqual(e.message, 'Views is not valid JSON.');
    return true;
});
row.querySelector('.dest-views').value = '[1]';
assert.throws(() => collectMcpServers(), /Views must be a JSON object/);
row.querySelector('.dest-views').value = '   ';
assert.throws(() => collectMcpServers(), /at least one view/);
row.querySelector('.dest-views').value = '{}';
assert.throws(() => collectMcpServers(), /at least one view/);
// 7c. An app_only builtin:sharepoint entry (made in the UI5 admin; this page
//     offers no such mode). Opening the agent and saving without touching the
//     row sends the entry back as loaded: mode, credential keys, pins and
//     views. Only the API's read-only marker is left out; the secret is
//     blank, as the API answers it, and a blank one keeps the stored one.
const SP_APP = { url: 'builtin:sharepoint', auth_mode: 'app_only',
    oauth: { client_id: 'client-1', client_secret: '', has_client_secret: true,
             token_url: 'https://login.example.com/tenant/oauth2/v2.0/token',
             scope: 'https://graph.microsoft.com/.default',
             site: 'example.sharepoint.com:/sites/planning', library: 'Documents',
             path: 'Team/Planning 2026.xlsx', views: SP_VIEWS } };
const SP_APP_SENT = JSON.parse(JSON.stringify(SP_APP));
delete SP_APP_SENT.oauth.has_client_secret;
({ row, out } = addAndCollect(JSON.parse(JSON.stringify(SP_APP))));
assert.strictEqual(row.querySelector('.mcp-auth-mode').value, 'app_only',
    'the stored mode is shown, not a blank select');
assert.deepStrictEqual(out, SP_APP_SENT, 'sent back as loaded');
assert.strictEqual(out.oauth.client_secret, '', 'blank: the server keeps the stored secret');
assert.ok(!('has_client_secret' in out.oauth));
const keptNote = row.querySelector('.mcp-kept-note');
assert.strictEqual(keptNote.style.display, '');
assert.strictEqual(keptNote.textContent,
    'This page does not edit the auth mode "app_only". It is saved as stored; '
    + 'edit this server in the UI5 admin.');
assert.strictEqual(row.querySelector('.mcp-destination').style.display, 'none');
assert.strictEqual(row.querySelector('.mcp-oauth').style.display, 'none');
console.log('SPAPPONLY:' + JSON.stringify(out));
// The admin picks a mode this page edits: from then on the row is an
// ordinary one and the note is gone (a visible, deliberate change).
row.querySelector('.mcp-auth-mode').value = 'destination';
toggleOauthFields(row.querySelector('.mcp-auth-mode'));
assert.strictEqual(keptNote.style.display, 'none');
row.querySelector('.dest-destination').value = 'GRAPH';
assert.deepStrictEqual(collectMcpServers()[0],
    { url: 'builtin:sharepoint', auth_mode: 'destination', oauth: SP_OAUTH });
// Back to the stored mode: the stored entry again.
row.querySelector('.mcp-auth-mode').value = 'app_only';
toggleOauthFields(row.querySelector('.mcp-auth-mode'));
assert.deepStrictEqual(collectMcpServers()[0], SP_APP_SENT);
// Not a sharepoint rule: an app_only Outlook entry is kept the same way.
({ row, out } = addAndCollect({ url: 'builtin:outlook', auth_mode: 'app_only',
    oauth: { client_id: 'c', client_secret: '', has_client_secret: true,
             uaa_url: 'https://uaa.example.com', mailbox: 'svc@example.com', lookback: '2d' } }));
assert.deepStrictEqual(out, { url: 'builtin:outlook', auth_mode: 'app_only',
    oauth: { client_id: 'c', client_secret: '', uaa_url: 'https://uaa.example.com',
             mailbox: 'svc@example.com', lookback: '2d' } });
// A mode the page offers gets no extra option and no note.
({ row } = addAndCollect({ url: 'builtin:jira', auth_mode: 'destination',
    oauth: { destination: 'JIRA', project: 'ABC' } }));
assert.strictEqual(row.querySelectorAll('.mcp-auth-mode option').length, 5);
assert.strictEqual(row.querySelector('.mcp-kept-note').style.display, 'none');
// A new row likewise.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow();
assert.strictEqual(document.querySelector('.mcp-kept-note').style.display, 'none');

// The same row made another built-in: none of the sharepoint keys is sent.
({ row, out } = addAndCollect({ url: 'builtin:teams', auth_mode: 'destination',
    oauth: { destination: 'G', team: 't', site: 'example.sharepoint.com:/sites/planning',
             library: 'Documents', path: 'a.xlsx', views: SP_VIEWS } }));
for (const k of ['site', 'library', 'path', 'views']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, 'none',
        k + ' is hidden');
    assert.ok(!(k in out.oauth), k + ' is not sent');
}

// 7c2. builtin:sharepoint with an upload folder: the folder is sent as typed,
//      "Allow upload" only as true and only with a folder; file path and views
//      may both be blank when a folder is given. A stored entry round-trips.
const SP_UP = { destination: 'GRAPH', site: 'example.sharepoint.com:/sites/team',
    library: 'Documents', upload_folder: 'Reports/Out', allow_upload: true };
({ row, out } = addAndCollect({ url: 'builtin:sharepoint', auth_mode: 'destination',
    oauth: JSON.parse(JSON.stringify(SP_UP)) }));
for (const k of ['upload_folder', 'allow_upload']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, '', k + ' is shown');
}
assert.strictEqual(row.querySelector('.dest-upload_folder').value, 'Reports/Out');
assert.strictEqual(row.querySelector('.dest-allow_upload').checked, true);
assert.strictEqual(row.querySelector('.dest-allow_upload').disabled, false);
assert.deepStrictEqual(out, { url: 'builtin:sharepoint', auth_mode: 'destination', oauth: SP_UP },
    'an upload-only entry round-trips unchanged');
console.log('SPUPLOAD:' + JSON.stringify(out));
// Workbook and upload folder together round-trip too.
const SP_BOTH = { ...SP_OAUTH, upload_folder: 'Reports', allow_upload: true };
({ row, out } = addAndCollect({ url: 'builtin:sharepoint', auth_mode: 'destination',
    oauth: JSON.parse(JSON.stringify(SP_BOTH)) }));
assert.deepStrictEqual(out.oauth, SP_BOTH);
// The folder is sent as typed, never trimmed.
row.querySelector('.dest-upload_folder').value = ' Reports ';
assert.strictEqual(collectMcpServers()[0].oauth.upload_folder, ' Reports ');
// Unticked: the switch is not sent at all.
row.querySelector('.dest-upload_folder').value = 'Reports';
row.querySelector('.dest-allow_upload').checked = false;
assert.ok(!('allow_upload' in collectMcpServers()[0].oauth));
// A folder emptied: the switch is unticked and disabled, neither key is sent.
row.querySelector('.dest-allow_upload').checked = true;
row.querySelector('.dest-upload_folder').value = '';
row.querySelector('.dest-upload_folder').dispatchEvent(new window.Event('input'));
assert.strictEqual(row.querySelector('.dest-allow_upload').checked, false);
assert.strictEqual(row.querySelector('.dest-allow_upload').disabled, true);
let spNoFolder = collectMcpServers()[0].oauth;
assert.ok(!('upload_folder' in spNoFolder) && !('allow_upload' in spNoFolder));
// Typed again: enabled, not ticked by itself.
row.querySelector('.dest-upload_folder').value = 'Reports';
row.querySelector('.dest-upload_folder').dispatchEvent(new window.Event('input'));
assert.strictEqual(row.querySelector('.dest-allow_upload').disabled, false);
assert.strictEqual(row.querySelector('.dest-allow_upload').checked, false);
// No views: refused when a path is given, or when there is no upload folder.
row.querySelector('.dest-views').value = '';
assert.throws(() => collectMcpServers(), e => e.message === 'SharePoint requires at least one view.');
row.querySelector('.dest-path').value = '';
assert.deepStrictEqual(collectMcpServers()[0].oauth,
    { destination: 'GRAPH', site: 'example.sharepoint.com:/sites/planning', library: 'Documents',
      upload_folder: 'Reports' }, 'a folder without a workbook needs neither path nor views');
row.querySelector('.dest-upload_folder').value = '';
assert.throws(() => collectMcpServers(), e => e.message === 'SharePoint requires at least one view.');
// Views without a path (with a folder): a fixed text that quotes nothing.
row.querySelector('.dest-upload_folder').value = 'SECRETFOLDER';
row.querySelector('.dest-views').value = JSON.stringify(SP_VIEWS);
assert.throws(() => collectMcpServers(), e => {
    assert.strictEqual(e.message, 'SharePoint: a file path and views go together: fill in both or neither.');
    return true;
});
// A new sharepoint row starts with the switch off and disabled.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow({ url: 'builtin:sharepoint', auth_mode: 'destination', oauth: { destination: 'G' } });
row = document.querySelector('.mcp-server-row');
assert.strictEqual(row.querySelector('.dest-allow_upload').checked, false);
assert.strictEqual(row.querySelector('.dest-allow_upload').disabled, true);
// Another built-in's block never loads the switch or the folder.
({ row, out } = addAndCollect({ url: 'builtin:teams', auth_mode: 'destination',
    oauth: { destination: 'G', team: 't', upload_folder: 'X', allow_upload: true } }));
assert.strictEqual(row.querySelector('.dest-field-upload_folder').style.display, 'none');
assert.ok(!('upload_folder' in out.oauth) && !('allow_upload' in out.oauth));
// A sharepoint row whose URL is edited into another known type loses the tick.
({ row } = addAndCollect({ url: 'builtin:sharepoint', auth_mode: 'destination',
    oauth: JSON.parse(JSON.stringify(SP_UP)) }));
row.querySelector('.mcp-url').value = 'builtin:jira';
syncDestinationFields(row);
row.querySelector('.mcp-url').value = 'builtin:sharepoint';
syncDestinationFields(row);
assert.strictEqual(row.querySelector('.dest-allow_upload').checked, false);

// 7c2a. The register's keys are the server's to judge: the page has no
//       allow-list, so identifier_columns (2.57.0) is shown and sent as typed.
{
    const reg = { path: 'General/Register.xlsx', sheet: 'Suppliers', key: ['Event id'],
        columns: ['Event id', 'Supplier'], identifier_columns: ['Event id'] };
    const sp = { ...SP_UP, register: reg };
    const got = addAndCollect({ url: 'builtin:sharepoint', auth_mode: 'destination',
        oauth: JSON.parse(JSON.stringify(sp)) });
    assert.deepStrictEqual(JSON.parse(got.row.querySelector('.dest-register').value), reg);
    assert.deepStrictEqual(got.out.oauth.register, reg, 'a stored register keeps identifier_columns');
    got.row.querySelector('.dest-register').value =
        JSON.stringify({ ...reg, identifier_columns: ['Event id', 'Supplier'] });
    assert.deepStrictEqual(collectMcpServers()[0].oauth.register.identifier_columns,
        ['Event id', 'Supplier'], 'a typed identifier_columns is sent as typed');
}

// 7c2b. builtin:sharepoint documents folder and register: the folder as
//       typed, the register as JSON in its stored key order; both need
//       "Allow upload", and neither is dropped silently when it is off.
const SP_REG = { sheet: 'Suppliers', path: 'General/Register.xlsx', columns: ['Event id', 'Supplier'],
    key: ['Event id'], manual_columns: ['Comment'] };
const SP_DOCS = { ...SP_UP, documents_folder: 'Reports/Documents', register: SP_REG };
({ row, out } = addAndCollect({ url: 'builtin:sharepoint', auth_mode: 'destination',
    oauth: JSON.parse(JSON.stringify(SP_DOCS)) }));
for (const k of ['documents_folder', 'register']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, '', k + ' is shown');
}
assert.strictEqual(row.querySelector('.dest-documents_folder').value, 'Reports/Documents');
assert.deepStrictEqual(JSON.parse(row.querySelector('.dest-register').value), SP_REG);
assert.strictEqual(row.querySelector('.dest-register').disabled, false);
assert.deepStrictEqual(out, { url: 'builtin:sharepoint', auth_mode: 'destination', oauth: SP_DOCS },
    'a stored entry with both keys round-trips unchanged');
assert.strictEqual(JSON.stringify(out.oauth.register), JSON.stringify(SP_REG), 'in its stored key order');
console.log('SPREGISTER:' + JSON.stringify(out));
// The folder as typed; blank sends neither key.
row.querySelector('.dest-documents_folder').value = ' Docs ';
assert.strictEqual(collectMcpServers()[0].oauth.documents_folder, ' Docs ');
row.querySelector('.dest-documents_folder').value = '';
row.querySelector('.dest-register').value = '   ';
let spDocs = collectMcpServers()[0].oauth;
assert.ok(!('documents_folder' in spDocs) && !('register' in spDocs), 'blank: neither key');
// Bad register JSON: a fixed text that quotes nothing.
row.querySelector('.dest-register').value = '{ path: SECRETVALUE';
assert.throws(() => collectMcpServers(), e => {
    assert.strictEqual(e.message, 'Register is not valid JSON.');
    return true;
});
for (const text of ['[1]', '"SECRETVALUE"', 'null']) {
    row.querySelector('.dest-register').value = text;
    assert.throws(() => collectMcpServers(), e => {
        assert.strictEqual(e.message, 'Register must be a JSON object.');
        return true;
    });
}
// Allow upload unticked with a filled field: the fields stay editable (so
// that they can be cleared) and the save says what to do.
row.querySelector('.dest-register').value = JSON.stringify(SP_REG);
row.querySelector('.dest-documents_folder').value = 'Docs';
row.querySelector('.dest-allow_upload').checked = false;
row.querySelector('.dest-allow_upload').dispatchEvent(new window.Event('change'));
assert.strictEqual(row.querySelector('.dest-documents_folder').disabled, false);
assert.strictEqual(row.querySelector('.dest-register').disabled, false);
assert.throws(() => collectMcpServers(), e => {
    assert.strictEqual(e.message, 'Documents folder needs Allow upload: clear it, or switch Allow upload back on.');
    return true;
});
row.querySelector('.dest-documents_folder').value = '';
row.querySelector('.dest-documents_folder').dispatchEvent(new window.Event('input'));
assert.strictEqual(row.querySelector('.dest-documents_folder').disabled, true, 'empty and switched off: disabled');
assert.throws(() => collectMcpServers(), e => {
    assert.strictEqual(e.message, 'Register needs Allow upload: clear it, or switch Allow upload back on.');
    return true;
});
row.querySelector('.dest-register').value = '';
row.querySelector('.dest-register').dispatchEvent(new window.Event('input'));
assert.strictEqual(row.querySelector('.dest-register').disabled, true);
spDocs = collectMcpServers()[0].oauth;
assert.ok(!('documents_folder' in spDocs) && !('register' in spDocs) && !('allow_upload' in spDocs));
// Ticked again: both editable.
row.querySelector('.dest-allow_upload').checked = true;
row.querySelector('.dest-allow_upload').dispatchEvent(new window.Event('change'));
assert.strictEqual(row.querySelector('.dest-documents_folder').disabled, false);
assert.strictEqual(row.querySelector('.dest-register').disabled, false);
// A new sharepoint row starts with both disabled.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow({ url: 'builtin:sharepoint', auth_mode: 'destination', oauth: { destination: 'G' } });
row = document.querySelector('.mcp-server-row');
assert.strictEqual(row.querySelector('.dest-documents_folder').disabled, true);
assert.strictEqual(row.querySelector('.dest-register').disabled, true);
// Another built-in's block never loads or sends them.
({ row, out } = addAndCollect({ url: 'builtin:teams', auth_mode: 'destination',
    oauth: { destination: 'G', team: 't', documents_folder: 'X', register: SP_REG } }));
assert.strictEqual(row.querySelector('.dest-field-register').style.display, 'none');
assert.strictEqual(row.querySelector('.dest-register').value, '');
assert.ok(!('documents_folder' in out.oauth) && !('register' in out.oauth));

// 7c3. builtin:ariba: event types and statuses as comma-separated pins.
const AR_OAUTH = { destination: 'ARIBA', event_types: ['RFP', 'Request for Information'],
    event_statuses: ['Open', 'Pending Selection'] };
({ row, out } = addAndCollect({ url: 'builtin:ariba', auth_mode: 'destination',
    oauth: JSON.parse(JSON.stringify(AR_OAUTH)) }));
for (const k of ['event_types', 'event_statuses', 'destination']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, '', k + ' is shown');
}
assert.strictEqual(row.querySelector('.dest-event_types').value, 'RFP, Request for Information');
assert.deepStrictEqual(out, { url: 'builtin:ariba', auth_mode: 'destination', oauth: AR_OAUTH },
    'a stored ariba entry round-trips unchanged');
assert.ok(row.querySelector('.dest-hint').textContent.includes('Event types and event statuses'),
    'the ariba hint names the two pins');
console.log('ARIBA:' + JSON.stringify(out));
// Split on commas, the blank around each item dropped, empty items dropped.
row.querySelector('.dest-event_types').value = ' RFP ,, Auction  ,';
row.querySelector('.dest-event_statuses').value = '';
let arOut = collectMcpServers()[0].oauth;
assert.deepStrictEqual(arOut.event_types, ['RFP', 'Auction']);
assert.ok(!('event_statuses' in arOut), 'blank: the key is absent');
row.querySelector('.dest-event_types').value = ' , ';
assert.ok(!('event_types' in collectMcpServers()[0].oauth), 'no item left: the key is absent');
// No pins at all: only the destination, as before.
({ out } = addAndCollect({ url: 'builtin:ariba', auth_mode: 'destination', oauth: { destination: 'ARIBA' } }));
assert.deepStrictEqual(out.oauth, { destination: 'ARIBA' });
// Another built-in's block never loads them.
({ row, out } = addAndCollect({ url: 'builtin:jira', auth_mode: 'destination',
    oauth: { destination: 'J', project: 'ABC', event_types: ['RFP'] } }));
assert.strictEqual(row.querySelector('.dest-field-event_types').style.display, 'none');
assert.strictEqual(row.querySelector('.dest-event_types').value, '');
assert.ok(!('event_types' in out.oauth));

// 7d. builtin:bitbucket: workspace, repository list, branch and three switches.
const BB_OAUTH = { destination: 'BITBUCKET', workspace: 'acme-ws', repositories: ['svc-a', 'svc-b'],
    branch: 'release/2.x', allow_comment: true, allow_approve: true, require_green_builds: false };
({ row, out } = addAndCollect({ url: 'builtin:bitbucket', auth_mode: 'destination',
    oauth: { ...BB_OAUTH, user_context: true, project: 'ABC', lookback: '2d', allow_send: true } }));
for (const k of ['destination', 'workspace', 'repositories', 'branch', 'allow_comment',
                 'allow_approve', 'require_green_builds']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, '', k + ' is shown');
}
for (const k of ['user_context', 'project', 'lookback', 'allow_send', 'status', 'labels', 'api_base']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, 'none', k + ' is hidden');
}
assert.strictEqual(row.querySelector('.dest-repositories').value, 'svc-a, svc-b');
assert.deepStrictEqual(out, { url: 'builtin:bitbucket', auth_mode: 'destination', oauth: BB_OAUTH });
assert.ok(row.querySelector('.dest-hint').textContent.includes('technical user'));
console.log('BITBUCKET:' + JSON.stringify(out));
// Workspace and branch reach the server exactly as typed: nothing is trimmed
// here (the server refuses edge whitespace; repairing it would hide what is
// stored). Empty is not sent.
row.querySelector('.dest-workspace').value = ' acme-ws';
row.querySelector('.dest-branch').value = 'release/2.x ';
let bbOut = collectMcpServers()[0].oauth;
assert.strictEqual(bbOut.workspace, ' acme-ws');
assert.strictEqual(bbOut.branch, 'release/2.x ');
row.querySelector('.dest-branch').value = '';
assert.ok(!('branch' in collectMcpServers()[0].oauth));
// The minimal entry: no list, default branch, read-only, green builds required.
({ row, out } = addAndCollect({ url: 'builtin:bitbucket', auth_mode: 'destination',
    oauth: { destination: 'BITBUCKET', workspace: 'acme-ws' } }));
assert.strictEqual(row.querySelector('.dest-require_green_builds').checked, true);
assert.strictEqual(row.querySelector('.dest-allow_approve').checked, false);
assert.deepStrictEqual(out.oauth, { destination: 'BITBUCKET', workspace: 'acme-ws' });
// A switch stored as anything but the JSON boolean is not loaded as that switch.
({ row, out } = addAndCollect({ url: 'builtin:bitbucket', auth_mode: 'destination',
    oauth: { destination: 'BITBUCKET', workspace: 'acme-ws', allow_comment: 'true',
             allow_approve: 'true', require_green_builds: 'false' } }));
assert.deepStrictEqual(out.oauth, { destination: 'BITBUCKET', workspace: 'acme-ws' });
// Approving without commenting is refused in the form, with a fixed text.
row.querySelector('.dest-allow_approve').checked = true;
assert.throws(() => collectDestinationConfig(row), /Approving requires commenting/);
// A blank list entry is a typing artefact, not a repository.
row.querySelector('.dest-allow_approve').checked = false;
row.querySelector('.dest-repositories').value = ' svc-a, ,svc-b ,';
assert.deepStrictEqual(collectDestinationConfig(row).repositories, ['svc-a', 'svc-b']);
// Nothing but separators is no list: the key is absent (the whole workspace),
// never an empty list, which the server refuses.
row.querySelector('.dest-repositories').value = ' , ';
assert.ok(!('repositories' in collectDestinationConfig(row)));
// An agent takes one bitbucket entry: two rows are refused here, not posted.
addMcpServerRow({ url: 'Builtin:Bitbucket/', auth_mode: 'destination',
    oauth: { destination: 'BITBUCKET', workspace: 'other-ws' } });
assert.throws(() => collectMcpServers(), /Two builtin:bitbucket rows/);
// A Jira row loads none of the bitbucket switches from a stored block.
({ row, out } = addAndCollect({ url: 'builtin:jira', auth_mode: 'destination',
    oauth: { destination: 'JIRA', project: 'ABC', allow_approve: true, workspace: 'x',
             require_green_builds: false } }));
assert.deepStrictEqual(out.oauth, { destination: 'JIRA', project: 'ABC' });
assert.strictEqual(row.querySelector('.dest-allow_approve').checked, false);
// 7e. builtin:git: provider, repositories as a list, base branch, prefix, two switches.
const GIT_OAUTH = { destination: 'GITLAB_API', provider: 'gitlab', repositories: ['grp/web', 'grp/sub/api'],
    base_branch: 'develop', branch_prefix: 'bot/', allow_push: true, allow_pull_request: true };
({ row, out } = addAndCollect({ url: 'builtin:git', auth_mode: 'destination',
    oauth: { ...GIT_OAUTH, user_context: true, project: 'ABC', lookback: '2d', allow_send: true,
             workspace: 'ws', branch: 'main', allow_comment: true, allow_approve: true } }));
for (const k of ['destination', 'provider', 'repositories', 'base_branch', 'branch_prefix',
                 'allow_push', 'allow_pull_request']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, '', k + ' is shown');
}
for (const k of ['user_context', 'project', 'lookback', 'allow_send', 'workspace', 'branch',
                 'allow_comment', 'allow_approve', 'require_green_builds', 'api_base', 'spaces']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, 'none', k + ' is hidden');
}
// The loaded entry fills the fields; the block is built from them only.
assert.strictEqual(row.querySelector('.dest-provider').value, 'gitlab');
assert.strictEqual(row.querySelector('.dest-repositories').value, 'grp/web, grp/sub/api');
assert.strictEqual(row.querySelector('.dest-base_branch').value, 'develop');
assert.strictEqual(row.querySelector('.dest-branch_prefix').value, 'bot/');
assert.deepStrictEqual(out, { url: 'builtin:git', auth_mode: 'destination', oauth: GIT_OAUTH });
assert.ok(row.querySelector('.dest-hint').textContent.startsWith('Git repositories (GitHub, Bitbucket, GitLab).'));
console.log('GIT:' + JSON.stringify(out));
// Built from the fields as the admin leaves them: the repositories split on
// commas with empty parts dropped, base branch and prefix as typed (edge
// whitespace sent for the server to refuse), blank ones and unticked
// switches absent.
row.querySelector('.dest-provider').value = 'github';
row.querySelector('.dest-repositories').value = ' acme/web, ,acme/api ,';
row.querySelector('.dest-base_branch').value = '';
row.querySelector('.dest-branch_prefix').value = ' agent/';
row.querySelector('.dest-allow_push').checked = false;
row.querySelector('.dest-allow_pull_request').checked = false;
assert.deepStrictEqual(collectMcpServers()[0].oauth,
    { destination: 'GITLAB_API', provider: 'github', repositories: ['acme/web', 'acme/api'],
      branch_prefix: ' agent/' });
// No repository is refused before the save, with a fixed text.
row.querySelector('.dest-repositories').value = ' , ';
assert.throws(() => collectMcpServers(), e => {
    assert.strictEqual(e.message, 'Git: list at least one repository.');
    return true;
});
// A new row starts on GitHub with both switches off.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow();
row = document.querySelector('.mcp-server-row');
row.querySelector('.mcp-url').value = 'builtin:git';
row.querySelector('.mcp-auth-mode').value = 'destination';
toggleOauthFields(row.querySelector('.mcp-auth-mode'));
assert.strictEqual(row.querySelector('.dest-provider').value, 'github');
assert.strictEqual(row.querySelector('.dest-allow_push').checked, false);
// A switch stored as anything but the JSON boolean is not loaded as that switch;
// a provider this page does not know leaves the select blank and is refused.
({ row, out } = addAndCollect({ url: 'builtin:git', auth_mode: 'destination',
    oauth: { destination: 'GH', provider: 'github', repositories: ['a/b'], allow_push: 'true',
             allow_pull_request: 1 } }));
assert.deepStrictEqual(out.oauth, { destination: 'GH', provider: 'github', repositories: ['a/b'] });
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow({ url: 'builtin:git', auth_mode: 'destination',
    oauth: { destination: 'GH', provider: 'SECRETVALUE', repositories: ['a/b'] } });
assert.throws(() => collectMcpServers(), e => {
    assert.ok(/choose a provider/.test(e.message));
    assert.ok(!e.message.includes('SECRETVALUE'));
    return true;
});
// Only the destination mode.
({ row } = addAndCollect({ url: 'builtin:git', auth_mode: 'destination',
    oauth: { destination: 'GH', provider: 'github', repositories: ['a/b'] } }));
row.querySelector('.mcp-auth-mode').value = 'jwt';
assert.throws(() => collectMcpServers(), /builtin:git needs the auth mode "BTP destination"/);
// An agent takes one git entry: two rows (in any spelling) are refused here, not posted.
row.querySelector('.mcp-auth-mode').value = 'destination';
addMcpServerRow({ url: 'Builtin:Git/', auth_mode: 'destination',
    oauth: { destination: 'GH2', provider: 'github', repositories: ['c/d'] } });
assert.throws(() => collectMcpServers(), /Two builtin:git rows/);
// A Bitbucket row loads none of the git fields from a stored block.
({ row, out } = addAndCollect({ url: 'builtin:bitbucket', auth_mode: 'destination',
    oauth: { destination: 'BITBUCKET', workspace: 'acme-ws', provider: 'gitlab', base_branch: 'dev',
             branch_prefix: 'bot/', allow_push: true, allow_pull_request: true } }));
assert.deepStrictEqual(out.oauth, { destination: 'BITBUCKET', workspace: 'acme-ws' });
assert.strictEqual(row.querySelector('.dest-allow_push').checked, false);
assert.strictEqual(row.querySelector('.dest-base_branch').value, '');
// 7e2. builtin:hana: destination mode only; a Systems list (one "name
//      destination" line per system) and "Allow SELECT", which asks first.
const HANA_CONFIRM = 'This lets the agent run its own SELECT statements on the system and monitoring views '
    + '(SYS, _SYS_STATISTICS, M_*) of the listed systems. Catalogue data, statement texts with '
    + 'their values and trace file contents come back unmasked. Continue?';
const HANA_ALL_CONFIRM = 'This lets the agent run its own SELECT statements on every schema the '
    + 'database user of the listed systems can read, including business tables. Rows of business '
    + 'and personal data reach the AI model and stay in the stored conversation and in exported '
    + 'files. On a system database it also reaches the monitoring views of all tenant databases. '
    + 'The statements stay read-only. Continue?';
const HANA_OAUTH = { systems: [{ name: 'erp_tenant', destination: 'hana-erp-tenant' },
                               { name: 'erp_systemdb', destination: 'HANA_ERP.SYS' }],
                     allow_select: true };
const hanaUrl = (r, v) => {
    r.querySelector('.mcp-url').value = v;
    r.querySelector('.mcp-url').dispatchEvent(new window.Event('input', { bubbles: true }));
};
const hanaFire = (el) => el.dispatchEvent(new window.Event('change', { bubbles: true }));
const hanaAsked = [];
let hanaAnswer = false;
global.confirm = (msg) => { hanaAsked.push(msg); return hanaAnswer; };
({ row, out } = addAndCollect({ url: 'builtin:hana', auth_mode: 'destination',
    oauth: { ...HANA_OAUTH, user_context: false, has_client_secret: false, project: 'ABC',
             allow_write: true, repositories: ['a/b'], provider: 'gitlab', allow_push: true } }));
for (const k of ['systems', 'allow_select', 'allow_select_all']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, '', k + ' is shown');
}
for (const k of ['destination', 'user_context', 'project', 'allow_write', 'repositories', 'provider',
                 'allow_push', 'allow_comment', 'workspace']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, 'none', k + ' is hidden');
}
// The stored systems load back, one line each; the stored switch is loaded
// without asking (nothing was ticked by the admin).
assert.strictEqual(row.querySelector('.dest-systems').value,
    'erp_tenant hana-erp-tenant\nerp_systemdb HANA_ERP.SYS');
assert.strictEqual(row.querySelector('.dest-allow_select').checked, true);
assert.deepStrictEqual(hanaAsked, []);
assert.deepStrictEqual(out, { url: 'builtin:hana', auth_mode: 'destination', oauth: HANA_OAUTH });
assert.strictEqual(row.querySelector('.dest-hint').textContent,
    'SAP HANA (monitoring). '
    + 'Reads monitoring and catalogue views of the listed on-premise HANA databases as the database '
    + 'user of each destination; read only.');
console.log('HANA:' + JSON.stringify(out));
// Built from the fields as left: blank lines dropped, the blank around and
// between the two names is the separator's, the names themselves as typed
// (the server refuses an upper-case name: no repair here); unticked = absent.
row.querySelector('.dest-systems').value = '  erp_tenant   hana-erp-tenant \n\n\tErp_X dest.2\n';
row.querySelector('.dest-allow_select').checked = false;
assert.deepStrictEqual(collectMcpServers()[0].oauth,
    { systems: [{ name: 'erp_tenant', destination: 'hana-erp-tenant' },
                { name: 'Erp_X', destination: 'dest.2' }] });
// A line that is not exactly two names is refused, naming the line, never its text.
row.querySelector('.dest-systems').value = 'erp_tenant hana-erp-tenant\nSECRETVALUE';
assert.throws(() => collectMcpServers(), e => {
    assert.strictEqual(e.message, 'SAP HANA: line 2 of Systems needs a system name and a destination '
        + 'name, separated by a space.');
    return true;
});
row.querySelector('.dest-systems').value = 'a b SECRETVALUE';
assert.throws(() => collectMcpServers(), e => {
    assert.ok(/line 1 of Systems/.test(e.message));
    assert.ok(!e.message.includes('SECRETVALUE'));
    return true;
});
row.querySelector('.dest-systems').value = ' \n ';
assert.throws(() => collectMcpServers(), e => {
    assert.strictEqual(e.message, 'SAP HANA: list at least one system.');
    return true;
});
// Only a space or a tab separates; CRLF line ends are one break. Any other
// whitespace stays in the name for the server to refuse (no silent repair).
row.querySelector('.dest-systems').value = 'erp_tenant\thana-erp-tenant\r\nerp_x  dest.2\r\n';
assert.deepStrictEqual(collectMcpServers()[0].oauth.systems,
    [{ name: 'erp_tenant', destination: 'hana-erp-tenant' }, { name: 'erp_x', destination: 'dest.2' }]);
row.querySelector('.dest-systems').value = 'erp_tenant hana-erp-tenant';
assert.throws(() => collectMcpServers(), /line 1 of Systems needs a system name and a destination/);
row.querySelector('.dest-systems').value = 'erp_tenant hana-erp-tenant \nerp_x ﻿dest.2';
assert.deepStrictEqual(collectMcpServers()[0].oauth.systems,
    [{ name: 'erp_tenant', destination: 'hana-erp-tenant ' }, { name: 'erp_x', destination: '﻿dest.2' }]);
row.querySelector('.dest-systems').value = ' ';
assert.throws(() => collectMcpServers(), /line 1 of Systems/);
// Ticking "Allow SELECT" asks first, naming no system; Cancel leaves it unticked.
row.querySelector('.dest-systems').value = 'erp_tenant hana-erp-tenant';
const selectBox = row.querySelector('.dest-allow_select');
selectBox.checked = true;
hanaFire(selectBox);
assert.deepStrictEqual(hanaAsked, [HANA_CONFIRM]);
assert.strictEqual(selectBox.checked, false, 'Cancel leaves it unticked');
assert.deepStrictEqual(collectMcpServers()[0].oauth,
    { systems: [{ name: 'erp_tenant', destination: 'hana-erp-tenant' }] });
hanaAnswer = true;
selectBox.checked = true;
hanaFire(selectBox);
assert.strictEqual(hanaAsked.length, 2);
assert.strictEqual(selectBox.checked, true, 'OK keeps it ticked');
assert.strictEqual(collectMcpServers()[0].oauth.allow_select, true);
// Unticking asks nothing.
selectBox.checked = false;
hanaFire(selectBox);
assert.strictEqual(hanaAsked.length, 2);
// A URL edit to another built-in and back does not carry the tick over.
selectBox.checked = true;
hanaUrl(row, 'builtin:git');
hanaUrl(row, 'builtin:hana');
assert.strictEqual(selectBox.checked, false, 'the tick does not survive a type change');
// What the URL passes through while typed changes nothing.
selectBox.checked = true;
hanaUrl(row, 'builtin:han');
hanaUrl(row, '');
hanaUrl(row, 'builtin:hana');
assert.strictEqual(selectBox.checked, true, 'a half-typed URL back to hana keeps the tick');
// "Allow SELECT on all schemas" needs Allow SELECT and asks its own question.
hanaAsked.length = 0;
hanaAnswer = false;
({ row, out } = addAndCollect({ url: 'builtin:hana', auth_mode: 'destination',
    oauth: { systems: [{ name: 'erp_tenant', destination: 'd' }] } }));
const allBox = row.querySelector('.dest-allow_select_all');
const selBox = row.querySelector('.dest-allow_select');
assert.strictEqual(row.querySelector('.dest-field-allow_select_all').style.display, '');
assert.strictEqual(allBox.checked, false);
assert.strictEqual(allBox.disabled, true, 'disabled while Allow SELECT is unticked');
hanaAnswer = true;
selBox.checked = true;
hanaFire(selBox);
assert.deepStrictEqual(hanaAsked, [HANA_CONFIRM]);
assert.strictEqual(allBox.disabled, false, 'enabled once Allow SELECT is ticked');
assert.strictEqual(allBox.checked, false, 'ticking Allow SELECT ticks nothing more');
hanaAnswer = false;
allBox.checked = true;
hanaFire(allBox);
assert.deepStrictEqual(hanaAsked, [HANA_CONFIRM, HANA_ALL_CONFIRM], 'its own question, naming no system');
assert.strictEqual(allBox.checked, false, 'Cancel leaves it unticked');
assert.deepStrictEqual(collectMcpServers()[0].oauth,
    { systems: [{ name: 'erp_tenant', destination: 'd' }], allow_select: true });
hanaAnswer = true;
allBox.checked = true;
hanaFire(allBox);
assert.strictEqual(allBox.checked, true, 'OK keeps it ticked');
assert.deepStrictEqual(collectMcpServers()[0].oauth,
    { systems: [{ name: 'erp_tenant', destination: 'd' }], allow_select: true, allow_select_all: true });
// Unticking it asks nothing.
allBox.checked = false;
hanaFire(allBox);
assert.strictEqual(hanaAsked.length, 3);
allBox.checked = true;
hanaFire(allBox);
assert.strictEqual(hanaAsked.length, 4);
// Unticking Allow SELECT unticks and disables it, asking nothing.
selBox.checked = false;
hanaFire(selBox);
assert.strictEqual(hanaAsked.length, 4);
assert.strictEqual(allBox.checked, false, 'unticked with Allow SELECT');
assert.strictEqual(allBox.disabled, true, 'disabled with Allow SELECT');
assert.deepStrictEqual(collectMcpServers()[0].oauth, { systems: [{ name: 'erp_tenant', destination: 'd' }] });
// Cancel on Allow SELECT leaves it disabled.
hanaAnswer = false;
selBox.checked = true;
hanaFire(selBox);
assert.strictEqual(selBox.checked, false);
assert.strictEqual(allBox.disabled, true);
// Never sent without Allow SELECT, even when the box was set by hand.
allBox.checked = true;
assert.deepStrictEqual(collectMcpServers()[0].oauth, { systems: [{ name: 'erp_tenant', destination: 'd' }] });
// A stored block with both switches loads both ticked, asks nothing, and goes back as stored.
hanaAsked.length = 0;
({ row, out } = addAndCollect({ url: 'builtin:hana', auth_mode: 'destination',
    oauth: { ...HANA_OAUTH, allow_select_all: true } }));
assert.deepStrictEqual(out, { url: 'builtin:hana', auth_mode: 'destination',
    oauth: { ...HANA_OAUTH, allow_select_all: true } });
assert.strictEqual(row.querySelector('.dest-allow_select_all').checked, true);
assert.strictEqual(row.querySelector('.dest-allow_select_all').disabled, false);
assert.deepStrictEqual(hanaAsked, []);
// A URL edit to another toolset unticks both; what the URL passes through while typed does not.
hanaUrl(row, 'builtin:han');
hanaUrl(row, '');
hanaUrl(row, 'builtin:hana');
assert.strictEqual(row.querySelector('.dest-allow_select').checked, true);
assert.strictEqual(row.querySelector('.dest-allow_select_all').checked, true);
hanaUrl(row, 'builtin:git');
assert.strictEqual(row.querySelector('.dest-allow_select').checked, false);
assert.strictEqual(row.querySelector('.dest-allow_select_all').checked, false);
assert.strictEqual(row.querySelector('.dest-allow_select_all').disabled, true);
hanaUrl(row, 'builtin:hana');
assert.strictEqual(row.querySelector('.dest-allow_select_all').checked, false, 'not carried back');
// Stored without allow_select, or not as the JSON boolean true: not loaded.
({ row, out } = addAndCollect({ url: 'builtin:hana', auth_mode: 'destination',
    oauth: { systems: [{ name: 'erp_tenant', destination: 'd' }], allow_select_all: true } }));
assert.deepStrictEqual(out.oauth, { systems: [{ name: 'erp_tenant', destination: 'd' }] });
assert.strictEqual(row.querySelector('.dest-allow_select_all').checked, false);
assert.strictEqual(row.querySelector('.dest-allow_select_all').disabled, true);
({ row, out } = addAndCollect({ url: 'builtin:hana', auth_mode: 'destination',
    oauth: { systems: [{ name: 'erp_tenant', destination: 'd' }], allow_select: true,
             allow_select_all: 'true' } }));
assert.deepStrictEqual(out.oauth, { systems: [{ name: 'erp_tenant', destination: 'd' }], allow_select: true });
// Another type's block never loads it.
({ row, out } = addAndCollect({ url: 'builtin:git', auth_mode: 'destination',
    oauth: { destination: 'GH', provider: 'github', repositories: ['a/b'], allow_select: true,
             allow_select_all: true } }));
assert.strictEqual(row.querySelector('.dest-allow_select_all').checked, false);
assert.ok(!('allow_select_all' in out.oauth));
// Only the destination mode.
({ row } = addAndCollect({ url: 'builtin:hana', auth_mode: 'destination',
    oauth: { systems: [{ name: 'erp_tenant', destination: 'hana-erp-tenant' }] } }));
row.querySelector('.mcp-auth-mode').value = 'jwt';
assert.throws(() => collectMcpServers(), /builtin:hana needs the auth mode "BTP destination"/);
// An agent takes one hana entry: two rows (in any spelling) are refused here, not posted.
row.querySelector('.mcp-auth-mode').value = 'destination';
addMcpServerRow({ url: 'Builtin:HANA/', auth_mode: 'destination',
    oauth: { systems: [{ name: 'other', destination: 'hana-other' }] } });
assert.throws(() => collectMcpServers(), e => {
    assert.strictEqual(e.message,
        'Two builtin:hana rows: an agent takes one. List every system in one row.');
    return true;
});
// Another type's block loads no systems and no switch; a stored non-boolean switch is not loaded.
({ row, out } = addAndCollect({ url: 'builtin:git', auth_mode: 'destination',
    oauth: { destination: 'GH', provider: 'github', repositories: ['a/b'], allow_select: true,
             systems: [{ name: 'x', destination: 'y' }] } }));
assert.strictEqual(row.querySelector('.dest-systems').value, '');
assert.strictEqual(row.querySelector('.dest-allow_select').checked, false);
({ row, out } = addAndCollect({ url: 'builtin:hana', auth_mode: 'destination',
    oauth: { systems: [{ name: 'erp_tenant', destination: 'd' }], allow_select: 'true' } }));
assert.deepStrictEqual(out.oauth, { systems: [{ name: 'erp_tenant', destination: 'd' }] });
// A stored system without a string name or destination is shown, the missing
// part empty (nothing is dropped), so a save refuses that line; an entry
// with neither part shows as "?", never as a blank line a save would skip.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow({ url: 'builtin:hana', auth_mode: 'destination',
    oauth: { systems: [{ name: 'erp_tenant', destination: 'd' }, { name: 'erp_x' },
                       { destination: 7 }, null] } });
row = document.querySelector('.mcp-server-row');
assert.strictEqual(row.querySelector('.dest-systems').value, 'erp_tenant d\nerp_x \n?\n?');
assert.throws(() => collectMcpServers(), /line 2 of Systems/);
row.querySelector('.dest-systems').value = 'erp_tenant d\nerp_x d2\n?\n?';
assert.throws(() => collectMcpServers(), /line 3 of Systems/);
// A new row typed as builtin:hana starts empty and unticked.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow();
row = document.querySelector('.mcp-server-row');
row.querySelector('.mcp-auth-mode').value = 'destination';
toggleOauthFields(row.querySelector('.mcp-auth-mode'));
hanaUrl(row, 'builtin:hana');
assert.strictEqual(row.querySelector('.dest-systems').value, '');
assert.strictEqual(row.querySelector('.dest-allow_select').checked, false);
assert.strictEqual(row.querySelector('.dest-field-systems').style.display, '');
// 7f. builtin:ina (analytical queries) is edited in the UI5 admin. A stored
//     row is shown with the destination option, its queries as a read-only
//     line and a fixed note, and goes back as it was loaded; a NEW row cannot
//     be made here.
const INA_NOTE_TEXT = 'Edited in the UI5 admin (Analytical queries)';
const INA_ENTRY = { url: 'builtin:ina', auth_mode: 'destination',
    oauth: { queries: ['sales-by-month', 'stock-levels'] } };
({ row, out } = addAndCollect(JSON.parse(JSON.stringify(INA_ENTRY))));
assert.deepStrictEqual(out, INA_ENTRY, 'sent back exactly as loaded');
assert.strictEqual(row.querySelector('.mcp-auth-mode').value, 'destination',
    'the destination option, not a blank select');
assert.strictEqual(row.querySelectorAll('.mcp-auth-mode option').length, 5, 'no option of its own');
assert.strictEqual(row.querySelector('.mcp-destination').style.display, 'block');
assert.strictEqual(row.querySelector('.dest-field-queries').style.display, '');
assert.strictEqual(row.querySelector('.dest-queries').textContent,
    'Queries: sales-by-month, stock-levels');
assert.strictEqual(row.querySelector('.dest-hint').textContent, INA_NOTE_TEXT);
// Read-only and nothing else of the form: no destination name (each query
// names its own), no identity switch, none of another built-in's fields.
assert.strictEqual(row.querySelector('.dest-field-queries input'), null,
    'no input to edit the queries');
assert.strictEqual(row.querySelector('.dest-field-queries textarea'), null);
for (const k of ['destination', 'user_context', 'services', 'allow_write', 'project', 'workspace',
                 'repositories', 'views', 'site', 'allow_send']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, 'none',
        k + ' is hidden');
}
console.log('INA:' + JSON.stringify(out));
// Query names are data: the line is text, never markup.
({ row, out } = addAndCollect({ url: 'builtin:ina', auth_mode: 'destination',
    oauth: { queries: ['<img src=x onerror=alert(1)>'] } }));
assert.strictEqual(row.querySelector('.dest-field-queries img'), null);
assert.strictEqual(row.querySelector('.dest-queries').textContent,
    'Queries: <img src=x onerror=alert(1)>');
assert.deepStrictEqual(out.oauth, { queries: ['<img src=x onerror=alert(1)>'] });
// The API's read-only marker is not part of the block and is not sent back.
({ row, out } = addAndCollect({ url: 'builtin:ina', auth_mode: 'destination',
    oauth: { queries: ['sales-by-month'], has_client_secret: false } }));
assert.deepStrictEqual(out, { url: 'builtin:ina', auth_mode: 'destination',
    oauth: { queries: ['sales-by-month'] } });
// Another spelling of the url is the same entry; the url goes out as loaded.
({ row, out } = addAndCollect({ url: 'Builtin:INA/', auth_mode: 'destination',
    oauth: { queries: ['sales-by-month'] } }));
assert.deepStrictEqual(out, { url: 'Builtin:INA/', auth_mode: 'destination',
    oauth: { queries: ['sales-by-month'] } });
// A row that is made another built-in is an ordinary row: nothing of the
// kept block rides along (a deliberate edit of the url).
({ row } = addAndCollect(JSON.parse(JSON.stringify(INA_ENTRY))));
row.querySelector('.mcp-url').value = 'builtin:jira';
syncDestinationFields(row);
row.querySelector('.dest-destination').value = 'JIRA';
row.querySelector('.dest-project').value = 'ABC';
assert.deepStrictEqual(collectMcpServers()[0], { url: 'builtin:jira', auth_mode: 'destination',
    oauth: { destination: 'JIRA', project: 'ABC' } });
// Another auth mode on the kept row is refused, not posted with the queries
// of the stored mode.
({ row } = addAndCollect(JSON.parse(JSON.stringify(INA_ENTRY))));
row.querySelector('.mcp-auth-mode').value = 'jwt';
assert.throws(() => collectMcpServers(), e => {
    assert.ok(/builtin:ina is edited in the UI5 admin \(Analytical queries\)/.test(e.message));
    return true;
});
// A new row cannot be made here: the dropdown has no such toolset and a url
// typed by hand is refused before the save, with a fixed text.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow();
row = document.querySelector('.mcp-server-row');
const optionText = [...row.querySelectorAll('option')].map(o => o.value + o.textContent).join();
assert.ok(!/builtin:ina/i.test(optionText), 'no option of a new row names builtin:ina');
row.querySelector('.mcp-url').value = 'builtin:ina';
row.querySelector('.mcp-auth-mode').value = 'destination';
toggleOauthFields(row.querySelector('.mcp-auth-mode'));
assert.throws(() => collectMcpServers(), e => {
    assert.strictEqual(e.message, 'builtin:ina is edited in the UI5 admin (Analytical queries); '
        + 'this page only keeps a stored entry.');
    return true;
});
// ... also with a stored row next to it: the typed one is not a stored one.
addMcpServerRow(JSON.parse(JSON.stringify(INA_ENTRY)));
assert.throws(() => collectMcpServers(), /builtin:ina is edited in the UI5 admin/);
// 7g. builtin:reconcile (migration reconciliation) on auth mode none: its
//     four fields are shown, filled from the stored block and posted back
//     exactly; nothing of another type, no destination name, no blank key.
const RECON_ENTRY = { url: 'builtin:reconcile', auth_mode: 'none',
    oauth: { arc1_server: 'https://arc1.example.com/mcp', target: 'SRC_1', batch_size: '500',
             mismatch_cap: '20000' } };
({ row, out } = addAndCollect(JSON.parse(JSON.stringify(RECON_ENTRY))));
assert.deepStrictEqual(out, RECON_ENTRY, 'load, save unchanged: the same four keys');
assert.strictEqual(row.querySelector('.mcp-auth-mode').value, 'none');
assert.strictEqual(row.querySelector('.mcp-destination').style.display, 'block', 'the fields are shown on none');
for (const k of ['arc1_server', 'target', 'batch_size', 'mismatch_cap']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, '', k + ' is shown');
}
for (const k of ['destination', 'user_context', 'min_score', 'lookback', 'project', 'allow_send', 'queries']) {
    assert.strictEqual(row.querySelector('.dest-field-' + k).style.display, 'none', k + ' is hidden');
}
assert.ok(/ARC-1/.test(row.querySelector('.dest-hint').textContent), 'the hint names the ARC-1 server');
console.log('RECON:' + JSON.stringify(out));
// The API's read-only marker and another type's keys never ride along.
({ row, out } = addAndCollect({ url: 'builtin:reconcile', auth_mode: 'none',
    oauth: { ...RECON_ENTRY.oauth, has_client_secret: false, min_score: '9.0', destination: 'X' } }));
assert.deepStrictEqual(out, RECON_ENTRY);
// Blank is the default: the key is left out; all blank, no block at all.
({ row } = addAndCollect(JSON.parse(JSON.stringify(RECON_ENTRY))));
row.querySelector('.dest-target').value = '  ';
row.querySelector('.dest-batch_size').value = ' 300 ';
row.querySelector('.dest-mismatch_cap').value = '';
assert.deepStrictEqual(collectMcpServers()[0].oauth,
    { arc1_server: 'https://arc1.example.com/mcp', batch_size: '300' });
({ row, out } = addAndCollect({ url: 'builtin:reconcile', auth_mode: 'none' }));
assert.deepStrictEqual(out, { url: 'builtin:reconcile', auth_mode: 'none' });
// The server's ranges, refused before the save with a text naming the
// field, never the value.
const reconRefused = [
    ['arc1_server', 'http://arc1.example.com/mcp', /^ARC-1 server:/],
    ['arc1_server', 'https://user:pw@arc1.example.com/mcp', /^ARC-1 server:/],
    ['arc1_server', 'https://arc1.example.com/mcp?token=abc', /^ARC-1 server:/],
    ['arc1_server', 'https://arc1.example.com/mcp#frag', /^ARC-1 server:/],
    ['arc1_server', 'https://h.example.com/' + 'a'.repeat(491), /^ARC-1 server:/],
    ['target', 'two words', /^Target:/],
    ['target', 'a'.repeat(65), /^Target:/],
    ['batch_size', '0', /^Batch size:/],
    ['batch_size', '10001', /^Batch size:/],
    ['batch_size', '1.5', /^Batch size:/],
    ['mismatch_cap', '200001', /^Mismatch cap:/],
    ['mismatch_cap', 'abc', /^Mismatch cap:/],
];
for (const [key, value, said] of reconRefused) {
    ({ row } = addAndCollect(JSON.parse(JSON.stringify(RECON_ENTRY))));
    row.querySelector('.dest-' + key).value = value;
    assert.throws(() => collectMcpServers(), e => {
        assert.ok(said.test(e.message), key + ': ' + e.message);
        // (A short number like '0' may occur in the rule's own range.)
        if (value.length > 4) assert.ok(!e.message.includes(value), 'the value is not repeated');
        return true;
    });
}
for (const [key, value] of [['batch_size', '10000'], ['mismatch_cap', '200000'], ['batch_size', '1'],
                            ['target', 'a'.repeat(64)], ['arc1_server', 'https://h.example.com/' + 'a'.repeat(490)]]) {
    ({ row } = addAndCollect(JSON.parse(JSON.stringify(RECON_ENTRY))));
    row.querySelector('.dest-' + key).value = value;
    assert.strictEqual(collectMcpServers()[0].oauth[key], value, key + ' at the edge is accepted');
}
// Another auth mode is refused before the save, never posted with the keys.
for (const mode of ['destination', 'oauth2', 'jwt']) {
    ({ row } = addAndCollect(JSON.parse(JSON.stringify(RECON_ENTRY))));
    row.querySelector('.mcp-auth-mode').value = mode;
    toggleOauthFields(row.querySelector('.mcp-auth-mode'));
    assert.throws(() => collectMcpServers(), /builtin:reconcile needs the auth mode "None \(public\)"/, mode);
}
// A row made another built-in drops the four keys; a remote server on none
// sends no block and its destination box stays hidden.
({ row } = addAndCollect(JSON.parse(JSON.stringify(RECON_ENTRY))));
row.querySelector('.mcp-url').value = 'builtin:sapnotes';
syncDestinationFields(row);
assert.strictEqual(row.querySelector('.mcp-destination').style.display, 'none');
assert.deepStrictEqual(collectMcpServers()[0], { url: 'builtin:sapnotes', auth_mode: 'none' });
row.querySelector('.mcp-auth-mode').value = 'destination';
toggleOauthFields(row.querySelector('.mcp-auth-mode'));
row.querySelector('.dest-destination').value = 'NVD';
assert.deepStrictEqual(collectMcpServers()[0].oauth, { destination: 'NVD' });
// A new row typed as builtin:reconcile on none shows its fields.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow();
row = document.querySelector('.mcp-server-row');
row.querySelector('.mcp-url').value = 'builtin:reconcile';
row.querySelector('.mcp-auth-mode').value = 'none';
toggleOauthFields(row.querySelector('.mcp-auth-mode'));
assert.strictEqual(row.querySelector('.mcp-destination').style.display, 'block');
row.querySelector('.dest-arc1_server').value = 'https://arc1.example.com/mcp';
assert.deepStrictEqual(collectMcpServers()[0], { url: 'builtin:reconcile', auth_mode: 'none',
    oauth: { arc1_server: 'https://arc1.example.com/mcp' } });
// B1: a new row typed as builtin:reconcile moves from another mode to none, once.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow();
row = document.querySelector('.mcp-server-row');
row.querySelector('.mcp-auth-mode').value = 'oauth2';
toggleOauthFields(row.querySelector('.mcp-auth-mode'));
row.querySelector('.mcp-url').value = 'builtin:reconcile';
syncDestinationFields(row);
assert.strictEqual(row.querySelector('.mcp-auth-mode').value, 'none', 'new reconcile row set to none');
assert.strictEqual(row.querySelector('.mcp-destination').style.display, 'block');
row.querySelector('.mcp-auth-mode').value = 'jwt';
toggleOauthFields(row.querySelector('.mcp-auth-mode'));
assert.strictEqual(row.querySelector('.mcp-auth-mode').value, 'jwt', 'a later choice is kept');
// B2: two builtin:reconcile rows are refused before the save.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow({ url: 'builtin:reconcile', auth_mode: 'none' });
addMcpServerRow({ url: 'Builtin:Reconcile/', auth_mode: 'none' });
assert.throws(() => collectMcpServers(), /Two builtin:reconcile rows/);
// 4b. Confluence keeps its space pin and api_base; nothing of Jira's, no user switch.
({ row, out } = addAndCollect({
    url: 'builtin:confluence', auth_mode: 'destination',
    oauth: { destination: 'JIRA', spaces: 'shERPa, DOCS', api_base: '/rest/api',
             user_context: true, allow_comment: true, project: 'ABC' },
}));
assert.strictEqual(row.querySelector('.dest-field-spaces').style.display, '');
assert.strictEqual(row.querySelector('.dest-field-api_base').style.display, '');
assert.strictEqual(row.querySelector('.dest-field-user_context').style.display, 'none');
assert.strictEqual(row.querySelector('.dest-field-allow_comment').style.display, 'none');
assert.strictEqual(row.querySelector('.dest-field-project').style.display, 'none');
assert.strictEqual(row.querySelector('.dest-api_base').placeholder, 'blank means /wiki/rest/api',
    "the API base hint is Confluence's on a confluence row");
assert.deepStrictEqual(out.oauth, { destination: 'JIRA', spaces: 'shERPa, DOCS', api_base: '/rest/api' });
({ row, out } = addAndCollect({ url: 'builtin:jira', auth_mode: 'destination',
    oauth: { destination: 'J', project: 'P' } }));
assert.strictEqual(row.querySelector('.dest-field-spaces').style.display, 'none', 'spaces is a confluence field');
assert.strictEqual(row.querySelector('.dest-api_base').placeholder, 'blank means /rest/api/2');
assert.strictEqual(row.querySelector('.dest-require_green_builds').checked, true);
// ... nor its workspace and branch: they are filled for a bitbucket row only.
assert.strictEqual(row.querySelector('.dest-workspace').value, '');
({ row, out } = addAndCollect({ url: 'builtin:jira', auth_mode: 'destination',
    oauth: { destination: 'JIRA', project: 'ABC', branch: 'main', workspace: 'x' } }));
assert.strictEqual(row.querySelector('.dest-workspace').value, '');
assert.strictEqual(row.querySelector('.dest-branch').value, '');
// The URL of a bitbucket row edited into a jira row: "Allow commenting" is one
// checkbox for both types, and what was ticked for the review must not
// arrive as Jira's allow_comment without anyone ticking it there.
({ row, out } = addAndCollect({ url: 'builtin:bitbucket', auth_mode: 'destination',
    oauth: BB_OAUTH }));
assert.strictEqual(row.querySelector('.dest-allow_comment').checked, true);
row.querySelector('.mcp-url').value = 'builtin:jira';
row.querySelector('.mcp-url').dispatchEvent(new window.Event('input', { bubbles: true }));
assert.strictEqual(row.querySelector('.dest-allow_comment').checked, false,
    'the shared checkbox is reset when the type changes');
row.querySelector('.dest-project').value = 'ABC';
assert.deepStrictEqual(collectMcpServers()[0],
    { url: 'builtin:jira', auth_mode: 'destination',
      oauth: { destination: 'BITBUCKET', project: 'ABC' } });
// And the other way round: a jira row that may comment, made a bitbucket row.
({ row, out } = addAndCollect({ url: 'builtin:jira', auth_mode: 'destination',
    oauth: { destination: 'JIRA', project: 'ABC', allow_comment: true } }));
assert.strictEqual(out.oauth.allow_comment, true);
row.querySelector('.mcp-url').value = 'builtin:bitbucket';
row.querySelector('.mcp-url').dispatchEvent(new window.Event('input', { bubbles: true }));
row.querySelector('.dest-workspace').value = 'acme-ws';
assert.deepStrictEqual(collectMcpServers()[0].oauth, { destination: 'JIRA', workspace: 'acme-ws' });
// Another spelling of the same type is no change: the tick stays.
({ row, out } = addAndCollect({ url: 'builtin:bitbucket', auth_mode: 'destination',
    oauth: BB_OAUTH }));
row.querySelector('.mcp-url').value = 'Builtin:Bitbucket/';
row.querySelector('.mcp-url').dispatchEvent(new window.Event('input', { bubbles: true }));
assert.strictEqual(row.querySelector('.dest-allow_comment').checked, true);
assert.strictEqual(row.querySelector('.dest-allow_approve').checked, true);
// Review B-bb-6: editing the URL keystroke by keystroke passes through
// strings that are no built-in at all. Only arriving at ANOTHER commenting
// type resets the switches; a typo corrected back to the same type keeps them.
const typeIntoUrl = (r, v) => {
    r.querySelector('.mcp-url').value = v;
    r.querySelector('.mcp-url').dispatchEvent(new window.Event('input', { bubbles: true }));
};
({ row, out } = addAndCollect({ url: 'builtin:bitbucket', auth_mode: 'destination',
    oauth: BB_OAUTH }));
typeIntoUrl(row, 'builtin:bitbucke');
typeIntoUrl(row, 'builtin:bitbuckett');
typeIntoUrl(row, '');
typeIntoUrl(row, 'builtin:gmail');
typeIntoUrl(row, 'builtin:bitbucket');
assert.strictEqual(row.querySelector('.dest-allow_comment').checked, true,
    'a URL edited back to the same type keeps "Allow commenting"');
assert.strictEqual(row.querySelector('.dest-allow_approve').checked, true,
    'a URL edited back to the same type keeps "Allow approving"');
// ... and arriving at the other commenting type through such strings still resets.
typeIntoUrl(row, 'builtin:ji');
typeIntoUrl(row, 'builtin:jira');
assert.strictEqual(row.querySelector('.dest-allow_comment').checked, false);
assert.strictEqual(row.querySelector('.dest-allow_approve').checked, false);
// A row loaded as another type and edited into a commenting type starts unticked,
// whatever the stored block said.
({ row, out } = addAndCollect({ url: 'builtin:gmail', auth_mode: 'destination',
    oauth: { destination: 'GMAIL', allow_comment: true } }));
typeIntoUrl(row, 'builtin:jira');
assert.strictEqual(row.querySelector('.dest-allow_comment').checked, false);
// A jira tick survives a typo too.
({ row, out } = addAndCollect({ url: 'builtin:jira', auth_mode: 'destination',
    oauth: { destination: 'JIRA', project: 'ABC', allow_comment: true } }));
typeIntoUrl(row, 'builtin:jir');
typeIntoUrl(row, 'builtin:jira');
assert.strictEqual(row.querySelector('.dest-allow_comment').checked, true);

// 8. A remote MCP server through a destination: the destination names the
//    host and holds the credential, so only {destination, user_context} is
//    stored (_clean_destination in agents/db.py). A round-trip edit must keep
//    user_context, or every caller silently becomes the technical user.
({ row, out } = addAndCollect({ url: 'https://arc1.example.com/mcp', auth_mode: 'destination',
    oauth: { destination: 'arc1-abap-readonly', user_context: true } }));
assert.strictEqual(row.querySelector('.dest-field-user_context').style.display, '',
    'the act-as-user switch is shown for a remote url');
assert.strictEqual(row.querySelector('.dest-user_context').checked, true,
    'and loaded from the stored server');
assert.strictEqual(row.querySelector('.dest-field-lookback').style.display, 'none',
    'no field the server would drop');
assert.ok(!row.querySelector('.dest-hint').textContent.includes('built-in toolsets only'),
    'no claim that only built-ins work');
assert.deepStrictEqual(out, { url: 'https://arc1.example.com/mcp', auth_mode: 'destination',
    oauth: { destination: 'arc1-abap-readonly', user_context: true } });
({ row, out } = addAndCollect({ url: 'https://arc1.example.com/mcp', auth_mode: 'destination',
    oauth: { destination: 'arc1-abap-readonly', project: 'ABC', lookback: '1d', allow_send: true } }));
assert.deepStrictEqual(out.oauth, { destination: 'arc1-abap-readonly' },
    'an app-level destination posts the name alone');
row.querySelector('.dest-user_context').checked = true;
syncDestinationFields(row);
assert.deepStrictEqual(collectMcpServers()[0].oauth,
    { destination: 'arc1-abap-readonly', user_context: true });

// 9. A NEW remote destination server defaults to acting as the user; a
//    built-in does not, a touched switch is respected, a stored false stays.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow();
row = document.querySelector('.mcp-server-row');
row.querySelector('.mcp-url').value = 'https://arc1.example.com/mcp';
row.querySelector('.mcp-auth-mode').value = 'destination';
toggleOauthFields(row.querySelector('.mcp-auth-mode'));
assert.strictEqual(row.querySelector('.dest-user_context').checked, true, 'new remote destination: on');
row.querySelector('.dest-destination').value = 'D';
assert.deepStrictEqual(collectMcpServers()[0].oauth, { destination: 'D', user_context: true });
row.querySelector('.mcp-url').value = 'builtin:jira';
syncDestinationFields(row);
assert.strictEqual(row.querySelector('.dest-user_context').checked, false, 'built-in: unchanged default');
row.querySelector('.mcp-url').value = 'https://arc1.example.com/mcp';
syncDestinationFields(row);
const cb = row.querySelector('.dest-user_context');
cb.checked = false;
userContextToggled(row);
row.querySelector('.mcp-url').value = 'https://other.example.com/mcp';
syncDestinationFields(row);
assert.strictEqual(cb.checked, false, 'a touched switch is not overridden');
({ row, out } = addAndCollect({ url: 'https://arc1.example.com/mcp', auth_mode: 'destination',
    oauth: { destination: 'D', user_context: false } }));
assert.strictEqual(row.querySelector('.dest-user_context').checked, false, 'stored false stays false');
assert.deepStrictEqual(out.oauth, { destination: 'D' });

// --- builtin:odata ---------------------------------------------------------
// The picker is a checkbox list. Events are dispatched, so the listeners the
// page installs are what is exercised (the auth-mode select and the API
// switch use inline handlers, which jsdom does not run: those are called).
const fire = (el, type) => el.dispatchEvent(new window.Event(type, { bubbles: true }));
const boxesOf = r => [...r.querySelectorAll('.dest-services .dest-service-check')];
const picked = r => boxesOf(r).filter(b => b.checked).map(b => b.value);
const boxOf = (r, name) => boxesOf(r).find(b => b.value === name);
const textOf = (r, name) => boxOf(r, name).closest('label').textContent;
const tick = (r, name, on) => { const b = boxOf(r, name); b.checked = on; fire(b, 'change'); };
const typeUrl = (r, url) => {
    const u = r.querySelector('.mcp-url');
    u.value = url;
    fire(u, 'input');
};
const commitUrl = (r, url) => { typeUrl(r, url); fire(r.querySelector('.mcp-url'), 'change'); };
const setMode = (r, mode) => {
    r.querySelector('.mcp-auth-mode').value = mode;
    toggleOauthFields(r.querySelector('.mcp-auth-mode'));
    updateEndpointHint();
};
const shown = (r, cls) => r.querySelector(cls).style.display;
const noteOf = r => r.querySelector('.dest-services-note').textContent;
const warningOf = r => r.querySelector('.dest-odata-warning').textContent;
const writeNoteOf = r => r.querySelector('.dest-allow_write-note').textContent;
const hintOf = r => r.querySelector('.dest-hint').textContent;
const expose = document.getElementById('agent-expose-api');
const setExpose = on => { expose.checked = on; updateEndpointHint(); };
const odata = (services, extra) => ({ url: 'builtin:odata', auth_mode: 'destination',
    oauth: Object.assign({ services }, extra || {}) });

// 10. The entry is {services, allow_write}: no destination, no identity.
({ row, out } = addAndCollect(odata(['purchase-requisitions'], { allow_write: true }),
    { odataServices: CATALOGUE }));
assert.deepStrictEqual(out, { url: 'builtin:odata', auth_mode: 'destination',
    oauth: { services: ['purchase-requisitions'], allow_write: true } });
assert.strictEqual(shown(row, '.dest-field-destination'), 'none', 'no destination name for odata');
assert.strictEqual(shown(row, '.dest-field-user_context'), 'none', 'no identity switch for odata');
assert.strictEqual(shown(row, '.dest-field-services'), '');
assert.strictEqual(shown(row, '.dest-field-allow_write'), '');
assert.strictEqual(row.querySelector('.dest-allow_write').checked, true);
assert.ok(hintOf(row).includes('Destination and identity come from each catalogue service'));
assert.ok(hintOf(row).includes('UI5 admin'));
assert.strictEqual(textOf(row, 'purchase-requisitions'), 'Purchase requisitions '
    + '(purchase-requisitions) — V2 — runs as signed-in user — has write operations');
assert.strictEqual(textOf(row, 'business-partners'),
    'Business partners (business-partners) — V2 — runs as technical user');
assert.ok(textOf(row, 'purchase-requisitions-v4').endsWith('— disabled'),
    'a disabled service is offered and marked');
assert.strictEqual(row.querySelector('.dest-field-services select'), null, 'no list box');
assert.strictEqual(row.querySelector('.dest-field-services input:not([type=checkbox])'), null,
    'no free-text field for service names');
assert.ok(boxesOf(row).every(b => b.type === 'checkbox' && !b.disabled));
// A large catalogue scrolls inside the list; what is ticked is named above it.
const listStyle = row.querySelector('.dest-services').style;
assert.ok(listStyle.maxHeight && listStyle.overflowY === 'auto', 'the list scrolls on its own');
const countOf = r => r.querySelector('.dest-services-count').textContent;
assert.strictEqual(countOf(row), "1 selected: 'purchase-requisitions'");
assert.strictEqual(row.querySelector('.dest-services-count').closest('label'), null);
tick(row, 'business-partners', true);
assert.strictEqual(countOf(row), "2 selected: 'business-partners', 'purchase-requisitions'");
tick(row, 'business-partners', false);
tick(row, 'purchase-requisitions', false);
assert.strictEqual(countOf(row), 'None selected');
tick(row, 'purchase-requisitions', true);

// 10a. Accessibility: the note and the warning are outside every <label>
//      (a click on that text must not move focus into the list or tick a
//      box), the group and the switch are described by them, and the switch's
//      label holds the two words only.
for (const cls of ['.dest-services-note', '.dest-odata-warning', '.dest-allow_write-note']) {
    assert.strictEqual(row.querySelector(cls).closest('label'), null, cls + ' is not in a label');
}
const group = row.querySelector('.dest-field-services [role=group]');
const describedBy = el => (el.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean)
    .map(id => document.getElementById(id));
assert.deepStrictEqual(describedBy(group),
    [row.querySelector('.dest-services-note'), row.querySelector('.dest-odata-warning')]);
assert.strictEqual(row.querySelector('.dest-odata-warning').getAttribute('role'), 'status');
const writeBox = row.querySelector('.dest-allow_write');
assert.strictEqual(writeBox.closest('label').textContent.trim(), 'Allow writes');
assert.deepStrictEqual(describedBy(writeBox), [row.querySelector('.dest-allow_write-note')]);

// 11. allow_write is only ever sent as true; the stored order is kept, and a
//     disabled service may stay attached.
({ row, out } = addAndCollect(odata(['purchase-requisitions-v4', 'business-partners']),
    { odataServices: CATALOGUE }));
assert.deepStrictEqual(out.oauth, { services: ['purchase-requisitions-v4', 'business-partners'] });
assert.ok(noteOf(row).includes('purchase-requisitions-v4') && noteOf(row).includes('isabled'),
    'the note says which attached service is disabled');
for (const notTrue of ['true', 1, false, null]) {
    ({ row, out } = addAndCollect(odata(['business-partners'], { allow_write: notTrue })));
    assert.strictEqual(row.querySelector('.dest-allow_write').checked, false,
        'only the boolean true ticks the switch');
    assert.deepStrictEqual(out.oauth, { services: ['business-partners'] });
}
row.querySelector('.dest-allow_write').checked = true;
fire(row.querySelector('.dest-allow_write'), 'change');
assert.strictEqual(collectMcpServers()[0].oauth.allow_write, true, 'a JSON boolean, not a string');

// 11a. Order of the posted list: stored names first, in the stored order;
//      then the newly ticked ones in catalogue order, whatever the click order.
({ row } = addAndCollect(odata(['purchase-requisitions-v4', 'gone-service'])));
tick(row, 'purchase-requisitions', true);
tick(row, 'business-partners', true);
assert.deepStrictEqual(collectMcpServers()[0].oauth, { services:
    ['purchase-requisitions-v4', 'gone-service', 'business-partners', 'purchase-requisitions'] });
// One click changes one service, never the rest of the selection.
tick(row, 'business-partners', false);
assert.deepStrictEqual(collectMcpServers()[0].oauth, { services:
    ['purchase-requisitions-v4', 'gone-service', 'purchase-requisitions'] });

// 12. Nothing of another built-in is posted: not what a stored block holds,
//     not what the row's other fields still hold after the url changed.
({ row, out } = addAndCollect({ url: 'builtin:odata', auth_mode: 'destination',
    oauth: { services: ['business-partners', 'business-partners'], destination: 'S4_ODATA_TECH',
             user_context: true, mailbox: 'svc@example.com', project: 'ABC', allow_send: true,
             allow_comment: true, theme: { band: '#102030' }, has_client_secret: false } }));
assert.deepStrictEqual(out.oauth, { services: ['business-partners'] },
    'exactly the two keys, de-duplicated');
({ row } = addAndCollect({ url: 'builtin:outlook', auth_mode: 'destination',
    oauth: { destination: 'GRAPH', user_context: true, lookback: '2d', recipients: 'a@x',
             allow_send: true, theme: { band: '#102030' } } }));
typeUrl(row, 'Builtin:OData/');
assert.strictEqual(shown(row, '.dest-field-services'), '', 'typing the url shows the picker');
tick(row, 'business-partners', true);
assert.deepStrictEqual(collectMcpServers()[0].oauth, { services: ['business-partners'] });

// 13. No other server type posts services or allow_write, and the write
//     switch is only ever loaded for, and kept on, a builtin:odata row.
({ row, out } = addAndCollect({ url: 'builtin:jira', auth_mode: 'destination',
    oauth: { destination: 'JIRA', project: 'ABC', services: ['business-partners'],
             allow_write: true } }));
assert.deepStrictEqual(out.oauth, { destination: 'JIRA', project: 'ABC' });
assert.strictEqual(row.querySelector('.dest-allow_write').checked, false,
    'a stored allow_write of another type does not tick the switch');
typeUrl(row, 'builtin:odata');
assert.strictEqual(row.querySelector('.dest-allow_write').checked, false,
    'so making the row an odata row grants no writes');
({ row, out } = addAndCollect({ url: 'https://arc1.example.com/mcp', auth_mode: 'destination',
    oauth: { destination: 'D', services: ['business-partners'], allow_write: true } }));
assert.deepStrictEqual(out.oauth, { destination: 'D' });
assert.strictEqual(shown(row, '.dest-field-services'), 'none');
assert.strictEqual(shown(row, '.dest-field-allow_write'), 'none');
assert.strictEqual(shown(row, '.dest-field-destination'), '',
    'every other type names a destination');
({ row } = addAndCollect(odata(['business-partners'], { allow_write: true })));
const writesOn = r => r.querySelector('.dest-allow_write').checked;
const clearedOf = r => r.querySelector('.dest-allow_write-cleared').textContent;
// Retyping a character is not a decision: nothing is unticked while typing,
// or the next save would silently post the entry without allow_write.
typeUrl(row, 'builtin:odat');
typeUrl(row, 'builtin:odata');
assert.strictEqual(writesOn(row), true, 'retyping a character does not untick');
assert.strictEqual(clearedOf(row), '');
assert.deepStrictEqual(collectMcpServers()[0].oauth,
    { services: ['business-partners'], allow_write: true });
// Leaving the field with another url is: the switch is cleared, and says so.
commitUrl(row, 'builtin:jira');
assert.strictEqual(writesOn(row), false, 'leaving the field with another url clears the switch');
assert.ok(!('allow_write' in collectMcpServers()[0].oauth));
commitUrl(row, 'builtin:odata');
assert.deepStrictEqual(collectMcpServers()[0].oauth, { services: ['business-partners'] },
    'coming back starts without writes');
assert.ok(/Writes were switched off because the URL was edited; tick again/.test(clearedOf(row)),
    clearedOf(row));
assert.strictEqual(row.querySelector('.dest-allow_write-cleared').closest('label'), null);
updateEndpointHint();
typeUrl(row, 'builtin:odata');
assert.ok(clearedOf(row) !== '', 'the line stays until the switch is touched');
row.querySelector('.dest-allow_write').checked = true;
fire(row.querySelector('.dest-allow_write'), 'change');
assert.strictEqual(clearedOf(row), '', 'touching the switch removes the line');
assert.strictEqual(collectMcpServers()[0].oauth.allow_write, true);
// A switch that was off loses nothing, so there is nothing to say.
({ row } = addAndCollect(odata(['business-partners'])));
commitUrl(row, 'builtin:jira');
commitUrl(row, 'builtin:odata');
assert.strictEqual(clearedOf(row), '');

// 13a. A brand-new row: the url typed afterwards, writes off, none posted.
document.getElementById('agent-mcp-servers').innerHTML = '';
addMcpServerRow();
row = document.querySelector('.mcp-server-row');
setMode(row, 'destination');
typeUrl(row, 'builtin:odata');
assert.strictEqual(row.querySelector('.dest-allow_write').checked, false,
    'writes are off by default');
assert.deepStrictEqual(picked(row), [], 'nothing is attached by default');
assert.throws(() => collectMcpServers(), /Select at least one OData service/);
tick(row, 'purchase-requisitions', true);
assert.deepStrictEqual(collectMcpServers(), [{ url: 'builtin:odata', auth_mode: 'destination',
    oauth: { services: ['purchase-requisitions'] } }]);

// 14. A stored name the catalogue no longer has is a ticked box, marked, and
//     still posted: the server refuses it, the note says to remove it.
({ row, out } = addAndCollect(odata(['gone-service', 'business-partners'])));
assert.deepStrictEqual(picked(row).sort(), ['business-partners', 'gone-service']);
assert.strictEqual(textOf(row, 'gone-service'), 'gone-service (not in catalogue)');
assert.deepStrictEqual(out.oauth, { services: ['gone-service', 'business-partners'] });
assert.ok(/gone-service/.test(noteOf(row)) && /[Rr]emove|[Uu]ntick/.test(noteOf(row)),
    noteOf(row));
tick(row, 'gone-service', false);
assert.ok(!/gone-service/.test(noteOf(row)), 'the note follows the selection');
assert.deepStrictEqual(collectMcpServers()[0].oauth, { services: ['business-partners'] });

// 15. No service selected: refused here, never posted as an empty list.
tick(row, 'business-partners', false);
assert.throws(() => collectMcpServers(), /Select at least one OData service/);
// ... and builtin:odata on another auth mode is refused, not posted.
tick(row, 'business-partners', true);
setMode(row, 'oauth2');
assert.throws(() => collectMcpServers(), /builtin:odata.*BTP destination/);

// 16. One builtin:odata entry per agent: the other row offers no services,
//     says so without telling which one to remove, and the save is blocked.
({ row } = addAndCollect(odata(['business-partners'])));
addMcpServerRow(odata(['purchase-requisitions']));
let rows = [...document.querySelectorAll('.mcp-server-row')];
assert.strictEqual(shown(rows[0], '.dest-field-services'), '');
assert.strictEqual(shown(rows[1], '.dest-field-services'), 'none');
assert.strictEqual(shown(rows[1], '.dest-field-allow_write'), 'none');
assert.ok(/[Tt]wo builtin:odata rows/.test(hintOf(rows[1])) && /keep one/i.test(hintOf(rows[1])),
    hintOf(rows[1]));
assert.ok(!/remove this row/i.test(hintOf(rows[1])), 'the hint does not pick the row to remove');
assert.throws(() => collectMcpServers(), /[Tt]wo builtin:odata rows/);
rows[0].remove();
updateEndpointHint();
assert.strictEqual(shown(rows[1], '.dest-field-services'), '', 'the remaining row is the entry');
assert.deepStrictEqual(collectMcpServers().map(s => s.oauth),
    [{ services: ['purchase-requisitions'] }]);

// 16a. The entry is the row that holds the stored services, not the first
//      row in the list: an earlier row whose url is edited to builtin:odata
//      must not turn the stored entry into "the duplicate".
document.getElementById('agent-mcp-servers').innerHTML = '';
renderMcpServers([{ url: 'https://arc1.example.com/mcp', auth_mode: 'destination',
                    oauth: { destination: 'D' } },
                  odata(['purchase-requisitions'], { allow_write: true })]);
rows = [...document.querySelectorAll('.mcp-server-row')];
typeUrl(rows[0], 'builtin:odata');
assert.strictEqual(shown(rows[1], '.dest-field-services'), '', 'the stored entry stays the entry');
assert.strictEqual(shown(rows[0], '.dest-field-services'), 'none');
assert.ok(/[Tt]wo builtin:odata rows/.test(hintOf(rows[0])), hintOf(rows[0]));
assert.throws(() => collectMcpServers(), /[Tt]wo builtin:odata rows/);
typeUrl(rows[0], 'https://arc1.example.com/mcp');
assert.deepStrictEqual(collectMcpServers()[1].oauth,
    { services: ['purchase-requisitions'], allow_write: true }, 'nothing of the entry was lost');
// A first row with the url on another auth mode is not the entry either.
document.getElementById('agent-mcp-servers').innerHTML = '';
renderMcpServers([{ url: 'builtin:odata', auth_mode: 'jwt' }]);
addMcpServerRow();
rows = [...document.querySelectorAll('.mcp-server-row')];
setMode(rows[1], 'destination');
typeUrl(rows[1], 'builtin:odata');
assert.strictEqual(shown(rows[1], '.dest-field-services'), '',
    'the destination-mode row is the entry, not the earlier row on another mode');
tick(rows[1], 'business-partners', true);
assert.throws(() => collectMcpServers(), /[Tt]wo builtin:odata rows/, 'still two rows: no save');

// 16b. An empty url makes collectMcpServers skip a row. For the row that
//      holds OData services that would save the agent without its entry and
//      without a word, so it blocks the save and names the choice.
document.getElementById('agent-mcp-servers').innerHTML = '';
renderMcpServers([{ url: 'https://arc1.example.com/mcp', auth_mode: 'destination',
                    oauth: { destination: 'D' } },
                  odata(['purchase-requisitions'])]);
rows = [...document.querySelectorAll('.mcp-server-row')];
commitUrl(rows[1], '  ');
assert.throws(() => collectMcpServers(),
    /empty URL.*builtin:odata.*remove the row/, 'the stored entry is not dropped silently');
commitUrl(rows[1], 'builtin:odata');
assert.deepStrictEqual(collectMcpServers()[1].oauth, { services: ['purchase-requisitions'] });
// ... also for services ticked in a new row; any other empty row is skipped
// as it always was.
rows[1].remove();
addMcpServerRow();
rows = [...document.querySelectorAll('.mcp-server-row')];
assert.strictEqual(collectMcpServers().length, 1, 'an empty new row is skipped');
setMode(rows[1], 'destination');
commitUrl(rows[1], 'builtin:odata');
tick(rows[1], 'business-partners', true);
commitUrl(rows[1], '');
assert.throws(() => collectMcpServers(), /empty URL.*builtin:odata/);
tick(rows[1], 'business-partners', false);
assert.strictEqual(collectMcpServers().length, 1, 'nothing ticked: skipped like any empty row');

// 17. Exposed for job runs + a service that runs as the signed-in user: warn.
({ row } = addAndCollect(odata(['business-partners', 'purchase-requisitions'])));
assert.strictEqual(warningOf(row), '', 'no warning while the agent is not exposed for runs');
setExpose(true);
assert.ok(warningOf(row).startsWith('Warning:'), 'not told apart from the note by colour alone');
assert.ok(warningOf(row).includes('Purchase requisitions') && /signed-in user/.test(warningOf(row))
    && /refused/.test(warningOf(row)), warningOf(row));
assert.ok(!warningOf(row).includes('Business partners'), 'a technical-user service is not named');
// A status region is announced when it changes: it is not rebuilt with the
// same text on every sync (every keystroke in any row's url runs one).
const warnNode = row.querySelector('.dest-odata-warning').firstChild;
updateEndpointHint();
typeUrl(row, 'builtin:odata');
tick(row, 'business-partners', true);
assert.ok(row.querySelector('.dest-odata-warning').firstChild === warnNode,
    'an unchanged warning is left alone');
tick(row, 'purchase-requisitions', false);
assert.strictEqual(warningOf(row), '', 'technical-user services only: nothing to warn about');
setExpose(false);

// 17a. The write switch says what it opens: the selected services that have
//      write operations enabled, or that none has one yet; and that it is a
//      standing grant.
({ row } = addAndCollect(odata(['business-partners'])));
assert.ok(/standing grant/.test(writeNoteOf(row)) && /later/.test(writeNoteOf(row)),
    writeNoteOf(row));
assert.ok(/None of the selected services has a write operation enabled/.test(writeNoteOf(row)),
    writeNoteOf(row));
tick(row, 'purchase-requisitions', true);
assert.ok(writeNoteOf(row).includes('"Purchase requisitions"')
    && !writeNoteOf(row).includes('"Business partners"')
    && !/None of the selected/.test(writeNoteOf(row)), writeNoteOf(row));

// 18. Catalogue text is rendered as text.
const EVIL = '<img src=x onerror=alert(1)>';
({ row, out } = addAndCollect(odata(['evil']),
    { odataServices: [{ name: 'evil', title: EVIL, purpose: '<b>p</b>', destination: 'D',
                        user_context: true, odata_version: 'v2', enabled: false,
                        has_write: true }] }));
setExpose(true);
assert.strictEqual(row.querySelector('img'), null, 'a title never becomes markup');
assert.strictEqual(row.querySelector('.dest-field-services b'), null);
assert.ok(textOf(row, 'evil').startsWith(EVIL + ' (evil)'));
assert.ok(warningOf(row).includes(EVIL) && writeNoteOf(row).includes(EVIL));
setExpose(false);
// ... a catalogue answer that is not a list of named services offers nothing,
row = addRow(odata([]), { odataServices: [{ title: 'no name' }, null, 'x', { name: 7 }] });
assert.strictEqual(boxesOf(row).length, 0);
// ... and a field the answer lacks is not guessed: no empty version, and an
// unknown identity is not shown as the technical user.
row = addRow(odata([]),
    { odataServices: [{ name: 'bare' }, { name: 'tech', user_context: false }] });
assert.strictEqual(textOf(row, 'bare'), 'bare — identity unknown');
assert.strictEqual(textOf(row, 'tech'), 'tech — runs as technical user');

// 19. An empty catalogue: nothing to pick, a pointer to the UI5 admin, and
//     still no free-text field.
row = addRow(odata([]), { odataServices: [] });
assert.strictEqual(shown(row, '.dest-services'), 'none');
assert.ok(/empty/.test(noteOf(row)) && /UI5 admin/.test(noteOf(row)), noteOf(row));
assert.strictEqual(row.querySelector('.dest-field-services input'), null);
assert.strictEqual(row.querySelector('.dest-field-services textarea'), null);
assert.throws(() => collectMcpServers(), /Select at least one OData service/);

// 20. A 422 is shown as its message text, whichever shape FastAPI sends.
assert.strictEqual(errText({ detail: "unknown OData service 'gone-service'" }),
    "unknown OData service 'gone-service'");
assert.ok(errText({ detail: [{ loc: ['body', 'mcp_servers', 0], type: 'value_error',
    msg: 'Value error, builtin:odata requires oauth.services' }] })
    .includes('builtin:odata requires oauth.services'));

(async () => {
    // 21. The catalogue is fetched when the editor opens; rows already drawn
    //     are filled in and keep what they had selected. Until it is in, the
    //     boxes cannot be changed, and a save posts the stored entry as it is.
    let calls = [];
    let answer = () => ({ ok: true, status: 200, json: async () => CATALOGUE });
    global.fetch = async (url, opts) => {
        calls.push([url, (opts && opts.method) || 'GET', opts && opts.body]);
        return answer(url, opts);
    };
    setODataCatalogue(null);
    ({ row, out } = addAndCollect(odata(['purchase-requisitions', 'gone-service'],
        { allow_write: true })));
    const asStored = { services: ['purchase-requisitions', 'gone-service'], allow_write: true };
    assert.deepStrictEqual(out.oauth, asStored,
        'a save before the catalogue is in changes nothing');
    assert.strictEqual(textOf(row, 'gone-service'), 'gone-service',
        'nothing is called missing before the catalogue is known');
    assert.ok(boxesOf(row).length === 2 && boxesOf(row).every(b => b.disabled && b.checked),
        'not editable while loading');
    assert.ok(/catalogue is not known/.test(writeNoteOf(row)),
        'the switch is not offered blind: ' + writeNoteOf(row));
    await loadODataCatalogue();
    assert.deepStrictEqual(calls.map(c => c.slice(0, 2)), [['/admin/api/odata/services', 'GET']]);
    assert.strictEqual(boxesOf(row).length, 4);
    assert.ok(boxesOf(row).every(b => !b.disabled), 'editable once the catalogue is known');
    assert.strictEqual(textOf(row, 'gone-service'), 'gone-service (not in catalogue)');
    assert.deepStrictEqual(collectMcpServers()[0].oauth, asStored);

    // 22. The call fails: say so, point to the UI5 admin, keep the stored
    //     entry as it is, lock the boxes, offer no free text.
    const failures = [
        () => ({ ok: false, status: 403, json: async () => ({ detail: 'Forbidden' }) }),
        () => { throw new Error('network'); },
        () => ({ ok: true, status: 200, json: async () => ({ not: 'a list' }) }),
    ];
    for (const failing of failures) {
        answer = failing;
        await loadODataCatalogue();
        assert.ok(/could not be loaded/.test(noteOf(row)) && /UI5 admin/.test(noteOf(row)),
            noteOf(row));
        assert.deepStrictEqual(picked(row), ['purchase-requisitions', 'gone-service']);
        assert.ok(boxesOf(row).every(b => b.disabled), 'not editable without a catalogue');
        assert.ok(/catalogue is not known/.test(writeNoteOf(row)), writeNoteOf(row));
        assert.strictEqual(textOf(row, 'gone-service'), 'gone-service');
        assert.strictEqual(
            row.querySelector('.dest-field-services input:not([type=checkbox])'), null);
        assert.deepStrictEqual(collectMcpServers()[0].oauth, asStored);
    }
    row = addRow(odata([]));
    assert.strictEqual(shown(row, '.dest-services'), 'none');
    assert.ok(/could not be loaded/.test(noteOf(row)));

    // 23. A slow answer of an earlier open never overwrites a later one.
    let release;
    answer = () => new Promise(resolve => {
        release = () => resolve({ ok: true, status: 200, json: async () => [] });
    });
    const slow = loadODataCatalogue();
    await Promise.resolve();
    const releaseSlow = release;
    answer = () => ({ ok: true, status: 200, json: async () => CATALOGUE });
    await loadODataCatalogue();
    releaseSlow();
    await slow;
    assert.strictEqual(boxesOf(row).length, 3, 'the later answer stands');

    // 24. saveAgent() with an odata row: the request body carries the entry
    //     and nothing else in its block, and a refusal is shown as text.
    ({ row } = addAndCollect(odata(['purchase-requisitions'], { allow_write: true })));
    tick(row, 'business-partners', true);
    calls = [];
    const refusal = "unknown OData service '<b>x</b>'";
    answer = () => ({ ok: false, status: 422, statusText: 'Unprocessable Entity',
                      json: async () => ({ detail: refusal }) });
    await saveAgent();
    assert.deepStrictEqual(calls.map(c => c.slice(0, 2)), [['/admin/api/agents/7', 'PUT']]);
    const sent = JSON.parse(calls[0][2]);
    assert.deepStrictEqual(sent.mcp_servers, [{ url: 'builtin:odata', auth_mode: 'destination',
        oauth: { services: ['purchase-requisitions', 'business-partners'], allow_write: true } }]);
    assert.strictEqual(sent.mcp_servers[0].oauth.allow_write, true);
    const toastEl = document.getElementById('toast');
    assert.strictEqual(toastEl.textContent, 'Save failed: ' + refusal);
    assert.strictEqual(toastEl.querySelector('b'), null, 'server text is not markup');
    // ... and a row the form refuses is never sent at all.
    tick(row, 'purchase-requisitions', false);
    tick(row, 'business-partners', false);
    calls = [];
    await saveAgent();
    assert.deepStrictEqual(calls, [], 'no request for an entry without services');
    assert.strictEqual(toastEl.textContent, 'Select at least one OData service');

    // 24b. saveAgent() with a kept builtin:ina row posts the entry as loaded.
    document.getElementById('agent-mcp-servers').innerHTML = '';
    renderMcpServers(JSON.parse(JSON.stringify([INA_ENTRY])));
    calls = [];
    answer = () => ({ ok: false, status: 422, statusText: 'Unprocessable Entity',
                      json: async () => ({ detail: 'refused for the test' }) });
    await saveAgent();
    assert.deepStrictEqual(calls.map(c => c.slice(0, 2)), [['/admin/api/agents/7', 'PUT']]);
    assert.deepStrictEqual(JSON.parse(calls[0][2]).mcp_servers, [INA_ENTRY],
        'the posted entry is the loaded one');

    // 24c. builtin:hana: "Allow SELECT" covers every system of the entry, so a
    //      save asks again when it would cover a system no answer covered yet
    //      (the stored systems of a loaded allow_select entry, or the systems
    //      at the last OK). One question per save; Cancel sends nothing.
    {
        const asked = [];
        let okAnswer = false;
        global.confirm = (msg) => { asked.push(msg); return okAnswer; };
        const putOf = () => calls.filter(c => c[1] === 'PUT');
        const hanaSent = () => JSON.parse(putOf()[putOf().length - 1][2]).mcp_servers[0];
        const hanaRow = (oauth) => {
            document.getElementById('agent-mcp-servers').innerHTML = '';
            addMcpServerRow({ url: 'builtin:hana', auth_mode: 'destination', oauth });
            return document.querySelector('.mcp-server-row');
        };
        const sys = (r) => r.querySelector('.dest-systems');
        const box = (r) => r.querySelector('.dest-allow_select');
        const save = async () => { calls = []; await saveAgent(); };
        // (a) Stored with allow_select and one system: a second line asks once.
        let r = hanaRow({ systems: [{ name: 'erp_tenant', destination: 'HANA_ERP_TENANT' }],
                          allow_select: true });
        assert.deepStrictEqual(asked, [], 'loading asks nothing');
        await save();
        assert.deepStrictEqual(asked, [], 'the stored systems are covered');
        assert.strictEqual(putOf().length, 1);
        sys(r).value = 'erp_tenant HANA_ERP_TENANT\nerp_systemdb HANA_ERP_SYS';
        assert.strictEqual(collectMcpServers()[0].oauth.allow_select, true);
        assert.deepStrictEqual(asked, [], 'collecting (the unsaved-changes check) asks nothing');
        await save();
        assert.deepStrictEqual(asked, [HANA_CONFIRM], 'one question, naming no system');
        assert.deepStrictEqual(calls, [], 'Cancel sends nothing');
        assert.strictEqual(box(r).checked, true, 'Cancel leaves the box as it is');
        assert.strictEqual(sys(r).value, 'erp_tenant HANA_ERP_TENANT\nerp_systemdb HANA_ERP_SYS');
        okAnswer = true;
        await save();
        assert.strictEqual(asked.length, 2, 'asked again at the next save');
        assert.strictEqual(putOf().length, 1);
        assert.deepStrictEqual(hanaSent(), { url: 'builtin:hana', auth_mode: 'destination',
            oauth: { systems: [{ name: 'erp_tenant', destination: 'HANA_ERP_TENANT' },
                               { name: 'erp_systemdb', destination: 'HANA_ERP_SYS' }],
                     allow_select: true } });
        await save();
        assert.strictEqual(asked.length, 2, 'OK covers the systems it was asked for');
        assert.strictEqual(putOf().length, 1);
        // A destination changed on a covered line is a new system.
        sys(r).value = 'erp_tenant HANA_ERP_OTHER\nerp_systemdb HANA_ERP_SYS';
        await save();
        assert.strictEqual(asked.length, 3, 'a changed destination asks');
        // A system dropped asks nothing: what is left was covered.
        sys(r).value = 'erp_tenant HANA_ERP_OTHER';
        await save();
        assert.strictEqual(asked.length, 3);
        assert.strictEqual(putOf().length, 1);
        // (b) Ticked here (OK), then a line added: asked once more at the save.
        asked.length = 0;
        r = hanaRow({ systems: [{ name: 'erp_tenant', destination: 'HANA_ERP_TENANT' }] });
        box(r).checked = true;
        box(r).dispatchEvent(new window.Event('change', { bubbles: true }));
        assert.deepStrictEqual(asked, [HANA_CONFIRM], 'ticking asks');
        await save();
        assert.strictEqual(asked.length, 1, 'ticked with OK, saved unchanged: not asked again');
        assert.strictEqual(hanaSent().oauth.allow_select, true);
        sys(r).value = 'erp_tenant HANA_ERP_TENANT\nerp_systemdb HANA_ERP_SYS';
        await save();
        assert.strictEqual(asked.length, 2, 'a system added after the tick asks');
        assert.strictEqual(putOf().length, 1);
        // The tick's answer covers the systems listed at that moment.
        sys(r).value = 'erp_tenant HANA_ERP_TENANT';
        box(r).checked = false;
        box(r).dispatchEvent(new window.Event('change', { bubbles: true }));
        sys(r).value = 'erp_tenant HANA_ERP_TENANT\nerp_systemdb HANA_ERP_SYS';
        box(r).checked = true;
        box(r).dispatchEvent(new window.Event('change', { bubbles: true }));
        assert.strictEqual(asked.length, 3);
        await save();
        assert.strictEqual(asked.length, 3, 'covered by the tick');
        // (c) Unticked: never asked at a save, whatever the systems.
        asked.length = 0;
        r = hanaRow({ systems: [{ name: 'erp_tenant', destination: 'HANA_ERP_TENANT' }] });
        sys(r).value = 'erp_tenant HANA_ERP_TENANT\nerp_systemdb HANA_ERP_SYS';
        await save();
        assert.deepStrictEqual(asked, []);
        assert.strictEqual(putOf().length, 1);
        assert.strictEqual(hanaSent().oauth.allow_select, undefined);
        // (d) A URL edit to another type and back forgets what was covered.
        r = hanaRow({ systems: [{ name: 'erp_tenant', destination: 'HANA_ERP_TENANT' }],
                      allow_select: true });
        const urlTo = (v) => {
            r.querySelector('.mcp-url').value = v;
            r.querySelector('.mcp-url').dispatchEvent(new window.Event('input', { bubbles: true }));
        };
        urlTo('builtin:git');
        urlTo('builtin:hana');
        assert.strictEqual(box(r).checked, false);
        box(r).checked = true;   // set without its change event: no tick question
        okAnswer = false;
        await save();
        assert.deepStrictEqual(asked, [HANA_CONFIRM], 'nothing is covered after a type change');
        assert.deepStrictEqual(calls, []);
        // (e) "Allow SELECT on all schemas" has its own question and its own coverage.
        asked.length = 0;
        const allOf = (r2) => r2.querySelector('.dest-allow_select_all');
        r = hanaRow({ systems: [{ name: 'erp_tenant', destination: 'HANA_ERP_TENANT' }],
                      allow_select: true, allow_select_all: true });
        okAnswer = true;
        await save();
        assert.deepStrictEqual(asked, [], 'the stored systems are covered for both switches');
        assert.strictEqual(hanaSent().oauth.allow_select_all, true);
        sys(r).value = 'erp_tenant HANA_ERP_TENANT\nerp_systemdb HANA_ERP_SYS';
        global.confirm = (msg) => { asked.push(msg); return msg === HANA_CONFIRM; };
        await save();
        assert.deepStrictEqual(asked, [HANA_CONFIRM, HANA_ALL_CONFIRM], 'both questions, in this order');
        assert.deepStrictEqual(calls, [], 'Cancel on the second sends nothing');
        assert.strictEqual(allOf(r).checked, true, 'Cancel leaves the box as it is');
        global.confirm = (msg) => { asked.push(msg); return true; };
        await save();
        assert.deepStrictEqual(asked.slice(2), [HANA_ALL_CONFIRM], 'the first OK covered its systems');
        assert.deepStrictEqual(hanaSent().oauth, {
            systems: [{ name: 'erp_tenant', destination: 'HANA_ERP_TENANT' },
                      { name: 'erp_systemdb', destination: 'HANA_ERP_SYS' }],
            allow_select: true, allow_select_all: true });
        await save();
        assert.strictEqual(asked.length, 3, 'covered now');
        // Ticked here (OK), then a system added: its question again at the save.
        asked.length = 0;
        r = hanaRow({ systems: [{ name: 'erp_tenant', destination: 'HANA_ERP_TENANT' }],
                      allow_select: true });
        allOf(r).checked = true;
        allOf(r).dispatchEvent(new window.Event('change', { bubbles: true }));
        assert.deepStrictEqual(asked, [HANA_ALL_CONFIRM], 'ticking asks');
        await save();
        assert.strictEqual(asked.length, 1, 'ticked with OK, saved unchanged: not asked again');
        assert.strictEqual(hanaSent().oauth.allow_select_all, true);
        sys(r).value = 'erp_tenant HANA_ERP_TENANT\nerp_systemdb HANA_ERP_SYS';
        await save();
        assert.deepStrictEqual(asked, [HANA_ALL_CONFIRM, HANA_CONFIRM, HANA_ALL_CONFIRM],
            'a system added after the tick asks both');
        global.confirm = () => true;
    }

    // 24d. An agent save or delete reloads the running agents on the server;
    //      the toast says what the answer says (reloaded / reload_failed, the
    //      X-OData-* headers of a delete), the old advice when it says neither.
    {
        const realLoadAgents = loadAgents;
        loadAgents = async () => {};
        global.confirm = () => true;
        document.getElementById('agent-mcp-servers').innerHTML = '';
        addMcpServerRow({ url: 'builtin:sapnotes', auth_mode: 'none' });
        const toastEl = document.getElementById('toast');
        const saved = (outcome) => () => ({ ok: true, status: 200,
            json: async () => ({ id: 7, name: 'uiodata', ...outcome }) });
        const deleted = (h) => () => ({ ok: true, status: 204,
            headers: { get: (n) => h[n.toLowerCase()] ?? null },
            json: async () => { throw new Error('no body'); } });
        answer = saved({ reloaded: true, reload_failed: false });
        await saveAgent();
        assert.strictEqual(toastEl.textContent, 'Saved and active.');
        assert.ok(toastEl.className.includes('success'));
        answer = saved({ reloaded: false, reload_failed: true });
        await saveAgent();
        assert.strictEqual(toastEl.textContent,
            'Saved, but not active yet: click "Reload agents".');
        assert.ok(toastEl.className.includes('warning'));
        answer = saved({});
        await saveAgent();
        assert.strictEqual(toastEl.textContent, 'Saved. Click "Reload agents" to activate.');
        answer = deleted({ 'x-odata-reloaded': 'true', 'x-odata-reload-failed': 'false' });
        await deleteAgentRow(7, 'uiodata');
        assert.strictEqual(toastEl.textContent, 'Deleted and active.');
        answer = deleted({ 'x-odata-reloaded': 'false', 'x-odata-reload-failed': 'true' });
        await deleteAgentRow(7, 'uiodata');
        assert.strictEqual(toastEl.textContent,
            'Deleted, but not active yet: click "Reload agents".');
        assert.ok(toastEl.className.includes('warning'));
        answer = deleted({});
        await deleteAgentRow(7, 'uiodata');
        assert.strictEqual(toastEl.textContent, 'Deleted. Click "Reload agents" to activate.');

        // 24e. Skills, the orchestrator instructions and the import follow the
        //      same outcome through the same helper (changeToast / reloadState).
        const realLoadSkills = loadSkills, realLoadOrch = loadOrchestrator;
        loadSkills = async () => {};
        loadOrchestrator = async () => {};
        document.body.insertAdjacentHTML('beforeend', `
          <div id="skill-modal"></div><input id="skill-id" value="3">
          <input id="skill-name" value="triage"><input id="skill-description" value="d">
          <textarea id="skill-content">c</textarea>
          <textarea id="orch-instructions">route well</textarea>`);
        for (const [outcome, text, kind] of [
            [{ reloaded: true, reload_failed: false }, 'Saved and active.', 'success'],
            [{ reloaded: false, reload_failed: true },
             'Saved, but not active yet: click "Reload agents".', 'warning'],
            [{}, 'Saved. Click "Reload agents" to activate.', 'success'],
        ]) {
            answer = saved(outcome);
            await saveSkill();
            assert.strictEqual(toastEl.textContent, text, 'skill save');
            assert.ok(toastEl.className.includes(kind));
            answer = saved(outcome);
            await saveOrchestrator();
            assert.strictEqual(toastEl.textContent, text, 'orchestrator save');
            assert.ok(toastEl.className.includes(kind));
        }
        answer = deleted({ 'x-odata-reloaded': 'true', 'x-odata-reload-failed': 'false' });
        await deleteSkillRow(3, 'triage');
        assert.strictEqual(toastEl.textContent, 'Deleted and active.');
        answer = deleted({ 'x-odata-reloaded': 'false', 'x-odata-reload-failed': 'true' });
        await deleteSkillRow(3, 'triage');
        assert.strictEqual(toastEl.textContent,
            'Deleted, but not active yet: click "Reload agents".');
        const importOf = async (outcome, warnings) => {
            answer = () => ({ ok: true, status: 200, json: async () => ({
                imported: 2, imported_skills: 1, removed: 0, warnings: warnings || [],
                ...outcome }) });
            const evt = { target: { value: 'x', files: [{ text: async () => '{"agents": []}' }] } };
            await importConfig(evt);
            return toastEl.textContent;
        };
        assert.strictEqual(await importOf({ reloaded: true, reload_failed: false }),
            'Imported 2 agents, 1 skills (removed 0). Active.');
        assert.ok(toastEl.className.includes('success'));
        assert.strictEqual(await importOf({ reloaded: false, reload_failed: true }),
            'Imported 2 agents, 1 skills (removed 0). Not active yet: click "Reload agents".');
        assert.ok(toastEl.className.includes('warning'));
        assert.strictEqual(await importOf({ reloaded: false, reload_failed: false }),
            'Imported 2 agents, 1 skills (removed 0). Reload to activate.');
        assert.ok((await importOf({ reloaded: true }, ['w1'])).endsWith('Active. 1 warning(s): w1'));
        assert.ok(toastEl.className.includes('error'), 'a warning still wins');
        loadSkills = realLoadSkills;
        loadOrchestrator = realLoadOrch;
        loadAgents = realLoadAgents;
    }

    // 25. The entry as the live API stored it: load, collect, same entry. The
    //     catalogue here lists by name, the stored entry does not.
    if (STORED_ODATA) {
        document.getElementById('agent-mcp-servers').innerHTML = '';
        renderMcpServers(STORED_ODATA);
        assert.notDeepStrictEqual(STORED_ODATA[0].oauth.services,
            CATALOGUE.map(s => s.name).filter(n => STORED_ODATA[0].oauth.services.includes(n)),
            'the fixture order differs from the catalogue order');
        const again = collectMcpServers();
        assert.deepStrictEqual(Object.keys(again[0].oauth).sort(), ['allow_write', 'services']);
        console.log('ROUNDTRIP:' + JSON.stringify(again));
    }
    // 25b. The builtin:ina entry as the live API stored it: load, collect, same entry.
    if (STORED_INA) {
        document.getElementById('agent-mcp-servers').innerHTML = '';
        renderMcpServers(STORED_INA);
        const inaAgain = collectMcpServers();
        assert.ok(!('has_client_secret' in inaAgain[0].oauth));
        console.log('INAROUNDTRIP:' + JSON.stringify(inaAgain));
    }
    // 25c. The builtin:reconcile entry as the live API stored it: load, collect, same entry.
    if (STORED_RECONCILE) {
        document.getElementById('agent-mcp-servers').innerHTML = '';
        renderMcpServers(STORED_RECONCILE);
        const reconAgain = collectMcpServers();
        assert.ok(!('has_client_secret' in reconAgain[0].oauth));
        console.log('RECONROUNDTRIP:' + JSON.stringify(reconAgain));
    }
    console.log('destination server round-trip scenarios passed');
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""
                with tempfile.NamedTemporaryFile(
                    "w", suffix=".js", delete=False, dir=str(ROOT)
                ) as f:
                    f.write(dest_harness)
                    dest_harness_path = f.name
                try:
                    result = subprocess.run(
                        ["node", dest_harness_path],
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                    check(
                        "destination servers round-trip through the row per built-in",
                        result.returncode == 0
                        and "destination server round-trip scenarios passed" in result.stdout,
                        (result.stderr or result.stdout)[-1500:],
                    )
                    # The collected entry goes back to the API unchanged: the
                    # save is accepted and the stored entry is the same one.
                    collected = next((json.loads(line[len("ROUNDTRIP:"):])
                                      for line in result.stdout.splitlines()
                                      if line.startswith("ROUNDTRIP:")), None)
                    check("the form collected the stored builtin:odata entry",
                          collected == [odata_entry], str(collected))
                    # What the form collects for builtin:sharepoint is an
                    # entry the server gate accepts and stores unchanged.
                    sp_entry = next((json.loads(line[len("SHAREPOINT:"):])
                                     for line in result.stdout.splitlines()
                                     if line.startswith("SHAREPOINT:")), None)
                    check("the form collected a builtin:sharepoint entry", sp_entry is not None)
                    if sp_entry is not None:
                        sp_agent = {
                            "name": "uisharepoint", "description": "UI test agent with a workbook.",
                            "instructions": "You are a UI test agent.", "enabled": True,
                            "mcp_servers": [sp_entry],
                        }
                        r = await client.post("/admin/api/agents", json=sp_agent)
                        check("the API accepts the collected builtin:sharepoint entry",
                              r.status_code == 201, r.text[:300])
                        if r.status_code == 201:
                            sp_id = r.json()["id"]
                            try:
                                r = await client.get(f"/admin/api/agents/{sp_id}")
                                # The answer adds the API's own read-only
                                # marker; the page never sends it back.
                                got = r.json()["mcp_servers"]
                                for entry in got:
                                    entry.get("oauth", {}).pop("has_client_secret", None)
                                check("the stored builtin:sharepoint entry is the collected one",
                                      got == [sp_entry], str(got)[-700:])
                                # Why the page must not trim: the server refuses.
                                padded = {**sp_entry, "oauth": {**sp_entry["oauth"],
                                                                "library": "Documents "}}
                                r = await client.put(f"/admin/api/agents/{sp_id}",
                                                     json={**sp_agent, "mcp_servers": [padded]})
                                check("the API refuses a pin with edge whitespace with a 422",
                                      r.status_code == 422, f"{r.status_code} {r.text[:200]}")
                            finally:
                                await client.delete(f"/admin/api/agents/{sp_id}")
                    # The upload-only SharePoint entry, the one with a
                    # documents folder and a register, and the Ariba entry
                    # with event pins: the server accepts each collected entry
                    # and stores it unchanged.
                    for prefix, agent_name in (("SPUPLOAD:", "uisharepointupload"),
                                               ("SPREGISTER:", "uisharepointregister"),
                                               ("ARIBA:", "uiariba")):
                        entry = next((json.loads(line[len(prefix):])
                                      for line in result.stdout.splitlines()
                                      if line.startswith(prefix)), None)
                        check(f"the form collected the {prefix[:-1]} entry", entry is not None)
                        if entry is None:
                            continue
                        agent_body = {
                            "name": agent_name, "description": "UI test agent.",
                            "instructions": "You are a UI test agent.", "enabled": True,
                            "mcp_servers": [entry],
                        }
                        r = await client.post("/admin/api/agents", json=agent_body)
                        check(f"the API accepts the collected {prefix[:-1]} entry",
                              r.status_code == 201, r.text[:300])
                        if r.status_code != 201:
                            continue
                        new_id = r.json()["id"]
                        try:
                            r = await client.get(f"/admin/api/agents/{new_id}")
                            got = r.json()["mcp_servers"]
                            for e in got:
                                e.get("oauth", {}).pop("has_client_secret", None)
                            check(f"the stored {prefix[:-1]} entry is the collected one",
                                  got == [entry], str(got)[-700:])
                        finally:
                            await client.delete(f"/admin/api/agents/{new_id}")
                    # What the form collects for builtin:bitbucket is an
                    # entry the server gate accepts and stores unchanged.
                    bb_entry = next((json.loads(line[len("BITBUCKET:"):])
                                     for line in result.stdout.splitlines()
                                     if line.startswith("BITBUCKET:")), None)
                    check("the form collected a builtin:bitbucket entry", bb_entry is not None)
                    if bb_entry is not None:
                        bb_agent = {
                            "name": "uibitbucket", "description": "UI test agent with Bitbucket.",
                            "instructions": "You are a UI test agent.", "enabled": True,
                            # The collected entry approves: such an agent is
                            # refused chat exposure (final review M3).
                            "expose_chat": False,
                            "mcp_servers": [bb_entry],
                        }
                        r = await client.post("/admin/api/agents", json=bb_agent)
                        check("the API accepts the collected builtin:bitbucket entry",
                              r.status_code == 201, r.text[:300])
                        if r.status_code == 201:
                            bb_id = r.json()["id"]
                            try:
                                r = await client.get(f"/admin/api/agents/{bb_id}")
                                got = r.json()["mcp_servers"]
                                for entry in got:
                                    entry.get("oauth", {}).pop("has_client_secret", None)
                                check("the stored builtin:bitbucket entry is the collected one",
                                      got == [bb_entry], str(got)[-700:])
                                # Why the page must not trim: the server refuses.
                                for pin, padded_value in (("workspace", " acme-ws"),
                                                          ("branch", "release/2.x ")):
                                    padded = {**bb_entry, "oauth": {**bb_entry["oauth"],
                                                                    pin: padded_value}}
                                    r = await client.put(f"/admin/api/agents/{bb_id}",
                                                         json={**bb_agent, "mcp_servers": [padded]})
                                    check(f"the API refuses a bitbucket {pin} with edge whitespace",
                                          r.status_code == 422, f"{r.status_code} {r.text[:200]}")
                            finally:
                                await client.delete(f"/admin/api/agents/{bb_id}")
                    # An app_only entry (made in the UI5 admin): what the
                    # form sends for the untouched row is accepted, and the
                    # stored entry, secret included, is still there.
                    sp_app = next((json.loads(line[len("SPAPPONLY:"):])
                                   for line in result.stdout.splitlines()
                                   if line.startswith("SPAPPONLY:")), None)
                    check("the form collected the app_only builtin:sharepoint entry",
                          sp_app is not None)
                    if sp_app is not None:
                        app_agent = {
                            "name": "uisharepointapp", "description": "UI test agent, app-only.",
                            "instructions": "You are a UI test agent.", "enabled": True,
                        }
                        with_secret = {**sp_app, "oauth": {**sp_app["oauth"],
                                                           "client_secret": "dummy-for-test"}}
                        r = await client.post("/admin/api/agents",
                                              json={**app_agent, "mcp_servers": [with_secret]})
                        check("fixture agent with an app_only builtin:sharepoint entry created",
                              r.status_code == 201, r.text[:300])
                        if r.status_code == 201:
                            app_id = r.json()["id"]
                            try:
                                before = (await client.get(
                                    f"/admin/api/agents/{app_id}")).json()["mcp_servers"]
                                r = await client.put(f"/admin/api/agents/{app_id}",
                                                     json={**app_agent, "mcp_servers": [sp_app]})
                                check("saving the untouched app_only entry is accepted",
                                      r.status_code == 200, r.text[:300])
                                after = (await client.get(
                                    f"/admin/api/agents/{app_id}")).json()["mcp_servers"]
                                check("open and save keeps mode, credential keys, pins and views",
                                      after == before
                                      and after[0]["auth_mode"] == "app_only"
                                      and after[0]["oauth"].get("has_client_secret") is True
                                      and after[0]["oauth"] == {**sp_app["oauth"],
                                                                "has_client_secret": True},
                                      str(after)[:420])
                            finally:
                                await client.delete(f"/admin/api/agents/{app_id}")
                    # builtin:ina (kept as stored): what the form posts for the
                    # untouched row is accepted and leaves the stored entry as it was.
                    ina_collected = next((json.loads(line[len("INAROUNDTRIP:"):])
                                          for line in result.stdout.splitlines()
                                          if line.startswith("INAROUNDTRIP:")), None)
                    check("the form collected the stored builtin:ina entry",
                          ina_collected == [ina_entry], str(ina_collected))
                    if ina_collected is not None and ina_agent_id is not None:
                        before = (await client.get(f"/admin/api/agents/{ina_agent_id}")).json()
                        r = await client.put(f"/admin/api/agents/{ina_agent_id}",
                                             json={**ina_agent, "mcp_servers": ina_collected})
                        check("saving the collected builtin:ina entry is accepted",
                              r.status_code == 200, r.text[:300])
                        after = (await client.get(f"/admin/api/agents/{ina_agent_id}")).json()
                        check("load, save without changes: the same stored builtin:ina entry",
                              after["mcp_servers"] == before["mcp_servers"]
                              and after["mcp_servers"][0]["oauth"].get("queries")
                              == [ina_query_name],
                              str(after["mcp_servers"]))
                    # builtin:reconcile: what the form posts for the untouched
                    # rows is accepted and leaves the stored entries as they were.
                    recon_collected = next((json.loads(line[len("RECONROUNDTRIP:"):])
                                            for line in result.stdout.splitlines()
                                            if line.startswith("RECONROUNDTRIP:")), None)
                    check("the form collected the stored builtin:reconcile entry",
                          recon_collected is not None
                          and recon_collected[0] == reconcile_entry, str(recon_collected))
                    if recon_collected is not None and reconcile_agent_id is not None:
                        before = (await client.get(
                            f"/admin/api/agents/{reconcile_agent_id}")).json()
                        r = await client.put(f"/admin/api/agents/{reconcile_agent_id}",
                                             json={**reconcile_agent, "mcp_servers": recon_collected})
                        check("saving the collected builtin:reconcile entry is accepted",
                              r.status_code == 200, r.text[:300])
                        after = (await client.get(
                            f"/admin/api/agents/{reconcile_agent_id}")).json()
                        check("load, save without changes: the same stored builtin:reconcile entry",
                              after["mcp_servers"] == before["mcp_servers"], str(after["mcp_servers"]))
                    if collected is not None and odata_agent_id is not None:
                        r = await client.put(f"/admin/api/agents/{odata_agent_id}",
                                             json={**odata_agent, "mcp_servers": collected})
                        check("saving the collected entry is accepted",
                              r.status_code == 200, r.text[:300])
                        r = await client.get(f"/admin/api/agents/{odata_agent_id}")
                        check("load, save without changes: the same stored entry",
                              r.json()["mcp_servers"] == stored_odata, str(r.json()["mcp_servers"]))
                        # What the form can never send is what the API refuses.
                        for label, block in (
                            ("the string 'true'", {"services": odata_names, "allow_write": "true"}),
                            ("an empty service list", {"services": []}),
                            ("a destination name",
                             {"services": odata_names, "destination": "S4_ODATA_TECH"}),
                            ("a service the catalogue does not have",
                             {"services": ["gone-service"]}),
                        ):
                            r = await client.put(
                                f"/admin/api/agents/{odata_agent_id}",
                                json={**odata_agent,
                                      "mcp_servers": [{**odata_entry, "oauth": block}]})
                            check(f"the API refuses {label} with a 422", r.status_code == 422,
                                  f"{r.status_code} {r.text[:200]}")
                finally:
                    os.unlink(dest_harness_path)
        finally:
            # Whatever failed above, the fixtures do not outlive this section.
            if odata_agent_id is not None:
                await client.delete(f"/admin/api/agents/{odata_agent_id}")
            if ina_agent_id is not None:
                await client.delete(f"/admin/api/agents/{ina_agent_id}")
            if reconcile_agent_id is not None:
                await client.delete(f"/admin/api/agents/{reconcile_agent_id}")
            from agents.db import SessionLocal, delete_ina_query, get_ina_query
            async with SessionLocal() as s_ina:
                ina_row = await get_ina_query(s_ina, ina_query_name)
                if ina_row is not None:
                    await delete_ina_query(s_ina, ina_row)
            for svc_name in odata_names:
                r = await client.delete(f"/admin/api/odata/services/{svc_name}")
                check(f"fixture OData service {svc_name} removed", r.status_code == 204,
                      f"{r.status_code} {r.text[:200]}")

        # ------------------------------------------------------------------
        # saveAgent() must actually SEND all six exposure fields, not just
        # have form elements for them. AgentPayload defaults + whole-object
        # PUT semantics mean a field saveAgent() forgets to include gets
        # silently reset on every save (expose_api -> False, expose_chat ->
        # True, etc.) -- deleting one key here is exactly the regression
        # this check exists to catch, and the earlier ID-presence checks
        # above would not catch it.
        print("\n== saveAgent() sends all six exposure fields ==")
        m = re.search(r"async function saveAgent\(\)\s*\{(.*?)\n\}", js, re.DOTALL)
        check("saveAgent() function found in JS", m is not None)
        save_agent_body = m.group(1) if m else ""
        for field in (
            "expose_chat",
            "expose_api",
            "api_slug",
            "run_as_principal",
            "run_prompt",
            "run_timeout_seconds",
        ):
            check(
                f"saveAgent() sends {field}",
                re.search(rf"\b{field}\s*:", save_agent_body) is not None,
                f"{field}: not found as an object key in saveAgent()",
            )

        # The HTML admin is the only writer that carries peers/model_name, so
        # it is also the only way to CLEAR either one. The backend now treats
        # an absent key as "keep the stored value" (so the UI5 admin, which
        # sends neither, stops wiping them) -- which makes it load-bearing
        # that saveAgent() keeps sending both explicitly, including when they
        # are empty. Drop either key here and clearing silently stops working.
        # The invoke settings likewise: an absent key keeps what is stored,
        # so only an explicit false / null from this form switches off or clears.
        print("\n== saveAgent() sends the invoke settings ==")
        for field in ("expose_invoke", "result_schema", "invoke_limits"):
            check(
                f"saveAgent() sends {field}",
                re.search(rf"\b{field}\s*:", save_agent_body) is not None,
                f"{field}: not found as an object key in saveAgent()",
            )
        for fid in ("agent-expose-invoke", "agent-result-schema", "agent-invoke-media-types",
                    "agent-invoke-max-mb", "agent-invoke-max-files", "agent-invoke-max-pages"):
            check(f"invoke form field #{fid}", any(
                e[1].get("id") == fid for e in coll.elements
                if e[0] in ("input", "textarea")))
        check("saveAgent() sends expose_joule",
              re.search(r"\bexpose_joule\s*:", save_agent_body) is not None)
        check("joule form field #agent-expose-joule", any(
            e[1].get("id") == "agent-expose-joule" for e in coll.elements if e[0] == "input"))
        check("editAgent() fills the invoke fields", "setInvokeForm(a)" in js)

        print("\n== agent tier (Basic / Advanced) ==")
        check("saveAgent() sends tier",
              re.search(r"\btier\s*:", save_agent_body) is not None,
              "tier: not found as an object key in saveAgent()")
        check("tier form field select#agent-tier", find(coll, "select", id="agent-tier") is not None)
        check("tier select offers basic and advanced",
              find(coll, "option", value="basic") is not None
              and find(coll, "option", value="advanced") is not None)
        tier_hint = find(coll, "p", id="agent-tier-hint")
        check("tier hint names the developer role",
              tier_hint is not None and "developer role" in tier_hint[2],
              repr(tier_hint))
        check("openAgentModal() resets the invoke fields", "setInvokeForm(null)" in js)

        print("\n== agent offered as connector (2.66.0: no share-tools switch) ==")
        check("saveAgent() no longer sends share_tools",
              re.search(r"\bshare_tools\s*:", save_agent_body) is None,
              "share_tools: still an object key in saveAgent()")
        check("no share-tools checkbox any more",
              find(coll, "input", id="agent-share-tools") is None)
        connectors_note = find(coll, "p", id="agent-connectors-note")
        check("the fixed note points to Connectors in the UI5 admin",
              connectors_note is not None
              and connectors_note[2].strip() == "Chat users get tools through Connectors (UI5 admin).",
              repr(connectors_note))
        check("the offered-as line p#agent-offered-as",
              find(coll, "p", id="agent-offered-as") is not None)

        print("\n== agent channel_safe (Safe for channels) ==")
        check("saveAgent() sends channel_safe",
              re.search(r"\bchannel_safe\s*:", save_agent_body) is not None,
              "channel_safe: not found as an object key in saveAgent()")
        check("channel_safe checkbox input#agent-channel-safe",
              find(coll, "input", id="agent-channel-safe") is not None)
        check("channel_safe label reads Safe for channels",
              "> Safe for channels</label>" in html)
        channel_hint = find(coll, "p", id="agent-channel-safe-hint")
        check("channel_safe hint says it answers without asking first",
              channel_hint is not None and channel_hint[2] == (
                  "Answers in team channels without asking the person who mentioned it "
                  "first. Turn on only for agents whose answers every channel member may see. "
                  "It also applies to agents this agent delegates to."),
              repr(channel_hint))

        print("\n== agent chat_memory (Memory in the web chat) ==")
        check("saveAgent() sends chat_memory",
              re.search(r"\bchat_memory\s*:", save_agent_body) is not None,
              "chat_memory: not found as an object key in saveAgent()")
        mem_box = find(coll, "input", id="agent-chat-memory")
        check("chat_memory checkbox input#agent-chat-memory, on by default",
              mem_box is not None and "checked" in html.split('id="agent-chat-memory"')[1].split(">")[0])
        check("chat_memory label reads Memory in the web chat",
              "> Memory in the web chat</label>" in html)
        mem_hint = find(coll, "p", id="agent-chat-memory-hint")
        check("chat_memory hint explains per-user notes",
              mem_hint is not None and mem_hint[2] == (
                  "Lets this agent remember notes per user between web chat conversations. "
                  "Each user sees and deletes their own notes."),
              repr(mem_hint))

        print("\n== saveAgent() sends peers and model_name (clearing depends on it) ==")
        for field in ("peers", "model_name"):
            check(
                f"saveAgent() sends {field}",
                re.search(rf"\b{field}\s*:", save_agent_body) is not None,
                f"{field}: not found as an object key in saveAgent()",
            )

        # --- deep agents ---
        # Same contract for `deep`: the backend keeps the stored config when
        # the key is absent, so the HTML admin must always send the object,
        # or unticking "enable" could never reach the server.
        print("\n== deep agent section: controls and save contract ==")
        for fid in ("agent-deep-enabled", "agent-deep-planning", "agent-deep-scratchpad",
                    "agent-deep-subagents", "agent-deep-max-subagents",
                    "agent-deep-max-depth", "agent-deep-instructions"):
            found = any(
                e[1].get("id") == fid for e in coll.elements
                if e[0] in ("input", "textarea", "select")
            )
            check(f"deep form field #{fid}", found)
        check("deep section is collapsible (<details>)",
              any(e[0] == "details" and e[1].get("id") == "agent-deep-section"
                  for e in coll.elements))
        for fid, lo, hi in (("agent-deep-max-subagents", "1", "20"),
                            ("agent-deep-max-depth", "1", "3")):
            el = next((e for e in coll.elements
                       if e[0] == "input" and e[1].get("id") == fid), None)
            check(f"#{fid} is a bounded number input",
                  el is not None and el[1].get("type") == "number"
                  and el[1].get("min") == lo and el[1].get("max") == hi,
                  str(el))
        check("saveAgent() sends deep",
              re.search(r"\bdeep\s*:", save_agent_body) is not None)
        check("deep is collected from the form", "function collectDeep(" in js)
        check("editAgent() fills the deep section", "setDeepForm(a.deep" in js)
        check("openAgentModal() resets the deep section", "setDeepForm(null)" in js)
        collect_deep_body = js[js.index("function collectDeep("):]
        for key in ("enabled", "planning", "scratchpad", "subagents",
                    "max_subagents", "subagent_max_depth", "subagent_instructions"):
            check(f"collectDeep() sends {key}",
                  re.search(rf"\b{key}\s*:", collect_deep_body) is not None)

        # FastAPI returns `detail` as a plain string for the HTTPExceptions we
        # raise, but as a list of {loc, msg} objects for any pydantic body
        # validation error. Concatenating that into a toast yields
        # "Save failed: [object Object]", which tells the admin nothing.
        print("\n== error toasts render a pydantic detail array readably ==")
        check("errText helper exists", "function errText(" in js)
        check("errText handles an array detail", "Array.isArray(d)" in js)
        check("errText uses loc and msg", ".loc" in js and "e.msg" in js)
        for handler, label in (
            (r"async function saveAgent\(\)\s*\{(.*?)\n\}", "saveAgent"),
            (r"async function importConfig\(evt\)\s*\{(.*?)\n\}", "importConfig"),
        ):
            hm = re.search(handler, js, re.DOTALL)
            check(f"{label}() found in JS", hm is not None)
            body = hm.group(1) if hm else ""
            check(
                f"{label}() renders errors via errText",
                "errText(" in body,
                body[-300:],
            )
            check(
                f"{label}() no longer concatenates err.detail raw",
                "err.detail" not in body,
                body[-300:],
            )

        # ------------------------------------------------------------------
        # --- where used ---
        # Cross-links between the two editors: the agent modal says which
        # workflows and peers refer to the agent, and every workflow step row
        # links to its agent. Both editors are modals over the same page, so
        # the links are deep links opened in a new tab rather than in-place
        # switches that would drop the edits in the editor being left.
        print("\n== where used ==")
        check("where-used container in the agent modal", 'id="agent-where-used"' in html)
        check("where-used api used", "/where-used" in js)
        edit_agent = re.search(r"async function editAgent\(id\)\s*\{(.*?)\n\}", js, re.DOTALL)
        check("editAgent() found in JS", edit_agent is not None)
        check(
            "editAgent() loads where-used",
            "loadAgentWhereUsed(a.id)" in (edit_agent.group(1) if edit_agent else ""),
        )
        open_agent = re.search(r"async function openAgentModal\(\)\s*\{(.*?)\n\}", js, re.DOTALL)
        check(
            "openAgentModal() clears where-used",
            "renderAgentWhereUsed(null)" in (open_agent.group(1) if open_agent else ""),
        )
        step_row = re.search(r"function addWorkflowStepRow\(step\)\s*\{(.*?)\n\}", js, re.DOTALL)
        check("addWorkflowStepRow() found in JS", step_row is not None)
        check(
            "step rows get an open-agent link",
            "attachStepAgentLink(row)" in (step_row.group(1) if step_row else ""),
        )
        check("deep links are handled on load", "function openFromHash" in js
              and re.search(r"^openFromHash\(\);\s*$", js, re.MULTILINE) is not None)
        check("editor links open in a new tab", 'target="_blank"' in js
              and "link.target = '_blank'" in js)

        if shutil.which("node") is not None:
            # renderAgentWhereUsed() under a DOM stub: names are operator
            # text and must land escaped; ids must become numeric deep links.
            wu_harness = r"""
'use strict';
const assert = require('node:assert');
const el = { innerHTML: '' };
global.document = {
    getElementById(id) {
        if (id === 'agent-where-used') return el;
        throw new Error('unstubbed getElementById: ' + id);
    },
};
""" + js_no_autoinvoke + r"""
renderAgentWhereUsed({
    agent: { id: 1, name: 'x' },
    peers: [{ id: 5, name: 'peer <b>', enabled: false }],
    workflows: [{ id: 7, name: 'wf & co', api_slug: null, enabled: true,
                  steps: [{ position: 1, branch_key: null }, { position: 2, branch_key: 'abap' }] }],
});
assert.ok(el.innerHTML.includes('href="#workflow=7"'), 'workflow deep link');
assert.ok(el.innerHTML.includes('href="#agent=5"'), 'peer deep link');
assert.ok(el.innerHTML.includes('wf &amp; co'), 'workflow name escaped');
assert.ok(el.innerHTML.includes('peer &lt;b&gt;'), 'peer name escaped');
assert.ok(!el.innerHTML.includes('peer <b>'), 'peer name not injected raw');
assert.ok(el.innerHTML.includes('main #1, abap #2'), 'positions listed per branch');
assert.ok(el.innerHTML.includes('disabled'), 'a disabled referrer is flagged');
renderAgentWhereUsed({ agent: { id: 1, name: 'x' }, peers: [], workflows: [] });
assert.ok(el.innerHTML.includes('no workflow or peer agent'), 'empty state');
renderAgentWhereUsed(null);
assert.strictEqual(el.innerHTML, '', 'cleared for a new agent');
console.log('renderAgentWhereUsed scenarios passed');
"""
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                f.write(wu_harness)
                wu_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", wu_harness_path], capture_output=True, text=True, timeout=10,
                )
                check(
                    "renderAgentWhereUsed() links, escapes and flags referrers",
                    result.returncode == 0,
                    (result.stdout + result.stderr).strip()[:500],
                )
            finally:
                os.unlink(wu_harness_path)

        # ------------------------------------------------------------------
        # --- detail runs ---
        # The editors double as detail pages: Run now / Refresh in the modal
        # header (only for a saved row) and a "Last runs" table at the bottom
        # whose rows deep-link to the run detail views in a new tab.
        print("\n== detail runs (editor header buttons + last runs) ==")
        for el_id, tag in (
            ("agent-run-now", "button"), ("agent-refresh", "button"),
            ("agent-last-runs", "div"),
            ("workflow-run-now", "button"), ("workflow-refresh", "button"),
            ("workflow-last-runs", "div"),
        ):
            found = find(coll, tag, id=el_id)
            check(f"{tag}#{el_id} present", found is not None)
            check(f"#{el_id} starts hidden (new-row default)",
                  found is not None and "hidden" in found[1])
        for el_id, handler in (
            ("agent-run-now", "runAgentFromDetail()"),
            ("agent-refresh", "refreshAgentDetail()"),
            ("workflow-run-now", "runWorkflowFromDetail()"),
            ("workflow-refresh", "refreshWorkflowDetail()"),
        ):
            found = find(coll, "button", id=el_id)
            check(f"#{el_id} onclick={handler}",
                  found is not None and found[1].get("onclick") == handler)
        check("JS has the detail-runs header", "// --- detail runs ---" in js)
        edit_agent = re.search(r"async function editAgent\(id\)\s*\{(.*?)\n\}", js, re.DOTALL)
        check("editAgent() shows the detail-runs controls",
              "setDetailRunsMode('agent', a.id)" in (edit_agent.group(1) if edit_agent else ""))
        open_agent = re.search(r"async function openAgentModal\(\)\s*\{(.*?)\n\}", js, re.DOTALL)
        check("openAgentModal() hides them for a new agent",
              "setDetailRunsMode('agent', '')" in (open_agent.group(1) if open_agent else ""))
        edit_wf = re.search(r"async function editWorkflow\(id\)\s*\{(.*?)\n\}", js, re.DOTALL)
        check("editWorkflow() shows the detail-runs controls",
              "setDetailRunsMode('workflow', w.id)" in (edit_wf.group(1) if edit_wf else ""))
        open_wf = re.search(r"function openWorkflowModal\(\)\s*\{(.*?)\n\}", js, re.DOTALL)
        check("openWorkflowModal() hides them for a new workflow",
              "setDetailRunsMode('workflow', '')" in (open_wf.group(1) if open_wf else ""))
        check("openFromHash() handles run deep links",
              "/^#(run|workflow-run)=" in js and "openRunFromHash(" in js)
        check("editor Run now reuses the list's agent run helper",
              "startAgentRun(" in js and js.count("startAgentRun(") >= 3)
        check("editor Run now reuses the list's workflow run helper",
              "startWorkflowRun(" in js and js.count("startWorkflowRun(") >= 3)
        check("last-runs refresh after a run: 1 s and 5 s",
              "DETAIL_RUN_REFRESH_DELAYS = [1000, 5000]" in js)
        check("Refresh confirms before discarding unsaved edits",
              "detailFormDirty(kind)" in js
              and "confirm(`This ${cfg.noun} has unsaved changes" in js)
        # The discovery/replay section above must have seen the new api()
        # calls (and replayed them against the live app).
        for want in (
            ("GET", "/admin/api/runs?agent_id=1&limit=10"),
            ("GET", "/admin/api/workflow-runs?workflow_id=1&limit=10"),
            ("GET", "/admin/api/agents/1"),
            ("GET", "/admin/api/workflows/1"),
        ):
            check(f"api() call discovered: {want[0]} {want[1]}", want in discovered)

        # --- run detail auto-refresh ---
        print("\n== run detail auto-refresh (toolbar + poller) ==")
        for prefix in ("run-detail", "workflow-run-detail"):
            check(f"button#{prefix}-refresh present",
                  find(coll, "button", id=f"{prefix}-refresh") is not None)
            cb = find(coll, "input", id=f"{prefix}-autorefresh")
            check(f"input#{prefix}-autorefresh is a checkbox, checked by default",
                  cb is not None and cb[1].get("type") == "checkbox" and "checked" in cb[1])
            check(f"span#{prefix}-autorefresh-status present",
                  find(coll, "span", id=f"{prefix}-autorefresh-status") is not None)
            check(f"button#{prefix}-close present",
                  find(coll, "button", id=f"{prefix}-close") is not None)
        check("pure helpers exist",
              "function isLiveRunStatus(status)" in js
              and "function nextRefreshDelay(failures)" in js)
        check("one shared stopAutoRefresh()", "function stopAutoRefresh()" in js)
        check("run rows open through the poller",
              "openRunDetail('run', row.dataset.id)" in js
              and "openRunDetail('workflow-run', row.dataset.id)" in js)
        check("workflow run rows no longer interpolate the id into onclick",
              "showWorkflowRun('${r.id}')" not in js)
        check("switchTab() pauses the job-run poller",
              "_autoRefresh.kind === 'run'" in js)

        if shutil.which("node") is not None:
            # --- detail runs --- render functions under jsdom: server text is
            # escaped, ids become deep links, the empty/error states read
            # right, and the header buttons + block exist only for a saved row.
            detail_runs_harness = r"""
'use strict';
const assert = require('node:assert');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(`<!doctype html><html><body>
  <div id="toast"></div>
  <input type="hidden" id="agent-id"><input type="hidden" id="workflow-id">
  <button id="agent-run-now" hidden></button><button id="agent-refresh" hidden></button>
  <div id="agent-last-runs" hidden></div>
  <button id="workflow-run-now" hidden></button><button id="workflow-refresh" hidden></button>
  <div id="workflow-last-runs" hidden></div>
</body></html>`);
global.window = dom.window;
global.document = dom.window.document;

""" + js_no_autoinvoke + r"""

const urls = [];
global.fetch = async (url) => {
    urls.push(String(url));
    return { ok: true, json: async () => [] };
};
const tick = () => new Promise(r => setImmediate(r));
const byId = id => document.getElementById(id);

async function main() {
    // 1. Agent last runs: escaped, linked, duration formatted, summary truncated.
    const long = 'x'.repeat(200);
    renderDetailRuns('agent', [
        { id: 'r-1', status: 'success', trigger: 'manual',
          started_at: '2026-09-29T10:00:00Z', finished_at: '2026-09-29T10:01:05Z',
          summary: 'found <b>3</b> & more', error: null },
        { id: 'r-2', status: 'failed', trigger: 'scheduler',
          started_at: '2026-09-29T09:00:00Z', finished_at: '2026-09-29T09:00:07Z',
          summary: null, error: 'boom <script>' },
        { id: 'r-3', status: 'running', trigger: 'manual',
          started_at: new Date(Date.now() - 65000).toISOString(), finished_at: null,
          summary: long, error: null },
        { id: '"><img src=x onerror=1>', status: 'success', trigger: 'manual',
          started_at: null, finished_at: null, summary: '', error: null },
    ], 5);
    let html = byId('agent-last-runs').innerHTML;
    assert.ok(html.includes('href="#run=r-1"') && html.includes('href="#run=r-2"'),
        'job run deep links');
    assert.ok(html.includes('target="_blank"') && html.includes('rel="noopener"'),
        'links open a new tab');
    // Text is compared on the cell, elements via the DOM: jsdom serializes
    // `<` inside an attribute (the title holds the full summary) unescaped,
    // which is valid HTML, so a substring check on innerHTML would misfire.
    const box = byId('agent-last-runs');
    assert.ok(html.includes('>found &lt;b&gt;3&lt;/b&gt; &amp; more<'), 'summary escaped');
    assert.strictEqual(box.querySelector('b'), null, 'summary not injected raw');
    assert.ok(html.includes('>boom &lt;script&gt;<'), 'error text escaped');
    assert.strictEqual(box.querySelector('script'), null, 'error text not injected raw');
    assert.strictEqual(box.querySelector('img'), null, 'a hostile id cannot inject markup');
    assert.ok(html.includes('status-badge status-success')
        && html.includes('status-badge status-failed'), 'status badges reuse the Job Runs styling');
    assert.ok(html.includes('1m 05s') && html.includes('7s'), 'durations formatted');
    assert.ok(html.includes('1m 0') && html.includes('…'),
        'a live run counts up and is marked open-ended');
    const longCell = [...box.querySelectorAll('td.dr-summary')]
        .find(c => c.getAttribute('title') === long);
    assert.ok(longCell, 'full summary kept in the title');
    assert.ok(longCell.textContent.length < long.length && longCell.textContent.endsWith('…'),
        'long summary truncated in the cell');
    assert.ok(html.includes('<th>Status</th><th>Trigger</th><th>Started</th><th>Duration</th><th>Summary</th>'),
        'agent columns');
    assert.ok(html.includes('detail-runs-refresh'), 'block has its own Refresh link');

    // 2. Empty and error states.
    renderDetailRuns('agent', [], 5);
    assert.ok(byId('agent-last-runs').innerHTML.includes('No runs yet'), 'empty state');
    renderDetailRuns('agent', null, 5);
    assert.ok(byId('agent-last-runs').innerHTML.includes('Could not load the runs'), 'error state');

    // 3. Workflow last runs: item counts and the workflow-run deep link.
    renderDetailRuns('workflow', [
        { id: 'w-1', status: 'running', trigger: 'scheduler', items_total: 3, items_succeeded: 1,
          items_failed: 1, items_skipped: 0, started_at: '2026-09-29T10:00:00Z', finished_at: null,
          summary: null, error: 'x <i>' },
    ], 9);
    html = byId('workflow-last-runs').innerHTML;
    assert.ok(html.includes('href="#workflow-run=w-1"'), 'workflow run deep link');
    assert.ok(html.includes('3 · 1 ok · 1 failed · 0 skipped'), 'item counts');
    assert.ok(html.includes('>x &lt;i&gt;<'), 'workflow error escaped');
    assert.strictEqual(byId('workflow-last-runs').querySelector('i'), null,
        'workflow error not injected raw');
    assert.ok(html.includes('<th>Status</th><th>Trigger</th><th>Items</th><th>Started</th><th>Finished</th><th>Summary</th>'),
        'workflow columns');

    // 4. Hidden for a new row, shown (and loaded) for a saved one.
    setDetailRunsMode('agent', '');
    assert.ok(byId('agent-run-now').hidden && byId('agent-refresh').hidden,
        'buttons hidden for a new agent');
    assert.ok(byId('agent-last-runs').hidden && byId('agent-last-runs').innerHTML === '',
        'block hidden and empty');
    assert.strictEqual(urls.length, 0, 'nothing fetched for a new agent');

    byId('agent-id').value = '5';
    setDetailRunsMode('agent', 5);
    await tick();
    assert.ok(!byId('agent-run-now').hidden && !byId('agent-refresh').hidden,
        'buttons shown for a saved agent');
    assert.ok(!byId('agent-last-runs').hidden, 'block shown for a saved agent');
    assert.deepStrictEqual(urls, ['/admin/api/runs?agent_id=5&limit=10'],
        'agent runs fetched with id and limit');
    assert.ok(byId('agent-last-runs').innerHTML.includes('No runs yet'),
        'rendered once the answer is in');

    byId('workflow-id').value = '9';
    setDetailRunsMode('workflow', 9);
    await tick();
    assert.ok(!byId('workflow-run-now').hidden && !byId('workflow-refresh').hidden,
        'workflow buttons shown');
    assert.strictEqual(urls[1], '/admin/api/workflow-runs?workflow_id=9&limit=10',
        'workflow runs fetched');
    setDetailRunsMode('workflow', '');
    assert.ok(byId('workflow-run-now').hidden && byId('workflow-last-runs').hidden,
        'workflow controls hidden again');

    // 5. A late answer for a row no longer in the form is dropped.
    byId('agent-last-runs').innerHTML = 'KEEP';
    await loadDetailRuns('agent', 4);
    assert.strictEqual(byId('agent-last-runs').innerHTML, 'KEEP', 'stale answer ignored');

    console.log('detail runs scenarios passed');
}

main().catch(err => { console.error(err); process.exitCode = 1; });
"""
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, dir=ROOT) as f:
                f.write(detail_runs_harness)
                detail_runs_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", detail_runs_harness_path], capture_output=True, text=True, timeout=30,
                )
                check(
                    "renderDetailRuns()/setDetailRunsMode() escape, link and hide for a new row",
                    result.returncode == 0,
                    (result.stdout + result.stderr).strip()[:800],
                )
            finally:
                os.unlink(detail_runs_harness_path)

            # --- run token usage --- the Job Runs table's Tokens column and the
            # run detail's token line: the total with grouping and the in/out
            # split as a title for a run with usage, empty for null and for a
            # usage that is not the promised object of finite counts.
            run_tokens_harness = r"""
'use strict';
const assert = require('node:assert');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(`<!doctype html><html><body>
  <div id="toast"></div>
  <div id="runs-list"></div>
  <div id="run-detail"></div>
  <table><tbody id="workflow-runs-tbody"></tbody></table>
  <div id="workflow-run-detail"></div>
</body></html>`);
global.window = dom.window;
global.document = dom.window.document;

""" + js_no_autoinvoke + r"""

const USAGE = { input_tokens: 10000, output_tokens: 2345, cache_read_tokens: 1200,
                total_tokens: 12345, requests: 7 };
const runs = [
    { id: 'r-1', agent_name: 'a', status: 'success', trigger: 'manual',
      started_at: null, summary: 'ok', error: null, usage: USAGE },
    { id: 'r-2', agent_name: 'a', status: 'running', trigger: 'manual',
      started_at: null, summary: null, error: null, usage: null },
    { id: 'r-3', agent_name: 'a', status: 'success', trigger: 'manual',
      started_at: null, summary: null, error: null,
      usage: { ...USAGE, total_tokens: '<b>1</b>' } },
    { id: 'r-4', agent_name: 'a', status: 'success', trigger: 'manual',
      started_at: null, summary: null, error: null, usage: '12345' },
];
let answer = runs;
global.fetch = async () => ({ ok: true, json: async () => answer });
const byId = id => document.getElementById(id);

async function main() {
    await loadRuns();
    const heads = [...byId('runs-list').querySelectorAll('th')].map(th => th.textContent);
    assert.deepStrictEqual(heads, ['Agent', 'Status', 'Started', 'Trigger', 'Tokens', 'Summary']);
    const cells = [...byId('runs-list').querySelectorAll('td.run-tokens')];
    assert.strictEqual(cells.length, 4);
    assert.strictEqual(cells[0].textContent, (12345).toLocaleString(), 'grouped total');
    assert.strictEqual(cells[0].title,
        `in ${(10000).toLocaleString()} · out ${(2345).toLocaleString()}`, 'in/out as the title');
    for (const i of [1, 2, 3]) {
        assert.strictEqual(cells[i].textContent, '', `run ${i + 1}: no usage, empty cell`);
        assert.strictEqual(cells[i].title, '', `run ${i + 1}: no title`);
    }
    assert.ok(!byId('runs-list').querySelector('b'), 'a non-number count is never rendered');

    answer = { ...runs[0], report: null };
    await showRun('r-1');
    const line = byId('run-detail').querySelector('.run-tokens');
    assert.ok(line, 'the detail shows a token line');
    assert.strictEqual(line.textContent, `Tokens: ${(12345).toLocaleString()} total (`
        + `${(10000).toLocaleString()} in, ${(2345).toLocaleString()} out, `
        + `${(1200).toLocaleString()} cached) · 7 model requests`);

    answer = { ...runs[0], report: null, usage: { ...USAGE, cache_read_tokens: 0, requests: 1 } };
    await showRun('r-1');
    assert.strictEqual(byId('run-detail').querySelector('.run-tokens').textContent,
        `Tokens: ${(12345).toLocaleString()} total (${(10000).toLocaleString()} in, `
        + `${(2345).toLocaleString()} out) · 1 model request`, 'no cached part when nothing was cached');

    answer = { ...runs[1], report: null };
    await showRun('r-2');
    assert.ok(!byId('run-detail').querySelector('.run-tokens'), 'no token line without usage');

    // Workflow runs: the same column in the list, the header line and a
    // value per step (empty for a step with usage null).
    answer = [
        { id: 'w-1', workflow_name: 'wf', status: 'success', trigger: 'manual', started_at: null,
          items_total: 1, items_succeeded: 1, items_failed: 0, items_skipped: 0, usage: USAGE },
        { id: 'w-2', workflow_name: 'wf', status: 'running', trigger: 'manual', started_at: null,
          items_total: 0, items_succeeded: 0, items_failed: 0, items_skipped: 0, usage: null },
        { id: 'w-3', workflow_name: 'wf', status: 'success', trigger: 'manual', started_at: null,
          items_total: 0, items_succeeded: 0, items_failed: 0, items_skipped: 0,
          usage: { ...USAGE, requests: Infinity } },
    ];
    await loadWorkflowRuns();
    const wfCells = [...byId('workflow-runs-tbody').querySelectorAll('td.run-tokens')];
    assert.strictEqual(wfCells.length, 3);
    assert.strictEqual(wfCells[0].textContent, (12345).toLocaleString(), 'workflow run total');
    assert.strictEqual(wfCells[0].title,
        `in ${(10000).toLocaleString()} · out ${(2345).toLocaleString()}`);
    assert.strictEqual(wfCells[1].textContent, '', 'no usage: empty');
    assert.strictEqual(wfCells[2].textContent, '', 'a non-finite count: empty');

    const STEP_USAGE = { input_tokens: 3000, output_tokens: 500, cache_read_tokens: 0,
                         total_tokens: 3500, requests: 2 };
    answer = {
        run: { id: 'w-1', workflow_name: 'wf', status: 'success', trigger: 'manual',
               started_at: null, finished_at: null, summary: null, error: null, usage: STEP_USAGE },
        items: [],
        steps: [
            { id: 's-1', item_run_id: null, branch_key: null, position: 1, agent_name: 'reader',
              status: 'success', output: 'x', error: null, usage: STEP_USAGE },
            { id: 's-2', item_run_id: null, branch_key: null, position: 2, agent_name: 'transform#2',
              status: 'success', output: 'y', error: null, usage: null },
        ],
    };
    await showWorkflowRun('w-1');
    const wfLine = byId('workflow-run-detail').querySelector('p.run-tokens');
    assert.ok(wfLine, 'the workflow run detail shows a token line');
    assert.strictEqual(wfLine.textContent, `Tokens: ${(3500).toLocaleString()} total (`
        + `${(3000).toLocaleString()} in, 500 out) · 2 model requests`);
    const stepCells = [...byId('workflow-run-detail').querySelectorAll('td.step-tokens')];
    assert.strictEqual(stepCells.length, 2);
    assert.strictEqual(stepCells[0].textContent, (3500).toLocaleString(), 'agent step total');
    assert.strictEqual(stepCells[0].title, `in ${(3000).toLocaleString()} · out 500`);
    assert.strictEqual(stepCells[1].textContent, '', 'deterministic step: empty');

    answer = { ...answer, run: { ...answer.run, usage: null } };
    await showWorkflowRun('w-1');
    assert.ok(!byId('workflow-run-detail').querySelector('p.run-tokens'), 'no line without usage');

    // Estimated cost under the tokens.
    const C = (amount, complete = true) => ({ amount, currency: 'EUR', complete });
    answer = [
        { ...runs[0], id: 'c-1', cost: C(0.0421) },
        { ...runs[0], id: 'c-2', cost: C(0.003) },
        { ...runs[0], id: 'c-3', cost: C(0.0421, false) },
        { ...runs[0], id: 'c-4', cost: null },
        { ...runs[0], id: 'c-5', cost: { amount: '<b>1</b>', currency: 'EUR', complete: true } },
        { ...runs[0], id: 'c-6', cost: C(0.045) },
        { ...runs[0], id: 'c-7', cost: C(1.005) },
        { ...runs[0], id: 'c-8', cost: C(0.005) },
        { ...runs[0], id: 'c-9', cost: C(0, false) },
        { ...runs[0], id: 'c-10', cost: C(0.003, false) },
    ];
    await loadRuns();
    const cc = [...byId('runs-list').querySelectorAll('td.run-tokens')]
        .map(td => td.querySelector('.run-cost'));
    assert.strictEqual(cc[0].textContent, '≈ € 0.04');
    assert.strictEqual(cc[1].textContent, '< € 0.01');
    assert.strictEqual(cc[2].textContent, '≈ € 0.04 (partly priced)');
    assert.strictEqual(cc[3], null, 'null cost shows nothing');
    assert.strictEqual(cc[4], null, 'malformed cost shows nothing');
    assert.strictEqual(cc[5].textContent, '≈ € 0.05', 'half up, as the other UIs (toFixed alone: 0.04)');
    assert.strictEqual(cc[6].textContent, '≈ € 1.01', 'half up despite 1.005 * 100 < 100.5 in binary');
    assert.strictEqual(cc[7].textContent, '≈ € 0.01', '0.005 is a cent');
    assert.strictEqual(cc[8].textContent, 'no price for this model', 'nothing priced: no amount, never a bare zero');
    assert.strictEqual(cc[9].textContent, '< € 0.01 (partly priced)');
    assert.ok(!byId('runs-list').querySelector('b'));
    answer = { ...runs[0], report: null, cost: C(0.0421) };
    await showRun('r-1');
    assert.strictEqual(byId('run-detail').querySelector('p.run-cost').textContent,
        'Estimated cost: ≈ € 0.04');
    answer = { ...runs[0], report: null, cost: C(0, false) };
    await showRun('r-1');
    assert.strictEqual(byId('run-detail').querySelector('p.run-cost').textContent,
        'Estimated cost: no price for this model');
    answer = { ...runs[0], report: null, cost: null };
    await showRun('r-1');
    assert.ok(!byId('run-detail').querySelector('.run-cost'));
    answer = [{ id: 'w-9', workflow_name: 'wf', status: 'success', trigger: 'manual', started_at: null,
          items_total: 0, items_succeeded: 0, items_failed: 0, items_skipped: 0, usage: USAGE, cost: C(1.5) }];
    await loadWorkflowRuns();
    assert.strictEqual(byId('workflow-runs-tbody').querySelector('.run-cost').textContent, '≈ € 1.50');

    console.log('run token usage scenario passed');
}

main().catch(err => { console.error(err); process.exitCode = 1; });
"""
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, dir=ROOT) as f:
                f.write(run_tokens_harness)
                run_tokens_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", run_tokens_harness_path], capture_output=True, text=True, timeout=30,
                )
                check(
                    "loadRuns()/showRun() and the workflow runs show tokens, empty without usage",
                    result.returncode == 0,
                    (result.stdout + result.stderr).strip()[:800],
                )
            finally:
                os.unlink(run_tokens_harness_path)

            # --- approval steps --- the step kind `approval` in the workflow
            # editor (title and expiry hours sent as exactly the config, two
            # refusals before the save) and the run detail's approvals: a
            # waiting one with its text as plain text, a note, Approve and
            # Reject calling the decision route, a 409 as a toast and a reload.
            check(
                "status badges have a colour for waiting and rejected",
                ".status-badge.status-waiting" in html and ".status-badge.status-rejected" in html,
            )
            approval_harness = r"""
'use strict';
const assert = require('node:assert');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(`<!doctype html><html><body>
  <div id="toast"></div>
  <div id="workflow-modal"></div>
  <span id="workflow-modal-title"></span>
  <input id="workflow-id"><input id="workflow-name">
  <input id="workflow-description"><input id="workflow-api-slug">
  <input id="workflow-run-as"><input id="workflow-timeout">
  <input id="workflow-max-parallel">
  <select id="workflow-on-unknown-branch">
    <option value="fail">fail</option><option value="skip">skip</option>
  </select>
  <input type="checkbox" id="workflow-skip-seen">
  <input type="checkbox" id="workflow-enabled">
  <div id="workflow-branches"></div>
  <div id="workflow-steps"></div>
  <div id="text-editor-modal" class="modal-backdrop">
    <h3 id="text-editor-title"></h3>
    <textarea id="text-editor-textarea"></textarea>
    <span id="text-editor-counter"></span>
  </div>
  <div id="workflow-run-detail"></div>
</body></html>`);
global.window = dom.window;
global.document = dom.window.document;

""" + js_no_autoinvoke + r"""

const DEF = {
    id: 3, name: 'approvals', description: '', api_slug: '', run_as_principal: '',
    run_timeout_seconds: 1200, skip_seen_items: false, max_parallel_items: 1,
    on_unknown_branch: 'fail', enabled: true, branches: [],
    steps: [
        {branch_key: null, position: 1, kind: 'agent', agent_name: 'reader',
         instructions: 'x', fan_out: true, step_timeout_seconds: 300, config: {}},
        {branch_key: null, position: 2, kind: 'approval', agent_name: '',
         instructions: '', fan_out: false, step_timeout_seconds: 600,
         config: {title: 'Check <b>it</b>', expires_after_hours: 24}},
    ],
};
const TEXT = '<img src=x onerror="globalThis.pwned=1">\n## From brancher\nline & more';
const RUN = id => ({
    run: {id, workflow_name: 'wf', status: 'waiting', trigger: 'manual', started_at: null,
          finished_at: null, summary: null, error: null, usage: null},
    items: [{id: 'i-1', title: 'Invoice 4711', item_key: 'k', status: 'waiting', branches: [], error: null}],
    steps: [],
    approvals: [
        {id: 'a-1', workflow_run_id: id, workflow_id: 3, item_run_id: 'i-1', step_run_id: 's-1',
         branch_key: null, position: 2, title: 'Check <b>it</b>', status: 'waiting',
         resume_status: null, decided_by: null, decided_at: null,
         created_at: '2026-12-19T01:39:15+00:00', expires_at: '2026-12-26T01:39:15+00:00'},
        {id: 'a-2', workflow_run_id: id, workflow_id: 3, item_run_id: null, step_run_id: 's-2',
         branch_key: null, position: 2, title: 'Earlier', status: 'approved',
         resume_status: 'finished', decided_by: 'boss@example.com',
         decided_by_name: ' Boss <b>Peeters</b> ', decided_at: '2026-12-18T09:00:00+00:00',
         created_at: '2026-12-18T08:00:00+00:00', expires_at: '2026-12-25T08:00:00+00:00'},
    ],
});
let saved = null;
let calls = [];
let decisionAnswer = {status: 200, body: {}};
let runStatusAfter = 'waiting';
let resuming = false;
let allDecided = false;
global.fetch = async (url, opts = {}) => {
    const method = opts.method || 'GET';
    calls.push(method + ' ' + url);
    if (url.startsWith('/admin/api/workflows/')) {
        if (method === 'GET') return {ok: true, json: async () => DEF};
        saved = JSON.parse(opts.body);
        return {ok: true, json: async () => ({})};
    }
    if (url === '/admin/api/workflow-runs/w-1') {
        const r = RUN('w-1');
        r.run.status = runStatusAfter;
        if (resuming) r.approvals[1].resume_status = 'running';
        if (allDecided) r.approvals[0] = {...r.approvals[0], status: 'approved', resume_status: 'finished'};
        return {ok: true, status: 200, json: async () => r};
    }
    if (url === '/admin/api/workflow-approvals/a-1' && method === 'GET') {
        return {ok: true, status: 200, json: async () => ({...RUN('w-1').approvals[0], text: TEXT, note: null})};
    }
    if (url === '/admin/api/workflow-approvals/a-1/decision' && method === 'POST') {
        calls.push('BODY ' + opts.body);
        const a = decisionAnswer;
        return {ok: a.status < 300, status: a.status, statusText: 'x', json: async () => a.body};
    }
    return {ok: false, status: 404, json: async () => ({detail: 'Not found'})};
};
loadWorkflows = async () => {};
const settle = () => new Promise(r => setTimeout(r, 30));
const toastEl = document.getElementById('toast');
const rows = () => Array.from(document.querySelectorAll('#workflow-steps .wf-step-row'));

async function main() {
    allAgents = [{id: 1, name: 'reader'}];

    // 1. The editor: the kind is offered, a stored approval step loads into
    //    its two fields, and the save sends exactly its config.
    await editWorkflow(3);
    const kinds = [...rows()[0].querySelectorAll('.wf-step-kind option')].map(o => o.value);
    assert.ok(kinds.includes('approval'), 'approval is a step kind');
    const ap = rows()[1];
    assert.strictEqual(ap.querySelector('.wf-step-kind').value, 'approval');
    assert.strictEqual(ap.querySelector('.wf-step-agent').style.display, 'none', 'no agent field');
    assert.strictEqual(ap.querySelector('.wf-step-fanout-label').style.display, 'none', 'never a fan-out step');
    assert.strictEqual(ap.querySelector('.wf-ap-title').value, 'Check <b>it</b>');
    assert.ok(!ap.querySelector('b'), 'the title is a value, never markup');
    assert.strictEqual(ap.querySelector('.wf-ap-hours').value, '24');
    saved = null;
    await saveWorkflow();
    assert.deepStrictEqual(saved.steps[1], {
        branch_key: null, position: 2, kind: 'approval', agent_name: '', instructions: '',
        fan_out: false, step_timeout_seconds: 600,
        config: {title: 'Check <b>it</b>', expires_after_hours: 24},
    });

    // 2. A new step switched to approval: blank title, 168 hours by default.
    addWorkflowStepRow();
    const fresh = rows()[2];
    const sel = fresh.querySelector('.wf-step-kind');
    sel.value = 'approval';
    onWorkflowStepKindChange(sel);
    assert.strictEqual(fresh.querySelector('.wf-ap-title').value, '');
    assert.strictEqual(fresh.querySelector('.wf-ap-hours').value, '168');
    const TITLE_REFUSAL = 'Approval step: a title of 1 to 200 characters is required';
    const HOURS_REFUSAL = 'Approval step: expires after a whole number of hours from 1 to 720';
    for (const bad of ['', '   ', 'x'.repeat(201)]) {
        fresh.querySelector('.wf-ap-title').value = bad;
        saved = null;
        toastEl.textContent = '';
        await saveWorkflow();
        assert.strictEqual(saved, null, 'title refused before the save');
        assert.strictEqual(toastEl.textContent, TITLE_REFUSAL);
    }
    // The server counts code points: an astral character is one, not two.
    const astral = '\u{1F600}' + 'x'.repeat(199);
    assert.strictEqual(astral.length, 201, 'two UTF-16 units, one code point');
    assert.strictEqual(fresh.querySelector('.wf-ap-title').hasAttribute('maxlength'), false,
        'no maxlength: a browser counts it in UTF-16 units');
    fresh.querySelector('.wf-ap-title').value = astral;
    saved = null;
    toastEl.textContent = '';
    await saveWorkflow();
    assert.ok(saved, 'a title of 200 code points is sent');
    assert.strictEqual(saved.steps[2].config.title, astral);
    fresh.querySelector('.wf-ap-title').value = '\u{1F600}' + 'x'.repeat(200);
    saved = null;
    await saveWorkflow();
    assert.strictEqual(saved, null, 'a title of 201 code points is refused');
    assert.strictEqual(toastEl.textContent, TITLE_REFUSAL);
    fresh.querySelector('.wf-ap-title').value = '  Sign off  ';
    const hours = fresh.querySelector('.wf-ap-hours');
    for (const bad of ['', '0', '721', '2.5', '-3', '1e2']) {
        hours.value = bad;
        saved = null;
        toastEl.textContent = '';
        await saveWorkflow();
        assert.strictEqual(saved, null, 'hours refused before the save: ' + bad);
        assert.strictEqual(toastEl.textContent, HOURS_REFUSAL);
    }
    hours.value = '';
    Object.defineProperty(hours, 'validity', {value: {badInput: true}, configurable: true});
    saved = null;
    await saveWorkflow();
    assert.strictEqual(saved, null, 'unparsable hours are refused');
    assert.strictEqual(toastEl.textContent, HOURS_REFUSAL);
    delete hours.validity;
    hours.value = '720';
    saved = null;
    await saveWorkflow();
    assert.deepStrictEqual(saved.steps[2].config, {title: 'Sign off', expires_after_hours: 720},
        'the title is sent trimmed, the hours as a number');
    assert.strictEqual(saved.steps[2].kind, 'approval');
    assert.strictEqual(saved.steps[2].fan_out, false);

    // 3. The run detail lists the approvals; the waiting one shows its text
    //    as plain text, a note and the two buttons; a decided one who and when.
    calls = [];
    await openRunDetail('workflow-run', 'w-1');
    const el = document.getElementById('workflow-run-detail');
    const trs = [...el.querySelectorAll('table.wf-approvals tbody tr')];
    assert.strictEqual(trs.length, 2, 'one row per approval');
    assert.ok(trs[0].textContent.includes('Check <b>it</b>'), 'title as text');
    assert.ok(trs[0].textContent.includes('Invoice 4711'), 'item title');
    assert.ok(trs[0].querySelector('.status-badge.status-waiting'), 'waiting badge');
    assert.ok(trs[1].textContent.includes('main line'));
    assert.ok(trs[1].textContent.includes('boss@example.com'), 'who decided');
    // 2.63.0: the stored name next to the user id, as text.
    assert.ok(trs[1].lastElementChild.textContent.startsWith('Boss <b>Peeters</b> (boss@example.com) · '),
              'name (user id) · when');
    assert.ok(trs[1].querySelector('.status-badge.status-approved'));
    const cards = [...el.querySelectorAll('.wf-approval')];
    assert.strictEqual(cards.length, 1, 'only the waiting approval can be decided');
    const pre = cards[0].querySelector('.wf-approval-text');
    assert.strictEqual(pre.textContent, TEXT, 'the text exactly, as text');
    assert.ok(!el.querySelector('img'), 'the text is never markup');
    assert.ok(!el.querySelector('b'), 'nothing of the approval becomes markup');
    assert.strictEqual(globalThis.pwned, undefined);
    assert.ok(cards[0].querySelector('textarea.wf-approval-note'), 'a note field');
    const approveBtn = cards[0].querySelector('button.wf-approval-approve');
    const rejectBtn = cards[0].querySelector('button.wf-approval-reject');
    assert.ok(approveBtn && rejectBtn, 'Approve and Reject buttons');
    assert.strictEqual(approveBtn.textContent, 'Approve');
    assert.strictEqual(rejectBtn.textContent, 'Reject');
    assert.strictEqual(calls.filter(c => c.includes('/workflow-approvals/a-2')).length, 0,
        'a decided approval\'s text is not read');

    // A re-render (the poll of a run that is still running) keeps a typed
    // note and does not read the text again.
    cards[0].querySelector('.wf-approval-note').value = 'Checked.\nOK';
    await showWorkflowRun('w-1');
    assert.strictEqual(el.querySelector('.wf-approval-note').value, 'Checked.\nOK', 'note kept');
    assert.strictEqual(calls.filter(c => c === 'GET /admin/api/workflow-approvals/a-1').length, 1,
        'the text is read once');

    // A `waiting` run whose approved approval is still resuming is live for
    // the poller (seen in the browser: the reload after Approve read the
    // run `waiting` and the auto-refresh stopped before it ran on).
    assert.strictEqual(await showWorkflowRun('w-1'), 'waiting', 'nothing resuming: terminal');
    resuming = true;
    assert.strictEqual(await showWorkflowRun('w-1'), 'running', 'a continuation runs: keep polling');
    runStatusAfter = 'success';
    assert.strictEqual(await showWorkflowRun('w-1'), 'success', 'only a waiting run is held live');
    resuming = false;
    runStatusAfter = 'waiting';
    // Nothing waits any more but the run is not settled yet (a main-line
    // approval whose continuation ended at once, also seen in the browser).
    allDecided = true;
    assert.strictEqual(await showWorkflowRun('w-1'), 'running', 'about to settle: keep polling');
    allDecided = false;
    await showWorkflowRun('w-1');
    el.querySelector('.wf-approval-note').value = 'Checked.\nOK';

    // 4. Approve: the decision route with the note, a toast, a reload.
    calls = [];
    decisionAnswer = {status: 200, body: {...RUN('w-1').approvals[0], status: 'approved', text: TEXT}};
    runStatusAfter = 'success';
    el.querySelector('button.wf-approval-approve').click();
    await settle();
    assert.ok(calls.includes('POST /admin/api/workflow-approvals/a-1/decision'));
    assert.deepStrictEqual(JSON.parse(calls.find(c => c.startsWith('BODY ')).slice(5)),
        {decision: 'approve', note: 'Checked.\nOK'});
    assert.strictEqual(toastEl.textContent, 'Approved.');
    assert.ok(calls.includes('GET /admin/api/workflow-runs/w-1'), 'the run is reloaded');

    // 5. Reject without a note: exactly {decision}.
    runStatusAfter = 'waiting';
    await openRunDetail('workflow-run', 'w-1');
    el.querySelector('.wf-approval-note').value = '   ';
    calls = [];
    decisionAnswer = {status: 200, body: {...RUN('w-1').approvals[0], status: 'rejected', text: TEXT}};
    el.querySelector('button.wf-approval-reject').click();
    await settle();
    assert.deepStrictEqual(JSON.parse(calls.find(c => c.startsWith('BODY ')).slice(5)),
        {decision: 'reject'});
    assert.strictEqual(toastEl.textContent, 'Rejected.');
    assert.ok(calls.includes('GET /admin/api/workflow-runs/w-1'));

    // 6. A 409: the server's text as an error toast, then the run reloaded.
    await openRunDetail('workflow-run', 'w-1');
    calls = [];
    decisionAnswer = {status: 409, body: {detail: 'This approval was already decided.'}};
    el.querySelector('button.wf-approval-approve').click();
    await settle();
    assert.strictEqual(toastEl.textContent, 'This approval was already decided.');
    assert.ok(toastEl.className.includes('error'));
    assert.ok(calls.includes('GET /admin/api/workflow-runs/w-1'), 'reloaded after a 409');

    // 7. Any other refusal: a toast, nothing reloaded.
    await openRunDetail('workflow-run', 'w-1');
    calls = [];
    decisionAnswer = {status: 422, body: {detail: 'note: must be at most 2,000 characters'}};
    el.querySelector('button.wf-approval-reject').click();
    await settle();
    assert.strictEqual(toastEl.textContent, 'Decision failed: note: must be at most 2,000 characters');
    assert.ok(!calls.includes('GET /admin/api/workflow-runs/w-1'), 'no reload after a 422');
    assert.strictEqual(el.querySelector('button.wf-approval-reject').disabled, false,
        'the buttons work again after a refusal');

    console.log('approval step scenarios passed');
}

main().catch(err => { console.error(err && err.stack || err); process.exitCode = 1; });
"""
            with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False, dir=ROOT, encoding="utf-8"
            ) as f:
                f.write(approval_harness)
                approval_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", approval_harness_path], capture_output=True, text=True, timeout=30,
                )
                check(
                    "approval steps: editor sends the config, refuses title and hours before "
                    "the save; run detail shows a waiting approval as text, approve, reject, "
                    "409 toast and reload",
                    result.returncode == 0 and "approval step scenarios passed" in result.stdout,
                    (result.stdout + result.stderr).strip()[:1500],
                )
            finally:
                os.unlink(approval_harness_path)

            # --- input steps --- the step kind `input` in the workflow editor
            # (title, question and expiry hours sent as exactly the config,
            # three refusals before the save; allowed as the first main-line
            # step) and the run detail: an input item listed with its kind, a
            # waiting one with its question, the text, an answer and a note,
            # "Send answer" and "Decline"; an answered one shows its answer as
            # text; an approval card next to it behaves as before.
            input_harness = r"""
'use strict';
const assert = require('node:assert');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(`<!doctype html><html><body>
  <div id="toast"></div>
  <div id="workflow-modal"></div>
  <span id="workflow-modal-title"></span>
  <input id="workflow-id"><input id="workflow-name">
  <input id="workflow-description"><input id="workflow-api-slug">
  <input id="workflow-run-as"><input id="workflow-timeout">
  <input id="workflow-max-parallel">
  <select id="workflow-on-unknown-branch">
    <option value="fail">fail</option><option value="skip">skip</option>
  </select>
  <input type="checkbox" id="workflow-skip-seen">
  <input type="checkbox" id="workflow-enabled">
  <div id="workflow-branches"></div>
  <div id="workflow-steps"></div>
  <div id="text-editor-modal" class="modal-backdrop">
    <h3 id="text-editor-title"></h3>
    <textarea id="text-editor-textarea"></textarea>
    <span id="text-editor-counter"></span>
  </div>
  <div id="workflow-run-detail"></div>
</body></html>`);
global.window = dom.window;
global.document = dom.window.document;

""" + js_no_autoinvoke + r"""

const QUESTION = 'Which cost centre?\n\tGive the <b>number</b> only.';
const DEF = {
    id: 4, name: 'inputs', description: '', api_slug: '', run_as_principal: '',
    run_timeout_seconds: 1200, skip_seen_items: false, max_parallel_items: 1,
    on_unknown_branch: 'fail', enabled: true, branches: [],
    steps: [
        {branch_key: null, position: 1, kind: 'input', agent_name: '',
         instructions: '', fan_out: false, step_timeout_seconds: 600,
         config: {title: 'Cost <i>centre</i>', question: QUESTION, expires_after_hours: 48}},
        {branch_key: null, position: 2, kind: 'agent', agent_name: 'reader',
         instructions: 'x', fan_out: true, step_timeout_seconds: 300, config: {}},
    ],
};
const SOURCES = '## From reader\n<img src=x onerror="globalThis.pwned=1"> & more';
const ANSWER = 'CC <b>4711</b>\nsecond line';
const ROW = (id, extra) => ({id, workflow_run_id: 'w-2', workflow_id: 4, item_run_id: null,
    step_run_id: 's-' + id, branch_key: null, position: 1, resume_status: null,
    decided_by: null, decided_at: null, created_at: '2026-12-19T01:39:15+00:00',
    expires_at: '2026-12-21T01:39:15+00:00', ...extra});
const RUN = () => ({
    run: {id: 'w-2', workflow_name: 'wf', status: 'waiting', trigger: 'manual', started_at: null,
          finished_at: null, summary: null, error: null, usage: null},
    items: [{id: 'i-1', title: 'Invoice 4711', item_key: 'k', status: 'waiting', branches: [], error: null}],
    steps: [],
    approvals: [
        ROW('in-1', {kind: 'input', item_run_id: 'i-1', title: 'Cost <i>centre</i>', status: 'waiting'}),
        ROW('in-2', {kind: 'input', title: 'Earlier question', status: 'approved',
                     resume_status: 'finished', decided_by: 'clerk@example.com',
                     decided_at: '2026-12-18T09:00:00+00:00'}),
        ROW('a-1', {kind: 'approval', title: 'Sign off', status: 'waiting'}),
        ROW('in-3', {kind: 'input', title: 'Declined one', status: 'rejected',
                     decided_by: 'clerk@example.com', decided_by_name: '   ',
                     decided_at: '2026-12-18T10:00:00+00:00'}),
    ],
});
const DETAIL = {
    'in-1': {text: QUESTION + '\n\n' + SOURCES, question: QUESTION, answer: null, note: null},
    'in-2': {text: 'Earlier?', question: 'Earlier?', answer: ANSWER, note: null},
    'a-1': {text: 'Approve <b>this</b>', question: null, answer: null, note: null},
};
let saved = null;
let calls = [];
let decisionAnswer = {status: 200, body: {}};
let answeredElsewhere = false;
const runNow = () => {
    const r = RUN();
    if (answeredElsewhere) {
        r.approvals[0] = {...r.approvals[0], status: 'approved', resume_status: 'finished',
                          decided_by: 'inbox@example.com', decided_at: '2026-12-19T02:00:00+00:00'};
    }
    return r;
};
global.fetch = async (url, opts = {}) => {
    const method = opts.method || 'GET';
    calls.push(method + ' ' + url);
    if (url.startsWith('/admin/api/workflows/')) {
        if (method === 'GET') return {ok: true, json: async () => DEF};
        saved = JSON.parse(opts.body);
        return {ok: true, json: async () => ({})};
    }
    if (url === '/admin/api/workflow-runs/w-2') {
        return {ok: true, status: 200, json: async () => runNow()};
    }
    const m = /^\/admin\/api\/workflow-approvals\/([^/]+)(\/decision)?$/.exec(url);
    if (m && !m[2] && method === 'GET' && DETAIL[m[1]]) {
        const row = runNow().approvals.find(a => a.id === m[1]);
        const extra = (answeredElsewhere && m[1] === 'in-1') ? {answer: 'Given in the inbox'} : {};
        return {ok: true, status: 200, json: async () => ({...row, ...DETAIL[m[1]], ...extra})};
    }
    if (m && m[2] && method === 'POST') {
        calls.push('BODY ' + opts.body);
        const a = decisionAnswer;
        return {ok: a.status < 300, status: a.status, statusText: 'x', json: async () => a.body};
    }
    return {ok: false, status: 404, json: async () => ({detail: 'Not found'})};
};
loadWorkflows = async () => {};
const settle = () => new Promise(r => setTimeout(r, 30));
const toastEl = document.getElementById('toast');
const rows = () => Array.from(document.querySelectorAll('#workflow-steps .wf-step-row'));
const bodies = () => calls.filter(c => c.startsWith('BODY ')).map(c => JSON.parse(c.slice(5)));

async function main() {
    allAgents = [{id: 1, name: 'reader'}];

    // 1. The editor: `input` is offered, a stored input step (the first
    //    main-line step) loads into its three fields and is sent back as is.
    await editWorkflow(4);
    const kinds = [...rows()[0].querySelectorAll('.wf-step-kind option')].map(o => o.value);
    assert.ok(kinds.includes('input'), 'input is a step kind');
    const st = rows()[0];
    assert.strictEqual(st.querySelector('.wf-step-kind').value, 'input');
    assert.strictEqual(st.querySelector('.wf-step-agent').style.display, 'none', 'no agent field');
    assert.strictEqual(st.querySelector('.wf-step-fanout-label').style.display, 'none', 'never a fan-out step');
    assert.ok(st.querySelector('.wf-step-kind-hint').textContent.length > 0, 'a hint');
    assert.strictEqual(st.querySelector('.wf-in-title').value, 'Cost <i>centre</i>');
    assert.strictEqual(st.querySelector('textarea.wf-in-question').value, QUESTION);
    assert.ok(!st.querySelector('.wf-step-config i') && !st.querySelector('.wf-step-config b'),
        'title and question are values, never markup');
    assert.strictEqual(st.querySelector('.wf-in-hours').value, '48');
    saved = null;
    await saveWorkflow();
    assert.ok(saved, 'a stored input step as the first main-line step is sent');
    assert.deepStrictEqual(saved.steps[0], {
        branch_key: null, position: 1, kind: 'input', agent_name: '', instructions: '',
        fan_out: false, step_timeout_seconds: 600,
        config: {title: 'Cost <i>centre</i>', question: QUESTION, expires_after_hours: 48},
    });

    // 2. A new step switched to input: blank title and question, 168 hours.
    addWorkflowStepRow();
    const fresh = rows()[2];
    const sel = fresh.querySelector('.wf-step-kind');
    sel.value = 'input';
    onWorkflowStepKindChange(sel);
    const title = fresh.querySelector('.wf-in-title');
    const question = fresh.querySelector('.wf-in-question');
    const hours = fresh.querySelector('.wf-in-hours');
    assert.strictEqual(title.value, '');
    assert.strictEqual(question.value, '');
    assert.strictEqual(hours.value, '168');
    assert.strictEqual(title.hasAttribute('maxlength'), false, 'no maxlength on the title');
    assert.strictEqual(question.hasAttribute('maxlength'), false, 'no maxlength on the question');
    const TITLE_REFUSAL = 'Input step: a title of 1 to 200 characters is required';
    const QUESTION_REFUSAL = 'Input step: a question of 1 to 2,000 characters is required';
    const HOURS_REFUSAL = 'Input step: expires after a whole number of hours from 1 to 720';
    question.value = 'Which one?';
    for (const bad of ['', '   ', 'x'.repeat(201), '\u{1F600}' + 'x'.repeat(200)]) {
        title.value = bad;
        saved = null;
        toastEl.textContent = '';
        await saveWorkflow();
        assert.strictEqual(saved, null, 'title refused before the save');
        assert.strictEqual(toastEl.textContent, TITLE_REFUSAL);
    }
    title.value = '  Ask  ';
    for (const bad of ['', '  \n\t ', 'x'.repeat(2001), '\u{1F600}' + 'x'.repeat(2000)]) {
        question.value = bad;
        saved = null;
        toastEl.textContent = '';
        await saveWorkflow();
        assert.strictEqual(saved, null, 'question refused before the save');
        assert.strictEqual(toastEl.textContent, QUESTION_REFUSAL);
    }
    question.value = 'Which one?';
    for (const bad of ['', '0', '721', '2.5', '-3', '1e2']) {
        hours.value = bad;
        saved = null;
        toastEl.textContent = '';
        await saveWorkflow();
        assert.strictEqual(saved, null, 'hours refused before the save: ' + bad);
        assert.strictEqual(toastEl.textContent, HOURS_REFUSAL);
    }
    hours.value = '';
    Object.defineProperty(hours, 'validity', {value: {badInput: true}, configurable: true});
    saved = null;
    await saveWorkflow();
    assert.strictEqual(saved, null, 'unparsable hours are refused');
    assert.strictEqual(toastEl.textContent, HOURS_REFUSAL);
    delete hours.validity;
    // The server counts code points: 2,000 astral characters are 4,000 units.
    const astral = '\u{1F600}'.repeat(2000);
    question.value = astral;
    hours.value = '1';
    saved = null;
    await saveWorkflow();
    assert.ok(saved, 'a question of 2,000 code points is sent');
    assert.strictEqual(saved.steps[2].config.question, astral);
    question.value = '\n  Which one?\n\tPick a number.  \n';
    hours.value = '720';
    saved = null;
    await saveWorkflow();
    assert.deepStrictEqual(saved.steps[2], {
        branch_key: null, position: 3, kind: 'input', agent_name: '', instructions: '',
        fan_out: false, step_timeout_seconds: 600,
        config: {title: 'Ask', question: 'Which one?\n\tPick a number.', expires_after_hours: 720},
    }, 'title and question trimmed at the edges, inner line feeds and tabs kept');

    // 3. The run detail lists every waiting item with its kind; an input
    //    card shows the question, the text, an answer, a note and two
    //    buttons; an answered input shows its answer; the approval card
    //    is unchanged.
    calls = [];
    await openRunDetail('workflow-run', 'w-2');
    const el = document.getElementById('workflow-run-detail');
    const trs = [...el.querySelectorAll('table.wf-approvals tbody tr')];
    assert.strictEqual(trs.length, 4, 'one row per approval or input');
    assert.ok(trs[0].textContent.includes('input'), 'the kind of an input');
    assert.ok(trs[0].textContent.includes('Cost <i>centre</i>'), 'title as text');
    assert.ok(trs[0].textContent.includes('Invoice 4711'));
    assert.ok(trs[1].textContent.includes('answered'), 'an answered input reads answered');
    assert.ok(trs[1].textContent.includes('clerk@example.com'));
    assert.ok(trs[2].textContent.includes('approval'), 'the kind of an approval');
    assert.ok(trs[3].textContent.includes('declined'), 'a declined input reads declined');
    // 2.63.0: no stored name (absent or blank): the user id alone.
    for (const tr of [trs[1], trs[3]]) {
        const cell = tr.lastElementChild.textContent;
        assert.ok(cell.startsWith('clerk@example.com · '), 'the user id alone: ' + cell);
        assert.ok(!cell.includes('('), 'no empty name in front of the id');
    }
    const inCard = el.querySelector('.wf-approval[data-approval-id="in-1"]');
    const apCard = el.querySelector('.wf-approval[data-approval-id="a-1"]');
    assert.ok(inCard && apCard, 'a card per waiting item');
    assert.strictEqual(el.querySelectorAll('.wf-approval').length, 2, 'only waiting items get a card');
    assert.strictEqual(inCard.querySelector('.wf-input-question').textContent, QUESTION,
        'the question exactly, as text');
    assert.strictEqual(inCard.querySelector('.wf-approval-text').textContent, SOURCES,
        'the text handed to the step, without repeating the question');
    assert.ok(!el.querySelector('img') && !el.querySelector('b') && !el.querySelector('i'),
        'nothing of an item becomes markup');
    assert.strictEqual(globalThis.pwned, undefined);
    const answerTa = inCard.querySelector('textarea.wf-input-answer');
    assert.ok(answerTa, 'an answer field');
    assert.strictEqual(answerTa.hasAttribute('maxlength'), false, 'no maxlength on the answer');
    assert.ok(inCard.querySelector('textarea.wf-approval-note'), 'a note field');
    assert.strictEqual(inCard.querySelector('button.wf-input-send').textContent, 'Send answer');
    assert.strictEqual(inCard.querySelector('button.wf-input-decline').textContent, 'Decline');
    assert.ok(!inCard.querySelector('button.wf-approval-approve'), 'no Approve on an input');
    assert.strictEqual(apCard.querySelector('button.wf-approval-approve').textContent, 'Approve');
    assert.strictEqual(apCard.querySelector('button.wf-approval-reject').textContent, 'Reject');
    assert.ok(!apCard.querySelector('textarea.wf-input-answer'), 'no answer on an approval');
    assert.strictEqual(apCard.querySelector('.wf-approval-text').textContent, 'Approve <b>this</b>');
    const answered = el.querySelector('.wf-input-decided[data-approval-id="in-2"]');
    assert.ok(answered, 'an answered input is shown');
    assert.strictEqual(answered.querySelector('.wf-input-answer-text').textContent, ANSWER,
        'its answer exactly, as text');
    assert.ok(!el.querySelector('.wf-input-decided[data-approval-id="in-3"] .wf-input-answer-text'),
        'a declined input has no answer');
    assert.strictEqual(calls.filter(c => c === 'GET /admin/api/workflow-approvals/in-3').length, 0,
        'a declined input is not read');

    // 4. A re-render keeps a typed answer and note and the answer's focus,
    //    and reads no detail again.
    inCard.querySelector('textarea.wf-input-answer').value = 'CC 4711\nline';
    inCard.querySelector('textarea.wf-approval-note').value = 'my note';
    const ta = inCard.querySelector('textarea.wf-input-answer');
    ta.focus();
    ta.setSelectionRange(2, 4);
    await showWorkflowRun('w-2');
    const ta2 = el.querySelector('.wf-approval[data-approval-id="in-1"] textarea.wf-input-answer');
    assert.strictEqual(ta2.value, 'CC 4711\nline', 'answer kept');
    assert.strictEqual(el.querySelector('.wf-approval[data-approval-id="in-1"] textarea.wf-approval-note').value,
        'my note', 'note kept');
    assert.strictEqual(document.activeElement, ta2, 'the answer keeps the focus');
    for (const id of ['in-1', 'in-2', 'a-1']) {
        assert.strictEqual(calls.filter(c => c === 'GET /admin/api/workflow-approvals/' + id).length, 1,
            'read once: ' + id);
    }

    // 5. The answer is checked before anything is sent.
    const card = () => el.querySelector('.wf-approval[data-approval-id="in-1"]');
    const ANSWER_REFUSAL = 'Answer: 1 to 20,000 characters are required';
    for (const bad of ['', ' \n\t ', 'x'.repeat(20001), '\u{1F600}'.repeat(20001)]) {
        card().querySelector('textarea.wf-input-answer').value = bad;
        calls = [];
        toastEl.textContent = '';
        card().querySelector('button.wf-input-send').click();
        await settle();
        assert.strictEqual(bodies().length, 0, 'refused before the POST');
        assert.strictEqual(toastEl.textContent, ANSWER_REFUSAL);
        assert.strictEqual(card().querySelector('button.wf-input-send').disabled, false);
    }

    // 6. Send answer: trimmed at the edges, no note when blank; a toast, a reload.
    card().querySelector('textarea.wf-input-answer').value = '  CC 4711\n\tfloor 2 \n';
    card().querySelector('textarea.wf-approval-note').value = '   ';
    calls = [];
    decisionAnswer = {status: 200, body: {}};
    card().querySelector('button.wf-input-send').click();
    await settle();
    assert.ok(calls.includes('POST /admin/api/workflow-approvals/in-1/decision'));
    assert.deepStrictEqual(bodies()[0], {decision: 'answer', answer: 'CC 4711\n\tfloor 2'});
    assert.strictEqual(toastEl.textContent, 'Answer sent.');
    assert.ok(calls.includes('GET /admin/api/workflow-runs/w-2'), 'the run is reloaded');

    // 20,000 astral characters are 20,000 code points; a note is sent as typed.
    const longAnswer = '\u{1F600}'.repeat(20000);
    card().querySelector('textarea.wf-input-answer').value = longAnswer;
    card().querySelector('textarea.wf-approval-note').value = 'Checked.\nOK';
    calls = [];
    card().querySelector('button.wf-input-send').click();
    await settle();
    assert.deepStrictEqual(bodies()[0], {decision: 'answer', answer: longAnswer, note: 'Checked.\nOK'});

    // 7. Decline: exactly {decision: reject} (+ note), never the typed answer.
    card().querySelector('textarea.wf-input-answer').value = 'typed';
    card().querySelector('textarea.wf-approval-note').value = '';
    calls = [];
    card().querySelector('button.wf-input-decline').click();
    await settle();
    assert.deepStrictEqual(bodies()[0], {decision: 'reject'});
    assert.strictEqual(toastEl.textContent, 'Declined.');
    assert.ok(calls.includes('GET /admin/api/workflow-runs/w-2'));
    card().querySelector('textarea.wf-approval-note').value = 'not ours';
    calls = [];
    card().querySelector('button.wf-input-decline').click();
    await settle();
    assert.deepStrictEqual(bodies()[0], {decision: 'reject', note: 'not ours'});

    // 8. A 409: the server's text, then the run reloaded.
    card().querySelector('textarea.wf-input-answer').value = 'CC 1';
    calls = [];
    decisionAnswer = {status: 409, body: {detail: 'This approval has expired.'}};
    card().querySelector('button.wf-input-send').click();
    await settle();
    assert.strictEqual(toastEl.textContent, 'This approval has expired.');
    assert.ok(toastEl.className.includes('error'));
    assert.ok(calls.includes('GET /admin/api/workflow-runs/w-2'), 'reloaded after a 409');

    // 9. Any other refusal: a toast, nothing reloaded, the buttons back.
    card().querySelector('textarea.wf-input-answer').value = 'CC 1';
    calls = [];
    decisionAnswer = {status: 422, body: {detail: 'answer: must not hold control or format characters other than line feeds and tabs'}};
    card().querySelector('button.wf-input-send').click();
    await settle();
    assert.strictEqual(toastEl.textContent,
        'Decision failed: answer: must not hold control or format characters other than line feeds and tabs');
    assert.ok(!calls.includes('GET /admin/api/workflow-runs/w-2'), 'no reload after a 422');
    assert.strictEqual(card().querySelector('button.wf-input-send').disabled, false);
    assert.strictEqual(card().querySelector('button.wf-input-decline').disabled, false);

    // 10. The approval card next to it sends exactly what it sent before.
    calls = [];
    decisionAnswer = {status: 200, body: {}};
    el.querySelector('.wf-approval[data-approval-id="a-1"] button.wf-approval-approve').click();
    await settle();
    assert.ok(calls.includes('POST /admin/api/workflow-approvals/a-1/decision'));
    assert.deepStrictEqual(bodies()[0], {decision: 'approve'});
    assert.strictEqual(toastEl.textContent, 'Approved.');

    // 11. Notes have no maxlength (a browser counts UTF-16 units); a note is
    //     checked in code points before anything is sent, on both card kinds.
    const NOTE_REFUSAL = 'Note: at most 2,000 characters';
    for (const id of ['in-1', 'a-1']) {
        const c = () => el.querySelector(`.wf-approval[data-approval-id="${id}"]`);
        assert.strictEqual(c().querySelector('textarea.wf-approval-note').hasAttribute('maxlength'), false,
            'no maxlength on the note: ' + id);
        const yes = id === 'a-1' ? 'button.wf-approval-approve' : 'button.wf-input-send';
        if (id === 'in-1') c().querySelector('textarea.wf-input-answer').value = 'CC 1';
        c().querySelector('textarea.wf-approval-note').value = '\u{1F600}'.repeat(2001);
        calls = [];
        toastEl.textContent = '';
        c().querySelector(yes).click();
        await settle();
        assert.strictEqual(bodies().length, 0, 'a note of 2,001 code points is refused: ' + id);
        assert.strictEqual(toastEl.textContent, NOTE_REFUSAL);
        assert.strictEqual(c().querySelector(yes).disabled, false);
        const longNote = '\u{1F600}'.repeat(2000);
        c().querySelector('textarea.wf-approval-note').value = longNote;
        calls = [];
        c().querySelector(yes).click();
        await settle();
        assert.strictEqual(bodies()[0].note, longNote, 'a note of 2,000 code points is sent: ' + id);
    }

    // 12. An input answered elsewhere (the inbox) while this detail showed it
    //     waiting: the next refresh reads it again and shows its answer.
    answeredElsewhere = true;
    calls = [];
    await showWorkflowRun('w-2');
    assert.strictEqual(calls.filter(c => c === 'GET /admin/api/workflow-approvals/in-1').length, 1,
        'the item is read again once it is no longer waiting');
    const now = el.querySelector('.wf-input-decided[data-approval-id="in-1"] .wf-input-answer-text');
    assert.ok(now, 'the answer given elsewhere is shown');
    assert.strictEqual(now.textContent, 'Given in the inbox');
    calls = [];
    await showWorkflowRun('w-2');
    assert.strictEqual(calls.filter(c => c === 'GET /admin/api/workflow-approvals/in-1').length, 0,
        'then it is kept');

    console.log('input step scenarios passed');
}

main().catch(err => { console.error(err && err.stack || err); process.exitCode = 1; });
"""
            with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False, dir=ROOT, encoding="utf-8"
            ) as f:
                f.write(input_harness)
                input_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", input_harness_path], capture_output=True, text=True, timeout=30,
                )
                check(
                    "input steps: editor sends title, question and hours, refuses each before "
                    "the save; run detail lists the kind, answers, declines, shows an answer "
                    "as text; approval cards unchanged",
                    result.returncode == 0 and "input step scenarios passed" in result.stdout,
                    (result.stdout + result.stderr).strip()[:1500],
                )
            finally:
                os.unlink(input_harness_path)

            # --- run detail auto-refresh --- the poller under jsdom with hand
            # driven timers: starts for a live run, stops on a terminal
            # payload, on an unticked box and on close; Refresh re-fetches;
            # a failed poll toasts once and backs off.
            autorefresh_harness = r"""
'use strict';
const assert = require('node:assert');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(`<!doctype html><html><body>
  <div id="toast"></div>
  <div class="toolbar" id="run-detail-toolbar" hidden>
    <button id="run-detail-refresh"></button>
    <input type="checkbox" id="run-detail-autorefresh" checked>
    <span id="run-detail-autorefresh-status"></span>
  </div>
  <div id="run-detail"></div>
  <div id="workflow-run-detail-toolbar" hidden>
    <button id="workflow-run-detail-refresh"></button>
    <input type="checkbox" id="workflow-run-detail-autorefresh" checked>
    <span id="workflow-run-detail-autorefresh-status"></span>
  </div>
  <div id="workflow-run-detail"></div>
</body></html>`);
global.window = dom.window;
global.document = dom.window.document;

// Timers are driven by hand: every setTimeout the page code asks for lands
// here, and fire() runs the oldest pending one.
const timers = [];
global.setTimeout = (fn, ms) => {
    timers.push({ fn, ms, cancelled: false, fired: false });
    return timers.length;
};
global.clearTimeout = id => { if (timers[id - 1]) timers[id - 1].cancelled = true; };

""" + js_no_autoinvoke + r"""

const toasts = [];
toast = (msg) => { toasts.push(msg); };   // no toast timers in the queue
let status = 'running', okResp = true, fetchCount = 0;
global.fetch = async (url) => {
    fetchCount += 1;
    if (!okResp) return { ok: false, json: async () => ({ detail: 'boom' }) };
    if (String(url).includes('/workflow-runs/')) {
        return { ok: true, json: async () => ({
            run: { id: 'w1', workflow_name: 'wf', status, trigger: 'manual',
                   started_at: null, finished_at: null, summary: null, error: null },
            items: [], steps: [],
        }) };
    }
    return { ok: true, json: async () => ({
        id: 'r1', agent_name: 'a', status, trigger: 'manual',
        started_at: '2026-09-29T10:00:00Z', finished_at: null,
        summary: 'sum <b>', error: null, report: null,
    }) };
};
const live = () => timers.filter(t => !t.cancelled && !t.fired);
async function fire() {
    const t = live()[0];
    assert.ok(t, 'a timer is pending');
    t.fired = true;
    await t.fn();
}
const byId = id => document.getElementById(id);

async function main() {
    // Pure helpers.
    for (const s of ['running', 'pending', 'Queued']) assert.ok(isLiveRunStatus(s), s + ' is live');
    for (const s of ['success', 'failed', 'interrupted', '', null, undefined]) {
        assert.ok(!isLiveRunStatus(s), s + ' is terminal');
    }
    assert.strictEqual(nextRefreshDelay(0), 3000);
    assert.strictEqual(nextRefreshDelay(1), 10000);
    assert.strictEqual(nextRefreshDelay(4), 10000);

    // 1. A running run: rendered, toolbar shown, one 3 s timer queued.
    await openRunDetail('run', 'r1');
    const statusEl = byId('run-detail-autorefresh-status');
    assert.strictEqual(fetchCount, 1);
    assert.ok(!byId('run-detail-toolbar').hidden, 'toolbar shown');
    assert.ok(byId('run-detail').innerHTML.includes('sum &lt;b&gt;'), 'run rendered, escaped');
    assert.strictEqual(live().length, 1, 'exactly one poll scheduled');
    assert.strictEqual(live()[0].ms, 3000);
    assert.ok(statusEl.textContent.includes('Auto-refreshing every 3 s'), statusEl.textContent);
    assert.ok(statusEl.textContent.includes('Last refreshed'), statusEl.textContent);

    // 2. Still running: the chain continues with a single timer.
    await fire();
    assert.strictEqual(fetchCount, 2);
    assert.strictEqual(live().length, 1, 'never more than one pending poll');

    // 3. Finished payload: polling stops.
    status = 'success';
    await fire();
    assert.strictEqual(fetchCount, 3);
    assert.strictEqual(live().length, 0, 'no poll after a terminal status');
    assert.strictEqual(_autoRefresh, null);
    assert.ok(statusEl.textContent.includes('Finished, auto-refresh stopped'),
        statusEl.textContent);

    // 4. Unticking stops it; ticking again polls at once and resumes.
    status = 'running';
    await openRunDetail('run', 'r1');
    assert.strictEqual(live().length, 1);
    const box = byId('run-detail-autorefresh');
    box.checked = false;
    await toggleAutoRefresh('run');
    assert.strictEqual(live().length, 0, 'unticked: timer cleared');
    assert.ok(statusEl.textContent.includes('Auto-refresh off'), statusEl.textContent);
    let before = fetchCount;
    box.checked = true;
    await toggleAutoRefresh('run');
    assert.strictEqual(fetchCount, before + 1, 're-ticked: polled at once');
    assert.strictEqual(live().length, 1, 're-ticked: chain resumed');
    // Unticked while a run finishes: no timer, and nothing to resume later.
    box.checked = false;
    await toggleAutoRefresh('run');
    assert.strictEqual(live().length, 0);
    box.checked = true;

    // 5. Closing the view clears the timer and resets the view.
    await openRunDetail('run', 'r1');
    assert.strictEqual(live().length, 1);
    closeRunDetail('run');
    assert.strictEqual(live().length, 0, 'closed: timer cleared');
    assert.strictEqual(_autoRefresh, null);
    assert.ok(byId('run-detail-toolbar').hidden, 'closed: toolbar hidden');
    assert.ok(byId('run-detail').innerHTML.includes('Select a run'), 'closed: placeholder back');
    assert.strictEqual(statusEl.textContent, '');
    await refreshRunDetail('run');
    assert.strictEqual(live().length, 0, 'Refresh with nothing open is a no-op');

    // 6. The Refresh button re-fetches and restarts the countdown.
    await openRunDetail('run', 'r1');
    before = fetchCount;
    const oldTimer = live()[0];
    await refreshRunDetail('run');
    assert.strictEqual(fetchCount, before + 1, 'Refresh re-fetched');
    assert.ok(oldTimer.cancelled, 'Refresh replaced the pending poll');
    assert.strictEqual(live().length, 1);

    // 7. A failed poll: one toast, 10 s back-off, last good render kept.
    okResp = false;
    toasts.length = 0;
    await fire();
    assert.strictEqual(toasts.length, 1, 'one toast on the first failure');
    assert.strictEqual(live()[0].ms, 10000, 'backed off to 10 s');
    assert.ok(byId('run-detail').innerHTML.includes('sum &lt;b&gt;'), 'last good render kept');
    assert.ok(statusEl.textContent.includes('retrying in 10 s'), statusEl.textContent);
    await fire();
    assert.strictEqual(toasts.length, 1, 'no toast on repeated failures');
    okResp = true;
    await fire();
    assert.strictEqual(live()[0].ms, 3000, 'back to 3 s once a poll succeeds');

    // 8. Opening another run supersedes the poll: one shared poller.
    await openRunDetail('workflow-run', 'w1');
    assert.strictEqual(live().length, 1, 'the job-run poll was replaced, not added to');
    assert.strictEqual(_autoRefresh.kind, 'workflow-run');
    assert.ok(!byId('workflow-run-detail-toolbar').hidden);
    assert.ok(byId('workflow-run-detail').innerHTML.includes('status-running'),
        'workflow run rendered');
    status = 'failed';
    await fire();
    assert.strictEqual(live().length, 0);
    assert.ok(byId('workflow-run-detail-autorefresh-status').textContent.includes('Finished'),
        'workflow poll stopped');

    // 9. A run that never loads (404) is not polled.
    okResp = false;
    await openRunDetail('run', 'missing');
    assert.strictEqual(live().length, 0, 'no poll for a run that never loaded');
    assert.ok(byId('run-detail').innerHTML.includes('Failed to load run'),
        'first-load failure shown inline');
    okResp = true;

    // 10. Leaving the Job Runs tab pauses the job-run poll.
    status = 'running';
    await openRunDetail('run', 'r1');
    assert.strictEqual(live().length, 1);
    switchTab('config');
    assert.strictEqual(live().length, 0, 'tab hidden: timer cleared');
    assert.strictEqual(_autoRefresh, null);
    assert.ok(statusEl.textContent.includes('paused'), statusEl.textContent);

    console.log('run detail auto-refresh scenarios passed');
}

main().catch(err => { console.error(err); process.exitCode = 1; });
"""
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, dir=ROOT) as f:
                f.write(autorefresh_harness)
                autorefresh_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", autorefresh_harness_path], capture_output=True, text=True, timeout=30,
                )
                check(
                    "run detail poller starts, stops, backs off, refreshes and closes",
                    result.returncode == 0,
                    (result.stdout + result.stderr).strip()[:800],
                )
            finally:
                os.unlink(autorefresh_harness_path)

            # --- invoke API --- the agent dialog's invoke fields under jsdom:
            # load (editAgent -> setInvokeForm), the save payload, the
            # client-side refusal of a schema that is not JSON (fixed text,
            # no request), and blank limits sent as null.
            invoke_harness = r"""
'use strict';
const assert = require('node:assert');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(`<!doctype html><html><body>
  <div id="toast"></div>
  <input type="checkbox" id="agent-expose-invoke"><input type="checkbox" id="agent-expose-joule">
  <textarea id="agent-result-schema"></textarea>
  <input id="agent-invoke-media-types"><input id="agent-invoke-max-mb">
  <input id="agent-invoke-max-files"><input id="agent-invoke-max-pages">
  <table><tbody id="agents-tbody"></tbody></table>
</body></html>`, { url: 'https://admin.example/admin' });
global.window = dom.window;
global.document = dom.window.document;
global.location = dom.window.location;

""" + js_no_autoinvoke + r"""

const byId = id => document.getElementById(id);
const SCHEMA = { type: 'object', properties: { amount: { type: 'number' } },
                 required: ['amount'] };

(async () => {
    // 1. Load: an agent with all three fills the fields.
    setInvokeForm({ expose_invoke: true, result_schema: SCHEMA, invoke_limits: {
        media_types: ['application/pdf', 'image/png'], max_file_bytes: 2000000,
        max_files: 2, max_pdf_pages: 4 } });
    assert.strictEqual(byId('agent-expose-invoke').checked, true);
    assert.deepStrictEqual(JSON.parse(byId('agent-result-schema').value), SCHEMA);
    assert.strictEqual(byId('agent-invoke-media-types').value, 'application/pdf, image/png');
    assert.strictEqual(byId('agent-invoke-max-mb').value, '1.91');
    assert.strictEqual(byId('agent-invoke-max-files').value, '2');
    assert.strictEqual(byId('agent-invoke-max-pages').value, '4');
    // 2. Collected untouched: the same values, the byte count unchanged.
    assert.deepStrictEqual(collectInvoke(), { expose_invoke: true, result_schema: SCHEMA,
        invoke_limits: { media_types: ['application/pdf', 'image/png'],
                         max_file_bytes: 2000000, max_files: 2, max_pdf_pages: 4 } });
    // An edited MB value is converted.
    byId('agent-invoke-max-mb').value = '3';
    assert.strictEqual(collectInvoke().invoke_limits.max_file_bytes, 3 * 1024 * 1024);

    // 3. Reset (new agent) and blank limits: null, schema null, switch off.
    setInvokeForm(null);
    assert.deepStrictEqual(collectInvoke(),
        { expose_invoke: false, result_schema: null, invoke_limits: null });
    // A string "true" from somewhere is not the switch.
    setInvokeForm({ expose_invoke: 'true' });
    assert.strictEqual(byId('agent-expose-invoke').checked, false);

    // 4. saveAgent() sends the three; blank limits as null.
    let calls = [];
    global.fetch = async (url, opts) => { calls.push([url, opts && opts.method, opts && opts.body]);
        return { ok: true, status: 200, json: async () => ({}) }; };
    // The rest of the dialog is not under test here: the page's own
    // functions are replaced in the scope they were declared in.
    collectMcpServers = () => [{ url: 'https://x.example.com/mcp', auth_mode: 'none' }];
    const fields = ['agent-id', 'agent-name', 'agent-description', 'agent-instructions',
        'agent-model-name', 'agent-api-slug', 'agent-run-as', 'agent-run-prompt',
        'agent-run-timeout', 'agent-tier'];
    for (const id of fields) {
        const el = document.createElement('input'); el.id = id; document.body.appendChild(el);
    }
    for (const id of ['agent-enabled', 'agent-expose-chat', 'agent-expose-api']) {
        const el = document.createElement('input'); el.type = 'checkbox'; el.id = id;
        document.body.appendChild(el);
    }
    byId('agent-id').value = '7';
    collectAgentSkills = () => [];
    collectAgentPeers = () => [];
    collectDeep = () => ({});
    closeAgentModal = () => {};
    const realLoadAgents = loadAgents;
    loadAgents = () => {};
    byId('agent-expose-invoke').checked = true;
    byId('agent-result-schema').value = JSON.stringify(SCHEMA);
    await saveAgent();
    assert.strictEqual(calls.length, 1, 'one request');
    assert.deepStrictEqual(calls[0].slice(0, 2), ['/admin/api/agents/7', 'PUT']);
    let sent = JSON.parse(calls[0][2]);
    assert.strictEqual(sent.expose_invoke, true);
    assert.deepStrictEqual(sent.result_schema, SCHEMA);
    assert.strictEqual(sent.invoke_limits, null, 'blank limits are null');
    assert.ok('invoke_limits' in sent);

    // Limits typed in: an object with only what was typed.
    byId('agent-invoke-max-files').value = '3';
    byId('agent-invoke-media-types').value = ' image/png ,, ';
    calls = [];
    await saveAgent();
    sent = JSON.parse(calls[0][2]);
    assert.deepStrictEqual(sent.invoke_limits, { media_types: ['image/png'], max_files: 3 });

    // 5. A schema that is not JSON is refused before the save, fixed text.
    const typed = '{"type": "object", SECRETMARK';
    byId('agent-result-schema').value = typed;
    calls = [];
    await saveAgent();
    assert.deepStrictEqual(calls, [], 'no request for a schema that is not JSON');
    assert.strictEqual(byId('toast').textContent, 'Result schema is not valid JSON');
    // JSON that is not an object: refused as well.
    byId('agent-result-schema').value = '[1, 2]';
    await saveAgent();
    assert.deepStrictEqual(calls, []);
    assert.strictEqual(byId('toast').textContent, 'Result schema must be a JSON object');
    // A count that is not a whole number: refused, fixed text.
    byId('agent-result-schema').value = '';
    byId('agent-invoke-max-files').value = '2.5';
    await saveAgent();
    assert.deepStrictEqual(calls, []);
    assert.strictEqual(byId('toast').textContent, 'Max files must be a whole number');
    byId('agent-invoke-max-files').value = '';

    // 6. The list row shows an "Invoke" tag only for an exposed agent.
    global.fetch = async () => ({ ok: true, json: async () => ([
        { id: 1, name: 'a', description: 'x', mcp_servers: [{ url: 'https://x.example.com',
          auth_mode: 'none' }], skills: [], enabled: true, expose_invoke: true },
        { id: 2, name: 'b', description: 'x', mcp_servers: [{ url: 'https://x.example.com',
          auth_mode: 'none' }], skills: [], enabled: true, expose_invoke: false },
    ]) });
    renderSkillsTable = () => {};
    await realLoadAgents();
    const rows = byId('agents-tbody').querySelectorAll('tr');
    assert.strictEqual(rows.length, 2);
    assert.strictEqual(rows[0].querySelectorAll('.invoke-tag').length, 1);
    assert.strictEqual(rows[0].querySelector('.invoke-tag').textContent, 'Invoke');
    assert.strictEqual(rows[1].querySelectorAll('.invoke-tag').length, 0);
    // 7. Joule: load, always-boolean send, list tag.
    setInvokeForm({ expose_joule: true });
    assert.strictEqual(byId('agent-expose-joule').checked, true);
    setInvokeForm({});
    assert.strictEqual(byId('agent-expose-joule').checked, false, 'absent key is false');
    setInvokeForm({ expose_joule: 'true' });
    assert.strictEqual(byId('agent-expose-joule').checked, false);
    calls = [];
    global.fetch = async (url, opts) => { calls.push([url, opts && opts.method, opts && opts.body]);
        return { ok: true, status: 200, json: async () => ({}) }; };
    await saveAgent();
    sent = JSON.parse(calls[0][2]);
    assert.strictEqual(sent.expose_joule, false);
    byId('agent-expose-joule').checked = true;
    calls = [];
    await saveAgent();
    assert.strictEqual(JSON.parse(calls[0][2]).expose_joule, true);
    global.fetch = async () => ({ ok: true, json: async () => ([
        { id: 1, name: 'a', description: 'x', mcp_servers: [{ url: 'https://x.example.com',
          auth_mode: 'none' }], skills: [], enabled: true, expose_joule: true },
        { id: 2, name: 'b', description: 'x', mcp_servers: [{ url: 'https://x.example.com',
          auth_mode: 'none' }], skills: [], enabled: true },
    ]) });
    await realLoadAgents();
    const jrows = byId('agents-tbody').querySelectorAll('tr');
    assert.strictEqual(jrows[0].querySelectorAll('.joule-tag').length, 1);
    assert.strictEqual(jrows[0].querySelector('.joule-tag').textContent, 'Joule');
    assert.strictEqual(jrows[1].querySelectorAll('.joule-tag').length, 0);
    console.log('invoke field scenarios passed');
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, dir=ROOT) as f:
                f.write(invoke_harness)
                invoke_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", invoke_harness_path], capture_output=True, text=True, timeout=30,
                )
                check(
                    "invoke fields: load, save payload, non-JSON refusal, blank limits = null",
                    result.returncode == 0 and "invoke field scenarios passed" in result.stdout,
                    (result.stdout + result.stderr).strip()[:800],
                )
            finally:
                os.unlink(invoke_harness_path)

            # --- tier --- the agent dialog's Tier select under jsdom: an
            # advanced agent loads into the select and its row gets the
            # "Advanced" tag; a save always sends tier; a new agent sends basic.
            tier_harness = r"""
'use strict';
const assert = require('node:assert');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(`<!doctype html><html><body>
  <div id="toast"></div><div id="agent-modal"></div><h2 id="modal-title"></h2>
  <input id="agent-id"><input id="agent-name"><input id="agent-description">
  <textarea id="agent-instructions"></textarea><select id="agent-model-name"></select>
  <input type="checkbox" id="agent-enabled"><input type="checkbox" id="agent-expose-chat">
  <select id="agent-tier"><option value="basic">Basic</option>
    <option value="advanced">Advanced</option></select>
  <p id="agent-offered-as"></p>
  <input type="checkbox" id="agent-channel-safe">
  <input type="checkbox" id="agent-chat-memory">
  <input type="checkbox" id="agent-expose-api"><input id="agent-api-slug">
  <input id="agent-run-as"><input id="agent-run-prompt"><input id="agent-run-timeout">
  <table><tbody id="agents-tbody"></tbody></table>
</body></html>`, { url: 'https://admin.example/admin' });
global.window = dom.window;
global.document = dom.window.document;
global.location = dom.window.location;

""" + js_no_autoinvoke + r"""

const byId = id => document.getElementById(id);
const AGENT = { id: 9, name: 'abap-dev', description: 'x', instructions: 'y',
    mcp_servers: [{ url: 'https://x.example.com/mcp', auth_mode: 'none' }], skills: [],
    enabled: true, expose_chat: true, tier: 'advanced' };

(async () => {
    // The rest of the dialog is not under test: the page's own functions
    // are replaced in the scope they were declared in.
    for (const name of ['renderMcpServers', 'loadODataCatalogue', 'renderAgentSkillChecks',
        'renderAgentPeerChecks', 'loadAgentWhereUsed', 'renderAgentWhereUsed', 'setDeepForm',
        'setInvokeForm', 'refreshCredentials', 'updateEndpointHint', 'setDetailRunsMode',
        'closeAgentModal', 'renderSkillsTable']) {
        eval(name + ' = () => {}');
    }
    renderAgentModelOptions = async () => {};
    collectMcpServers = () => [{ url: 'https://x.example.com/mcp', auth_mode: 'none' }];
    collectAgentSkills = () => [];
    collectAgentPeers = () => [];
    collectDeep = () => ({});
    collectInvoke = () => ({ expose_invoke: false, result_schema: null, invoke_limits: null });
    const realLoadAgents = loadAgents;
    loadAgents = () => {};

    // 1. Load: an advanced agent shows Advanced in the select.
    let calls = [];
    global.fetch = async (url, opts) => { calls.push([url, opts && opts.method, opts && opts.body]);
        return { ok: true, status: 200, json: async () => AGENT }; };
    assert.strictEqual(await editAgent(9), true);
    assert.strictEqual(byId('agent-tier').value, 'advanced');
    // 2. Save sends tier as loaded.
    calls = [];
    await saveAgent();
    assert.strictEqual(calls.length, 1, 'one request');
    assert.deepStrictEqual(calls[0].slice(0, 2), ['/admin/api/agents/9', 'PUT']);
    assert.strictEqual(JSON.parse(calls[0][2]).tier, 'advanced');
    // share_tools is never sent (2.66.0: the server derives it) ...
    assert.ok(!('share_tools' in JSON.parse(calls[0][2])));
    assert.ok(!('offered_as' in JSON.parse(calls[0][2])));
    // ... and an agent loaded without offered_as shows none.
    assert.strictEqual(byId('agent-offered-as').textContent, 'Offered as connector: none');
    // channel_safe likewise: off as loaded (absent).
    assert.strictEqual(JSON.parse(calls[0][2]).channel_safe, false);
    // chat_memory defaults on: an agent loaded without the key is on.
    assert.strictEqual(byId('agent-chat-memory').checked, true);
    assert.strictEqual(JSON.parse(calls[0][2]).chat_memory, true);
    // ... and channel_safe true once the admin ticks the checkbox.
    byId('agent-channel-safe').checked = true;
    calls = [];
    await saveAgent();
    assert.ok(!('share_tools' in JSON.parse(calls[0][2])));
    assert.strictEqual(JSON.parse(calls[0][2]).channel_safe, true);
    // An agent offered as connectors shows their slugs, as text.
    global.fetch = async (url, opts) => { calls.push([url, opts && opts.method, opts && opts.body]);
        return { ok: true, status: 200, json: async () => Object.assign({}, AGENT,
            { share_tools: true, offered_as: ['helpdesk_tools', '<b>x</b>'], channel_safe: true }) }; };
    byId('agent-channel-safe').checked = false;
    await editAgent(9);
    assert.strictEqual(byId('agent-offered-as').textContent,
        'Offered as connector: helpdesk_tools, <b>x</b>');
    assert.strictEqual(byId('agent-offered-as').querySelector('b'), null, 'a slug is text, never markup');
    assert.strictEqual(byId('agent-channel-safe').checked, true);
    // An untouched save sends channel_safe back, and neither share_tools nor offered_as.
    calls = [];
    await saveAgent();
    assert.strictEqual(JSON.parse(calls[0][2]).channel_safe, true);
    assert.ok(!('share_tools' in JSON.parse(calls[0][2])));
    assert.ok(!('offered_as' in JSON.parse(calls[0][2])));
    global.fetch = async (url, opts) => { calls.push([url, opts && opts.method, opts && opts.body]);
        return { ok: true, status: 200, json: async () => AGENT }; };
    await editAgent(9);
    assert.strictEqual(byId('agent-offered-as').textContent, 'Offered as connector: none');
    assert.strictEqual(byId('agent-channel-safe').checked, false);
    // An agent stored with chat_memory false loads off and sends false.
    global.fetch = async (url, opts) => { calls.push([url, opts && opts.method, opts && opts.body]);
        return { ok: true, status: 200, json: async () => Object.assign({}, AGENT, { chat_memory: false }) }; };
    await editAgent(9);
    assert.strictEqual(byId('agent-chat-memory').checked, false);
    calls = [];
    await saveAgent();
    assert.strictEqual(JSON.parse(calls[0][2]).chat_memory, false);
    global.fetch = async (url, opts) => { calls.push([url, opts && opts.method, opts && opts.body]);
        return { ok: true, status: 200, json: async () => AGENT }; };
    await editAgent(9);
    assert.strictEqual(byId('agent-chat-memory').checked, true);
    // ... and the changed value when the admin picks Basic.
    byId('agent-tier').value = 'basic';
    calls = [];
    await saveAgent();
    assert.strictEqual(JSON.parse(calls[0][2]).tier, 'basic');
    // An agent without the key (older server) loads as Basic.
    global.fetch = async () => ({ ok: true, status: 200,
        json: async () => Object.assign({}, AGENT, { tier: undefined }) });
    byId('agent-tier').value = 'advanced';
    await editAgent(9);
    assert.strictEqual(byId('agent-tier').value, 'basic');

    // 3. New agent: the select is reset and the POST sends basic.
    byId('agent-tier').value = 'advanced';
    byId('agent-offered-as').textContent = 'Offered as connector: stale';
    byId('agent-channel-safe').checked = true;
    await openAgentModal();
    assert.strictEqual(byId('agent-tier').value, 'basic');
    assert.strictEqual(byId('agent-offered-as').textContent, 'Offered as connector: none');
    assert.strictEqual(byId('agent-channel-safe').checked, false);
    assert.strictEqual(byId('agent-chat-memory').checked, true);
    byId('agent-name').value = 'new-one';
    calls = [];
    global.fetch = async (url, opts) => { calls.push([url, opts && opts.method, opts && opts.body]);
        return { ok: true, status: 200, json: async () => ({}) }; };
    await saveAgent();
    assert.deepStrictEqual(calls[0].slice(0, 2), ['/admin/api/agents', 'POST']);
    const sent = JSON.parse(calls[0][2]);
    assert.ok('tier' in sent);
    assert.strictEqual(sent.tier, 'basic');
    assert.ok(!('share_tools' in sent));
    assert.strictEqual(sent.channel_safe, false);
    assert.strictEqual(sent.chat_memory, true);

    // 4. The list row shows an "Advanced" tag only for an advanced agent.
    global.fetch = async () => ({ ok: true, json: async () => ([
        AGENT, Object.assign({}, AGENT, { id: 10, name: 'b', tier: 'basic', share_tools: true }),
        Object.assign({}, AGENT, { id: 11, name: 'c', tier: undefined }),
        Object.assign({}, AGENT, { id: 12, name: 'd', channel_safe: true }),
        Object.assign({}, AGENT, { id: 13, name: 'e', chat_memory: false }),
    ]) });
    await realLoadAgents();
    const rows = byId('agents-tbody').querySelectorAll('tr');
    assert.strictEqual(rows.length, 5);
    assert.strictEqual(rows[0].querySelectorAll('.tier-tag').length, 1);
    assert.strictEqual(rows[0].querySelector('.tier-tag').textContent, 'Advanced');
    assert.strictEqual(rows[1].querySelectorAll('.tier-tag').length, 0);
    assert.strictEqual(rows[2].querySelectorAll('.tier-tag').length, 0);
    // ... and a "Connector" tag only for an agent a connector offers (share_tools, derived).
    assert.strictEqual(rows[0].querySelectorAll('.share-tools-tag').length, 0);
    assert.strictEqual(rows[1].querySelector('.share-tools-tag').textContent, 'Connector');
    assert.strictEqual(rows[2].querySelectorAll('.share-tools-tag').length, 0);
    // ... and a "Channels" tag only for an agent with channel_safe true.
    assert.strictEqual(rows[0].querySelectorAll('.channel-safe-tag').length, 0);
    assert.strictEqual(rows[1].querySelectorAll('.channel-safe-tag').length, 0);
    assert.strictEqual(rows[2].querySelectorAll('.channel-safe-tag').length, 0);
    assert.strictEqual(rows[3].querySelector('.channel-safe-tag').textContent, 'Safe for channels');
    // ... and a "No memory" tag only for an agent with chat_memory false.
    for (let i = 0; i < 4; i++) assert.strictEqual(rows[i].querySelectorAll('.chat-memory-off-tag').length, 0);
    assert.strictEqual(rows[4].querySelector('.chat-memory-off-tag').textContent, 'No memory');
    console.log('tier field scenarios passed');
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, dir=ROOT) as f:
                f.write(tier_harness)
                tier_harness_path = f.name
            try:
                result = subprocess.run(
                    ["node", tier_harness_path], capture_output=True, text=True, timeout=30,
                )
                check(
                    "tier + offered_as + channel_safe + chat_memory fields: load, tags, save sends them (never share_tools), new agent sends basic / false",
                    result.returncode == 0 and "tier field scenarios passed" in result.stdout,
                    (result.stdout + result.stderr).strip()[:800],
                )
            finally:
                os.unlink(tier_harness_path)

    # Shutdown lifespan
    lifespan_incoming.append({"type": "lifespan.shutdown"})
    try:
        await asyncio.wait_for(lifespan_task, timeout=5)
    except asyncio.TimeoutError:
        lifespan_task.cancel()

    print(f"\n=== {PASSED} passed, {FAILED} failed ===")
    if FAILED:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
