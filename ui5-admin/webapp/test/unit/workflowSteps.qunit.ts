import { capText, collectBranches, collectSteps } from "com/agent/admin/model/workflowSteps";
import type { UiStep } from "com/agent/admin/model/workflowSteps";
import { emptyUiConfig } from "com/agent/admin/model/stepKinds";

function row(fields: Partial<UiStep>): UiStep {
    return {
        branch_key: null, position: 1, agent_name: "", instructions: "", fan_out: false,
        step_timeout_seconds: 600, kind: "agent", config: {}, agentOptions: [], branchOptions: [],
        ...fields
    };
}

QUnit.module("workflowSteps: the save payload of the workflow editor");

QUnit.test("positions count per group, blank branch rows are dropped", function (assert) {
    assert.deepEqual(
        collectBranches([
            { key: " billing ", description: "", position: 9 },
            { key: "  ", description: "abandoned", position: 1 },
            { key: "support", description: "Support", position: 3 }
        ]),
        [{ key: "billing", description: "", position: 1 }, { key: "support", description: "Support", position: 2 }]
    );
    const steps = collectSteps([
        row({ agent_name: "a", fan_out: true }),
        row({ branch_key: "billing", agent_name: "b" }),
        row({ agent_name: "c" }),
        row({ branch_key: "billing", agent_name: "d" })
    ]);
    assert.deepEqual(steps.map((s) => [s.branch_key, s.position]), [[null, 1], ["billing", 1], [null, 2], ["billing", 2]]);
});

QUnit.test("an approval step goes out with its title and expiry and no agent", function (assert) {
    const cfg = emptyUiConfig("approval");
    cfg.approval_title = "Send the reply?";
    cfg.approval_hours = 48;
    const [, approval] = collectSteps([
        row({ agent_name: "reader", fan_out: true }),
        row({ kind: "approval", agent_name: "left over", instructions: "left over", fan_out: true, cfg })
    ]);
    assert.deepEqual(approval, {
        branch_key: null, position: 2, agent_name: "", instructions: "", fan_out: false,
        step_timeout_seconds: 600, kind: "approval",
        config: { title: "Send the reply?", expires_after_hours: 48 }
    }, "what an agent step would carry is dropped; the fan-out flag too");
});

QUnit.test("the fan-out cap: a number, blank as none, a bad value stops a strict collection", function (assert) {
    assert.deepEqual(collectSteps([row({ fan_out: true, max_new_items_text: "25" })])[0].config, { max_new_items: 25 });
    assert.deepEqual(collectSteps([row({ fan_out: true, max_new_items_text: "" })])[0].config, {});
    assert.throws(
        () => collectSteps([row({ fan_out: true, max_new_items_text: "501" })], true, "cap!"),
        /^Error: 1\u0000cap!$/
    );
    assert.strictEqual(capText({ ...row({ fan_out: true }), config: { max_new_items: 7 } }), "7");
    assert.strictEqual(capText(row({ kind: "approval", fan_out: true, config: { max_new_items: 7 } })), "",
        "only an agent step carries a cap");
});
