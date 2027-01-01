// Shared router for the "Test eval against a tracing row" surfaces
// (TracingTestMode, TaskLivePreview). Routes between `/eval-playground/`,
// `/composite/execute/`, and `/composite/execute-adhoc/` so the
// composite-vs-single decision lives in one place.

import axios, { endpoints } from "src/utils/axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { parseRefusal, refusalMessage } from "src/utils/refusal";
import { verifySpanReadResponse } from "src/sections/projects/LLMTracing/spanReadReference";
import { takesContextOptions } from "src/sections/common/EvalPicker/evalPickerConfigUtils";

import { resolvePath } from "./rowPathWalker";
import { buildCompositeRuntimeConfig } from "../Helpers/compositeRuntimeConfig";

export const EVAL_RUN_FAILED_MESSAGE =
  "Failed to run evaluation. Please retry.";

// The message for an eval run that did not start. A refusal (the server's
// error envelope, e.g. a code sandbox that is not set up or code the sandbox
// blocks) says its cause and next step; any other error keeps the safe
// server sentence or the old fallback. Plain text only.
export const evalRunErrorMessage = (
  error,
  fallback = EVAL_RUN_FAILED_MESSAGE,
) => {
  const refusal = parseRefusal(error);
  if (refusal) return refusalMessage(refusal);
  return getSafeActionErrorMessage(error, fallback);
};

export const normalizeRowType = (value) => {
  if (!value) return "Span";
  const v = String(value).toLowerCase();
  if (v === "span" || v === "spans") return "Span";
  if (v === "trace" || v === "traces") return "Trace";
  if (v === "session" || v === "sessions") return "Session";
  if (
    v === "voicecall" ||
    v === "voicecalls" ||
    v === "voice_calls" ||
    v === "voice"
  ) {
    return "VoiceCall";
  }
  return "Span";
};

// A selected physical span is already authorized and verified by its detail
// GET. Re-resolving a bare ID could evaluate a different service/hour/version.
// Other row types retain their existing separate context contracts.
export const buildAutoCtx = ({ rowType, currentRow, spanDetail }) => {
  const ctx = {};
  if (!currentRow) return ctx;
  const t = normalizeRowType(rowType);
  if (t === "Span")
    return {
      span_context: verifySpanReadResponse(currentRow, spanDetail),
    };
  const traceId = currentRow.trace_id || currentRow.traceId;
  const sessionId = currentRow.session_id || currentRow.sessionId;
  const projectId =
    currentRow.project_id ||
    currentRow.projectId ||
    spanDetail?.project_id ||
    spanDetail?.projectId;
  if (t === "Trace" && traceId) {
    ctx.trace_id = traceId;
    if (projectId) ctx.project_id = projectId;
  }
  if (t === "Session" && sessionId) {
    ctx.session_id = sessionId;
    if (projectId) ctx.project_id = projectId;
  }
  if (t === "VoiceCall" && traceId) {
    ctx.trace_id = traceId;
    if (projectId) ctx.project_id = projectId;
  }
  return ctx;
};

// Composite ctx: full objects — the composite endpoint doesn't resolve IDs.
export const buildCompositeCtx = ({ rowType, currentRow, spanDetail }) => {
  const ctx = {};
  const t = normalizeRowType(rowType);
  if (t === "Span")
    ctx.span_context = verifySpanReadResponse(currentRow, spanDetail);
  if (t === "Trace" && currentRow) ctx.trace_context = currentRow;
  if (t === "Session" && currentRow) ctx.session_context = currentRow;
  if (t === "VoiceCall" && currentRow) ctx.trace_context = currentRow;
  return ctx;
};

// `rowFields` is an optional fallback for fields not present in spanDetail
// (e.g. annotation columns in the TracingTestMode mapping panel).
export const resolveMappingFromRow = (mapping, spanDetail, rowFields) => {
  const resolved = {};
  for (const [variable, field] of Object.entries(mapping || {})) {
    if (!field) continue;
    const hit = resolvePath(spanDetail, field);
    let val = hit.status === "resolved" ? hit.value : undefined;
    if (val === undefined && Array.isArray(rowFields)) {
      const rf = rowFields.find((f) => f.key === field || f.colId === field);
      if (rf?.raw !== undefined && rf.raw !== null) {
        val = rf.raw;
      }
    }
    if (val !== undefined && val !== null) {
      resolved[variable] =
        typeof val === "object" ? JSON.stringify(val) : String(val);
    }
  }
  return resolved;
};

// Maps each configured variable to the non-empty field path it was read from.
export const mappedPaths = (mapping) => {
  const paths = {};
  for (const [variable, path] of Object.entries(mapping || {})) {
    if (typeof path === "string" && path !== "") paths[variable] = path;
  }
  return paths;
};

export const evalTypeOf = (evalItem) =>
  String(
    evalItem?.evalType ??
      evalItem?.eval_type ??
      evalItem?.evalTemplate?.evalType ??
      evalItem?.evalTemplate?.eval_type ??
      "",
  ).toLowerCase();

export const evalTypeIdOf = (evalItem) =>
  String(
    evalItem?.evalTypeId ??
      evalItem?.eval_type_id ??
      evalItem?.evalTemplate?.config?.eval_type_id ??
      evalItem?.evalTemplate?.config?.evalTypeId ??
      "",
  );

const CALL_FIELDS = [
  "status",
  "call_type",
  "started_at",
  "duration_seconds",
  "call_summary",
  "ended_reason",
];
const CALL_AGENT_ROLES = new Set(["agent", "assistant", "bot"]);

