import JSONModel from "sap/ui/model/json/JSONModel";
import MessageToast from "sap/m/MessageToast";
import MessageBox from "sap/m/MessageBox";
import type TextArea from "sap/m/TextArea";
import type { Route$PatternMatchedEvent } from "sap/ui/core/routing/Route";
import BaseController from "./BaseController";
import { InboxError } from "../service/InboxService";
import {
    checkAnswer, checkNote, contextOf, decisionBody, decisionFailure, doneKey, nextSelection,
    type Decision, type InboxItemDetail
} from "../model/inbox";

interface DetailState {
    item: InboxItemDetail | null;
    loading: boolean;
    error: string;
    formError: string;
    note: string;
    answer: string;
    noteState: string;
    noteStateText: string;
    answerState: string;
    answerStateText: string;
    sending: boolean;
    isInput: boolean;
    waiting: boolean;
    context: string;
}

const EMPTY: DetailState = {
    item: null, loading: false, error: "", formError: "", note: "", answer: "", noteState: "None",
    noteStateText: "", answerState: "None", answerStateText: "", sending: false, isInput: false,
    waiting: false, context: ""
};

/**
 * The mid column: one item, read from `GET items/{id}`, and its decision.
 *
 * A waiting approval has Approve / Reject, a waiting input Send answer /
 * Decline (the answer trimmed first), a decided item is read-only. The note
 * and the answer are checked by the server's rules before anything is sent
 * (model/inbox), the refusal shown at the field. While a decision is sent the
 * buttons are disabled and the poller skips its beat (`inbox>/sending`).
 *
 * After a decision: a toast, the list refreshed and the item that took the
 * decided one's place selected, or the empty "Select an item" page. A 409 or
 * 404 is a message box with the server's text, then the list and the item
 * are read again (a decided item shows read-only). A 422 goes to the field it
 * names; anything else (a 403 of the backend's origin check, a 413, a 5xx)
 * goes to the strip under the form with the server's text (model/inbox
 * `decisionFailure`). Only a 401 goes to the store (the session box).
 *
 * The next item comes from the rows the list shows (a search hides some).
 *
 * The same item matched again while it is open (a list refresh) keeps what
 * was typed. Once the detail was closed (the list route), pressing the item
 * again reads it again: it may have been decided elsewhere.
 *
 * @namespace com.agent.inbox.controller
 */
export default class Detail extends BaseController {

    private currentId: string | null = null;
    private seq = 0;

    public onInit(): void {
        this.setModel(new JSONModel({ ...EMPTY }), "detail");
        this.getRouter().getRoute("item")?.attachPatternMatched(this.onItemMatched, this);
        this.getRouter().getRoute("list")?.attachPatternMatched(this.onListMatched, this);
    }

    /** The detail was closed (Close, Back, the browser's back): forget the item. */
    private onListMatched(): void {
        this.currentId = null;
        this.seq++;
    }

    private model(): JSONModel {
        return this.getView()!.getModel("detail") as JSONModel;
    }

    private onItemMatched(event: Route$PatternMatchedEvent): void {
        const id = (event.getParameter("arguments") as { id: string }).id;
        if (id === this.currentId && this.model().getProperty("/item")) {
            return;
        }
        this.currentId = id;
        this.model().setData({ ...EMPTY });
        void this.load(id, true);
    }

    private async load(id: string, fromRoute: boolean): Promise<void> {
        const seq = ++this.seq;
        const model = this.model();
        model.setProperty("/loading", true);
        model.setProperty("/error", "");
        try {
            const item = await this.service().getItem(id);
            if (seq !== this.seq) {
                return;
            }
            this.show(item);
            // A deep link to a decided item: show the tab it is in.
            const store = this.store();
            if (fromRoute && item.status !== "waiting" && store.getModel().getProperty("/tab") === "waiting") {
                void store.setTab("decided");
            }
        } catch (e) {
            if (seq !== this.seq || this.store().handleAuth(e)) {
                return;
            }
            model.setProperty("/item", null);
            model.setProperty("/waiting", false);
            model.setProperty("/error",
                e instanceof InboxError && e.status === 404 && e.detail ? e.detail : this.text("itemFailed"));
        } finally {
            if (seq === this.seq) {
                model.setProperty("/loading", false);
            }
        }
    }

    private show(item: InboxItemDetail): void {
        const model = this.model();
        model.setProperty("/item", item);
        model.setProperty("/isInput", item.kind === "input");
        model.setProperty("/waiting", item.status === "waiting");
        model.setProperty("/context", contextOf(item));
    }

    public onClose(): void {
        this.getRouter().navTo("list");
    }

    public onNoteChange(): void {
        this.setField("note", "");
    }

    public onAnswerChange(): void {
        this.setField("answer", "");
    }

    public onApprove(): void {
        void this.decide("approve");
    }

    public onReject(): void {
        void this.decide("reject");
    }

    public onAnswer(): void {
        void this.decide("answer");
    }

    public onDecline(): void {
        void this.decide("reject");
    }

    private setField(field: "note" | "answer", text: string): void {
        const model = this.model();
        model.setProperty(`/${field}State`, text ? "Error" : "None");
        model.setProperty(`/${field}StateText`, text);
    }

    private setSending(sending: boolean): void {
        this.model().setProperty("/sending", sending);
        this.store().getModel().setProperty("/sending", sending);
    }

    private async decide(decision: Decision): Promise<void> {
        const model = this.model();
        const item = model.getProperty("/item") as InboxItemDetail | null;
        if (!item || model.getProperty("/sending")) {
            return;
        }
        model.setProperty("/formError", "");
        const note = model.getProperty("/note") as string;
        const answer = model.getProperty("/answer") as string;
        const noteKey = checkNote(note);
        const answerKey = decision === "answer" ? checkAnswer(answer) : "";
        this.setField("note", noteKey ? this.text(noteKey) : "");
        this.setField("answer", answerKey ? this.text(answerKey) : "");
        if (noteKey || answerKey) {
            (this.byId(answerKey ? "answerInput" : "noteInput") as TextArea).focus();
            return;
        }
        const store = this.store();
        const before = store.shownIds();
        this.setSending(true);
        try {
            await this.service().decide(item.id, decisionBody(decision, { note, answer }));
            MessageToast.show(this.text(doneKey(decision, item.kind)));
            await store.refresh();
            const next = store.getModel().getProperty("/tab") === "waiting"
                ? nextSelection(before, item.id, store.shownIds()) : null;
            this.currentId = null;
            if (next) {
                this.getRouter().navTo("item", { id: next });
            } else {
                this.getRouter().navTo("list");
            }
        } catch (e) {
            this.refused(e, item.id);
        } finally {
            this.setSending(false);
        }
    }

    private refused(e: unknown, id: string): void {
        const err = e instanceof InboxError ? e : new InboxError(0, "");
        const failure = decisionFailure(err.status, err.detail);
        switch (failure.action) {
            case "session":
                this.store().handleAuth(err);
                return;
            case "reread":
                // Decided elsewhere, expired or gone: say so, then show it as it is now.
                MessageBox.error(failure.text || this.text("sendFailed"), { title: this.text("decisionRefusedTitle") });
                void this.store().refresh();
                void this.load(id, false);
                return;
            case "field":
                this.setField(failure.field, failure.text);
                return;
            default:
                this.model().setProperty("/formError", failure.text || this.text("sendFailed"));
        }
    }
}
