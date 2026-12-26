import { getNumberValidation } from "src/utils/validation";
import isEqual from "lodash/isEqual";
import { formatTaskFilters } from "../common";
import { z } from "zod";
import {
  presetToRange,
  presetToToken,
} from "src/sections/projects/timeWindowPresets";
import { serializeTaskFilterRowsForApi } from "src/sections/common/EvalsTasks/task_filter_serialization";
import {
  samplingPolicyErrors,
  samplingPolicyForApi,
} from "src/sections/tasks/components/samplingPolicyForm";
import { executionErrors, executionPayload } from "../task_execution";
import { webhookErrors, webhookPayload } from "../task_webhook";

const TASK_FILTER_PROPERTY_TO_API = {
  span_kind: "observation_type",
  observation_type: "observation_type",
};

export const getTaskFilterApiKey = (property) =>
  TASK_FILTER_PROPERTY_TO_API[property] || property;

// Form-row `property` → outer-filters sibling key the BE honors. `node_type`
// is a FE alias for `observation_type` (the eval-task handler can't resolve
// it directly), so route it via the dedicated sibling branch.
const TOP_LEVEL_SIBLING_KEY_BY_PROPERTY = {
  observation_type: "observation_type",
  node_type: "observation_type",
  span_kind: "observation_type",
  session_id: "session_id",
  trace_id: "trace_id",
};

// Source-less positive ID links retain their legacy sibling payload.
// Explicit identities and exclusions need canonical rows to retain semantics.
const isCanonicalIdFilter = (filter) =>
  ["trace_id", "session_id"].includes(filter?.property) &&
  Boolean(
    filter.apiColType ||
      filter.filterConfig?.colType ||
      filter.fieldCategory ||
      filter.registryId ||
      filter.property_id ||
      !["equals", "in"].includes(filter.filterConfig?.filterOp || "equals"),
  );

// One form row → one wire entry. Cross-row composition is the BE's job —
// merging same-column rows would collapse "not_contains A AND not_contains B"
// into "in [A, B]" and invert intent. OR is expressed within a single multi-
// value `in`/`not_in` row, not across rows.
export const extractAttributeFilters = (filters) => {
  const attributeRows = (filters || []).filter((f) => {
    if (!f) return false;
    // Sibling keys are emitted separately by getNewTaskFilters.
    if (isCanonicalIdFilter(f)) return true;
    if (f.property in TOP_LEVEL_SIBLING_KEY_BY_PROPERTY) return false;
    // Legacy rows with neither apiColType nor propertyId are BE no-ops.
    if (!f.propertyId && f.property !== "attributes") return false;
    return true;
  });

  return serializeTaskFilterRowsForApi(attributeRows);
};

// Sibling-key extraction: rows whose property maps to a top-level BE key
// (observation_type / node_type / session_id) → flat per-field array.
const extractSiblingFilters = (filters) => {
  const out = {};
  (filters || []).forEach((f) => {
    // Preserve old saved span links without retyping canonical or raw rows.
    const beKey =
      TOP_LEVEL_SIBLING_KEY_BY_PROPERTY[f?.property] ||
      (f?.property === "span_id" &&
      !f.propertyId &&
      !f.apiColType &&
      !f.filterConfig?.colType &&
      !f.fieldCategory &&
      !f.registryId &&
      !f.property_id
        ? "span_id"
        : undefined);
    if (!beKey || isCanonicalIdFilter(f)) return;
    const val = f?.filterConfig?.filterValue;
    const vals = Array.isArray(val)
      ? val
      : val !== undefined && val !== null && val !== ""
        ? [val]
        : [];
    if (vals.length === 0) return;
    if (out[beKey]) {
      out[beKey].push(...vals);
    } else {
      out[beKey] = [...vals];
    }
  });
  return out;
};

