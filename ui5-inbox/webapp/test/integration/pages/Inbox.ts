import Opa5 from "sap/ui/test/Opa5";
import type UI5Element from "sap/ui/core/Element";
import Press from "sap/ui/test/actions/Press";
import EnterText from "sap/ui/test/actions/EnterText";
import PropertyStrictEquals from "sap/ui/test/matchers/PropertyStrictEquals";
import HashChanger from "sap/ui/core/routing/HashChanger";
import type Control from "sap/ui/core/Control";
import type List from "sap/m/List";
import type ObjectListItem from "sap/m/ObjectListItem";
import type ObjectStatus from "sap/m/ObjectStatus";
import type ObjectAttribute from "sap/m/ObjectAttribute";
import type SegmentedButton from "sap/m/SegmentedButton";
import type SearchField from "sap/m/SearchField";
import type Dialog from "sap/m/Dialog";
import type Button from "sap/m/Button";
import type Common from "./Common";

/** Steps shared by the journeys, as plain functions over the OPA instance. */

export const LIST = { viewName: "List" };
export const DETAIL = { viewName: "Detail" };
export const APP = { viewName: "App" };

export interface RowView { title: string; kind: string; status: string; where: string; when: string; selected: boolean }

export function rowOf(item: ObjectListItem): RowView {
    const attrs = item.getAttributes() as ObjectAttribute[];
    return {
        title: item.getTitle(),
        kind: (item.getFirstStatus() as ObjectStatus).getText(),
        status: (item.getSecondStatus() as ObjectStatus).getText(),
        where: attrs[0]?.getText() ?? "",
        when: attrs[1]?.getText() ?? "",
        selected: item.getSelected()
    };
}

/** Waits until the list shows exactly these titles, then hands the rows over. */
export function theListShows(opa: Common, titles: string[], check?: (rows: RowView[]) => void, message = ""): void {
    opa.waitFor({
        id: "itemList",
        ...LIST,
        check: function (found: UI5Element | UI5Element[]) {
            const list = found as unknown as List;
            const shown = (list.getItems() as ObjectListItem[]).map((i) => i.getTitle());
            return JSON.stringify(shown) === JSON.stringify(titles);
        },
        success: function (found: UI5Element | UI5Element[]) {
            const list = found as unknown as List;
            const rows = (list.getItems() as ObjectListItem[]).map(rowOf);
            Opa5.assert.deepEqual(rows.map((r) => r.title), titles, message || `the list shows ${titles.length} item(s)`);
            check?.(rows);
        },
        errorMessage: `The list does not show ${titles.join(", ")}`
    });
}

export function iSelect(opa: Common, title: string): void {
    opa.waitFor({
        controlType: "sap.m.ObjectListItem",
        ...LIST,
        matchers: new PropertyStrictEquals({ name: "title", value: title }),
        actions: new Press(),
        errorMessage: `No list item ${title}`
    });
}

export function theDetailShows(opa: Common, title: string): void {
    opa.waitFor({
        id: "detailTitle",
        ...DETAIL,
        matchers: new PropertyStrictEquals({ name: "text", value: title }),
        success: function () {
            Opa5.assert.ok(true, `the detail shows ${title}`);
        },
        errorMessage: `The detail does not show ${title}`
    });
}

export function theLayoutIs(opa: Common, layout: string): void {
    opa.waitFor({
        id: "fcl",
        ...APP,
        matchers: new PropertyStrictEquals({ name: "layout", value: layout }),
        success: function () {
            Opa5.assert.ok(true, `the layout is ${layout}`);
        },
        errorMessage: `The layout is not ${layout}`
    });
}

export function theHashIs(opa: Common, hash: string): void {
    opa.waitFor({
        check: function () {
            return HashChanger.getInstance().getHash() === hash;
        },
        success: function () {
            Opa5.assert.strictEqual(HashChanger.getInstance().getHash(), hash, `the hash is "${hash}"`);
        },
        errorMessage: `The hash is not "${hash}"`
    });
}

export function iType(opa: Common, id: "noteInput" | "answerInput", text: string): void {
    opa.waitFor({
        id,
        ...DETAIL,
        actions: new EnterText({ text, clearTextFirst: true, keepFocus: false }),
        errorMessage: `Cannot type into ${id}`
    });
}

export function iPress(opa: Common, id: string, view = DETAIL): void {
    opa.waitFor({
        id,
        ...view,
        actions: new Press(),
        errorMessage: `Cannot press ${id}`
    });
}

/** Drives the tab the OPA convention's way: set the key, fire the event. */
export function iShowTab(opa: Common, key: "waiting" | "decided"): void {
    opa.waitFor({
        id: "tabs",
        ...LIST,
        success: function (found: UI5Element | UI5Element[]) {
            const tabs = found as unknown as SegmentedButton;
            tabs.setSelectedKey(key);
            tabs.fireSelectionChange({ item: tabs.getItems().find((i) => i.getKey() === key) });
        }
    });
}

export function iSearch(opa: Common, query: string): void {
    opa.waitFor({
        id: "search",
        ...LIST,
        success: function (found: UI5Element | UI5Element[]) {
            const field = found as unknown as SearchField;
            field.setValue(query);
            field.fireLiveChange({ newValue: query });
        }
    });
}

export function theFieldIs(opa: Common, id: string, prop: string, value: unknown, message: string): void {
    opa.waitFor({
        id,
        ...DETAIL,
        visible: false,
        matchers: new PropertyStrictEquals({ name: prop, value }),
        success: function () {
            Opa5.assert.ok(true, message);
        },
        errorMessage: `${id}.${prop} is not ${String(value)}`
    });
}

export function theControlIsVisible(opa: Common, id: string, visible: boolean, view = DETAIL): void {
    opa.waitFor({
        id,
        ...view,
        visible: false,
        check: function (found: UI5Element | UI5Element[]) {
            const control = found as unknown as Control;
            return control.getVisible() === visible && (!visible || control.getDomRef() !== null);
        },
        success: function () {
            Opa5.assert.ok(true, `${id} is ${visible ? "shown" : "hidden"}`);
        },
        errorMessage: `${id} is not ${visible ? "shown" : "hidden"}`
    });
}

/** The open message box shows `text`; it is closed with the button `close`. */
export function theMessageBoxSays(opa: Common, text: string, close = "Close"): void {
    opa.waitFor({
        searchOpenDialogs: true,
        controlType: "sap.m.Dialog",
        check: function (found: UI5Element | UI5Element[]) {
            const dialogs = found as unknown as Dialog[];
            return dialogs.some((d) => d.getContent().some((c) => (c as unknown as { getText?(): string }).getText?.() === text));
        },
        success: function () {
            Opa5.assert.ok(true, `a message box says "${text}"`);
        },
        errorMessage: `No message box says "${text}"`
    });
    opa.waitFor({
        searchOpenDialogs: true,
        controlType: "sap.m.Button",
        matchers: new PropertyStrictEquals({ name: "text", value: close }),
        actions: new Press(),
        errorMessage: `The message box has no ${close} button`
    });
}

export function theButtonsAre(opa: Common, ids: string[], enabled: boolean): void {
    ids.forEach((id) => {
        opa.waitFor({
            id,
            ...DETAIL,
            autoWait: false,
            enabled: false,
            check: function (found: UI5Element | UI5Element[]) {
                const button = found as unknown as Button;
                return button.getEnabled() === enabled;
            },
            success: function () {
                Opa5.assert.ok(true, `${id} is ${enabled ? "enabled" : "disabled"}`);
            },
            errorMessage: `${id} is not ${enabled ? "enabled" : "disabled"}`
        });
    });
}
