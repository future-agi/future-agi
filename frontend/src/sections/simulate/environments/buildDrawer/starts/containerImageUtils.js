import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { INSPECTION_STAGES } from "src/api/simulate-environments/containerImageWorlds";
import { getApiErrorData } from "src/utils/apiError";

/** Format a list cleanly as "A, B and C" (matching Vel's ImageWorldDrawer). */
export const listOf = (xs) =>
  xs.length < 2
    ? xs.join("")
    : `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`;

/**
 * True when an image ref uses a mutable :tag without an @sha256: digest
 * (handles registries with an optional host:port prefix).
 */
export function hasTagOnly(imageRef) {
  const trimmed = String(imageRef || "").trim();
  if (!trimmed || /\s/.test(trimmed) || trimmed.includes("@")) return false;
  const lastSegment = trimmed.split("/").pop() || "";
  const colonIdx = lastSegment.indexOf(":");
  return colonIdx > 0 && colonIdx < lastSegment.length - 1;
}

function inferFailedStage(code, needsRegistryAuth) {
  if (needsRegistryAuth || code === "private_registry_auth_required") {
    return "verify_access";
  }
  if (
    code === "image_not_found" ||
    code === "image_ref_invalid" ||
    code === "image_ref_unpinned" ||
    code === "image_digest_mismatch"
  ) {
    return "resolve_digest";
  }
  if (code === "runtime_unsupported") {
    return "detect_runtime";
  }
  if (
    code === "network_refused" ||
    code === "inspection_timeout" ||
    code === "image_probe_failed" ||
    code === "image_export_failed" ||
    code === "image_export_too_large" ||
    code === "image_schema_invalid" ||
    code === "container_world_empty" ||
    code === "container_world_unmaterializable"
  ) {
    return "inspect_schema";
  }
  return null;
}

export function parseInspectionFailure(err) {
  const payload = getApiErrorData(err);
  const rawCode =
    typeof payload.error === "string"
      ? payload.error
      : typeof payload.code === "string"
        ? payload.code
        : null;
  const needsRegistryAuth =
    Boolean(payload.needs_registry_auth) ||
    rawCode === "private_registry_auth_required";
  const code = needsRegistryAuth ? "private_registry_auth_required" : rawCode;
  const failedStage =
    typeof payload.failed_stage === "string" && payload.failed_stage.trim()
      ? payload.failed_stage.trim()
      : inferFailedStage(code, needsRegistryAuth);
  const stages = payload.stages || null;
  const supportedRuntimes = Array.isArray(payload.supported_runtimes)
    ? payload.supported_runtimes
    : null;
  const retryable =
    typeof payload.retryable === "boolean"
      ? payload.retryable
      : code === "inspection_timeout";

  return {
    code,
    message: errorMessage(err),
    failedStage,
    stages,
    supportedRuntimes,
    needsRegistryAuth,
    retryable,
  };
}

function normalizeStageStatus(rawStatus) {
  const value = String(rawStatus || "").toLowerCase();
  if (["done", "completed", "passed", "ok", "succeeded"].includes(value)) {
    return "done";
  }
  if (["failed", "error", "refused", "timeout"].includes(value)) {
    return "failed";
  }
  if (["running", "in_progress", "active"].includes(value)) {
    return "running";
  }
  return "pending";
}

/** @param {{ stages?: unknown, failedStage?: string | null, inspecting?: boolean, inspected?: boolean }} progress */
export function normalizeInspectionStages({
  stages = null,
  failedStage = null,
  inspecting = false,
  inspected = false,
}) {
  if (Array.isArray(stages) && stages.length > 0) {
    const byId = new Map();
    stages.forEach((entry) => {
      if (!entry || typeof entry !== "object") return;
      const key = entry.id || entry.stage || entry.key;
      if (key) byId.set(key, entry);
    });
    return INSPECTION_STAGES.map((def) => {
      const entry = byId.get(def.id);
      if (entry) {
        return {
          id: def.id,
          label: entry.label || def.label,
          status: normalizeStageStatus(entry.status),
          detail:
            typeof entry.detail === "string"
              ? entry.detail
              : typeof entry.message === "string"
                ? entry.message
                : "",
        };
      }
      return {
        id: def.id,
        label: def.label,
        status: failedStage === def.id ? "failed" : "pending",
        detail: "",
      };
    });
  }

  if (stages && typeof stages === "object") {
    return INSPECTION_STAGES.map((def) => {
      const entry = stages[def.id];
      if (typeof entry === "string") {
        return {
          id: def.id,
          label: def.label,
          status: normalizeStageStatus(entry),
          detail: "",
        };
      }
      if (entry && typeof entry === "object") {
        return {
          id: def.id,
          label: entry.label || def.label,
          status: normalizeStageStatus(entry.status),
          detail: typeof entry.detail === "string" ? entry.detail : "",
        };
      }
      return { id: def.id, label: def.label, status: "pending", detail: "" };
    });
  }

  if (failedStage) {
    const failedIdx = INSPECTION_STAGES.findIndex((s) => s.id === failedStage);
    return INSPECTION_STAGES.map((def, idx) => {
      let status = "pending";
      if (failedIdx >= 0) {
        if (idx < failedIdx) status = "done";
        else if (idx === failedIdx) status = "failed";
      }
      return { id: def.id, label: def.label, status, detail: "" };
    });
  }

  if (inspecting) {
    return INSPECTION_STAGES.map((def) => ({
      id: def.id,
      label: def.label,
      status: "pending",
      detail: "",
    }));
  }

  if (inspected) {
    return INSPECTION_STAGES.map((def) => ({
      id: def.id,
      label: def.label,
      status: "done",
      detail: "",
    }));
  }

  return [];
}
