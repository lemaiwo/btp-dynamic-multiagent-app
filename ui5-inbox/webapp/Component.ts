import UIComponent from "sap/ui/core/UIComponent";
import Device from "sap/ui/Device";
import JSONModel from "sap/ui/model/json/JSONModel";
import InboxService from "./service/InboxService";
import InboxStore from "./model/InboxStore";

/**
 * @namespace com.agent.inbox
 */
export default class Component extends UIComponent {

    public static metadata = {
        manifest: "json",
        interfaces: ["sap.ui.core.IAsyncContentCreation"]
    };

    private service?: InboxService;
    private store?: InboxStore;

    /** The one InboxService of the app. */
    public getInboxService(): InboxService {
        this.service ??= new InboxService();
        return this.service;
    }

    /** The list state the list and the detail page share (the `inbox` model). */
    public getInboxStore(): InboxStore {
        this.store ??= new InboxStore(this.getInboxService());
        return this.store;
    }

    public init(): void {
        super.init();
        this.setModel(new JSONModel(Device), "device");
        this.setModel(this.getInboxStore().getModel(), "inbox");
        if (this.getManifestEntry("/sap.ui5/routing")) {
            this.getRouter().initialize();
        }
    }
}
