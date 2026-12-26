// Shared router for the "Test eval against a tracing row" surfaces
// (TracingTestMode, TaskLivePreview). Routes between `/eval-playground/`,
// `/composite/execute/`, and `/composite/execute-adhoc/` so the
// composite-vs-single decision lives in one place.

import axios, { endpoints } from "src/utils/axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { parseRefusal, refusalMessage } from "src/utils/refusal";
import { verifySpanReadResponse } from "src/sections/projects/LLMTracing/spanReadReference";
import {
  knownUnavailableSides,
  unavailableSideForKey,
} from "src/components/traceDetailDrawer/contentUnavailable";
import { takesContextOptions } from "src/sections/common/EvalPicker/evalPickerConfigUtils";

import { resolvePath, unavailableSideForPath } from "./rowPathWalker";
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
  if (t === "Trace" && traceId) ctx.trace_id = traceId;
  if (t === "Session" && sessionId) ctx.session_id = sessionId;
  if (t === "VoiceCall" && traceId) ctx.trace_id = traceId;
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

// The sides of a voice call's root span. A voice detail's bare mapped paths
// resolve against the merged top level, which that span's marker describes.
const rootSpanUnavailableSides = (spanDetail) => {
  const spans = spanDetail?.observation_span;
  if (!Array.isArray(spans)) return [];
  const roots = spans.filter(
    (span) => span && typeof span === "object" && !span.parent_span_id,
  );
  const root =
    roots.find((span) => span.observation_type === "conversation") ??
    roots[0];
  return knownUnavailableSides(root?.content_unavailable);
};

// The variables, in mapping order, whose value `resolveMappingFromRow` would
// read from a side the backend listed in `content_unavailable`: that value is
// only a shortened preview and must never be evaluated as the content.
export const findUnavailableMappedVariables = (
  mapping,
  spanDetail,
  rowFields,
  currentRow,
) => {
  const rootSides = rootSpanUnavailableSides(spanDetail);
  const blocked = [];
  for (const [variable, field] of Object.entries(mapping || {})) {
    if (!field) continue;
    const hit = resolvePath(spanDetail, field);
    const val = hit.status === "resolved" ? hit.value : undefined;
    if (val !== undefined) {
      if (
        val !== null &&
        unavailableSideForPath(spanDetail, field, rootSides) !== null
      ) {
        blocked.push(variable);
      }
      continue;
    }
    if (!Array.isArray(rowFields)) continue;
    const rf = rowFields.find((f) => f?.key === field || f?.colId === field);
    if (rf?.raw === undefined || rf.raw === null) continue;
    const rowSides = [
      ...rootSides,
      ...knownUnavailableSides(spanDetail?.content_unavailable),
      ...knownUnavailableSides(currentRow?.content_unavailable),
    ];
    if (
      unavailableSideForKey(rowSides, field) !== null ||
      unavailableSideForKey(rowSides, rf.colId ?? "") !== null
    ) {
      blocked.push(variable);
    }
  }
  return blocked;
};

// The path each mapped variable is read from, so the server re-checks only
// the sides actually read.
export const mappedPaths = (mapping) => {
  const paths = {};
  for (const [variable, path] of Object.entries(mapping || {})) {
    if (typeof path === "string" && path !== "") paths[variable] = path;
  }
  return paths;
};

export const contentUnavailableRunMessage = (variables) =>
  `Can't run this test: the full content mapped to ${variables.join(", ")} could not be loaded, only a shortened preview. Retry in a moment or map a different field.`;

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

// Mirrors the server's _WHOLE_CONTEXT_EVAL_TYPE_IDS: an agent eval renders
// the whole span and a custom code eval hands every input to user code.
const WHOLE_CONTEXT_EVAL_TYPE_IDS = new Set([
  "AgentEvaluator",
  "CustomCodeEval",
]);

const readsWholeContext = (evalTypeId, evalType) => {
  const id = evalTypeId == null ? "" : String(evalTypeId);
  // Keyed on the evaluator id when known: built-in function evals
  // (Contains, Regex) are also typed "code" but read only mapped values.
  if (id) return WHOLE_CONTEXT_EVAL_TYPE_IDS.has(id);
  // A code eval without its id is left to the server's check.
  return String(evalType).toLowerCase() === "agent";
};

// The sides of a Span row's posted span_context that an eval reading the
// context whole would read as a preview. Only the posted `spanDetail` is
// read, never the list row.
export const findUnavailableWholeContextSides = ({
  evalTypeId,
  evalType,
  rowType,
  spanDetail,
} = {}) => {
  if (!readsWholeContext(evalTypeId, evalType)) return [];
  if (normalizeRowType(rowType) !== "Span") return [];
  const marked = knownUnavailableSides(spanDetail?.content_unavailable);
  return ["input", "output"].filter((side) => marked.includes(side));
};

export const contentUnavailableContextMessage = (sides) =>
  `Can't run this test: this eval reads the whole span, and its full ${sides.join(" and ")} could not be loaded, only a shortened preview. Retry in a moment.`;

// Returns: { ok, isComposite, output, reason, compositeResult, logId, raw, errorMessage }
// A run refused because a read side is only a stored preview returns
// { ok: false, isComposite, contentUnavailable: true, errorMessage } and
// sends no request.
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
  codeParams,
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

  // Never evaluate a stored preview as content: refuse before any request.
  // Session rows are resolved (and checked) by the server.
  if (!isSession) {
    const unavailable = findUnavailableMappedVariables(
      mapping,
      spanDetail,
      rowFields,
      currentRow,
    );
    if (unavailable.length > 0) {
      return {
        ok: false,
        isComposite,
        contentUnavailable: true,
        errorMessage: contentUnavailableRunMessage(unavailable),
      };
    }
  }
  // A composite's children are checked by the server.
  if (!isComposite) {
    const sides = findUnavailableWholeContextSides({
      evalTypeId: evalTypeIdOf(evalItem),
      evalType: evalTypeOf(evalItem),
      rowType: t,
      spanDetail,
    });
    if (sides.length > 0) {
      return {
        ok: false,
        isComposite,
        contentUnavailable: true,
        errorMessage: contentUnavailableContextMessage(sides),
      };
    }
  }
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
      // The server pops `mapping_paths` from the config before the children
      // run, and re-checks only the sides the mapped values were read from.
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

    // Single-eval: sessions send `mapping_paths` (BE resolves against the
    // real DB); other row types send the locally-resolved `mapping` plus the
    // `mapping_paths` its values were read from, which let the server
    // re-check only the span sides those values were read from.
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
