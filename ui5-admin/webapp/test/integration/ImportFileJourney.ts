import opaTest from "sap/ui/test/opaQunit";
import Opa5 from "sap/ui/test/Opa5";
import Press from "sap/ui/test/actions/Press";
import type Button from "sap/m/Button";
import type Dialog from "sap/m/Dialog";
import type MessageStrip from "sap/m/MessageStrip";
import type Text from "sap/m/Text";
import type TextArea from "sap/m/TextArea";
import type UI5Element from "sap/ui/core/Element";
import type View from "sap/ui/core/mvc/View";
import Common, { backend } from "./pages/Common";

Opa5.extendConfig({ viewNamespace: "com.agent.admin.view.", autoWait: true });

QUnit.module("Import from a file journey");

/** What the journey hands the dialog in place of a file the browser picked
 *  (a native file dialog cannot be driven). */
interface FakeFile {
    name: string;
    size: number;
    text(): Promise<string>;
}

interface ReadsFiles {
    readImportFile(file: FakeFile): Promise<void>;
}

function fileOf(name: string, text: string, size = text.length): FakeFile {
    return { name, size, text: () => Promise.resolve(text) };
}

/** Hands `file` to the Settings page as if it had been picked with "Choose file…".
 *  `whileReading`: the button is disabled by a read in flight, and the file
 *  goes to the handler all the same (the handler's own guard is tested). */
function iPickAFile(When: Common, file: FakeFile, whileReading = false): void {
    When.waitFor({
        id: "importChooseFile",
        viewName: "Settings",
        searchOpenDialogs: true,
        enabled: !whileReading,
        success: function (element: UI5Element) {
            if (whileReading) {
                Opa5.assert.notOk((element as Button).getEnabled(), "Choose file is disabled while a file is read");
            }
            let parent = element.getParent();
            while (parent && typeof (parent as unknown as View).getController !== "function") {
                parent = parent.getParent();
            }
            void ((parent as unknown as View).getController() as unknown as ReadsFiles).readImportFile(file);
        }
    });
}

function iOpenTheImport(Given: Common, When: Common): void {
    Given.iStartTheApp("settings");
    When.waitFor({ id: "importButton", viewName: "Settings", actions: new Press() });
}

opaTest("a picked file fills the text area and imports like pasted text", function (Given: Common, When: Common, Then: Common) {
    iOpenTheImport(Given, When);

    Then.waitFor({
        id: "importChooseFile",
        viewName: "Settings",
        searchOpenDialogs: true,
        success: function () {
            Opa5.assert.ok(true, "the dialog offers Choose file");
        }
    });

    const bundle = "{\"agents\":[],\"skills\":[]}";
    iPickAFile(When, fileOf("agents.config.json", bundle));

    Then.waitFor({
        id: "importJson",
        viewName: "Settings",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) { return (element as TextArea).getValue() !== ""; },
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as TextArea).getValue(), bundle, "the file's text, as it is");
            Opa5.assert.strictEqual(backend.countRequests("POST import"), 0, "nothing sent by the pick");
        }
    });
    Then.waitFor({
        id: "importFileName",
        viewName: "Settings",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as Text).getText(false),
                "Read from agents.config.json. Check it below, then import.", "the dialog names the file");
        }
    });

    When.waitFor({ id: "importConfirm", viewName: "Settings", searchOpenDialogs: true, actions: new Press() });
    Then.waitFor({
        id: "importDialog",
        viewName: "Settings",
        visible: false,
        matchers: function (element: UI5Element) { return !(element as Dialog).isOpen(); },
        success: function () {
            Opa5.assert.strictEqual(backend.countRequests("POST import"), 1, "the Import button sent it");
        },
        errorMessage: "The import dialog did not close after importing the file"
    });

    Then.iStopTheApp();
});

opaTest("a file over 5 MB is refused unread, the text stays and nothing is sent", function (Given: Common, When: Common, Then: Common) {
    iOpenTheImport(Given, When);

    let reads = 0;
    iPickAFile(When, {
        name: "huge.json",
        size: 5 * 1024 * 1024 + 1,
        text: () => { reads += 1; return Promise.resolve("{}"); }
    });

    Then.waitFor({
        id: "importFileError",
        viewName: "Settings",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as MessageStrip).getText(), "The file is larger than 5 MB: it is not read.");
            Opa5.assert.strictEqual(reads, 0, "the file was not read");
            Opa5.assert.strictEqual(backend.countRequests("POST import"), 0, "nothing sent");
        },
        errorMessage: "No refusal of the large file in the dialog"
    });
    Then.waitFor({
        id: "importJson",
        viewName: "Settings",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as TextArea).getValue(), "", "the text area is untouched");
        }
    });

    Then.iStopTheApp();
});

opaTest("a file that cannot be read shows a fixed text; a good file afterwards clears it", function (Given: Common, When: Common, Then: Common) {
    iOpenTheImport(Given, When);

    iPickAFile(When, { name: "broken.json", size: 10, text: () => Promise.reject(new Error("gone")) });
    Then.waitFor({
        id: "importFileError",
        viewName: "Settings",
        searchOpenDialogs: true,
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as MessageStrip).getText(), "The file could not be read.");
        },
        errorMessage: "No refusal of the unreadable file in the dialog"
    });

    iPickAFile(When, fileOf("good.json", "{\"agents\":[]}"));
    Then.waitFor({
        id: "importJson",
        viewName: "Settings",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) { return (element as TextArea).getValue() !== ""; },
        success: function (element: UI5Element) {
            const strip = element.getModel("import")?.getProperty("/fileError") as string;
            Opa5.assert.strictEqual(strip, "", "the refusal is gone");
            Opa5.assert.strictEqual((element as TextArea).getValue(), "{\"agents\":[]}");
        }
    });

    When.waitFor({ id: "importCancel", viewName: "Settings", searchOpenDialogs: true, actions: new Press() });
    Then.iStopTheApp();
});

