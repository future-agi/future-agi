// Shared router for the "Test eval against a tracing row" surfaces
// (TracingTestMode, TaskLivePreview). Routes between `/eval-playground/`,
// `/composite/execute/`, and `/composite/execute-adhoc/` so the
// composite-vs-single decision lives in one place.

import axios, { endpoints } from "src/utils/axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { verifySpanReadResponse } from "src/sections/projects/LLMTracing/spanReadReference";
import {
  knownUnavailableSides,
  unavailableSideForKey,
} from "src/components/traceDetailDrawer/contentUnavailable";

import { resolvePath, unavailableSideForPath } from "./rowPathWalker";
import { buildCompositeRuntimeConfig } from "../Helpers/compositeRuntimeConfig";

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

// A voice-call detail keeps its root span's marker on `observation_span`,
// while bare mapped paths resolve against the merged top level, so the root
// span's sides describe the top level too.
const voiceRootSides = (spanDetail) => {
  const spans = spanDetail?.observation_span;
  if (!Array.isArray(spans)) return [];
  const root =
    spans.find(
      (s) => !s?.parent_span_id && s?.observation_type === "conversation",
    ) || spans.find((s) => !s?.parent_span_id);
  return knownUnavailableSides(root?.content_unavailable);
};

// The mapped variables whose value resolveMappingFromRow would read from a
// side the API listed under `content_unavailable`. That side holds only the
// stored preview, so it must never be evaluated as the content.
export const findUnavailableMappedVariables = (
  mapping,
  spanDetail,
  rowFields,
  currentRow,
) => {
  const rootSides = voiceRootSides(spanDetail);
  const rowSides = [
    ...rootSides,
    ...knownUnavailableSides(spanDetail?.content_unavailable),
    ...knownUnavailableSides(currentRow?.content_unavailable),
  ];
  const blocked = [];
  for (const [variable, field] of Object.entries(mapping || {})) {
    if (!field) continue;
    const hit = resolvePath(spanDetail, field);
    const val = hit.status === "resolved" ? hit.value : undefined;
    if (val !== undefined) {
      if (val !== null && unavailableSideForPath(spanDetail, field, rootSides))
        blocked.push(variable);
      continue;
    }
    // The rowFields fallback reads the list row's own value.
    if (!Array.isArray(rowFields)) continue;
    const rf = rowFields.find((f) => f.key === field || f.colId === field);
    if (rf?.raw === undefined || rf.raw === null) continue;
    if (
      unavailableSideForKey(rowSides, field) ||
      unavailableSideForKey(rowSides, rf.colId ?? "")
    )
      blocked.push(variable);
  }
  return blocked;
};

// The path each mapped variable is resolved from. Sent with the resolved
// values so the server refuses only a side a mapped value was read from
// (the same per-variable rule as findUnavailableMappedVariables).
export const mappedPaths = (mapping) =>
  Object.fromEntries(
    Object.entries(mapping || {}).filter(
      ([, field]) => typeof field === "string" && field,
    ),
  );

export const contentUnavailableRunMessage = (variables) =>
  `Can't run this test: the full content mapped to ${variables.join(", ")} could not be loaded, only a shortened preview. Retry in a moment or map a different field.`;

// An agent eval renders the whole span ({{span}}, {{span.X}}) and loads it
// into its tools; a custom code eval hands every input to the user's code.
// Either reads a Span row's span_context whole, not only the mapped values.
// Keyed, as on the server, on the evaluator the template runs
// (config.eval_type_id): a built-in function eval also has eval_type "code"
// but reads only its mapped values.
const WHOLE_CONTEXT_EVAL_TYPE_IDS = new Set([
  "AgentEvaluator",
  "CustomCodeEval",
]);