// The call a task's run hands an agent eval of a voice call (the server's
// build_call_context): what was said, in order, and how the call went. Phone
// numbers and recordings stay out, and so does the id, which would name a
// simulation call. The judge reads it only where call context is on or its
// prompt names the call.
const buildVoiceCallCtx = (evalItem, callDetail) => {
  if (!takesContextOptions(evalTypeOf(evalItem), evalItem?.model)) return {};
  const said = callDetail?.transcript;
  const transcript = (Array.isArray(said) ? said : [])
    .filter((turn) => typeof turn?.content === "string" && turn.content.trim())
    .map(({ role, content }) => ({
      speaker: CALL_AGENT_ROLES.has(String(role).toLowerCase())
        ? "agent"
        : role || "unknown",
      content,
    }));
  if (transcript.length === 0) return {};
  const fields = CALL_FIELDS.map((key) => [key, callDetail[key]]).filter(
    ([, value]) => value != null && value !== "",
  );
  return {
    call_context: {
      ...Object.fromEntries(fields),
      message_count: transcript.length,
      transcript,
    },
  };
};

// Returns: { ok, isComposite, output, reason, compositeResult, logId, raw, errorMessage }
//
// `singleEvalConfigExtras` / `compositeConfigExtras` are merged into the
// outgoing `config` — callers use them to forward saved `run_config` flags
// (TaskLivePreview) or UI-form params (TracingTestMode).
export const executeEvalForRow = async ({
  evalItem,
  rowType,
  currentRow,
  spanDetail,
  mapping,
  rowFields,
  codeParams = evalItem?.config?.params ?? evalItem?.params,
  errorLocalizerEnabled = false,
  compositeAdhocConfig = null,
  singleEvalConfigExtras = {},
  compositeConfigExtras = {},
}) => {
  const templateId = evalItem?.template_id ?? evalItem?.templateId;
  const model = evalItem?.model || "turing_large";
  const templateType = evalItem?.template_type ?? evalItem?.templateType;
  const isComposite = templateType === "composite" || !!compositeAdhocConfig;
  const t = normalizeRowType(rowType);
  const isSession = t === "Session";

  // Sessions skip the walk — single delegates via `mapping_paths`, composite
  // uses `session_context = currentRow`.
  const resolvedMapping = isSession
    ? {}
    : resolveMappingFromRow(mapping, spanDetail, rowFields);

  const paths = isSession ? {} : mappedPaths(mapping);
  const hasPaths = Object.keys(paths).length > 0;

  try {
    if (isComposite) {
      const compositeCtx = buildCompositeCtx({
        rowType: t,
        currentRow,
        spanDetail,
      });
      const compositeConfig = buildCompositeRuntimeConfig({
        config: compositeConfigExtras,
        codeParams,
      });
      // The server pops `mapping_paths` from the config before the children run.
      if (hasPaths) compositeConfig.mapping_paths = paths;
      const basePayload = {
        mapping: resolvedMapping,
        model,
        error_localizer: errorLocalizerEnabled,
        config: compositeConfig,
        ...compositeCtx,
      };
      const url = compositeAdhocConfig
        ? endpoints.develop.eval.executeCompositeEvalAdhoc
        : endpoints.develop.eval.executeCompositeEval(templateId);
      const payload = compositeAdhocConfig
        ? { ...compositeAdhocConfig, ...basePayload }
        : basePayload;
      const { data } = await axios.post(url, payload);
      if (!data?.status) {
        return {
          ok: false,
          isComposite: true,
          errorMessage: "Evaluation failed. Please retry.",
          raw: data,
        };
      }
      const result = data.result;
      return {
        ok: true,
        isComposite: true,
        output:
          result?.aggregation_enabled && result?.aggregate_score != null
            ? result.aggregate_score
            : null,
        reason: result?.summary || "",
        compositeResult: result,
        raw: result,
      };
    }

    // Single-eval: sessions send `mapping_paths` so the backend resolves
    // values from `session_id`; other row types send the locally-resolved
    // `mapping` along with the configured `mapping_paths`.
    const autoCtx = buildAutoCtx({ rowType: t, currentRow, spanDetail });
    const singleConfig = { ...singleEvalConfigExtras };
    if (!isSession) singleConfig.mapping = resolvedMapping;
    if (codeParams && Object.keys(codeParams).length > 0) {
      singleConfig.params = { ...(singleConfig.params || {}), ...codeParams };
    }
    let singlePaths = null;
    if (isSession) singlePaths = mapping || {};
    else if (hasPaths) singlePaths = paths;
    const payload = {
      template_id: templateId,
      model,
      error_localizer: errorLocalizerEnabled,
      config: singleConfig,
      ...(singlePaths ? { mapping_paths: singlePaths } : {}),
      ...autoCtx,
      ...(t === "VoiceCall" ? buildVoiceCallCtx(evalItem, spanDetail) : {}),
    };
    const { data } = await axios.post(
      endpoints.develop.eval.evalPlayground,
      payload,
    );
    if (!data?.status) {
      return {
        ok: false,
        isComposite: false,
        // A 2xx transport response can still wrap provider/query failures in
        // `result`. That payload is not a user-safe error channel.
        errorMessage: "Evaluation failed. Please retry.",
        raw: data,
      };
    }
    return {
      ok: true,
      isComposite: false,
      output: data.result,
      raw: data.result,
      logId: data.result?.log_id ?? null,
    };
  } catch (err) {
    return {
      ok: false,
      isComposite,
      errorMessage: evalRunErrorMessage(err),
      raw: err,
    };
  }
};