// Keep byte-significant stored clauses (including legacy entries without a
// col_type), not the editor's canonical rendering of them. Associate edits
// with their original slot; append new clauses to the current list. Older
// clauses that the form can't display survive even when another row changes.
function samplingEditFilters(saved, rows, siblings) {
  const originalRows = formatTaskFilters(saved, true);
  const wire = { ...saved, ...siblings };
  delete wire.date_range;
  delete wire.date_preset;
  for (const [key, previous] of Object.entries(
    extractSiblingFilters(originalRows),
  )) {
    if (!Object.hasOwn(siblings, key)) delete wire[key];
    else if (isEqual(siblings[key], previous)) wire[key] = saved[key];
  }
  for (const list of ["filters", "span_attributes_filters"]) {
    const original = new Map(
      originalRows
        .filter((r) => r.storedFilterList === list)
        .map((r) => [r.storedFilterIndex, r]),
    );
    const replacements = new Map();
    const added = [];
    rows
      .filter((r) => (r.storedFilterList || "filters") === list)
      .forEach((row) => {
        const items = extractAttributeFilters([row]);
        const index = row.storedFilterIndex;
        if (!original.has(index)) added.push(...items);
        else {
          const unchanged = isEqual(
            items,
            extractAttributeFilters([original.get(index)]),
          );
          replacements.set(index, [
            ...(replacements.get(index) || []),
            ...(unchanged ? [saved[list][index]] : items),
          ]);
        }
      });
    if (Object.hasOwn(saved, list) || added.length) {
      wire[list] = [
        ...(saved[list] || []).flatMap((raw, index) =>
          original.has(index) ? replacements.get(index) || [] : [raw],
        ),
        ...added,
      ];
    }
  }
  return wire;
}

export const getNewTaskFilters = (data, projectId, ignoreDate = false) => {
  const filters = { project_id: projectId?.length ? projectId : null };

  Object.assign(filters, extractSiblingFilters(data?.filters));

  // A sampling policy's own event-time window is the only time authority for
  // its population. Never send a second, hidden task date range with it.
  if (data?.runType === "historical" && !ignoreDate && !data?.samplingPolicy) {
    // A relative preset re-anchors to now on save; Custom is kept verbatim.
    // Writing the key every save is also what migrates pre-existing tasks.
    const preset = data?.datePreset || "Custom";
    const range = presetToRange(preset);
    const [start, end] = range || [data?.startDate, data?.endDate];
    filters["date_preset"] = presetToToken(preset);
    filters["date_range"] = [
      new Date(start).toISOString(),
      new Date(end).toISOString(),
    ];
  }

  if (data?.samplingPolicy && data.storedFilterEnvelope) {
    // Both lists have already been placed into the wire envelope. Callers
    // must not append another canonical list over the restored one.
    return {
      filters: samplingEditFilters(
        data.storedFilterEnvelope,
        data.filters || [],
        filters,
      ),
      attributeFilters: [],
    };
  }
  return { filters, attributeFilters: extractAttributeFilters(data?.filters) };
};

// Omission on a named edit means reuse the exact server-side filter. Sending a
// browser round-trip instead can round a 64-bit integer or echo a bound user ID.
export function samplingRequestFilterFields(data, project) {
  const saved = data.storedFilterEnvelope;
  if (
    data.samplingTaskId &&
    data.samplingPolicy &&
    saved &&
    isEqual(data.filters || [], formatTaskFilters(saved, true))
  )
    return {};

  const { filters, attributeFilters } = getNewTaskFilters(data, project);
  const wire = {
    ...filters,
    ...(attributeFilters.length ? { filters: attributeFilters } : {}),
  };
  if (data.samplingTaskId && data.samplingPolicy) {
    const unsafeInteger = (value) =>
      typeof value === "number"
        ? Number.isInteger(value) && !Number.isSafeInteger(value)
        : value !== null &&
          typeof value === "object" &&
          Object.values(value).some(unsafeInteger);
    if (unsafeInteger(wire)) {
      throw new RangeError(
        "This filter contains an integer too large for the editor. Leave the filters unchanged or edit them through the API.",
      );
    }
    // Explicit edits are rebound to the requesting user on the server; never
    // transmit a principal copied from a saved annotation restriction.
    for (const key of ["filters", "span_attributes_filters"]) {
      if (!Array.isArray(wire[key])) continue;
      wire[key] = wire[key].map((row) => {
        if (row?.column_id !== "my_annotations" || !row.filter_config)
          return row;
        const config = { ...row.filter_config };
        delete config.user_id;
        return { ...row, filter_config: config };
      });
    }
  }
  return { filters: wire };
}

