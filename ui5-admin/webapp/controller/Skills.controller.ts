import JSONModel from "sap/ui/model/json/JSONModel";
import MessageBox from "sap/m/MessageBox";
import MessageToast from "sap/m/MessageToast";
import BaseController from "./BaseController";
import ErrorHandler from "../service/ErrorHandler";
import type Event from "sap/ui/base/Event";
import type ColumnListItem from "sap/m/ColumnListItem";
import type Control from "sap/ui/core/Control";
import type { Skill } from "../service/types";
import { usedBy, usedByShort, usedByTooltip } from "../model/skillUsage";

/**
 * @namespace com.agent.admin.controller
 */
export default class Skills extends BaseController {

    public onInit(): void {
        this.setModel(new JSONModel({ items: [] }), "skills");
        this.getRouter().getRoute("skills")?.attachPatternMatched(() => {
            void this.load();
        });
    }

    private load(): Promise<void> {
        return this.withBusy(async () => {
            // "Used by" is read from the agents list (the server has no
            // where-used route for skills); a failed read leaves the skills
            // listed and says so in that column only.
            const agents = this.getAdminService().listAgents().catch((): undefined => undefined);
            const skills = await this.run(
                this.getAdminService().listSkills(),
                "Could not load the skills."
            );
            if (skills) {
                const stored = await agents;
                const text = (key: string, args?: (string | number)[]): string => this.text(key, args);
                (this.getModel("skills") as JSONModel).setProperty("/items", skills.map((skill) => {
                    const names = usedBy(skill.name, stored);
                    return { ...skill, usedByText: usedByShort(names, text), usedByTooltip: usedByTooltip(names) };
                }));
            }
        });
    }

    public onCreate(): void {
        this.getRouter().navTo("skillDetail", { skillId: "new" });
    }

    public onOpen(event: Event): void {
        const skill = (event.getSource() as ColumnListItem)
            .getBindingContext("skills")?.getObject() as Skill;
        this.getRouter().navTo("skillDetail", { skillId: String(skill.id) });
    }

    public onDelete(event: Event): void {
        const skill = (event.getSource() as Control)
            .getBindingContext("skills")?.getObject() as Skill;

        MessageBox.confirm(this.text("deleteSkillConfirm", [skill.name]), {
            title: this.text("delete"),
            emphasizedAction: MessageBox.Action.OK,
            onClose: (action: string) => {
                if (action === MessageBox.Action.OK) {
                    void this.doDelete(skill);
                }
            }
        });
    }

    private async doDelete(skill: Skill): Promise<void> {
        let answer;
        try {
            answer = await this.getAdminService().deleteSkill(skill.id);
        } catch (error) {
            ErrorHandler.handle(error, `Could not delete the skill "${skill.name}".`);
            return;
        }
        // Deleted, but still part of the running agents: a box that stays.
        if (!this.warnIfNotLive(answer, "reloadFailedSkillDeleted")) {
            MessageToast.show(this.text("skillDeleted"));
        }
        void this.load();
    }

}
