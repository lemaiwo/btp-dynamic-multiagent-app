/**
 * Which FlexibleColumnLayout layout a route gets. A desktop (two columns fit)
 * always shows the list and the detail side by side, the detail the larger
 * column: the semantic helper's two-column layout, TwoColumnsMidExpanded.
 * A phone (or a window where one column fits) shows the list alone and the
 * detail in full screen, with a way back.
 *
 * Layout names are `sap.f.LayoutType` values, as strings, so this stays pure.
 */

export type Route = "list" | "item";

export function isSingleColumn(phone: boolean, maxColumnsCount: number): boolean {
    return phone || maxColumnsCount < 2;
}

export function layoutFor(route: Route, single: boolean, twoColumns = "TwoColumnsMidExpanded"): string {
    if (single) {
        return route === "item" ? "MidColumnFullScreen" : "OneColumn";
    }
    return twoColumns;
}
