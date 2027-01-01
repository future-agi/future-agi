import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { uncontractedApiPath } from "src/api/contracts/api-surface";
import axiosInstance from "src/utils/axios";

// The backend view opts out of Swagger generation (swagger_schema = None), so
// GET /accounts/organization/audit-logs/ is registered in
// api-contract-exceptions.js and built with uncontractedApiPath().
export const ORGANIZATION_AUDIT_LOGS_URL = uncontractedApiPath(
  "/accounts/organization/audit-logs/",
);

export const GATEWAY_KEYS_AUDIT_HISTORY_PATH =
  "/dashboard/settings/audit-log?tab=organization&category=gateway_keys";

export const ORG_AUDIT_CATEGORIES = Object.freeze([
  { key: "all", label: "All events", prefixes: [] },
  {
    key: "gateway_keys",
    label: "Gateway API keys",
    prefixes: ["gateway_api_key."],
  },
  { key: "api_keys", label: "API keys", prefixes: ["api_key."] },
  {
    key: "security_2fa",
    label: "2FA & Security",
    prefixes: ["two_factor.", "passkey.", "organization.two_factor", "step_up."],
  },
  {
    key: "members",
    label: "Members & Roles",
    prefixes: ["member.", "invite.", "workspace_member.", "user.", "waitlist."],
  },
  { key: "workspaces", label: "Workspaces", prefixes: ["workspace."] },
]);

const ACTION_LABELS = Object.freeze({
  "gateway_api_key.created": "Created gateway API key",
  "gateway_api_key.updated": "Updated gateway API key",
  "gateway_api_key.revoked": "Revoked gateway API key",
  "gateway_api_key.secret_rotated": "Rotated gateway API key secret",
  "gateway_api_key.secret_grace_ended": "Ended gateway key rotation grace period",
  "gateway_api_key.secret_grace_expired": "Gateway key rotation grace period expired",
  "gateway_settings.activated":
    "Put a saved version of the gateway settings back into use",
  "gateway_settings.guardrails_changed":
    "Changed the guardrails of the gateway settings in use",
  "api_key.created": "Created API key",
  "api_key.enabled": "Enabled API key",
  "api_key.disabled": "Disabled API key",
  "api_key.revoked": "Revoked API key",
  "api_key.system_read": "Viewed system API key",
  "api_key.system_rotated": "Rotated system API key",
  "two_factor.totp_enabled": "Enabled authenticator 2FA",
  "two_factor.totp_disabled": "Disabled authenticator 2FA",
  "two_factor.recovery_codes_regenerated": "Regenerated 2FA recovery codes",
  "organization.two_factor_policy_updated":
    "Updated organization 2FA requirement",
  "passkey.registered": "Registered passkey",
  "passkey.deleted": "Removed passkey",
  "step_up.verified": "Verified step-up authentication",
  "member.invited": "Invited organization member",
  "member.removed": "Removed organization member",
  "member.role_updated": "Updated member role",
  "member.reactivated": "Reactivated organization member",
  "member.deactivated": "Deactivated organization member",
  "invite.resent": "Resent organization invite",
  "invite.cancelled": "Cancelled organization invite",
  "invite.accepted": "Accepted organization invite",
  "workspace_member.added": "Added workspace member",
  "workspace_member.removed": "Removed workspace member",
  "workspace_member.role_updated": "Updated workspace member role",
  "workspace_member.reactivated": "Reactivated workspace member",
  "workspace.created": "Created workspace",
  "workspace.updated": "Updated workspace",
  "workspace.deleted": "Deleted workspace",
  "workspace.sharing_policy_changed": "Updated workspace sharing policy",
  "user.privileged_created": "Created privileged user",
  "waitlist.granted": "Approved waitlist access",
  "waitlist.rejected": "Declined waitlist access",
  "traces.deleted": "Deleted traces",
  "traces.delete_failed": "Trace deletion failed",
  "traces.tagged": "Updated trace tags",
  "export_schedule.changed": "Updated export schedule",
  "export.requested": "Requested data export",
  "observe_comment.created": "Added trace comment",
  "otlp_forwarding.changed": "Updated OTLP forwarding",
  "dataset.version_saved": "Saved dataset version",
  "dataset.label_moved": "Moved dataset label",
  "dataset.rows_deleted": "Deleted dataset rows",
  "dataset.items_added_from_traces": "Added dataset rows from traces",
  "dataset.access_changed": "Updated dataset access",
  "dataset.access_requested": "Requested dataset access",
  "experiment.run_started": "Started experiment run",
  "eval_template.created": "Created eval template",
  "eval_template.updated": "Updated eval template",
  "eval_template.deleted": "Deleted eval template",
});

const SCOPE_LABELS = Object.freeze({
  organization: "Organization",
  workspace: "Workspace",
  gateway: "Gateway",
  dataset: "Dataset",
  experiment: "Experiment",
});

