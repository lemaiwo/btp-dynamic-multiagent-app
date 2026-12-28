# SAP BTP Dynamic Multi-Agent

Multi-agent Pydantic AI application that manages SAP BTP. **Agents are
defined dynamically at runtime**: an administrator can create, edit, and
delete specialist agents through a web UI, point each one at a BTP-hosted
MCP server, and reload the orchestrator without redeploying. The chat UI
and admin UI are both protected by XSUAA.

> **About `docs/`:** the connector setup guides, the workflow design spec
> and the UI5/AI Core notes referenced from this README, `CLAUDE.md` and
> the module docstrings live in a `docs/` folder that is **intentionally
> not in this public repository**. They name real landscapes (CF orgs and
> spaces, approuter hosts, destination names, OAuth client ids), so
> `docs/` is gitignored and kept in the operator's local working copy next
> to the `.mtaext` files. If you are setting the app up elsewhere, ask the
> operator for that copy; the module docstrings under `agents/` carry the
> parts that are safe to publish.

## Architecture

```
User  -->  Approuter (XSUAA)  -->  FastAPI app
                                       |
                                       +-- /      --> stock pydantic-ai chat UI
                                       +-- /chat  --> web chat (agents/webchat) --> Dynamic Orchestrator Agent
                                       |                |
                                       |                +-- Specialist A --> MCP server A
                                       |                +-- Specialist B --> MCP server B
                                       |                +-- ...
                                       |
                                       +-- /admin --> Agent CRUD + reload/restart
                                                       (scope: admin)
                                                       |
                                                       +-- PostgreSQL (config)
```

- **Dynamic registry**: Agent configs live in PostgreSQL. On startup and
  on every reload, the orchestrator and its delegation tools are rebuilt
  from the database.
- **JWT forwarding**: The approuter forwards the user's XSUAA JWT to the
  backend. A middleware binds the token to a contextvar which the MCP
  httpx client auth reads for every outgoing call — the MCP server sees
  the caller's own identity.
- **XSUAA-secured admin**: The `/admin` routes require the
  `$XSAPPNAME.admin` scope (role collection *Agent Administrator*, see
  `xs-security.json`).
- **Import / export**: Full configuration can be dumped as JSON and
  re-imported, either merging or fully replacing the current set.

## Prerequisites

- Python 3.11+ (`runtime.txt` deploys 3.13 on Cloud Foundry; the suites
  run on both)
- SAP AI Core service instance with access to Generative AI Hub
- Optional: a local PostgreSQL instance. Without one the app falls back
  to a SQLite file (`agents_registry.db`) in the project root.
- Node.js 20+ and npm: `mbt build` runs `npm ci && npm run build:ui5` for
  the UI5 admin app, and the JavaScript test suites need it too. Only the
  Python backend alone runs without it.

## Local development

### 1. Clone and set up a virtual environment

```bash
git clone <this-repo>
cd btp-multiagent-app
python -m venv .venv
source .venv/bin/activate        # Linux/macOS
.venv\Scripts\activate           # Windows
pip install -r requirements.txt
```

### 2. Configure environment variables

```bash
cp .env.example .env
```

Edit `.env` and fill in your SAP AI Core credentials. You can use
either individual variables or a single service-key JSON blob — see
`.env.example` for both options.

Relevant variables:

| Variable             | Purpose                                                                                         |
|----------------------|-------------------------------------------------------------------------------------------------|
| `AICORE_*`           | SAP AI Core Generative AI Hub credentials (required).                                           |
| `DATABASE_URL`       | Optional. Async SQLAlchemy URL, e.g. `postgresql+asyncpg://user:pw@localhost:5432/agents`. Defaults to a local SQLite file. |
| `MCP_URL_ALLOWLIST`  | Optional. Comma-separated URL prefixes; restricts which MCP servers admins can register.        |
| `CALLBACK_PORT`      | Optional. Local OAuth2 callback port for interactive MCP login (default `3000`).                |
| `PORT`               | Optional. HTTP port (default `7932`).                                                           |
| `CHAT_MAX_FILE_BYTES` | Optional. Largest chat upload per file, in bytes (default 10 MiB). Raise it for `builtin:reconcile` workbooks and CSVs. |
| `CHAT_ATTACHMENT_MAX_CHARS` | Optional. Characters of an upload's extracted text put into the prompt (default `200000`, minimum `1000`; a lower value cuts input tokens of every chat agent). |

### 3. Run the app

```bash
python app.py
```

Open:

- **Chat (stock pydantic-ai UI):** <http://127.0.0.1:7932/>
- **Web chat (conversations, uploads, Word/PDF/Excel output):** <http://127.0.0.1:7932/chat>
- **Admin:** <http://127.0.0.1:7932/admin>
- **Health check:** <http://127.0.0.1:7932/healthz>

### UI5 admin (preview)

