import type {
    ImportResult,
    Agent, AgentInput, AgentSaved, AgentWhereUsed, AdminConfig, CredentialHealth, CredentialStatus, ImportPayload,
    JobRun, JobRunDetail, ModelInfo, NotificationList, ODataDestinationList, ODataDuplicateRequest, ODataMetadataPreview,
    ODataMetadataRequest, ODataService, ODataServiceInput, ODataServiceSummary, ODataServiceUpdate, ODataTestResult,
    OrchestratorInfo, OrchestratorSaved, ReloadOutcome, ReloadResult, Skill, SkillInput, SkillSaved, WhoAmI,
    Workflow, WorkflowDetail, WorkflowInput, WorkflowRun, WorkflowRunDetail
} from "./types";
import type {
    DataEdge, DataEdgeInput, DataGraph, DataHintsUpdate, DataNode, DataRebuildResult, DataSearchResult, DataSourceDetail,
    DataSourceKind, DataSourceSummary, EmbeddingDeployResult, EmbeddingSetting, EmbeddingsRunStarted, EmbeddingsStatus
} from "./dataCatalogTypes";
import type {
    InaDescribeResult, InaQuery, InaQueryInput, InaQuerySummary, InaQueryUpdate, InaTestResult
} from "./inaTypes";
import type {
    ConnectorCreate, ConnectorDetail, ConnectorSaved, ConnectorSummary, ConnectorTypeInfo, ConnectorUpdate
} from "./connectorTypes";
import type {
    ModelProviderName, ModelProviderSave, ModelProviderTestResult, ModelProvidersSaved, ModelProvidersStatus
} from "./modelProviderTypes";
import type { CostMonths, ModelPrices, ModelPricesSave } from "./costTypes";
import type {
    WorkflowApproval, WorkflowApprovalDecisionBody, WorkflowApprovalFilter
} from "./workflowApprovalTypes";

/**
 * A non-2xx response from the admin API.
 *
 * `fieldErrors` flattens FastAPI's 422 `detail` array into dotted keys
 * (`mcp_servers.0.url`) so a form can attach each message to its control.
 */
export class AdminError extends Error {
    public readonly status: number;
    public readonly detail: string;
    public readonly fieldErrors: Record<string, string>;
    /** The stable code of a refusal, from the `X-OData-Error` header of the
     *  OData routes (`busy`, `user_token_required`, ...) or the `X-Ina-Error`
     *  header of the InA routes (`query_unknown`, ...); "" without one. */
    public readonly code: string;
    /** True when the refused call was a "Run now" trigger (agent or
     *  workflow), where a 409 only says a run is already in flight. */
    public readonly runTrigger: boolean;

    public constructor(status: number, detail: string, fieldErrors: Record<string, string> = {}, code = "",
        runTrigger = false) {
        super(detail || `Request failed with status ${status}`);
        this.name = "AdminError";
        this.status = status;
        this.detail = detail;
        this.fieldErrors = fieldErrors;
        this.code = code;
        this.runTrigger = runTrigger;
    }
}

interface ValidationItem { loc?: (string | number)[]; msg?: string }

/**
 * The only class in the application that performs HTTP.
 *
 * Every path is *relative* (`backend/...`, never `/backend/...`). That is what
 * lets the same build run behind the standalone approuter at `/ui5admin/` and
 * behind a Work Zone site at `/<service>.<app>/` without knowing which.
 */
export default class AdminService {

    private static readonly PREFIX = "backend/";

    /** The "Run now" triggers of an agent and of a workflow: a 409 there
     *  only means a run is already in flight (see `AdminError.runTrigger`). */
    private static readonly RUN_TRIGGER = /^(agents|workflows)\/\d+\/run$/;