export const NewTaskValidationSchema = () =>
  z
    .object({
      name: z.string().min(1, { message: "Name is required" }),
      project: z.string().min(1, { message: "Project is required" }),
      spansLimit: z.union([
        z.string().optional(),
        getNumberValidation("Max Spans is required"),
      ]),
      samplingRate: getNumberValidation("Sampling Rate is required"),
      samplingPolicy: z
        .object({})
        .passthrough()
        .nullable()
        .optional()
        .superRefine((policy, ctx) => {
          // Blank or invalid quotas block save; they never serialize as a
          // different selection mode, 0, NaN or an implied 100%.
          Object.entries(samplingPolicyErrors(policy)).forEach(
            ([path, message]) =>
              ctx.addIssue({
                code: z.ZodIssueCode.custom,
                path: path.split("."),
                message,
              }),
          );
        })
        .transform(samplingPolicyForApi),
      evalsDetails: z
        .array(z.any())
        .min(1, { message: "At least one evaluation is required" })
        .refine(
          (evals) =>
            evals.every((e) => typeof e?.id === "string" && e.id.length > 0),
          {
            message:
              "Remove the highlighted evaluation(s) and re-add them before continuing.",
          },
        )
        .transform((evals) => evals.map((e) => e.id)),
      startDate: z.string(),
      endDate: z.string(),
      // Listed for the same reason as rowType below — zod strips unlisted keys.
      datePreset: z.string().optional(),
      runType: z.enum(["historical", "continuous"], {
        message: "Run Type is required",
      }),
      // Without listing rowType here, zod's .object() strips it before
      // the transform runs and the form-state value (set by the
      // Spans/Traces/Sessions tabs in TaskConfigPanel) is silently
      // dropped — every payload then defaults to "spans".
      rowType: z.enum(["spans", "traces", "sessions", "voiceCalls"]).optional(),
      // The weekly spend limit, run condition and result webhook, checked
      // together below. Listed because zod strips unlisted keys.
      weekly_spend_limit_usd: z.any().optional(),
      run_condition: z.any().optional(),
      run_condition_saved: z.any().optional(),
      webhook_url: z.any().optional(),
      webhook_condition: z.any().optional(),
      webhook_saved: z.any().optional(),
      webhook_replace: z.any().optional(),
      webhook_clear: z.any().optional(),
      storedFilterEnvelope: z.record(z.any()).optional(),
      filters: z
        .array(
          z.object({
            id: z.string().optional(),
            storedFilterList: z
              .enum(["filters", "span_attributes_filters"])
              .optional(),
            storedFilterIndex: z.number().int().nonnegative().optional(),
            propertyId: z.string().optional(),
            registryId: z.string().optional(),
            property_id: z.string().optional(),
            property: z.string().optional(),
            fieldCategory: z.string().optional(),
            fieldLabel: z.string().optional(),
            apiColType: z.string().optional(),
            filterConfig: z
              .object({
                filterType: z.string().optional(),
                filterOp: z.any().optional(),
                filterValue: z.any().optional(),
                colType: z.string().optional(),
                attributeValueTypes: z
                  .array(z.enum(["string", "number", "boolean"]).nullable())
                  .optional(),
              })
              .optional(),
          }),
        )
        .optional(),
    })
    .refine(
      (data) => {
        if (data.runType === "historical" && !data.samplingPolicy) {
          return !!data.spansLimit;
        }
        return true;
      },
      {
        message: "Max Spans is required for historical runs",
        path: ["spansLimit"],
      },
    )
    .superRefine((data, ctx) => {
      Object.entries({
        ...executionErrors(data),
        ...webhookErrors(data),
      }).forEach(([path, message]) =>
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: path.split("."),
          message,
        }),
      );
    })
    .transform((data) => {
      const { filters, attributeFilters } =
        getNewTaskFilters(data, data?.project) ?? {};

      const finalData = {
        name: data?.name,
        project: data?.project,
        // The custom row-limit input yields a string; the API contract
        // requires spans_limit as an integer, and strict request-contract
        // validation aborts the POST on a string.
        spansLimit:
          data?.spansLimit != null && data?.spansLimit !== ""
            ? Number(data.spansLimit)
            : data?.spansLimit,
        samplingRate: data?.samplingRate,
        ...(data.samplingPolicy !== undefined
          ? { samplingPolicy: data.samplingPolicy }
          : {}),
        evals: data?.evalsDetails,
        runType: data?.runType,
        rowType: data?.rowType ?? "spans",
        filters: {
          ...filters,
          ...(attributeFilters && attributeFilters?.length > 0
            ? { filters: attributeFilters }
            : {}),
        },
        ...executionPayload(data),
        ...webhookPayload(data),
      };

      return finalData;
    });
