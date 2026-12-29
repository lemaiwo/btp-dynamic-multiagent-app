import { MAX_IMPORT_FILE_BYTES, readImportFile } from "com/agent/admin/model/importFile";

function fileOf(text: string, size = text.length): { size: number; text(): Promise<string>; reads: number } {
    const file = {
        size,
        reads: 0,
        text(): Promise<string> {
            file.reads += 1;
            return Promise.resolve(text);
        }
    };
    return file;
}

QUnit.module("importFile: a configuration file read in the browser");

QUnit.test("the limit is 5 MB", function (assert) {
    assert.strictEqual(MAX_IMPORT_FILE_BYTES, 5 * 1024 * 1024);
});

QUnit.test("a file within the limit answers its text as it is", async function (assert) {
    const file = fileOf("{\"agents\": []}\n");
    assert.deepEqual(await readImportFile(file), { text: "{\"agents\": []}\n" });
    assert.strictEqual(file.reads, 1);
});

QUnit.test("a file of exactly the limit is read", async function (assert) {
    const file = fileOf("{}", MAX_IMPORT_FILE_BYTES);
    assert.deepEqual(await readImportFile(file), { text: "{}" });
});

QUnit.test("a larger file is refused unread", async function (assert) {
    const file = fileOf("{}", MAX_IMPORT_FILE_BYTES + 1);
    assert.deepEqual(await readImportFile(file), { error: "importFileTooLarge" });
    assert.strictEqual(file.reads, 0, "not read");
});

QUnit.test("a file that cannot be read is refused", async function (assert) {
    const file = { size: 10, text: (): Promise<string> => Promise.reject(new Error("gone")) };
    assert.deepEqual(await readImportFile(file), { error: "importFileUnreadable" });
});

QUnit.test("a file whose size cannot be read is refused unread", async function (assert) {
    const file = fileOf("{}", Number.NaN);
    assert.deepEqual(await readImportFile(file), { error: "importFileUnreadable" });
    assert.strictEqual(file.reads, 0);
});

QUnit.test("the text is not judged here: not JSON is the Import button's refusal", async function (assert) {
    assert.deepEqual(await readImportFile(fileOf("not json")), { text: "not json" });
});