    /**
     * The answer of a call that worked; a non-2xx one rejects.
     *
     * Every request, GET included, carries `X-Requested-With: XMLHttpRequest`.
     * The approuter answers an expired session with 401 only for a request
     * it recognises as AJAX (or a non-GET); a plain GET gets a 302 to the
     * identity provider, which fetch follows cross-origin and fails as an
     * opaque "Failed to fetch", so the session-expired dialog would never
     * show for a read (or for the notification poll).
     */
    private async send(path: string, init?: RequestInit): Promise<Response> {
        const response = await fetch(AdminService.PREFIX + path, {
            ...init,
            headers: {
                Accept: "application/json",
                ...(init?.body ? { "Content-Type": "application/json" } : {}),
                ...(init?.headers ?? {}),
                "X-Requested-With": "XMLHttpRequest"
            }
        });

        if (!response.ok) {
            throw await AdminService.toError(response, AdminService.RUN_TRIGGER.test(path));
        }
        return response;
    }

    private async request<T>(path: string, init?: RequestInit): Promise<T> {
        const response = await this.send(path, init);
        if (response.status === 204) {
            return undefined as T;
        }
        return await response.json() as T;
    }

    private static async toError(response: Response, runTrigger = false): Promise<AdminError> {
        let detail = "";
        const fieldErrors: Record<string, string> = {};
        try {
            const body = await response.json() as { detail?: string | ValidationItem[] };
            if (typeof body.detail === "string") {
                detail = body.detail;
            } else if (Array.isArray(body.detail)) {
                // FastAPI 422: loc is ["body", "mcp_servers", 0, "url"].
                // Drop the leading "body" and join the rest into a dotted key.
                body.detail.forEach((item) => {
                    const loc = (item.loc ?? []).filter((p) => p !== "body");
                    const key = loc.join(".");
                    if (key && item.msg) {
                        fieldErrors[key] = item.msg;
                    }
                });
                detail = body.detail.map((i) => i.msg).filter(Boolean).join("; ");
            }
        } catch {
            detail = response.statusText;
        }
        const code = response.headers?.get("X-OData-Error") ?? response.headers?.get("X-Ina-Error") ?? "";
        return new AdminError(response.status, detail, fieldErrors, code, runTrigger);
    }

    /**
     * A DELETE whose 204 says in two headers whether the running agents were
     * reloaded: `<prefix>-Reloaded` and `<prefix>-Reload-Failed` (`X-OData`
     * for agents and OData services, `X-Ina` for InA queries). A header that
     * is missing (an older server) reads as false.
     */
    private async remove(path: string, prefix = "X-OData"): Promise<ReloadOutcome> {
        const response = await this.send(path, { method: "DELETE" });
        const flag = (name: string) => (response.headers?.get(name) ?? "").trim().toLowerCase() === "true";
        return { reloaded: flag(`${prefix}-Reloaded`), reload_failed: flag(`${prefix}-Reload-Failed`) };
    }

    private static json(body: unknown): RequestInit {
        return { body: JSON.stringify(body) };
    }

    // --- Agents ----------------------------------------------------------
    public listAgents(): Promise<Agent[]> {
        return this.request<Agent[]>("agents");
    }

    public getAgent(id: number): Promise<Agent> {
        return this.request<Agent>(`agents/${id}`);
    }

    /** POSTs when `id` is omitted, PUTs when it is supplied. */
    public upsertAgent(agent: AgentInput, id?: number): Promise<AgentSaved> {
        return id === undefined
            ? this.request<AgentSaved>("agents", { method: "POST", ...AdminService.json(agent) })
            : this.request<AgentSaved>(`agents/${id}`, { method: "PUT", ...AdminService.json(agent) });
    }

    /** Resolves with what the 204 says about the reload of the running agents. */
    public deleteAgent(id: number): Promise<ReloadOutcome> {
        return this.remove(`agents/${id}`);
    }

    public agentCredentials(id: number, principal = ""): Promise<CredentialStatus[]> {
        const query = principal ? `?principal=${encodeURIComponent(principal)}` : "";
        return this.request<CredentialStatus[]>(`agents/${id}/credentials${query}`);
    }

    /**
     * Health of the credentials scheduled runs depend on.
     *
     * Cheap enough to call on every Agents list load: one query per distinct
     * run-as principal, not one per agent.
     */
    public credentialHealth(): Promise<CredentialHealth> {
        return this.request<CredentialHealth>("credential-health");
    }