const FIELD_LABELS = Object.freeze({
  email: "Email",
  target_email: "Member email",
  invited_email: "Invited email",
  member_email: "Member email",
  role: "Role",
  old_role: "Previous role",
  new_role: "New role",
  org_role: "Organization role",
  org_level: "Organization role",
  ws_level: "Workspace role",
  workspace_level: "Workspace role",
  level: "Access level",
  is_active: "Status",
  active: "Status",
  name: "Name",
  display_name: "Display name",
  workspace_name: "Workspace",
  dataset_name: "Dataset",
  experiment_name: "Experiment",
  key_prefix: "Key prefix",
  key_name: "Key name",
  status: "Status",
  updated_fields: "Updated fields",
  ip: "IP address",
  ip_address: "IP address",
  user_agent: "Client",
  reason: "Reason",
  description: "Description",
  method: "Method",
  scope: "Scope",
  required: "Required",
  enforce_2fa: "2FA required",
  two_factor_required: "2FA required",
  label: "Label",
  version: "Version",
  count: "Count",
  row_count: "Rows",
  deleted_count: "Deleted",
  deleted: "Deleted",
  run: "Run",
  expires_at: "Expires at",
  rate_limit: "Rate limit",
  budget: "Spend limit",
  max_spend: "Spend limit",
  models: "Allowed models",
  allowed_models: "Allowed models",
  workspace_id: "Workspace ID",
  workspace_ids: "Workspaces",
  user_id: "User ID",
  target_id: "Target ID",
});

const HIDDEN_DETAIL_KEYS = new Set([
  "record_id",
  "legacy_workspace_organization_id",
  "organization_id",
  "org_id",
  "actor_id",
  "actor_name",
  "db_table",
  "table_name",
  "table",
  "column",
  "column_name",
  "model",
  "model_name",
  "content_type",
  "content_type_id",
  "object_pk",
]);

function toSentenceCase(text) {
  const cleaned = String(text || "")
    .replace(/[._-]+/g, " ")
    .trim();
  if (!cleaned) return "";
  return cleaned.charAt(0).toUpperCase() + cleaned.slice(1);
}

export function formatOrgAuditAction(action) {
  if (!action) return "Audit event";
  if (ACTION_LABELS[action]) return ACTION_LABELS[action];
  return toSentenceCase(action) || "Audit event";
}

export function formatOrgAuditScope(scope) {
  if (!scope) return "";
  const normalized = String(scope).trim().toLowerCase();
  return SCOPE_LABELS[normalized] || toSentenceCase(scope);
}

export function formatAuditFieldLabel(field) {
  if (!field) return "";
  const normalized = String(field)
    .trim()
    .toLowerCase()
    .replace(/\s+/g, "_");
  if (FIELD_LABELS[normalized]) return FIELD_LABELS[normalized];
  return toSentenceCase(normalized);
}

// Roles are stored as numbers (futureagi/tfc/constants/levels.py).
const LEVEL_LABELS = Object.freeze({
  1: "Viewer",
  2: "Operator",
  3: "Member",
  8: "Admin",
  15: "Owner",
});
const LEVEL_KEYS = new Set([
  "level",
  "org_level",
  "ws_level",
  "workspace_level",
]);

function formatListItem(key, item, workspaceNames) {
  if (key === "updated_fields") return formatAuditFieldLabel(item);
  if (key === "workspace_ids") return workspaceNames[item] || String(item);
  if (item && typeof item === "object") {
    // A workspace an invite gives: {workspace_id, level}, `level` optional.
    if (!item.workspace_id) return JSON.stringify(item);
    const name = workspaceNames[item.workspace_id] || item.workspace_id;
    const role = LEVEL_LABELS[item.level];
    return role ? `${name} (${role})` : String(name);
  }
  return String(item);
}

function formatDetailPrimitive(key, value, workspaceNames) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number" && LEVEL_KEYS.has(key)) {
    return LEVEL_LABELS[value] || String(value);
  }
  if (typeof value === "boolean") {
    if (key === "is_active" || key === "active") {
      return value ? "Active" : "Inactive";
    }
    return value ? "Yes" : "No";
  }
  if (Array.isArray(value)) {
    const items = value
      .map((item) => formatListItem(key, item, workspaceNames))
      .filter(Boolean);
    return items.length > 0 ? items.join(", ") : null;
  }
  if (typeof value === "object") {
    if ("old" in value || "new" in value) {
      const from =
        formatDetailPrimitive(key, value.old, workspaceNames) ?? "None";
      const to =
        formatDetailPrimitive(key, value.new, workspaceNames) ?? "None";
      return `${from} → ${to}`;
    }
    return JSON.stringify(value);
  }
  return String(value);
}

