import type {
    Agent, CredentialProblem, CredentialStatus, JobRunDetail, ODataDefinition, ODataEntityOp, ODataEntitySet, ODataField,
    NotificationItem, ODataDestination, ODataDestinationList, ODataMetadataPreview, ODataPreviewEntitySet, ODataPreviewOperation, ODataService,
    ODataServiceInput, ODataServiceSummary, ODataTestResult, ODataUsedBy, Skill, WorkflowDetail, WorkflowRunDetail, WorkflowStep
} from "com/agent/admin/service/types";
import { DEEP_DEFAULTS } from "com/agent/admin/service/types";
import FakeCostMonths from "./FakeCostMonths";
import FakeDataCatalog from "./FakeDataCatalog";
import FakeEmbeddings from "./FakeEmbeddings";
import FakeIna from "./FakeIna";
import FakeConnectors from "./FakeConnectors";
import FakeModelPrices from "./FakeModelPrices";
import FakeModelProviders from "./FakeModelProviders";
import FakeWorkflowApprovals from "./FakeWorkflowApprovals";

/** What `FakeBackend#failNext` accepts: the next call to `path` answers with `body`/`status` instead. */
export interface FailNext {
    path: string;
    status: number;
    body: unknown;
    /** Only a call with this method fails; without it, the next call to `path`. */
    method?: string;
    /** Response headers of the failure, e.g. `X-OData-Error`. */
    headers?: Record<string, string>;
    /** No answer at all: the call fails the way `fetch` does when the
     *  server cannot be reached (`status` and `body` are then not used). */
    network?: boolean;
}

/**
 * An in-memory stand-in for /admin/api, installed over `window.fetch`.
 *
 * Deliberately at the network boundary rather than at AdminService: the real
 * service, its error mapping and every controller then run unchanged, which is
 * what makes these journeys evidence of parity rather than of mocking.
 */
/** One item of a FastAPI 422 `detail`. */
interface HanaValidationDetail { loc: (string | number)[]; msg: string; type: string }

export default class FakeBackend {

    public agents: Agent[] = [];
    public skills: Skill[] = [];
    public runs: JobRunDetail[] = [];
    public workflows: WorkflowDetail[] = [];
    public workflowRuns: WorkflowRunDetail[] = [];
    /** Credential rows served for agent 100 — one server per token state. */
    public credentials: CredentialStatus[] = [];
    // --- odata ---
    /** The OData catalogue. `counts` and `has_write` are recomputed from the
     * definition on every answer, as the server does; `used_by` is kept on
     * the row, and a non-empty one refuses a delete. */
    public odataServices: ODataService[] = [];
    /** The data catalogue routes (`data-catalog/...`), in a file of their own. */
    public dataCatalog = new FakeDataCatalog();
    /** The embeddings of the catalogue (`data-catalog/embeddings...`): the
     *  setting, a scripted run and the AI Core deployments. */
    public embeddings = new FakeEmbeddings();
    /** The `ina/...` routes: the analytical queries of `builtin:ina`. */
    public ina = new FakeIna();
    public connectors = new FakeConnectors();
    /** The `model-providers...` routes: the direct model providers, never a key in an answer. */
    public modelProviders = new FakeModelProviders();
    /** The `model-prices` route: the CU price, the rate per model and the stamp (409 when stale). */
    public modelPrices = new FakeModelPrices();
    /** The `cost/months` route: the bill and the estimate per month (`usageService` sets the state). */
    public costMonths = new FakeCostMonths();
    /** The `workflow-approvals` routes and the detail of the one run they belong to. */
    public workflowApprovals = new FakeWorkflowApprovals();
    /**
     * --- hana --- A refusal of the next agent save at
     * `mcp_servers[server]` naming `oauth.systems[system].<field>`, as
     * agents/hana/config.py words it: stands in for a refusal the client
     * cannot foresee (a destination renamed meanwhile, a newer server rule).
     * Used once, then cleared.
     */
    public hanaRefuseNext: { server: number; system: number; field: "name" | "destination" } | null = null;
    /** What POST odata/metadata answers, whatever the request names. */
    public metadataPreview!: ODataMetadataPreview;
    /** What POST odata/services/{name}/test answers. */
    public testResult!: ODataTestResult;
    /** The destinations GET odata/destinations lists, in any order. */
    public odataDestinations: ODataDestination[] = [];
    /**
     * How GET odata/destinations answers: `ok` -- the whole list;
     * `unavailable` -- no list at all (503 `no_destination_service`);
     * `truncated` -- the first three usable ones, with `truncated: true`; `partial` -- the
     * instance level only, with a `level_unavailable` warning for the
     * subaccount; `held` -- no answer until `releaseDestinations()`.
     */
    public destinationsMode: "ok" | "unavailable" | "truncated" | "partial" | "held" = "ok";
    private heldDestinations: (() => void)[] = [];
    /** `true`: every POST odata/metadata waits (its answer is worked out when
     *  it is asked) until `releaseMetadata`. */
    public metadataHeld = false;
    private heldMetadata: (() => void)[] = [];
    /** While true, GET odata/services (the catalogue) is not answered until
     *  `releaseCatalogue`. */
    public catalogueHeld = false;
    private heldCatalogue: (() => void)[] = [];
    /** Set to force the next matching call to fail. */
    public failNext?: FailNext;
    /** What `GET model` answers (agents/admin.py `api_get_model`); a `PUT
     *  model` the server accepts moves `model_name`. */
    public llmModel = FakeBackend.defaultLlmModel();
    public static readonly PUBLIC_BASE_URL = "https://backend.example.test";
    /** What `GET config` answers as `public_base_url`. */
    public publicBaseUrl = FakeBackend.PUBLIC_BASE_URL;
    /**
     * What the routes that reload the running agents report (the catalogue
     * PUT and DELETE, the agent POST, PUT and DELETE, the import): `none`
     * (no rebuild was due: both false), `reloaded`, or `failed` -- the
     * change is stored, `reload_failed` is true. JSON keys on the answers
     * with a body, the two `X-OData-...` headers on a 204. An agent or skill
     * save or delete, the orchestrator save and an import of agents, skills
     * or instructions always rebuild (`saveReloadKeys`): `none` answers
     * `reloaded`.
     */
    public reloadOutcome: "none" | "reloaded" | "failed" = "none";
    /** Merged into the answer of `POST import` (`warnings`,
     *  `odata_identity_changes`, `removed_odata_service_names`, ...). */
    public importAnswer: Record<string, unknown> = {};
    /** Every intercepted call as "METHOD path" (query string dropped), in
     * order, so a journey can assert that something was -- or was no
     * longer -- requested. */
    public requests: string[] = [];
    /** The JSON body of the last call per "<METHOD> <path>". */
    public bodies: Record<string, Record<string, unknown> | undefined> = {};
    /** The paths of the POST .../run calls, in order. */
    public runNowCalls: string[] = [];
    /**
     * The finished runs `GET notifications` lists, newest first, without
     * `unread`: the route works that out from `notificationsSeenAt`, as the
     * server does. Empty after `reset()`, so no other journey sees a badge.
     */
    public notifications: Omit<NotificationItem, "unread">[] = [];
    /** The caller's read marker; `POST notifications/seen` only moves it forward. */
    public notificationsSeenAt = "2026-08-24T00:00:00+00:00";
    /** Unread runs of the window that the capped list does not hold: added
     *  to `unread_count`, which may exceed the number of items. */
    public notificationsUnreadBeyondList = 0;
    /** What `GET credential-health` lists as broken; none by default, so the
     *  Agents page shows no strip unless a journey sets one. */
    public credentialProblems: CredentialProblem[] = [];
    /** `true`: the next `GET notifications` is worked out when it is asked
     *  but not answered until `releaseNotifications()`: an answer that was
     *  on its way while something else happened. Only that one call. */
    public holdNextNotifications = false;
    private heldNotifications: (() => void)[] = [];

    private originalFetch?: typeof fetch;
    private nextId = 100;

    /**
     * Only intercepts `backend/*` calls (AdminService's own prefix) and lets
     * everything else through to the real fetch(). window.fetch is global,
     * and UI5's own resource loading (Fragment.load in particular) also uses
     * it to fetch .fragment.xml files; answering those with this class's
     * catch-all 404 JSON silently breaks Fragment.load with no visible error
     * (its caller never awaits it), so the MCP server dialog it builds would
     * simply never appear.
     */
    private static defaultLlmModel(): { model_name: string; available: string[]; default: string } {
        return { model_name: "gpt-4o", available: ["gpt-4o", "claude-opus-5"], default: "gpt-4o" };
    }

    public install(): void {
        this.originalFetch = window.fetch;
        const original = this.originalFetch;
        window.fetch = ((input: string, init?: RequestInit) => {
            if (/^backend\//.test(String(input))) {
                return this.handle(String(input), init);
            }
            return original(input, init);
        }) as unknown as typeof fetch;
    }

    public restore(): void {
        if (this.originalFetch) {
            window.fetch = this.originalFetch;
        }
    }