    public runNow(id: number): Promise<{ run_id: string }> {
        return this.request<{ run_id: string }>(`agents/${id}/run`, { method: "POST" });
    }

    // --- Skills ----------------------------------------------------------
    public listSkills(): Promise<Skill[]> {
        return this.request<Skill[]>("skills");
    }

    public getSkill(id: number): Promise<Skill> {
        return this.request<Skill>(`skills/${id}`);
    }

    public upsertSkill(skill: SkillInput, id?: number): Promise<SkillSaved> {
        return id === undefined
            ? this.request<SkillSaved>("skills", { method: "POST", ...AdminService.json(skill) })
            : this.request<SkillSaved>(`skills/${id}`, { method: "PUT", ...AdminService.json(skill) });
    }

    /** Resolves with what the 204 says about the reload of the running agents. */
    public deleteSkill(id: number): Promise<ReloadOutcome> {
        return this.remove(`skills/${id}`);
    }

    // --- Runs ------------------------------------------------------------
    public listRuns(opts: { agentId?: number; limit?: number } = {}): Promise<JobRun[]> {
        const params = new URLSearchParams();
        if (opts.agentId !== undefined) {
            params.set("agent_id", String(opts.agentId));
        }
        params.set("limit", String(opts.limit ?? 50));
        return this.request<JobRun[]>(`runs?${params.toString()}`);
    }

    public getRun(runId: string): Promise<JobRunDetail> {
        return this.request<JobRunDetail>(`runs/${encodeURIComponent(runId)}`);
    }

    /** Download link for the markdown report; used by an anchor, not fetched. */
    public runReportUrl(runId: string): string {
        return `${AdminService.PREFIX}runs/${encodeURIComponent(runId)}/report.md`;
    }

    // --- Settings --------------------------------------------------------
    public getOrchestrator(): Promise<OrchestratorInfo> {
        return this.request<OrchestratorInfo>("orchestrator");
    }

    public setOrchestrator(instructions: string): Promise<OrchestratorSaved> {
        return this.request<OrchestratorSaved>("orchestrator", {
            method: "PUT", ...AdminService.json({ instructions })
        });
    }

    public getModel(): Promise<ModelInfo> {
        return this.request<ModelInfo>("model");
    }

    public setModel(modelName: string): Promise<ModelInfo> {
        return this.request<ModelInfo>("model", {
            method: "PUT", ...AdminService.json({ model_name: modelName })
        });
    }

    public reload(): Promise<ReloadResult> {
        return this.request<ReloadResult>("reload", { method: "POST" });
    }

    public restart(): Promise<unknown> {
        return this.request<unknown>("restart", { method: "POST" });
    }

    public exportConfig(): Promise<ImportPayload> {
        return this.request<ImportPayload>("export");
    }

    public importConfig(payload: ImportPayload): Promise<ImportResult> {
        return this.request<ImportResult>("import", { method: "POST", ...AdminService.json(payload) });
    }

    public whoami(): Promise<WhoAmI> {
        return this.request<WhoAmI>("whoami");
    }

    public getConfig(): Promise<AdminConfig> {
        return this.request<AdminConfig>("config");
    }

    // --- Notifications ---------------------------------------------------
    /** Runs finished in the last 7 days; the first call also sets the caller's marker. */
    public getNotifications(): Promise<NotificationList> {
        return this.request<NotificationList>("notifications");
    }

    /** Moves the caller's marker forward to `upTo` (a `finished_at` string). */
    public markNotificationsSeen(upTo: string): Promise<{ seen_at: string }> {
        return this.request<{ seen_at: string }>("notifications/seen", {
            method: "POST", ...AdminService.json({ up_to: upTo })
        });
    }

    // --- Workflows ---------------------------------------------------------
    public listWorkflows(): Promise<Workflow[]> {
        return this.request<Workflow[]>("workflows");
    }

    public getWorkflow(id: number): Promise<WorkflowDetail> {
        return this.request<WorkflowDetail>(`workflows/${id}`);
    }

