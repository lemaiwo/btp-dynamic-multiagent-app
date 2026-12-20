import Opa5 from "sap/ui/test/Opa5";
import ElementRegistry from "sap/ui/core/ElementRegistry";
import Device from "sap/ui/Device";
import type Dialog from "sap/m/Dialog";
import FakeBackend from "../FakeBackend";
import App from "com/agent/inbox/controller/App.controller";

export const backend = new FakeBackend();

const POLL_MS = App.pollMs;

/**
 * Shared arrangements. reset()/install() run as a queued step, not inline:
 * every Given/When/Then call only enqueues work on OPA5's queue (as in
 * ui5-ide's and ui5-admin's pages/Common.ts).
 */
export default class Common extends Opa5 {

    /**
     * Starts the component on `hash` with a fresh fake backend. `phone` makes
     * the device a phone for this run (the layout reads Device.system.phone);
     * `pollMs` shortens the refresh interval.
     */
    public iStartTheApp(hash = "", options: { setup?: (fake: FakeBackend) => void; phone?: boolean; pollMs?: number } = {}): void {
        this.waitFor({
            success: function () {
                backend.reset();
                options.setup?.(backend);
                backend.install();
                (Device.system as { phone: boolean }).phone = options.phone === true;
                App.pollMs = options.pollMs ?? 600000;
            }
        });
        this.iStartMyUIComponent({
            componentConfig: { name: "com.agent.inbox", async: true },
            hash
        });
    }

    public iStopTheApp(): void {
        // A dialog left open keeps its block layer and makes the next journey's
        // controls "not interactable"; destroy, not close.
        this.waitFor({
            success: function () {
                ElementRegistry.filter(function (element) {
                    return element.isA("sap.m.Dialog");
                }).forEach(function (element) {
                    (element as Dialog).destroy();
                });
            }
        });
        this.iTeardownMyUIComponent();
        this.waitFor({
            success: function () {
                backend.restore();
                (Device.system as { phone: boolean }).phone = false;
                App.pollMs = POLL_MS;
            }
        });
    }
}