    public reset(): void {
        // Without this, ids drift across tests: nextId is a field on this
        // singleton instance, so any agent/skill a PRIOR test created (e.g.
        // the "new-agent" POST in AgentJourney's first test) permanently
        // shifts every id assigned afterwards -- silently breaking any test
        // that opens a fixture by a hardcoded id/hash, and `this.runs` below
        // already assumes btp-agent is id 100.
        this.nextId = 100;
        this.dataCatalog.reset();
        this.embeddings.reset();
        this.ina.reset();
        this.connectors.reset();
        this.modelProviders.reset();
        this.modelPrices.reset();
        this.costMonths.reset();
        this.workflowApprovals.reset();
        this.hanaRefuseNext = null;
        this.llmModel = FakeBackend.defaultLlmModel();
        this.publicBaseUrl = FakeBackend.PUBLIC_BASE_URL;
        this.requests = [];
        this.bodies = {};
        this.runNowCalls = [];
        this.notifications = [];
        this.notificationsSeenAt = "2026-08-24T00:00:00+00:00";
        this.notificationsUnreadBeyondList = 0;
        this.credentialProblems = [];
        this.holdNextNotifications = false;
        this.heldNotifications = [];
        this.agents = [this.makeAgent("btp-agent"), this.makeAgent("gmail-agent")];
        // btp-agent is exposed as a job API, so its Run now button is live
        // on the list and detail pages; gmail-agent is not.
        this.agents[0].expose_api = true;
        this.agents[0].api_slug = "btp-agent";
        // --- invoke API --- btp-agent is also exposed to the invoke API, with
        // a result schema and two of the four attachment limits; gmail-agent
        // has no API slug, so its invoke switch is disabled.
        this.agents[0].expose_invoke = true;
        this.agents[0].result_schema = {
            type: "object", properties: { total: { type: "number" } }, required: ["total"]
        };
        this.agents[0].invoke_limits = { media_types: ["application/pdf"], max_file_bytes: 2 * 1024 * 1024 };
        // btp-agent carries a peer and a model override that IS in the fake
        // GET /model list below, so it exercises the ordinary populate-on-load
        // path. gmail-agent's override is deliberately NOT in that list, so it
        // exercises the "stored override the fetch didn't return" path.
        this.agents[0].peers = ["gmail-agent"];
        this.agents[0].model_name = "gpt-4o";
        this.agents[1].model_name = "retired-model";
        // --- destinations --- gmail-agent also reaches a remote MCP server
        // through a user-propagating destination, so a journey can check that
        // a round-trip edit keeps acting as the signed-in user.
        this.agents[1].mcp_servers = this.agents[1].mcp_servers.concat([{
            url: "https://arc1.example.com/mcp", auth_mode: "destination",
            oauth: { destination: "arc1-abap-readonly", user_context: true }
        }]);
        // --- tier --- gmail-agent is an advanced (developer-only) agent,
        // btp-agent keeps the default basic.
        this.agents[1].tier = "advanced";
        // --- deep agents --- btp-agent carries a non-default config so a
        // journey can check it is shown and resent unchanged; gmail-agent
        // keeps the defaults (GET always returns the object).
        this.agents[0].deep = {
            enabled: true, planning: true, scratchpad: false, subagents: true,
            max_subagents: 3, subagent_max_depth: 2, subagent_instructions: "Be brief."
        };
        // One row per token state, so a journey can assert that the sign-in
        // button is offered for a working credential as well as a dead one.
        this.credentials = [
            {
                url: "https://a.hana.ondemand.com/mcp", auth_mode: "oauth2",
                needs_token: true, has_token: true, token_state: "valid",
                expires_at: "2099-01-01T00:00:00+00:00",
                login_url: "/oauth/login?agent=btp-agent&server=a", no_user_token: false
            },
            {
                url: "https://b.hana.ondemand.com/mcp", auth_mode: "oauth2",
                needs_token: true, has_token: false, token_state: "expired",
                expires_at: "2020-01-01T00:00:00+00:00",
                login_url: "/oauth/login?agent=btp-agent&server=b", no_user_token: false
            },
            {
                url: "builtin:jira", auth_mode: "destination",
                needs_token: false, has_token: true, token_state: "valid",
                expires_at: null, login_url: "", no_user_token: true
            }
        ];
        this.skills = [{
            id: 1, name: "sap-notes", description: "How to read SAP notes",
            content: "Full instructions here.", created_at: null, updated_at: null
        }];
        // Newest first, as the server lists them. run-1 (finished, with a
        // report) stays first: RunReportJourney opens the first row. run-2
        // is still running, for the auto-refresh journeys (run-1 has token
        // usage, run-2 has none yet); run-3 belongs to
        // the other agent, so a per-agent filter can be told from no filter.
        this.runs = [
            {
                id: "run-1", agent_id: 100, agent_name: "btp-agent", trigger: "manual",
                status: "success", started_at: "2026-08-24T10:00:00",
                finished_at: "2026-08-24T10:01:30", summary: "All good", error: null,
                notified: false, created_by: "tester",
                report: { body_md: "# Report\n\n| a | b |\n|---|---|\n| 1 | 2 |" },
                usage: {
                    input_tokens: 10000, output_tokens: 2345, cache_read_tokens: 1200,
                    total_tokens: 12345, requests: 7
                },
                cost: { amount: 0.0421, currency: "EUR", complete: true }
            },
            {
                id: "run-2", agent_id: 100, agent_name: "btp-agent", trigger: "schedule",
                status: "running", started_at: "2026-08-24T09:00:00",
                finished_at: null, summary: null, error: null,
                notified: false, created_by: "scheduler", report: null, usage: null, cost: null
            },
            {
                id: "run-3", agent_id: 101, agent_name: "gmail-agent", trigger: "manual",
                status: "failed", started_at: "2026-08-23T10:00:00",
                finished_at: "2026-08-23T10:00:10", summary: "Mailbox unreachable", error: "timeout",
                notified: false, created_by: "tester", report: null
            }
        ];
        // One main-line fan-out step, plus two branches -- "support" has two
        // steps, "billing" has one -- so a journey can assert against a
        // branch with more than one step without inventing its own fixture.
        this.workflows = [this.makeWorkflow("triage-inbox")];
        this.workflows[0].description = "Triages inbound mail and routes it by topic.";
        this.workflows[0].branches = [
            { key: "billing", description: "Billing questions", position: 1 },
            { key: "support", description: "Support requests", position: 2 }
        ];
        this.workflows[0].steps = [
            {
                branch_key: null, position: 1, agent_name: "gmail-agent",
                instructions: "Read new mail.", fan_out: true, step_timeout_seconds: 600
            },
            {
                branch_key: "billing", position: 1, agent_name: "btp-agent",
                instructions: "Draft a billing reply.", fan_out: false, step_timeout_seconds: 600
            },
            {
                branch_key: "support", position: 1, agent_name: "btp-agent",
                instructions: "Draft a support reply.", fan_out: false, step_timeout_seconds: 600
            },
            {
                branch_key: "support", position: 2, agent_name: "btp-agent",
                instructions: "Send the reply.", fan_out: false, step_timeout_seconds: 600
            }
        ];
        // wf-run-1 is finished with items and steps; wf-run-2 is still
        // running with nothing produced yet, for the auto-refresh journeys.
        this.workflowRuns = [{
            run: {
                id: "wf-run-1", workflow_id: this.workflows[0].id, workflow_name: "triage-inbox",
                trigger: "manual", status: "success",
                started_at: "2026-08-24T10:00:00", finished_at: "2026-08-24T10:05:00",
                items_total: 2, items_succeeded: 1, items_failed: 0, items_skipped: 1,
                summary: "Processed 2 items.", error: null, created_by: "tester",
                usage: {
                    input_tokens: 3000, output_tokens: 500, cache_read_tokens: 0,
                    total_tokens: 3500, requests: 2
                },
                // One model of the run has no price: the amount is a floor.
                cost: { amount: 0.0123, currency: "EUR", complete: false }
            },
            items: [
                {
                    id: "item-1", workflow_run_id: "wf-run-1", item_key: "msg-1",
                    title: "Invoice question", branches: ["billing"], status: "success",
                    error: null, started_at: "2026-08-24T10:00:05", finished_at: "2026-08-24T10:02:00"
                },
                {
                    id: "item-2", workflow_run_id: "wf-run-1", item_key: "msg-2",
                    title: "Already handled", branches: [], status: "skipped",
                    error: null, started_at: "2026-08-24T10:00:05", finished_at: "2026-08-24T10:00:05"
                }
            ],
            steps: [
                {
                    id: "step-1", workflow_run_id: "wf-run-1", item_run_id: null, branch_key: null,
                    position: 1, agent_name: "gmail-agent", status: "success",
                    output: "Found 2 items.", error: null,
                    started_at: "2026-08-24T10:00:00", finished_at: "2026-08-24T10:00:05",
                    // No model usage, as a deterministic step (condition,
                    // transform, http, python) or an old step answers.
                    usage: null,
                    cost: null
                },
                {
                    id: "step-2", workflow_run_id: "wf-run-1", item_run_id: "item-1",
                    branch_key: "billing", position: 1, agent_name: "btp-agent", status: "success",
                    output: "Drafted a billing reply.", error: null,
                    started_at: "2026-08-24T10:00:05", finished_at: "2026-08-24T10:02:00",
                    usage: {
                        input_tokens: 3000, output_tokens: 500, cache_read_tokens: 0,
                        total_tokens: 3500, requests: 2
                    },
                    cost: { amount: 0.003, currency: "EUR", complete: true }
                }
            ]
        }, {
            run: {
                id: "wf-run-2", workflow_id: this.workflows[0].id, workflow_name: "triage-inbox",
                trigger: "schedule", status: "running",
                started_at: "2026-08-25T08:00:00", finished_at: null,
                items_total: 0, items_succeeded: 0, items_failed: 0, items_skipped: 0,
                summary: null, error: null, created_by: "scheduler", usage: null, cost: null
            },
            items: [],
            steps: []
        }];
        this.seedOData();
        this.seedDestinations();
        this.failNext = undefined;
        this.reloadOutcome = "none";
        this.importAnswer = {};
    }

    /** Answers the `GET notifications` that `holdNextNotifications` held. */
    public releaseNotifications(): void {
        this.heldNotifications.splice(0).forEach((release) => release());
    }

    /** Flips a job run to finished, the way the runner would between two
     * polls of the detail page. */
    public finishRun(id: string, status: JobRunDetail["status"] = "success"): void {
        const run = this.runs.find((r) => r.id === id);
        if (run) {
            run.status = status;
            run.finished_at = "2026-08-25T08:00:42";
            run.summary = "Done.";
        }
    }

    /** Flips a workflow run to finished and gives it one succeeded item with
     * one step, so a poll has items and steps to pick up as well. */
    public finishWorkflowRun(id: string, status: WorkflowRunDetail["run"]["status"] = "success"): void {
        const detail = this.workflowRuns.find((r) => r.run.id === id);
        if (!detail) {
            return;
        }
        detail.run.status = status;
        detail.run.finished_at = "2026-08-25T08:00:42";
        detail.run.items_total = 1;
        detail.run.items_succeeded = 1;
        detail.run.summary = "Processed 1 item.";
        detail.items = [{
            id: `${id}-item-1`, workflow_run_id: id, item_key: "msg-9",
            title: "Late mail", branches: ["billing"], status: "success",
            error: null, started_at: "2026-08-25T08:00:05", finished_at: "2026-08-25T08:00:40"
        }];
        detail.steps = [{
            id: `${id}-step-1`, workflow_run_id: id, item_run_id: `${id}-item-1`,
            branch_key: "billing", position: 1, agent_name: "btp-agent", status: "success",
            output: "Drafted.", error: null,
            started_at: "2026-08-25T08:00:05", finished_at: "2026-08-25T08:00:40"
        }];
    }

    /** Answers the GET odata/destinations calls that `held` kept waiting,
     *  the way `mode` says (the list, or no list): all of them, or with
     *  `newestOnly` the last one asked, leaving the earlier ones waiting. */
    public releaseDestinations(mode: "ok" | "unavailable" = "ok", newestOnly = false): void {
        const released = newestOnly ? this.heldDestinations.splice(-1) : this.heldDestinations.splice(0);
        this.destinationsMode = mode;
        released.forEach((release) => release());
        if (this.heldDestinations.length > 0) {
            this.destinationsMode = "held";
        }
    }

    /** Answers the catalogue reads that `catalogueHeld` kept waiting, with
     *  the catalogue as it is now, and stops holding. */
    public releaseCatalogue(): void {
        this.catalogueHeld = false;
        this.heldCatalogue.splice(0).forEach((answer) => answer());
    }

    /** How many catalogue reads are waiting. */
    public heldCatalogueReads(): number {
        return this.heldCatalogue.length;
    }

    /** Answers a held metadata read: the first one asked (`0`), the last one
     *  (`-1`), or all of them (`undefined`). */
    public releaseMetadata(which?: number): void {
        const released = which === undefined ? this.heldMetadata.splice(0)
            : which === -1 ? this.heldMetadata.splice(-1) : this.heldMetadata.splice(which, 1);
        released.forEach((release) => release());
    }

    /** How many times "METHOD path" was requested so far. */
    public countRequests(entry: string): number {
        return this.requests.filter((r) => r === entry).length;
    }

    /** An agent as the server answers it (2.66.0): `share_tools` derived
     *  and `offered_as`, from the connector catalogue. */
    private withOffers(agent: Agent): Agent {
        const offered = this.connectors.offeredAs(agent.name);
        return { ...agent, share_tools: offered.length > 0, offered_as: offered };
    }

    private static queryOf(url: string): URLSearchParams {
        const index = url.indexOf("?");
        return new URLSearchParams(index === -1 ? "" : url.substring(index + 1));
    }

    private makeAgent(name: string): Agent {
        return {
            id: this.nextId++, name, description: `${name} description`,
            instructions: "Do the thing.",
            mcp_servers: [{ url: "https://x.hana.ondemand.com/mcp", auth_mode: "jwt" }],
            skills: [], enabled: true, expose_chat: true, tier: "basic", share_tools: false, channel_safe: false, chat_memory: true,
            expose_api: false, api_slug: "", run_as_principal: "", run_prompt: "",
            run_timeout_seconds: 1800, peers: [], model_name: "",
            deep: { ...DEEP_DEFAULTS },
            expose_invoke: false, expose_joule: false, result_schema: null, invoke_limits: null,
            created_at: null, updated_at: null,
            mcp_url: "", auth_mode: "jwt"
        };
    }

    /** The server's check of the fan-out step's config
     * (`validate_workflow_parts` + `FanOutConfig`): `max_new_items` absent or
     * null is no cap, else a JSON integer 1..500 (a bool, string or float is
     * refused). The config of any other agent step is ignored and stored
     * empty, as the server does; that rewrite happens on `body` in place. */
    /** `WorkflowPayload.run_timeout_seconds` (agents/admin.py): a whole
     * number of 60 to 86400 seconds (24 hours); absent keeps the default. */
    private static runTimeoutRefusal(body: Record<string, unknown> | undefined): Record<string, unknown> | null {
        const timeout = body?.run_timeout_seconds;
        if (timeout === undefined) {
            return null;
        }
        if (typeof timeout !== "number" || !Number.isInteger(timeout)) {
            return { loc: ["body", "run_timeout_seconds"], msg: "Input should be a valid integer", type: "int_type" };
        }
        if (timeout < 60) {
            return { loc: ["body", "run_timeout_seconds"], msg: "Input should be greater than or equal to 60", type: "greater_than_equal" };
        }
        if (timeout > 86400) {
            return { loc: ["body", "run_timeout_seconds"], msg: "Input should be less than or equal to 86400", type: "less_than_equal" };
        }
        return null;
    }

    private static fanOutConfigRefusal(body: Record<string, unknown> | undefined): string | null {
        const steps = (body?.steps ?? []) as WorkflowStep[];
        for (const step of steps) {
            if ((step.kind ?? "agent") !== "agent") {
                continue;
            }
            if (!step.fan_out) {
                step.config = {};
                continue;
            }
            const cap = (step.config ?? {})["max_new_items"];
            if (cap === undefined || cap === null) {
                step.config = {};
                continue;
            }
            if (typeof cap !== "number" || !Number.isInteger(cap)) {
                return `Step ${step.position} (fan-out) has an invalid config: max_new_items: Input should be a valid integer`;
            }
            if (cap < 1) {
                return `Step ${step.position} (fan-out) has an invalid config: max_new_items: Input should be greater than or equal to 1`;
            }
            if (cap > 500) {
                return `Step ${step.position} (fan-out) has an invalid config: max_new_items: Input should be less than or equal to 500`;
            }
        }
        return null;
    }

    private makeWorkflow(name: string): WorkflowDetail {
        return {
            id: this.nextId++, name, description: `${name} description`,
            api_slug: "", run_as_principal: "", run_timeout_seconds: 1800,
            skip_seen_items: true, max_parallel_items: 1, on_unknown_branch: "fail",
            enabled: true, branches: [], steps: []
        };
    }

    // --- odata ---
    /** `named` first, then filler fields up to `total`; the first
     * `selectable` of the whole list are readable and filterable. */
    private static odataFields(
        named: Partial<ODataField>[], selectable: number, total: number, writable: string[] = []
    ): ODataField[] {
        const fields: ODataField[] = [];
        for (let i = 0; i < total; i++) {
            const name = named[i]?.name ?? `Field${String(i + 1).padStart(3, "0")}`;
            fields.push({
                name, type: "Edm.String", label: "", selectable: i < selectable, filterable: i < selectable,
                writable: writable.indexOf(name) !== -1, hint: "", values: [], personal_data: false,
                ...(named[i] ?? {})
            });
        }
        return fields;
    }

    private static odataEntitySet(
        name: string, title: string, description: string, keys: string[],
        operations: ODataEntityOp[], fields: ODataField[]
    ): ODataEntitySet {
        return {
            name, title, path: "", entity_type: `${name}Type`, description,
            keys: keys.map((key) => ({ name: key, type: "Edm.String" })),
            operations, fields, navigations: [], examples: []
        };
    }