    /** POSTs when `id` is omitted, PUTs when it is supplied. */
    public upsertWorkflow(workflow: WorkflowInput, id?: number): Promise<WorkflowDetail> {
        return id === undefined
            ? this.request<WorkflowDetail>("workflows", { method: "POST", ...AdminService.json(workflow) })
            : this.request<WorkflowDetail>(`workflows/${id}`, { method: "PUT", ...AdminService.json(workflow) });
    }

    public deleteWorkflow(id: number): Promise<void> {
        return this.request<void>(`workflows/${id}`, { method: "DELETE" });
    }

    public runWorkflowNow(id: number): Promise<{ run_id: string }> {
        return this.request<{ run_id: string }>(`workflows/${id}/run`, { method: "POST" });
    }

    public listWorkflowRuns(opts: { workflowId?: number; limit?: number } = {}): Promise<WorkflowRun[]> {
        const params = new URLSearchParams();
        if (opts.workflowId !== undefined) {
            params.set("workflow_id", String(opts.workflowId));
        }
        params.set("limit", String(opts.limit ?? 50));
        return this.request<WorkflowRun[]>(`workflow-runs?${params.toString()}`);
    }

    public getWorkflowRun(runId: string): Promise<WorkflowRunDetail> {
        return this.request<WorkflowRunDetail>(`workflow-runs/${encodeURIComponent(runId)}`);
    }

    // --- workflow approvals (agents/workflow_approval_routes.py) ---
    /** The approvals of every workflow run, newest first, at most 200;
     * `waiting` unless another status (or `all`) is asked for. */
    public getWorkflowApprovals(status: WorkflowApprovalFilter = "waiting"): Promise<WorkflowApproval[]> {
        return this.request<WorkflowApproval[]>(`workflow-approvals?status=${encodeURIComponent(status)}`);
    }

    /** One approval with the text the approver reads and the decider's note. */
    public getWorkflowApproval(id: string): Promise<WorkflowApproval> {
        return this.request<WorkflowApproval>(`workflow-approvals/${encodeURIComponent(id)}`);
    }

    /** Approves or rejects a waiting approval. The body is exactly what
     * `model/workflowApprovals.decisionBody` builds; a 409 says it was decided
     * or expired meanwhile, with the server's text. */
    public decideWorkflowApproval(id: string, body: WorkflowApprovalDecisionBody): Promise<WorkflowApproval> {
        return this.request<WorkflowApproval>(`workflow-approvals/${encodeURIComponent(id)}/decision`, {
            method: "POST", ...AdminService.json(body)
        });
    }

    // --- where used ---
    /** Who refers to an agent: peers that list it and workflows that run it,
     * disabled ones included and flagged. */
    public getAgentWhereUsed(id: number): Promise<AgentWhereUsed> {
        return this.request<AgentWhereUsed>(`agents/${id}/where-used`);
    }

    // --- odata ---
    // The catalogue of OData services (`/admin/api/odata/...`). A service is
    // addressed by its name, the slug agents use, not by an id.
    private static odataServicePath(name: string): string {
        return `odata/services/${encodeURIComponent(name)}`;
    }

    /** The list carries no definitions; `getODataService` does. */
    public listODataServices(): Promise<ODataServiceSummary[]> {
        return this.request<ODataServiceSummary[]>("odata/services");
    }

    public getODataService(name: string): Promise<ODataService> {
        return this.request<ODataService>(AdminService.odataServicePath(name));
    }

    public createODataService(input: ODataServiceInput): Promise<ODataService> {
        return this.request<ODataService>("odata/services", { method: "POST", ...AdminService.json(input) });
    }

    /** The name is immutable: `input.name` must be `name`, or the server
     * answers 422. With `expected_updated_at`, a service that was changed
     * since that moment is not overwritten: 409. */
    public updateODataService(name: string, input: ODataServiceUpdate): Promise<ODataService> {
        return this.request<ODataService>(AdminService.odataServicePath(name), {
            method: "PUT", ...AdminService.json(input)
        });
    }

    /** Rejects with a 409 while an agent, enabled or not, uses the service.
     *  Resolves with what the 204 says about the reload of the running agents. */
    public deleteODataService(name: string): Promise<ReloadOutcome> {
        return this.remove(AdminService.odataServicePath(name));
    }