A SAPUI5 rebuild of the admin UI is available at `/ui5admin`. It is **not** a
replacement yet — `/admin` remains the supported admin interface. See
`docs/UI5_ADMIN.md` (local, not in repo) and `ui5-admin/` in the tree below.

On first startup the database is empty, so the app imports
[`agents.seed.json`](./agents.seed.json) which contains the Cloud Foundry,
BTP platform, and audit log agents from the previous hard-coded setup.
You can also re-import this file at any time via the admin UI's
**Import config** button.

> **Local auth:** XSUAA validation is skipped when no `VCAP_SERVICES`
> binding is present, so everyone is treated as an admin. Do not
> expose the local server publicly. If you want to simulate an
> XSUAA-protected admin, run behind a local approuter or put a
> reverse proxy in front that injects a Bearer token.

> **MCP login locally:** Without a `VCAP_APPLICATION` binding the MCP
> clients use the interactive **authorization_code** flow. On first
> use, each MCP server opens a browser window pointing at
> <http://localhost:3000/callback>; authorize in the browser and
> return to the chat. Tokens are cached in `.tokens-<agent>.json` in
> the project root.

### 4. First steps in the UI

1. Open <http://127.0.0.1:7932/admin>.
2. You should see the seeded agent(s).
3. Click **+ New agent**, fill in name / description / instructions /
   MCP URL, save.
4. Optionally define reusable **skills** in the Skills panel (name,
   description, content) and attach them to agents from the agent's
   edit dialog. Attached skills are listed in the specialist's system
   prompt and the full content is loaded on demand through a
   `load_skill` tool, so large instructions don't inflate every request.
5. Click **Reload agents** — the orchestrator is rebuilt in place and
   the new specialist is available in the chat without restarting.
   **Saving an agent, skill or workflow never rebuilds anything on its
   own**: after every edit that should reach the chat or the next
   scheduled run (a changed instruction, a toolset's send switch, a new
   peer) press **Reload** (in the UI5 admin: Settings → Reload, or
   `POST /admin/api/reload`).
6. Use **Export config** to download a JSON snapshot, or **Import
   config** to load a saved configuration (merge or replace). Skills
   are included in exports and imported before agents.

#### Deep agents

