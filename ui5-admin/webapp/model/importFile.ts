/**
 * A configuration file picked in the import dialog, read in the browser.
 *
 * The file's text goes into the dialog's text area as it is; whether it is
 * JSON, a bundle and what it opens is judged by the Import button, exactly
 * as for pasted text. Nothing is sent from here.
 */

/** The largest file read. The import route sets no size of its own, so this
 *  is the admin UI's limit; the text `importFileTooLarge` states it. */
export const MAX_IMPORT_FILE_BYTES = 5 * 1024 * 1024;

/** What the reader needs of a picked file (a `File` has both). */
export interface PickedFile {
    size: number;
    text(): Promise<string>;
}

/** The text of the file, or the i18n key of the fixed refusal. */
export type FileRead = { text: string } | { error: "importFileTooLarge" | "importFileUnreadable" };

/** Reads the file; one that is too large, or of no readable size, is refused unread. */
export async function readImportFile(file: PickedFile, maxBytes = MAX_IMPORT_FILE_BYTES): Promise<FileRead> {
    if (typeof file.size !== "number" || !Number.isFinite(file.size) || file.size < 0) {
        return { error: "importFileUnreadable" };
    }
    if (file.size > maxBytes) {
        return { error: "importFileTooLarge" };
    }
    try {
        const text = await file.text();
        return typeof text === "string" ? { text } : { error: "importFileUnreadable" };
    } catch {
        return { error: "importFileUnreadable" };
    }
}