    /** A copy with the same definition under another name, e.g. the same
     * service through a technical-user destination for jobs. */
    public duplicateODataService(name: string, body: ODataDuplicateRequest): Promise<ODataService> {
        return this.request<ODataService>(`${AdminService.odataServicePath(name)}/duplicate`, {
            method: "POST", ...AdminService.json(body)
        });
    }

    /**
     * The destinations a service can name, read from the destination
     * service on every call (the server caches nothing). Rejects when there
     * is no list at all (503, 502, 504): the name can then only be typed.
     * The route takes no parameter.
     */
    public listODataDestinations(): Promise<ODataDestinationList> {
        return this.request<ODataDestinationList>("odata/destinations");
    }

    /** Reads a service's $metadata through its destination. Stores nothing. */
    public readODataMetadata(body: ODataMetadataRequest): Promise<ODataMetadataPreview> {
        return this.request<ODataMetadataPreview>("odata/metadata", { method: "POST", ...AdminService.json(body) });
    }

    /** One read of one row through the stored service; the answer says
     * whether it worked and as whom, never what was read. */
    public testODataService(name: string): Promise<ODataTestResult> {
        return this.request<ODataTestResult>(`${AdminService.odataServicePath(name)}/test`, {
            method: "POST", ...AdminService.json({})
        });
    }

    // --- InA queries ---
    // The analytical queries agents read through `builtin:ina`
    // (`/admin/api/ina/...`). A query is addressed by its name, the slug
    // agents use, not by an id. The destination list is the OData one
    // (`listODataDestinations`).
    private static inaQueryPath(name: string): string {
        return `ina/queries/${encodeURIComponent(name)}`;
    }

    /** The list carries no definitions; `getInaQuery` does. */
    public listInaQueries(): Promise<InaQuerySummary[]> {
        return this.request<InaQuerySummary[]>("ina/queries");
    }

    public getInaQuery(name: string): Promise<InaQuery> {
        return this.request<InaQuery>(AdminService.inaQueryPath(name));
    }

    /** A taken name is a 409; a refused field a 422 that names it. */
    public createInaQuery(input: InaQueryInput): Promise<InaQuery> {
        return this.request<InaQuery>("ina/queries", { method: "POST", ...AdminService.json(input) });
    }

    /** The name is immutable (409). With `expected_updated_at`, a query
     *  saved since that moment is not overwritten: 409. Without a
     *  `definition`, the stored description stays. */
    public updateInaQuery(name: string, input: InaQueryUpdate): Promise<InaQuery> {
        return this.request<InaQuery>(AdminService.inaQueryPath(name), {
            method: "PUT", ...AdminService.json(input)
        });
    }

    /** Rejects with a 409 while an agent, enabled or not, names the query.
     *  Resolves with what the 204 says about the reload of the running agents. */
    public deleteInaQuery(name: string): Promise<ReloadOutcome> {
        return this.remove(AdminService.inaQueryPath(name), "X-Ina");
    }

    /** Reads the query's dimensions, measures and variables from SAP and
     *  stores them. A refusal carries its code (`AdminError.code`). */
    public describeInaQuery(name: string): Promise<InaDescribeResult> {
        return this.request<InaDescribeResult>(`${AdminService.inaQueryPath(name)}/describe`, {
            method: "POST", ...AdminService.json({})
        });
    }

    /** One read of the first measure; the answer says whether it worked and
     *  which columns came back, never a value. */
    public testInaQuery(name: string): Promise<InaTestResult> {
        return this.request<InaTestResult>(`${AdminService.inaQueryPath(name)}/test`, {
            method: "POST", ...AdminService.json({})
        });
    }

    // --- connectors ---
    // The connector catalogue web chat users enable (`/admin/api/connectors`).
    // An entry is addressed by its id; the secret is never answered.
    private static connectorPath(id: string): string {
        return `connectors/${encodeURIComponent(id)}`;
    }

    /** The types and their fields. */
    public connectorTypes(): Promise<ConnectorTypeInfo[]> {
        return this.request<ConnectorTypeInfo[]>("connectors/types");
    }