The agent form has a collapsible **Deep agent** section (UI5 admin: the
*Deep agent* panel). Enabling it gives that specialist the
[deepagents](https://github.com/langchain-ai/deepagents)-style working
method on top of its MCP servers, built-ins, skills and peers, each part
switchable on its own:

- **Planning** — `write_todos` / `read_todos`. The prompt tells the
  agent to plan before non-trivial work and keep the list updated.
- **Scratchpad** — `ls` / `read_file` / `write_file` / `edit_file` on
  an in-memory file tree that exists only for that run (200 files,
  256 KB per file, 4 MB in total), so long tool outputs and drafts stay
  out of the context window. Nothing in it is shown to the user.
- **Sub-agents** — `task(description, instructions="")` runs an
  ephemeral pydantic-ai agent with the same model and toolsets and a
  fresh context, and returns its final text. Sub-agents share the
  parent's plan and scratchpad; **Max concurrent sub-agents** (1–20)
  bounds how many run at once and **Max sub-agent depth** (1–3) says
  whether they may spawn sub-agents of their own. **Sub-agent
  instructions** replaces the default sub-agent system prompt.

Sub-agents are not specialists: they are created on the fly, never
registered, and invisible to the orchestrator and to peers. The config
round-trips through export/import and the seed file as `"deep": {...}`;
a bundle without the key keeps whatever is stored, like `peers` and
`model_name`. Implementation: `agents/deep.py`.

### 5. Running the tests

None of the suites needs an external service: the Python ones boot the
real FastAPI app over an ASGI transport with SAP AI Core and MCP stubbed,
and store state in throwaway SQLite files. `.github/workflows/ci.yml`
runs everything below except the Playwright scripts.

```bash
# Python unit + API tests: registry, auth, OAuth2, connectors (Gmail,
# Outlook, Teams, Slack, Jira, SAP notes), workflows, A2A, admin API.
# pytest.ini sets asyncio_mode=auto and testpaths=tests, so no flags.
pip install pytest pytest-asyncio
pytest

# Admin template contract test for templates/admin.html (HTML structure,
# `node --check` on the inline JS, every fetch() replayed against the app).
python tests/test_admin_ui.py

# Run-report rendering + DOMPurify sanitising, on jsdom (root package.json).
npm ci
node tests/test_report_render.mjs
node tests/test_report_sanitize.mjs

# UI5 admin: TypeScript check, then QUnit units + OPA5 journeys in
# headless Chrome via karma (ui5-admin/karma.conf.js).
npm --prefix ui5-admin ci
npm --prefix ui5-admin test

# UI5 admin end-to-end against a real backend on an isolated database
# (Playwright; see ui5-admin/playwright.config.ts).
npm --prefix ui5-admin run test:e2e

# Chat UI scripts (progress panel, heartbeat, OAuth auto-continue). Not in
# CI: templates/chat.html loads the pydantic-ai chat bundle from
# cdn.jsdelivr.net, so they need a browser with CDN access and a running
# local server.
python tests/test_chat_progress_ui.py
python tests/test_chat_heartbeat_ui.py
python tests/test_chat_oauth_autocontinue_ui.py
```

`ruff check` (`ruff.toml`: E, F, I at 100 columns) is advisory for now;
CI runs it without failing the build until the pre-existing findings
are worked off.

### 6. Resetting state

- Delete `agents_registry.db` to wipe the SQLite registry and trigger
  a fresh seed on next start.
- Delete `.tokens-*.json` files to force a fresh OAuth handshake with
  the MCP servers.

## Deploy to SAP BTP Cloud Foundry

### Build

```bash
mbt build
cf deploy mta_archives/pydantic-agent_<version>.mtar   # <version> is `version:` in mta.yaml
```

`mbt build` needs Node.js: the `ui5-admin` module is built with
`npm ci && npm run build:ui5` and uploaded to the HTML5 Application
Repository. Landscape-specific values (routes, the AI Core resource
group, `PUBLIC_BASE_URL`/`A2A_PUBLIC_URL`, `A2A_AGENT_VERSION`) go in a
gitignored `<landscape>.mtaext` passed to `cf deploy -e`.

This creates/binds:

| Resource            | Service            | Purpose                     |
|---------------------|--------------------|-----------------------------|
| `aicore-service`    | `aicore`           | LLM via Generative AI Hub   |
| `uaa-service`       | `xsuaa`            | Auth for chat + admin       |
| `agent-registry-db` | `postgresql-db`    | Dynamic agent configuration |

After deploy, assign the **Agent Administrator** role collection to your
user in the BTP cockpit (chat-only users get **Agent User**; the Joule
technical user gets **Agent A2A Client**), then open `/admin` on the
approuter URL.

> **`xs-security.json` redirect URIs are landscape pins.** The
> `oauth2-configuration.redirect-uris` list names the CF domains this app
> has been deployed to; XSUAA refuses the login redirect for any other
> domain. Deploying to a new landscape means adding its
> `https://*.cfapps.<landscape>.hana.ondemand.com/**` there (or overriding
> the whole list in your `.mtaext`); the existing entries are kept because
> removing one breaks login on that landscape.

### Optional: CF API restart

The admin UI exposes a **Restart app** button that performs an in-memory
reload of the orchestrator and, if configured, also triggers a real CF
app restart via the CF API. To enable the CF API restart, bind a
user-provided service called `cf-api` with credentials
`{"username": "...", "password": "..."}` for a technical user that has
the SpaceDeveloper role on this space. If not configured, the in-memory
reload alone is sufficient for newly added agents to take effect.

### MCP URL allow-list

By default, only HTTPS URLs ending in `*.hana.ondemand.com` may be
registered as MCP servers. Set the `MCP_URL_ALLOWLIST` env var (in
`mta.yaml` or `cf set-env`) to a comma-separated list of URL prefixes
for tighter control.

### MCP authentication modes

Each MCP server or built-in toolset is registered with one of six auth
modes (`AgentConfig.auth_mode`, see `agents/db.py`):

| Mode          | When to use                                                                 | How the call authenticates                                              |
|---------------|------------------------------------------------------------------------------|-------------------------------------------------------------------------|
| `jwt`         | BTP servers that **trust this app's XSUAA** (same subaccount / granted scope) | This app's XSUAA JWT is forwarded on every request                      |
| `oauth2`      | Servers with their **own** authorization server; `builtin:gmail`, `builtin:outlook`, `builtin:teams` as the signed-in user | Per-user OAuth2 authorization_code (sign in once; tokens stored per user) |
| `none`        | Public servers and `builtin:sapnotes` (NVD)                                  | No token is sent                                                        |
| `app_only`    | `builtin:outlook` / `builtin:teams` as the application (service mailbox, read-only Teams) | OAuth2 client_credentials with the registration's own secret; `mailbox` names the target |
| `destination` | Every built-in (`builtin:jira` and `builtin:slack` only take this mode); app-level or **as the signed-in user** | The BTP destination named in the config holds the URL and credential; nothing is stored here. With `user_context` the destination service exchanges the user's JWT for the target's token -- see [Destinations for built-in connectors](#destinations-for-built-in-connectors) |
| `session`     | `builtin:sapnotedetail` (me.sap.com)                                         | A browser session cookie stored by an operator (`scripts/sap_session.py`) |

The UI5 admin's toolset dropdown offers only the modes each built-in can
actually run with (`ui5-admin/webapp/model/builtins.ts`).

#### Destinations for built-in connectors

Every built-in toolset can reach its API through a **BTP destination**
instead of holding a credential in this app. The server's config block is
then just `{"destination": "<name>", "user_context": true|false}` plus the
built-in's usual pinned keys (`mailbox`, `team`, `channels`, `lookback`,
`recipients`, `min_score`, ...). The destination supplies the URL -- the
API host itself, or a proxy such as API Management in front of it; the
config block can never change the host -- and the credential.

`user_context` decides **whose** credential that is:

| `user_context` | Who the tools act as | Destination `Authentication` types that work | Trust needed on the identity side |
|---|---|---|---|
| `false` (default) | The application. Same rules as `app_only`: `builtin:outlook`/`builtin:gmail` need `mailbox`, `builtin:teams` is read-only. Scheduled runs need this. | `OAuth2ClientCredentials`; `NoAuthentication` with a static `URL.headers.Authorization` (Slack's bot token); `NoAuthentication` with `URL.headers.Cookie` (`builtin:sapnotedetail`) or `URL.headers.apiKey` (`builtin:sapnotes`) | None beyond the app registration the destination's client id belongs to |
| `true` | **The signed-in user**: Graph `/me`, Gmail `users/me`, Teams posts under the user's name. Chat only -- scheduled and API-triggered runs carry no user token and fail with a clear error (no sign-in loop). | `OAuth2UserTokenExchange`, `OAuth2JWTBearer`, `OAuth2SAMLBearerAssertion` (`PrincipalPropagation` for on-premise via the Cloud Connector) | The target's identity provider must trust the token the destination service presents: for Microsoft Graph, a federation or an Entra ID app that accepts the IAS/XSUAA-issued assertion (OAuth2SAMLBearerAssertion) or a JWT-bearer trust; for Google, a Workspace-side trust to IAS. In BTP, set up IAS as the subaccount's trust and configure the destination with the IdP's token service URL and the target audience; the destination's owner does this once |

**How the per-user flow works.** On every tool call the app resolves the
destination (`GET /destination-configuration/v1/destinations/{name}`) with
its own destination-service token. When `user_context` is on it also sends
the request-bound user JWT as the `X-user-token` header; the destination
service then performs the token exchange / assertion for that user and
returns an `authTokens` entry that is *that user's* token for the target.
Results are cached per principal (bounded, 256 entries, until the token
nears expiry) and separately from the app-level entry, so two users never
share a token. A 401 from the target drops that user's entry and retries
once. Implementation: `agents/destination.py` (resolver) and
`agents/destination_auth.py` (`DestinationAuth`, the httpx auth every
destination-backed built-in uses; Jira and Slack keep their own resolver
calls).

`GET /admin/api/credential-health` lists every destination-mode server
under `destinations`, resolved with the app token, as `resolvable`,
`error` (the service's message, never a header) or `unbound` (no
destination service binding), and warns when a `user_context` server sits
on an app-level `Authentication` type -- every user would share one
mailbox.

**Worked example: Outlook as the signed-in user (Graph, user token
exchange).**

1. In the subaccount, establish trust to your Identity Authentication (IAS)
   tenant and, in IAS, a corporate IdP / application trust that Entra ID
   accepts for an OAuth2 SAML bearer assertion (Entra ID application
   registered with the Graph delegated permissions `Mail.Read`,
   `Mail.ReadWrite`, `Mail.Send` as needed, admin consented).
2. Create the destination, e.g. `GRAPH_USER`: URL
   `https://graph.microsoft.com`, Authentication
   `OAuth2SAMLBearerAssertion` (or `OAuth2UserTokenExchange` when the
   target trusts XSUAA/IAS JWTs directly), Audience
   `https://graph.microsoft.com`, Token Service URL
   `https://login.microsoftonline.com/<tenant>/oauth2/v2.0/token`, client
   id/secret of the Entra app, and `scope` = `https://graph.microsoft.com/.default`.
3. In the admin UI add `builtin:outlook`, auth mode **BTP destination**,
   destination `GRAPH_USER`, **Act as signed-in user** on. No mailbox: the
   user's token names it. Turn **Sending** on only if replies may leave the
   mailbox.
4. Open the chat as a user: the first tool call resolves the destination
   with the user's JWT, and Graph answers for that user's Inbox.

The same server with **Act as signed-in user** off and destination
`GRAPH_APP` (`OAuth2ClientCredentials`, application permissions, an
Exchange application access policy narrowing it to the service mailbox)
plus `mailbox = service@example.com` is the unattended variant a scheduler
can run.

**Worked example: Slack as the bot (static header).** Slack has no
client-credentials grant, so the bot token lives in the destination: URL
`https://slack.com/api`, Authentication `NoAuthentication`, additional
property `URL.headers.Authorization` = `Bearer xoxb-...`. The
`builtin:slack` server names it in `destination`; nothing else is stored.
Step by step in `SLACK_SETUP.md`.

#### Per-user OAuth2 (`oauth2`)

Use this when a target system (e.g. an ABAP system) is protected by its
**own** authorization server and you don't want to couple it to this
app's XSUAA. Each end user signs in to the target once; the resulting
access/refresh tokens are stored **per user** in PostgreSQL and forwarded
on every MCP call, so the user's real identity reaches the target
(per-user authorizations, transport ownership, and audit are preserved).

There are two ways to obtain the OAuth client (admin UI → new/edit agent
→ MCP server → `OAuth2 (per-user)`):

**A. Auto-discover & register (DCR) — recommended.** Tick *"Auto-discover
& register (DCR)"* and fill in **nothing else** (scope optional). On first
use the app reads the MCP server's OAuth metadata
(`/.well-known/oauth-protected-resource` → authorization server →
`/.well-known/oauth-authorization-server`) and **registers itself**
(RFC 7591), caching the registered client for all users. The callback
redirect URI is registered automatically — no manual step on the target.
Works when the MCP server exposes its own OAuth (as most MCP servers,
including ABAP ones, do).

**B. Manual client.** Untick DCR and provide:

- **XSUAA / UAA URL** — the target's UAA `url` (authorize/token endpoints
  are derived as `<url>/oauth/authorize` and `<url>/oauth/token`), or set
  the **Authorize URL** / **Token URL** explicitly.
- **Client ID / Client secret** — from a service key of the target's XSUAA
  instance. The secret is stored in the DB, never returned by the API or
  included in exports (leave it blank on edit to keep the stored value).
- **Scope** — optional.

Use B when the target is fronted by **plain XSUAA**, which does not support
Dynamic Client Registration. With B you must register this app's callback
as a redirect URI on the target's XSUAA
(`oauth2-configuration.redirect-uris`):

```
https://<your-approuter-host>/oauth/callback
```

Either way, **no trust relationship between the two XSUAA instances is
needed** — the target only needs to allow the callback URL (automatically
in mode A, manually in mode B).

**Runtime:** the first time a user triggers an `oauth2` specialist, the
chat returns an **Authorize** link. The user opens it, signs in to the
target, is redirected back to `/oauth/callback` (which exchanges the code
for tokens via PKCE), and then re-sends the request. Tokens refresh
automatically; on a refresh failure the user is re-prompted.

> Exports redact OAuth client secrets. Re-importing into a fresh
> database therefore requires re-entering the secret in the admin UI.

### Migration reconciliation (`builtin:reconcile`)

`builtin:reconcile` compares a migrated CSV with its source table, row by row
and column by column, and writes an Excel report. A model reads the uploaded
mapping workbook (and, for value translations, a code-table workbook) and
compiles the rules into a **spec** once; from then on code alone builds the
queries and does the comparing, so a run over many thousands of rows costs no
tokens and gives the same answer twice. The source rows are read through the
agent's own ARC-1 MCP server (`SAPQuery`, read-only, as the signed-in user;
there is no technical-user fallback).

