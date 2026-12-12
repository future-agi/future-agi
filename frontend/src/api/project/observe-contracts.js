import {
  TracerObservationSpanListSpansObserveResponse,
  TracerTraceGetGraphMethodsResponse,
  TracerTraceSessionListSessionsResponse,
  TracerTraceListTracesOfSessionResponse,
  TracerTraceVoiceCallDetailResponse,
  TracerTraceListVoiceCallsResponse,
} from "src/generated/api-contracts/api.zod";
import { z } from "zod";

// The OpenAPI document correctly marks graph values nullable, but the current
// Zod generator drops `x-nullable`. Extend the generated envelope/result so we
// keep all generated metadata validation while accepting the null gaps that
// the backend and chart renderers explicitly support.
const nullableGraphPoint = TracerTraceGetGraphMethodsResponse.shape.result.shape.data.element.extend({
  value: z.number().nullable(),
  primary_traffic: z.number().nullable().optional(),
  count: z.number().int().nonnegative().optional(),
  scored_count: z.number().int().nonnegative().optional(),
  unscored_count: z.number().int().nonnegative().optional(),
  completed_count: z.number().int().nonnegative().optional(),
  error_count: z.number().int().nonnegative().optional(),
  pending_count: z.number().int().nonnegative().optional(),
  running_count: z.number().int().nonnegative().optional(),
  skipped_count: z.number().int().nonnegative().optional(),
  failed_count: z.number().int().nonnegative().optional(),
  error_rate: z.number().nullable().optional(),
});
// The generated point requires a non-empty timestamp. A list of points takes
// any string instead, so a point whose timestamp is blank still has all of its
// other fields validated. That point alone is then removed, since it has no
// place on the time axis; the rest of its series, its skill-version cohort and
// the graph are kept.
const plottablePoints = (point) =>
  z
    .array(point.extend({ timestamp: z.string() }))
    .transform((points) =>
      points.filter(({ timestamp }) => timestamp.trim() !== ""),
    );
// The generated schema closes `metric_statistic` to today's enum. A newer
// server may name a statistic this tab predates (for example p95); rejecting
// it would fail the whole graph until a reload. Accept any string: the label
// logic keys on "mean" for latency and falls back to the plain name otherwise.
const traceGraphResponse = TracerTraceGetGraphMethodsResponse.extend({
  result: TracerTraceGetGraphMethodsResponse.shape.result.extend({
    data: plottablePoints(nullableGraphPoint),
    metric_statistic: z.string().optional(),
    series: z.array(z.object({
      version_id: z.string().uuid(),
      label: z.string(),
      data: plottablePoints(
        nullableGraphPoint.extend({ traces: z.number(), incomplete: z.number() }),
      ),
    })).optional(),
  }),
});

const successfulResult = (schema, payload, label) => {
  const response = schema.parse(payload);
  if (response.status !== true) {
    throw new Error(`${label} response was not successful`);
  }
  return response.result;
};

/** Parse one trace graph HTTP body into its sole presentation shape. */
export const parseTraceGraphResponse = (payload) =>
  successfulResult(traceGraphResponse, payload, "Trace graph");

/** Parse one Observe trace-list HTTP body into the generated result shape. */
export const parseTraceObserveListResponse = (payload) => {
  const result = successfulResult(
    TracerTraceListTracesOfSessionResponse,
    payload,
    "Trace list",
  );
  // Read only the generated, typed sidecar, never an arbitrary dynamic cell.
  // Nesting by project protects org-scoped pages with reused trace IDs.
  return {
    ...result,
    table: result.table.map((row) => ({
      ...row,
      _captureCoverage: result.trace_capture_coverage?.[row.project_id]?.[row.trace_id],
    })),
  };
};

/** Parse one Observe span-list HTTP body into the generated result shape. */
export const parseSpanObserveListResponse = (payload) =>
  successfulResult(
    TracerObservationSpanListSpansObserveResponse,
    payload,
    "Span list",
  );

/** Parse one Observe session-list HTTP body into the generated result shape. */
export const parseSessionObserveListResponse = (payload) =>
  successfulResult(
    TracerTraceSessionListSessionsResponse,
    payload,
    "Session list",
  );

/** Voice-call list is the declared direct-body exception (no result wrapper). */
export const parseVoiceCallListResponse = (payload) =>
  TracerTraceListVoiceCallsResponse.parse(payload);

/** Voice-call detail is a success envelope containing one detail object. */
export const parseVoiceCallDetailResponse = (payload) =>
  successfulResult(
    TracerTraceVoiceCallDetailResponse,
    payload,
    "Voice-call detail",
  );

/** Keep transport metadata while replacing the body with its canonical result. */
export const parseAxiosResult = (response, parser) => ({
  ...response,
  data: parser(response.data),
});
