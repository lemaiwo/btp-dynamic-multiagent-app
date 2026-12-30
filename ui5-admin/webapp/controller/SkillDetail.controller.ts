import JSONModel from "sap/ui/model/json/JSONModel";
import MessageToast from "sap/m/MessageToast";
import { ValueState } from "sap/ui/core/library";
import BaseController from "./BaseController";
import ErrorHandler from "../service/ErrorHandler";
import { AdminError } from "../service/AdminService";
import type { Route$PatternMatchedEvent } from "sap/ui/core/routing/Route";
import type { SkillInput } from "../service/types";
import { usedBy, usedByFull } from "../model/skillUsage";

const EMPTY: SkillInput = { name: "", description: "", content: "" };

/**
 * @namespace com.agent.admin.controller
 */
export default class SkillDetail extends BaseController {

    private skillId?: number;

    public onInit(): void {
        this.setModel(new JSONModel({ title: "", data: { ...EMPTY }, errors: {}, usedBy: "" }), "skill");
        this.getRouter().getRoute("skillDetail")?.attachPatternMatched((event: Route$PatternMatchedEvent) => {
            const id = (event.getParameter("arguments") as { skillId: string }).skillId;
            void this.load(id);
        });
    }

    private load(id: string): Promise<void> {
        return this.withBusy(async () => {
            const model = this.getModel("skill") as JSONModel;
            model.setProperty("/errors", {});
            model.setProperty("/usedBy", "");

            if (id === "new") {
                this.skillId = undefined;
                model.setProperty("/data", { ...EMPTY });
                model.setProperty("/title", this.text("newSkill"));
                return;
            }

            this.skillId = Number(id);
            // "Used by" from the agents list (no where-used route for skills);
            // a failed read says so on that line only.
            const agents = this.getAdminService().listAgents().catch((): undefined => undefined);
            const skill = await this.run(
                this.getAdminService().getSkill(this.skillId),
                "Could not load the skill."
            );
            if (skill) {
                model.setProperty("/data", {
                    name: skill.name,
                    description: skill.description,
                    content: skill.content
                });
                model.setProperty("/title", skill.name);
                model.setProperty("/usedBy", usedByFull(usedBy(skill.name, await agents),
                    (key, args) => this.text(key, args)));
            }
        });
    }

    public async onSave(): Promise<void> {
        const model = this.getModel("skill") as JSONModel;
        model.setProperty("/errors", {});
        const data = model.getProperty("/data") as SkillInput;

        try {
            const saved = await this.getAdminService().upsertSkill(data, this.skillId);
            // Saved, but the running agents keep the old text: a box that stays.
            if (!this.warnIfNotLive(saved, "reloadFailedSkillSaved")) {
                MessageToast.show(this.text("skillSaved"));
            }
            this.skillId = saved.id;
            model.setProperty("/title", saved.name);
            this.getRouter().navTo("skills");
        } catch (error) {
            if (error instanceof AdminError && Object.keys(error.fieldErrors).length > 0) {
                this.applyFieldErrors(error.fieldErrors);
                return;
            }
            ErrorHandler.handle(error, "Could not save the skill.");
        }
    }

    /** Attaches server-side 422 messages to the matching form controls. */
    private applyFieldErrors(fieldErrors: Record<string, string>): void {
        const model = this.getModel("skill") as JSONModel;
        const errors: Record<string, string> = {};
        ["name", "description", "content"].forEach((field) => {
            const message = fieldErrors[field];
            if (message) {
                errors[field] = message;
                errors[`${field}State`] = ValueState.Error;
            }
        });
        model.setProperty("/errors", errors);
    }

    public onBack(): void {
        this.getRouter().navTo("skills");
    }

}