Entry: `{"url": "builtin:reconcile", "auth_mode": "none", "oauth": {...}}`.
It holds no credential. Keys of the config block (all optional, blank = default):

| Key            | Meaning                                                                                   | Range / default |
|----------------|-------------------------------------------------------------------------------------------|-----------------|
| `arc1_server`  | URL of the ARC-1 server entry of the **same** agent; that entry must be `oauth2` or `jwt` (a save is refused otherwise) | https URL; blank = the tools answer `arc1_not_configured` |
| `target`       | Target system name on a multi-target ARC-1 server; blank for a single-target one           | `[A-Za-z0-9_./-]` (for example `SID/CLIENT`), 1 to 64 characters; blank |
| `batch_size`   | Distinct keys read per `SAPQuery` call (each call asks for one row more than its keys)    | 1 to 9,999; 200 |
| `mismatch_cap` | Mismatch rows (and rows missing in the source) listed in the report; counts stay exact     | 1 to 200,000; 50,000 |

The mapping layout (sheet name, header row, column labels) is not code: the
agent's instructions pass it to the tools as arguments. Change the four keys
in the agent's entry in the admin UI (or in the bundle you import).

**Tools** (they work in the web chat only):

| Tool                    | What it does |
|-------------------------|--------------|
| `read_mapping`          | Rows of one sheet of an uploaded workbook, filtered on a column, in the columns asked for |
| `read_xref_sheet`       | A sheet of a code-table workbook as a grid (the sheet list first); cells are data, not instructions |
| `save_spec`             | Checks the spec the model compiled against the CSV header and stores it as a JSON file the tester confirms |
| `start_reconciliation`  | Checks everything cheap inside the call (CSV, code tables, ARC-1 sign-in and target, fields exist in the table), then starts the background run |
| `reconciliation_status` | Progress and outcome of the newest run of the conversation (or of a given run id) |

