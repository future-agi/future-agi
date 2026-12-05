/**
 * Plain-language mapping for workspace_config backend error codes.
 * Raw internal error codes are never displayed directly to users.
 */

interface ApiErrorPayload {
  code?: string;
  message?: string;
  detail?: string;
  drifted_keys?: string[];
  superseded_by?: string;
  stale_items?: Array<{ kind: string; key: string; reason: string }>;
  errors?: Array<{ path: string; message: string }>;
}

const CODE_MESSAGES: Record<string, string> = {
  plan_stale:
    "This plan is out of date because the workspace changed. Run fagi settings plan again.",
  plan_already_applied:
    "This plan has already been applied and cannot be applied again.",
  apply_in_progress:
    "Another settings plan is applying in this workspace right now. Wait for it to finish and try again.",
  workspace_mismatch:
    "This plan targets a different workspace than the one currently selected.",
  source_drifted:
    "The source workspace has console edits that no plan applied. Run fagi settings plan on the source workspace first.",
  superseded:
    "A later applied plan changed the same setting. Roll back the later plan first.",
  kind_not_supported:
    "Only prompts are supported in settings files right now. Remove unsupported sections and try again.",
  invalid_document:
    "The settings file has validation errors. Fix the highlighted entries and run plan again.",
  ambiguous_name:
    "Multiple prompts share this name in the workspace. Rename one before planning.",
  ambiguous_plan_ref:
    "Multiple plans match this short reference. Open the plan with its full link.",
  irreversible_not_acknowledged:
    "Confirm that you understand the irreversible change before applying.",
  key_bound_to_workspace:
    "This API key is bound to one workspace. Promoting requires access to both workspaces.",
  source_has_no_managed_settings:
    "The selected source workspace has no file-managed settings to promote yet.",
  nothing_to_roll_back:
    "None of the applied changes in this plan can be rolled back.",
  name_taken:
    "A live prompt with that name already exists in this workspace. Rename or remove it first.",
  viewer_read_only:
    "Viewers cannot create or roll back settings plans. Ask a workspace admin for the Member role.",
  permission_denied:
    "You do not have permission to perform this action in this workspace.",
  not_found: "This settings plan could not be found in the current workspace.",
};

export function extractApiErrorPayload(err: unknown): ApiErrorPayload {
  if (!err || typeof err !== "object") return {};
  const maybeResponse = (err as { response?: { data?: unknown } }).response;
  const data = maybeResponse?.data ?? err;
  if (!data || typeof data !== "object") return {};
  return data as ApiErrorPayload;
}

export function formatWorkspaceConfigError(
  err: unknown,
  fallback = "Could not complete this settings action. Try again.",
): string {
  const payload = extractApiErrorPayload(err);
  const code = typeof payload.code === "string" ? payload.code : "";

  if (
    code === "source_drifted" &&
    Array.isArray(payload.drifted_keys) &&
    payload.drifted_keys.length > 0
  ) {
    return `The source workspace has console edits that no plan applied (${payload.drifted_keys.join(", ")}). Plan the source workspace first.`;
  }

  if (code === "superseded" && payload.superseded_by) {
    return `Plan ${payload.superseded_by} changed the same setting after this plan. Roll back ${payload.superseded_by} first.`;
  }

  if (code && CODE_MESSAGES[code]) {
    return CODE_MESSAGES[code];
  }

  // Only surface server message when it looks like plain prose (not an internal snake_case token).
  const candidate = payload.message || payload.detail;
  if (
    typeof candidate === "string" &&
    candidate.trim().length > 0 &&
    !/^[a-z0-9_]+$/.test(candidate.trim())
  ) {
    return candidate.trim();
  }

  return fallback;
}