    public listConnectors(): Promise<ConnectorSummary[]> {
        return this.request<ConnectorSummary[]>("connectors");
    }

    public getConnector(id: string): Promise<ConnectorDetail> {
        return this.request<ConnectorDetail>(AdminService.connectorPath(id));
    }

    public createConnector(body: ConnectorCreate): Promise<ConnectorSaved> {
        return this.request<ConnectorSaved>("connectors", { method: "POST", ...AdminService.json(body) });
    }

    /** `expected_updated_at` is required: a 409 when the entry moved. */
    public updateConnector(id: string, body: ConnectorUpdate): Promise<ConnectorSaved> {
        return this.request<ConnectorSaved>(AdminService.connectorPath(id), {
            method: "PUT", ...AdminService.json(body)
        });
    }

    /** Resolves with what the 204 says about the reload of the running
     *  agents (`X-OData-*`, as every admin delete). */
    public deleteConnector(id: string): Promise<ReloadOutcome> {
        return this.remove(AdminService.connectorPath(id));
    }

    // --- data catalogue ---
    // The catalogue graph of every data source agents reach
    // (`/admin/api/data-catalog/...`). A source is addressed by its kind and
    // name, a node by its id.

    public listDataSources(): Promise<DataSourceSummary[]> {
        return this.request<{ sources: DataSourceSummary[] }>("data-catalog/sources")
            .then((answer) => answer.sources ?? []);
    }

    public getDataSource(kind: DataSourceKind | string, name: string): Promise<DataSourceDetail> {
        return this.request<DataSourceDetail>(
            `data-catalog/sources/${encodeURIComponent(kind)}/${encodeURIComponent(name)}`);
    }

    /** Sends only the hints that change; answers the node as stored. A
     *  refused value is a 422 whose `fieldErrors` name the field. */
    public updateDataHints(id: number | string, body: DataHintsUpdate): Promise<DataNode> {
        return this.request<DataNode>(`data-catalog/nodes/${encodeURIComponent(String(id))}/hints`, {
            method: "PUT", ...AdminService.json(body)
        });
    }

    /** The agents' retrieval for `question`, limited to `agent`'s sources when one is given. */
    public searchDataCatalog(question: string, agent?: string): Promise<DataSearchResult> {
        return this.request<DataSearchResult>("data-catalog/search", {
            method: "POST", ...AdminService.json(agent ? { question, agent } : { question })
        });
    }

    /** `query`: what `dataCatalog.graphQuery` builds ("" or "?agent=..."). */
    public getDataGraph(query = ""): Promise<DataGraph> {
        return this.request<DataGraph>(`data-catalog/graph${query}`);
    }

    /** Draws a link between two nodes of different sources (an entity, an
     *  InA query or a function at each end); answers the stored edge. A pair
     *  that is linked already by the same kind, in either direction, is a 409. */
    public createDataEdge(body: DataEdgeInput): Promise<DataEdge> {
        return this.request<DataEdge>("data-catalog/edges", { method: "POST", ...AdminService.json(body) });
    }

    /** Removes a link an admin drew; an imported one is a 409. */
    public deleteDataEdge(id: number | string): Promise<void> {
        return this.request<void>(`data-catalog/edges/${encodeURIComponent(String(id))}`, { method: "DELETE" });
    }

    /** Imports again every attached source, or the one named. */
    public rebuildDataCatalog(source?: { kind: string; name: string }): Promise<DataRebuildResult> {
        return this.request<DataRebuildResult>("data-catalog/rebuild", {
            method: "POST", ...AdminService.json(source ? { source } : {})
        });
    }

    // --- data catalogue embeddings ---
    // The setting, the vectors and the AI Core deployments of the embedding
    // models (`/admin/api/data-catalog/embeddings`, design addendum (l)).

    /** The setting, the model in effect and where it comes from, the counts and the run. */
    public getEmbeddings(): Promise<EmbeddingsStatus> {
        return this.request<EmbeddingsStatus>("data-catalog/embeddings");
    }