    /** The five entity sets of the purchase requisition service. `write`
     * adds the write operations the jobs copy enables. */
    private static requisitionEntitySets(write: boolean): ODataEntitySet[] {
        const itemKeys = ["PurchaseRequisition", "PurchaseRequisitionItem"];
        const item = FakeBackend.odataEntitySet(
            "A_PurchaseRequisitionItem", "Requisition item",
            "Central entity for approval decisions: release status, quantity, value, plant, supplier.",
            itemKeys, write ? ["list", "get", "update"] : ["list", "get"],
            FakeBackend.odataFields([
                { name: "PurchaseRequisition", label: "Purchase requisition", hint: "Key, 10 digits with leading zeros" },
                { name: "PurchaseRequisitionItem", label: "Requisition item" },
                {
                    name: "PurReqnReleaseStatus", label: "Release status", values: [
                        { value: "B", meaning: "awaiting release" },
                        { value: "05", meaning: "released" },
                        { value: "08", meaning: "rejected" }
                    ]
                },
                { name: "RequestedQuantity", label: "Requested quantity", type: "Edm.Decimal", hint: "In BaseUnit" },
                { name: "ItemNetAmount", label: "Net amount", type: "Edm.Decimal", hint: "In PurReqnItemCurrency" },
                { name: "Plant", label: "Plant" },
                { name: "DeliveryDate", label: "Delivery date", type: "Edm.DateTime" }
            ], 24, 88, write ? ["RequestedQuantity", "DeliveryDate"] : [])
        );
        // Personal data: known to the catalogue, never readable.
        item.fields.push({
            name: "CreatedByUser", type: "Edm.String", label: "Created by", selectable: false,
            filterable: false, writable: false, hint: "", values: [], personal_data: true
        });
        item.navigations = [
            { name: "to_PurchaseReqnItemText", target: "A_PurchaseReqnItemText", collection: true, description: "" },
            { name: "to_PurchaseReqnAcctAssgmt", target: "A_PurReqnAcctAssgmt", collection: true, description: "" },
            { name: "to_PurchaseReqnDeliveryAddress", target: "A_PurReqAddDelivery", collection: false, description: "" },
            {
                name: "to_PurchaseRequisition", target: "A_PurchaseRequisitionHeader", collection: false,
                description: "The header of this item."
            }
        ];
        item.examples = [
            {
                description: "Items awaiting release in one plant",
                filter: "PurReqnReleaseStatus eq 'B' and Plant eq '1010'",
                select: ["PurchaseRequisition", "PurchaseRequisitionItem", "ItemNetAmount"], orderby: "", top: 20
            },
            {
                description: "All items of one requisition", filter: "PurchaseRequisition eq '0010000123'",
                select: [], orderby: "PurchaseRequisitionItem", top: null
            }
        ];
        return [
            item,
            FakeBackend.odataEntitySet(
                "A_PurchaseRequisitionHeader", "Requisition header",
                "Number, document type and description only. Everything else is on the items.",
                ["PurchaseRequisition"], ["list", "get"],
                FakeBackend.odataFields([{ name: "PurchaseRequisition", label: "Purchase requisition" }], 4, 4)
            ),
            FakeBackend.odataEntitySet(
                "A_PurReqnAcctAssgmt", "Account assignment",
                "Cost centre, G/L account, WBS element and order per item.",
                itemKeys.concat(["PurchaseReqnAcctAssgmtNumber"]), ["list"],
                FakeBackend.odataFields([
                    { name: "PurchaseRequisition" }, { name: "PurchaseRequisitionItem" },
                    { name: "PurchaseReqnAcctAssgmtNumber" }
                ], 11, 37)
            ),
            FakeBackend.odataEntitySet(
                "A_PurchaseReqnItemText", "Item text", "The requester's justification text for one item.",
                itemKeys.concat(["DocumentText"]), write ? ["list", "get", "create", "update"] : ["list", "get"],
                FakeBackend.odataFields([
                    { name: "PurchaseRequisition" }, { name: "PurchaseRequisitionItem" }, { name: "DocumentText" },
                    { name: "Language" }, { name: "NoteDescription", label: "Text" }
                ], 5, 5, write ? ["NoteDescription"] : [])
            ),
            // Imported but not described yet: no readable field, so no operation.
            FakeBackend.odataEntitySet(
                "A_PurReqAddDelivery", "Delivery address", "", itemKeys, [],
                FakeBackend.odataFields([{ name: "PurchaseRequisition" }, { name: "PurchaseRequisitionItem" }], 0, 31)
            )
        ];
    }

    private makeODataService(
        input: ODataServiceInput, usedBy: ODataUsedBy[] = []
    ): ODataService {
        return {
            ...input, kind: input.kind ?? "odata", id: this.nextId++, created_at: "2026-10-05T08:00:00+00:00",
            updated_at: "2026-10-05T08:00:00+00:00",
            counts: { entity_sets: 0, operations: 0 }, has_write: false, used_by: usedBy
        };
    }

    /** `ODataService.to_dict()`: counts and has_write follow the definition,
     *  and `kind` is always there (`odata` for a row stored without one). */
    private static odataDict(service: ODataService): ODataService {
        const definition: ODataDefinition = service.definition;
        const writes: ODataEntityOp[] = ["create", "update", "delete"];
        const kind = service.kind ?? "odata";
        return {
            ...service,
            kind,
            counts: { entity_sets: definition.entity_sets.length, operations: definition.operations.length },
            has_write: definition.entity_sets.some((e) => e.operations.some((op) => writes.indexOf(op) !== -1))
                // `operation_is_write` in agents/odata/models.py: a read is
                // `changes_data: false` (exactly) sent with GET, or a GET
                // function import of a generic service, whatever its flag.
                || definition.operations.some((o) => o.enabled === true
                    && !(kind === "generic" && o.kind === "function_import" && o.http_method === "GET")
                    && !(o.changes_data === false && o.http_method === "GET")),
            uncallable_operations: FakeBackend.odataUncallable(service)
        };
    }

    /**
     * `uncallable_operations` in agents/odata/calls.py, as far as the fake
     * needs it: the ENABLED operations no agent can call, with the first
     * reason of `CALL_REFUSALS` (agents/odata/client.py) that holds. The
     * type rules (`bound_key_type`, `parameter_type`) are reduced to
     * `Edm.Binary`, the one type the fixtures use for them.
     */
    private static odataUncallable(service: ODataService): { name: string; reason: string }[] {
        const sets = service.definition.entity_sets;
        const out: { name: string; reason: string }[] = [];
        service.definition.operations.filter((o) => o.enabled === true).forEach((operation) => {
            const kinds = service.odata_version === "v4" ? ["action", "function"] : ["function_import"];
            const bound = operation.bound_to === null || operation.bound_to === undefined
                ? undefined : sets.filter((e) => e.name === operation.bound_to)[0];
            const parameters = operation.parameters ?? [];
            let reason = "";
            if (kinds.indexOf(operation.kind) === -1) {
                reason = "calls_not_available";
            } else if (operation.bound_to !== null && operation.bound_to !== undefined && !bound) {
                reason = "bound_set_missing";
            } else if (bound && bound.keys.length === 0) {
                reason = "bound_set_without_key";
            } else if (bound && service.odata_version === "v2"
                && bound.keys.some((key) => !parameters.some((p) => p.name === key.name))) {
                reason = "key_not_declared";
            } else if (bound && bound.keys.some((key) => key.type === "Edm.Binary")) {
                reason = "bound_key_type";
            } else if (parameters.some((p) => p.required && p.type === "Edm.Binary")) {
                reason = "parameter_type";
            }
            if (reason) {
                out.push({ name: operation.name, reason });
            }
        });
        return out;
    }

    /** `ODataService.to_summary()`: the same without the definition. */
    private static odataSummary(service: ODataService): ODataServiceSummary {
        const { definition, uncallable_operations: uncallable, ...summary } = FakeBackend.odataDict(service);
        void [definition, uncallable];
        return summary;
    }

