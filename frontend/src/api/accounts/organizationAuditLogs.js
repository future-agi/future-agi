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
    prefixes: ["two_factor.", "passkey.", "organization.two_factor"],
  },
  {
    key: "members",
    label: "Members & Roles",
    prefixes: ["member.", "invite.", "workspace_member.", "user."],
  },
  { key: "workspaces", label: "Workspaces", prefixes: ["workspace."] },
]);

const ACTION_LABELS = Object.freeze({
  "gateway_api_key.created": "Created gateway API key",
  "gateway_api_key.updated": "Updated gateway API key",
  "gateway_api_key.revoked": "Revoked gateway API key",
  "api_key.created": "Created API key",
  "api_key.enabled": "Enabled API key",
  "api_key.disabled": "Disabled API key",
  "api_key.revoked": "Revoked API key",
  "two_factor.totp_enabled": "Enabled authenticator 2FA",
  "two_factor.totp_disabled": "Disabled authenticator 2FA",
  "two_factor.recovery_codes_regenerated": "Regenerated 2FA recovery codes",
  "organization.two_factor_policy_updated":
    "Updated organization 2FA requirement",
  "passkey.registered": "Registered passkey",
  "passkey.deleted": "Removed passkey",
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
  "user.privileged_created": "Created privileged user",
});

export function formatOrgAuditAction(action) {
  if (!action) return "Audit event";
  if (ACTION_LABELS[action]) return ACTION_LABELS[action];
  return String(action).replace(/[._]/g, " ");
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
  });
}
