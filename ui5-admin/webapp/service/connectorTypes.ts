import type { ReloadOutcome } from "./types";

/**
 * The wire shapes of `/admin/api/connectors` (agents/connectors/admin_routes.py).
 * The secret is never answered: `has_secret` says whether one is stored.
 */

export type ConnectorTypeName = "mcp" | "outlook_mail" | "outlook_calendar" | "gmail" | "agent_tools" | "teams"
    | "sharepoint";
export type ConnectorAudience = "everyone" | "advanced";

/** One field of a type, as `GET /types` lists it (`FieldSpec.as_dict`). */
export interface ConnectorFieldSpec {
    key: string;
    kind: string;
    required: boolean;
    secret: boolean;
}

/** One item of `GET /admin/api/connectors/types` (`BaseType.describe`). */
export interface ConnectorTypeInfo {
    type: string;
    label: string;
    kind_by_auth: Record<string, string>;
    fields: ConnectorFieldSpec[];
    /** The scopes a sign-in asks for at the least. */
    scopes: string[];
}

/** One row of `GET /admin/api/connectors`. */
export interface ConnectorSummary {
    id: string;
    slug: string;
    type: string;
    name: string;
    description: string;
    enabled: boolean;
    audience: string;
    users_enabled: number;
    updated_at: string | null;
    /** Why the entry does not (or would not) work as stored: fixed texts. */
    problems: string[];
}

/** `GET /admin/api/connectors/{id}` and the answers of a create or a save. */
export interface ConnectorDetail extends ConnectorSummary {
    config: Record<string, unknown>;
    has_secret: boolean;
    created_by: string | null;
    updated_by: string | null;
    created_at: string | null;
    /** What the admin registers at Microsoft or Google. */
    redirect_uri: string;
}

/** The answer of a create or a save: the detail and whether the running
 *  agents were rebuilt (an `agent_tools` entry only). */
export type ConnectorSaved = ConnectorDetail & Partial<ReloadOutcome>;

export interface ConnectorSecret {
    client_secret: string;
}

/** The body of `POST /admin/api/connectors`: every field but `secret` required. */
export interface ConnectorCreate {
    slug: string;
    type: string;
    name: string;
    description: string;
    enabled: boolean;
    audience: string;
    config: Record<string, unknown>;
    secret?: ConnectorSecret;
}

/** The body of `PUT /admin/api/connectors/{id}`: no slug or type (fixed),
 *  `secret` absent keeps the stored one, an object replaces it. */
export interface ConnectorUpdate {
    name: string;
    description: string;
    enabled: boolean;
    audience: string;
    config: Record<string, unknown>;
    secret?: ConnectorSecret;
    expected_updated_at: string;
}