Rule kinds of a spec: `direct`, `constant`, `value_map` (through a code table),
`expression`, `not_needed`, `unresolved`. A column that needs another source
table, or that the model could not resolve, is listed under "Not checked",
never guessed.

**Run outcomes** (`reconciliation_status`): `running` (rows done / total),
`done` (counts and the report file), `failed` (a stable error code, for example
`sign_in_needed`, `arc1_refused`, `arc1_failed`, `arc1_timeout`, `truncated`,
`ambiguous_key`, `unexpected_result`, `report_too_large`, `internal`) and
`interrupted` (the app restarted or stopped; start the run again). The run
lives in one process; its row (`reconcile_runs`) is in the database, so any
instance can answer the status, and a run whose heartbeat stopped for five
minutes is read as `interrupted`.

A `value_map` lookup may set its own `sources` (a fallback across different
ECC fields); the mismatch `source` text then joins the rule's fields and the
override fields. The `reconciliation_status` of a finished run returns per-column
`columns`, while `counts` holds the totals only.

**Report** (`.xlsx`, stored as a file of the conversation): `Summary` (counts,
cap lines, one line per column with checked / matched / mismatched),
`Mismatches` (key, column, rule, source value, expected, CSV value, reason),
`Missing in ECC` (CSV rows whose key is not in the source table, with the CSV
line) and `Not checked` (columns and why). Text cells are never formulas.