    private static readonly ODATA_NAME_RE = /^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$/;
    // `_EXPECTED_RE` in agents/odata/admin_routes.py, as a full match (in
    // JS `$` does not accept a trailing newline). The server then compares
    // instants; this fake compares the text, which is the same for a client
    // that hands back what it was given.
    private static readonly ODATA_EXPECTED_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})?$/;
    private static readonly ODATA_DESTINATION_RE = /^[A-Za-z0-9_.-]{1,200}$/;
    private static readonly ODATA_NAME_MSG = "String should match pattern '^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$'";
    private static readonly ODATA_DESTINATION_MSG = "String should match pattern '^[A-Za-z0-9_.-]{1,200}$'";
    private static readonly ODATA_PAYLOAD_KEYS = [
        "name", "kind", "title", "purpose", "not_for", "destination", "user_context", "odata_version",
        "service_path", "enabled", "definition", "metadata_fetched_at"
    ];
    private static readonly ODATA_DUPLICATE_KEYS = ["name", "title", "destination", "user_context"];

    /** `create_odata_service` in agents/db.py: the one text for a taken name,
     * on create and on duplicate. */
    private static odataNameTaken(name: string): string {
        return `Service name '${name}' already exists`;
    }

    /** `confine_service_path` in agents/odata/urls.py, in its order and with
     * its messages (none of which repeats the value). "" means accepted. */
    private static odataPathProblem(value: string): string {
        const control = (ch: string) => ch.charCodeAt(0) < 0x20 || (ch.charCodeAt(0) >= 0x7f && ch.charCodeAt(0) <= 0x9f);
        if (!value) {
            return "service_path is required";
        }
        if (value.length > 512) {
            return "service_path must be at most 512 characters";
        }
        if (value.split("").some(control)) {
            return "service_path must not contain control characters";
        }
        if (/\s/.test(value)) {
            return "service_path must not contain whitespace";
        }
        if (value.indexOf("\\") !== -1) {
            return "service_path must not contain a backslash";
        }
        if (value.indexOf("://") !== -1) {
            return "service_path is a path, not a URL; the host comes from the destination";
        }
        if (value.charAt(0) !== "/") {
            return "service_path must start with '/'";
        }
        if (/[?#]/.test(value)) {
            return "service_path must not contain '?' or '#'; query parameters belong in the destination";
        }
        if (value.indexOf("%") !== -1) {
            return "service_path must not contain '%'";
        }
        if (value.charAt(value.length - 1) === "/") {
            return "service_path must not end with '/'";
        }
        if (value.indexOf("//") !== -1) {
            return "service_path must not contain '//'";
        }
        if (value.indexOf("..") !== -1 || value.split("/").indexOf(".") !== -1) {
            return "service_path must not contain '.' or '..' segments";
        }
        return "";
    }

    /** pydantic's `strip_whitespace`: Unicode White_Space off both ends.
     * Not JS `trim()`, which leaves U+0085 and takes U+FEFF. */
    private static odataStrip(value: string): string {
        const space = "[\\t\\n\\v\\f\\r \\u0085\\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000]";
        return value.replace(new RegExp(`^${space}+|${space}+$`, "g"), "");
    }

    /** What the catalogue answers (409) to an update whose
     * `expected_updated_at` is not the stored `updated_at`. */
    public static odataChangedElsewhere(name: string): string {
        return `Service '${name}' was changed since it was loaded; reload it and save again`;
    }

    /** A new `updated_at`, never the one a service already has. */
    private odataStamp = Date.parse("2026-10-05T09:00:00Z");
    private nextODataStamp(): string {
        this.odataStamp += 1000;
        return new Date(this.odataStamp).toISOString().replace(".000Z", "+00:00");
    }

    /** A stripped string of 1..max characters, in pydantic's words. */
    private static odataLength(value: string, max: number): string {
        const length = FakeBackend.odataStrip(value).length;
        if (length < 1) {
            return "String should have at least 1 character";
        }
        return length > max ? `String should have at most ${max} characters` : "";
    }

    /** `_one_line` in agents/odata/models.py: no control character
     * (category Cc) and no line or paragraph separator (Zl, Zp). */
    private static odataOneLine(field: string, value: string): string {
        const control = (ch: string) => ch.charCodeAt(0) < 0x20 || (ch.charCodeAt(0) >= 0x7f && ch.charCodeAt(0) <= 0x9f);
        return value.split("").some((ch) => control(ch) || ch === "\u2028" || ch === "\u2029")
            ? `Value error, ${field} must be one line of text without control characters` : "";
    }

    /** One `<key>: <problem>` per string field that is missing (when
     * required), not a string, or refused by `check`. */
    private static odataText(
        data: Record<string, unknown>, key: string, required: boolean,
        check: (value: string) => string, problems: string[]
    ): void {
        const value = data[key];
        if (value === undefined) {
            if (required) {
                problems.push(`${key}: Field required`);
            }
            return;
        }
        const problem = typeof value === "string" ? check(value) : "Input should be a valid string";
        if (problem) {
            problems.push(`${key}: ${problem}`);
        }
    }

    private static odataExtras(data: Record<string, unknown>, known: string[], problems: string[]): void {
        Object.keys(data).filter((key) => known.indexOf(key) === -1).forEach((key) => {
            // `_loc` in agents/odata/models.py: a key is the client's own
            // text, so it is repeated only when it looks like a field name.
            const shown = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(key) ? key : "<unknown field>";
            problems.push(`${shown}: Extra inputs are not permitted`);
        });
    }

    // `EDM_NAME_RE` in agents/odata/models.py.
    private static readonly ODATA_EDM_RE = /^[A-Za-z_][A-Za-z0-9_.]{0,127}$/;

    /** An EDM name, in pydantic's words. */
    private static odataEdm(value: unknown): string {
        return typeof value === "string" && FakeBackend.ODATA_EDM_RE.test(value)
            ? "" : "String should match pattern '^[A-Za-z_][A-Za-z0-9_.]{0,127}$'";
    }

    /** A string of `min`..`max` characters (not stripped), in pydantic's
     * words. Left out, the server's default applies. */
    private static odataMax(value: unknown, max: number, min = 0): string {
        const text = typeof value === "string" ? value : "";
        if (text.length < min) {
            return "String should have at least 1 character";
        }
        return text.length > max ? `String should have at most ${max} characters` : "";
    }

    /** `EntitySetDef._confined_segment`: one URL segment, or empty. */
    private static odataSegment(value: string): string {
        return !value || (/^[A-Za-z0-9_.-]{1,128}$/.test(value) && value.indexOf("..") === -1 && value !== ".")
            ? "" : "Value error, path must be one URL segment of letters, digits, '_', '.' and '-' "
                + "(empty = the entity set name)";
    }

    /** The first rule of `EntitySetDef._consistent` the entity set breaks. */
    private static odataEntitySetProblem(entitySet: ODataEntitySet): string {
        const who = `entity set '${entitySet.name}'`;
        const fields = entitySet.fields ?? [];
        const keys = entitySet.keys ?? [];
        const names = fields.map((f) => f.name);
        const duplicate = names.filter((name, i) => names.indexOf(name) !== i)[0];
        if (duplicate !== undefined) {
            return `duplicate field '${duplicate}' in ${who}`;
        }
        const first = (list: string[]) => list.filter((name, i) => list.indexOf(name) !== i)[0];
        const navigation = first((entitySet.navigations ?? []).map((n) => n.name));
        if (navigation !== undefined) {
            return `duplicate navigation '${navigation}' in ${who}`;
        }
        const key = first(keys.map((k) => k.name));
        if (key !== undefined) {
            return `duplicate key '${key}' in ${who}`;
        }
        const strayKey = keys.filter((key) => names.indexOf(key.name) === -1)[0];
        if (strayKey) {
            return `key '${strayKey.name}' of ${who} is not one of its fields`;
        }
        for (const op of entitySet.operations ?? []) {
            if ((op === "get" || op === "update" || op === "delete") && !keys.length) {
                return `${who} has '${op}' but no key`;
            }
            if ((op === "list" || op === "get") && !fields.some((f) => f.selectable)) {
                return `${who} has '${op}' but no selectable field`;
            }
            if ((op === "create" || op === "update") && !fields.some((f) => f.writable)) {
                return `${who} has '${op}' but no writable field`;
            }
        }
        return "";
    }

    /**
     * The cross-field rules of a definition (agents/odata/models.py), with
     * the server's `loc` and text. Like pydantic, an entity set is checked as
     * a whole only when its fields passed, and the definition as a whole only
     * when everything in it passed. The per-value rules of an entity set
     * (EDM names, text lengths, one-line texts, value meanings, example
     * queries) are mirrored too: the entity set dialog builds those values
     * (`ENTITY_CASES` in test/unit/odataRuleCases.ts holds both sides to
     * them). Of the operations: the names an operation gives for the entity
     * set it is bound to or returns must be entity sets of the definition
     * (`REMOVAL_CASES` in the same file). Not mirrored: the size cap and the
     * other operation rules.
     */
    private static odataDefinitionProblems(definition: unknown): string[] {
        if (definition === undefined) {
            // No default: a payload without the key is refused, so that an
            // update can never replace the stored definition by an empty one.
            return ["definition: Field required"];
        }
        if (definition === null || typeof definition !== "object" || Array.isArray(definition)) {
            return ["definition: Input should be a valid dictionary or instance of ServiceDefinition"];
        }
        const problems: string[] = [];
        // StrictBool everywhere: "true", "false", 1 and 0 are refused.
        const flags = (loc: string, source: unknown, keys: string[]) => {
            const data = (source ?? {}) as Record<string, unknown>;
            keys.forEach((key) => {
                if (data[key] !== undefined && typeof data[key] !== "boolean") {
                    problems.push(`${loc}.${key}: Input should be a valid boolean`);
                }
            });
        };
        const entitySets = (definition as Partial<ODataDefinition>).entity_sets ?? [];
        entitySets.forEach((entitySet, i) => {
            const before = problems.length;
            const at = `definition.entity_sets.${i}`;
            // The values first, in the order of the model's fields; pydantic
            // checks a model as a whole only when its values passed.
            const say = (loc: string, problem: string) => {
                if (problem) {
                    problems.push(`${at}.${loc}: ${problem}`);
                }
            };
            say("name", FakeBackend.odataEdm(entitySet.name));
            say("title", FakeBackend.odataMax(entitySet.title, 120) || FakeBackend.odataOneLine("title", entitySet.title ?? ""));
            say("path", FakeBackend.odataSegment(entitySet.path ?? ""));
            say("description", FakeBackend.odataMax(entitySet.description, 600));
            (entitySet.keys ?? []).forEach((key, k) => {
                say(`keys.${k}.name`, FakeBackend.odataEdm(key.name));
                say(`keys.${k}.type`, FakeBackend.odataMax(key.type ?? "Edm.String", 200, 1));
            });
            if ((entitySet.fields ?? []).length > 500) {
                say("fields", `List should have at most 500 items after validation, not ${(entitySet.fields ?? []).length}`);
            }
            (entitySet.fields ?? []).forEach((field, j) => {
                const loc = `definition.entity_sets.${i}.fields.${j}`;
                const own = problems.length;
                say(`fields.${j}.name`, FakeBackend.odataEdm(field.name));
                say(`fields.${j}.type`, FakeBackend.odataMax(field.type ?? "Edm.String", 200, 1));
                say(`fields.${j}.label`, FakeBackend.odataMax(field.label, 120) || FakeBackend.odataOneLine("label", field.label ?? ""));
                flags(loc, field, ["selectable", "filterable", "writable"]);
                say(`fields.${j}.hint`, FakeBackend.odataMax(field.hint, 300));
                (field.values ?? []).forEach((pair, v) => {
                    say(`fields.${j}.values.${v}.value`,
                        FakeBackend.odataMax(pair.value, 64, 1) || FakeBackend.odataOneLine("value", pair.value));
                    say(`fields.${j}.values.${v}.meaning`,
                        FakeBackend.odataMax(pair.meaning, 200, 1) || FakeBackend.odataOneLine("meaning", pair.meaning));
                });
                flags(loc, field, ["personal_data"]);
                if (problems.length === own && field.filterable && !field.selectable) {
                    problems.push(
                        `${loc}: Value error, field '${field.name}' is `
                        + "filterable but not selectable; a filterable field must also be selectable"
                    );
                }
            });
            (entitySet.navigations ?? []).forEach((navigation, k) => {
                say(`navigations.${k}.name`, FakeBackend.odataEdm(navigation.name));
                say(`navigations.${k}.target`, FakeBackend.odataEdm(navigation.target));
                flags(`definition.entity_sets.${i}.navigations.${k}`, navigation, ["collection"]);
                say(`navigations.${k}.description`, FakeBackend.odataMax(navigation.description, 300));
            });
            (entitySet.examples ?? []).forEach((example, k) => {
                say(`examples.${k}.description`, FakeBackend.odataMax(example.description, 200, 1));
                say(`examples.${k}.filter`, FakeBackend.odataMax(example.filter, 1000));
                (example.select ?? []).forEach((name, n) => {
                    say(`examples.${k}.select.${n}`, FakeBackend.odataMax(name, 128));
                });
                say(`examples.${k}.orderby`, FakeBackend.odataMax(example.orderby, 300));
                const top: unknown = example.top;
                if (typeof top === "number" && !Number.isInteger(top)) {
                    say(`examples.${k}.top`, "Input should be a valid integer, got a number with a fractional part");
                } else if (typeof top === "number" && top < 1) {
                    say(`examples.${k}.top`, "Input should be greater than or equal to 1");
                }
            });
            const problem = problems.length === before ? FakeBackend.odataEntitySetProblem(entitySet) : "";
            if (problem) {
                problems.push(`definition.entity_sets.${i}: Value error, ${problem}`);
            }
        });
        ((definition as Partial<ODataDefinition>).operations ?? []).forEach((operation, m) => {
            (operation.parameters ?? []).forEach((parameter, p) => {
                flags(`definition.operations.${m}.parameters.${p}`, parameter, ["required"]);
            });
            flags(`definition.operations.${m}`, operation, ["enabled", "changes_data"]);
        });
        if (!problems.length) {
            const names = entitySets.map((e) => e.name);
            const duplicate = names.filter((name, i) => names.indexOf(name) !== i)[0];
            const operations = (definition as Partial<ODataDefinition>).operations ?? [];
            // One refusal, the first in the server's order.
            const dangling = operations.map((operation) => {
                if (operation.bound_to !== null && operation.bound_to !== undefined && names.indexOf(operation.bound_to) === -1) {
                    return `bound_to '${operation.bound_to}' of operation '${operation.name}' is not an entity set of this service`;
                }
                if (operation.returns && names.indexOf(operation.returns.entity_set) === -1) {
                    return `returns entity set '${operation.returns.entity_set}' of operation '${operation.name}' `
                        + "is not an entity set of this service";
                }
                return "";
            }).filter(Boolean)[0];
            if (duplicate !== undefined) {
                problems.push(`definition: Value error, duplicate entity set '${duplicate}'`);
            } else if (dangling) {
                problems.push(`definition: Value error, ${dangling}`);
            }
        }
        return problems;
    }

    /**
     * What `validate_odata_service` refuses, as the list of `<loc>: <msg>`
     * the real route joins with "; " into the 422's string detail. Empty
     * means the payload is accepted. Never contains a refused value.
     *
     * Without this the fake would store whatever a form sends, and a journey
     * could pass against input the real backend refuses.
     */
    private static validateODataPayload(body: Record<string, unknown> | undefined): string[] {
        const data = body ?? {};
        const problems: string[] = [];
        const flag = (key: string) => {
            if (data[key] !== undefined && typeof data[key] !== "boolean") {
                problems.push(`${key}: Input should be a valid boolean`);
            }
        };
        FakeBackend.odataText(data, "name", true, (v) => (
            FakeBackend.ODATA_NAME_RE.test(v) ? "" : FakeBackend.ODATA_NAME_MSG
        ), problems);
        // `Literal["odata", "generic"] = "odata"`: left out is odata.
        if (data.kind !== undefined && data.kind !== "odata" && data.kind !== "generic") {
            problems.push("kind: Input should be 'odata' or 'generic'");
        }
        // Stripped, measured, and only then held to one line: what
        // surrounds a title or purpose is gone before `_one_line` runs.
        FakeBackend.odataText(data, "title", true, (v) => (
            FakeBackend.odataLength(v, 120) || FakeBackend.odataOneLine("title", FakeBackend.odataStrip(v))
        ), problems);
        FakeBackend.odataText(data, "purpose", true, (v) => (
            FakeBackend.odataLength(v, 200) || FakeBackend.odataOneLine("purpose", FakeBackend.odataStrip(v))
        ), problems);
        FakeBackend.odataText(data, "not_for", false, (v) => (
            v.length > 200 ? "String should have at most 200 characters" : FakeBackend.odataOneLine("not_for", v)
        ), problems);
        FakeBackend.odataText(data, "destination", true, (v) => (
            FakeBackend.ODATA_DESTINATION_RE.test(v) ? "" : FakeBackend.ODATA_DESTINATION_MSG
        ), problems);
        flag("user_context");
        if (data.odata_version === undefined) {
            problems.push("odata_version: Field required");
        } else if (data.odata_version !== "v2" && data.odata_version !== "v4") {
            problems.push("odata_version: Input should be 'v2' or 'v4'");
        }
        FakeBackend.odataText(data, "service_path", true, (v) => {
            const problem = FakeBackend.odataPathProblem(v);
            return problem ? `Value error, ${problem}` : "";
        }, problems);
        flag("enabled");
        FakeBackend.odataDefinitionProblems(data.definition).forEach((problem) => problems.push(problem));
        FakeBackend.odataExtras(data, FakeBackend.ODATA_PAYLOAD_KEYS, problems);
        // `_kinds_match_version`, an after-validator: it runs only on a
        // payload whose fields all passed, and says it at `kind`.
        if (!problems.length && data.kind === "generic" && data.odata_version !== "v2") {
            problems.push("kind: a generic service is OData V2");
        }
        return problems;
    }

    /** What `DuplicateBody` (agents/odata/admin_routes.py) refuses: the new
     * name by the same rule as a service's, and nothing but the four keys. */
    private static validateODataDuplicate(body: Record<string, unknown> | undefined): string[] {
        const data = body ?? {};
        const problems: string[] = [];
        FakeBackend.odataText(data, "name", true, (v) => (
            FakeBackend.ODATA_NAME_RE.test(v) ? "" : FakeBackend.ODATA_NAME_MSG
        ), problems);
        if (data.title !== null) {
            FakeBackend.odataText(data, "title", false, (v) => FakeBackend.odataLength(v, 120), problems);
        }
        if (data.destination !== null) {
            FakeBackend.odataText(data, "destination", false, (v) => (
                FakeBackend.ODATA_DESTINATION_RE.test(v) ? "" : FakeBackend.ODATA_DESTINATION_MSG
            ), problems);
        }
        if (data.user_context !== undefined && data.user_context !== null && typeof data.user_context !== "boolean") {
            problems.push("user_context: Input should be a valid boolean");
        }
        FakeBackend.odataExtras(data, FakeBackend.ODATA_DUPLICATE_KEYS, problems);
        return problems;
    }

    /** The 422 of the catalogue routes: ONE string, "<loc>: <msg>; ...",
     * not FastAPI's `detail[]` -- that array would echo each refused input. */
    private refused(problems: string[]): Promise<Response> {
        return this.json({ detail: problems.join("; ") }, 422);
    }

    /** A validated payload as the server stores it: title and purpose
     * stripped, what is optional filled in with the model's defaults. Call
     * only after `validateODataPayload` accepted the body. */
    private static odataInput(body: Record<string, unknown> | undefined): ODataServiceInput {
        const input = (body ?? {}) as Partial<ODataServiceInput>;
        return {
            name: String(input.name), kind: input.kind === "generic" ? "generic" : "odata",
            title: FakeBackend.odataStrip(String(input.title)),
            purpose: FakeBackend.odataStrip(String(input.purpose)), not_for: input.not_for ?? "",
            destination: String(input.destination), user_context: input.user_context === true,
            odata_version: input.odata_version === "v4" ? "v4" : "v2",
            service_path: String(input.service_path), enabled: input.enabled !== false,
            // Always there: `validateODataPayload` refuses a payload
            // without a definition. A PUT is a full replacement, so a form
            // sends the definition it loaded even when only a General field
            // changed.
            definition: {
                entity_sets: input.definition?.entity_sets ?? [],
                operations: input.definition?.operations ?? []
            },
            metadata_fetched_at: input.metadata_fetched_at ?? null
        };
    }

    /**
     * The offer in `metadataPreview` compared with a stored definition
     * (`undefined`: nothing to compare with, so everything is new), as
     * `build_preview` in agents/odata/preview.py compares: names, field
     * types and key names of the STORED service. `removed_*` are left alone
     * (null) when the fixture says `removed_complete: false`.
     */
    private odataPreview(stored: ODataDefinition | undefined): ODataMetadataPreview {
        const offer = this.metadataPreview;
        const entitySets = offer.entity_sets.map((offered) => {
            const known = stored?.entity_sets.filter((e) => e.name === offered.name)[0];
            if (!known) {
                return {
                    ...offered, status: "new" as const, new_fields: [], new_fields_total: 0, removed_fields: [],
                    changed_keys: false, changed_types: []
                };
            }
            const have = known.fields.map((f) => f.name);
            const names = offered.fields.map((f) => f.name);
            const added = names.filter((name) => have.indexOf(name) === -1);
            // A fixture can name removed fields of a cut set itself.
            const removed = offered.truncated && offered.removed_fields.length
                ? offered.removed_fields : have.filter((name) => names.indexOf(name) === -1);
            const types = known.fields.filter((f) => {
                const said = offered.fields.filter((o) => o.name === f.name)[0];
                return !!said && said.type !== (f.type ?? "Edm.String");
            }).map((f) => f.name);
            const keys = known.keys.map((k) => k.name).join("\n") !== offered.keys.map((k) => k.name).join("\n");
            return {
                ...offered, new_fields: added, new_fields_total: added.length, removed_fields: removed,
                changed_keys: keys, changed_types: types,
                status: added.length || removed.length || types.length || keys ? "changed" as const : "in_service" as const
            };
        });
        const operations = offer.operations.map((offered) => ({
            ...offered,
            status: stored?.operations.some((o) => o.name === offered.name) ? "in_service" as const : "new" as const
        }));
        const complete = offer.removed_complete !== false;
        const left = offer.skipped.filter((s) => s.kind === "entity_set").map((s) => s.entity_set);
        const removedSets = !complete ? null : (stored?.entity_sets ?? []).map((e) => e.name)
            .filter((name) => !offer.entity_sets.some((e) => e.name === name) && left.indexOf(name) === -1);
        const removedOperations = !complete ? null : (stored?.operations ?? []).map((o) => o.name)
            .filter((name) => !offer.operations.some((o) => o.name === name));
        const skippedStored = (stored?.entity_sets ?? []).filter((e) => left.indexOf(e.name) !== -1)
            .map((e) => ({ name: e.name, reason: offer.skipped.filter((s) => s.entity_set === e.name)[0].reason }));
        return {
            ...offer, entity_sets: entitySets, operations,
            removed_entity_sets: removedSets, removed_operations: removedOperations, removed_complete: complete,
            skipped_stored_entity_sets: skippedStored,
            summary: {
                entity_sets: entitySets.length, operations: operations.length,
                in_service: entitySets.filter((e) => e.status === "in_service").length,
                changed: entitySets.filter((e) => e.status === "changed").length,
                skipped: offer.totals.skipped,
                removed_entity_sets: removedSets ? removedSets.length : null,
                removed_operations: removedOperations ? removedOperations.length : null,
                skipped_stored_entity_sets: skippedStored.length
            }
        };
    }

    /** An entity set of a `$metadata` answer (`_entity_set` in
     *  agents/odata/preview.py) offering the fields and navigations of
     *  `entitySet`; the comparison keys are placeholders (`odataPreview`). */
    public static previewEntitySet(entitySet: ODataEntitySet, label = ""): ODataPreviewEntitySet {
        return {
            name: entitySet.name, path: entitySet.name, entity_type: entitySet.entity_type, label,
            keys: entitySet.keys.map((k) => ({ name: k.name, type: k.type })), keys_total: entitySet.keys.length,
            fields: entitySet.fields.map((f) => ({
                name: f.name, type: f.type, label: f.label,
                declared: { filterable: true, creatable: false, updatable: false }
            })),
            fields_total: entitySet.fields.length,
            navigations: entitySet.navigations.map((n) => ({ name: n.name, target: n.target, collection: n.collection })),
            navigations_total: entitySet.navigations.length,
            declared: { creatable: false, updatable: false, deletable: false },
            status: "new", new_fields: [], new_fields_total: 0, removed_fields: [],
            changed_keys: false, changed_types: [], truncated: false
        };
    }

    /** An operation of a `$metadata` answer (`_operation` there), with the
     *  suggestion `_changes_data` makes for its kind and method. */
    public static previewOperation(
        operation: Pick<ODataPreviewOperation, "name" | "kind" | "http_method"> & Partial<ODataPreviewOperation>
    ): ODataPreviewOperation {
        const known = !(operation.kind === "function_import" && operation.http_method === "GET");
        const parameters = operation.parameters ?? [];
        return {
            qualified_name: "", bound_to: null, label: "", status: "new", truncated: false,
            suggested: { changes_data: operation.kind !== "function", known, returns: null },
            ...operation, parameters, parameters_total: parameters.length
        };
    }

    /**
     * What a write of an agent does with its `builtin:odata` entries, as far
     * as the journeys need it: `_validate_odata_entry` (agents/admin.py)
     * refuses an `allow_write` that is no boolean and an entry without
     * services, `check_odata_services` (agents/db.py) a name the catalogue
     * lacks, and `_clean_odata_entry` stores `allow_write` only when it is
     * `true`. `_redact_servers` then echoes `has_client_secret: false` on
     * the block in every answer. Returns the refusal, or "" after rewriting
     * the entries in `body` to what is stored.
     */
    private storeODataEntries(body: Record<string, unknown> | undefined): string {
        const servers = (body?.mcp_servers ?? []) as { url: string; oauth?: Record<string, unknown> }[];
        const entries = servers.filter((server) => String(server.url).trim().toLowerCase() === "builtin:odata");
        if (entries.length > 1) {
            return "an agent may have at most one builtin:odata entry; list every service in that entry's oauth.services";
        }
        for (const entry of entries) {
            const oauth = entry.oauth ?? {};
            if (oauth.allow_write !== undefined && oauth.allow_write !== null && typeof oauth.allow_write !== "boolean") {
                return "oauth.allow_write must be the JSON boolean true or false; a string or a number does not open writes";
            }
            const services = oauth.services;
            if (!Array.isArray(services) || services.length === 0) {
                return "builtin:odata requires oauth.services: the names of the catalogue services this agent may use (at least one)";
            }
            const missing = (services as string[]).filter((name) => !this.odataServices.some((s) => s.name === name));
            if (missing.length) {
                return `unknown OData service ${missing.map((name) => `'${name}'`).join(", ")}`;
            }
            entry.oauth = { services: services.slice(), ...(oauth.allow_write === true ? { allow_write: true } : {}), has_client_secret: false };
        }
        return "";
    }

    private seedOData(): void {
        const user = (agent: Agent, allowWrite = false): ODataUsedBy => ({
            agent_id: agent.id, agent: agent.name, enabled: agent.enabled,
            expose_api: agent.expose_api, api_slug: agent.api_slug, allow_write: allowWrite
        });
        const [btp, gmail] = this.agents;
        const path = "/sap/opu/odata/sap/API_PURCHASEREQ_PROCESS_SRV";
        const partnerKeys = ["BusinessPartner"];

        this.odataServices = [
            // Signed-in user, read-only: what a chat agent uses.
            this.makeODataService({
                name: "purchase-requisitions", title: "Purchase requisitions",
                purpose: "Read requisitions and their items to judge an approval", not_for: "",
                destination: "S4_ODATA_USER", user_context: true, odata_version: "v2", service_path: path,
                enabled: true, metadata_fetched_at: "2026-10-05T07:30:00+00:00",
                definition: { entity_sets: FakeBackend.requisitionEntitySets(false), operations: [] }
            }, [user(gmail)]),
            // The same service through a technical user, with writes: for jobs.
            this.makeODataService({
                name: "purchase-requisitions-jobs", title: "Purchase requisitions (jobs)",
                purpose: "Nightly checks and release of requisitions",
                not_for: "Purchase orders, contracts or supplier master data: use the matching service",
                destination: "S4_ODATA_TECH", user_context: false, odata_version: "v2", service_path: path,
                enabled: true, metadata_fetched_at: "2026-10-05T07:30:00+00:00",
                definition: {
                    entity_sets: FakeBackend.requisitionEntitySets(true),
                    operations: [{
                        name: "ReleaseItem", qualified_name: "", title: "Release item", kind: "function_import",
                        http_method: "POST", bound_to: "A_PurchaseRequisitionItem",
                        parameters: [
                            { name: "PurchaseRequisition", type: "Edm.String", required: true },
                            { name: "PurchaseRequisitionItem", type: "Edm.String", required: true },
                            { name: "ReleaseCode", type: "Edm.String", required: true }
                        ],
                        description: "Releases one requisition item with a release code.",
                        enabled: true, changes_data: true
                    }]
                }
            }, [user(btp, true)]),
            this.makeODataService({
                name: "business-partners", title: "Business partners",
                purpose: "Look up suppliers and their addresses", not_for: "",
                destination: "S4_ODATA_USER", user_context: true, odata_version: "v2",
                service_path: "/sap/opu/odata/sap/API_BUSINESS_PARTNER", enabled: true,
                metadata_fetched_at: "2026-10-04T15:00:00+00:00",
                definition: {
                    entity_sets: [
                        FakeBackend.odataEntitySet(
                            "A_BusinessPartner", "Business partner", "Name, category and grouping of a partner.",
                            partnerKeys, ["list", "get"],
                            FakeBackend.odataFields([{ name: "BusinessPartner", label: "Business partner" }], 6, 20)
                        ),
                        FakeBackend.odataEntitySet(
                            "A_Supplier", "Supplier", "Supplier-specific data of a partner.",
                            ["Supplier"], ["list", "get"],
                            FakeBackend.odataFields([{ name: "Supplier", label: "Supplier" }], 5, 12)
                        ),
                        FakeBackend.odataEntitySet(
                            "A_BusinessPartnerAddress", "Address", "Postal addresses of a partner.",
                            partnerKeys.concat(["AddressID"]), ["list"],
                            FakeBackend.odataFields([{ name: "BusinessPartner" }, { name: "AddressID" }], 8, 30)
                        )
                    ],
                    operations: []
                }
            }, [user(btp), user(gmail)]),
            // Disabled, V4, used by nobody: the one a journey can delete.
            this.makeODataService({
                name: "purchase-requisitions-v4", title: "Purchase requisitions (V4)",
                purpose: "Same object over the V4 API", not_for: "",
                destination: "S4_ODATA_USER", user_context: true, odata_version: "v4",
                service_path: "/sap/opu/odata4/sap/api_purchaserequisition_2/srvd_a2x/sap/purchaserequisition/0001",
                enabled: false, metadata_fetched_at: null,
                definition: {
                    entity_sets: [
                        FakeBackend.odataEntitySet(
                            "PurchaseReqn", "Requisition", "The requisition header.",
                            ["PurchaseRequisition"], ["list", "get"],
                            FakeBackend.odataFields([{ name: "PurchaseRequisition" }], 4, 9)
                        ),
                        FakeBackend.odataEntitySet(
                            "PurchaseReqnItem", "Requisition item", "The items of a requisition.",
                            ["PurchaseRequisition", "PurchaseRequisitionItem"], ["list", "get"],
                            FakeBackend.odataFields(
                                [{ name: "PurchaseRequisition" }, { name: "PurchaseRequisitionItem" }], 10, 60
                            )
                        )
                    ],
                    operations: [
                        {
                            name: "Release", qualified_name: "com.sap.gateway.srvd_a2x.purchaserequisition.v0001.Release",
                            title: "Release", kind: "action", http_method: "POST", bound_to: "PurchaseReqnItem",
                            parameters: [{ name: "ReleaseCode", type: "Edm.String", required: true }],
                            description: "", enabled: false, changes_data: true
                        },
                        {
                            name: "Reject", qualified_name: "com.sap.gateway.srvd_a2x.purchaserequisition.v0001.Reject",
                            title: "Reject", kind: "action", http_method: "POST", bound_to: "PurchaseReqnItem",
                            parameters: [], description: "", enabled: false, changes_data: true
                        },
                        {
                            name: "GetReleaseStrategy",
                            qualified_name: "com.sap.gateway.srvd_a2x.purchaserequisition.v0001.GetReleaseStrategy",
                            title: "Release strategy", kind: "function", http_method: "GET",
                            bound_to: "PurchaseReqnItem", parameters: [], description: "",
                            enabled: false, changes_data: false
                        }
                    ]
                }
            })
        ];

        // What $metadata of the requisition service offers: the five entity
        // sets and the function import of the jobs service, with two fields
        // on the item that no stored service has yet. `status`, `new_fields`,
        // `removed_fields` and `summary` are placeholders here: every answer
        // computes them against the service the request names (odataPreview).
        const jobs = this.odataServices[1].definition;
        const labels: Record<string, string> = {
            A_PurchaseRequisitionItem: "Purchase requisition item",
            A_PurchaseRequisitionHeader: "Purchase requisition",
            A_PurReqnAcctAssgmt: "Account assignment",
            A_PurchaseReqnItemText: "Item text",
            A_PurReqAddDelivery: "Delivery address"
        };
        const previewSets = jobs.entity_sets.map((e) => {
            const offered = FakeBackend.previewEntitySet(e, labels[e.name]);
            offered.declared.updatable = e.name !== "A_PurReqAddDelivery";
            return offered;
        });
        previewSets[0].fields = previewSets[0].fields.concat([
            { name: "PurReqnOrigin", type: "Edm.String", label: "Origin of requisition",
              declared: { filterable: true, creatable: false, updatable: true } },
            { name: "LastChangeDateTime", type: "Edm.DateTimeOffset", label: "Last changed on",
              declared: { filterable: true, creatable: false, updatable: false } }
        ]);
        previewSets[0].fields_total = previewSets[0].fields.length;
        this.metadataPreview = {
            fetched_at: "2026-10-05T09:00:00+00:00",
            entity_sets: previewSets,
            operations: jobs.operations.map((o) => FakeBackend.previewOperation({
                name: o.name, qualified_name: o.qualified_name, kind: o.kind, http_method: o.http_method,
                bound_to: o.bound_to, parameters: o.parameters
            })),
            // One element the parser left out (`ParsedMetadata.skipped`), so
            // the import dialog has an "n elements skipped" to show. Set it
            // to [] in a journey for the ordinary case.
            skipped: [{
                kind: "property", entity_set: "A_PurReqnAcctAssgmt", position: 38, reason: "invalid_type",
                entity_type: "API_PURCHASEREQ_PROCESS_SRV.A_PurReqnAcctAssgmtType"
            }],
            removed_entity_sets: [], removed_operations: [], removed_complete: true,
            skipped_stored_entity_sets: [],
            summary: {
                entity_sets: 5, operations: 1, in_service: 0, changed: 0, skipped: 1,
                removed_entity_sets: 0, removed_operations: 0, skipped_stored_entity_sets: 0
            },
            truncated: false,
            totals: { entity_sets: 5, operations: 1, skipped: 1 },
            warnings: []
        };
        this.testResult = {
            ok: true, code: null, status: 200, duration_ms: 412, service: "purchase-requisitions-jobs",
            enabled: true, read: "list", target: "A_PurchaseRequisitionItem", rows: 1,
            identity: "technical", per_user: false, destination: "S4_ODATA_TECH",
            auth_type: "BasicAuthentication", proxy_type: "OnPremise", message: "", warnings: []
        };
    }

    /**
     * The eight routes of /admin/api/odata, answering what
     * agents/odata/admin_routes.py answers, in its order of checks.
     * Undefined: not an OData call.
     *
     * Not mirrored: 413 for an oversized body, and 424 "signed-in user
     * required" from `metadata` and `test` (no JWT bound with `user_context`
     * on) -- the fake has no session, so a journey reaches a 424 only
     * through `failNext`.
     */
    private handleOData(
        path: string, method: string, body: Record<string, unknown> | undefined
    ): Promise<Response> | undefined {
        if (path === "odata/metadata" && method === "POST") {
            // Compared with the stored service the request names; without
            // `service` everything is new. An unknown `service` is the 404
            // of `api_preview_odata_metadata`, before anything is fetched.
            let answer: () => Promise<Response>;
            if (body?.service === undefined || body.service === null) {
                const preview = this.odataPreview(undefined);
                answer = () => this.json(preview);
            } else {
                const compared = this.odataServices.filter((s) => s.name === body.service)[0];
                const preview = compared ? this.odataPreview(compared.definition) : undefined;
                answer = () => preview ? this.json(preview) : this.json({ detail: "Service not found" }, 404);
            }
            if (this.metadataHeld) {
                return new Promise<Response>((resolve) => {
                    this.heldMetadata.push(() => resolve(answer()));
                });
            }
            return answer();
        }
        if (path === "odata/services" && method === "GET") {
            const answer = (): Promise<Response> => {
                const sorted = this.odataServices.slice().sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
                return this.json(sorted.map((s) => FakeBackend.odataSummary(s)));
            };
            if (this.catalogueHeld) {
                return new Promise<Response>((resolve) => {
                    this.heldCatalogue.push(() => resolve(answer()));
                });
            }
            return answer();
        }
        if (path === "odata/services" && method === "POST") {
            const problems = FakeBackend.validateODataPayload(body);
            if (problems.length) {
                return this.refused(problems);
            }
            const input = FakeBackend.odataInput(body);
            if (this.odataServices.some((s) => s.name === input.name)) {
                return this.json({ detail: FakeBackend.odataNameTaken(input.name) }, 409);
            }
            const created = this.makeODataService(input);
            this.odataServices.push(created);
            return this.json(FakeBackend.odataDict(created), 201);
        }
        const match = /^odata\/services\/([^/]+)(\/duplicate|\/test)?$/.exec(path);
        if (!match) {
            return undefined;
        }
        const name = decodeURIComponent(match[1]);
        const action = match[2] ?? "";
        const notFound = () => this.json({ detail: "Service not found" }, 404);
        // A name that cannot be a service name is the same 404 as an unknown
        // one, before the body is looked at (`_service_name`).
        if (!FakeBackend.ODATA_NAME_RE.test(name)) {
            return notFound();
        }
        const index = this.odataServices.findIndex((s) => s.name === name);
        const stored = this.odataServices[index];
        if (action === "/test" && method === "POST") {
            // `TestCallBody`: at most `entity_set`, which must be an entity
            // set of the service with List on (422 with a stable code).
            if (!stored) {
                return notFound();
            }
            const extra = Object.keys(body ?? {}).filter((key) => key !== "entity_set")[0];
            if (extra !== undefined) {
                return this.refused([`${extra}: Extra inputs are not permitted`]);
            }
            const wanted = body?.entity_set;
            if (wanted !== undefined && wanted !== null) {
                const target = stored.definition.entity_sets.filter((e) => e.name === wanted)[0];
                if (!target || target.operations.indexOf("list") === -1) {
                    return this.json(
                        { detail: target ? "list is not enabled for this entity set" : "not an entity set of this service" },
                        422, { "X-OData-Error": target ? "operation_disabled" : "unknown_target" }
                    );
                }
            }
            return this.json(this.testResult);
        }
        if (action === "/duplicate" && method === "POST") {
            const problems = FakeBackend.validateODataDuplicate(body);
            if (problems.length) {
                return this.refused(problems);
            }
            if (!stored) {
                return notFound();
            }
            const copyName = String(body?.name);
            const { id, created_at, updated_at, counts, has_write, used_by, ...source } = stored;
            void [id, created_at, updated_at, counts, has_write, used_by];
            const given = (key: string) => body?.[key] !== undefined && body[key] !== null;
            const copyBody: Record<string, unknown> = {
                ...source,
                name: copyName,
                // `_copy_title`: "<title> (copy)", cut to fit the 120 limit.
                title: given("title") ? body?.title : `${source.title.substring(0, 113).trim()} (copy)`,
                destination: given("destination") ? body?.destination : source.destination,
                user_context: given("user_context") ? body?.user_context : source.user_context,
                definition: JSON.parse(JSON.stringify(source.definition)) as ODataDefinition
            };
            // The copy goes through the same gate as a new service.
            const copyProblems = FakeBackend.validateODataPayload(copyBody);
            if (copyProblems.length) {
                return this.refused(copyProblems);
            }
            if (this.odataServices.some((s) => s.name === copyName)) {
                return this.json({ detail: FakeBackend.odataNameTaken(copyName) }, 409);
            }
            const copy = this.makeODataService(FakeBackend.odataInput(copyBody));
            this.odataServices.push(copy);
            return this.json(FakeBackend.odataDict(copy), 201);
        }
        if (action === "" && method === "PUT") {
            // An update may say which version it was made from; that key is
            // not part of the payload.
            const { expected_updated_at: expected, ...payload } = body ?? {};
            const problems = FakeBackend.validateODataPayload(payload);
            if (expected !== undefined && expected !== null && typeof expected !== "string") {
                problems.push("expected_updated_at: Input should be a valid string");
            } else if (typeof expected === "string" && !FakeBackend.ODATA_EXPECTED_RE.test(expected)) {
                // `_expected_updated_at`: only the format the API emits
                // `updated_at` in; anything else is a 422, not a 409.
                problems.push("expected_updated_at: expected the updated_at this service was loaded with");
            }
            if (problems.length) {
                return this.refused(problems);
            }
            if (!stored) {
                return notFound();
            }
            const input = FakeBackend.odataInput(payload);
            if (input.name !== name) {
                return this.refused(["name cannot be changed; duplicate the service instead"]);
            }
            // Stale-write protection: the service was saved by someone else
            // since this client read it. Exact comparison of the ISO text
            // the GET answered; left out or null means "do not check".
            if (typeof expected === "string" && expected !== stored.updated_at) {
                return this.json({ detail: FakeBackend.odataChangedElsewhere(name) }, 409);
            }
            // A full replacement of the payload fields. `used_by` stays as
            // stored: the fake keeps it on the row for now; the task that
            // attaches services to agents derives it from the agents' server
            // entries, as `odata_service_referrers` does.
            this.odataServices[index] = { ...stored, ...input, updated_at: this.nextODataStamp() };
            return this.json({ ...FakeBackend.odataDict(this.odataServices[index]), ...this.reloadKeys() });
        }
        if (!stored) {
            return notFound();
        }
        if (action === "" && method === "GET") {
            return this.json(FakeBackend.odataDict(stored));
        }
        if (action === "" && method === "DELETE") {
            if (stored.used_by.length) {
                const agents = stored.used_by.map((u) => `'${u.agent}'`).join(", ");
                return this.json({ detail: `Service '${name}' is used by agent(s) ${agents}` }, 409);
            }
            this.odataServices.splice(index, 1);
            return this.noContent();
        }
        return undefined;
    }

    /**
     * What a destination service with two levels would list. Generic names
     * only. The two destinations the seeded services use are among them, so
     * that a stored service is the ordinary case: its destination is listed
     * and matches its identity. `S4_DEV` is the beginning of other names on
     * purpose: a combo box completes what is typed to the first item that
     * starts with it, and the field must keep what was typed all the same.
     */
    private seedDestinations(): void {
        const item = (name: string, over: Partial<ODataDestination>): ODataDestination => ({
            name, description: "", type: "HTTP", proxy_type: "Internet", authentication: "BasicAuthentication",
            level: "subaccount", user_propagating: false, usable: true, reason: null, notes: [],
            shadows_subaccount: false, ...over
        });
        const onPremise = { proxy_type: "OnPremise", notes: ["on_premise"] };
        this.destinationsMode = "ok";
        this.heldDestinations = [];
        this.metadataHeld = false;
        this.heldMetadata = [];
        this.catalogueHeld = false;
        this.heldCatalogue = [];
        this.odataDestinations = [
            item("S4_ODATA_USER", {
                ...onPremise, authentication: "PrincipalPropagation", user_propagating: true,
                description: "Development system, as the signed-in user"
            }),
            item("S4_ODATA_TECH", { ...onPremise, description: "Development system, technical user for jobs" }),
            item("S4_DEV", { authentication: "OAuth2ClientCredentials" }),
            item("S4_DEV_BASIC", { level: "instance", shadows_subaccount: true }),
            item("S4_DEV_USER", { authentication: "OAuth2SAMLBearerAssertion", user_propagating: true }),
            item("S4_DEV_RFC", { type: "RFC", authentication: "", usable: false, reason: "not_http" }),
            item("S4 DEV invalid", { usable: false, reason: "invalid_name" })
        ];
    }

    /** `list_destinations` in agents/odata/destinations.py: sorted by
     *  name, case-insensitively. */
    private destinationList(): ODataDestinationList {
        const lower = (item: ODataDestination) => item.name.toLowerCase();
        let items = this.odataDestinations.slice().sort((a, b) => (lower(a) < lower(b) ? -1 : lower(a) > lower(b) ? 1 : 0));
        const list: ODataDestinationList = { items, truncated: false, skipped: 0, warnings: [] };
        if (this.destinationsMode === "truncated") {
            // Some that can be used, so that the cut list still offers something.
            items = items.filter((entry) => entry.usable).slice(0, 3);
            return { ...list, items, truncated: true };
        }
        if (this.destinationsMode === "partial") {
            return {
                ...list,
                items: items.filter((entry) => entry.level === "instance"),
                warnings: [{
                    code: "level_unavailable", level: "subaccount", reason: "http_error", status: 500,
                    message: "the destinations of the subaccount could not be listed"
                }]
            };
        }
        return list;
    }

    /** GET odata/destinations (`api_list_odata_destinations`). */
    private answerDestinations(query: URLSearchParams): Promise<Response> {
        if (Array.from(query.keys()).length > 0) {
            return this.json({ detail: "query: this route takes no parameters" }, 422);
        }
        const answer = (): Promise<Response> => {
            if (this.destinationsMode === "unavailable") {
                return Promise.resolve(new Response(JSON.stringify({
                    detail: "no destination service is bound to this application, so its destinations "
                        + "cannot be listed; type the destination name instead"
                }), {
                    status: 503,
                    headers: { "Content-Type": "application/json", "X-OData-Error": "no_destination_service" }
                }));
            }
            return this.json(this.destinationList());
        };
        if (this.destinationsMode === "held") {
            return new Promise<Response>((resolve) => {
                this.heldDestinations.push(() => resolve(answer()));
            });
        }
        return answer();
    }

    private json(body: unknown, status = 200, headers: Record<string, string> = {}): Promise<Response> {
        return Promise.resolve(new Response(JSON.stringify(body), {
            status, headers: { "Content-Type": "application/json", ...headers }
        }));
    }

    /** Both delete endpoints really return 204; the fake must too, or the
     *  journeys would pass against behaviour the server does not have. */
    private noContent(outcome = this.reloadKeys()): Promise<Response> {
        return Promise.resolve(new Response(null, {
            status: 204,
            headers: {
                "X-OData-Reloaded": String(outcome.reloaded), "X-OData-Reload-Failed": String(outcome.reload_failed)
            }
        }));
    }

    /** `reloaded` / `reload_failed` as the reloading routes answer them. */
    private reloadKeys(): { reloaded: boolean; reload_failed: boolean } {
        return { reloaded: this.reloadOutcome === "reloaded", reload_failed: this.reloadOutcome === "failed" };
    }

    /** The same for an agent or skill create, update or delete, the
     *  orchestrator save and an import, which always reload the running
     *  agents: only `failed` is not `reloaded`. */
    private saveReloadKeys(): { reloaded: boolean; reload_failed: boolean } {
        const failed = this.reloadOutcome === "failed";
        return { reloaded: !failed, reload_failed: failed };
    }

    /**
     * What the server's gate refuses in a `builtin:sharepoint` upload folder
     * (`upload_config` and `check_entry` in agents/sharepoint_views.py) and in
     * the `builtin:ariba` event pins (`check_pin_list` in
     * agents/ariba_filter.py), with the server's field-and-rule texts.
     */
    private checkSharePointAribaEntries(body: Record<string, unknown> | undefined): HanaValidationDetail[] | null {
        const servers = (body?.mcp_servers ?? []) as { url: string; oauth?: Record<string, unknown> }[];
        const key = (url: string) => String(url).trim().replace(/\/+$/, "").toLowerCase();
        const refuse = (i: number, msg: string): HanaValidationDetail[] => (
            [{ loc: ["body", "mcp_servers", i], msg: `Value error, ${msg}`, type: "value_error" }]);
        const oneLine = (text: string) => !/[\p{C}\p{Zl}\p{Zp}]/u.test(text);
        for (let i = 0; i < servers.length; i++) {
            const cfg = servers[i].oauth ?? {};
            if (key(servers[i].url) === "builtin:sharepoint") {
                const hasPath = cfg.path !== undefined && cfg.path !== null;
                const hasViews = cfg.views !== undefined && cfg.views !== null;
                if (hasPath && !hasViews) {
                    return refuse(i, "oauth.views: required with oauth.path");
                }
                if (hasViews && !hasPath) {
                    return refuse(i, "oauth.path: required with oauth.views");
                }
                const folder = cfg.upload_folder;
                const rule = "oauth.upload_folder: must be the path of a folder below the library root, "
                    + "without \\ % ? # : * \" < > |, not ending in .xlsx";
                if (folder !== undefined && folder !== null) {
                    if (typeof folder !== "string" || !folder || folder.length > 400 || !oneLine(folder)
                        || folder.trim() !== folder || folder.normalize("NFC") !== folder
                        || /[\\%?#:*"<>|]/.test(folder) || /\.xlsx$/i.test(folder)
                        || folder.split("/").some((p) => p.trim() !== p || p === "" || p === "." || p === "..")) {
                        return refuse(i, rule);
                    }
                }
                if (cfg.allow_upload !== undefined && typeof cfg.allow_upload !== "boolean") {
                    return refuse(i, "oauth.allow_upload: must be true or false");
                }
                if (cfg.allow_upload === true && (folder === undefined || folder === null)) {
                    return refuse(i, "oauth.allow_upload: requires oauth.upload_folder");
                }
                if (!hasPath && (folder === undefined || folder === null)) {
                    return refuse(i, "oauth: needs a workbook (path and views) or an upload_folder");
                }
                // `documents_folder_of` and `register_config`: both need the
                // switch; the register is an object (its fields are the server's).
                const documents = cfg.documents_folder;
                if (documents !== undefined && documents !== null) {
                    if (typeof documents !== "string" || !documents || /\.xlsx$/i.test(documents)) {
                        return refuse(i, "oauth.documents_folder: must be the path of a folder below the "
                            + "library root, without \\ % ? # : * \" < > |, not ending in .xlsx");
                    }
                    if (cfg.allow_upload !== true) {
                        return refuse(i, "oauth.documents_folder: requires oauth.allow_upload");
                    }
                }
                const register = cfg.register;
                if (register !== undefined && register !== null) {
                    if (typeof register !== "object" || Array.isArray(register)) {
                        return refuse(i, "oauth.register: must be an object");
                    }
                    if (cfg.allow_upload !== true) {
                        return refuse(i, "oauth.register: requires oauth.allow_upload");
                    }
                }
            }
            if (key(servers[i].url) === "builtin:ariba") {
                for (const field of ["event_types", "event_statuses"]) {
                    const value = cfg[field];
                    if (value === undefined || value === null) {
                        continue;
                    }
                    if (!Array.isArray(value) || value.length < 1 || value.length > 10) {
                        return refuse(i, `oauth.${field}: a list of 1 to 10 texts`);
                    }
                    const bad = value.findIndex((item) => typeof item !== "string" || item.length < 1
                        || item.length > 60 || item.trim() !== item || item.normalize("NFC") !== item
                        || item.includes(",") || !oneLine(item));
                    if (bad > -1) {
                        return refuse(i, `oauth.${field}[${bad}]: a text of 1 to 60 characters on one line, `
                            + "in NFC, without a comma, edge whitespace or a control or format character");
                    }
                    if (new Set(value).size !== value.length) {
                        return refuse(i, `oauth.${field}: the texts must be distinct`);
                    }
                }
            }
        }
        return null;
    }

    /**
     * --- hana --- `builtin:hana` entries as the server's gate reads them
     * (`_validate_raw_hana_entry` in agents/admin.py, agents/hana/config.py):
     * at most one per agent, refused at `mcp_servers`; per entry the
     * system rules, refused at `mcp_servers[i]` with the field in the
     * message. An accepted entry is stored as the server stores it and
     * answered with its `has_client_secret: false` echo. Rewrites `body`.
     */
    private checkHanaEntries(body: Record<string, unknown> | undefined): HanaValidationDetail[] | null {
        type Server = { url: string; auth_mode?: string; oauth?: Record<string, unknown> };
        const servers = (body?.mcp_servers ?? []) as Server[];
        const isHana = (url: string) => String(url).trim().replace(/\/+$/, "").toLowerCase() === "builtin:hana";
        const refuse = (loc: (string | number)[], msg: string): HanaValidationDetail[] => (
            [{ loc: ["body", ...loc], msg: `Value error, ${msg}`, type: "value_error" }]);
        if (servers.filter((server) => isHana(server.url)).length > 1) {
            return refuse(["mcp_servers"], "mcp_servers: an agent may have at most one builtin:hana entry; "
                + "list every system it reads in that entry's oauth.systems");
        }
        const scripted = this.hanaRefuseNext;
        this.hanaRefuseNext = null;
        for (let i = 0; i < servers.length; i++) {
            if (!isHana(servers[i].url)) {
                continue;
            }
            const cfg = (servers[i].oauth ?? {}) as Record<string, unknown>;
            const systems = Array.isArray(cfg.systems) ? cfg.systems as Record<string, unknown>[] : [];
            if (systems.length === 0 || systems.length > 10) {
                return refuse(["mcp_servers", i], "oauth.systems: required, a list of 1 to 10 systems");
            }
            const seen: string[] = [];
            for (let n = 0; n < systems.length; n++) {
                const name = systems[n].name;
                if (typeof name !== "string" || !/^[a-z][a-z0-9_]{0,31}$/.test(name)) {
                    return refuse(["mcp_servers", i], `oauth.systems[${n}].name: required, 1-32 lower-case letters, `
                        + "digits or '_', starting with a letter");
                }
                if (seen.indexOf(name) > -1) {
                    return refuse(["mcp_servers", i], `oauth.systems[${n}].name: duplicate; each system name is listed once`);
                }
                seen.push(name);
                if (typeof systems[n].destination !== "string" || !/^[A-Za-z0-9_.-]{1,200}$/.test(systems[n].destination as string)) {
                    return refuse(["mcp_servers", i], `oauth.systems[${n}].destination: required, a destination name of `
                        + "1-200 letters, digits, '_', '.' or '-' without surrounding spaces");
                }
            }
            if (scripted && scripted.server === i) {
                return refuse(["mcp_servers", i], scripted.field === "name"
                    ? `oauth.systems[${scripted.system}].name: required, 1-32 lower-case letters, digits or '_', starting with a letter`
                    : `oauth.systems[${scripted.system}].destination: required, a destination name of 1-200 letters, `
                        + "digits, '_', '.' or '-' without surrounding spaces");
            }
            const stored: Record<string, unknown> = {
                systems: systems.map((system) => ({ name: system.name, destination: system.destination })),
                has_client_secret: false
            };
            if (cfg.allow_select_all !== undefined && cfg.allow_select_all !== null && typeof cfg.allow_select_all !== "boolean") {
                return refuse(["mcp_servers", i], "oauth.allow_select_all: must be the JSON boolean true or false; a string "
                    + "or a number does not set it");
            }
            if (cfg.allow_select_all === true && cfg.allow_select !== true) {
                return refuse(["mcp_servers", i], "oauth.allow_select_all: needs oauth.allow_select true; free SELECT on "
                    + "every schema extends Allow SELECT");
            }
            if (cfg.allow_select === true) {
                stored.allow_select = true;
            }
            if (cfg.allow_select_all === true) {
                stored.allow_select_all = true;
            }
            servers[i] = { ...servers[i], url: "builtin:hana", oauth: stored };
        }
        return null;
    }

    private handle(url: string, init?: RequestInit): Promise<Response> {
        const path = url.replace(/^backend\//, "").split("?")[0];
        const query = FakeBackend.queryOf(url);
        const method = init?.method ?? "GET";
        const body = init?.body ? JSON.parse(init.body as string) as Record<string, unknown> : undefined;
        this.requests.push(`${method} ${path}`);
        // A copy of what was sent: the routes below may rewrite `body` into
        // what is stored (`storeODataEntries`).
        this.bodies[`${method} ${path}`] = init?.body ? JSON.parse(init.body as string) as Record<string, unknown> : undefined;

        if (this.failNext && this.failNext.path === path
            && (!this.failNext.method || this.failNext.method === method)) {
            const failure = this.failNext;
            this.failNext = undefined;
            if (failure.network) {
                return Promise.reject(new TypeError("Failed to fetch"));
            }
            return this.json(failure.body, failure.status, failure.headers);
        }

        // Before the catalogue, which answers every other `data-catalog/...` path.
        const embeddings = this.embeddings.handle(path, method, body, (b, s, h) => this.json(b, s, h));
        if (embeddings) {
            return embeddings;
        }
        const catalogue = this.dataCatalog.handle(path, method, body, query, (b, s) => this.json(b, s),
            this.agents.map((agent) => agent.name));
        if (catalogue) {
            return catalogue;
        }
        const providers = this.modelProviders.handle(path, method, body, (b, s, h) => this.json(b, s, h),
            this.reloadKeys());
        if (providers) {
            return providers;
        }
        const prices = this.modelPrices.handle(path, method, body, (b, s, h) => this.json(b, s, h));
        if (prices) {
            return prices;
        }
        const cost = this.costMonths.handle(path, method, query, (b, s, h) => this.json(b, s, h));
        if (cost) {
            return cost;
        }
        const approvals = this.workflowApprovals.handle(path, method, body, query, (b, s, h) => this.json(b, s, h));
        if (approvals) {
            return approvals;
        }
        const ina = this.ina.handle(path, method, body, (b, s, h) => this.json(b, s, h), this.reloadKeys());
        if (ina) {
            return ina;
        }
        const connectors = this.connectors.handle(path, method, body, (b, s, h) => this.json(b, s, h), (name) => {
            const agent = this.agents.find((a) => a.name === name);
            return agent ? { tier: agent.tier ?? "basic", enabled: agent.enabled, servers: agent.mcp_servers ?? [] }
                : undefined;
        }, this.saveReloadKeys());
        if (connectors) {
            return connectors;
        }
        if (path === "whoami") {
            return this.json({ principal: "uuid-1234", label: "tester@example.com" });
        }
        if (path === "credential-health" && method === "GET") {
            // The shape of agents/admin.py `credential_health`: one user-token
            // entry per agent server, `problems` the ones neither valid nor
            // refreshable, destination servers listed apart.
            const checked = this.agents.length;
            return this.json({
                checked,
                healthy: checked - this.credentialProblems.length,
                problems: this.credentialProblems,
                destinations: []
            });
        }
        if (path === "config") {
            return this.json({ public_base_url: this.publicBaseUrl });
        }
        if (path === "agents" && method === "GET") {
            return this.json(this.agents.map((agent) => this.withOffers(agent)));
        }
        if ((path === "agents" && method === "POST") || (/^agents\/\d+$/.test(path) && method === "PUT")) {
            // `AgentPayload.tier` (agents/admin.py): absent keeps what is
            // stored, anything but basic / advanced is a 422 naming the field.
            if (body && "tier" in body && body.tier !== "basic" && body.tier !== "advanced") {
                return this.json({ detail: [{ loc: ["body", "tier"], msg: "Input should be 'basic' or 'advanced'",
                    type: "literal_error" }] }, 422);
            }
            // `AgentPayload.share_tools` (2.66.0): accepted and ignored; the
            // answer carries the derived column and `offered_as`.
            if (body) {
                delete body.share_tools;
            }
            // `builtin:git` (addendum h of the web chat design): at most one
            // entry per agent, refused at `mcp_servers` like the server's gate.
            const gitEntries = ((body?.mcp_servers ?? []) as { url: string }[])
                .filter((server) => String(server.url).trim().replace(/\/+$/, "").toLowerCase() === "builtin:git");
            if (gitEntries.length > 1) {
                return this.json({ detail: [{ loc: ["body", "mcp_servers"],
                    msg: "Value error, mcp_servers: an agent may have at most one builtin:git entry",
                    type: "value_error" }] }, 422);
            }
            // `AgentPayload.expose_joule`: refused for an agent with a
            // builtin:hana entry (the server's text names the rule, no value).
            if (body && body.expose_joule === true) {
                const stored = /^agents\/\d+$/.test(path)
                    ? this.agents.find((a) => a.id === Number(path.split("/")[1]))?.mcp_servers : undefined;
                const servers = (body.mcp_servers ?? stored ?? []) as { url: string }[];
                if (servers.some((server) => String(server.url).trim().replace(/\/+$/, "").toLowerCase() === "builtin:hana")) {
                    return this.json({ detail: [{ loc: ["body", "expose_joule"],
                        msg: "Value error, expose_joule: an agent with a builtin:hana entry cannot be offered to Joule",
                        type: "value_error" }] }, 422);
                }
            }
            const pinRefusal = this.checkSharePointAribaEntries(body);
            if (pinRefusal) {
                return this.json({ detail: pinRefusal }, 422);
            }
            const hanaRefusal = this.checkHanaEntries(body);
            if (hanaRefusal) {
                return this.json({ detail: hanaRefusal }, 422);
            }
            const refusal = this.storeODataEntries(body);
            if (refusal) {
                return this.json({ detail: refusal }, 422);
            }
        }
        if (path === "agents" && method === "POST") {
            const created = { ...this.makeAgent(String(body?.name)), ...body, id: this.nextId++ } as Agent;
            this.agents.push(created);
            return this.json({ ...this.withOffers(created), ...this.saveReloadKeys() }, 201);
        }
        if (/^agents\/\d+$/.test(path)) {
            const id = Number(path.split("/")[1]);
            const index = this.agents.findIndex((a) => a.id === id);
            if (method === "GET") {
                return this.json(this.withOffers(this.agents[index]));
            }
            if (method === "PUT") {
                this.agents[index] = { ...this.agents[index], ...body } as Agent;
                return this.json({ ...this.withOffers(this.agents[index]), ...this.saveReloadKeys() });
            }
            if (method === "DELETE") {
                this.agents.splice(index, 1);
                return this.noContent(this.saveReloadKeys());
            }
        }
        if (/^agents\/\d+\/run$/.test(path) && method === "POST") {
            // Like the server: acknowledge at once and record a running run,
            // which the next list call then shows.
            const agent = this.agents.find((a) => a.id === Number(path.split("/")[1]));
            if (!agent) {
                return this.json({ detail: "Agent not found" }, 404);
            }
            this.runNowCalls.push(path);
            const runId = `run-${this.nextId++}`;
            this.runs.unshift({
                id: runId, agent_id: agent.id, agent_name: agent.name, trigger: "manual",
                status: "running", started_at: new Date().toISOString(), finished_at: null,
                summary: null, error: null, notified: false, created_by: "tester", report: null
            });
            return this.json({ run_id: runId });
        }
        if (/^agents\/\d+\/credentials$/.test(path)) {
            return this.json(Number(path.split("/")[1]) === 100 ? this.credentials : []);
        }
        if (path === "skills" && method === "GET") {
            return this.json(this.skills);
        }
        if (path === "skills" && method === "POST") {
            const created = { ...body, id: this.nextId++, created_at: null, updated_at: null } as Skill;
            this.skills.push(created);
            return this.json({ ...created, ...this.saveReloadKeys() }, 201);
        }
        if (/^skills\/\d+$/.test(path)) {
            const id = Number(path.split("/")[1]);
            const index = this.skills.findIndex((s) => s.id === id);
            if (method === "GET") {
                return this.json(this.skills[index]);
            }
            if (method === "PUT") {
                this.skills[index] = { ...this.skills[index], ...body } as Skill;
                return this.json({ ...this.skills[index], ...this.saveReloadKeys() });
            }
            if (method === "DELETE") {
                this.skills.splice(index, 1);
                return this.noContent(this.saveReloadKeys());
            }
        }
        if (path === "runs" && method === "GET") {
            // Filtered and capped the way GET /admin/api/runs is.
            const agentId = query.get("agent_id");
            const limit = Number(query.get("limit") ?? 50);
            const runs = this.runs.filter((r) => agentId === null || r.agent_id === Number(agentId));
            return this.json(runs.slice(0, limit));
        }
        if (/^runs\/[^/]+$/.test(path)) {
            const id = path.split("/")[1];
            const run = this.runs.find((r) => r.id === id);
            return run ? this.json(run) : this.json({ detail: "Run not found" }, 404);
        }
        if (path === "workflows" && method === "GET") {
            // Mirrors Workflow.to_dict(): the list carries no branches/steps.
            return this.json(this.workflows.map(({ branches, steps, ...rest }) => rest));
        }
        if ((path === "workflows" && method === "POST") || (/^workflows\/\d+$/.test(path) && method === "PUT")) {
            const refusal = FakeBackend.fanOutConfigRefusal(body);
            if (refusal) {
                return this.json({ detail: refusal }, 422);
            }
            const timeoutRefusal = FakeBackend.runTimeoutRefusal(body);
            if (timeoutRefusal) {
                return this.json({ detail: [timeoutRefusal] }, 422);
            }
        }
        if (path === "workflows" && method === "POST") {
            const created = {
                ...this.makeWorkflow(String(body?.name)), ...body, id: this.nextId++
            } as WorkflowDetail;
            this.workflows.push(created);
            return this.json(created, 201);
        }
        if (/^workflows\/\d+$/.test(path)) {
            const id = Number(path.split("/")[1]);
            const index = this.workflows.findIndex((w) => w.id === id);
            if (method === "GET") {
                return this.json(this.workflows[index]);
            }
            if (method === "PUT") {
                this.workflows[index] = { ...this.workflows[index], ...body } as WorkflowDetail;
                return this.json(this.workflows[index]);
            }
            if (method === "DELETE") {
                this.workflows.splice(index, 1);
                return this.noContent();
            }
        }
        if (/^workflows\/\d+\/run$/.test(path)) {
            const workflow = this.workflows.find((w) => w.id === Number(path.split("/")[1]));
            this.runNowCalls.push(path);
            const runId = `wf-run-${this.nextId++}`;
            if (workflow) {
                this.workflowRuns.unshift({
                    run: {
                        id: runId, workflow_id: workflow.id, workflow_name: workflow.name,
                        trigger: "manual", status: "running",
                        started_at: new Date().toISOString(), finished_at: null,
                        items_total: 0, items_succeeded: 0, items_failed: 0, items_skipped: 0,
                        summary: null, error: null, created_by: "tester"
                    },
                    items: [],
                    steps: []
                });
            }
            return this.json({ run_id: runId });
        }
        if (path === "workflow-runs" && method === "GET") {
            const workflowId = query.get("workflow_id");
            const limit = Number(query.get("limit") ?? 50);
            const runs = this.workflowRuns
                .map((r) => r.run)
                .filter((r) => workflowId === null || r.workflow_id === Number(workflowId));
            return this.json(runs.slice(0, limit));
        }
        if (/^workflow-runs\/[^/]+$/.test(path)) {
            const id = path.split("/")[1];
            return this.json(this.workflowRuns.find((r) => r.run.id === id) ?? this.workflowRuns[0]);
        }
        if (path === "notifications" && method === "GET") {
            const seen = Date.parse(this.notificationsSeenAt);
            const items = this.notifications.map((item) => ({
                ...item, unread: Date.parse(item.finished_at) > seen
            }));
            const answer = {
                items,
                unread_count: items.filter((item) => item.unread).length + this.notificationsUnreadBeyondList,
                seen_at: this.notificationsSeenAt
            };
            if (this.holdNextNotifications) {
                this.holdNextNotifications = false;
                return new Promise<void>((resolve) => { this.heldNotifications.push(resolve); })
                    .then(() => this.json(answer));
            }
            return this.json(answer);
        }
        if (path === "notifications/seen" && method === "POST") {
            // As strict as the server: exactly `{up_to: <timestamp with a
            // zone>}`, anything else is refused. (The server also caps the
            // marker at its own clock; the fixtures have fixed dates, so the
            // fake does not.)
            const upTo = body?.up_to;
            const keys = Object.keys(body ?? {});
            if (keys.length !== 1 || typeof upTo !== "string"
                || !/(Z|[+-]\d\d:\d\d)$/.test(upTo) || isNaN(Date.parse(upTo))) {
                return this.json({ detail: "up_to must be a timestamp with a time zone" }, 422);
            }
            if (Date.parse(upTo) > Date.parse(this.notificationsSeenAt)) {
                this.notificationsSeenAt = upTo;
            }
            return this.json({ seen_at: this.notificationsSeenAt });
        }
        if (path === "reload" || path === "restart") {
            return this.json({ status: "ok" });
        }
        if (path === "model" && method === "GET") {
            return this.json({ ...this.llmModel, available: this.llmModel.available.slice() });
        }
        if (path === "model" && method === "PUT") {
            // agents/admin.py ModelPayload: stripped, and with a non-empty
            // list of models on offer a name outside it is a 422.
            const name = String(body?.model_name ?? "").trim();
            const offered = this.llmModel.available;
            if (name === "" || (offered.length > 0 && offered.indexOf(name) === -1)) {
                return this.json({
                    detail: [{ loc: ["body", "model_name"], msg: "Value error, model_name must be one of the models on offer", type: "value_error" }]
                }, 422);
            }
            this.llmModel.model_name = name;
            return this.json({ model_name: name, agents: this.agents.length, enabled: this.agents.length });
        }
        if (path === "orchestrator" && method === "GET") {
            return this.json({ instructions: "Delegate wisely." });
        }
        if (path === "orchestrator" && method === "PUT") {
            return this.json({ instructions: String(body?.instructions), ...this.saveReloadKeys() });
        }
        if (path === "export") {
            return this.json({ agents: [], skills: [], orchestrator_instructions: "", replace: false });
        }
        if (path === "import") {
            // The keys of `api_import`; what a journey wants reported about
            // the catalogue comes from `importAnswer`.
            return this.json({
                status: "imported", removed_odata_service_names: [], odata_identity_changes: [], warnings: [],
                ...this.importAnswer, ...this.saveReloadKeys()
            });
        }
        // --- odata ---
        if (path === "odata/destinations" && method === "GET") {
            return this.answerDestinations(query);
        }
        const odata = this.handleOData(path, method, body);
        if (odata) {
            return odata;
        }
        // --- where used ---
        // Derived from the agents and workflows above the way the server
        // derives it from its tables, so a journey that edits a peer list or
        // a step sees the change reflected here without a second fixture.
        if (/^agents\/\d+\/where-used$/.test(path)) {
            const id = Number(path.split("/")[1]);
            const agent = this.agents.find((a) => a.id === id);
            if (!agent) {
                return this.json({ detail: "Agent not found" }, 404);
            }
            return this.json({
                agent: { id: agent.id, name: agent.name },
                peers: this.agents
                    .filter((a) => a.id !== agent.id && (a.peers ?? []).indexOf(agent.name) !== -1)
                    .map((a) => ({ id: a.id, name: a.name, enabled: a.enabled })),
                workflows: this.workflows
                    .filter((w) => w.steps.some((s) => s.agent_name === agent.name))
                    .map((w) => ({
                        id: w.id, name: w.name, api_slug: w.api_slug || null, enabled: w.enabled,
                        steps: w.steps
                            .filter((s) => s.agent_name === agent.name)
                            .map((s) => ({ position: s.position, branch_key: s.branch_key }))
                    }))
            });
        }
        return this.json({ detail: `unhandled ${method} ${path}` }, 404);
    }
}
