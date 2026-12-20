/* Boots the app on the fake backend for test/fakeBackend.html (kept out of the
   page so that it carries no inline script). The fake is installed first, then
   ComponentSupport runs on the page's component div, as on index.html. */
sap.ui.require([
    "com/agent/inbox/test/integration/FakeBackend"
], function (FakeBackend) {
    "use strict";
    var fake = new FakeBackend();
    fake.reset();
    fake.install();
    // The app asks for backend/... relative to the page.
    sap.ui.require(["sap/ui/core/ComponentSupport"]);
});