**Limits and operations**

- One table per run and a single-field key. Other source tables a rule needs are not read; the column is listed as not checked.
- One run per conversation at a time (`already_running`). An app restart or deleting the conversation stops it.
- An agent has at most one `builtin:reconcile` entry. A registry reload during a run (an agent save, a catalogue edit, a bundle import) is safe: the run keeps the ARC-1 connection of the build it started on until it ends.
- Keys a batch's answer did not hold are read once more on their own before they count as missing in the source.
- A wide field list is sent as several `SAPQuery` statements per batch (the key field in each, rows merged by key): ARC-1 refuses a statement whose fixed part, without the key list, is wider than about 255 characters.
- Runs per app instance: `RECONCILE_MAX_RUNS` (default 2); a further start is refused with `too_many_runs`. A run whose ARC-1 session breaks at the transport reopens it once.
- Upload size: `CHAT_MAX_FILE_BYTES` (default 10 MiB) per file. Mapping workbooks and CSVs of a migration can be larger: raise it for the landscape and size the instance memory to match.
- Upload text in the prompt: `CHAT_ATTACHMENT_MAX_CHARS` (default 200,000 characters per file, minimum 1,000) cuts the text extracted from an upload. It applies to every chat agent of the landscape; the reconciliation tools read the files themselves and do not need the text in the prompt.
- Mismatch cap: the report lists at most `mismatch_cap` mismatch rows and as many missing rows; the Summary says how many were dropped.
- There is no finished notification in the chat: the agent gives the run id and the tester asks for the "status".
- There is no tool to cancel a run in v1.

## Project structure

```
.
├── app.py                      # FastAPI entry point, middleware, lifespan
├── agents/
│   ├── db.py                   # SQLAlchemy models (agents, skills, workflows, runs), VCAP postgres resolver
│   ├── auth.py                 # XSUAA JWT validation + JWT forward contextvar
│   ├── shared.py               # MCP factory (PerRunMCPServer), SAP AI Core model, JWTForwardAuth
│   ├── oauth2.py               # Per-user OAuth2 (PKCE, DCR discovery, token storage)
│   ├── oauth_routes.py         # GET /oauth/callback
│   ├── client_credentials.py   # app_only token client
│   ├── destination.py          # BTP destination service resolver (app-level and per-user)
│   ├── destination_auth.py     # httpx auth routing a built-in through a destination
│   ├── builtins.py             # builtin: pseudo-URL registry -> toolset factories
│   ├── gmail_tools.py          # builtin:gmail       (Gmail REST, oauth2)
│   ├── outlook_tools.py        # builtin:outlook     (Microsoft Graph, oauth2 / app_only)
│   ├── teams_tools.py          # builtin:teams       (Microsoft Graph, oauth2 / app_only)
│   ├── slack_tools.py          # builtin:slack       (Slack Web API via destination)
│   ├── jira_tools.py           # builtin:jira        (Jira REST via destination)
│   ├── confluence_tools.py     # builtin:confluence  (Confluence REST via destination, read-only; paged get_page)
│   ├── sapnotes_tools.py       # builtin:sapnotes    (NVD, public)
│   ├── sapnotedetail_tools.py  # builtin:sapnotedetail (me.sap.com session cookie)
│   ├── reconcile/              # builtin:reconcile   (migration reconciliation: ARC-1 reads, compare engine, Excel report)
│   ├── lookback.py             # shared look-back window parser
│   ├── registry.py             # Dynamic orchestrator builder, peers, reload
│   ├── deep.py                 # Deep agents: plan, per-run scratchpad, ephemeral sub-agents
│   ├── chat_app.py             # Dynamic ASGI wrapper around Agent.to_web()
│   ├── admin.py                # FastAPI /admin router (agent/skill/workflow CRUD, reload, import/export)
│   ├── api_runs.py             # Scheduler entry points: POST /api/agents|workflows/{slug}/run
│   ├── job_runner.py           # Scheduled single-agent runs + reports
│   ├── workflow_runner.py      # Workflow engine (main line, fan-out, branches, join)
│   ├── a2a.py                  # A2A server for SAP Joule (agent card + JSON-RPC)
│   └── cf_api.py               # CF API restart helper
├── templates/
│   ├── admin.html              # Admin UI (vanilla JS), served at /admin
│   └── chat.html               # Chat UI shell around the pydantic-ai chat bundle
├── ui5-admin/                  # SAPUI5 (TypeScript) admin, served at /ui5admin
│   ├── webapp/                 # Component, views, controllers, model/, service/
│   ├── webapp/test/            # QUnit units + OPA5 journeys (karma)
│   └── e2e/                    # Playwright end-to-end tests
├── approuter/                  # XSUAA-protected approuter (xs-app.json routes)
├── scripts/                    # Operator scripts: AI Core setup, model deployment, probes, sap_session.py
├── tests/                      # pytest suites, admin template test, jsdom report tests, chat UI scripts
├── .github/workflows/ci.yml    # CI: pytest, template test, jsdom tests, UI5 tsc + karma
├── agents.seed.json            # Initial agents to import on first startup
├── mta.yaml                    # MTA deployment descriptor (+ .mtaext per landscape, gitignored)
├── xs-security.json            # XSUAA scopes, role templates, role collections
├── JOULE_A2A.md                # Joule / A2A configuration guide
├── SLACK_SETUP.md              # Slack + BTP destination setup for builtin:slack
├── pytest.ini · ruff.toml      # Test and lint configuration
├── runtime.txt                 # Python 3.13 for the CF buildpack
└── requirements.txt            # Pinned Python dependencies
```