export function formatOrgAuditDetails(entry) {
  const pairs = [];
  const seenKeys = new Set();
  const changes =
    entry?.changes && typeof entry.changes === "object" ? entry.changes : {};
  const metadata =
    entry?.metadata && typeof entry.metadata === "object" ? entry.metadata : {};

  // The names of the workspaces and the address of the person the entry stores
  // by id only, as the server reads them.
  const workspaceNames = entry?.workspace_names ?? {};
  const format = (key, value) =>
    formatDetailPrimitive(key, value, workspaceNames);

  const hasWorkspaceName = Boolean(
    changes.workspace_name || metadata.workspace_name,
  );
  const hasMemberEmail = Boolean(
    changes.email ||
      changes.target_email ||
      changes.member_email ||
      metadata.email ||
      metadata.target_email ||
      metadata.member_email,
  );

  const shouldSkipKey = (rawKey) => {
    const key = String(rawKey || "")
      .trim()
      .toLowerCase();
    if (!key || HIDDEN_DETAIL_KEYS.has(key)) return true;
    if (key === "workspace_id" && hasWorkspaceName) return true;
    if ((key === "user_id" || key === "target_id") && hasMemberEmail) {
      return true;
    }
    return false;
  };

  const pushPair = (rawKey, formattedValue) => {
    if (formattedValue === null || formattedValue === undefined) return;
    let key = String(rawKey).trim().toLowerCase();
    if (key === "workspace_id" && workspaceNames[formattedValue]) {
      key = "workspace_name";
      formattedValue = workspaceNames[formattedValue];
    }
    if (seenKeys.has(key)) return;
    seenKeys.add(key);
    pairs.push({
      key,
      label: formatAuditFieldLabel(key),
      value: formattedValue,
    });
  };

  if (!hasMemberEmail) pushPair("target_email", entry?.target_email);

  const hasBeforeAfter =
    ("before" in changes &&
      changes.before &&
      typeof changes.before === "object") ||
    ("after" in changes && changes.after && typeof changes.after === "object");

  if (hasBeforeAfter) {
    const before =
      changes.before && typeof changes.before === "object"
        ? changes.before
        : {};
    const after =
      changes.after && typeof changes.after === "object" ? changes.after : {};
    const keys = [...new Set([...Object.keys(before), ...Object.keys(after)])];
    keys.forEach((k) => {
      if (shouldSkipKey(k)) return;
      const bVal = format(k, before[k]);
      const aVal = format(k, after[k]);
      if (bVal !== null && aVal !== null && bVal !== aVal) {
        pushPair(k, `${bVal} → ${aVal}`);
      } else if (aVal !== null) {
        pushPair(k, aVal);
      } else if (bVal !== null) {
        pushPair(k, bVal);
      }
    });
  } else {
    Object.entries(changes).forEach(([k, v]) => {
      if (shouldSkipKey(k)) return;
      pushPair(k, format(k, v));
    });
  }

  Object.entries(metadata).forEach(([k, v]) => {
    if (shouldSkipKey(k)) return;
    pushPair(k, format(k, v));
  });

  return pairs;
}

export function matchesOrgAuditCategory(entry, categoryKey) {
  if (!categoryKey || categoryKey === "all") return true;
  const cat = ORG_AUDIT_CATEGORIES.find((c) => c.key === categoryKey);
  if (!cat || cat.prefixes.length === 0) return true;
  const action = String(entry?.action || "");
  return cat.prefixes.some((prefix) => action.startsWith(prefix));
}

export async function fetchOrganizationAuditLogs(params = {}) {
  const cleanParams = {};
  Object.entries(params).forEach(([k, v]) => {
    if (v !== undefined && v !== null && String(v).trim() !== "") {
      cleanParams[k] = v;
    }
  });
  const response = await axiosInstance.get(ORGANIZATION_AUDIT_LOGS_URL, {
    params: cleanParams,
    // The page says when the plan has no audit logs; no error toast as well.
    upgradeRefusalHandled: true,
  });
  const payload = response?.data?.result ?? response?.data ?? {};
  return {
    results: Array.isArray(payload.results) ? payload.results : [],
    total: Number(payload.total ?? 0),
    limit: Number(payload.limit ?? cleanParams.limit ?? 50),
    offset: Number(payload.offset ?? cleanParams.offset ?? 0),
  };
}

export function useOrganizationAuditLogs(params = {}, { enabled = true } = {}) {
  return useQuery({
    queryKey: ["organization-audit-logs", params],
    queryFn: () => fetchOrganizationAuditLogs(params),
    enabled,
    staleTime: 30_000,
  });
}

export const ORG_AUDIT_PAGE_SIZE = 50;

export function nextOrganizationAuditOffset(lastPage) {
  const count = lastPage?.results?.length || 0;
  const next = Number(lastPage?.offset || 0) + count;
  return count > 0 && next < Number(lastPage?.total || 0) ? next : undefined;
}

export function useOrganizationAuditLogPages(
  params = {},
  { enabled = true, pageSize = ORG_AUDIT_PAGE_SIZE } = {},
) {
  return useInfiniteQuery({
    queryKey: ["organization-audit-logs", "pages", params, pageSize],
    queryFn: ({ pageParam }) =>
      fetchOrganizationAuditLogs({
        ...params,
        limit: pageSize,
        offset: pageParam,
      }),
    initialPageParam: 0,
    getNextPageParam: nextOrganizationAuditOffset,
    enabled,
    staleTime: 30_000,
    // The panel shows every failure of this read itself.
    meta: { errorHandled: true },
  });
}
