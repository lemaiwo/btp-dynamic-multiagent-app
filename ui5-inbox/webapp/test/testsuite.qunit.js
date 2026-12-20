sap.ui.define(function () {
    "use strict";
    return {
        name: "Inbox",
        defaults: {
            page: "ui5://test-resources/com/agent/inbox/Test.qunit.html?testsuite={suite}&test={name}",
            qunit: { version: 2 },
            ui5: { theme: "sap_horizon", language: "EN" },
            loader: { paths: { "com/agent/inbox": "../" } }
        },
        tests: {
            "unit/unitTests": { title: "Unit: scaffold" },
            "unit/inbox": { title: "Unit: inbox (wording, checks)" },
            "unit/when": { title: "Unit: when" },
            "unit/layout": { title: "Unit: layout" },
            "unit/Poller": { title: "Unit: Poller" },
            "unit/InboxService": { title: "Unit: InboxService" },
            "unit/InboxStore": { title: "Unit: InboxStore" },
            "unit/FakeBackend": { title: "Unit: FakeBackend (the server's decision refusals)" },
            "integration/opaTests": { title: "Integration: OPA5 journeys" }
        }
    };
});
