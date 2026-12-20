import JSONModel from "sap/ui/model/json/JSONModel";
import Device from "sap/ui/Device";
import MessageBox from "sap/m/MessageBox";
import FlexibleColumnLayoutSemanticHelper from "sap/f/FlexibleColumnLayoutSemanticHelper";
import { LayoutType } from "sap/f/library";
import type FlexibleColumnLayout from "sap/f/FlexibleColumnLayout";
import type UIComponent from "sap/ui/core/UIComponent";
import type { Router$BeforeRouteMatchedEvent } from "sap/ui/core/routing/Router";
import BaseController from "./BaseController";
import Poller from "../model/Poller";
import { isSingleColumn, layoutFor, type Route } from "../model/layout";
import type { InboxError } from "../service/InboxService";

/**
 * The shell: the FlexibleColumnLayout, its layout per route, the polling and
 * what a 401 or 403 means for the whole app.
 *
 * `appView>/layout` follows the route: on a desktop the list and the detail
 * side by side, the detail larger (the semantic helper's two-column layout,
 * TwoColumnsMidExpanded); on a phone, or where one column fits, the list
 * alone and the detail in full screen (`appView>/single` shows its back
 * button). Re-decided at every state change of the layout (its width known or changed).
 *
 * Polling (model/Poller): the list every 15 s while the page is visible, in
 * use (pointer or key input in the last 10 minutes, as the ui5-admin bell)
 * and no decision is sent; started after the first load; a chain stopped by
 * idleness starts again on the next input; stopped for good after a 401 or a
 * 403 of the list. A 401 is a "session expired" box with Reload; a 403 the role
 * strip on the list page (the store's `/forbidden`).
 *
 * @namespace com.agent.inbox.controller
 */
export default class App extends BaseController {

    /** The refresh interval; a static so a test could shorten it. */
    public static pollMs = 15000;

    /** No input for this long: the poll stops until the next input. */
    public static pollIdleMs = 600000;

    private helper?: FlexibleColumnLayoutSemanticHelper;
    private poller?: Poller;
    private route: Route = "list";
    private expiredShown = false;

    public onInit(): void {
        this.setModel(new JSONModel({ layout: LayoutType.TwoColumnsMidExpanded, single: Device.system.phone }), "appView");
        const fcl = this.fcl();
        this.helper = FlexibleColumnLayoutSemanticHelper.getInstanceFor(fcl, {
            maxColumnsCount: 2,
            defaultTwoColumnLayoutType: LayoutType.TwoColumnsMidExpanded
        });
        const router = this.getRouter();
        router.attachBeforeRouteMatched(this.onBeforeRouteMatched, this);
        // The component content is created asynchronously: on a deep link the
        // router may have matched before this controller existed.
        const info = router.getRouteInfoByHash(router.getHashChanger()?.getHash() ?? "");
        if (info) {
            this.applyRoute(info.name, info.arguments as { id?: string });
        }

        const store = this.store();
        store.onAuthError = (e) => this.onAuthError(e);
        this.poller = new Poller({
            visible: () => document.visibilityState !== "hidden",
            busy: () => store.getModel().getProperty("/sending") === true,
            tick: () => store.refresh(),
            now: () => Date.now(),
            setTimer: (fn, ms) => setTimeout(fn, ms),
            clearTimer: (id) => clearTimeout(id as ReturnType<typeof setTimeout>),
            onVisibilityChange: (fn) => {
                document.addEventListener("visibilitychange", fn);
                return () => document.removeEventListener("visibilitychange", fn);
            },
            onInput: (fn) => {
                // Capturing and passive: only the time of the input is noted,
                // and a control that stops the event must not hide it.
                const options = { capture: true, passive: true };
                document.addEventListener("pointerdown", fn, options);
                document.addEventListener("keydown", fn, options);
                return () => {
                    document.removeEventListener("pointerdown", fn, true);
                    document.removeEventListener("keydown", fn, true);
                };
            }
        }, App.pollMs, App.pollIdleMs);
        void store.refresh().then(() => this.poller?.start());
    }

    public onExit(): void {
        this.poller?.stop();
        // The component may be gone first (its router with it).
        (this.getOwnerComponent() as UIComponent | undefined)?.getRouter()?.detachBeforeRouteMatched(this.onBeforeRouteMatched, this);
    }

    /**
     * Every state change, the first one after rendering included (before it
     * the layout has no width): decide again. applyLayout sets the layout only
     * when it differs, so its own change does not loop.
     */
    public onStateChange(): void {
        this.applyLayout();
    }

    private onBeforeRouteMatched(event: Router$BeforeRouteMatchedEvent): void {
        this.applyRoute(event.getParameter("name") ?? "", event.getParameter("arguments") as { id?: string } | undefined);
    }

    private applyRoute(name: string, args?: { id?: string }): void {
        this.route = name === "item" ? "item" : "list";
        this.store().setSelected(this.route === "item" && args?.id ? args.id : null);
        this.applyLayout();
    }

    private fcl(): FlexibleColumnLayout {
        return this.byId("fcl") as FlexibleColumnLayout;
    }

    private applyLayout(): void {
        const rendered = !!this.fcl().getDomRef();
        // Before the first rendering the width is unknown: only the device decides then.
        const columns = rendered && this.helper ? this.helper.getCurrentUIState().maxColumnsCount ?? 2 : 2;
        const single = isSingleColumn(Device.system.phone, columns);
        const two = !single && this.helper ? this.helper.getNextUIState(1).layout : undefined;
        const model = this.getView()!.getModel("appView") as JSONModel;
        const layout = layoutFor(this.route, single, two ?? LayoutType.TwoColumnsMidExpanded);
        if (model.getProperty("/single") !== single) {
            model.setProperty("/single", single);
        }
        if (model.getProperty("/layout") !== layout) {
            model.setProperty("/layout", layout);
        }
    }

    private onAuthError(e: InboxError): void {
        this.poller?.stop();
        if (e.status !== 401 || this.expiredShown) {
            return;
        }
        this.expiredShown = true;
        const reload = this.text("reload");
        MessageBox.error(this.text("sessionExpired"), {
            title: this.text("sessionExpiredTitle"),
            actions: [reload, MessageBox.Action.CLOSE],
            onClose: (action: string) => {
                if (action === reload) {
                    App.reload();
                }
            }
        });
    }

    /** A static so a test never reloads its own page. */
    public static reload(): void {
        window.location.reload();
    }
}
