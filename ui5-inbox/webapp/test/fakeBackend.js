/* Boots the app on the fake backend for test/fakeBackend.html (kept out of the
   page so that it carries no inline script). */
sap.ui.require([
    "com/agent/inbox/test/integration/FakeBackend",
    "sap/ui/core/ComponentContainer"
], function (FakeBackend, ComponentContainer) {
    "use strict";
    var fake = new FakeBackend();
    fake.reset();
    fake.install();
    // The app asks for backend/... relative to the page.
    new ComponentContainer({
        name: "com.agent.inbox", async: true, height: "100%",
        settings: { id: "agentinbox" }
    }).placeAt("content");
});
