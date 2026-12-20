import Opa5 from "sap/ui/test/Opa5";
import Common from "./pages/Common";

// Registered here, the one entry point every journey loads through (as in
// ui5-ide and ui5-admin).
Opa5.extendConfig({
    arrangements: new Common(),
    actions: new Common(),
    assertions: new Common(),
    viewNamespace: "com.agent.inbox.view.",
    autoWait: true
});

import "./ListJourney";
import "./DecideJourney";
import "./MoreJourney";