// The eval type of a configured eval item, lower-cased; "" when not known.
export const evalTypeOf = (evalItem) =>
  String(
    evalItem?.evalType ??
      evalItem?.eval_type ??
      evalItem?.evalTemplate?.evalType ??
      evalItem?.evalTemplate?.eval_type ??
      "",
  ).toLowerCase();

// The evaluator a configured eval item's template runs (its
// config.eval_type_id); "" when not known.
export const evalTypeIdOf = (evalItem) =>
  String(
    evalItem?.evalTypeId ??
      evalItem?.eval_type_id ??
      evalItem?.evalTemplate?.config?.eval_type_id ??
      evalItem?.evalTemplate?.config?.evalTypeId ??
      "",
  );

// The sides of a Span row's span_context that hold only the stored preview,
// when the eval reads that context whole; [] for any other eval or row type,
// which keep the per-variable rule. Without its `evalTypeId`, only an agent
// eval is refused here; the server refuses a custom code eval (503).
// Only the posted span_context (`spanDetail`) is read, never the list row.
export const findUnavailableWholeContextSides = ({
  evalTypeId,
  evalType,
  rowType,
  spanDetail,
}) => {
  const typeId = String(evalTypeId || "");
  const readsWhole = typeId
    ? WHOLE_CONTEXT_EVAL_TYPE_IDS.has(typeId)
    : String(evalType || "").toLowerCase() === "agent";
  if (!readsWhole) return [];
  if (normalizeRowType(rowType) !== "Span") return [];
  const marked = new Set(
    knownUnavailableSides(spanDetail?.content_unavailable),
  );
  return ["input", "output"].filter((side) => marked.has(side));
};

export const contentUnavailableContextMessage = (sides) =>
  `Can't run this test: this eval reads the whole span, and its full ${sides.join(" and ")} could not be loaded, only a shortened preview. Retry in a moment.`;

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

  // Refuse before any request rather than evaluate a stored preview.
  const unavailableVariables = isSession
    ? []
    : findUnavailableMappedVariables(
        mapping,
        spanDetail,
        rowFields,
        currentRow,
      );
  if (unavailableVariables.length) {
    return {
      ok: false,
      isComposite,
      contentUnavailable: true,
      errorMessage: contentUnavailableRunMessage(unavailableVariables),
    };
  }
  // A composite's children are checked by the server, which knows each one's
  // evaluator type.
  const unavailableSides = isComposite
    ? []
    : findUnavailableWholeContextSides({
        evalTypeId: evalTypeIdOf(evalItem),
        evalType: evalTypeOf(evalItem),
        rowType: t,
        spanDetail,
      });
  if (unavailableSides.length) {
    return {
      ok: false,
      isComposite,
      contentUnavailable: true,
      errorMessage: contentUnavailableContextMessage(unavailableSides),
    };
  }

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
      const paths = isSession ? {} : mappedPaths(mapping);
      if (Object.keys(paths).length) compositeConfig.mapping_paths = paths;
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
    // real DB); other row types send the locally-resolved `mapping`, with
    // the paths the values came from so the server re-checks only the span
    // sides they read.
    const autoCtx = buildAutoCtx({ rowType: t, currentRow, spanDetail });
    const singleConfig = { ...singleEvalConfigExtras };
    if (!isSession) singleConfig.mapping = resolvedMapping;
    if (codeParams && Object.keys(codeParams).length > 0) {
      singleConfig.params = { ...(singleConfig.params || {}), ...codeParams };
    }
    const rowPaths = isSession ? {} : mappedPaths(mapping);
    const payload = {
      template_id: templateId,
      model,
      error_localizer: errorLocalizerEnabled,
      config: singleConfig,
      ...(isSession ? { mapping_paths: mapping || {} } : {}),
      ...(Object.keys(rowPaths).length ? { mapping_paths: rowPaths } : {}),
      ...autoCtx,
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
      errorMessage: getSafeActionErrorMessage(
        err,
        "Failed to run evaluation. Please retry.",
      ),
      raw: err,
    };
  }
};