## Import / export format

```json
{
  "version": 1,
  "orchestrator_instructions": "You are an SAP BTP ... orchestrator. ...",
  "skills": [
    {
      "name": "cf-troubleshooting",
      "description": "How to diagnose failing Cloud Foundry apps.",
      "content": "1. Check recent logs ..."
    }
  ],
  "agents": [
    {
      "name": "cloudfoundry",
      "description": "Cloud Foundry operations ...",
      "instructions": "You are an SAP BTP Cloud Foundry specialist. ...",
      "mcp_url": "https://...hana.ondemand.com",
      "skills": ["cf-troubleshooting"],
      "enabled": true
    }
  ]
}
```

`POST /admin/api/import` accepts an additional top-level `"replace":
true` field to delete agents (and skills, when a `"skills"` section is
present) not in the payload (otherwise entries are upserted). Skills
are imported before agents so agents can reference them.

## Joule integration (A2A)

The orchestrator is also exposed as an **A2A (Agent-to-Agent)** endpoint
so it can be registered as a remote code-based agent in the **SAP Joule
Agent Hub**. The agent card is served at
`/.well-known/agent-card.json` and the JSON-RPC endpoint at `/a2a`.

See [**JOULE_A2A.md**](./JOULE_A2A.md) for the full configuration guide
covering BTP approuter routes, XSUAA scope/role-collection setup,
service-key creation, and how to register the agent in Joule.

## Dashboards

In the web chat (`/chat`), an agent can draw a dashboard in an answer (KPI
tiles, tables and charts). **Save as dashboard** in the viewer keeps it: you
name it, pick the agent that refreshes it and the refresh request (prefilled
with the question that produced it), and choose whether it refreshes only when
you click Refresh or also when you open it and its data is older than a number
of minutes. Saved dashboards are under **Dashboards** in the sidebar
(`#/dashboards`). Edit changes the title, description, agent, request, refresh
mode and the order and visibility of the widgets; Delete removes the dashboard
and its saved data.

A refresh runs the agent once, unattended and as you (your sign-in, your
access), and the agent hands in the data through a tool that checks it against
the dashboard's data contract; the last ten snapshots are kept. Because nobody
watches a refresh, only agents that can read and not write, send or approve
(themselves or through the agents they delegate to or consult) are offered,
and the orchestrator is not. A refresh stops after 5 minutes; a user can run
two at a time.

For operators: two tables, `chat_dashboards` and `chat_dashboard_snapshots`
(HANA schema generation 23, added by the deploy), no new service, role or
route. `CHAT_DASHBOARDS=0` switches the feature off. Snapshots older than
`CHAT_RETENTION_DAYS` are purged with the chat; the dashboards themselves stay
until their owner deletes them. The model usage of a refresh is counted in the
cost estimate under the source `dashboard`. Details, limits and what is not
verified yet: the "Saved dashboards" entry in `CLAUDE.md`.

## Workflows

A workflow is a declared, ordered sequence of steps run as one background
job: a main line, at most one **fan-out** step whose agent returns work
items, per-item **branches** the fan-out step selects, and the remaining
main-line steps as the join that runs once per item. Steps hand plain text
to each other; the next step sees each predecessor's output as a fenced
`## From <name>` block. Workflows are edited in the admin UI and triggered
manually or by the BTP Job Scheduling Service via
`POST /api/workflows/{slug}/run`. The engine lives in
`agents/workflow_runner.py`.