    /** Saves `{enabled, model}` (`model` null: automatic) and answers the
     *  status. A model that is not a deployed embedding model is a 422
     *  whose `detail` names the field. */
    public setEmbeddings(setting: EmbeddingSetting): Promise<EmbeddingsStatus> {
        return this.request<EmbeddingsStatus>("data-catalog/embeddings", {
            method: "PUT", ...AdminService.json({ enabled: setting.enabled, model: setting.model })
        });
    }

    /** Starts the background run (202); a 409 while one is in flight. The
     *  status says how far it is (`running`, `progress`, `last_run`). */
    public runEmbeddings(): Promise<EmbeddingsRunStarted> {
        return this.request<EmbeddingsRunStarted>("data-catalog/embeddings/run", {
            method: "POST", ...AdminService.json({})
        });
    }

    /** Asks AI Core for a deployment of `model` (202; it bills). An existing
     *  RUNNING or PENDING deployment of it is answered and nothing is made;
     *  a model the scenario does not offer is a 422. */
    public deployEmbeddingModel(model: string): Promise<EmbeddingDeployResult> {
        return this.request<EmbeddingDeployResult>("data-catalog/embeddings/deploy", {
            method: "POST", ...AdminService.json({ model })
        });
    }

    // --- model providers ---
    // The direct model providers Anthropic and OpenAI (`/admin/api/model-providers`).
    // No answer carries an API key.

    /** Both providers (Anthropic first), whether SAP AI Core is configured, the models on offer. */
    public getModelProviders(): Promise<ModelProvidersStatus> {
        return this.request<ModelProvidersStatus>("model-providers");
    }

    /**
     * Saves one provider and answers the status plus `reloaded` /
     * `reload_failed`. `api_key` is sent only when the body holds it (absent:
     * the stored key stays; `null`: it is removed). A refusal is a 422 whose
     * `detail` is `<field>: <rule>`.
     */
    public saveModelProvider(provider: ModelProviderName, body: ModelProviderSave): Promise<ModelProvidersSaved> {
        const sent: Record<string, unknown> = { enabled: body.enabled, base_url: body.base_url, models: body.models };
        if ("api_key" in body) {
            sent.api_key = body.api_key;
        }
        return this.request<ModelProvidersSaved>(`model-providers/${encodeURIComponent(provider)}`, {
            method: "PUT", ...AdminService.json(sent)
        });
    }

    /** One call to the provider with the STORED key in effect: `{ok, status?, error?}`. */
    public testModelProvider(provider: ModelProviderName): Promise<ModelProviderTestResult> {
        return this.request<ModelProviderTestResult>(`model-providers/${encodeURIComponent(provider)}/test`, {
            method: "POST"
        });
    }

    // --- model prices ---
    // The CU price and the rate per model (`/admin/api/model-prices`).
    // Amounts are decimal strings both ways.

    /** The CU price, the stored rates (sorted), the models seen without a rate, the stamp. */
    public getModelPrices(): Promise<ModelPrices> {
        return this.request<ModelPrices>("model-prices");
    }

    /**
     * Replaces the table. The body is exactly `{expected_updated_at,
     * capacity_unit_price, prices}`: a 409 says the stamp moved (somebody
     * else saved), a 422 `detail` is `<field>: <rule>`. Answers the new state.
     */
    public setModelPrices(body: ModelPricesSave): Promise<ModelPrices> {
        const sent: ModelPricesSave = {
            expected_updated_at: body.expected_updated_at,
            capacity_unit_price: body.capacity_unit_price,
            prices: body.prices.map((row) => ({
                model: row.model, input_rate: row.input_rate, output_rate: row.output_rate,
                cache_read_rate: row.cache_read_rate
            }))
        };
        return this.request<ModelPrices>("model-prices", { method: "PUT", ...AdminService.json(sent) });
    }

    // --- AI Core cost per month ---

    /**
     * The actual AI Core cost per UTC month next to this app's estimate,
     * newest first (`/admin/api/cost/months`). `months` is 1 to 12.
     */
    public getCostMonths(months = 6): Promise<CostMonths> {
        return this.request<CostMonths>(`cost/months?months=${encodeURIComponent(String(months))}`);
    }
}