opaTest("a file that is not JSON goes through the Import button's own refusal", function (Given: Common, When: Common, Then: Common) {
    iOpenTheImport(Given, When);

    iPickAFile(When, fileOf("notes.json", "not json"));
    When.waitFor({
        id: "importJson",
        viewName: "Settings",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) { return (element as TextArea).getValue() === "not json"; },
        success: function () { /* the text is in */ }
    });
    When.waitFor({ id: "importConfirm", viewName: "Settings", searchOpenDialogs: true, actions: new Press() });

    Then.waitFor({
        controlType: "sap.m.Dialog",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) { return (element as Dialog).getTitle() === "Error"; },
        success: function () {
            Opa5.assert.strictEqual(backend.countRequests("POST import"), 0, "nothing sent");
        },
        errorMessage: "No error box for a file that is not JSON"
    });

    Then.iStopTheApp();
});

/** A file whose `text()` stays pending until the journey calls `finish`;
 *  `reads` counts the calls of `text()`. */
interface HeldFile extends FakeFile {
    reads: number;
    finish(text: string): void;
}

function heldFile(name: string): HeldFile {
    let release: (text: string) => void = () => undefined;
    const pending = new Promise<string>((resolve) => { release = resolve; });
    const file: HeldFile = {
        name,
        size: 10,
        reads: 0,
        text: () => { file.reads += 1; return pending; },
        finish: (text: string) => { release(text); }
    };
    return file;
}

/** Runs `step` in the OPA queue, after what was queued before it. */
function meanwhile(When: Common, step: () => void): void {
    When.waitFor({ success: step });
}

opaTest("a second pick while a file is still being read is ignored", function (Given: Common, When: Common, Then: Common) {
    iOpenTheImport(Given, When);

    const first = heldFile("first.json");
    const second = heldFile("second.json");
    iPickAFile(When, first);
    iPickAFile(When, second, true);
    meanwhile(When, () => { first.finish("{\"agents\":[]}"); });

    Then.waitFor({
        id: "importJson",
        viewName: "Settings",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) { return (element as TextArea).getValue() !== ""; },
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as TextArea).getValue(), "{\"agents\":[]}", "the first file's text");
            Opa5.assert.strictEqual(second.reads, 0, "the second file was not read");
            Opa5.assert.strictEqual(element.getModel("import")?.getProperty("/fileName"),
                "Read from first.json. Check it below, then import.", "the dialog names the first file");
            Opa5.assert.strictEqual(element.getModel("import")?.getProperty("/readingFile"), false, "the read is over");
        },
        errorMessage: "The first file's text did not arrive"
    });

    When.waitFor({ id: "importCancel", viewName: "Settings", searchOpenDialogs: true, actions: new Press() });
    Then.iStopTheApp();
});

opaTest("a read that ends after the dialog was closed and opened again does not reach the new dialog", function (Given: Common, When: Common, Then: Common) {
    iOpenTheImport(Given, When);

    const late = heldFile("late.json");
    iPickAFile(When, late);
    When.waitFor({ id: "importCancel", viewName: "Settings", searchOpenDialogs: true, actions: new Press() });
    Then.waitFor({
        id: "importDialog",
        viewName: "Settings",
        visible: false,
        matchers: function (element: UI5Element) { return !(element as Dialog).isOpen(); },
        success: function () { Opa5.assert.ok(true, "the dialog is closed"); },
        errorMessage: "The import dialog did not close"
    });
    When.waitFor({ id: "importButton", viewName: "Settings", actions: new Press() });
    Then.waitFor({
        id: "importDialog",
        viewName: "Settings",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) { return (element as Dialog).isOpen(); },
        success: function () { Opa5.assert.strictEqual(late.reads, 1, "the first dialog's read is still pending"); },
        errorMessage: "The import dialog did not open again"
    });

    meanwhile(When, () => { late.finish("{\"agents\":[\"late\"]}"); });

    // A few polls later (the read's promises have settled by then): still empty.
    let polls = 0;
    Then.waitFor({
        id: "importJson",
        viewName: "Settings",
        searchOpenDialogs: true,
        check: function () { polls += 1; return polls > 3; },
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as TextArea).getValue(), "", "the late text is dropped");
            Opa5.assert.strictEqual(element.getModel("import")?.getProperty("/fileName"), "", "no file named");
            Opa5.assert.strictEqual(element.getModel("import")?.getProperty("/readingFile"), false,
                "the new dialog is not reading");
        }
    });

    // The new dialog still takes a file of its own.
    iPickAFile(When, fileOf("next.json", "{\"skills\":[]}"));
    Then.waitFor({
        id: "importJson",
        viewName: "Settings",
        searchOpenDialogs: true,
        matchers: function (element: UI5Element) { return (element as TextArea).getValue() !== ""; },
        success: function (element: UI5Element) {
            Opa5.assert.strictEqual((element as TextArea).getValue(), "{\"skills\":[]}", "the new pick is read");
        }
    });

    When.waitFor({ id: "importCancel", viewName: "Settings", searchOpenDialogs: true, actions: new Press() });
    Then.iStopTheApp();
});