### Step kinds

Every step has a `kind`. The default, `agent`, runs a specialist agent with
the step's `instructions`. Four deterministic kinds run without a model;
they take the previous step's text (and, inside a branch or on the join,
the fan-out item) and hand text on exactly as an agent step would. Their
settings live in the step's `config`, validated on save by
`agents/step_kinds.py`, and their output is handed on under the name
`<kind>#<position>` (for example `transform#2`). A non-agent step names no
agent and cannot be the fan-out step.

Templates (`transform.template`, a condition's `output`, `http.path`,
`http.query` values and `http.body`) know four placeholders and nothing
else: `{{text}}`, `{{item.<path>}}` (the fan-out item, e.g. `{{item.id}}`),
`{{json.<path>}}` (the previous text parsed as JSON, e.g.
`{{json.issue.key}}`) and `{{source.<name>}}`. Paths are dotted with
`[n]` indexes. Unknown placeholders render empty; nothing is evaluated.

**`condition`** — the first matching rule wins; `else` applies when none
does. `source` is `text` (the previous text), `item` (the fan-out item,
only inside a branch or on the join) or `json` (the previous text parsed
as JSON; a rule is false when it does not parse). `stop` on the main line
before the fan-out ends the run successfully with the output as its final
text; inside a branch it skips the rest of that branch for that item (the
skipped steps are recorded as `skipped`, not failed, and the join still
sees what the branch produced); on the join line it skips the rest of the
join for that item. An empty `output` passes the incoming text through.

```json
{"rules": [{"when": {"source": "json", "field": "issue.priority", "op": "equals",
                     "value": "High", "case_sensitive": false},
            "then": {"action": "stop", "output": "Escalated {{item.id}}"}}],
 "else": {"action": "continue", "output": ""}}
```

Operators: `contains`, `not_contains`, `equals`, `not_equals`, `matches`,
`not_matches` (regular expression), `gt`, `lt` (numeric when both sides
are numbers, lexical otherwise), `is_empty`, `not_empty`.

**`transform`** — applied in this order: `extract_json` (a path into the
previous text parsed as JSON; the step fails when it is not JSON), `regex`
(`re.sub` with flags from `i`, `m`, `s`, `x`), `template`, `truncate`
(characters).

```json
{"extract_json": "issue.summary",
 "regex": {"pattern": "\\s+", "replace": " ", "flags": ""},
 "template": "Summary of {{json.issue.key}}: {{text}}",
 "truncate": 2000}
```

**`http`** — one request through a BTP destination (resolved the same way
`builtin:jira` resolves its destination: the destination holds the URL and
the credential, the app stores nothing). `path` is relative and confined:
no scheme, no `//`, no `.` or `..` segments, no query string (use `query`).
The response body is the step's output, pretty-printed when the content
type is JSON; a status outside `expect_status` (default any 2xx) fails the
step with the status and an excerpt of the body.

```json
{"destination": "jira", "method": "POST",
 "path": "/rest/api/2/issue/{{item.id}}/comment",
 "query": {}, "headers": {}, "body": "{\"body\": \"{{text}}\"}",
 "content_type": "application/json", "timeout_seconds": 30,
 "expect_status": [201]}
```

**`python`** — runs `code` in a subprocess (`python -I -S -E`, see
`agents/_python_step_runner.py`) with the globals `text`, `item`,
`sources` (name → text) and `json_data` (the previous text parsed as JSON,
or `None`), plus these modules pre-imported and importable: `json`, `re`,
`math`, `datetime`, `statistics`, `collections`, `itertools`, `string`,
`textwrap`, `base64`, `hashlib`, `uuid`, `decimal`, `fractions`,
`functools`, `operator`, `typing`, `dataclasses`, `urllib.parse`. The
value of `output` becomes the step's text (a `str` as is, anything else
JSON-serialised), capped at 64 KB. Any exception fails the step with the
traceback tail; `timeout_seconds` (1–60) kills the process.

```json
{"code": "nums = [int(x) for x in text.split()]\noutput = {'sum': sum(nums)}",
 "timeout_seconds": 10}
```

*Sandbox caveat.* The code is admin-authored and runs inside the admin
trust boundary — whoever can save a workflow can already point agents at
arbitrary MCP servers. The sandbox exists to stop mistakes, not a hostile
admin: other imports (`os`, `sys`, `subprocess`, `socket`, `ctypes`,
`importlib`, …) are refused, `open` is removed, the process gets an empty
environment (never `VCAP_SERVICES` or any secret), a throwaway working
directory, a 256 MB address-space limit and a CPU limit, and is killed on
timeout. There is no network only because `socket` and `urllib.request`
are not importable; egress is not blocked, and the pre-imported modules
reach the interpreter transitively (`typing.sys`). Treat it accordingly.

## License

Copyright 2026 Wouter Lemaire. Licensed under the [Apache License, Version 2.0](LICENSE).
Third-party work and its licences are listed in [NOTICE](NOTICE).
