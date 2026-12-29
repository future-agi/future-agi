import { Events, trackEvent } from "src/utils/Mixpanel";
import { getApiErrorStatus, getApiErrorText } from "src/utils/apiError";
import { hasBlockingPreflightCheck } from "src/api/simulate-environments/preflightChecks";
import { worldWayOf } from "./starts/startItems";

const CODE_WAYS = new Set([
  "from-code",
  "upload",
  "github",
  "gitlab",
  "bitbucket",
  "git",
  "repo",
  "connect-code",
]);

const CODE_PANELS = new Set(["fromCode", "upload", "repo", "connectCode"]);

const PLATFORM_PANELS = new Set([
  "hosted",
  "hostedPlatform",
  "livekit",
  "phone",
  "chatEndpoint",
  "cuaEndpoint",
  "urlToGym",
]);

export function classifyBuildPath(way, panel) {
  if (way === "scratch" || panel === "scratch") return "scratch";
  if (way === "mcp-world" || panel === "mcpWorld") return "mcp";
  if (way === "saas-sandbox" || panel === "sandbox") return "sandbox";
  if (way === "container-image" || panel === "containerImage") {
    return "container";
  }
  if (panel === "ready" || worldWayOf(way)) return "ready_environment";
  if (CODE_WAYS.has(way) || CODE_PANELS.has(panel)) return "code";
  if (PLATFORM_PANELS.has(panel)) return "platform";
  if (way) return "platform";
  return "other";
}

export function classifySourceKind(sourceOrDraft) {
  if (!sourceOrDraft || typeof sourceOrDraft !== "object") return "unknown";
  const explicit =
    sourceOrDraft.provider ||
    sourceOrDraft.connector ||
    sourceOrDraft.sourceType ||
    sourceOrDraft.source_type ||
    sourceOrDraft.kind ||
    sourceOrDraft.type;
  if (typeof explicit === "string" && explicit.trim()) {
    return explicit.trim().toLowerCase();
  }
  if (sourceOrDraft.uploadId || sourceOrDraft.upload_id) return "upload";
  if (sourceOrDraft.repo || sourceOrDraft.repoUrl || sourceOrDraft.repo_url) {
    return "git";
  }
  if (sourceOrDraft.url || sourceOrDraft.endpoint) return "endpoint";
  return "unknown";
}

export function classifyPreflightReason(data, keys) {
  if (!data || typeof data !== "object") return "unknown";
  const blockingCheck = (data.checks || []).find(
    (check) =>
      check?.status === "block" ||
      check?.status === "failed" ||
      check?.status === "error",
  );
  if (blockingCheck?.reason_code) return String(blockingCheck.reason_code);
  if (blockingCheck?.id) return String(blockingCheck.id);
  if (Array.isArray(data.rejected) && data.rejected.length > 0) {
    return "credentials_rejected";
  }
  if (keys && !keys.proceed) return "credentials_blocked";
  if (data.ready_to_submit === false) return "not_ready";
  return "ok";
}

export function classifyErrorReason(error) {
  const httpStatus =
    getApiErrorStatus(error) ??
    (typeof error?.status === "number" ? error.status : null);
  const rawMessage = getApiErrorText(error, [
    "detail",
    "message",
  ]).toLowerCase();

  if (
    rawMessage.includes("not found") &&
    (rawMessage.includes("repository") || rawMessage.includes("private"))
  ) {
    return { failureClass: "private_repo_or_not_found", httpStatus };
  }
  if (httpStatus === 401 || httpStatus === 403) {
    return { failureClass: "auth_error", httpStatus };
  }
  if (httpStatus === 422 || httpStatus === 400) {
    return { failureClass: "validation_error", httpStatus };
  }
  if (httpStatus === 502 || httpStatus === 503 || httpStatus === 504) {
    return { failureClass: "bad_gateway", httpStatus };
  }
  if (httpStatus !== null && httpStatus >= 500) {
    return { failureClass: "server_error", httpStatus };
  }
  if (
    error?.code === "ERR_NETWORK" ||
    error?.transportCode === "ERR_NETWORK" ||
    rawMessage.includes("network")
  ) {
    return { failureClass: "network_error", httpStatus };
  }
  return { failureClass: "client_error", httpStatus };
}

export function trackBuildDrawerOpened({ way = null, resumed = false } = {}) {
  const worldWay = worldWayOf(way);
  trackEvent(Events.simulateBuildDrawerOpened, {
    way: worldWay ? `world:${worldWay.tab}` : way || "catalog",
    path_category: way ? classifyBuildPath(way, null) : "catalog",
    resumed: Boolean(resumed),
  });
}

export function trackBuildPathSelected({
  way = null,
  panel = null,
  resumed = false,
} = {}) {
  const worldWay = worldWayOf(way);
  trackEvent(Events.simulateBuildPathSelected, {
    way: worldWay ? `world:${worldWay.tab}` : way || "unknown",
    path_category: classifyBuildPath(way, panel),
    panel: panel || "unknown",
    resumed: Boolean(resumed),
  });
}

export function trackBuildSourcePrepared({
  status,
  sourceKind = "unknown",
  reasonCode = null,
} = {}) {
  trackEvent(Events.simulateBuildSourcePrepared, {
    status,
    source_kind: sourceKind,
    ...(reasonCode ? { reason_code: reasonCode } : {}),
  });
}

export function trackBuildPreflightCompleted({
  data = null,
  error = null,
  keys = null,
  canCommit = false,
  sourceKind = "unknown",
} = {}) {
  if (error) {
    const { failureClass, httpStatus } = classifyErrorReason(error);
    trackEvent(Events.simulateBuildPreflightCompleted, {
      status: "error",
      source_kind: sourceKind,
      ready_to_submit: false,
      can_commit: false,
      has_blocking_check: false,
      reason_code: failureClass,
      ...(httpStatus !== null ? { http_status: httpStatus } : {}),
    });
    return;
  }
  const hasBlock = hasBlockingPreflightCheck(data);
  const readyToSubmit = data?.ready_to_submit === true && !hasBlock;
  trackEvent(Events.simulateBuildPreflightCompleted, {
    status: canCommit && readyToSubmit ? "passed" : "blocked",
    source_kind: sourceKind,
    ready_to_submit: readyToSubmit,
    can_commit: Boolean(canCommit),
    has_blocking_check: hasBlock,
    reason_code: classifyPreflightReason(data, keys),
  });
}

export function trackBuildSubmitted({
  status,
  envId = null,
  sourceKind = "unknown",
  parallelism = null,
  failureClass = null,
  httpStatus = null,
} = {}) {
  trackEvent(Events.simulateBuildSubmitted, {
    status,
    source_kind: sourceKind,
    ...(envId ? { env_id: String(envId) } : {}),
    ...(typeof parallelism === "number" ? { parallelism } : {}),
    ...(failureClass ? { failure_class: failureClass } : {}),
    ...(httpStatus !== null ? { http_status: httpStatus } : {}),
  });
}
