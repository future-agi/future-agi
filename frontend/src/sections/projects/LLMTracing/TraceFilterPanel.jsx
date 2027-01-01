/* eslint-disable react/prop-types */
/**
 * TraceFilterPanel — trace-specific filter with:
 *   - AI input (shared)
 *   - Basic tab: dashboard-style property picker + checkbox value picker
 *   - Query tab: inline token builder (shared FilterPanel's QueryInput)
 */
import { replayBlockProps } from "src/utils/replay-block";
import { normalizeFieldType } from "./normalizeFieldType";
import {
  Checkbox,
  Radio,
  Box,
  Button,
  Chip,
  CircularProgress,
  ClickAwayListener,
  Divider,
  IconButton,
  InputAdornment,
  MenuItem,
  Paper,
  Popper,
  Popover,
  Select,
  Stack,
  Tab,
  Tabs,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { useParams } from "react-router";
import Iconify from "src/components/iconify";
import BoundedCursorPaginationControl from "src/components/BoundedCursorPaginationControl";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import axios, { endpoints } from "src/utils/axios";
import { SpanTypes } from "src/utils/constant";
import {
  buildPropertyRegistryId,
  isPropertyCatalogNotReadyError,
  PROPERTY_CATALOG_REQUEST_TIMEOUT_MS,
  useDashboardFilterValues,
  useLegacyDashboardMetricsPaginated,
  usePropertyCatalog,
} from "src/hooks/useDashboards";
import { useDebounce } from "src/hooks/use-debounce";
import { useAIFilter } from "src/hooks/use-ai-filter";
import { FILTER_INPUT_TYPES } from "src/utils/constants";
import { QueryInput } from "src/components/filter-panel";
import {
  FILTER_STRING_MAX_UTF8_BYTES,
  isNativeColumnType,
  getUtf8ByteLength,
  TYPED_ATTRIBUTE_STRING_FILTER_MAX_UTF8_BYTES,
} from "src/api/contracts/filter-contract";
import {
  getPickerOptionCount,
  isPickerOptionCountApprox,
  getPickerOptionExactMatches,
  getPickerOptionLabel,
  getPickerOptionSearchText,
  getPickerOptionSecondaryLabel,
  getPickerOptionType,
  getPickerOptionValue,
  getPickerValueIdentity,
  normalizePickerValues,
  readsRemoteFilterValues,
  usesFreeTextValue,
} from "./filterValuePickerUtils";
import { ID_ONLY_FIELDS } from "./idFields";
import {
  getAttributeLookupMessage,
  getFilterValueReadMessage,
  getQueryReadMessage,
} from "src/utils/queryReadState";
import { useExactTraceAttributeProperties } from "./useExactTraceAttributeProperties";
import {
  OBSERVE_SKILL_COPY,
  SKILL_COLUMNS,
  SKILL_COL_TYPE,
  isSkillFileValue,
  isUuid,
  skillPickerBounds,
} from "./skillFilters";
import { useSkillTracesEnabled } from "src/sections/skills/runtime/skillTracesFlag";
import { useRuntimeFilterValues } from "src/api/skills/runtime";
import {
  EVIDENCE,
  LOAD_FAILED,
  LOADED,
} from "src/sections/skills/runtime/runtimeCopy";
import {
  normalizeVoiceCallStatus,
  VOICE_CALL_FILTER_FIELDS,
} from "./voiceCallFilterFields";
import {
  FILTER_AUTO_APPLY_DEBOUNCE_MS,
  FILTER_VALUE_PAGE_SIZE,
  FILTER_VALUE_SEARCH_DEBOUNCE_MS,
  PROPERTY_CATALOG_LEGACY_CACHE_TIME_MS,
  PROPERTY_CATALOG_LEGACY_PAGE_SIZE,
  PROPERTY_CATALOG_LEGACY_STALE_TIME_MS,
  PROPERTY_CATALOG_PAGE_SIZE,
  PROPERTY_PICKER_PREFETCH_MARGIN_PX,
  PROPERTY_PICKER_RENDER_BATCH_SIZE,
  PROPERTY_CATALOG_SEARCH_DEBOUNCE_MS,
  PROPERTY_CATALOG_SEARCH_PAGE_SIZE,
} from "src/config/runtime_limits";

function useSingleFlightPageRequest({ identity, enabled, request }) {
  const activeRequestRef = useRef(null);

  return useCallback(() => {
    const activeRequest = activeRequestRef.current;
    if (activeRequest?.identity === identity) return activeRequest.promise;
    if (!enabled) return undefined;

    const response = request();
    // React Query returns a promise. Keep synchronous test/legacy callbacks
    // compatible without leaving a phantom request latched until a microtask.
    if (!response || typeof response.then !== "function") return response;
    const promise = Promise.resolve(response);
    const nextRequest = { identity, promise };
    activeRequestRef.current = nextRequest;
    const clearRequest = () => {
      if (activeRequestRef.current === nextRequest) {
        activeRequestRef.current = null;
      }
    };
    promise.then(clearRequest, clearRequest);
    return promise;
  }, [enabled, identity, request]);
}

const filterValueAdapterMetricName = (source, propertyId, metricType) => {
  if (
    metricType !== "system_metric" ||
    !["traces", "spans", "sessions", "users"].includes(source)
  ) {
    return propertyId;
  }
  // Registry identities use these canonical dimension names. Keep the native
  // filter column spelling in the row, and never rename same-name attributes.
  if (source === "traces" && propertyId === "name") return "trace_name";
  return (
    { project_id: "project", session_id: "session", user_id: "user" }[
      propertyId
    ] || propertyId
  );
};

// eslint-disable-next-line react-refresh/only-export-components
export const filterValueTransportSource = (source, metricType, registryId) => {
  if (
    (source === "sessions" || source === "users") &&
    typeof registryId === "string" &&
    registryId.startsWith("system_attribute:traces:")
  ) {
    return "traces";
  }
  if (
    (source === "sessions" || source === "users") &&
    metricType === "custom_attribute"
  ) {
    return "traces";
  }
  return source;
};

const defaultPropertyNamespace = (tab, source) => {
  if (tab === "voiceCalls") return "voice_calls";
  if (source === "dataset") return "dataset_column";
  return source;
};

const categoryForFilterField = (field) => {
  if (field?.category) return field.category;
  if (field?.apiColType === "EVAL_METRIC") return "eval";
  if (field?.apiColType === "ANNOTATION") return "annotation";
  if (field?.apiColType === "SPAN_ATTRIBUTE") return "attribute";
  if (field?.apiColType === "CUSTOM_COLUMN") return "dataset";
  return "system";
};

const apiColTypeForFilterField = (field, category) => {
  if (field?.apiColType) return field.apiColType;
  if (["eval", "eval_metric", "evalMetric"].includes(category)) {
    return "EVAL_METRIC";
  }
  if (
    ["annotation", "annotation_metric", "annotationMetric"].includes(category)
  ) {
    return "ANNOTATION";
  }
  if (["attribute", "custom_attribute", "customAttribute"].includes(category)) {
    return "SPAN_ATTRIBUTE";
  }
  if (["dataset", "custom_column", "customColumn"].includes(category)) {
    return "CUSTOM_COLUMN";
  }
  return "SYSTEM_METRIC";
};

// ---------------------------------------------------------------------------
// Trace filter fields (for Query tab via shared FilterPanel)
// ---------------------------------------------------------------------------
const BASE_TRACE_FILTER_FIELDS = [
  { value: "name", label: "Trace Name", type: "string" },
  {
    value: "status",
    label: "Status",
    type: "enum",
    choices: ["OK", "ERROR", "UNSET"],
  },
  { value: "model", label: "Model", type: "string" },
  {
    value: "node_type",
    label: "Node Type",
    type: "enum",
    choices: SpanTypes.map((s) => s.value),
  },
  { value: "service_name", label: "Service Name", type: "string" },
  { value: "provider", label: "Provider", type: "string" },
  { value: "environment", label: "Environment", type: "string" },
  { value: "release", label: "Release", type: "string" },
  {
    value: "tag",
    label: "Tag",
    type: "string",
    // A trace holds a list of tags and the server matches whole tags in it, so
    // it has no "starts with" or "ends with" for them.
    operators: [
      "in",
      "not_in",
      "contains",
      "not_contains",
      "is_null",
      "is_not_null",
    ],
  },
];

// Users discover custom attributes through the trace catalog, but these row
// fields belong to the Users registry. Keep their identity and input type
// authoritative even when that shared catalog publishes a trace-system alias.
// DateTime64(6) timestamps (activated_at / last_active) are never matched by
// exact-microsecond "on"/"not on", so narrow them to range and null operators
// (matching TIMESTAMP_FILTER_FIELD on Traces/Spans).
export const USER_DATETIME_OPERATORS = [
  "greater_than",
  "less_than",
  "greater_than_or_equal",
  "less_than_or_equal",
  "between",
  "not_between",
  "is_null",
  "is_not_null",
];

export const USER_FILTER_FIELDS = [
  {
    value: "user_id",
    label: "User ID",
    type: "string",
    dynamicAliases: ["user"],
  },
  { value: "user_id_type", label: "User ID Type", type: "string" },
  { value: "user_id_hash", label: "User ID Hash", type: "string" },
  {
    value: "activated_at",
    label: "First Active",
    type: "datetime",
    operators: USER_DATETIME_OPERATORS,
  },
  {
    value: "last_active",
    label: "Last Active",
    type: "datetime",
    operators: USER_DATETIME_OPERATORS,
  },
  { value: "num_active_days", label: "Active Days", type: "number" },
  { value: "total_cost", label: "Total Cost ($)", type: "number" },
  { value: "total_tokens", label: "Total Tokens", type: "number" },
  { value: "input_tokens", label: "Input Tokens", type: "number" },
  { value: "output_tokens", label: "Output Tokens", type: "number" },
  { value: "num_traces", label: "No. of Traces", type: "number" },
  { value: "num_sessions", label: "No. of Sessions", type: "number" },
  {
    value: "avg_session_duration",
    label: "Avg Session Duration (s)",
    type: "number",
  },
  {
    value: "avg_trace_latency",
    label: "Avg Latency / Trace (ms)",
    type: "number",
  },
  { value: "num_llm_calls", label: "No. of LLM Calls", type: "number" },
  {
    value: "num_guardrails_triggered",
    label: "Guardrails Triggered",
    type: "number",
  },
  {
    value: "num_traces_with_errors",
    label: "Traces with Errors",
    type: "number",
  },
];

const TRACE_ID_FIELD = {
  value: "trace_id",
  label: "Trace ID",
  type: "string",
};

const SPAN_ID_FIELD = {
  value: "span_id",
  label: "Span ID",
  type: "string",
};

// Prepend id filters based on which LLM Tracing tab the filter panel
// renders in:
//   `tab` === "trace"  → Trace ID
//   `tab` === "spans"  → Trace ID + Span ID
//   otherwise          → no id fields (preserves behavior for non-LLMTracing
//                        consumers such as sessions).
// Exported for direct unit testing.
export const getTraceFilterFields = (tab) => {
  if (tab === "voiceCalls") return VOICE_CALL_FILTER_FIELDS;
  if (tab === "users") return USER_FILTER_FIELDS;
  if (tab === "trace") return [TRACE_ID_FIELD, ...BASE_TRACE_FILTER_FIELDS];
  if (tab === "spans")
    return [TRACE_ID_FIELD, SPAN_ID_FIELD, ...BASE_TRACE_FILTER_FIELDS];
  return BASE_TRACE_FILTER_FIELDS;
};

// Skill-trace fields (SKILL-TRACES §6.3, §7.1, UX-12), shown under "Skills"
// on the trace and span tabs while the skillTraces flag is on. Each is a
// `SKILL` filter item; items from this panel form correlation group 0 (one
// load that matches all of them). Skill and Version pick ids from the
// runtime filter-values read; the rest take typed or fixed values. Operators
// are narrowed to what the server accepts for each column.
const skillChoices = (entries) =>
  entries.map(([value, label]) => ({ value, label }));
export const getSkillFilterFields = (tab) => {
  if (tab !== "trace" && tab !== "spans") return [];
  const fields = OBSERVE_SKILL_COPY.fields;
  const skillField = (value, extra) => ({
    value,
    label: fields[value],
    type: "string",
    category: "skills",
    apiColType: SKILL_COL_TYPE,
    ...(SKILL_COLUMNS[value]?.ops?.includes("in") ? {} : { singleValue: true }),
    ...extra,
  });
  return [
    skillField("skill.id", {
      operators: ["in", "not_in"],
      runtimeValues: "skill.name",
      allowCustomValue: false,
    }),
    skillField("skill.version_id", {
      operators: ["in", "not_in"],
      runtimeValues: "skill.version_id",
      allowCustomValue: false,
    }),
    skillField("skill.requested_label", {
      operators: ["in"],
      runtimeValues: "skill.requested_label",
    }),
    skillField("skill.agent", { operators: ["in"], runtimeValues: "skill.agent" }),
    skillField("skill.service", {
      operators: ["in"],
      runtimeValues: "skill.service",
    }),
    skillField("skill.evidence", {
      operators: ["in"],
      choices: skillChoices(Object.entries(EVIDENCE)),
    }),
    skillField("skill.load_result", {
      operators: ["in"],
      choices: skillChoices([
        ["loaded", LOADED],
        ["failed", LOAD_FAILED],
      ]),
    }),
    skillField("skill.digest", { operators: ["in"] }),
    // The files one skill's published versions hold, as the server lists
    // them; the picker asks for a Skill row first.
    skillField("skill.file", {
      operators: ["in"],
      runtimeValues: "skill.file",
      allowCustomValue: false,
    }),
    ...(tab === "spans"
      ? [
          skillField("skill.in_scope", {
            operators: ["in"],
            runtimeValues: "skill.version_id",
            allowCustomValue: false,
          }),
        ]
      : []),
  ];
};

/** Picker options from the runtime filter-values read (§6.6 endpoint 5). */
export const skillValueOptions = (data, field) => {
  const list = Array.isArray(data) ? data : data?.values ?? data?.results ?? [];
  return list
    .map((entry) => {
      if (!entry || typeof entry !== "object") return null;
      if (field === "skill.name") {
        const value = entry.skillId ?? entry.id ?? null;
        if (!value) return null;
        return {
          value,
          label: OBSERVE_SKILL_COPY.skillOption(
            entry.name ?? entry.label ?? entry.value,
            entry.productionVersion ?? null,
          ),
        };
      }
      if (field === "skill.version_id") {
        const value = entry.versionId ?? entry.value ?? null;
        if (!value) return null;
        const label = Number.isInteger(entry.version)
          ? OBSERVE_SKILL_COPY.versionOption(entry.version, entry.labelsNow || [])
          : entry.label ?? value;
        return {
          value,
          label: entry.skillName ? `${entry.skillName} ${label}` : label,
        };
      }
      if (field === "skill.file") {
        // The value is "<version id>:<ordinal>"; the published path is only
        // ever its label.
        if (!isSkillFileValue(entry.value)) return null;
        const path = entry.label ?? entry.value;
        return {
          value: entry.value,
          label: OBSERVE_SKILL_COPY.fileOption(
            entry.skillName,
            entry.version,
            path,
          ),
        };
      }
      const value = entry.value ?? null;
      if (value === null || value === undefined) return null;
      return { value, label: entry.label ?? String(value) };
    })
    .filter(Boolean);
};

// ISO `{from, to}` bounds, as observeRange returns them.
const isoInstant = PropTypes.string.isRequired;
const isoRangeShape = PropTypes.shape({ from: isoInstant, to: isoInstant });

/**
 * Renders nothing; reads endpoint 5 for one Skills field while its picker is
 * open, and reports picker options to `onChange`. Mounted only for `SKILL`
 * fields, so no other picker depends on the Skills API.
 *
 * `range` is the `{from, to}` of the list being filtered. With it, values
 * come from that range, cut to what the read accepts (skillPickerBounds), so
 * a past range lists what was loaded then; the cut is worked out once, when
 * the picker opens. Without it (panels outside Observe) the read keeps its
 * default window. File read lists one skill's files, so it reads nothing
 * until `skillId` is set.
 */
function SkillValueOptionsProbe({
  projectId,
  field,
  search,
  skillId,
  range,
  onChange,
}) {
  const filesOfOneSkill = field === "skill.file";
  const rangeStart = range?.from;
  const rangeEnd = range?.to;
  // undefined: no range was given. null: none of the range has happened yet.
  const bounds = useMemo(() => {
    if (!rangeStart || !rangeEnd) return undefined;
    return skillPickerBounds({ from: rangeStart, to: rangeEnd });
  }, [rangeStart, rangeEnd]);
  const rangeNotStarted = bounds === null;
  const query = useRuntimeFilterValues({
    projectId,
    field,
    q: search || undefined,
    ...(bounds ? { from: bounds.from, to: bounds.to } : {}),
    ...(filesOfOneSkill ? { skillId: skillId || undefined } : {}),
    enabled: !rangeNotStarted && (!filesOfOneSkill || Boolean(skillId)),
  });
  const failed = query.isError;
  const pending = query.isPending && query.fetchStatus !== "idle";
  const rangeClipped = Boolean(bounds?.clipped);
  const options = useMemo(
    () => (query.data ? skillValueOptions(query.data, field) : []),
    [query.data, field],
  );
  // Retry in the picker re-reads this query. The callback handed up never
  // changes, so the report below is not sent again on every render.
  const latestRefetch = useRef(query.refetch);
  useEffect(() => {
    latestRefetch.current = query.refetch;
  }, [query.refetch]);
  const retry = useCallback(() => latestRefetch.current?.(), []);
  useEffect(() => {
    onChange({
      options,
      loading: pending,
      error: failed,
      rangeClipped,
      rangeNotStarted,
      retry,
    });
  }, [
    options,
    pending,
    failed,
    rangeClipped,
    rangeNotStarted,
    retry,
    onChange,
  ]);
  useEffect(() => () => onChange(null), [onChange]);
  return null;
}

SkillValueOptionsProbe.propTypes = {
  projectId: PropTypes.string,
  field: PropTypes.string.isRequired,
  search: PropTypes.string,
  skillId: PropTypes.string,
  range: isoRangeShape,
  onChange: PropTypes.func.isRequired,
};

/**
 * The skill the panel's Skill rows select, when they select exactly one, or
 * null. File read lists the published files of that one skill.
 */
export const selectedSkillId = (rows = []) => {
  const chosen = new Set();
  for (const row of rows || []) {
    const includes = row?.operator === "in" || row?.operator === "equals";
    if (row?.field === "skill.id" && includes) {
      const values = Array.isArray(row.value) ? row.value : [row.value];
      values.filter(isUuid).forEach((id) => chosen.add(id));
    }
  }
  return chosen.size === 1 ? [...chosen][0] : null;
};

// Map a static trace field to a picker property. In spans view the root
// "Trace Name" field is reused as "Span Name" — remap its id so the picker
// fires a distinct span_name request instead of duplicating the name request.
export const toStaticFilterProperty = (
  field,
  isSpansView = false,
  propertyNamespace = "traces",
  source = "traces",
) => {
  const isSpanName = isSpansView && field.value === "name";
  const id = isSpanName ? "span_name" : field.value;
  const category = categoryForFilterField(field);
  const property = {
    id,
    name: isSpanName ? "Span Name" : field.label,
    category,
    // Unified-catalog search cannot index definitions that exist only in the
    // frontend registry. Keep those exact definitions eligible for the
    // narrowly-scoped search fallback below.
    catalogSearchFallback: true,
    // Pinned so the eval-task wire encoding doesn't have to guess
    // from `category` alone — without this every static field would
    // round-trip through the chain with apiColType=undefined and
    // get coerced to SPAN_ATTRIBUTE downstream.
    apiColType: apiColTypeForFilterField(field, category),
    type: field.type === "enum" ? "string" : field.type,
    ...(field.choices ? { choices: field.choices } : {}),
    ...(field.responseKey ? { responseKey: field.responseKey } : {}),
    ...(field.searchAliases ? { searchAliases: field.searchAliases } : {}),
    ...(field.dynamicAliases ? { dynamicAliases: field.dynamicAliases } : {}),
    ...(field.legacyWireValues
      ? { legacyWireValues: field.legacyWireValues }
      : {}),
    ...(field.allowCustomValue !== undefined
      ? { allowCustomValue: field.allowCustomValue }
      : {}),
    ...(field.operators ? { operators: field.operators } : {}),
    ...(field.runtimeValues ? { runtimeValues: field.runtimeValues } : {}),
    ...(field.singleValue ? { singleValue: true } : {}),
  };
  // Skill fields are not in the dashboard property registry.
  if (property.apiColType === SKILL_COL_TYPE) return property;
  return attachPropertyRegistryIdentity(property, source, propertyNamespace, {
    suppliedRegistryId: field.registryId || field.property_id,
  });
};

// Static fields are authoritative for their own ids. Voice fields also own a
// small set of legacy/system aliases published by the dashboard catalog. Only
// suppress those aliases in the System category: a raw span attribute with the
// same spelling remains a distinct, selectable field under Attributes.
export function mergeTraceFilterProperties({
  tab,
  isSpansView = false,
  source = "traces",
  propertyNamespace,
  dynamicProperties = [],
  filterFields = [],
  skillTraces = false,
  excludeFieldIds = [],
}) {
  const effectivePropertyNamespace =
    propertyNamespace || defaultPropertyNamespace(tab, source);
  const staticFields = getTraceFilterFields(
    effectivePropertyNamespace === "users" ? "users" : tab,
  );
  const skillFieldDefs =
    skillTraces && source === "traces" && effectivePropertyNamespace !== "users"
      ? getSkillFilterFields(tab)
      : [];
  const staticProps = [...staticFields, ...skillFieldDefs].map((field) =>
    toStaticFilterProperty(
      field,
      isSpansView,
      effectivePropertyNamespace,
      source,
    ),
  );
  const canonicalIds = new Set(staticProps.map((property) => property.id));
  const coveredSystemAliases = new Set(
    staticProps.flatMap((property) => [
      property.responseKey,
      ...(property.legacyWireValues || []),
      ...(property.dynamicAliases || []),
    ]),
  );
  const dynamicExtras = dynamicProperties
    .filter((property) => {
      const isSystemProperty =
        property.category === "system" ||
        property.apiColType === "SYSTEM_METRIC";
      return !(
        isSystemProperty &&
        (canonicalIds.has(property.id) || coveredSystemAliases.has(property.id))
      );
    })
    .map((property) =>
      attachPropertyRegistryIdentity(
        property,
        source,
        effectivePropertyNamespace,
      ),
    );
  const dynamicSystemIds = dynamicExtras
    .filter(
      (property) =>
        property.category === "system" ||
        property.apiColType === "SYSTEM_METRIC",
    )
    .map((property) => property.id);
  const allIds = new Set([
    ...canonicalIds,
    ...coveredSystemAliases,
    ...dynamicSystemIds,
  ]);
  const fieldExtras = filterFields
    .filter((field) => !allIds.has(field.id || field.value))
    .map((field) => {
      const id = field.id || field.value;
      const category = categoryForFilterField(field);
      const property = {
        id,
        name: field.name || field.label,
        category,
        catalogSearchFallback: true,
        rawCategory: field.rawCategory,
        apiColType: apiColTypeForFilterField(field, category),
        type: field.type || "string",
        ...(field.choices ? { choices: field.choices } : {}),
        ...(field.allowCustomValue !== undefined
          ? { allowCustomValue: field.allowCustomValue }
          : {}),
        ...(field.operators ? { operators: field.operators } : {}),
      };
      return attachPropertyRegistryIdentity(
        property,
        source,
        effectivePropertyNamespace,
        { suppliedRegistryId: field.registryId || field.property_id },
      );
    });
  // A caller can leave out some of the panel's own static or Skills fields
  // by id. Only those fields are dropped here; catalog properties are left
  // as they are.
  if (excludeFieldIds?.length) {
    const excluded = new Set(excludeFieldIds);
    return [
      ...staticProps.filter((property) => !excluded.has(property.id)),
      ...dynamicExtras,
      ...fieldExtras,
    ];
  }
  return [...staticProps, ...dynamicExtras, ...fieldExtras];
}

// The catalog's short names for fields a panel lists by their full name.
const SYSTEM_NAME_TWINS = {
  session: "sessionid",
  user: "userid",
  tokens: "totaltokens",
  cost: "totalcost",
};
const plainName = (name) => {
  const text = String(name ?? "").toLowerCase();
  return text.replace(/[^a-z0-9]/g, "");
};
const systemNameKey = (name) =>
  SYSTEM_NAME_TWINS[plainName(name)] ?? plainName(name);
const isSystemField = (property) => property.category === "system";

// Search text as the design's picker reads it: case aside, with _ - . as
// spaces ("trace_id" finds Trace ID, "request model" gen_ai.request.model).
const searchWords = (text) =>
  String(text ?? "")
    .toLowerCase()
    .replace(/[\s_.-]+/g, " ")
    .trim();

/** Whether a property's name or key holds the searched words. */
// eslint-disable-next-line react-refresh/only-export-components
export function propertySearchMatches(property, search) {
  const term = searchWords(search);
  if (!term) return true;
  return [property?.name, property?.id].some((text) =>
    searchWords(text).includes(term),
  );
}

/**
 * The Insights hub's properties: each system field once, and the trace id
 * first, named "Trace ID". The catalog names some fields the panel already
 * has ("Trace Name" twice; "Session", "User", "Tokens" and "Cost" beside
 * Session ID, User ID, Total Tokens and Total Cost): the full name is kept
 * over its short twin, and the panel's own field (`catalogSearchFallback`)
 * over the catalog's. Observe's panels list them as before.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function designedPickerProperties(properties) {
  // The one property listed under each system name: the panel's own before
  // the catalog's, then the full name before its short twin, then the first.
  const rank = (p) =>
    (p.catalogSearchFallback ? 0 : 2) +
    (plainName(p.name) in SYSTEM_NAME_TWINS ? 1 : 0);
  const best = new Map();
  for (const property of properties) {
    const key = isSystemField(property) && systemNameKey(property.name);
    if (!key) continue;
    const held = best.get(key);
    if (!held || rank(property) < rank(held)) best.set(key, property);
  }
  const once = properties.filter((property) => {
    const key = isSystemField(property) && systemNameKey(property.name);
    return !key || best.get(key) === property;
  });
  // The designed order is System, Evals, Annotations, Attributes: the
  // Skills fields (the rail's last entry) follow them, not System.
  const kept = [
    ...once.filter((property) => property.category !== "skills"),
    ...once.filter((property) => property.category === "skills"),
  ];
  const traceId = kept.findIndex(
    (p) => isSystemField(p) && systemNameKey(p.name) === "traceid",
  );
  if (traceId < 0) return kept;
  return [
    { ...kept[traceId], name: "Trace ID" },
    ...kept.slice(0, traceId),
    ...kept.slice(traceId + 1),
  ];
}

const propertyMetricType = (property, source) => {
  const apiColType = property?.apiColType;
  const category = property?.category || property?.rawCategory;
  if (
    apiColType === "EVAL_METRIC" ||
    ["eval", "eval_metric", "evalMetric"].includes(category)
  ) {
    return "eval_metric";
  }
  if (
    apiColType === "ANNOTATION" ||
    ["annotation", "annotation_metric", "annotationMetric"].includes(category)
  ) {
    return "annotation_metric";
  }
  if (
    apiColType === "CUSTOM_COLUMN" ||
    ["custom_column", "customColumn"].includes(category) ||
    source === "dataset_column"
  ) {
    return "custom_column";
  }
  if (
    apiColType === "SPAN_ATTRIBUTE" ||
    ["attribute", "custom_attribute", "customAttribute"].includes(category)
  ) {
    return "custom_attribute";
  }
  return "system_metric";
};

function attachPropertyRegistryIdentity(
  property,
  source,
  propertyNamespace = source,
  { suppliedRegistryId } = {},
) {
  if (!property) return property;
  const registryId =
    suppliedRegistryId || property.registryId || property.property_id;
  if (registryId) {
    return property.registryId === registryId
      ? property
      : { ...property, registryId };
  }
  const metricType = propertyMetricType(property, source);
  const metricName = filterValueAdapterMetricName(
    source,
    property.id || property.value || "",
    metricType,
  );
  return {
    ...property,
    registryId: buildPropertyRegistryId({
      metricName,
      metricType,
      source: propertyNamespace,
    }),
  };
}

// ---------------------------------------------------------------------------
// Category config for dashboard-style property picker
// ---------------------------------------------------------------------------
const CATEGORIES = [
  { key: "all", label: "All", icon: "solar:widget-4-linear" },
  { key: "system", label: "System", icon: "solar:tuning-2-linear" },
  { key: "eval", label: "Evals", icon: "solar:check-circle-linear" },
  {
    key: "annotation",
    label: "Annotations",
    icon: "solar:chat-round-line-linear",
  },
  { key: "attribute", label: "Attributes", icon: "solar:code-linear" },
];
// How many catalog pages the designed All reads on its own to list the
// evals, annotations and attributes its rail counts; later ones wait for a
// scroll, as elsewhere.
const ALL_FILL_MAX_PAGES = 10;
// Added while the skillTraces flag is on (SKILL-TRACES §7.1).
const SKILLS_CATEGORY = {
  key: "skills",
  label: OBSERVE_SKILL_COPY.group,
  icon: "solar:book-bookmark-linear",
};

function mapCategory(raw) {
  if (!raw) return "system";
  if (raw.includes("eval")) return "eval";
  if (raw.includes("annotation")) return "annotation";
  if (raw.includes("custom") || raw.includes("attribute")) return "attribute";
  return "system";
}

// `value` is the canonical backend op name; `label` is the dropdown text.
// For strings/text: "equals"/"not equals" send `in`/`not_in` (`IN (x)` ≡ `= x`).
const STRING_OPS = [
  { value: "in", label: "equals" },
  { value: "not_in", label: "not equals" },
  { value: "contains", label: "contains" },
  { value: "not_contains", label: "not contains" },
  { value: "starts_with", label: "starts with" },
  { value: "ends_with", label: "ends with" },
  { value: "is_null", label: "is null" },
  { value: "is_not_null", label: "is not null" },
];

const NUMBER_OPS = [
  { value: "equals", label: "equals" },
  { value: "not_equals", label: "not equals" },
  { value: "greater_than", label: "greater than" },
  { value: "greater_than_or_equal", label: "greater than or equals" },
  { value: "less_than", label: "less than" },
  { value: "less_than_or_equal", label: "less than or equals" },
  { value: "between", label: "between", range: true },
  { value: "not_between", label: "not between", range: true },
  { value: "is_null", label: "is null" },
  { value: "is_not_null", label: "is not null" },
];

const DATE_OPS = [
  { value: "less_than", label: "before" },
  { value: "greater_than", label: "after" },
  { value: "equals", label: "on" },
  { value: "not_equals", label: "not on" },
  { value: "greater_than_or_equal", label: "on or after" },
  { value: "less_than_or_equal", label: "on or before" },
  { value: "between", label: "between", range: true },
  { value: "not_between", label: "not between", range: true },
  { value: "is_null", label: "is null" },
  { value: "is_not_null", label: "is not null" },
];

const BOOLEAN_OPS = [
  { value: "equals", label: "equals" },
  { value: "not_equals", label: "not equals" },
  { value: "is_null", label: "is null" },
  { value: "is_not_null", label: "is not null" },
];

// thumbs_up_down annotations: 2 fixed display choices ("Thumbs Up"/"Thumbs Down").
// Distinct from CATEGORICAL_OPS — we don't expose contains/not_contains for a
// 2-value enum.
const THUMBS_OPS = [
  { value: "equals", label: "is" },
  { value: "not_equals", label: "is not" },
  { value: "is_null", label: "is null" },
  { value: "is_not_null", label: "is not null" },
];

const ANNOTATOR_OPS = [
  { value: "equals", label: "is" },
  { value: "not_equals", label: "is not" },
  { value: "is_null", label: "is null" },
  { value: "is_not_null", label: "is not null" },
];

// Direct UUID identifiers support exact multi-select through the canonical
// list operators. Avoid substring/null operators for these fields.
const ID_ONLY_OPS = [
  { value: "in", label: "equals" },
  { value: "not_in", label: "not equals" },
];

const ARRAY_OPS = [
  { value: "contains", label: "contains" },
  { value: "not_contains", label: "not contains" },
  { value: "is_null", label: "is empty" },
  { value: "is_not_null", label: "is not empty" },
];

const MAP_OPS = [
  { value: "equals", label: "equals" },
  { value: "not_equals", label: "not equals" },
  { value: "contains", label: "contains entries" },
  { value: "not_contains", label: "does not contain entries" },
  { value: "is_null", label: "is empty" },
  { value: "is_not_null", label: "is not empty" },
];

const CATEGORICAL_OPS = [
  { value: "equals", label: "is" },
  { value: "not_equals", label: "is not" },
  { value: "contains", label: "contains" },
  { value: "not_contains", label: "not contains" },
  { value: "is_null", label: "is null" },
  { value: "is_not_null", label: "is not null" },
];

const TEXT_OPS = [
  { value: "in", label: "equals" },
  { value: "not_in", label: "not equals" },
  { value: "contains", label: "contains" },
  { value: "not_contains", label: "not contains" },
  { value: "starts_with", label: "starts with" },
  { value: "ends_with", label: "ends with" },
  { value: "is_null", label: "is null" },
  { value: "is_not_null", label: "is not null" },
];

// Identity maps; kept for the QueryInput integration call sites.
const QUERY_TO_BASIC_OP = {
  equals: "equals",
  not_equals: "not_equals",
  starts_with: "starts_with",
};

const BASIC_TO_QUERY_OP = {
  equals: "equals",
  not_equals: "not_equals",
  starts_with: "starts_with",
};

const isPlainObject = (value) =>
  value !== null &&
  typeof value === "object" &&
  !Array.isArray(value) &&
  (Object.getPrototypeOf(value) === Object.prototype ||
    Object.getPrototypeOf(value) === null);

// Map predicates deliberately accept only the same finite shape as the API:
// one non-empty, flat JSON object whose values are non-null scalar values.
// Returning null instead of throwing lets the editor hold partial JSON without
// firing a broken auto-apply request while the user is still typing.
export const parseMapFilterValue = (rawValue) => {
  let value = rawValue;
  if (typeof rawValue === "string") {
    const trimmed = rawValue.trim();
    if (!trimmed) return null;
    try {
      value = JSON.parse(trimmed);
    } catch {
      return null;
    }
  }
  if (!isPlainObject(value) || Object.keys(value).length === 0) return null;
  const entries = Object.entries(value);
  if (
    entries.some(
      ([key, member]) =>
        !key ||
        member === null ||
        member === undefined ||
        (typeof member === "object" && member !== null) ||
        (typeof member === "number" && !Number.isFinite(member)) ||
        !["string", "number", "boolean"].includes(typeof member),
    )
  ) {
    return null;
  }
  return Object.fromEntries(
    entries.sort(([left], [right]) => left.localeCompare(right)),
  );
};

export const isValidNumericInput = (v) => {
  if (v === "" || v === undefined || v === null) return true;
  return /^-?\d*\.?\d*$/.test(String(v).trim());
};

// Empty values pass — computeValidFilters already drops empty rows before apply,
// so this only guards against partial inputs like "-" or "1.5.6" leaking through.
export const isCompleteNumericValue = (v) => {
  if (v === undefined || v === null) return true;
  const str = String(v).trim();
  if (str === "") return true;
  if (!/^-?(\d+\.?\d*|\.\d+)$/.test(str)) return false;
  return Number.isFinite(parseFloat(str));
};

const NUMERIC_HELPER_TEXT_PROPS = {
  sx: {
    fontSize: 11,
    mx: 0.5,
    mt: 0,
    position: "absolute",
    top: "100%",
    left: 0,
    lineHeight: 1.2,
    whiteSpace: "nowrap",
  },
};

// A map's error is a sentence: it wraps under the box, inside the row,
// instead of running past the panel's edge on one line.
const MAP_HELPER_TEXT_PROPS = {
  sx: {
    typography: "s1",
    mx: 0.5,
    mt: 0.25,
    lineHeight: 1.2,
    whiteSpace: "normal",
    overflowWrap: "anywhere",
  },
};

const NUMERIC_TEXTFIELD_SX = {
  flex: "1 1 80px",
  minWidth: 0,
  position: "relative",
};

const getOperators = (fieldType) => {
  if (fieldType === "categorical") return CATEGORICAL_OPS;
  if (fieldType === "thumbs") return THUMBS_OPS;
  if (fieldType === "annotator") return ANNOTATOR_OPS;
  if (fieldType === "text") return TEXT_OPS;
  const t = normalizeFieldType(fieldType);
  if (t === "number") return NUMBER_OPS;
  if (t === "date") return DATE_OPS;
  if (t === "boolean") return BOOLEAN_OPS;
  if (t === "array") return ARRAY_OPS;
  if (t === "map") return MAP_OPS;
  return STRING_OPS;
};

// Wrapper that special-cases ID-only fields. Use from FilterRow + apply
// validation; keep `getOperators` as the pure type → ops mapping (Query
// tab + AI filter schema rely on the type-only behavior).
const isNativeIdField = (id, colType) =>
  ID_ONLY_FIELDS.has(id) && isNativeColumnType(colType);

export const getOperatorsForFilter = (filter, property) => {
  if (
    isNativeIdField(
      filter?.field,
      filter?.apiColType ||
        filter?.fieldCategory ||
        property?.apiColType ||
        property?.category,
    )
  )
    return ID_ONLY_OPS;
  const ops = getOperators(filter?.fieldType);
  // A property may narrow its own operators — e.g. span type, where the API
  // takes a value list and has nowhere to put an operator, so anything but
  // "is one of" would be a no-op or an inversion.
  if (!Array.isArray(property?.operators)) return ops;
  // A property whose declared operators share nothing with its type would
  // narrow the row down to an empty dropdown, so fall back to the type's own.
  const narrowed = ops.filter((op) => property.operators.includes(op.value));
  return narrowed.length ? narrowed : ops;
};

const getDefaultOperatorForFilter = (filter, ops) => {
  const defaultOp =
    DEFAULT_OP_FOR_TYPE[filter?.fieldType] ||
    DEFAULT_OP_FOR_TYPE[normalizeFieldType(filter?.fieldType)] ||
    "equals";
  return ops.some((op) => op.value === defaultOp)
    ? defaultOp
    : ops[0]?.value || "equals";
};

// The row with its operator mapped onto the field's own operators. Null when
// the operator is negated (NEGATED_OPERATORS) and the field has no negation
// for it: the row is left out, never inverted to the type's positive default.
export const normalizeFilterRowOperator = (filter, property) => {
  const ops = getOperatorsForFilter(filter, property);
  const allowed = ops.map((op) => op.value);
  if (allowed.includes(filter?.operator)) return filter;

  const operator = panelOperatorForAi(filter?.operator, allowed);
  if (operator) return { ...filter, operator };
  if (NEGATED_OPERATORS.has(filter?.operator)) return null;
  return { ...filter, operator: getDefaultOperatorForFilter(filter, ops) };
};

const DEFAULT_OP_FOR_TYPE = {
  number: "equals",
  date: "equals",
  boolean: "equals",
  array: "contains",
  map: "contains",
  string: "in",
  categorical: "equals",
  thumbs: "equals",
  text: "in",
  annotator: "equals",
};

// String equality uses the list picker so single and multi-value filters share
// the same canonical `in` / `not_in` API shape.
const HYDRATE_STRING_OP = { equals: "in", not_equals: "not_in" };

const NO_VALUE_OPS = new Set(["is_null", "is_not_null"]);

// Build the list of *valid, applyable* filter rows: a row needs a field and,
// unless its operator takes no value, a non-empty value. Returns null when
// nothing is applyable. Shared by the debounced auto-apply and the
// flush-on-close path so both compute the filter set identically.
const computeValidFilters = (rows) => {
  const valid = rows
    .map((row) => normalizeFilterRowOperator(row))
    .filter(Boolean)
    .map((row) => {
      if (
        normalizeFieldType(row.fieldType) === "map" &&
        !NO_VALUE_OPS.has(row.operator)
      ) {
        const value = parseMapFilterValue(row.value);
        return value ? { ...row, value } : null;
      }
      return row;
    })
    .filter((r) => {
      if (!r?.field) return false;
      if (NO_VALUE_OPS.has(r.operator)) return true;
      const ops = getOperatorsForFilter(r);
      const opDef = ops.find((o) => o.value === r.operator);
      if (opDef?.range)
        return Array.isArray(r.value) && r.value[0] !== "" && r.value[1] !== "";
      if (Array.isArray(r.value)) return r.value.length > 0;
      return r.value !== "" && r.value !== undefined && r.value !== null;
    });
  return valid.length ? valid : null;
};

// Canonical projection for dedup: two filter sets that produce the same API
// query serialize identically regardless of row key order or display-only
// fields (fieldName/fieldCategory can differ between the open/AI/apply init
// paths), so an identical set never fires a redundant request.
export const serializeFilterSet = (filters) =>
  JSON.stringify(
    (filters || []).map((f) => ({
      field: f.field,
      registryId: f.registryId,
      apiColType: f.apiColType,
      operator: normalizeFilterRowOperator(f)?.operator,
      value: f.value,
      valueTypes: f.valueTypes,
    })),
  );

// Hold auto-apply while a numeric row is mid-edit: a partial/invalid value
// ("-", "1.5.6"), or a range with only one bound filled. Mirrors the old
// disabled-Apply gate (TH-5195) so invalid numbers never reach the API and a
// half-filled range doesn't drop the already-applied filter and refire.
export const hasIncompleteNumericRow = (rows) =>
  rows.some((r) => {
    if (normalizeFieldType(r.fieldType) !== "number") return false;
    if (Array.isArray(r.value)) {
      const filled = r.value.filter(
        (v) => v !== "" && v !== undefined && v !== null,
      );
      if (r.value.length >= 2 && filled.length === 1) return true;
      return filled.some((v) => !isCompleteNumericValue(v));
    }
    return (
      r.value !== "" &&
      r.value !== undefined &&
      r.value !== null &&
      !isCompleteNumericValue(r.value)
    );
  });

export const hasIncompleteMapRow = (rows) =>
  rows.some((row) => {
    if (normalizeFieldType(row.fieldType) !== "map") return false;
    if (NO_VALUE_OPS.has(row.operator)) return false;
    if (row.value === "" || row.value === undefined || row.value === null)
      return false;
    return parseMapFilterValue(row.value) === null;
  });

// Scalar ops — value picker forces single-select. Multi-value goes via in/not_in.
const USER_SELECTABLE_TYPES = new Set(["text", "number", "boolean"]);

const SINGLE_VALUE_OPS = new Set([
  "equals",
  "not_equals",
  "contains",
  "not_contains",
  "starts_with",
  "ends_with",
]);

// List ops — multi-select picker.
const LIST_VALUE_OPS = new Set(["in", "not_in"]);
// A list op's words with one value and with several.
const LIST_VALUE_WORDS = {
  in: ["is", "is one of"],
  not_in: ["is not", "is not one of"],
};

// ---------------------------------------------------------------------------
// Hook: fetch properties from dashboard metrics
// ---------------------------------------------------------------------------
// System metrics to exclude — only the ones that are aggregate counts or
// meta-fields with no per-trace value worth filtering on. Numeric metrics
// like latency/tokens/cost ARE useful as rule and dashboard filters and
// should stay in the picker.
const EXCLUDED_METRICS = new Set([
  "project",
  "session_count",
  "user_count",
  "active_users",
  "avg_cost_per_user",
  "avg_traces_per_user",
  "trace_count",
  "span_count",
  "dataset",
  "eval_source",
  "row_count",
  "cell_error_rate",
  // duplicate of node_type — both map to observation_type
  "span_kind",
]);
// Keep the initial DOM bounded, then reveal already-fetched properties in
// deliberate batches. This is a render batch, not a result ceiling: every
// retained key remains reachable without forcing thousands of menu rows into
// the first paint.
const normalizePropertySearchText = (value) =>
  String(value || "")
    .toLowerCase()
    .replace(/[_\-.]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();

// Canonical field identity is deliberately stricter than fuzzy picker search.
// Attribute ids are case- and punctuation-sensitive backend keys: `trace_id`
// and `trace.id` must never become the same identity merely because both are
// convenient fuzzy matches. System fields may additionally match their exact
// display label (for example `call_id` <-> `Call ID`), while punctuation is
// still preserved so a raw attribute lookup cannot be shadowed by `Trace ID`.
const normalizeCanonicalPropertyIdentity = (value) =>
  String(value || "")
    .toLowerCase()
    .replace(/\s+/g, " ")
    .trim();

const propertyMatchesRawId = (property, rawQuery) =>
  Boolean(rawQuery) && String(property?.id || "").trim() === rawQuery;

const propertyMatchesCanonicalSystemIdentity = (property, rawQuery) => {
  if (!rawQuery || property?.category !== "system") return false;
  const query = normalizeCanonicalPropertyIdentity(rawQuery);
  return [property?.id, property?.name].some(
    (candidate) => normalizeCanonicalPropertyIdentity(candidate) === query,
  );
};

const getUnambiguousCanonicalSystemMatches = (properties, rawQuery) => {
  const systemMatches = (properties || []).filter((property) =>
    propertyMatchesCanonicalSystemIdentity(property, rawQuery),
  );
  const hasDistinctRawAttribute = (properties || []).some(
    (property) =>
      property?.category === "attribute" &&
      propertyMatchesRawId(property, rawQuery),
  );
  return systemMatches.length === 1 && !hasDistinctRawAttribute
    ? systemMatches
    : [];
};

export function filterPropertiesForPicker({
  properties,
  category = "all",
  search = "",
  hasCategorySidebar = true,
  catalogSearchMatches = [],
}) {
  const rawQuery = String(search || "").trim();
  const query = normalizePropertySearchText(search);
  let list = properties || [];
  // Category selection remains authoritative while users refine a search;
  // otherwise System rows leak into Attributes (and vice versa).
  if (hasCategorySidebar && category !== "all") {
    list = list.filter((property) => property.category === category);
  }
  if (!query) return list;
  const rawIdMatches = list.filter((property) =>
    propertyMatchesRawId(property, rawQuery),
  );
  const canonicalSystemMatches = getUnambiguousCanonicalSystemMatches(
    list,
    rawQuery,
  );
  // Native relational search also matches template names that are not in the
  // returned display label. Keep those server-matched rows, while synthetic
  // Annotator and local System aliases still have to match the visible search.
  const nativeSearchIdentities = new Set(
    catalogSearchMatches
      .filter(
        (property) =>
          ["eval", "annotation"].includes(property.category) &&
          !property.catalogSearchFallback,
      )
      .map(queryPropertyIdentity),
  );
  const fuzzyMatches = list.filter((property) => {
    const name = normalizePropertySearchText(property.name);
    const id = normalizePropertySearchText(property.id);
    // A backend alias must find its canonical local field during search too;
    // otherwise search bypasses the alias suppression used by normal browsing.
    const aliases = [
      ...(property.searchAliases || []),
      ...(property.dynamicAliases || []),
    ].some((alias) => normalizePropertySearchText(alias).includes(query));
    return (
      nativeSearchIdentities.has(queryPropertyIdentity(property)) ||
      name.includes(query) ||
      id.includes(query) ||
      aliases
    );
  });
  // Exact ids and canonical System labels stay first, but All must retain all
  // fuzzy category matches. For example, `cost` must show Cost plus every
  // matching cost_breakdown attribute instead of collapsing to one System
  // row merely because its id is exact.
  const preferredMatches = [
    ...new Set([...rawIdMatches, ...canonicalSystemMatches]),
  ];
  const exactMatches = new Set(preferredMatches);
  return [
    ...preferredMatches,
    ...fuzzyMatches.filter((property) => !exactMatches.has(property)),
  ];
}

// Attribute discovery is deliberately bounded. If the exact lookup cannot
// find a key (or is temporarily unavailable), users must still be able to
// enter a known key without broadening the backend read. The fallback is
// string-typed; a successful exact lookup always wins and preserves the
// backend-provided number/boolean/array/map type.
// eslint-disable-next-line react-refresh/only-export-components
export function buildManualAttributeProperty({
  search,
  category,
  properties,
  enabled = true,
  hasCategorySidebar = true,
}) {
  const exactName = String(search || "").trim();
  if (
    !enabled ||
    !hasCategorySidebar ||
    (category !== "all" && category !== "attribute") ||
    !exactName ||
    exactName.length > 512
  ) {
    return null;
  }
  if (
    (properties || []).some(
      (property) =>
        property.category === "attribute" && property.id === exactName,
    )
  ) {
    return null;
  }
  return {
    id: exactName,
    registryId: `custom_attribute:${exactName}`,
    name: exactName,
    category: "attribute",
    rawCategory: "custom_attribute",
    type: "string",
    apiColType: "SPAN_ATTRIBUTE",
    isManualExactAttribute: true,
  };
}

const resolveFieldCategory = (explicitCategory, prop, fallback = "system") => {
  if (explicitCategory !== undefined) return explicitCategory;
  if (prop) return prop.category;
  return fallback;
};

// A backend field id is only unique inside its column type/category. This
// lookup keeps a raw attribute such as `cost_cents` bound to its Attribute
// metadata even when a canonical System field has the same id.
const PROPERTY_CATEGORY_TO_API_COL_TYPE = {
  system: "SYSTEM_METRIC",
  attribute: "SPAN_ATTRIBUTE",
  eval: "EVAL_METRIC",
  annotation: "ANNOTATION",
};

export function findTraceFilterProperty(properties, filter) {
  const registryId = filter?.registryId || filter?.property_id;
  if (registryId) {
    const exactRegistryMatch = (properties || []).find(
      (property) =>
        (property.registryId || property.property_id) === registryId,
    );
    if (exactRegistryMatch) return exactRegistryMatch;
  }
  let matches = (properties || []).filter(
    (property) => property.id === filter?.field,
  );
  if (filter?.apiColType) {
    matches = matches.filter(
      (property) =>
        (property.apiColType ||
          PROPERTY_CATEGORY_TO_API_COL_TYPE[property.category]) ===
        filter.apiColType,
    );
  }
  if (filter?.fieldCategory) {
    matches = matches.filter(
      (property) => property.category === filter.fieldCategory,
    );
  }
  return matches[0];
}

// ---------------------------------------------------------------------------
// Ask AI from the panel's own fields (`aiGrounding="schema"`)
// ---------------------------------------------------------------------------
// A screen whose fields are not trace properties asks the endpoint's one-step
// build_filters mode with its own field list: no project and no value reads.
// The server takes at most 256 choices and 256 choice labels for a field,
// each label at most 512 characters (AIFilterSchemaFieldSerializer), and
// matches an answer to a choice by its string form, so choices go as plain
// values with their labels beside them. The same 256-choice request limit
// applies to both smart-mode and schema-grounded AI filter schemas.
const AI_SCHEMA_CHOICE_LIMIT = 256;
const AI_SCHEMA_LABEL_MAX_LENGTH = 512;

// Types a row keeps as they are; any other is normalised, as a row picked in
// the property list is (FilterRow).
const PANEL_ROW_TYPES = new Set(["categorical", "thumbs", "text", "annotator"]);
const rowTypeForProperty = (property) =>
  PANEL_ROW_TYPES.has(property.type)
    ? property.type
    : normalizeFieldType(property.type, property.attributeTypes);

const isAiSchemaScalar = (value) =>
  typeof value === "string" ||
  typeof value === "boolean" ||
  (typeof value === "number" && Number.isFinite(value));

// The operators a row of the property offers: its type's, narrowed by its own
// list and by the screen's operatorFilter.
const schemaAiOperatorsFor = (property, operatorFilter) => {
  const ops = getOperatorsForFilter(
    {
      field: property.id,
      fieldType: rowTypeForProperty(property),
      fieldCategory: property.category,
      apiColType: property.apiColType,
    },
    property,
  );
  return operatorFilter ? ops.filter(operatorFilter) : ops;
};

// The property's choices as scalar values, at most AI_SCHEMA_CHOICE_LIMIT,
// each with the label it is shown by when that reads differently. None for a
// field that also takes typed values: the server would drop any value that
// is not among them (the Tag field's choices are only the loaded tags).
const schemaAiChoices = (property) => {
  if (property.allowCustomValue === true || !Array.isArray(property.choices))
    return null;
  const choices = [];
  const labels = {};
  const seen = new Set();
  for (const choice of property.choices) {
    if (choices.length >= AI_SCHEMA_CHOICE_LIMIT) break;
    const option =
      choice !== null && typeof choice === "object" ? choice : null;
    const value = option ? option.value : choice;
    const key = String(value);
    if (isAiSchemaScalar(value) && !seen.has(key)) {
      seen.add(key);
      choices.push(value);
      const label = [option?.label, property.choiceLabels?.[key]].find(
        (text) =>
          typeof text === "string" &&
          text.trim() !== "" &&
          text !== key &&
          text.length <= AI_SCHEMA_LABEL_MAX_LENGTH,
      );
      if (label) labels[key] = label;
    }
  }
  if (!choices.length) return null;
  return {
    choices,
    ...(Object.keys(labels).length ? { choice_labels: labels } : {}),
  };
};

// The properties Ask AI may answer with, each with its schema entry. Left
// out: raw attributes (as in smart grounding), a property whose text is kept
// out of session replay (its value can quote private text), one that offers
// no operator, and a fixed list with no choices loaded, whose value the
// server could not check.
const schemaAiEntries = (properties = [], operatorFilter) =>
  properties.flatMap((property) => {
    if (
      !property?.id ||
      property.category === "attribute" ||
      property.blockReplay
    )
      return [];
    const operators = schemaAiOperatorsFor(property, operatorFilter).map(
      (op) => op.value,
    );
    if (!operators.length) return [];
    const choices = schemaAiChoices(property);
    if (property.allowCustomValue === false && !choices) return [];
    return [
      {
        property,
        field: {
          field: property.id,
          ...(property.registryId ? { property_id: property.registryId } : {}),
          label: property.name,
          category: property.category,
          type:
            normalizeFieldType(rowTypeForProperty(property)) === "number"
              ? "number"
              : "string",
          operators,
          ...(choices || {}),
        },
      },
    ];
  });

/** The `schema` Ask AI sends with `aiGrounding="schema"`. */
export const buildSchemaAiFilterSchema = (properties, operatorFilter) =>
  schemaAiEntries(properties, operatorFilter).map((entry) => entry.field);

const AI_EQUALS_OPERATORS = new Set(["is", "equals", "equal_to", "in"]);
const AI_NOT_EQUALS_OPERATORS = new Set([
  "is_not",
  "not_equals",
  "not_equal_to",
  "not_in",
]);
// Operators that exclude. A row never turns one into an including operator.
const NEGATED_OPERATORS = new Set([...AI_NOT_EQUALS_OPERATORS, "not_contains"]);

// The operator among `allowed` that means what the answer's operator means.
// The server says is / is_not (equal_to / not_equal_to for numbers); a row
// says equals / not_equals for one value and in / not_in for a list. Null
// when the property allows nothing that means it, so "not tagged X" is left
// out rather than read as "tagged X".
const panelOperatorForAi = (operator, allowed) => {
  if (allowed.includes(operator)) return operator;
  const same = AI_EQUALS_OPERATORS.has(operator)
    ? ["equals", "in"]
    : AI_NOT_EQUALS_OPERATORS.has(operator)
      ? // An array field's only negation is not_contains.
        ["not_equals", "not_in", "not_contains"]
      : [];
  return same.find((op) => allowed.includes(op)) || null;
};

const isNumberText = (value) =>
  String(value).trim() !== "" && isCompleteNumericValue(value);

// A pick-several property that also takes typed values (a shared-panel
// `enum` with `multiple` and allowCustomValue: true; see fieldSchema) keeps
// its value list even with no choices loaded, whose "+ Specify" takes each
// typed value, where a text box would take one. Tracing's own properties
// never set `multiValue`, so their string rows keep the text box.
const listsTypedValues = (property) =>
  Boolean(property?.multiValue && property.allowCustomValue === true);

// The answer's value as the property's row holds it, as `{ value, kept }`:
// nothing for a no-value operator, two bounds for a range, text for a typed
// box and for a number, date or boolean, and a list for a value picker (one
// item when the row takes one value). A row that holds one value keeps the
// answer's first; `kept` is that value when the answer had more. Null when
// the answer has no value the row can hold.
const schemaAiRowValue = (value, { property, rowType, opDef, source }) => {
  if (NO_VALUE_OPS.has(opDef.value)) return { value: "" };
  const values = (Array.isArray(value) ? value : [value]).filter(
    isAiSchemaScalar,
  );
  const type = normalizeFieldType(rowType);
  if (type === "number" && !values.every(isNumberText)) return null;
  if (opDef.range)
    return values.length === 2 ? { value: values.map(String) } : null;
  if (!values.length) return null;
  // A fixed list takes only its own values for an exact match.
  if (
    property.allowCustomValue === false &&
    (AI_EQUALS_OPERATORS.has(opDef.value) ||
      AI_NOT_EQUALS_OPERATORS.has(opDef.value))
  ) {
    const choices = new Set(
      (schemaAiChoices(property)?.choices || []).map(String),
    );
    if (!values.every((item) => choices.has(String(item)))) return null;
  }
  const keepFirst = (rowValue) => ({
    value: rowValue,
    ...(values.length > 1 ? { kept: values[0] } : {}),
  });
  // As FilterRow: a typed box only for a property with no fixed choices that
  // does not list typed values (listsTypedValues), whose row keeps the list.
  const hasFixedChoices =
    property.category !== "annotation" &&
    Array.isArray(property.choices) &&
    property.choices.length > 0;
  if (
    ["number", "date", "boolean"].includes(type) ||
    (!hasFixedChoices &&
      !listsTypedValues(property) &&
      usesFreeTextValue(rowType, source))
  )
    return keepFirst(String(values[0]));
  return property.singleValue || SINGLE_VALUE_OPS.has(opDef.value)
    ? keepFirst([values[0]])
    : { value: values };
};

// How the panel names a value of the property: its choice's label, else the
// value itself.
const schemaAiValueName = (property, value) => {
  const key = String(value);
  const option = (property.choices || []).find(
    (choice) =>
      choice !== null &&
      typeof choice === "object" &&
      String(choice.value) === key,
  );
  return (
    [option?.label, property.choiceLabels?.[key]].find(
      (text) => typeof text === "string" && text.trim() !== "",
    ) || key
  );
};

// One answer as a row of its property, `{ property, dropped }` when the
// property cannot take it, or null when it names no property Ask AI was given.
// A row cut to one value of several also carries the value it `kept`.
const schemaAiRow = (answer, { properties, operatorFilter, source }) => {
  const property = findTraceFilterProperty(properties, {
    registryId: answer?.property_id,
    field: answer?.field,
  });
  if (!property) return null;
  const rowType = rowTypeForProperty(property);
  const opDefs = schemaAiOperatorsFor(property, operatorFilter);
  const operator = panelOperatorForAi(
    answer.operator,
    opDefs.map((op) => op.value),
  );
  if (!operator) return { property, dropped: "operator" };
  const opDef = opDefs.find((op) => op.value === operator);
  const rowValue = schemaAiRowValue(answer.value, {
    property,
    rowType,
    opDef,
    source,
  });
  if (rowValue === null) return { property, dropped: "value" };
  return {
    property,
    row: {
      field: property.id,
      registryId: property.registryId,
      fieldCategory: resolveFieldCategory(undefined, property),
      fieldType: rowType,
      apiColType: property.apiColType,
      operator,
      value: rowValue.value,
    },
    ...("kept" in rowValue ? { kept: rowValue.kept } : {}),
  };
};

const AI_LEFT_OUT_WORDS = {
  group: "it can't be combined with a filter already set",
  operator: "it can't be filtered that way",
  value: "it can't be filtered that way",
};

/**
 * The rows after an Ask AI answer read with the panel's own fields. Each
 * answer becomes a row of its property when the property takes its operator
 * and value. A rowGroup holds one row: an answer's row takes the place of the
 * row already in its group, and a later answer for the same group is left
 * out. `rows` is null when no answer made a row; `dropped` lists the answers
 * left out as { name, reason }, and an added row that keeps only the first of
 * the answer's values as { name, reason: "single", kept } (that value's name).
 */
export function mergeSchemaAiAnswer({
  answer,
  rows = [],
  properties = [],
  schemaProperties = [],
  operatorFilter,
  source,
}) {
  const held = new Map();
  const added = [];
  const dropped = [];
  (Array.isArray(answer) ? answer : []).forEach((item) => {
    const result = schemaAiRow(item, {
      properties: schemaProperties,
      operatorFilter,
      source,
    });
    if (!result) return;
    const name = result.property.name || result.property.id;
    if (!result.row) {
      dropped.push({ name, reason: result.dropped });
      return;
    }
    const group = result.property.rowGroup || null;
    if (group) {
      if (held.has(group)) {
        dropped.push({ name, reason: "group" });
        return;
      }
      held.set(group, result.row);
    }
    added.push({ row: result.row, group });
    // The rest of the answer's values were left out; the panel says so.
    if ("kept" in result)
      dropped.push({
        name,
        reason: "single",
        kept: schemaAiValueName(result.property, result.kept),
      });
  });
  if (!added.length) return { rows: null, dropped };
  const placed = new Set();
  const merged = [];
  rows.forEach((row) => {
    const property = findTraceFilterProperty(properties, row);
    const group = (property ? property.rowGroup : row.rowGroup) || null;
    if (!group || !held.has(group)) {
      merged.push(row);
    } else if (!placed.has(group)) {
      merged.push(held.get(group));
      placed.add(group);
    }
  });
  added.forEach(({ row, group }) => {
    if (!group || !placed.has(group)) merged.push(row);
  });
  return { rows: merged, dropped };
}

// The words under the Ask AI box for the answers left out, one sentence each.
export const schemaAiLeftOutNotice = (dropped = []) =>
  [
    ...new Set(
      dropped.map(({ name, reason, kept }) =>
        reason === "single"
          ? `${name}: only ${kept} was added; filter one value at a time.`
          : `${name} was not added: ${AI_LEFT_OUT_WORDS[reason]}.`,
      ),
    ),
  ].join(" ");

const queryPropertyIdentity = (property) =>
  `__field_identity__${
    property.registryId ||
    JSON.stringify([
      property.apiColType || "",
      property.category || "",
      property.id,
    ])
  }`;

export function mergeCatalogPropertyPages(...propertyLists) {
  const propertiesByIdentity = new Map();
  for (const property of propertyLists.flat()) {
    if (!property?.id) continue;
    propertiesByIdentity.set(queryPropertyIdentity(property), property);
  }
  return [...propertiesByIdentity.values()];
}

const isCatalogSearchFallbackProperty = (property) =>
  property?.catalogSearchFallback === true;

const ownedGlobalPropertyIds = (property) =>
  new Set(
    [
      property?.id,
      property?.responseKey,
      ...(property?.dynamicAliases || []),
      ...(property?.legacyWireValues || []),
    ]
      .map(normalizeCanonicalPropertyIdentity)
      .filter(Boolean),
  );

const representsGlobalProperty = (candidate, globalProperty) => {
  if (
    queryPropertyIdentity(candidate) === queryPropertyIdentity(globalProperty)
  ) {
    return true;
  }
  if (!isCatalogSearchFallbackProperty(globalProperty)) return false;
  // Alias ownership never crosses picker families. A raw attribute can use
  // the same backend key as a canonical System field (for example
  // `gen_ai.usage.total_tokens`), but it must remain a separate Attribute
  // result rather than suppressing the local System definition.
  if (
    candidate?.category &&
    globalProperty?.category &&
    candidate.category !== globalProperty.category
  ) {
    return false;
  }
  const candidateIds = ownedGlobalPropertyIds(candidate);
  return [...ownedGlobalPropertyIds(globalProperty)].some((id) =>
    candidateIds.has(id),
  );
};

const matchingGlobalSearchProperties = ({
  baseProperties,
  search,
  category = "all",
  hasCategorySidebar = true,
}) =>
  filterPropertiesForPicker({
    properties: (baseProperties || []).filter(isCatalogSearchFallbackProperty),
    category,
    search,
    hasCategorySidebar,
  });

const supplementalGlobalSearchProperties = ({
  baseProperties,
  catalogProperties,
  search,
  category = "all",
  hasCategorySidebar = true,
}) =>
  matchingGlobalSearchProperties({
    baseProperties,
    search,
    category,
    hasCategorySidebar,
  }).filter(
    (localProperty) =>
      !(catalogProperties || []).some((catalogProperty) =>
        representsGlobalProperty(catalogProperty, localProperty),
      ),
  );

// Project catalog search intentionally owns project-specific results, but its
// persisted index does not contain frontend-synthetic/global system fields.
// Retain only matching global fields from the already-authoritative base
// inventory; merging the whole base list would resurrect stale attributes and
// evals that the server search correctly excluded.
// eslint-disable-next-line react-refresh/only-export-components
export function mergeCatalogSearchProperties({
  baseProperties,
  catalogProperties,
  search,
  category = "all",
  hasCategorySidebar = true,
}) {
  const localMatches = matchingGlobalSearchProperties({
    baseProperties,
    search,
    category,
    hasCategorySidebar,
  });
  const catalogOwnedLocalMatches = new Set();
  const authoritativeCatalogMatches = (catalogProperties || []).filter(
    (catalogProperty) => {
      const localProperty = localMatches.find((candidate) =>
        representsGlobalProperty(catalogProperty, candidate),
      );
      if (!localProperty) return true;

      // Native fields own their controls and wire identity just as in the
      // unsearched inventory. Server search must not replace Call ID's text
      // input or Status's closed choices depending on response timing. Raw
      // attributes with the same spelling remain distinct above.
      if (localProperty.category === "system") return false;

      // An exact catalog id remains authoritative for project naming/type
      // metadata. Alias-only results (for example `tokens`) yield to the local
      // canonical definition so filters still submit
      // `gen_ai.usage.total_tokens` and retain local transport metadata.
      if (
        normalizeCanonicalPropertyIdentity(catalogProperty.id) ===
        normalizeCanonicalPropertyIdentity(localProperty.id)
      ) {
        catalogOwnedLocalMatches.add(localProperty);
        return true;
      }
      return false;
    },
  );
  return mergeCatalogPropertyPages(
    localMatches.filter((property) => !catalogOwnedLocalMatches.has(property)),
    authoritativeCatalogMatches,
  );
}

const PROPERTY_CATEGORY_COUNT_KEY = {
  system: "system_metric",
  eval: "eval_metric",
  annotation: "annotation_metric",
  attribute: "custom_attribute",
  dataset: "custom_column",
};

// eslint-disable-next-line react-refresh/only-export-components
export function supplementCatalogSearchCategoryCounts({
  categoryCounts,
  baseProperties,
  catalogProperties,
  search,
}) {
  if (!categoryCounts) return categoryCounts;
  const supplements = supplementalGlobalSearchProperties({
    baseProperties,
    catalogProperties,
    search,
    category: "all",
    hasCategorySidebar: true,
  });
  if (supplements.length === 0) return categoryCounts;

  const nextCounts = { ...categoryCounts };
  for (const property of supplements) {
    const categoryKey = PROPERTY_CATEGORY_COUNT_KEY[property.category];
    if (
      !categoryKey ||
      !Number.isSafeInteger(nextCounts.all) ||
      !Number.isSafeInteger(nextCounts[categoryKey])
    ) {
      return categoryCounts;
    }
    nextCounts.all += 1;
    nextCounts[categoryKey] += 1;
  }
  return nextCounts;
}

// Which System definitions each AI filter request source binds, as the
// server's property registry allows them (_SYSTEM_DEFINITION_ALLOWED_
// TRANSPORTS); a source not listed binds its own definitions only.
const AI_SYSTEM_SOURCES = {
  traces: new Set(["traces", "spans", "voice_calls", "prompts"]),
  spans: new Set(["traces", "spans", "voice_calls", "prompts"]),
  sessions: new Set(["sessions", "users"]),
  users: new Set(["sessions", "users"]),
};

/**
 * Whether the AI filter request for `source` can bind a schema row: a
 * System row whose definition belongs to another source is refused by the
 * server, and with it the whole request; so is a Skills row (a skill-load
 * item, which no property definition binds), which is why the coding
 * hub's and Observe's trace panels were refused. Rows with no registry id,
 * and every other kind, are left to the server.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function aiSchemaAccepts(registryId, source, category) {
  if (category === "skills") return false;
  const [kind, definition] = String(registryId ?? "").split(":");
  if (kind !== "system_attribute" || !definition) return true;
  const allowed = AI_SYSTEM_SOURCES[source] ?? new Set([source]);
  return allowed.has(definition);
}

// A query-mode field ({value, label, type…}) for a property entry.
const queryFieldOf = ([identity, p]) => {
  const type =
    p.type === "json" &&
    normalizeFieldType(p.type, p.attributeTypes) === "string"
      ? "string"
      : p.type || "string";
  return {
    value: identity,
    label: p.name,
    type,
    choices: p.choices,
    allowCustomValue:
      p.allowCustomValue === true ||
      (p.category === "annotation" && p.type === "categorical"),
    panelType: type,
    category: p.category, // system, eval, annotation, attribute
    rawCategory: p.rawCategory,
    registryId: p.registryId || p.property_id,
    apiColType: p.apiColType,
    attributeTypes: p.attributeTypes,
    attributeTypesExact: p.attributeTypesExact,
    // Opt-ins (see FilterRow): one token per row group, the names a
    // token shows for values that are ids, and a typed value that
    // differs from an option only in case kept as typed.
    ...(p.rowGroup ? { rowGroup: p.rowGroup } : {}),
    ...(p.choiceLabels ? { choiceLabels: p.choiceLabels } : {}),
    ...(p.caseSensitive ? { caseSensitive: true } : {}),
    // A pick-several schema field: a token for it on "in" joins the
    // list of the "in" token it already has, rather than being refused
    // by its row group.
    ...(p.multiValue ? { multiValue: true } : {}),
    // Fixed values (a schema field with allowCustomValue: false; never
    // the allowCustomValue above, false for most Tracing fields): the
    // value is an option, never typed text, and the screen's own read
    // of the options shows under the input.
    ...(p.fixedValues
      ? {
          fixedValues: true,
          valuesLoading: Boolean(p.valuesLoading),
          valuesFailed: Boolean(p.valuesFailed),
          ...(typeof p.onValuesRetry === "function"
            ? { onValuesRetry: p.onValuesRetry }
            : {}),
          ...(p.noValuesText ? { noValuesText: p.noValuesText } : {}),
        }
      : {}),
  };
};

/**
 * The Query tab's field map: every property a made token may name (read
 * without the field search), then the search's own fields. A search that
 * narrows the suggestions never drops a made token's field, so its label
 * and its field stay as they were.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function queryTokenFieldMap(knownEntries, searchedFields) {
  const fields = [...(knownEntries ?? []).map(queryFieldOf), ...searchedFields];
  return Object.fromEntries(fields.map((field) => [field.value, field]));
}

export function buildQueryPropertyEntries(properties) {
  return {
    entries: (properties || []).map((property) => [
      queryPropertyIdentity(property),
      property,
    ]),
  };
}

const ANNOTATOR_FILTER_PROPERTY = {
  id: "annotator",
  registryId: "annotation:annotator",
  name: "Annotator",
  category: "annotation",
  rawCategory: "annotation_metric",
  type: "annotator",
  // This is visually grouped with annotation filters, but the backend treats
  // column_id=annotator as a global Score annotator filter, not a label column.
  apiColType: "SYSTEM_METRIC",
  allowCustomValue: false,
  catalogSearchFallback: true,
};

function metricToTraceFilterProperty(m) {
  const outputType = m.outputType || m.output_type;
  // Eval metrics don't carry a `type` field; derive the filter input type from
  // `output_type`. SCORE → number (slider), PASS_FAIL/CHOICE/CHOICES → string
  // (dropdown of choices).
  const isEval = m.category === "eval_metric" || m.category === "evalMetric";
  const isAnnotation =
    m.category === "annotation_metric" || m.category === "annotationMetric";
  let type;
  if (isEval && outputType) {
    const ot = String(outputType).toUpperCase();
    if (ot === "SCORE") type = "number";
    else type = "string";
  } else if (isAnnotation && outputType) {
    const ot = String(outputType).toLowerCase();
    if (ot === "numeric" || ot === "star") type = "number";
    else if (ot === "text") type = "text";
    else if (ot === "thumbs_up_down") type = "thumbs";
    else type = "categorical";
  } else {
    type = normalizeFieldType(m.type, m.attributeTypes || m.attribute_types);
  }
  // thumbs labels have two fixed choices — surface them so the value picker
  // renders a multi-select without needing a dashboard lookup.
  const choices =
    type === "thumbs"
      ? ["Thumbs Up", "Thumbs Down"]
      : m.choiceOptions || m.choice_options || m.choices;
  const apiColType = isEval
    ? "EVAL_METRIC"
    : isAnnotation
      ? "ANNOTATION"
      : m.category === "system_metric" || m.category === "systemMetric"
        ? "SYSTEM_METRIC"
        : "SPAN_ATTRIBUTE";
  return {
    id: m.name,
    registryId:
      m.propertyId ||
      m.property_id ||
      `${
        isEval
          ? "eval"
          : isAnnotation
            ? "annotation"
            : apiColType === "SYSTEM_METRIC"
              ? "system_attribute"
              : "custom_attribute"
      }:${apiColType === "SYSTEM_METRIC" ? `${m.source || "all"}:` : ""}${m.name}`,
    name: m.displayName || m.display_name || m.name,
    category: mapCategory(m.category),
    rawCategory: m.category,
    type,
    outputType,
    choices,
    apiColType,
    attributeTypes: m.attributeTypes || m.attribute_types,
    attributeTypesExact:
      m.attributeTypesExact ?? m.attribute_types_exact ?? false,
  };
}

export function buildTraceFilterProperties(
  metrics,
  {
    isSimulator = false,
    sourceScope = null,
    includeGlobalAnnotator = false,
  } = {},
) {
  const properties = metrics
    .filter((m) => {
      const name = m.name;
      const cat = m.category;
      const src = m.source;
      const sources = Array.isArray(m.sources) ? m.sources : [];
      const isSpanOnly =
        (src === "spans" || sources.includes("spans")) &&
        src !== "all" &&
        src !== "both" &&
        !sources.includes("all") &&
        !sources.includes("both") &&
        !sources.includes("traces");
      const isSimulationMetric =
        src === "simulation" || sources.includes("simulation");
      const sourceTokens = new Set([src, ...sources].filter(Boolean));
      const voiceCallTraceFamily =
        sourceScope === "voice_calls" &&
        sourceTokens.has("traces") &&
        [
          "eval_metric",
          "evalMetric",
          "annotation_metric",
          "annotationMetric",
          "custom_attribute",
          "customAttribute",
        ].includes(cat);
      const sourceCompatible =
        !sourceScope ||
        sourceTokens.has("all") ||
        sourceTokens.has("both") ||
        sourceTokens.has(sourceScope) ||
        (sourceScope === "spans" && sourceTokens.has("traces")) ||
        voiceCallTraceFamily;

      // Population metrics are graph outputs, not row predicates. Restrict
      // this exclusion to system definitions: raw attributes may share names.
      if (
        (cat === "system_metric" || cat === "systemMetric") &&
        EXCLUDED_METRICS.has(name)
      )
        return false;

      // Exclude dataset-only metrics
      if (src === "datasets") return false;

      // A catalog page can be reused by older/fallback consumers, so retain a
      // defensive source check in addition to the server-side source filter.
      // In particular, simulator projects also have trace pages: simulation
      // definitions must never be offered there and then submitted through
      // source=traces, which the API correctly rejects as an invalid binding.
      if (!sourceCompatible) return false;

      if (sourceScope === "simulation" && !isSimulationMetric) return false;

      // Span-only metrics are only available when the panel is bound to span
      // rows. Trace/session/user panels should not render span row columns.
      if (isSpanOnly && sourceScope !== "spans") return false;

      // Exclude simulation metrics for non-simulator projects
      if (src === "simulation" && !isSimulator) return false;

      // Exclude custom_column (dataset columns)
      if (cat === "custom_column" || cat === "customColumn") return false;

      // System metrics: string and number types
      if (cat === "system_metric" || cat === "systemMetric") {
        const normalized = normalizeFieldType(m.type);
        return normalized === "string" || normalized === "number";
      }

      // Evals, annotations, custom attributes — include
      if (cat === "eval_metric" || cat === "evalMetric") return true;
      if (cat === "annotation_metric" || cat === "annotationMetric")
        return true;
      if (cat === "custom_attribute" || cat === "customAttribute") return true;

      return false;
    })
    .map(metricToTraceFilterProperty);

  const firstAnnotationIndex = properties.findIndex(
    (property) => property.category === "annotation",
  );
  const alreadyHasAnnotator = properties.some(
    (property) => property.registryId === ANNOTATOR_FILTER_PROPERTY.registryId,
  );

  // The base inventory owns global synthetic fields even when its first
  // catalog page has no annotation definitions. Search-scoped pages leave the
  // flag disabled so they cannot inject Annotator into an unrelated search.
  const globalAnnotatorSupported = !["dataset", "simulation"].includes(
    sourceScope,
  );
  if (
    !alreadyHasAnnotator &&
    globalAnnotatorSupported &&
    (firstAnnotationIndex !== -1 || includeGlobalAnnotator)
  ) {
    properties.splice(
      firstAnnotationIndex === -1 ? properties.length : firstAnnotationIndex,
      0,
      ANNOTATOR_FILTER_PROPERTY,
    );
  }

  return properties;
}

export function useLegacyTraceFilterProperties(
  projectId,
  {
    enabled = true,
    isSimulator = false,
    sourceScope = null,
    allowWorkspaceScope = false,
  } = {},
) {
  const requestScope = projectId || (allowWorkspaceScope ? "workspace" : "");
  const query = useInfiniteQuery({
    // Key on request scope only — isSimulator/sourceScope affect only the
    // per-observer `select`, not the request, so keying on them duplicated fetches.
    queryKey: ["trace-filter-properties-v2", requestScope],
    enabled: enabled && Boolean(requestScope),
    queryFn: async ({ pageParam = 1, signal }) => {
      const params = {
        page: pageParam,
        page_size: PROPERTY_CATALOG_LEGACY_PAGE_SIZE,
      };
      if (projectId) params.project_ids = projectId;
      // Observe filter dropdown wants per-CustomEvalConfig eval entries (so
      // the dropdown matches the per-config columns in the trace/span list
      // table). Default behaviour at /tracer/dashboard/metrics/ is still
      // template-level — used by dashboards, PrimaryGraph, widget pickers.
      params.per_eval_config = true;
      params.exclude_custom_attributes = true;
      const { data } = await axios.get(endpoints.dashboard.metrics, {
        params,
        signal,
        timeout: PROPERTY_CATALOG_REQUEST_TIMEOUT_MS,
      });
      return data?.result || { metrics: [], has_more: false };
    },
    initialPageParam: 1,
    getNextPageParam: (lastPage) =>
      lastPage?.has_more === true ? Number(lastPage.page || 1) + 1 : undefined,
    staleTime: PROPERTY_CATALOG_LEGACY_STALE_TIME_MS,
    gcTime: PROPERTY_CATALOG_LEGACY_CACHE_TIME_MS,
    meta: { errorHandled: true },
  });
  const metrics = (query.data?.pages || []).flatMap(
    (page) => page?.metrics || [],
  );
  return {
    ...query,
    data: buildTraceFilterProperties(metrics, {
      isSimulator,
      sourceScope,
      includeGlobalAnnotator: true,
    }),
    continuationKey: query.hasNextPage
      ? `legacy-page:${Number(query.data?.pages?.at(-1)?.page || 1) + 1}`
      : null,
    pageCount: query.data?.pages?.length || 0,
  };
}

export function useTraceFilterProperties(
  projectId,
  {
    enabled = true,
    isSimulator = false,
    sourceScope = null,
    search = "",
    allowWorkspaceScope = false,
  } = {},
) {
  const hasCatalogScope = Boolean(projectId || allowWorkspaceScope);
  const fallbackScopeKey = JSON.stringify([
    "trace-filter-property-catalog",
    projectId || (allowWorkspaceScope ? "workspace" : ""),
    sourceScope || "",
  ]);
  const catalog = usePropertyCatalog({
    projectIds: projectId ? [projectId] : [],
    source: sourceScope || "",
    search,
    perEvalConfig: true,
    pageSize: PROPERTY_CATALOG_SEARCH_PAGE_SIZE,
    enabled: enabled && hasCatalogScope,
    // The legacy definition endpoint is organization-scoped when project_ids
    // is omitted. Keep it dormant unless the typed catalog explicitly reports
    // not-ready, then use it as a bounded compatibility read for Users pages.
    allowLegacyNotReadyFallback: Boolean(projectId || allowWorkspaceScope),
    fallbackScopeKey,
  });
  const legacy = useLegacyTraceFilterProperties(projectId, {
    enabled: enabled && catalog.legacyFallbackRequired,
    isSimulator,
    sourceScope,
    allowWorkspaceScope,
  });

  if (catalog.legacyFallbackRequired) {
    return { ...legacy, usesUnifiedCatalog: false };
  }

  const metrics = catalog.metrics;
  const catalogNotReady = isPropertyCatalogNotReadyError(catalog.error);
  const catalogError = Boolean(catalog.isError && !catalogNotReady);
  return {
    ...catalog,
    data: buildTraceFilterProperties(metrics, {
      isSimulator,
      sourceScope,
      includeGlobalAnnotator: true,
    }),
    usesUnifiedCatalog: true,
    categoryCounts: catalog.categoryCounts,
    categoryCountsExact: catalog.categoryCountsExact,
    isLoading: catalog.isLoading || catalogNotReady,
    isError: catalogError,
    error: catalogError ? catalog.error : null,
    isSuccess: catalog.isSuccess && !catalog.cursorChainStopped,
    hasNextPage: Boolean(catalog.hasNextPage),
    isFetchNextPageError: Boolean(
      catalog.isFetchNextPageError || catalog.cursorChainStopped,
    ),
  };
}

export function useLegacyTraceAttributeProperties(
  projectId,
  {
    enabled = true,
    source = "traces",
    search = "",
    allowWorkspaceScope = false,
    isSimulator = false,
    propertyFilter,
  } = {},
) {
  const hasScope = Boolean(projectId || allowWorkspaceScope);
  const query = useLegacyDashboardMetricsPaginated({
    category: "custom_attribute",
    // The legacy reader serves span attributes under the traces source.
    source: source === "spans" ? "traces" : source,
    search,
    projectIds: projectId ? [projectId] : [],
    perEvalConfig: true,
    pageSize: PROPERTY_CATALOG_SEARCH_PAGE_SIZE,
    enabled: enabled && hasScope,
  });
  const data = useMemo(() => {
    const properties = buildTraceFilterProperties(query.metrics || [], {
      isSimulator,
      sourceScope: source,
    });
    return propertyFilter ? properties.filter(propertyFilter) : properties;
  }, [isSimulator, propertyFilter, query.metrics, source]);

  return {
    ...query,
    data,
    queryReadState: query.isError
      ? "error"
      : query.isSuccess
        ? "complete"
        : "loading",
    browseStatus: query.hasNextPage ? "continuation" : "exhausted",
    totalCount: query.total,
  };
}

// ---------------------------------------------------------------------------
// PropertyPicker — dashboard-style two-column picker
// ---------------------------------------------------------------------------
export function mergeRetainedAttributeProperties(
  properties,
  retainedAttributeProperties,
  { canonical = false } = {},
) {
  const catalog = properties || [];
  const nonAttributes = catalog.filter(
    (property) => property.category !== "attribute",
  );
  // Field id alone is not an identity: a raw span attribute may legitimately
  // have the same key as a system metric (for example `cost_cents`). Keep one
  // retained Attribute entry per raw id without reserving System ids.
  const retainedAttributes = Array.from(
    new Map(
      (retainedAttributeProperties || [])
        .filter((property) => property.category === "attribute")
        .map((property) => [property.id, property]),
    ).values(),
  );
  const retainedIds = new Set(
    retainedAttributes.map((property) => property.id),
  );
  // Canonical pages replace the catalog's attribute sample, never the
  // caller's own attributes (`catalogSearchFallback`): Split by's keys the
  // topics' units hold, which a voice project's span keys don't list.
  const catalogAttributeFallback = catalog.filter(
    (property) =>
      property.category === "attribute" &&
      !retainedIds.has(property.id) &&
      (!canonical || property.catalogSearchFallback),
  );
  return [...nonAttributes, ...retainedAttributes, ...catalogAttributeFallback];
}

const NON_ATTRIBUTE_CATALOG_CATEGORIES = new Set([
  "system_metric",
  "systemMetric",
  "eval_metric",
  "evalMetric",
  "annotation_metric",
  "annotationMetric",
]);

export function shouldUseLegacyAttributeSearchFallback({
  unifiedCatalogActive,
  open,
  hasScope,
  source,
  search,
  searchSettled,
  catalog,
  category = "all",
}) {
  // The current property catalog is authoritative when it returns a matching
  // definition. During rollout, however, the observed-key projection can be
  // healthy enough to return HTTP 200 while still missing a key that the
  // bounded legacy reader can discover from the live trace data. Restrict the
  // compatibility read to a settled, terminal catalog result with no
  // attribute definitions, so ordinary browsing remains on the catalog and a
  // genuine catalog error keeps its existing retry behavior. Matches in other
  // categories do not suppress the read, and only All and Attributes, which
  // list attributes, can start it.
  return Boolean(
    unifiedCatalogActive &&
      open &&
      hasScope &&
      (source === "traces" || source === "spans") &&
      (category === "all" || category === "attribute") &&
      String(search || "").trim() &&
      searchSettled &&
      catalog?.isSuccess &&
      !catalog?.isFetching &&
      !catalog?.isError &&
      !catalog?.cursorChainStopped &&
      !catalog?.hasNextPage &&
      (catalog?.metrics || []).every((metric) =>
        NON_ATTRIBUTE_CATALOG_CATEGORIES.has(metric?.category),
      ),
  );
}

// Count the attributes recovered by the bounded legacy read. A terminal read
// is counted from its loaded rows; a partial read can only use the server
// total when that total covers the loaded rows and no local predicate has
// removed some of them.
function getLegacyAttributeFallbackCount({
  attributes,
  totalCount,
  hasNextPage,
  locallyFiltered = false,
}) {
  const loadedCount = new Set(
    (attributes || [])
      .filter((property) => property.category === "attribute")
      .map((property) => property.id),
  ).size;
  if (!hasNextPage) return loadedCount;
  if (locallyFiltered || !Number.isSafeInteger(totalCount)) return null;
  return totalCount >= loadedCount ? totalCount : null;
}

export function shouldUseRetainedAttributePages({
  enabled,
  source,
  readState,
  attributes,
  browseStatus,
}) {
  const supportedSource = source === "traces" || source === "spans";
  const hasAuthoritativeKeys = (attributes?.length || 0) > 0;
  const inventoryIsTerminal = browseStatus === "exhausted";

  // An empty continuation page only proves that its bounded physical slices
  // contained no attributes. Keep the compatibility catalog visible until
  // the retained-data walk yields a key or reaches a terminal state.
  return (
    enabled &&
    supportedSource &&
    readState === "complete" &&
    (hasAuthoritativeKeys || inventoryIsTerminal)
  );
}

export function PropertyPickerPaginationControl({
  scrollRootRef,
  resetKey,
  autoAdvanceWhileVisible,
  attributePageAvailable,
  attributeContinuationKey,
  isFetchingAttributePage,
  attributePageError,
  onLoadMoreAttributes,
  catalogPageAvailable,
  catalogContinuationKey,
  isFetchingCatalogPage,
  catalogPageError,
  onLoadMoreCatalog,
}) {
  return (
    <BoundedCursorPaginationControl
      rootRef={scrollRootRef}
      resetKey={resetKey}
      autoAdvanceWhileVisible={autoAdvanceWhileVisible}
      requireUserAdvanceGesture
      channels={[
        {
          channelKey: "attributes",
          hasNextPage: attributePageAvailable,
          continuationKey: attributeContinuationKey,
          isFetching: isFetchingAttributePage,
          error: attributePageError,
          loadNextPage: onLoadMoreAttributes,
        },
        {
          channelKey: "catalog",
          hasNextPage: catalogPageAvailable,
          continuationKey: catalogContinuationKey,
          isFetching: isFetchingCatalogPage,
          error: catalogPageError,
          loadNextPage: onLoadMoreCatalog,
        },
      ]}
      loadingLabel="Loading next property catalog page…"
      retryLabel={
        catalogPageError && !attributePageError
          ? "Retry loading properties"
          : "Retry loading attributes"
      }
      markerProps={{
        "data-filter-property-page-sentinel": true,
      }}
    />
  );
}

// Enter/Space on a focusable non-button control clicks it, as on a native
// button, so keyboard and pointer share one handler. Keys from nested
// controls (e.g. a deletable chip) are left to those controls.
const clickOnActivationKey = (event) => {
  if (event.target !== event.currentTarget) return;
  if (event.key !== "Enter" && event.key !== " ") return;
  event.preventDefault();
  event.currentTarget.click();
};

// An eval row's output chip: "score", "P/F", or the output type itself; the
// designed picker names a choice eval "CHOICE".
const outputChipLabel = (outputType, designed = false) => {
  if (outputType === "SCORE") return "score";
  if (outputType === "PASS_FAIL") return "P/F";
  if (designed && /^CHOICES?$/.test(outputType)) return "CHOICE";
  return outputType;
};

// A row's kind chip in the designed picker: "System", "Eval", "Annotation",
// "Attribute", as the rail and the Query tab name them.
const kindChipLabel = (category) =>
  `${category.charAt(0).toUpperCase()}${category.slice(1)}`;

// A category sidebar entry's name: its label, then its property count once
// the count is known ("Evals, 3 properties"), or the count's state while it
// loads or when it is unavailable (`count` is null then).
const categoryEntryName = (label, count, loading = false) => {
  if (Number.isSafeInteger(count))
    return `${label}, ${count} ${count === 1 ? "property" : "properties"}`;
  if (count === null)
    return `${label}, property count ${loading ? "loading" : "unavailable"}`;
  return label;
};

export function PropertyPicker({
  anchorEl,
  open,
  onClose,
  properties,
  onSelect,
  categories = CATEGORIES,
  projectId,
  allowWorkspaceScope = false,
  source = "traces",
  enableExactAttributeLookup = true,
  unifiedCatalogActive = false,
  pickerSource,
  isSimulator = false,
  catalogLoading = false,
  catalogError = false,
  // The caller's sentence for a failed properties read (the server's own
  // words), and how to read them again. Without them the generic line shows.
  catalogErrorText = null,
  // The caller's own properties are still being read (the first read or a
  // Retry): the list says so rather than "No properties found".
  catalogPending = false,
  onCatalogRetry,
  hasNextCatalogPage = false,
  catalogContinuationKey = null,
  isFetchingNextCatalogPage = false,
  catalogNextPageError = false,
  loadNextCatalogPage,
  catalogCategoryCounts = null,
  catalogCategoryCountsExact = false,
  catalogQueryProvenance = null,
  propertyFilter,
  splitMode = null,
  // Optional `{ label, fromSearch }`: a property the user names by typing it
  // into the search, for keys no list can hold. `fromSearch` turns the typed
  // text into a property, or null when the text names none.
  customProperty,
  // The Insights hub's picker, as its design draws it: the rail keeps each
  // category's total while a search narrows the list and shows no number
  // for an empty category, a row's kind chip reads "System" or "Eval", and
  // only an eval row carries an output chip. Off: Observe's picker.
  designed = false,
}) {
  const [search, setSearch] = useState("");
  const [category, setCategory] = useState("all");
  // The row the arrow keys point at (-1: none), in the order rows show.
  const [highlight, setHighlight] = useState(-1);
  // Split by: whether the properties it can't use are listed, greyed.
  const [showUnavailable, setShowUnavailable] = useState(false);
  const autoExactSearchIdentityRef = useRef(null);
  const propertyOptionsListRef = useRef(null);
  const [visiblePropertyLimit, setVisiblePropertyLimit] = useState(
    PROPERTY_PICKER_RENDER_BATCH_SIZE,
  );
  const hasCategorySidebar = categories && categories.length > 0;
  const splitPicker = Boolean(splitMode);
  const trimmedSearch = search.trim();
  const debouncedCatalogSearch = useDebounce(
    trimmedSearch,
    PROPERTY_CATALOG_SEARCH_DEBOUNCE_MS,
  );
  const catalogSearchSettled = debouncedCatalogSearch === trimmedSearch;
  const selectedCatalogCategory =
    {
      system: "system_metric",
      eval: "eval_metric",
      annotation: "annotation_metric",
      attribute: "custom_attribute",
    }[category] || "";
  const pickerCatalogFallbackScope = JSON.stringify([
    "trace-filter-property-picker",
    projectId || (allowWorkspaceScope ? "workspace" : ""),
    source,
  ]);
  const unifiedCatalogScopeActive = Boolean(
    unifiedCatalogActive &&
      open &&
      (projectId || allowWorkspaceScope) &&
      (debouncedCatalogSearch || selectedCatalogCategory),
  );
  const searchedCatalog = usePropertyCatalog({
    category: selectedCatalogCategory,
    projectIds: projectId ? [projectId] : [],
    source,
    search: debouncedCatalogSearch,
    perEvalConfig: true,
    pageSize: PROPERTY_CATALOG_SEARCH_PAGE_SIZE,
    enabled: unifiedCatalogScopeActive,
    allowLegacyNotReadyFallback: true,
    fallbackScopeKey: `${pickerCatalogFallbackScope}:scoped`,
  });
  // Keep the All-search definition/count request mounted independently from
  // category navigation. React Query deduplicates this request while All is
  // selected; after a category click it prevents the scoped response from
  // replacing the search-wide sidebar totals.
  const allSearchCatalog = usePropertyCatalog({
    projectIds: projectId ? [projectId] : [],
    source,
    search: debouncedCatalogSearch,
    perEvalConfig: true,
    pageSize: PROPERTY_CATALOG_SEARCH_PAGE_SIZE,
    enabled: Boolean(
      unifiedCatalogActive &&
        open &&
        (projectId || allowWorkspaceScope) &&
        debouncedCatalogSearch,
    ),
    allowLegacyNotReadyFallback: true,
    fallbackScopeKey: `${pickerCatalogFallbackScope}:all-search`,
  });
  const currentCatalogActive =
    unifiedCatalogActive &&
    catalogQueryProvenance === "current_property_catalog";
  // The finite native manifest needs its own complete read: catalog totals
  // include system fields that this picker excludes or replaces locally.
  // Keep this inventory independent of both category navigation and search.
  const systemCatalog = usePropertyCatalog({
    category: "system_metric",
    projectIds: projectId ? [projectId] : [],
    source,
    perEvalConfig: true,
    pageSize: PROPERTY_CATALOG_PAGE_SIZE,
    enabled: Boolean(
      currentCatalogActive && open && (projectId || allowWorkspaceScope),
    ),
  });
  const systemInventoryComplete = Boolean(
    systemCatalog.isSuccess &&
      !systemCatalog.hasNextPage &&
      !systemCatalog.isFetching &&
      !systemCatalog.isError &&
      !systemCatalog.cursorChainStopped,
  );
  const loadSystemPage = useSingleFlightPageRequest({
    identity: JSON.stringify([projectId, allowWorkspaceScope, source]),
    enabled: Boolean(systemCatalog.hasNextPage && !systemCatalog.isFetching),
    request: systemCatalog.fetchNextPage,
  });
  useEffect(() => {
    if (
      currentCatalogActive &&
      open &&
      systemCatalog.hasNextPage &&
      !systemCatalog.isFetching &&
      !systemCatalog.isError &&
      !systemCatalog.isFetchNextPageError &&
      !systemCatalog.cursorChainStopped
    )
      loadSystemPage();
  }, [
    currentCatalogActive,
    open,
    systemCatalog.hasNextPage,
    systemCatalog.isFetching,
    systemCatalog.isError,
    systemCatalog.isFetchNextPageError,
    systemCatalog.cursorChainStopped,
    systemCatalog.continuationKey,
    loadSystemPage,
  ]);
  const completeSystemProperties = useMemo(() => {
    const nativeProperties = buildTraceFilterProperties(
      systemCatalog.metrics || [],
      {
        isSimulator,
        sourceScope: source,
      },
    ).filter((property) => property.category === "system");
    const merged = mergeCatalogSearchProperties({
      baseProperties: properties.filter(
        (property) => property.category === "system",
      ),
      catalogProperties: propertyFilter
        ? nativeProperties.filter(propertyFilter)
        : nativeProperties,
      search: "",
    });
    // The designed picker, and Split by's (the same picker), count and list
    // each system field once: the catalog names some from traces and from
    // spans.
    return designed || splitPicker ? designedPickerProperties(merged) : merged;
  }, [
    systemCatalog.metrics,
    isSimulator,
    source,
    properties,
    propertyFilter,
    designed,
    splitPicker,
  ]);
  const searchedCatalogProperties = useMemo(() => {
    const catalogProperties = buildTraceFilterProperties(
      searchedCatalog.metrics || [],
      {
        isSimulator,
        sourceScope: source,
      },
    );
    return propertyFilter
      ? catalogProperties.filter(propertyFilter)
      : catalogProperties;
  }, [isSimulator, propertyFilter, searchedCatalog.metrics, source]);
  // Users and Sessions also read the trace catalog, but an empty result on
  // those pickers must not trigger a legacy trace-attribute request. The read
  // starts when the search has no attribute definitions, even if other
  // categories match, and only while All or Attributes is selected. Each view
  // decides from the request it pages: Attributes from its scoped page, so
  // unpaged non-attribute matches cannot hold the read back; All from the
  // search-wide pages once exhausted, since a first-page count would start
  // the read before the user has paged through the other matches.
  const legacyAttributeSearchFallbackRequested =
    (pickerSource === "traces" || pickerSource === "spans") &&
    shouldUseLegacyAttributeSearchFallback({
      unifiedCatalogActive,
      open,
      hasScope: Boolean(projectId || allowWorkspaceScope),
      source,
      search: debouncedCatalogSearch,
      searchSettled: catalogSearchSettled,
      catalog: category === "attribute" ? searchedCatalog : allSearchCatalog,
      category,
    });
  const allSearchCatalogHasExactCounts = Boolean(
    allSearchCatalog.categoryCountsExact &&
      allSearchCatalog.categoryCounts &&
      !allSearchCatalog.isPlaceholderData &&
      !allSearchCatalog.isRemoteCatalogSearchPending &&
      !allSearchCatalog.isError &&
      !allSearchCatalog.cursorChainStopped &&
      !allSearchCatalog.legacyFallbackRequired,
  );
  const searchedCatalogOwnsResults = Boolean(
    unifiedCatalogScopeActive &&
      catalogSearchSettled &&
      !searchedCatalog.legacyFallbackRequired,
  );
  const unifiedCatalogSearchPending = Boolean(
    unifiedCatalogActive &&
      open &&
      (projectId || allowWorkspaceScope) &&
      trimmedSearch &&
      !catalogSearchSettled,
  );
  const effectiveCatalogProperties = useMemo(() => {
    const scopedProperties = searchedCatalogOwnsResults
      ? mergeCatalogSearchProperties({
          baseProperties: properties,
          catalogProperties: searchedCatalogProperties,
          search: trimmedSearch,
          category,
          hasCategorySidebar,
        })
      : properties;
    // Render the same canonical system inventory used for the totals, so
    // local search aliases and excluded types cannot produce hidden extras.
    return currentCatalogActive && systemInventoryComplete
      ? [
          ...completeSystemProperties,
          ...scopedProperties.filter(
            (property) => property.category !== "system",
          ),
        ]
      : scopedProperties;
  }, [
    currentCatalogActive,
    systemInventoryComplete,
    completeSystemProperties,
    category,
    hasCategorySidebar,
    properties,
    searchedCatalogOwnsResults,
    searchedCatalogProperties,
    trimmedSearch,
  ]);
  const supplementedAllSearchCategoryCounts = useMemo(
    () =>
      currentCatalogActive
        ? allSearchCatalog.categoryCounts
        : supplementCatalogSearchCategoryCounts({
            categoryCounts: allSearchCatalog.categoryCounts,
            baseProperties: properties,
            // Counts describe returned catalog definitions. Check ownership before
            // UI eligibility filters remove native date/boolean fields, otherwise
            // their local replacements are incorrectly counted as extra fields.
            catalogProperties: (allSearchCatalog.metrics || []).map(
              metricToTraceFilterProperty,
            ),
            search: trimmedSearch,
          }),
    [
      currentCatalogActive,
      allSearchCatalog.categoryCounts,
      allSearchCatalog.metrics,
      properties,
      trimmedSearch,
    ],
  );
  const searchCountsOwnSidebar = Boolean(
    unifiedCatalogActive &&
      trimmedSearch &&
      catalogSearchSettled &&
      allSearchCatalogHasExactCounts,
  );
  const searchCountsPending = Boolean(
    unifiedCatalogActive && trimmedSearch && !searchCountsOwnSidebar,
  );
  // Category navigation only changes the visible result page. Search-wide
  // counts always come from the independent All-search request; until that
  // exact response arrives, hide the counts instead of displaying a scoped
  // category breakdown that would visibly drift.
  const effectiveCatalogCategoryCounts = searchCountsOwnSidebar
    ? supplementedAllSearchCategoryCounts
    : searchCountsPending
      ? null
      : catalogCategoryCounts;
  const effectiveCatalogCategoryCountsExact = searchCountsOwnSidebar
    ? true
    : searchCountsPending
      ? false
      : catalogCategoryCountsExact;
  const effectiveCatalogError = searchedCatalogOwnsResults
    ? Boolean(searchedCatalog.isError || searchedCatalog.cursorChainStopped)
    : catalogError;
  const effectiveHasNextCatalogPage = searchedCatalogOwnsResults
    ? Boolean(searchedCatalog.hasNextPage)
    : hasNextCatalogPage;
  const effectiveCatalogContinuationKey = searchedCatalogOwnsResults
    ? searchedCatalog.continuationKey
    : catalogContinuationKey;
  const effectiveIsFetchingNextCatalogPage = searchedCatalogOwnsResults
    ? searchedCatalog.isRemoteCatalogNextPagePending ??
      searchedCatalog.isFetchingNextPage
    : isFetchingNextCatalogPage;
  const effectiveCatalogNextPageError = searchedCatalogOwnsResults
    ? Boolean(
        searchedCatalog.isFetchNextPageError ||
          searchedCatalog.cursorChainStopped,
      )
    : catalogNextPageError;
  const effectiveLoadNextCatalogPage = searchedCatalogOwnsResults
    ? searchedCatalog.fetchNextPage
    : loadNextCatalogPage;
  const unifiedCatalogSearchLoading = Boolean(
    unifiedCatalogSearchPending ||
      (unifiedCatalogScopeActive &&
        !searchedCatalog.legacyFallbackRequired &&
        (searchedCatalog.isRemoteCatalogSearchPending ||
          searchedCatalog.isLoading)),
  );
  const legacyAttributeFallbackActive = Boolean(
    open &&
      (projectId || allowWorkspaceScope) &&
      (source === "traces" || source === "spans") &&
      ((searchedCatalog.legacyFallbackRequired && catalogSearchSettled) ||
        legacyAttributeSearchFallbackRequested ||
        (!unifiedCatalogActive &&
          (allowWorkspaceScope ||
            !enableExactAttributeLookup ||
            Boolean(debouncedCatalogSearch)))),
  );
  const legacyAttributeFallback = useLegacyTraceAttributeProperties(projectId, {
    enabled: legacyAttributeFallbackActive,
    source,
    search: debouncedCatalogSearch,
    allowWorkspaceScope,
    isSimulator,
    propertyFilter,
  });
  const {
    data: exactAttributeProperties,
    isFetching: exactAttributeLoading,
    fetchNextPage: fetchNextAttributePage,
    hasNextPage: hasNextAttributePage,
    isFetchingNextPage: isFetchingNextAttributePage,
    fetchNextExactPage: fetchNextExactAttributePage,
    hasNextExactPage: hasNextExactAttributePage = false,
    isFetchingExactSearch = false,
    isFetchingNextExactPage = false,
    isFetchNextPageError: isNextAttributePageError,
    exactSearchError: exactAttributeSearchError,
    queryReadState: exactAttributeReadState,
    browseStatus: exactAttributeBrowseStatus,
    totalCount: exactAttributeTotalCount = null,
    exactSearchMatched: exactAttributeSearchMatched = false,
    cursorRetryExhausted: exactAttributeCursorRetryExhausted = false,
    continuationKey: exactAttributeContinuationKey = null,
    debouncedSearch,
    refetch: refetchAttributePages,
  } = useExactTraceAttributeProperties({
    projectId,
    search,
    source,
    // The activated unified catalog already owns category browsing, text
    // search, and pagination. Running the retained-attribute hook alongside
    // it issues a second category=custom_attribute request every time the
    // picker opens and can make the UI look stuck behind the slower request.
    // Keep this hook exclusively as the rolling-deploy fallback.
    enabled: enableExactAttributeLookup && open && !unifiedCatalogActive,
  });
  const legacyAttributeFallbackOwnsInventory = Boolean(
    legacyAttributeFallbackActive &&
      (legacyAttributeFallback.isSuccess || legacyAttributeFallback.isError),
  );
  const effectiveAttributeProperties = useMemo(
    () =>
      mergeRetainedAttributeProperties(
        exactAttributeProperties,
        legacyAttributeFallback.data,
      ),
    [exactAttributeProperties, legacyAttributeFallback.data],
  );
  // With the unified catalog on, the retained hook is idle, so a pending
  // fallback read must itself keep the attribute lists in a loading state.
  const legacyAttributeFallbackPending = Boolean(
    unifiedCatalogActive &&
      legacyAttributeFallbackActive &&
      !legacyAttributeFallbackOwnsInventory &&
      (legacyAttributeFallback.isLoading || legacyAttributeFallback.isFetching),
  );
  const effectiveAttributeLoading = legacyAttributeFallbackOwnsInventory
    ? legacyAttributeFallback.isLoading
    : exactAttributeLoading ||
      (legacyAttributeFallbackPending &&
        ["all", "attribute"].includes(category));
  const effectiveAttributeReadState = legacyAttributeFallbackOwnsInventory
    ? legacyAttributeFallback.queryReadState
    : exactAttributeReadState;
  const effectiveAttributeBrowseStatus = legacyAttributeFallbackOwnsInventory
    ? legacyAttributeFallback.browseStatus
    : exactAttributeBrowseStatus;
  const effectiveAttributeTotalCount = legacyAttributeFallbackOwnsInventory
    ? legacyAttributeFallback.totalCount
    : exactAttributeTotalCount;
  const effectiveHasNextAttributePage = legacyAttributeFallbackOwnsInventory
    ? legacyAttributeFallback.hasNextPage
    : hasNextAttributePage;
  const effectiveAttributeContinuationKey = legacyAttributeFallbackOwnsInventory
    ? legacyAttributeFallback.continuationKey
    : exactAttributeContinuationKey;
  const effectiveIsFetchingNextAttributePage =
    legacyAttributeFallbackOwnsInventory
      ? legacyAttributeFallback.isFetchingNextPage
      : isFetchingNextAttributePage;
  const effectiveNextAttributePageError = legacyAttributeFallbackOwnsInventory
    ? Boolean(
        legacyAttributeFallback.isError ||
          legacyAttributeFallback.isFetchNextPageError,
      )
    : isNextAttributePageError;
  const effectiveFetchNextAttributePage = legacyAttributeFallbackOwnsInventory
    ? legacyAttributeFallback.fetchNextPage
    : fetchNextAttributePage;
  const effectiveRefetchAttributePages = legacyAttributeFallbackOwnsInventory
    ? legacyAttributeFallback.refetch
    : refetchAttributePages;
  const hasSettledExactAttributeError = Boolean(
    !legacyAttributeFallbackOwnsInventory &&
      search.trim() &&
      debouncedSearch === search.trim() &&
      exactAttributeSearchError,
  );
  const hasAttributePageError =
    effectiveNextAttributePageError || hasSettledExactAttributeError;

  useEffect(() => {
    if (!open) {
      autoExactSearchIdentityRef.current = null;
      setSearch("");
      setCategory("all");
      setShowUnavailable(false);
    }
  }, [open]);

  useEffect(() => {
    // The same text can be searched again without closing the picker
    // (foo -> clear/other -> foo). Each settled search gesture owns one
    // bounded automatic continuation; retaining the old identity here made
    // the repeated search look permanently stuck at its cached checkpoint.
    autoExactSearchIdentityRef.current = null;
  }, [search, debouncedSearch, projectId, source]);

  useEffect(() => {
    setVisiblePropertyLimit(PROPERTY_PICKER_RENDER_BATCH_SIZE);
  }, [open, search, category, projectId, source]);

  const usesRetainedAttributePages = shouldUseRetainedAttributePages({
    enabled:
      legacyAttributeFallbackOwnsInventory ||
      (enableExactAttributeLookup && !unifiedCatalogActive),
    source,
    readState: effectiveAttributeReadState,
    attributes: effectiveAttributeProperties,
    browseStatus: effectiveAttributeBrowseStatus,
  });

  const propertiesWithExactAttribute = useMemo(() => {
    // `/tracer/dashboard/metrics/` still carries a bounded compatibility
    // sample of attributes for older consumers.  Once the cursor endpoint is
    // healthy, it is the canonical picker inventory: re-appending the metrics
    // sample makes a continuation look broken because newly fetched keys were
    // already rendered.  Keep the sample only as a degraded-read fallback.
    return mergeRetainedAttributeProperties(
      effectiveCatalogProperties,
      effectiveAttributeProperties,
      {
        canonical: usesRetainedAttributePages,
      },
    );
  }, [
    effectiveCatalogProperties,
    effectiveAttributeProperties,
    usesRetainedAttributePages,
  ]);

  const filtered = useMemo(() => {
    const listed = filterPropertiesForPicker({
      properties: propertiesWithExactAttribute,
      category,
      search,
      hasCategorySidebar,
      catalogSearchMatches:
        searchedCatalogOwnsResults && trimmedSearch
          ? searchedCatalogProperties
          : [],
    });
    // A search's catalog rows can bring back a field the designed picker
    // (and Split by's) lists once ("Session" beside "Session ID"; Model
    // from traces and from spans): the list is read again.
    return designed || splitPicker ? designedPickerProperties(listed) : listed;
  }, [
    propertiesWithExactAttribute,
    category,
    search,
    hasCategorySidebar,
    searchedCatalogOwnsResults,
    searchedCatalogProperties,
    trimmedSearch,
    designed,
    splitPicker,
  ]);

  // The recovered rows belong to the search, not to the selected category.
  // Once the read has run for this settled search, keep counting its cached
  // result while System, Evals or Annotations is selected (the query is
  // disabled there but still returns that result), so the totals do not
  // drop back to the catalog's attribute count on category navigation.
  const searchWideCatalogHasNoAttributes = Boolean(
    (pickerSource === "traces" || pickerSource === "spans") &&
      (source === "traces" || source === "spans") &&
      debouncedCatalogSearch &&
      catalogSearchSettled &&
      allSearchCatalogHasExactCounts &&
      allSearchCatalog.categoryCounts?.custom_attribute === 0,
  );
  const legacyAttributeFallbackCount =
    unifiedCatalogActive &&
    legacyAttributeFallback.isSuccess &&
    (legacyAttributeFallbackOwnsInventory || searchWideCatalogHasNoAttributes)
      ? getLegacyAttributeFallbackCount({
          attributes: legacyAttributeFallback.data,
          totalCount: legacyAttributeFallback.totalCount,
          hasNextPage: legacyAttributeFallback.hasNextPage,
          locallyFiltered: Boolean(propertyFilter),
        })
      : undefined;
  const counts = useMemo(() => {
    // Catalog counts cannot include attributes that only the legacy read
    // found, so count those rows in Attributes and in All.
    const withLegacyAttributes = (c) => {
      if (legacyAttributeFallbackCount === undefined) return c;
      const catalogAttributeCount = c.attribute;
      c.attribute = legacyAttributeFallbackCount;
      c.all = [
        c.all,
        catalogAttributeCount,
        legacyAttributeFallbackCount,
      ].every(Number.isSafeInteger)
        ? c.all - catalogAttributeCount + legacyAttributeFallbackCount
        : null;
      return c;
    };
    // Dataset columns are a complete local inventory. Catalog totals (when
    // supplied) do not describe this picker's client-side text search.
    if (source === "dataset" && !unifiedCatalogActive && search.trim()) {
      const matchingProperties = filterPropertiesForPicker({
        properties: propertiesWithExactAttribute,
        search,
      });
      const localCounts = {
        all: matchingProperties.length,
        system: 0,
        eval: 0,
        annotation: 0,
        attribute: 0,
        dataset: 0,
      };
      for (const property of matchingProperties)
        localCounts[property.category] =
          (localCounts[property.category] || 0) + 1;
      return localCounts;
    }
    const c = { all: propertiesWithExactAttribute.length };
    for (const p of propertiesWithExactAttribute)
      c[p.category] = (c[p.category] || 0) + 1;
    if (effectiveCatalogCategoryCountsExact && effectiveCatalogCategoryCounts) {
      c.all = effectiveCatalogCategoryCounts.all;
      c.system = effectiveCatalogCategoryCounts.system_metric;
      c.eval = effectiveCatalogCategoryCounts.eval_metric;
      c.annotation = effectiveCatalogCategoryCounts.annotation_metric;
      c.attribute = effectiveCatalogCategoryCounts.custom_attribute;
      if (currentCatalogActive) {
        c.system = systemInventoryComplete
          ? filterPropertiesForPicker({
              properties: completeSystemProperties,
              search,
            }).length
          : null;
        // Annotator is a frontend-owned filter, not a persisted label
        // definition. Add it exactly once when it is actually selectable.
        c.annotation += filterPropertiesForPicker({
          properties: properties.filter(
            (property) =>
              property.registryId === ANNOTATOR_FILTER_PROPERTY.registryId,
          ),
          search,
        }).length;
        if (propertyFilter) {
          // An arbitrary caller predicate cannot be applied to unseen pages.
          c.eval = null;
          c.annotation = null;
          c.attribute = null;
        }
        // The Skills fields are the panel's own, listed under All too: All
        // counts the ones the search keeps, as the list shows them.
        const skills = filterPropertiesForPicker({
          properties: properties.filter(
            (property) => property.category === "skills",
          ),
          search,
        }).length;
        if (c.skills !== undefined) c.skills = skills;
        c.all = [c.system, c.eval, c.annotation, c.attribute].every(
          Number.isSafeInteger,
        )
          ? c.system + c.eval + c.annotation + c.attribute + skills
          : null;
      }
      return withLegacyAttributes(c);
    }
    if (unifiedCatalogActive) {
      // A current-catalog page is only a window into the inventory, even
      // when its cursor is exhausted. Missing optional counts stay unknown.
      return withLegacyAttributes({
        all: null,
        system: null,
        eval: null,
        annotation: null,
        attribute: null,
      });
    }
    const exactLookupOwnsAttributeInventory =
      (legacyAttributeFallbackOwnsInventory || enableExactAttributeLookup) &&
      (source === "traces" || source === "spans");
    if (exactLookupOwnsAttributeInventory) {
      const loadedAttributeCount = c.attribute || 0;
      const nonAttributeCount = c.all - loadedAttributeCount;
      if (
        Number.isSafeInteger(effectiveAttributeTotalCount) &&
        effectiveAttributeTotalCount >= 0
      ) {
        c.attribute = effectiveAttributeTotalCount;
        c.all = nonAttributeCount + effectiveAttributeTotalCount;
      } else {
        // A growing loaded-page count looks exact but changes on every scroll.
        // Keep both affected categories explicitly unknown until the backend
        // publishes an invariant total or the retained cursor exhausts.
        c.attribute = null;
        c.all = null;
      }
    }
    return c;
  }, [
    effectiveCatalogCategoryCounts,
    effectiveCatalogCategoryCountsExact,
    enableExactAttributeLookup,
    effectiveAttributeTotalCount,
    legacyAttributeFallbackCount,
    legacyAttributeFallbackOwnsInventory,
    propertiesWithExactAttribute,
    source,
    unifiedCatalogActive,
    currentCatalogActive,
    systemInventoryComplete,
    completeSystemProperties,
    properties,
    propertyFilter,
    search,
  ]);
  // The designed All lists every category at once, its System fields from
  // their own complete read. The catalog's first pages hold mostly System
  // fields, so the evals, annotations and attributes the rail counts would
  // wait for a scroll that reads more pages (the coding hub's All listed
  // 37 of 41). While the pages read hold fewer of them than the counts,
  // the next page is read, a bounded few.
  const allFillPages = useRef(0);
  const catalogRowsListed = properties.filter(
    (property) =>
      ["eval", "annotation", "attribute"].includes(property.category) &&
      !property.catalogSearchFallback,
  ).length;
  const catalogRowsCounted =
    catalogCategoryCountsExact && catalogCategoryCounts
      ? (catalogCategoryCounts.eval_metric || 0) +
        (catalogCategoryCounts.annotation_metric || 0) +
        (catalogCategoryCounts.custom_attribute || 0)
      : 0;
  useEffect(() => {
    if (!open) allFillPages.current = 0;
  }, [open]);
  useEffect(() => {
    if (
      !open ||
      !designed ||
      !currentCatalogActive ||
      category !== "all" ||
      trimmedSearch ||
      !hasNextCatalogPage ||
      isFetchingNextCatalogPage ||
      catalogNextPageError ||
      typeof loadNextCatalogPage !== "function" ||
      catalogRowsListed >= catalogRowsCounted ||
      allFillPages.current >= ALL_FILL_MAX_PAGES
    )
      return;
    allFillPages.current += 1;
    loadNextCatalogPage();
  }, [
    open,
    designed,
    currentCatalogActive,
    category,
    trimmedSearch,
    hasNextCatalogPage,
    isFetchingNextCatalogPage,
    catalogNextPageError,
    loadNextCatalogPage,
    catalogRowsListed,
    catalogRowsCounted,
  ]);
  // The designed rail's totals: the counts read with no search, kept while
  // a search narrows the list.
  const [restingCounts, setRestingCounts] = useState(null);
  useEffect(() => {
    if (designed && !trimmedSearch) setRestingCounts(counts);
  }, [designed, trimmedSearch, counts]);
  const visibleProperties = filtered.slice(0, visiblePropertyLimit);
  const hiddenCount = Math.max(filtered.length - visiblePropertyLimit, 0);
  const displayedPropertyCount =
    unifiedCatalogActive || source === "dataset"
      ? counts[hasCategorySidebar ? category : "all"]
      : search.trim()
        ? Number.isSafeInteger(counts[category])
          ? counts[category]
          : filtered.length
        : counts.all;
  const isCategoryCountLoading = (categoryKey) => {
    if (!unifiedCatalogActive) {
      return (
        ["all", "attribute"].includes(categoryKey) &&
        Boolean(
          effectiveAttributeLoading || effectiveIsFetchingNextAttributePage,
        )
      );
    }
    // Only the search-wide first-page request owns these counts. Loading a
    // category or continuation page cannot recover omitted count metadata.
    if (trimmedSearch) {
      if (unifiedCatalogSearchPending) return true;
      if (
        allSearchCatalog.isLoading ||
        allSearchCatalog.isRemoteCatalogSearchPending
      )
        return true;
    } else if (catalogLoading) {
      return true;
    }
    return Boolean(
      currentCatalogActive &&
        effectiveCatalogCategoryCountsExact &&
        ["all", "system"].includes(categoryKey) &&
        !systemInventoryComplete &&
        !systemCatalog.isError &&
        !systemCatalog.isFetchNextPageError &&
        !systemCatalog.cursorChainStopped &&
        (systemCatalog.isLoading ||
          systemCatalog.isFetching ||
          systemCatalog.hasNextPage),
    );
  };
  const catalogCategoryCanContinue = (
    unifiedCatalogActive
      ? ["all", "system", "eval", "annotation", "attribute"]
      : ["all", "eval", "annotation"]
  ).includes(category);
  const attributeCategoryCanContinue = ["all", "attribute"].includes(category);
  const catalogSearchAlreadyMatched = Boolean(
    search.trim() && filtered.length > 0,
  );
  // An activated catalog owns every category and every matching search page.
  // The compatibility path still keeps attributes on its retained cursor, so
  // unrelated legacy catalog pages stay hidden after a local match.
  const shouldShowCatalogContinuation =
    catalogCategoryCanContinue &&
    (!unifiedCatalogActive || !searchedCatalog.legacyFallbackRequired) &&
    (unifiedCatalogActive || !catalogSearchAlreadyMatched);
  // A successful exact probe stops only that supplemental chain. The retained
  // catalog remains explicitly pageable so sibling substring matches can be
  // discovered without automatically draining it.
  const canLoadNextAttributePage = Boolean(
    effectiveHasNextAttributePage ||
      (!legacyAttributeFallbackOwnsInventory &&
        search.trim() &&
        (hasNextExactAttributePage || hasSettledExactAttributeError)),
  );
  const exactAttributeDiscoveryTerminal = legacyAttributeFallbackOwnsInventory
    ? effectiveAttributeBrowseStatus === "exhausted" ||
      effectiveAttributeReadState === "error"
    : exactAttributeCursorRetryExhausted ||
      exactAttributeBrowseStatus === "exhausted" ||
      exactAttributeReadState === "error" ||
      exactAttributeReadState === "degraded";
  // Under the unified catalog the retained-key lookup stays idle, so its
  // own end never comes: offer the manual exact-attribute fallback once
  // the catalog's settled search (no page left, no read in flight, not
  // deferred to the legacy read) finds no matching properties.
  const unifiedCatalogSearchExhausted = Boolean(
    unifiedCatalogActive &&
      trimmedSearch &&
      filtered.length === 0 &&
      searchedCatalogOwnsResults &&
      !unifiedCatalogSearchLoading &&
      !searchedCatalog.hasNextPage &&
      !searchedCatalog.isFetching &&
      !searchedCatalog.isError &&
      !legacyAttributeFallbackActive,
  );
  const manualAttributeProperty = useMemo(
    () =>
      (debouncedSearch === search.trim() && !effectiveAttributeLoading) ||
      unifiedCatalogSearchExhausted
        ? buildManualAttributeProperty({
            search,
            category,
            properties: propertiesWithExactAttribute,
            // Do not guess that an unseen retained key is text while the
            // cursor still has older typed pages. A manual future-key entry is
            // offered only after the frozen retained catalog is exhausted.
            enabled:
              enableExactAttributeLookup &&
              filtered.length === 0 &&
              ((exactAttributeDiscoveryTerminal &&
                !effectiveHasNextAttributePage) ||
                unifiedCatalogSearchExhausted),
            hasCategorySidebar,
          })
        : null,
    [
      category,
      debouncedSearch,
      enableExactAttributeLookup,
      exactAttributeDiscoveryTerminal,
      effectiveAttributeLoading,
      effectiveHasNextAttributePage,
      filtered.length,
      hasCategorySidebar,
      propertiesWithExactAttribute,
      search,
      unifiedCatalogSearchExhausted,
    ],
  );
  // The caller's typed property, offered like Tracing's exact attribute: only
  // for a search that names one and that no listed property already is.
  const typedProperty = useMemo(() => {
    if (!customProperty || manualAttributeProperty || !trimmedSearch)
      return null;
    const property = customProperty.fromSearch(trimmedSearch);
    if (!property) return null;
    return properties.some((listed) => listed.id === property.id)
      ? null
      : property;
  }, [customProperty, manualAttributeProperty, trimmedSearch, properties]);

  const paperWidth = hasCategorySidebar ? 480 : 320;
  const loadNextAttributePage = useSingleFlightPageRequest({
    identity: JSON.stringify([
      legacyAttributeFallbackOwnsInventory ? "legacy" : "retained",
      projectId || (allowWorkspaceScope ? "workspace" : ""),
      source,
      debouncedSearch,
    ]),
    enabled: canLoadNextAttributePage && !effectiveIsFetchingNextAttributePage,
    request: effectiveFetchNextAttributePage,
  });
  const loadNextExactAttributePage = useSingleFlightPageRequest({
    identity: JSON.stringify(["exact", projectId, source, debouncedSearch]),
    enabled:
      (hasNextExactAttributePage || hasSettledExactAttributeError) &&
      !isFetchingExactSearch &&
      !isFetchingNextExactPage,
    request: fetchNextExactAttributePage,
  });
  const loadNextVisibleAttributePage =
    !legacyAttributeFallbackOwnsInventory &&
    search.trim() &&
    (hasNextExactAttributePage || hasSettledExactAttributeError)
      ? loadNextExactAttributePage
      : loadNextAttributePage;
  const attributePageAvailable =
    attributeCategoryCanContinue && canLoadNextAttributePage;
  const catalogPageAvailable =
    shouldShowCatalogContinuation &&
    !unifiedCatalogSearchPending &&
    effectiveHasNextCatalogPage;
  const isFetchingVisibleAttributePage = Boolean(
    attributeCategoryCanContinue &&
      (effectiveIsFetchingNextAttributePage ||
        (!legacyAttributeFallbackOwnsInventory && isFetchingNextExactPage)),
  );
  useEffect(() => {
    const settledSearch = search.trim();
    if (
      !open ||
      legacyAttributeFallbackOwnsInventory ||
      !settledSearch ||
      debouncedSearch !== settledSearch ||
      exactAttributeSearchMatched ||
      filtered.length > 0 ||
      !hasNextExactAttributePage ||
      isFetchingExactSearch ||
      isFetchingNextExactPage ||
      hasAttributePageError ||
      exactAttributeCursorRetryExhausted ||
      typeof fetchNextExactAttributePage !== "function"
    ) {
      return;
    }
    const identity = JSON.stringify([projectId, source, debouncedSearch]);
    if (autoExactSearchIdentityRef.current === identity) return;
    autoExactSearchIdentityRef.current = identity;
    // One bounded automatic continuation makes an empty checkpoint feel like
    // one search instead of requiring a scroll. Later pages are advanced by
    // the list-end sentinel through the same single-flight request.
    void loadNextExactAttributePage();
  }, [
    debouncedSearch,
    exactAttributeSearchMatched,
    fetchNextExactAttributePage,
    filtered.length,
    hasNextExactAttributePage,
    isFetchingExactSearch,
    isFetchingNextExactPage,
    hasAttributePageError,
    loadNextExactAttributePage,
    legacyAttributeFallbackOwnsInventory,
    open,
    projectId,
    search,
    source,
    exactAttributeCursorRetryExhausted,
  ]);
  const revealNextPropertyBatch = useCallback(() => {
    setVisiblePropertyLimit((current) =>
      Math.min(current + PROPERTY_PICKER_RENDER_BATCH_SIZE, filtered.length),
    );
  }, [filtered.length]);
  const handlePropertyScroll = useCallback(
    (event) => {
      const { scrollTop, clientHeight, scrollHeight } = event.currentTarget;
      const isNearBottom =
        scrollHeight - scrollTop - clientHeight <=
        PROPERTY_PICKER_PREFETCH_MARGIN_PX;
      // Reveal rows already retained in memory. Once those rows are visible,
      // the end sentinel owns server-cursor advancement through the same
      // single-flight request path used by every picker surface.
      if (isNearBottom && hiddenCount > 0) revealNextPropertyBatch();
    },
    [hiddenCount, revealNextPropertyBatch],
  );

  // A pick closes the picker and starts the next open on All, unsearched.
  const finishPick = () => {
    setSearch("");
    setCategory("all");
    onClose();
  };
  const chooseProperty = (prop) => {
    // The Popper unmounts this row; keep focus on its trigger.
    anchorEl?.focus?.();
    onSelect(prop);
    finishPick();
  };
  const chooseLeading = (select) => {
    anchorEl?.focus?.();
    select();
    finishPick();
  };
  // Split by's own rows: a pinned None, then (unsearched, on All) the
  // suggested properties, which the lists below then leave out.
  const splitNone = Boolean(splitMode?.onNone);
  const splitSuggestions =
    splitMode && !trimmedSearch && category === "all"
      ? splitMode.suggestions ?? []
      : [];
  const suggestedIds = new Set(splitSuggestions.map((item) => item.id));
  const listedProperties = suggestedIds.size
    ? visibleProperties.filter((prop) => !suggestedIds.has(prop.id))
    : visibleProperties;
  const groupRows = Boolean(
    splitMode && hasCategorySidebar && category === "all",
  );
  const unavailableShown =
    splitMode && showUnavailable
      ? filterPropertiesForPicker({
          properties: (splitMode.unavailable ?? []).map(
            (item) => item.property,
          ),
          category,
          search,
          hasCategorySidebar,
        })
      : [];
  const unavailableReason = new Map(
    (splitMode?.unavailable ?? []).map((item) => [item.property, item.reason]),
  );
  // Every row the keys can reach, in the order they show.
  const navItems = [
    ...(splitNone
      ? [{ key: "none", select: () => chooseLeading(splitMode.onNone) }]
      : []),
    ...splitSuggestions.map((item) => ({
      key: `suggested:${item.id}`,
      select: () => chooseLeading(item.onSelect),
    })),
    ...listedProperties.map((prop, idx) => ({
      key: `property:${prop.category}:${prop.id}:${idx}`,
      select: () => chooseProperty(prop),
    })),
    ...(manualAttributeProperty
      ? [
          {
            key: "manual",
            select: () => {
              onSelect(manualAttributeProperty);
              finishPick();
            },
          },
        ]
      : []),
    ...(typedProperty
      ? [{ key: "typed", select: () => chooseProperty(typedProperty) }]
      : []),
  ];
  const highlighted = navItems[highlight]?.key;
  // Typing points at the first match (after Split by's None); browsing
  // points at nothing until an arrow key is pressed.
  const firstMatch = splitNone ? 1 : 0;
  useEffect(() => {
    setHighlight(trimmedSearch ? firstMatch : -1);
  }, [trimmedSearch, category, open, firstMatch]);
  useEffect(() => {
    if (highlight < 0) return;
    propertyOptionsListRef.current
      ?.querySelector?.('[data-highlighted="true"]')
      ?.scrollIntoView?.({ block: "nearest" });
  }, [highlight]);
  const handleSearchKeyDown = (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!navItems.length) return;
      const step = event.key === "ArrowDown" ? 1 : -1;
      setHighlight((current) =>
        Math.min(navItems.length - 1, Math.max(0, current + step)),
      );
      return;
    }
    if (event.key === "Enter") {
      const item = navItems[highlight];
      if (!item) return;
      event.preventDefault();
      item.select();
      return;
    }
    if (event.key === "Escape") {
      // Close this picker only, not the panel it opened from.
      event.preventDefault();
      event.stopPropagation();
      onClose();
    }
  };
  // A row's look while the keys point at it or it is the current split.
  const rowState = (key, selected = false) => ({
    props: {
      "data-highlighted": highlighted === key ? "true" : undefined,
      // Split by's rows are options of one list; the filter's are buttons.
      "aria-selected": splitMode ? selected : undefined,
    },
    sx: {
      ...(selected && { bgcolor: "action.selected" }),
      ...(highlighted === key && !selected && { bgcolor: "action.hover" }),
    },
  });
  const noneState = rowState("none", !splitMode?.selectedId);
  const manualState = rowState("manual");
  const typedState = rowState("typed");
  // Split by counts only while searching; its rail shows no totals, since
  // the catalog's totals count properties it can't use.
  // The resting totals stand in once every one is read; a search started
  // before then shows the search's own, never a frozen loading mark.
  const restingRead =
    Boolean(restingCounts) &&
    Object.values(restingCounts).every((count) => count !== null);
  const railCounts = splitMode
    ? {}
    : designed && restingRead
      ? restingCounts
      : counts;
  // A rail entry's number: a count, or its loading or unavailable mark. The
  // designed rail shows none for an empty category.
  const railCountShown = (key) =>
    railCounts[key] === null ||
    (Number.isSafeInteger(railCounts[key]) &&
      !(designed && railCounts[key] === 0));
  // Split by's rail is a list of tabs, as the design draws it; elsewhere each
  // category is a toggle button.
  const railTabs = Boolean(splitMode);
  const showResultCount =
    Number.isSafeInteger(displayedPropertyCount) &&
    (!splitMode || Boolean(trimmedSearch));
  const shownName = (prop) =>
    splitMode?.formatName ? splitMode.formatName(prop.name) : prop.name;
  const groupLabel = (key) =>
    categories.find((cat) => cat.key === key)?.label ?? key;
  const groupHeader = (label, extra) => (
    <Typography
      component="div"
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.5,
        px: 1.5,
        pt: 1,
        pb: 0.25,
        typography: "s3",
        fontWeight: 500,
        color: "text.tertiary",
      }}
    >
      {label}
      {extra}
    </Typography>
  );

  return (
    <Popper
      open={open}
      anchorEl={anchorEl}
      placement="bottom-start"
      sx={{ zIndex: 1400 }}
    >
      <ClickAwayListener onClickAway={onClose}>
        <Paper
          elevation={8}
          // Esc anywhere in the picker (on the category rail too) closes
          // this picker only, never the panel it opened from.
          onKeyDown={(event) => {
            if (event.key !== "Escape" || event.defaultPrevented) return;
            event.preventDefault();
            event.stopPropagation();
            onClose();
          }}
          sx={{
            width: paperWidth,
            // A phone narrower than the picker gets it at the screen's width,
            // with the property list giving way to the sidebar.
            maxWidth: "calc(100vw - 24px)",
            maxHeight: 380,
            display: "flex",
            flexDirection: "column",
          }}
        >
          <Box sx={{ p: 1.5 }}>
            {/* Split by's lines on what it affects, as each toolbar menu
                opens with one. */}
            {(splitMode?.caption ?? []).map((line) => (
              <Typography
                key={line}
                sx={{ mb: 0.75, fontSize: 11, color: "text.secondary" }}
              >
                {line}
              </Typography>
            ))}
            <TextField
              size="small"
              fullWidth
              placeholder="Search properties..."
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              onKeyDown={handleSearchKeyDown}
              autoFocus
              InputProps={{
                startAdornment: (
                  <InputAdornment position="start">
                    <Iconify
                      icon="solar:magnifier-linear"
                      width={14}
                      sx={{ color: "text.disabled" }}
                    />
                  </InputAdornment>
                ),
                endAdornment: showResultCount && (
                  <InputAdornment position="end">
                    <Typography
                      variant="caption"
                      aria-label="Property search result count"
                      sx={{ color: "text.disabled", fontSize: 11 }}
                    >
                      {displayedPropertyCount}
                    </Typography>
                  </InputAdornment>
                ),
                sx: { fontSize: 11 },
              }}
            />
            {(enableExactAttributeLookup || legacyAttributeFallbackActive) &&
              search.trim() &&
              debouncedSearch === search.trim() &&
              effectiveAttributeReadState !== "complete" && (
                <Typography
                  role="status"
                  sx={{ mt: 0.75, fontSize: 11, color: "warning.main" }}
                >
                  {getAttributeLookupMessage(effectiveAttributeReadState)}
                </Typography>
              )}
            {hasSettledExactAttributeError && (
              <Box
                role="status"
                sx={{ mt: 0.75, display: "flex", alignItems: "center", gap: 1 }}
              >
                <Typography sx={{ fontSize: 11, color: "warning.main" }}>
                  Exact attribute search could not be completed. Retained
                  matches remain available.
                </Typography>
                <Button
                  size="small"
                  onClick={loadNextExactAttributePage}
                  disabled={isFetchingNextExactPage}
                  sx={{ p: 0, minWidth: 0, whiteSpace: "nowrap" }}
                >
                  Retry exact attribute search
                </Button>
              </Box>
            )}
            {!search.trim() &&
              (enableExactAttributeLookup || legacyAttributeFallbackActive) &&
              (source === "traces" || source === "spans") &&
              effectiveAttributeReadState !== "complete" &&
              !effectiveAttributeLoading && (
                <Typography
                  role="status"
                  sx={{ mt: 0.75, fontSize: 11, color: "warning.main" }}
                >
                  {getAttributeLookupMessage(effectiveAttributeReadState)}
                </Typography>
              )}
            {effectiveCatalogError && (
              <Typography
                role="status"
                sx={{ mt: 0.75, fontSize: 11, color: "warning.main" }}
              >
                {(!searchedCatalogOwnsResults && catalogErrorText) ||
                  getQueryReadMessage("error")}
              </Typography>
            )}
            {effectiveCatalogError &&
              !searchedCatalogOwnsResults &&
              onCatalogRetry && (
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  data-catalog-retry
                  onClick={() => onCatalogRetry()}
                  startIcon={<Iconify icon="solar:refresh-linear" width={13} />}
                  sx={{ mt: 0.75, alignSelf: "flex-start" }}
                >
                  Retry
                </Button>
              )}
            {(enableExactAttributeLookup || legacyAttributeFallbackActive) &&
              (source === "traces" || source === "spans") &&
              effectiveAttributeReadState !== "complete" &&
              !hasAttributePageError &&
              !exactAttributeCursorRetryExhausted &&
              !effectiveAttributeLoading && (
                <Button
                  size="small"
                  onClick={() => effectiveRefetchAttributePages?.()}
                  sx={{ mt: 0.5, px: 0, minWidth: 0 }}
                >
                  Retry attribute suggestions
                </Button>
              )}
          </Box>
          <Divider />
          <Box sx={{ display: "flex", flex: 1, overflow: "hidden" }}>
            {hasCategorySidebar && (
              <Box
                role={railTabs ? "tablist" : undefined}
                aria-label={railTabs ? "Property categories" : undefined}
                aria-orientation={railTabs ? "vertical" : undefined}
                sx={{
                  width: 130,
                  borderRight: "1px solid",
                  borderColor: "divider",
                  overflow: "auto",
                  py: 0.5,
                }}
              >
                {categories.map((cat) => (
                  <Box
                    key={cat.key}
                    // Tab steps through the rail from the search field, and
                    // Enter or Space picks a category: a tab of Split by's
                    // rail, elsewhere a button pressed while its category is
                    // the one listed. Its name carries the count the rail
                    // shows.
                    role={railTabs ? "tab" : "button"}
                    tabIndex={0}
                    aria-selected={railTabs ? category === cat.key : undefined}
                    aria-pressed={railTabs ? undefined : category === cat.key}
                    aria-label={categoryEntryName(
                      cat.label,
                      railCounts[cat.key],
                      isCategoryCountLoading(cat.key),
                    )}
                    onClick={() => setCategory(cat.key)}
                    onKeyDown={clickOnActivationKey}
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      gap: 0.75,
                      px: 1.25,
                      py: 0.5,
                      cursor: "pointer",
                      borderRadius: 1,
                      mx: 0.5,
                      bgcolor:
                        category === cat.key
                          ? "action.selected"
                          : "transparent",
                      "&:hover": {
                        bgcolor:
                          category === cat.key
                            ? "action.selected"
                            : "action.hover",
                      },
                    }}
                  >
                    <Iconify
                      icon={cat.icon}
                      width={13}
                      sx={{
                        color:
                          category === cat.key
                            ? "primary.main"
                            : "text.secondary",
                      }}
                    />
                    <Typography
                      sx={{
                        fontSize: 11,
                        fontWeight: category === cat.key ? 600 : 400,
                        color:
                          category === cat.key
                            ? "text.primary"
                            : "text.secondary",
                        flex: 1,
                      }}
                    >
                      {cat.label}
                    </Typography>
                    {railCountShown(cat.key) && (
                      <Typography
                        aria-label={
                          railCounts[cat.key] === null
                            ? `${cat.label} property count ${isCategoryCountLoading(cat.key) ? "loading" : "unavailable"}`
                            : `${cat.label} property count`
                        }
                        title={
                          railCounts[cat.key] === null
                            ? isCategoryCountLoading(cat.key)
                              ? "Loading exact count"
                              : "Exact count unavailable"
                            : undefined
                        }
                        sx={{ fontSize: 11, color: "text.disabled" }}
                      >
                        {railCounts[cat.key] === null
                          ? isCategoryCountLoading(cat.key)
                            ? "…"
                            : "—"
                          : railCounts[cat.key]}
                      </Typography>
                    )}
                  </Box>
                ))}
              </Box>
            )}
            <Box
              ref={propertyOptionsListRef}
              data-filter-property-options-list
              onScroll={handlePropertyScroll}
              role={splitMode ? "listbox" : undefined}
              aria-label={splitMode ? "Split by property" : undefined}
              sx={{ flex: 1, minWidth: 0, overflow: "auto", maxHeight: 280 }}
            >
              {splitNone && (
                <Box
                  role="option"
                  data-split-option="none"
                  onClick={() => chooseLeading(splitMode.onNone)}
                  {...noneState.props}
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 1,
                    px: 1.5,
                    py: 0.75,
                    cursor: "pointer",
                    "&:hover": { bgcolor: "action.hover" },
                    ...noneState.sx,
                  }}
                >
                  <Iconify
                    icon="solar:close-linear"
                    width={13}
                    sx={{ color: "text.secondary", flexShrink: 0 }}
                  />
                  <Typography sx={{ fontSize: 11, flex: 1 }}>None</Typography>
                </Box>
              )}
              {splitSuggestions.length > 0 && (
                <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }}>
                  {groupHeader(
                    "Suggested",
                    splitMode.suggestionsTip && (
                      <Tooltip title={splitMode.suggestionsTip} arrow>
                        <Box
                          component="span"
                          tabIndex={0}
                          aria-label={splitMode.suggestionsTip}
                          sx={{ display: "inline-flex" }}
                        >
                          <Iconify icon="solar:info-circle-linear" width={11} />
                        </Box>
                      </Tooltip>
                    ),
                  )}
                  {splitSuggestions.map((item) => {
                    const key = `suggested:${item.id}`;
                    const state = rowState(
                      key,
                      splitMode.selectedId === item.id,
                    );
                    return (
                      <Box
                        key={key}
                        role="option"
                        data-split-option={item.id}
                        title={item.tip}
                        onClick={() => chooseLeading(item.onSelect)}
                        {...state.props}
                        sx={{
                          display: "flex",
                          alignItems: "center",
                          gap: 1,
                          px: 1.5,
                          py: 0.75,
                          cursor: "pointer",
                          "&:hover": { bgcolor: "action.hover" },
                          ...state.sx,
                        }}
                      >
                        <Typography noWrap sx={{ fontSize: 11, flex: 1 }}>
                          {item.label}
                        </Typography>
                        {item.chip && (
                          <Box
                            component="span"
                            aria-label={item.chipLabel}
                            sx={{
                              flexShrink: 0,
                              px: 0.75,
                              borderRadius: "4px",
                              typography: "s3",
                              fontWeight: 500,
                              fontVariantNumeric: "tabular-nums",
                              bgcolor: item.top
                                ? "status.danger.bg"
                                : "action.hover",
                              color: item.top
                                ? "status.danger.fg"
                                : "text.secondary",
                            }}
                          >
                            {item.chip}
                          </Box>
                        )}
                      </Box>
                    );
                  })}
                </Box>
              )}
              {filtered.length === 0 &&
                !manualAttributeProperty &&
                !typedProperty &&
                !canLoadNextAttributePage &&
                !effectiveAttributeLoading &&
                !unifiedCatalogSearchLoading &&
                !(effectiveCatalogError && catalogErrorText) &&
                (catalogPending ? (
                  <Typography
                    role="status"
                    sx={{
                      p: 2,
                      textAlign: "center",
                      fontSize: 11,
                      color: "text.secondary",
                    }}
                  >
                    Loading properties…
                  </Typography>
                ) : (
                  <Typography
                    sx={{
                      p: 2,
                      textAlign: "center",
                      fontSize: 11,
                      color: "text.disabled",
                    }}
                  >
                    No properties found
                  </Typography>
                ))}
              {filtered.length === 0 &&
                !manualAttributeProperty &&
                canLoadNextAttributePage &&
                !effectiveAttributeLoading &&
                !unifiedCatalogSearchLoading &&
                !effectiveIsFetchingNextAttributePage && (
                  <Typography
                    role="status"
                    sx={{
                      p: 2,
                      textAlign: "center",
                      fontSize: 11,
                      color: "text.secondary",
                    }}
                  >
                    No matching attribute found yet. Older attributes load
                    automatically at the end of this list.
                  </Typography>
                )}
              {filtered.length === 0 &&
                (effectiveAttributeLoading || unifiedCatalogSearchLoading) &&
                !effectiveIsFetchingNextAttributePage && (
                  <Box
                    role="status"
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "center",
                      gap: 0.75,
                      py: 2,
                    }}
                  >
                    <CircularProgress size={16} />
                    <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
                      {trimmedSearch
                        ? "Searching property catalog…"
                        : "Loading properties…"}
                    </Typography>
                  </Box>
                )}
              {filtered.length > 0 &&
                trimmedSearch &&
                unifiedCatalogSearchLoading && (
                  <Box
                    role="status"
                    aria-label="Searching property catalog"
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      gap: 0.75,
                      px: 1.5,
                      py: 0.75,
                      color: "text.secondary",
                    }}
                  >
                    <CircularProgress size={14} />
                    <Typography sx={{ fontSize: 11 }}>
                      Searching property catalog…
                    </Typography>
                  </Box>
                )}
              {listedProperties.map((prop, idx) => {
                const key = `property:${prop.category}:${prop.id}:${idx}`;
                const state = rowState(key, splitMode?.selectedId === prop.id);
                const name = shownName(prop);
                // Split by groups All under one header per category, so
                // its rows drop the category and output-type chips.
                const firstOfGroup =
                  idx === 0 ||
                  listedProperties[idx - 1].category !== prop.category;
                const header =
                  groupRows && firstOfGroup
                    ? groupHeader(groupLabel(prop.category))
                    : null;
                return (
                  <React.Fragment key={`${prop.category}:${prop.id}:${idx}`}>
                    {header}
                    <Box
                      data-filter-property-option={prop.id}
                      data-filter-property-category={prop.category}
                      data-filter-property-label={prop.name}
                      role={splitMode ? "option" : "button"}
                      tabIndex={0}
                      title={name !== prop.name ? prop.name : undefined}
                      onClick={() => chooseProperty(prop)}
                      onKeyDown={clickOnActivationKey}
                      {...state.props}
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        gap: 1,
                        px: 1.5,
                        py: 0.6,
                        cursor: "pointer",
                        contentVisibility: "auto",
                        containIntrinsicSize: "28px",
                        "&:hover": { bgcolor: "action.hover" },
                        ...state.sx,
                      }}
                    >
                      <OverflowText
                        text={name}
                        sx={{ fontSize: 11, flex: 1, maxWidth: 250 }}
                      />
                      {prop.outputType &&
                        !groupRows &&
                        (!designed || prop.category === "eval") && (
                          <Chip
                            size="small"
                            variant="outlined"
                            label={outputChipLabel(prop.outputType, designed)}
                            sx={{ flexShrink: 0 }}
                          />
                        )}
                      {hasCategorySidebar && prop.category && !groupRows && (
                        <Chip
                          size="small"
                          variant="outlined"
                          label={
                            designed
                              ? kindChipLabel(prop.category)
                              : prop.category
                          }
                          sx={{
                            flexShrink: 0,
                          }}
                        />
                      )}
                    </Box>
                  </React.Fragment>
                );
              })}
              {unavailableShown.length > 0 && (
                <Box data-split-unavailable>
                  {groupHeader("Can’t split")}
                  {unavailableShown.map((prop, idx) => (
                    <Box
                      key={`${prop.category}:${prop.id}:${idx}`}
                      role="option"
                      aria-disabled="true"
                      aria-selected={false}
                      title={unavailableReason.get(prop) || undefined}
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        gap: 1,
                        px: 1.5,
                        py: 0.6,
                        cursor: "default",
                        color: "text.disabled",
                      }}
                    >
                      <OverflowText
                        text={shownName(prop)}
                        sx={{ fontSize: 11, flex: 1, maxWidth: 250 }}
                      />
                    </Box>
                  ))}
                </Box>
              )}
              {manualAttributeProperty && (
                <Box
                  data-filter-property-option={manualAttributeProperty.id}
                  data-filter-property-manual-exact
                  onClick={() => {
                    onSelect(manualAttributeProperty);
                    finishPick();
                  }}
                  {...manualState.props}
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 1,
                    px: 1.5,
                    py: 0.75,
                    cursor: "pointer",
                    borderTop: filtered.length > 0 ? "1px solid" : "none",
                    borderColor: "divider",
                    "&:hover": { bgcolor: "action.hover" },
                    ...manualState.sx,
                  }}
                >
                  <Iconify
                    icon="solar:add-circle-linear"
                    width={14}
                    sx={{ color: "primary.main", flexShrink: 0 }}
                  />
                  <Typography noWrap sx={{ fontSize: 11, flex: 1 }}>
                    Use exact attribute:{" "}
                    <strong>{manualAttributeProperty.id}</strong>
                  </Typography>
                  <Chip
                    size="small"
                    variant="outlined"
                    label="text"
                    sx={{ flexShrink: 0 }}
                  />
                </Box>
              )}
              {typedProperty && (
                <Box
                  data-filter-property-option={typedProperty.id}
                  data-filter-property-typed
                  role="button"
                  tabIndex={0}
                  onClick={() => chooseProperty(typedProperty)}
                  onKeyDown={clickOnActivationKey}
                  {...typedState.props}
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 1,
                    px: 1.5,
                    py: 0.75,
                    cursor: "pointer",
                    borderTop: filtered.length > 0 ? "1px solid" : "none",
                    borderColor: "divider",
                    "&:hover": { bgcolor: "action.hover" },
                    ...typedState.sx,
                  }}
                >
                  <Iconify
                    icon="solar:add-circle-linear"
                    width={14}
                    sx={{ color: "primary.main", flexShrink: 0 }}
                  />
                  <Typography noWrap sx={{ fontSize: 11, flex: 1 }}>
                    {customProperty.label}: <strong>{trimmedSearch}</strong>
                  </Typography>
                  <Chip
                    size="small"
                    variant="outlined"
                    label={
                      typedProperty.type === "string" ? "text" : typedProperty.type
                    }
                    sx={{ flexShrink: 0 }}
                  />
                </Box>
              )}
              {hasAttributePageError && !isFetchingNextAttributePage && (
                <Typography
                  role="status"
                  sx={{
                    px: 1.5,
                    pt: 0.75,
                    fontSize: 11,
                    color: "warning.main",
                  }}
                >
                  More attributes could not be loaded. Please retry.
                </Typography>
              )}
              {hiddenCount === 0 && (
                <PropertyPickerPaginationControl
                  resetKey={JSON.stringify([
                    projectId || "workspace",
                    source || "",
                    category,
                    debouncedSearch,
                  ])}
                  // A missing exact key may publish many bounded checkpoints.
                  // Advance only once per real viewport-entry gesture while
                  // searching instead of draining the retained window merely
                  // because an empty sentinel remains visible.
                  autoAdvanceWhileVisible={!search.trim()}
                  scrollRootRef={propertyOptionsListRef}
                  attributePageAvailable={attributePageAvailable}
                  attributeContinuationKey={effectiveAttributeContinuationKey}
                  isFetchingAttributePage={isFetchingVisibleAttributePage}
                  attributePageError={hasAttributePageError}
                  onLoadMoreAttributes={loadNextVisibleAttributePage}
                  catalogPageAvailable={catalogPageAvailable}
                  catalogContinuationKey={effectiveCatalogContinuationKey}
                  isFetchingCatalogPage={
                    shouldShowCatalogContinuation &&
                    effectiveIsFetchingNextCatalogPage
                  }
                  catalogPageError={effectiveCatalogNextPageError}
                  onLoadMoreCatalog={effectiveLoadNextCatalogPage}
                />
              )}
              {splitMode?.unavailable?.length > 0 && (
                <Box
                  sx={{
                    position: "sticky",
                    bottom: 0,
                    px: 1.5,
                    py: 0.5,
                    borderTop: "1px solid",
                    borderColor: "divider",
                    bgcolor: "background.paper",
                  }}
                >
                  <Button
                    size="small"
                    aria-expanded={showUnavailable}
                    onMouseDown={(event) => event.preventDefault()}
                    onClick={() => setShowUnavailable((shown) => !shown)}
                    sx={{ px: 0, minWidth: 0 }}
                  >
                    {/* The count once the catalog is read whole: while
                        pages remain it would grow as they load. */}
                    {showUnavailable
                      ? "Show less"
                      : hasNextCatalogPage || catalogLoading
                        ? "Show more"
                        : `Show ${splitMode.unavailable.length} more`}
                  </Button>
                </Box>
              )}
            </Box>
          </Box>
        </Paper>
      </ClickAwayListener>
    </Popper>
  );
}

// ---------------------------------------------------------------------------
// ValuePicker — checkbox multi-select dropdown
// ---------------------------------------------------------------------------
// Session ids and users use the same retained dashboard cursor as every other
// system dimension. First/last message vocabularies have no current-table
// index that can prove an exhaustive interactive browse, so those fields stay
// honest free-text inputs instead of calling the legacy capped 9.5s endpoint.
const SESSION_FREE_TEXT_FIELDS = new Set(["first_message", "last_message"]);

const FREE_TEXT_NO_OPTIONS_TEXT =
  "No retained values found — type to search, or add an exact value";

// A search that matches no listed value, on a field with no "Specify" row.
const NO_MATCH_TEXT = "No values match this search.";

// Copy for the closed Skills lists (allowCustomValue: false). They hold
// recorded values only, so nothing here offers an exact value. The per-field
// texts are keyed by the runtime values field.
const SKILL_LIST_EMPTY_TEXT = Object.freeze({
  "skill.name": "No skills were loaded in this time range.",
  "skill.version_id": "No versions were loaded in this time range.",
  "skill.file": "This skill read no files in this time range.",
});
const SKILL_LIST_NO_MATCH_TEXT = Object.freeze({
  "skill.name": "No skills match this search.",
  "skill.version_id": "No versions match this search.",
  "skill.file": "No files match this search.",
});
const SKILL_PICKER_COPY = Object.freeze({
  empty: SKILL_LIST_EMPTY_TEXT,
  emptyFallback: "Nothing to list in this time range.",
  noMatch: SKILL_LIST_NO_MATCH_TEXT,
  notStarted: "Nothing in this time range has happened yet.",
  unavailable: "This list couldn't be loaded. Please retry.",
  triggerUnavailable: "Couldn't load values",
});

// Retain one extra code unit so the picker can report a clear limit error
// instead of silently truncating oversized pasted values. The stored state and
// every outbound search remain bounded even for an arbitrarily large paste.
const boundExactValueSearchInput = (value, maxUtf8Bytes) =>
  String(value ?? "").slice(0, maxUtf8Bytes + 1);

const pickerValueKey = (value, storageType) =>
  getPickerValueIdentity(value, storageType);

// The arrow keys move through a value picker's rows, from its search field
// too; Enter or Space then picks the row in focus.
function moveValueFocus(event) {
  const rows = [
    ...event.currentTarget.querySelectorAll("[data-filter-value-option]"),
  ];
  if (!rows.length) return;
  event.preventDefault();
  const at = rows.indexOf(document.activeElement);
  const step = event.key === "ArrowDown" ? 1 : -1;
  let next = at + step;
  if (at < 0) next = step > 0 ? 0 : rows.length - 1;
  rows[Math.min(rows.length - 1, Math.max(0, next))].focus();
}

// A one-line label (a field name, a value) that names itself in full on hover,
// only when the line cuts it off (the shared OverflowTooltip measures on hover).
// Long ids have no spaces, so the tooltip may break them anywhere.
function OverflowText({ text, sx }) {
  return (
    <OverflowTooltip
      title={
        <Box component="span" sx={{ wordBreak: "break-all" }}>
          {text}
        </Box>
      }
    >
      <Typography noWrap sx={sx}>
        {text}
      </Typography>
    </OverflowTooltip>
  );
}
OverflowText.propTypes = {
  text: PropTypes.string,
  sx: PropTypes.object,
};

function ValuePicker({
  propertyId,
  propertyCategory,
  projectId,
  value = [],
  valueTypes = [],
  onChange,
  source = "traces",
  property,
  singleSelect = false,
  // Skills pickers only: the one skill whose files File read lists, and the
  // `{from, to}` range their values are read for.
  fileSkillId = null,
  skillValueRange,
}) {
  const [anchorEl, setAnchorEl] = useState(null);
  // Whether the list has been opened, so its values asked for: until then
  // an empty list is not yet read, never "no values".
  const [valuesAsked, setValuesAsked] = useState(false);
  useEffect(() => {
    if (anchorEl) setValuesAsked(true);
  }, [anchorEl]);
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebounce(search, FILTER_VALUE_SEARCH_DEBOUNCE_MS);
  const valueOptionsListRef = useRef(null);
  // Server-listed picker values are matched verbatim by the backend (no
  // trimming), so preserve leading/trailing and whitespace-only values across
  // all picker fields instead of trimming them to a non-matching string.
  const preserveValueWhitespace = true;

  // A property that answers its own value search (the screen reads the
  // options from its own API): the settled search text goes to
  // `onValueSearch`, and the answer comes back as `choices`, shown as
  // returned, with `valuesLoading` while it is on its way. When the screen's
  // read fails (`valuesFailed`) the list shows the same read message as any
  // other, with Retry through `onValuesRetry`.
  const searchesOwnValues = typeof property?.onValueSearch === "function";
  // If the property declares its own static choices (e.g. the Project filter
  // on the cross-project user-detail page), use them directly. Skips both
  // the dashboard lookup and the session fallback — useful when the field is
  // not indexed by the dashboard metrics pipeline or when options are known
  // client-side.
  const hasStaticChoices =
    propertyCategory !== "annotation" &&
    (searchesOwnValues ||
      (Array.isArray(property?.choices) && property.choices.length > 0));
  // Words for an empty value list, when the property gives its own. A
  // property's `choiceLabels` ({ value: label }) name a selected value its
  // options leave out, such as one a search did not return.
  const noValuesText =
    typeof property?.noValuesText === "string" ? property.noValuesText : "";
  // Skills fields (SKILL-TRACES §7.1) read their values from the runtime
  // filter-values read (endpoint 5), never the dashboard catalog.
  const runtimeValuesField =
    property?.apiColType === SKILL_COL_TYPE && !hasStaticChoices
      ? property?.runtimeValues || null
      : null;
  const isSkillField = property?.apiColType === SKILL_COL_TYPE;
  const [skillValues, setSkillValues] = useState(null);

  const metricType = (() => {
    if (propertyCategory === "system") return "system_metric";
    if (propertyCategory === "eval") return "eval_metric";
    if (propertyCategory === "annotation") return "annotation_metric";
    if (propertyCategory === "attribute") return "custom_attribute";
    return "system_metric";
  })();
  const exactValueMaxUtf8Bytes =
    metricType === "custom_attribute"
      ? TYPED_ATTRIBUTE_STRING_FILTER_MAX_UTF8_BYTES
      : FILTER_STRING_MAX_UTF8_BYTES;
  const customSearchValue = search.trim();
  const customSearchValueTooLong =
    getUtf8ByteLength(customSearchValue) > exactValueMaxUtf8Bytes;
  const debouncedValueSearch = debouncedSearch.trim();
  const debouncedValueSearchTooLong =
    getUtf8ByteLength(debouncedValueSearch) > exactValueMaxUtf8Bytes;
  const backendValueSearch = debouncedValueSearchTooLong
    ? ""
    : debouncedValueSearch;
  const onValueSearch = searchesOwnValues ? property.onValueSearch : null;
  useEffect(() => {
    onValueSearch?.(backendValueSearch);
  }, [onValueSearch, backendValueSearch]);
  // Once this value list is gone (another property, or the panel closed),
  // nothing is searching any more.
  useEffect(() => () => onValueSearch?.(""), [onValueSearch]);

  const isSessionFreeTextField =
    !hasStaticChoices && SESSION_FREE_TEXT_FIELDS.has(propertyId);
  const filterValueSource = filterValueTransportSource(
    source,
    metricType,
    property?.registryId,
  );
  const filterValueMetricName = filterValueAdapterMetricName(
    filterValueSource,
    propertyId,
    metricType,
  );
  const filterValuePropertyId = buildPropertyRegistryId({
    propertyId: property?.registryId,
    metricName: filterValueMetricName,
    metricType,
    source: filterValueSource,
  });

  const isIdOnlyField =
    !hasStaticChoices &&
    isNativeIdField(propertyId, property?.apiColType || propertyCategory);
  // Session values come from the curated trace_sessions catalog, so list them
  // on open like Sessions' Session ID while keeping trace_id/span_id search-only.
  const isSearchOnlyIdField = isIdOnlyField && propertyId !== "session";
  const listsValuesOnOpen =
    readsRemoteFilterValues(source) &&
    !hasStaticChoices &&
    !isSkillField &&
    !isSessionFreeTextField &&
    !isSearchOnlyIdField;

  // Backend search: every non-static cursor-backed vocabulary. A real
  // annotation, annotator, or dynamic eval value outside page one cannot be
  // discovered by client-side filtering alone. Static choices stay local;
  // unindexed session message fields deliberately remain exact free text.
  const usesBackendSearch =
    !hasStaticChoices &&
    (isIdOnlyField ||
      metricType === "custom_attribute" ||
      metricType === "system_metric" ||
      metricType === "annotation_metric" ||
      metricType === "eval_metric");

  // Primary: dashboard API values
  const {
    data: dashboardOptions = [],
    isLoading: dashLoading,
    isError: dashError,
    queryReadState: dashboardReadState,
    browseStatus: dashboardBrowseStatus,
    browseLimitReached: dashboardBrowseLimitReached,
    fetchNextPage: fetchNextDashboardPage,
    hasNextPage: hasNextDashboardPage,
    isFetchingNextPage: isFetchingNextDashboardPage,
    isFetchNextPageError: isNextDashboardPageError,
    continuationKey: dashboardContinuationKey,
    retryFreshPage: retryDashboardOptions,
    isRetryingFreshPage: isRetryingDashboardOptions,
    refetch: refetchDashboardOptions,
  } = useDashboardFilterValues({
    propertyId: filterValuePropertyId,
    metricName: filterValueMetricName,
    metricType,
    projectIds: projectId ? [projectId] : [],
    source: filterValueSource,
    search: usesBackendSearch ? backendValueSearch : "",
    // Keep the transport keyed by settled text, while allowing the hook to
    // detect rapid clear/re-entry gestures that happen inside the debounce
    // interval and recover one cached failed continuation.
    searchGesture:
      usesBackendSearch && !customSearchValueTooLong ? customSearchValue : "",
    pageSize: FILTER_VALUE_PAGE_SIZE,
    attributeType:
      propertyCategory === "attribute"
        ? property?.attributeTypesExact === true &&
          property?.attributeTypes?.length === 1
          ? property?.type === "text"
            ? "string"
            : ["float", "integer"].includes(property?.type)
              ? "number"
              : property?.type
          : undefined
        : undefined,
    enabled:
      readsRemoteFilterValues(source) &&
      !hasStaticChoices &&
      !isSkillField &&
      !isSessionFreeTextField &&
      Boolean(anchorEl) &&
      !customSearchValueTooLong &&
      (!isSearchOnlyIdField || Boolean(debouncedSearch)),
  });
  // `exhausted` is the authoritative terminal state. `limit_reached` remains
  // resumable when the hook validated an advancing signed cursor.
  const hasMoreDashboardValues =
    !customSearchValueTooLong &&
    Boolean(hasNextDashboardPage) &&
    dashboardBrowseStatus !== "exhausted";
  const loadNextDashboardValues = useSingleFlightPageRequest({
    identity: JSON.stringify([
      projectId,
      filterValueSource,
      property?.registryId || propertyId,
      metricType,
      usesBackendSearch ? backendValueSearch : "",
    ]),
    enabled: hasMoreDashboardValues && !isFetchingNextDashboardPage,
    request: fetchNextDashboardPage,
  });
  // Source: static choices or the cursor-backed dashboard API. Message fields
  // intentionally publish no suggestions and accept an exact typed value.
  const staticChoices = property?.choices;
  const skillOptions = skillValues?.options;
  const rawOptions = useMemo(
    () =>
      hasStaticChoices
        ? staticChoices || []
        : isSkillField
          ? skillOptions || []
          : isSessionFreeTextField
            ? []
            : dashboardOptions,
    [
      hasStaticChoices,
      staticChoices,
      isSkillField,
      skillOptions,
      isSessionFreeTextField,
      dashboardOptions,
    ],
  );
  const isCanonicalVoiceStatus =
    propertyId === "call_status" && property?.apiColType === "SYSTEM_METRIC";
  // Keep the picker on the same canonical vocabulary as the rendered voice
  // rows even while an older backend is rolling out. Provider values such as
  // `ended` and `done` must appear once as `completed`, never as raw aliases.
  const options = useMemo(() => {
    if (!isCanonicalVoiceStatus) return rawOptions;
    const seen = new Set();
    return rawOptions.flatMap((option) => {
      const canonical = normalizeVoiceCallStatus(getPickerOptionValue(option));
      if (canonical === "" || canonical == null || seen.has(canonical)) {
        return [];
      }
      seen.add(canonical);
      if (typeof option === "string") return [canonical];
      return [{ ...option, value: canonical, label: canonical }];
    });
  }, [isCanonicalVoiceStatus, rawOptions]);
  const isLoading = customSearchValueTooLong
    ? false
    : hasStaticChoices
      ? searchesOwnValues && Boolean(property.valuesLoading)
      : isSkillField
        ? Boolean(skillValues?.loading)
        : isSessionFreeTextField
          ? false
          : dashLoading;
  const readState = customSearchValueTooLong
    ? "complete"
    : hasStaticChoices
      ? // The screen's own read of the values failed (`valuesFailed`).
        searchesOwnValues && property.valuesFailed
        ? "error"
        : "complete"
      : isSkillField
        ? skillValues?.error
          ? "error"
          : "complete"
        : isSessionFreeTextField
          ? "complete"
          : dashError
            ? "error"
            : dashboardReadState;
  const readFailed = readState === "error" || readState === "degraded";
  // A closed Skills list (Skill, Version, Ran after loading, File read) takes
  // no exact value, so none of its copy may offer one. Likewise a property
  // whose values are fixed (`fixedValues`, from a schema field with
  // allowCustomValue: false) takes no typed value, so its read message asks
  // for none. Every other property keeps the message as it was.
  const closedSkillList = isSkillField && property?.allowCustomValue === false;
  const readMessage =
    closedSkillList && readFailed
      ? SKILL_PICKER_COPY.unavailable
      : getFilterValueReadMessage(readState, {
          fixedValues: property?.fixedValues === true,
        });
  // Retry re-reads where the values came from: a property that searches its
  // own values retries through the screen (`onValuesRetry`), and offers Retry
  // only when the screen gives one; Skills fields re-run the runtime read; the
  // rest re-read the dashboard catalog.
  const refetchOptions = searchesOwnValues
    ? property.onValuesRetry
    : isSkillField
      ? skillValues?.retry
      : retryDashboardOptions || refetchDashboardOptions;
  const canRetryOptions =
    !searchesOwnValues || typeof refetchOptions === "function";

  const filtered = useMemo(() => {
    if (customSearchValueTooLong) return [];
    if (
      !search ||
      isSessionFreeTextField ||
      isSearchOnlyIdField ||
      searchesOwnValues
    )
      return options;
    const q = search.toLowerCase();
    return options.filter((o) =>
      getPickerOptionSearchText(o).toLowerCase().includes(q),
    );
  }, [
    options,
    search,
    isSessionFreeTextField,
    isSearchOnlyIdField,
    searchesOwnValues,
    customSearchValueTooLong,
  ]);

  const selectedValues = useMemo(() => {
    const normalized = normalizePickerValues(value, {
      preserveWhitespace: preserveValueWhitespace,
    });
    return isCanonicalVoiceStatus
      ? normalizeVoiceCallStatus(normalized)
      : normalized;
  }, [isCanonicalVoiceStatus, preserveValueWhitespace, value]);
  const selectedValueTypes = useMemo(
    () =>
      selectedValues.map((_, index) =>
        Array.isArray(valueTypes) ? valueTypes[index] : undefined,
      ),
    [selectedValues, valueTypes],
  );

  const selectedIndexFor = useCallback(
    (optionValue, optionType) =>
      selectedValues.findIndex((selectedValue, index) => {
        if (!Object.is(selectedValue, optionValue)) return false;
        const selectedType = selectedValueTypes[index];
        // Legacy/saved filters predate typed value provenance. Treat their
        // scalar as selected until the user makes a typed choice, at which
        // point the storage family is persisted explicitly.
        return !optionType || !selectedType || selectedType === optionType;
      }),
    [selectedValues, selectedValueTypes],
  );

  const toggleValue = useCallback(
    (val) => {
      // Use the shared helper to read the picker option's stable value
      // (handles both string and {value, label} object shapes).
      const optionValue = getPickerOptionValue(val, {
        preserveWhitespace: preserveValueWhitespace,
      });
      const optionType = getPickerOptionType(val);
      const selectedIndex = selectedIndexFor(optionValue, optionType);
      if (singleSelect) {
        // Clicking the already-selected value clears; clicking a different
        // value replaces — standard single-select dropdown UX.
        onChange(
          selectedIndex >= 0 ? [] : [optionValue],
          selectedIndex >= 0 ? [] : [optionType],
        );
        return;
      }
      if (selectedIndex >= 0) {
        onChange(
          selectedValues.filter((_, index) => index !== selectedIndex),
          selectedValueTypes.filter((_, index) => index !== selectedIndex),
        );
        return;
      }
      onChange(
        [...selectedValues, optionValue],
        [...selectedValueTypes, optionType],
      );
    },
    [
      selectedIndexFor,
      selectedValueTypes,
      selectedValues,
      onChange,
      preserveValueWhitespace,
      singleSelect,
    ],
  );

  // Values that only differ in case are the same value, unless the property
  // says its values are case-sensitive (the server matches them exactly).
  const searchMatchesExistingOption = options.some((option) =>
    getPickerOptionExactMatches(option).some((matchValue) =>
      property?.caseSensitive
        ? matchValue === customSearchValue
        : matchValue.toLowerCase() === customSearchValue.toLowerCase(),
    ),
  );
  // Native session filters bind against ClickHouse UUID columns; never offer
  // `+ Specify` for display labels or while suggestions are still loading.
  const isSessionUuidField =
    metricType === "system_metric" &&
    (filterValueMetricName === "session" ||
      propertyId === "session_id" ||
      propertyId === "trace_session_id");
  const showCustomValueRow = Boolean(
    property?.allowCustomValue !== false &&
      !isLoading &&
      customSearchValue &&
      !customSearchValueTooLong &&
      !searchMatchesExistingOption &&
      (!isSessionUuidField || isUuid(customSearchValue)),
  );

  // What the closed trigger says while nothing is chosen. A closed Skills
  // list has no options at rest (it reads them only while open), so it
  // never falls back to asking for an exact value. With no options, a
  // property's own words for an empty list (`noValuesText`) come first. A
  // list read on open says nothing about its values until it has opened.
  // First and Last Message never list values, yet ask for them as any other
  // text field does ("Select values..."): only an ID asks for an exact value.
  let triggerPlaceholder;
  if (isLoading) {
    triggerPlaceholder = "Loading...";
  } else if (closedSkillList && readFailed) {
    triggerPlaceholder = SKILL_PICKER_COPY.triggerUnavailable;
  } else if (
    options.length === 0 &&
    !closedSkillList &&
    !(isSessionFreeTextField && !readFailed && !noValuesText) &&
    (valuesAsked || !listsValuesOnOpen)
  ) {
    triggerPlaceholder =
      noValuesText ||
      (readFailed
        ? "Enter an exact value or retry"
        : "Search or enter an exact value");
  } else {
    triggerPlaceholder = singleSelect
      ? "Select a value..."
      : "Select values...";
  }

  // Why the list is empty. A missing skill (File read) and a range that has
  // not started come first, whatever was typed into the search.
  let emptyListText;
  if (runtimeValuesField === "skill.file" && !fileSkillId) {
    emptyListText = OBSERVE_SKILL_COPY.chooseSkillForFiles;
  } else if (isSkillField && skillValues?.rangeNotStarted) {
    emptyListText = SKILL_PICKER_COPY.notStarted;
  } else if (noValuesText && (searchesOwnValues || !search)) {
    // The property's own words. A property that searches its own values
    // sets them while its answer is empty, whatever was searched.
    emptyListText = noValuesText;
  } else if (closedSkillList) {
    emptyListText = search
      ? SKILL_PICKER_COPY.noMatch[runtimeValuesField] || NO_MATCH_TEXT
      : SKILL_PICKER_COPY.empty[runtimeValuesField] ||
        SKILL_PICKER_COPY.emptyFallback;
  } else if (search) {
    emptyListText = hasMoreDashboardValues
      ? "No matching values found yet. Continue searching."
      : NO_MATCH_TEXT;
  } else {
    // The designed sentence, also while older values may still be read at
    // the end of the list: nothing is retained to show yet either way.
    emptyListText = FREE_TEXT_NO_OPTIONS_TEXT;
  }

  const closePicker = useCallback(
    ({ restoreFocus = false } = {}) => {
      const triggerEl = anchorEl;
      setAnchorEl(null);
      setSearch("");
      if (restoreFocus) {
        triggerEl?.focus?.();
      }
    },
    [anchorEl],
  );

  // ValuePicker renders in a Popper portal instead of a nested Modal/Popover.
  // Capture Escape at the document level while open so Escape always closes
  // only the value picker (and restores focus inside the filter panel) even if
  // focus moved outside the Popper paper, rather than dismissing the outer
  // TraceFilterPanel Popover.
  useEffect(() => {
    if (!anchorEl) return undefined;
    const doc = anchorEl.ownerDocument || document;
    const handleEscape = (event) => {
      if (event.key !== "Escape" || event.isComposing) return;
      event.preventDefault();
      event.stopPropagation();
      closePicker({ restoreFocus: true });
    };
    doc.addEventListener("keydown", handleEscape, true);
    return () => doc.removeEventListener("keydown", handleEscape, true);
  }, [anchorEl, closePicker]);

  return (
    <>
      {runtimeValuesField && anchorEl && (
        <SkillValueOptionsProbe
          projectId={projectId}
          field={runtimeValuesField}
          search={backendValueSearch}
          skillId={fileSkillId || undefined}
          range={skillValueRange}
          onChange={setSkillValues}
        />
      )}
      <Box
        data-filter-value-trigger={property?.id || ""}
        role="button"
        tabIndex={0}
        aria-expanded={Boolean(anchorEl)}
        onClick={(e) =>
          anchorEl ? closePicker() : setAnchorEl(e.currentTarget)
        }
        onKeyDown={clickOnActivationKey}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.5,
          flexWrap: "nowrap",
          minHeight: 28,
          minWidth: 0,
          flex: "1 1 180px",
          maxWidth: "100%",
          px: 1,
          py: 0.25,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "4px",
          cursor: "pointer",
          "&:hover": { borderColor: "text.disabled" },
        }}
      >
        {selectedValues.length === 0 ? (
          <Typography sx={{ fontSize: 11, color: "text.disabled", flex: 1 }}>
            {triggerPlaceholder}
          </Typography>
        ) : singleSelect ? (
          // Plain text instead of a chip — chips read as "removable token
          // in a list", which mis-signals multi-select.
          (() => {
            const v = selectedValues[0];
            const selectedType = selectedValueTypes[0];
            const match = options.find((o) => {
              const ov = typeof o === "string" ? o : o.value;
              const optionType = getPickerOptionType(o);
              return (
                Object.is(ov, v) &&
                (!selectedType || !optionType || selectedType === optionType)
              );
            });
            const displayLabel =
              (typeof match === "string" ? match : match?.label) ??
              property?.choiceLabels?.[v] ??
              String(v);
            return (
              <OverflowText
                key={pickerValueKey(v, selectedValueTypes[0])}
                text={displayLabel}
                sx={{
                  fontSize: 11,
                  color: "text.primary",
                  minWidth: 0,
                  flex: 1,
                }}
              />
            );
          })()
        ) : (
          selectedValues.slice(0, 3).map((v, selectedIndex) => {
            const selectedType = selectedValueTypes[selectedIndex];
            const match = options.find((o) => {
              const ov = typeof o === "string" ? o : o.value;
              const optionType = getPickerOptionType(o);
              return (
                Object.is(ov, v) &&
                (!selectedType || !optionType || selectedType === optionType)
              );
            });
            const displayLabel =
              (typeof match === "string" ? match : match?.label) ??
              property?.choiceLabels?.[v] ??
              String(v);
            const secondaryLabel = getPickerOptionSecondaryLabel(match);
            const chipLabel =
              metricType === "custom_attribute" && selectedType
                ? `${displayLabel} · ${selectedType}`
                : displayLabel;
            const chipTitle = secondaryLabel
              ? `${chipLabel} (${secondaryLabel})`
              : chipLabel;
            return (
              <OverflowTooltip
                key={pickerValueKey(v, selectedType)}
                title={
                  <Box component="span" sx={{ wordBreak: "break-all" }}>
                    {chipTitle}
                  </Box>
                }
              >
                <Chip
                  label={chipLabel}
                  size="small"
                  onDelete={(e) => {
                    e.stopPropagation();
                    onChange(
                      selectedValues.filter(
                        (_, index) => index !== selectedIndex,
                      ),
                      selectedValueTypes.filter(
                        (_, index) => index !== selectedIndex,
                      ),
                    );
                  }}
                  deleteIcon={<Iconify icon="solar:close-linear" width={11} />}
                  sx={{
                    minWidth: 0,
                    "& .MuiChip-label": { px: 0.5 },
                    "& .MuiChip-deleteIcon": { flexShrink: 0 },
                  }}
                />
              </OverflowTooltip>
            );
          })
        )}
        {!singleSelect && selectedValues.length > 3 && (
          <Typography
            sx={{ fontSize: 11, color: "text.disabled", flexShrink: 0 }}
          >
            +{selectedValues.length - 3}
          </Typography>
        )}
        <Iconify
          icon={
            anchorEl
              ? "solar:alt-arrow-up-linear"
              : "solar:alt-arrow-down-linear"
          }
          width={13}
          sx={{ color: "text.disabled", ml: "auto", flexShrink: 0 }}
        />
      </Box>

      <Popper
        open={Boolean(anchorEl)}
        anchorEl={anchorEl}
        placement="bottom-start"
        sx={{ zIndex: 1400 }}
      >
        <ClickAwayListener
          onClickAway={(event) => {
            if (anchorEl && anchorEl.contains(event.target)) return;
            closePicker();
          }}
        >
          <Paper
            elevation={8}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                e.preventDefault();
                e.stopPropagation();
                closePicker({ restoreFocus: true });
              }
              if (e.key === "ArrowDown" || e.key === "ArrowUp")
                moveValueFocus(e);
            }}
            sx={{
              width: { xs: 280, sm: 320 },
              mt: 0.5,
              overflow: "hidden",
            }}
          >
        <Box sx={{ p: 1 }}>
          <TextField
            size="small"
            fullWidth
            placeholder="Search values..."
            value={search}
            onChange={(e) =>
              setSearch(
                boundExactValueSearchInput(
                  e.target.value,
                  exactValueMaxUtf8Bytes,
                ),
              )
            }
            error={customSearchValueTooLong}
            autoFocus
            inputProps={{ maxLength: exactValueMaxUtf8Bytes + 1 }}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <Iconify
                    icon="solar:magnifier-linear"
                    width={13}
                    sx={{ color: "text.disabled" }}
                  />
                </InputAdornment>
              ),
              sx: { fontSize: 11, height: 30 },
            }}
          />
          <Typography
            sx={{ fontSize: 11, color: "text.disabled", mt: 0.5, px: 0.25 }}
          >
            {singleSelect
              ? "Select a single value"
              : "Select one or more values (multi-select)"}
          </Typography>
          {isSkillField && skillValues?.rangeClipped && (
            // The read covers the last 30 days of a longer range; say so.
            <Typography
              variant="s3"
              color="text.secondary"
              data-filter-value-range-note
              sx={{ display: "block", mt: 0.5, px: 0.25 }}
            >
              {OBSERVE_SKILL_COPY.pickerRangeClipped}
            </Typography>
          )}
        </Box>
        <Divider />
        <Box
          ref={valueOptionsListRef}
          data-filter-value-options-list
          sx={{ maxHeight: 220, overflow: "auto" }}
        >
          {customSearchValueTooLong && (
            <Typography
              role="alert"
              sx={{ px: 1.5, py: 1, fontSize: 11, color: "error.main" }}
            >
              Exact values are limited to {exactValueMaxUtf8Bytes / 1024} KiB (
              {exactValueMaxUtf8Bytes.toLocaleString("en-US")} UTF-8 bytes).
              Shorten this value to search or apply it.
            </Typography>
          )}
          {isLoading && (
            <Box
              role="status"
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                gap: 0.75,
                py: 2,
              }}
            >
              <CircularProgress size={16} />
              <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
                Loading values…
              </Typography>
            </Box>
          )}
          {!isLoading && readMessage && (
            <Box
              role="status"
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 1,
                px: 1.5,
                py: 1,
              }}
            >
              <Typography
                sx={{
                  fontSize: 11,
                  color:
                    readState === "sampled" ? "text.secondary" : "warning.main",
                }}
              >
                {readMessage}
              </Typography>
              {(readState === "error" || readState === "degraded") &&
                canRetryOptions && (
                <Button
                  size="small"
                  disabled={isRetryingDashboardOptions}
                  onClick={() =>
                    void Promise.resolve(refetchOptions?.()).catch(() => {})
                  }
                  sx={{ minWidth: "auto", flexShrink: 0 }}
                >
                  {isRetryingDashboardOptions ? "Retrying…" : "Retry"}
                </Button>
              )}
            </Box>
          )}
          {!isLoading &&
            !isFetchingNextDashboardPage &&
            !readMessage &&
            !showCustomValueRow &&
            // A property that searches its own values also says when a
            // search found none. Its screen sets `noValuesText` while its
            // answer is empty, so the words show even above a value it still
            // lists (the selected one).
            (searchesOwnValues
              ? Boolean(noValuesText) || filtered.length === 0
              : !customSearchValueTooLong && filtered.length === 0) && (
              <Typography
                sx={{
                  p: 1.5,
                  textAlign: "center",
                  fontSize: 11,
                  color: "text.disabled",
                }}
              >
                {emptyListText}
              </Typography>
            )}
          {/* Custom-value row is rendered below in the showCustomValueRow
              block — keeps a single source of truth for the "Specify"
              fallback (search did not match any fetched option). */}
          {filtered.map((opt) => {
            const optionValue = getPickerOptionValue(opt, {
              preserveWhitespace: preserveValueWhitespace,
            });
            const optionType = getPickerOptionType(opt);
            const label = getPickerOptionLabel(opt);
            const secondaryLabel = getPickerOptionSecondaryLabel(opt, {
              showType: metricType === "custom_attribute",
            });
            const isSelected = selectedIndexFor(optionValue, optionType) >= 0;
            const count = getPickerOptionCount(opt);
            const countApprox = count != null && isPickerOptionCountApprox(opt);
            return (
              <Box
                key={pickerValueKey(optionValue, optionType)}
                {...replayBlockProps()}
                data-filter-value-option={String(optionValue)}
                role={singleSelect ? "radio" : "checkbox"}
                aria-checked={isSelected}
                tabIndex={0}
                // A pointer press keeps focus where it was (the search
                // field), so Escape still reaches the popover after the
                // list re-renders; Tab still reaches the row.
                onMouseDown={(event) => event.preventDefault()}
                onClick={() => toggleValue(opt)}
                onKeyDown={clickOnActivationKey}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 1,
                  px: 1.5,
                  py: secondaryLabel ? 0.65 : 0.75,
                  cursor: "pointer",
                  bgcolor: isSelected ? "action.selected" : "transparent",
                  "&:hover": { bgcolor: "action.hover" },
                  "&:focus-visible": { bgcolor: "action.hover" },
                }}
              >
                {singleSelect ? (
                  <Radio
                    size="small"
                    checked={isSelected}
                    tabIndex={-1}
                    disableRipple
                    inputProps={{ "aria-hidden": true }}
                    sx={{ p: 0, flexShrink: 0 }}
                  />
                ) : (
                  <Checkbox
                    size="small"
                    checked={isSelected}
                    tabIndex={-1}
                    disableRipple
                    inputProps={{ "aria-hidden": true }}
                    sx={{ p: 0, flexShrink: 0 }}
                  />
                )}
                <Box sx={{ flex: 1, minWidth: 0 }}>
                  <OverflowText
                    text={label}
                    sx={{
                      fontSize: 11,
                      fontWeight: isSelected ? 500 : 400,
                      color: "text.primary",
                    }}
                  />
                  {secondaryLabel && (
                    <OverflowText
                      text={secondaryLabel}
                      sx={{ fontSize: 11, color: "text.secondary", mt: 0.1 }}
                    />
                  )}
                </Box>
                {count != null && (
                  <Typography
                    variant="s1"
                    component="span"
                    data-filter-value-count
                    {...(countApprox && {
                      title: `About ${count.toLocaleString("en-US")}`,
                    })}
                    sx={{
                      flexShrink: 0,
                      color: "text.tertiary",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {countApprox ? "~" : ""}
                    {count.toLocaleString("en-US")}
                  </Typography>
                )}
              </Box>
            );
          })}
          {showCustomValueRow && (
            <>
              {filtered.length > 0 && <Divider />}
              <Box
                {...replayBlockProps()}
                data-filter-value-option={customSearchValue}
                // Match regular options: keep focus in the search input on
                // pointer press so picking a custom value does not drop focus
                // out of the picker before Escape is pressed.
                onMouseDown={(event) => event.preventDefault()}
                onClick={() => {
                  // singleSelect: replace the selection. Otherwise: append
                  // (but skip if the value is already selected).
                  const customValueType =
                    metricType === "custom_attribute" ? "string" : undefined;
                  if (singleSelect) {
                    onChange([customSearchValue], [customValueType]);
                  } else if (
                    selectedIndexFor(customSearchValue, customValueType) < 0
                  ) {
                    onChange(
                      [...selectedValues, customSearchValue],
                      [...selectedValueTypes, customValueType],
                    );
                  }
                  setSearch("");
                }}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 1,
                  px: 1.5,
                  py: 0.75,
                  cursor: "pointer",
                  "&:hover": { bgcolor: "action.hover" },
                }}
              >
                <Iconify
                  icon="solar:add-circle-linear"
                  width={18}
                  sx={{
                    color: "primary.main",
                    flexShrink: 0,
                  }}
                />
                <Typography sx={{ fontSize: 11 }}>
                  + Specify: <strong>{customSearchValue}</strong>
                </Typography>
              </Box>
            </>
          )}
          {!isLoading &&
            !customSearchValueTooLong &&
            dashboardBrowseLimitReached &&
            metricType === "custom_attribute" && (
              <Typography
                role="status"
                sx={{
                  px: 1.5,
                  py: 0.75,
                  fontSize: 11,
                  color: "text.secondary",
                }}
              >
                Recent value limit reached. Search or enter an exact value.
              </Typography>
            )}
          <BoundedCursorPaginationControl
            key={`${projectId || "workspace"}:${filterValueSource}:${property?.registryId || propertyId}:${metricType}:${backendValueSearch}`}
            rootRef={valueOptionsListRef}
            autoAdvanceWhileVisible={false}
            requireUserAdvanceGesture
            channels={[
              {
                channelKey: "values",
                hasNextPage: hasMoreDashboardValues,
                continuationKey: dashboardContinuationKey,
                isFetching: isFetchingNextDashboardPage,
                error: !customSearchValueTooLong && isNextDashboardPageError,
                loadNextPage: loadNextDashboardValues,
              },
            ]}
            loadingLabel="Searching more values…"
            retryLabel="Retry searching values"
            errorMessage="More values could not be loaded. Loaded values remain available."
            testId="filter-value-pagination-sentinel"
          />
        </Box>
        {selectedValues.length > 0 && (
          <>
            <Divider />
            <Box
              sx={{
                display: "flex",
                justifyContent: "space-between",
                px: 1.5,
                py: 0.75,
              }}
            >
              <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
                {selectedValues.length} selected
              </Typography>
              <Button
                size="small"
                onClick={() => onChange([], [])}
                sx={{
                  p: 0,
                  minWidth: 0,
                  color: "text.secondary",
                }}
              >
                Clear
              </Button>
            </Box>
          </>
        )}
          </Paper>
        </ClickAwayListener>
      </Popper>
    </>
  );
}

// ---------------------------------------------------------------------------
// FilterRow — property picker + operator + value picker
// ---------------------------------------------------------------------------
// No row groups held by other rows.
const NO_ROW_GROUPS = [];
// No row carries a row group of its own.
const NO_ROW_GROUPS_BY_FIELD = {};

function FilterRow({
  filter,
  index,
  properties,
  projectId,
  allowWorkspaceScope = false,
  onChange,
  onRemove,
  source = "traces",
  ValuePickerOverride,
  categories,
  freeSoloValues = false,
  operatorFilter,
  defaultOperatorForType,
  enableExactAttributeLookup = true,
  unifiedCatalogActive = false,
  isSimulator = false,
  catalogLoading = false,
  catalogError = false,
  catalogErrorText = null,
  catalogPending = false,
  onCatalogRetry,
  hasNextCatalogPage = false,
  catalogContinuationKey = null,
  isFetchingNextCatalogPage = false,
  catalogNextPageError = false,
  loadNextCatalogPage,
  catalogCategoryCounts,
  catalogCategoryCountsExact,
  catalogQueryProvenance,
  attributeSource,
  propertyFilter,
  valueListWords = false,
  designedPicker = false,
  customProperty,
  takenRowGroups = NO_ROW_GROUPS,
  skillScopeId = null,
  skillValueRange,
}) {
  const [pickerAnchor, setPickerAnchor] = useState(null);
  const propertyButtonRef = useRef(null);
  const selectedProp = findTraceFilterProperty(properties, filter);
  const isSkillRow =
    (selectedProp?.apiColType ?? filter.apiColType) === SKILL_COL_TYPE;
  // Properties that share a `rowGroup` go on one row at a time: while another
  // row holds one of them, this row's picker leaves the whole group out, the
  // typed property included.
  const pickerProperties = useMemo(
    () =>
      takenRowGroups.length
        ? properties.filter(
            (property) =>
              !property.rowGroup || !takenRowGroups.includes(property.rowGroup),
          )
        : properties,
    [properties, takenRowGroups],
  );
  const rowCustomProperty = useMemo(() => {
    if (!customProperty || !takenRowGroups.length) return customProperty;
    return {
      ...customProperty,
      fromSearch: (text) => {
        const property = customProperty.fromSearch(text);
        return property?.rowGroup && takenRowGroups.includes(property.rowGroup)
          ? null
          : property;
      },
    };
  }, [customProperty, takenRowGroups]);
  const normalizedType = normalizeFieldType(filter.fieldType);
  const isNumber = normalizedType === "number";
  const isDate = normalizedType === "date";
  const isBoolean = normalizedType === "boolean";
  const isArray = normalizedType === "array";
  const isMap = normalizedType === "map";
  const allOps = getOperatorsForFilter(filter, selectedProp);
  // Optional per-flow allowlist; currentOpDef resolves against the full set.
  const ops = operatorFilter ? allOps.filter(operatorFilter) : allOps;
  const safeOperator = normalizeFilterRowOperator(filter)?.operator;
  const currentOpDef = allOps.find((o) => o.value === safeOperator);
  const updateRow = useCallback(
    (changes, options) =>
      onChange(
        index,
        {
          ...filter,
          operator: safeOperator,
          ...changes,
        },
        options,
      ),
    [filter, index, onChange, safeOperator],
  );
  const rowFreeSoloValues =
    typeof freeSoloValues === "function"
      ? freeSoloValues(filter)
      : freeSoloValues;

  const rowHasInvalidNumeric =
    isNumber &&
    (Array.isArray(filter.value)
      ? filter.value.some((v) => !isValidNumericInput(v))
      : !isValidNumericInput(filter.value));
  const rowHasInvalidMap =
    isMap &&
    !NO_VALUE_OPS.has(safeOperator) &&
    filter.value !== "" &&
    filter.value !== undefined &&
    filter.value !== null &&
    parseMapFilterValue(filter.value) === null;

  const handlePropertySelect = useCallback(
    (prop) => {
      // When the row owns its type, swapping the property must not reset it —
      // the type is the user's choice, not a fact about the field.
      if (prop.typeSelectable && USER_SELECTABLE_TYPES.has(filter.fieldType)) {
        onChange(index, {
          ...filter,
          field: prop.id,
          fieldName: prop.name,
          fieldCategory: prop.category,
          apiColType: prop.apiColType,
        });
        return;
      }
      // Preserve custom annotation types (categorical, thumbs, text) —
      // normalizeFieldType would collapse them to "string" losing
      // operator/input specificity.
      const nt =
        prop.type === "categorical" ||
        prop.type === "thumbs" ||
        prop.type === "text" ||
        prop.type === "annotator"
          ? prop.type
          : normalizeFieldType(prop.type, prop.attributeTypes);
      // Native identifiers default to exact membership; raw keys keep their type.
      // defaultOperatorForType: optional per-flow { type: op } override.
      const typeDefaultOp = isNativeIdField(
        prop.id,
        prop.apiColType || prop.category,
      )
        ? "in"
        : defaultOperatorForType?.[nt] || DEFAULT_OP_FOR_TYPE[nt] || "equals";
      // A field that lists its own operators may not allow the type default
      // (e.g. a latency range with no "equals"); start on the first one it
      // declares.
      const propOps = getOperatorsForFilter(
        {
          field: prop.id,
          fieldType: nt,
          fieldCategory: prop.category,
          apiColType: prop.apiColType,
        },
        prop,
      );
      const allowedOps = operatorFilter
        ? propOps.filter(operatorFilter)
        : propOps;
      const findOp = (value) => allowedOps.find((op) => op.value === value);
      const defaultOpDef =
        findOp(typeDefaultOp) ||
        (prop.operators || []).map(findOp).find(Boolean) ||
        allowedOps[0];
      const defaultOp = defaultOpDef?.value || typeDefaultOp;
      let defaultValue;
      if ((nt === "number" || nt === "date") && defaultOpDef?.range)
        defaultValue = ["", ""];
      else if (nt === "number" || nt === "date" || nt === "map")
        defaultValue = "";
      else if (nt === "boolean") defaultValue = "true";
      else if (nt === "text") defaultValue = "";
      else defaultValue = [];
      onChange(index, {
        field: prop.id,
        registryId: prop.registryId,
        fieldName: prop.name,
        fieldCategory: prop.category,
        fieldType: nt,
        attributeTypes: prop.attributeTypes,
        attributeTypesExact: prop.attributeTypesExact,
        apiColType: prop.apiColType,
        operator: defaultOp,
        value: defaultValue,
        valueTypes: [],
        // A typed property is not in the list, so its row keeps its group.
        ...(prop.rowGroup ? { rowGroup: prop.rowGroup } : {}),
      });
    },
    [index, filter, onChange, defaultOperatorForType, operatorFilter],
  );

  const handleOperatorChange = useCallback(
    (e) => {
      const newOp = e.target.value;
      const opList = getOperatorsForFilter(filter, selectedProp);
      const newDef = opList.find((o) => o.value === newOp);
      const oldDef = opList.find((o) => o.value === safeOperator);
      let newVal = filter.value;
      if (isNumber || isDate) {
        if (newDef?.range && !oldDef?.range) newVal = ["", ""];
        else if (!newDef?.range && oldDef?.range) newVal = "";
      }
      if (NO_VALUE_OPS.has(newOp)) newVal = "";
      // Multi → single: drop stale extra picks.
      if (
        SINGLE_VALUE_OPS.has(newOp) &&
        !isArray &&
        Array.isArray(newVal) &&
        newVal.length > 1
      ) {
        newVal = [newVal[0]];
      }
      // Single → list: picker expects an array.
      if (LIST_VALUE_OPS.has(newOp) && !Array.isArray(newVal)) {
        newVal =
          newVal === "" || newVal === null || newVal === undefined
            ? []
            : [newVal];
      }
      const nextValueTypes = Array.isArray(filter.valueTypes)
        ? filter.valueTypes.slice(
            0,
            Array.isArray(newVal) ? newVal.length : newVal === "" ? 0 : 1,
          )
        : [];
      onChange(index, {
        ...filter,
        operator: newOp,
        value: newVal,
        valueTypes: nextValueTypes,
      });
    },
    [
      index,
      filter,
      selectedProp,
      safeOperator,
      isNumber,
      isDate,
      isArray,
      onChange,
    ],
  );

  const handleTypeChange = useCallback(
    (e) => {
      const fieldType = e.target.value;
      onChange(index, {
        ...filter,
        fieldType,
        operator: DEFAULT_OP_FOR_TYPE[fieldType] || "equals",
        value: fieldType === "boolean" ? "true" : "",
      });
    },
    [index, filter, onChange],
  );

  // With `valueListWords`, a value-list operator reads by how many values
  // the row holds: "is" or "is one of", "is not" or "is not one of".
  const valueCount = Array.isArray(filter.value)
    ? filter.value.length
    : Number(Boolean(filter.value));
  const operatorLabel = (op) =>
    valueListWords && LIST_VALUE_WORDS[op.value]
      ? LIST_VALUE_WORDS[op.value][valueCount > 1 ? 1 : 0]
      : op.label;

  const renderValueInput = () => {
    if (!filter.field) {
      // A value needs a property first, so the empty value opens the
      // row's property picker.
      return (
        <Button
          size="small"
          variant="outlined"
          onClick={() => setPickerAnchor(propertyButtonRef.current)}
          sx={{
            // As wide as its words at least, so on a narrow panel it takes
            // the next line instead of printing over its neighbours.
            flex: "1 0 auto",
            maxWidth: "100%",
            whiteSpace: "nowrap",
            borderColor: "divider",
            color: "text.disabled",
          }}
        >
          Select property first
        </Button>
      );
    }

    if (NO_VALUE_OPS.has(safeOperator)) {
      return <Box sx={{ flex: 1 }} />;
    }

    if (isBoolean) {
      return (
        <Select
          size="small"
          value={filter.value ?? "true"}
          onChange={(e) => updateRow({ value: e.target.value })}
          sx={{
            flex: 1,
            minWidth: 80,
            maxWidth: 140,
            fontSize: 11,
            height: 28,
          }}
        >
          <MenuItem value="true">true</MenuItem>
          <MenuItem value="false">false</MenuItem>
        </Select>
      );
    }

    if (isDate) {
      if (currentOpDef?.range) {
        return (
          <Stack
            direction="row"
            alignItems="center"
            gap={0.5}
            sx={{
              flex: "1 1 220px",
              minWidth: 0,
              maxWidth: "100%",
              flexWrap: { xs: "wrap", sm: "nowrap" },
            }}
          >
            <TextField
              size="small"
              type="datetime-local"
              value={Array.isArray(filter.value) ? filter.value[0] ?? "" : ""}
              onChange={(e) => {
                const cur = Array.isArray(filter.value)
                  ? [...filter.value]
                  : ["", ""];
                cur[0] = e.target.value;
                updateRow({ value: cur });
              }}
              sx={{ flex: "1 1 120px", minWidth: 0 }}
              inputProps={{
                style: { fontSize: 11, height: 12, padding: "6px 6px" },
              }}
            />
            <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
              and
            </Typography>
            <TextField
              size="small"
              type="datetime-local"
              value={Array.isArray(filter.value) ? filter.value[1] ?? "" : ""}
              onChange={(e) => {
                const cur = Array.isArray(filter.value)
                  ? [...filter.value]
                  : ["", ""];
                cur[1] = e.target.value;
                updateRow({ value: cur });
              }}
              sx={{ flex: "1 1 120px", minWidth: 0 }}
              inputProps={{
                style: { fontSize: 11, height: 12, padding: "6px 6px" },
              }}
            />
          </Stack>
        );
      }
      return (
        <TextField
          size="small"
          type="datetime-local"
          value={typeof filter.value === "string" ? filter.value : ""}
          onChange={(e) => updateRow({ value: e.target.value })}
          sx={{ flex: "1 1 160px", minWidth: 0, maxWidth: "100%" }}
          inputProps={{
            style: { fontSize: 11, height: 12, padding: "6px 6px" },
          }}
        />
      );
    }

    if (isNumber) {
      if (currentOpDef?.range) {
        const minVal = Array.isArray(filter.value) ? filter.value[0] ?? "" : "";
        const maxVal = Array.isArray(filter.value) ? filter.value[1] ?? "" : "";
        const minInvalid = !isValidNumericInput(minVal);
        const maxInvalid = !isValidNumericInput(maxVal);
        return (
          <Stack
            direction="row"
            alignItems="center"
            gap={0.5}
            sx={{
              flex: "1 1 180px",
              minWidth: 0,
              maxWidth: "100%",
              flexWrap: { xs: "wrap", sm: "nowrap" },
            }}
          >
            <TextField
              size="small"
              type="text"
              inputMode="decimal"
              placeholder="Min"
              value={minVal}
              error={minInvalid}
              helperText={minInvalid ? "Numbers only" : undefined}
              onChange={(e) => {
                const cur = Array.isArray(filter.value)
                  ? [...filter.value]
                  : ["", ""];
                cur[0] = e.target.value.trim();
                updateRow({ value: cur });
              }}
              sx={NUMERIC_TEXTFIELD_SX}
              inputProps={{
                inputMode: "decimal",
                style: { fontSize: 11, height: 12, padding: "6px 8px" },
              }}
              FormHelperTextProps={NUMERIC_HELPER_TEXT_PROPS}
            />
            <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
              and
            </Typography>
            <TextField
              size="small"
              type="text"
              inputMode="decimal"
              placeholder="Max"
              value={maxVal}
              error={maxInvalid}
              helperText={maxInvalid ? "Numbers only" : undefined}
              onChange={(e) => {
                const cur = Array.isArray(filter.value)
                  ? [...filter.value]
                  : ["", ""];
                cur[1] = e.target.value.trim();
                updateRow({ value: cur });
              }}
              sx={NUMERIC_TEXTFIELD_SX}
              inputProps={{
                inputMode: "decimal",
                style: { fontSize: 11, height: 12, padding: "6px 8px" },
              }}
              FormHelperTextProps={NUMERIC_HELPER_TEXT_PROPS}
            />
          </Stack>
        );
      }
      const invalid = !isValidNumericInput(filter.value);
      return (
        <TextField
          size="small"
          type="text"
          inputMode="decimal"
          placeholder="Value"
          value={filter.value ?? ""}
          error={invalid}
          helperText={invalid ? "Numbers only" : undefined}
          onChange={(e) => updateRow({ value: e.target.value.trim() })}
          sx={{
            flex: "1 1 120px",
            minWidth: 0,
            maxWidth: "100%",
            position: "relative",
          }}
          inputProps={{
            inputMode: "decimal",
            style: { fontSize: 11, height: 12, padding: "6px 8px" },
          }}
          FormHelperTextProps={NUMERIC_HELPER_TEXT_PROPS}
        />
      );
    }

    if (isMap) {
      const value = isPlainObject(filter.value)
        ? JSON.stringify(filter.value)
        : filter.value ?? "";
      return (
        <TextField
          size="small"
          type="text"
          placeholder='{"key":"value"}'
          value={value}
          error={rowHasInvalidMap}
          helperText={
            rowHasInvalidMap
              ? "Enter a non-empty flat JSON object with scalar values"
              : undefined
          }
          onChange={(event) => updateRow({ value: event.target.value })}
          sx={{
            flex: "1 1 220px",
            minWidth: 0,
            maxWidth: "100%",
            position: "relative",
          }}
          inputProps={{
            style: { fontSize: 11, height: 12, padding: "6px 8px" },
          }}
          FormHelperTextProps={MAP_HELPER_TEXT_PROPS}
        />
      );
    }

    // Dataset columns provide their own suggestions; do not bypass that picker.
    // A field with fixed choices (a pick-several enum on the shared panel)
    // lists them in the picker instead of asking for typed text, and so does
    // a pick-several field that takes typed values, even with no choices yet
    // (listsTypedValues): one text box would hold one value of its list.
    const hasFixedChoices =
      selectedProp?.category !== "annotation" &&
      Array.isArray(selectedProp?.choices) &&
      selectedProp.choices.length > 0;
    if (
      !ValuePickerOverride &&
      !hasFixedChoices &&
      !listsTypedValues(selectedProp) &&
      usesFreeTextValue(filter.fieldType, source)
    ) {
      return (
        <TextField
          size="small"
          placeholder="Enter text..."
          value={filter.value ?? ""}
          onChange={(e) => updateRow({ value: e.target.value })}
          sx={{ flex: "1 1 160px", minWidth: 0, maxWidth: "100%" }}
          inputProps={{
            style: { fontSize: 11, height: 12, padding: "6px 8px" },
          }}
          // A property whose value must stay out of session replay (both
          // recorders) marks its box, and only its box.
          {...(selectedProp?.blockReplay ? replayBlockProps() : {})}
        />
      );
    }

    const PickerComponent = ValuePickerOverride || ValuePicker;
    // Skills pickers read values for the filtered list's range, and File
    // read also needs the one skill the panel selects. Other pickers get
    // neither prop.
    const skillPickerProps = isSkillRow
      ? {
          skillValueRange,
          ...(filter.field === "skill.file"
            ? { fileSkillId: skillScopeId }
            : {}),
        }
      : {};
    return (
      <PickerComponent
        // A new property is a new list: what the last one read (and
        // whether it was opened) never carries over to its trigger.
        key={`${filter.fieldCategory ?? ""}:${filter.field}`}
        {...skillPickerProps}
        propertyId={filter.field}
        propertyCategory={filter.fieldCategory}
        fieldType={normalizedType}
        projectId={projectId}
        value={filter.value}
        valueTypes={filter.valueTypes}
        source={source}
        property={
          selectedProp || {
            id: filter.field,
            registryId: filter.registryId,
            category: filter.fieldCategory,
            apiColType: filter.apiColType,
            type: filter.fieldType,
            attributeTypes: filter.attributeTypes,
            attributeTypesExact: filter.attributeTypesExact,
          }
        }
        freeSoloValues={rowFreeSoloValues}
        // `singleValue` properties hold exactly one value even on list
        // operators, for screens whose query takes a scalar.
        singleSelect={
          (SINGLE_VALUE_OPS.has(safeOperator) && !isArray) ||
          Boolean(selectedProp?.singleValue)
        }
        onChange={(newVal, newValueTypes = []) =>
          updateRow(
            { value: newVal, valueTypes: newValueTypes },
            // A picker click is a complete user choice, unlike a partially
            // typed number/map/text editor. Publish it immediately so the
            // request/loading transition does not sit behind the panel's
            // general-purpose typing debounce.
            { commit: true },
          )
        }
      />
    );
  };

  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.5}
      sx={{
        width: "100%",
        minWidth: 0,
        flexWrap: "wrap",
        mb: rowHasInvalidNumeric || rowHasInvalidMap ? 1.5 : 0,
        "& .MuiInputBase-sizeSmall": { minHeight: 28 },
      }}
    >
      <Button
        ref={propertyButtonRef}
        size="small"
        variant="outlined"
        onClick={(e) => setPickerAnchor(e.currentTarget)}
        endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
        sx={{
          flex: "1 1 150px",
          minWidth: 0,
          maxWidth: { xs: "100%", sm: 180 },
          borderColor: "divider",
          color: filter.field ? "text.primary" : "text.disabled",
          justifyContent: "space-between",
        }}
      >
        <OverflowText
          text={
            selectedProp?.name || filter.fieldName || filter.field || "Property"
          }
          sx={{ fontSize: 11, maxWidth: "100%" }}
        />
      </Button>
      <PropertyPicker
        anchorEl={pickerAnchor}
        open={Boolean(pickerAnchor)}
        onClose={() => setPickerAnchor(null)}
        properties={pickerProperties}
        customProperty={rowCustomProperty}
        categories={categories}
        onSelect={handlePropertySelect}
        projectId={projectId}
        allowWorkspaceScope={allowWorkspaceScope}
        source={attributeSource || source}
        pickerSource={source}
        enableExactAttributeLookup={enableExactAttributeLookup}
        unifiedCatalogActive={unifiedCatalogActive}
        isSimulator={isSimulator}
        catalogLoading={catalogLoading}
        catalogError={catalogError}
        catalogErrorText={catalogErrorText}
        catalogPending={catalogPending}
        onCatalogRetry={onCatalogRetry}
        hasNextCatalogPage={hasNextCatalogPage}
        catalogContinuationKey={catalogContinuationKey}
        isFetchingNextCatalogPage={isFetchingNextCatalogPage}
        catalogNextPageError={catalogNextPageError}
        loadNextCatalogPage={loadNextCatalogPage}
        catalogCategoryCounts={catalogCategoryCounts}
        catalogCategoryCountsExact={catalogCategoryCountsExact}
        catalogQueryProvenance={catalogQueryProvenance}
        propertyFilter={propertyFilter}
        designed={designedPicker}
      />

      {selectedProp?.typeSelectable && (
        <Select
          size="small"
          value={filter.fieldType}
          onChange={handleTypeChange}
          sx={{
            flex: "0 1 104px",
            minWidth: 84,
            fontSize: 11,
            height: 28,
          }}
        >
          {FILTER_INPUT_TYPES.map((t) => (
            <MenuItem key={t.value} value={t.value}>
              {t.label}
            </MenuItem>
          ))}
        </Select>
      )}

      <Select
        size="small"
        value={safeOperator}
        onChange={handleOperatorChange}
        sx={{
          flex: "0 1 128px",
          minWidth: 90,
          maxWidth: { xs: "100%", sm: 150 },
          fontSize: 11,
          height: 28,
        }}
      >
        {ops.map((op) => (
          <MenuItem key={op.value} value={op.value}>
            {operatorLabel(op)}
          </MenuItem>
        ))}
      </Select>

      {renderValueInput()}

      <IconButton
        size="small"
        aria-label="Remove filter"
        onClick={() => onRemove(index)}
        sx={{ p: 0.25, flexShrink: 0, ml: "auto" }}
      >
        <Iconify icon="solar:close-linear" width={13} />
      </IconButton>
    </Stack>
  );
}

// ---------------------------------------------------------------------------
// TraceFilterPanel
// ---------------------------------------------------------------------------
const DEFAULT_ROW = {
  field: "",
  fieldCategory: "system",
  operator: "in",
  value: [],
  valueTypes: [],
};

// Basic or Query, as this viewer last chose it for a family of panels. Only
// the mode is kept, never the rows; storage may be unavailable (a private
// window), and then the panel opens on Basic.
const MODE_MEMORY_PREFIX = "filter-panel-mode:";
function readRememberedMode(key) {
  if (!key) return "basic";
  try {
    const mode = globalThis.localStorage?.getItem(MODE_MEMORY_PREFIX + key);
    return mode === "query" ? "query" : "basic";
  } catch {
    return "basic";
  }
}
function rememberMode(key, mode) {
  if (!key) return;
  try {
    globalThis.localStorage?.setItem(MODE_MEMORY_PREFIX + key, mode);
  } catch {
    // The mode is a convenience; the panel works without it.
  }
}

// "1,204 / 184,230": what the applied filters keep, of all.
const countFormat = new Intl.NumberFormat("en-US");
function MatchCount({ count }) {
  if (!count) return null;
  if (count.pending)
    return (
      <Typography
        role="status"
        sx={{ fontSize: 11, color: "text.disabled", whiteSpace: "nowrap" }}
      >
        Counting…
      </Typography>
    );
  const { matched, total, many = "sessions" } = count;
  if (!Number.isFinite(matched) || !Number.isFinite(total)) return null;
  const tip = `${countFormat.format(matched)} of ${countFormat.format(total)} ${many} match`;
  return (
    <Tooltip title={tip} arrow>
      <Typography
        role="status"
        aria-label={tip}
        data-filter-panel-match
        sx={{
          fontSize: 11,
          color: "text.secondary",
          whiteSpace: "nowrap",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        <Box component="b" sx={{ fontWeight: 600, color: "text.primary" }}>
          {countFormat.format(matched)}
        </Box>
        {` / ${countFormat.format(total)}`}
      </Typography>
    </Tooltip>
  );
}
MatchCount.propTypes = { count: PropTypes.object };

const TraceFilterPanel = ({
  anchorEl,
  open,
  onClose,
  currentFilters,
  onApply,
  filterFields,
  source = "traces",
  propertyNamespace,
  tab = null,
  projectId: projectIdProp,
  allowWorkspaceScope = false,
  properties: propertiesOverride,
  ValuePickerOverride,
  showAi = true,
  showQueryTab = true,
  // The caller's own Expression mode, shown beside Basic and Query, and the
  // mode the panel opens in (null keeps the last one).
  expressionTab = null,
  initialTab = null,
  categories: categoriesOverride,
  propertyFilter,
  operatorFilter,
  defaultOperatorForType,
  panelWidth,
  placement = "bottom-start",
  aiPlaceholder,
  // Where Ask AI grounds its answer. "smart" (Tracing) has the server read
  // the project's values; "schema" sends the panel's own properties, with
  // their choices, to the one-step build_filters mode, for a screen whose
  // fields are not trace properties.
  aiGrounding = "smart",
  defaultRow: defaultRowOverride,
  isSimulator = false,
  freeSoloValues = false,
  // Offer the Skills fields (SKILL-TRACES §7.1) when the skillTraces flag is
  // on. Panels whose filters are not sent to the list APIs (the trace
  // drawer's client-side span filter) pass false.
  skillFields = true,
  // The `{from, to}` range of the list this panel filters, when the page has
  // one (Observe). The Skills pickers read their values for that range.
  skillPickerWindow: skillValueRange,
  // Ids of the panel's own static or Skills fields to leave out. Unlike
  // propertyFilter it never touches catalog properties, so the picker keeps
  // the catalog's exact category counts. Pass an array that keeps its
  // identity between renders. It is not applied when the caller passes its
  // own properties list.
  excludeFieldIds,
  isSpansView = false,
  attributeSource: attributeSourceOverride,
  catalogError: externalCatalogError = false,
  // With `properties`: the read's failure in the server's words, and Retry;
  // and whether the read (the first or a Retry) is still running.
  catalogErrorText,
  onCatalogRetry,
  catalogLoading: externalCatalogLoading = false,
  hasNextCatalogPage: externalHasNextCatalogPage = false,
  catalogContinuationKey: externalCatalogContinuationKey = null,
  isFetchingNextCatalogPage: externalIsFetchingNextCatalogPage = false,
  catalogNextPageError: externalCatalogNextPageError = false,
  loadNextCatalogPage: externalLoadNextCatalogPage,
  catalogCategoryCounts: externalCatalogCategoryCounts = null,
  catalogCategoryCountsExact: externalCatalogCategoryCountsExact = false,
  // The host's count of what the applied filters keep, for the footer:
  // {matched, total, many} or {pending: true} while it reads.
  matchCount = null,
  // Remembers Basic or Query for the panels sharing this key.
  modeMemoryKey,
  // Value-list operators read "is" / "is one of" by how many values.
  valueListWords = false,
  // The Insights hub's panel: the property picker as its design draws it
  // (see PropertyPicker's `designed`), and each system field listed once,
  // with Trace ID first (designedPickerProperties). Off: Observe's panel.
  designedPicker = false,
  // Optional `{ label, fromSearch }`; see PropertyPicker. Off unless passed.
  customProperty,
  // A heading where the panel's reach needs saying ("Filter all
  // projects"); it also names the panel. None by default.
  title,
  filterCombinator = "and",
  onFilterCombinatorChange,
  supportsOrCombinator = false,
  orDisabledReason = "OR matching is not supported on this list yet",
  alwaysAndFields = [],
  alwaysAndReason = "Some active filters always apply with AND",
}) => {
  const { observeId: routeObserveId } = useParams();
  const skillTracesFlag = useSkillTracesEnabled();
  const skillTraces = skillTracesFlag && skillFields;
  const observeId = projectIdProp || routeObserveId;
  const skipDynamicProperties = Boolean(propertiesOverride);
  const effectivePropertyNamespace =
    propertyNamespace || defaultPropertyNamespace(tab, source);
  const dynamicPropertySource =
    isSpansView || tab === "spans" ? "spans" : "traces";
  // Voice-call rows are conversation roots, but their custom-property names
  // are still discovered from the span attribute maps.  Keep that key
  // inventory on its own `spans` cursor/cache identity while leaving
  // `source="traces"` untouched below for value discovery and list filters.
  // Conflating the two made a prior trace-key cursor/error appear as the
  // voice picker's result when users repeated the same search.
  const defaultAttributeSource =
    tab === "voiceCalls" ? "spans" : dynamicPropertySource;
  const exactAttributeSource =
    attributeSourceOverride ||
    (source === "traces" ? defaultAttributeSource : source);
  // Voice-call system fields have their own canonical identities, while their
  // eval/annotation/attribute families are derived from the related trace
  // data. The activated catalog bridges those families server-side, so keep
  // one voice_calls source for definitions and counts. The retained-key
  // compatibility cursor below remains on spans.
  const unifiedCatalogSource =
    tab === "voiceCalls" ? "voice_calls" : exactAttributeSource;
  const {
    data: dynamicProperties = [],
    isLoading: dynamicPropsLoading,
    isFetching: isFetchingDynamicProps,
    isError: dynamicPropsError,
    hasNextPage: hasNextDynamicPropsPage,
    continuationKey: dynamicPropsContinuationKey,
    fetchNextPage: fetchNextDynamicPropsPage,
    isFetchingNextPage: isFetchingNextDynamicPropsPage,
    isFetchNextPageError: isNextDynamicPropsPageError,
    categoryCounts: dynamicPropertyCategoryCounts,
    categoryCountsExact: dynamicPropertyCategoryCountsExact,
    queryProvenance: dynamicPropertyQueryProvenance,
    usesUnifiedCatalog,
  } = useTraceFilterProperties(observeId, {
    // Several pages keep trace/session/voice filter panels mounted at once.
    // Only the visible panel should read the catalog; otherwise one click can
    // fan out into multiple project, source, and attribute requests.
    enabled: !skipDynamicProperties && open,
    isSimulator,
    // Definition pages, category counts, and category continuations must keep
    // one source identity for the lifetime of the picker.
    sourceScope: unifiedCatalogSource,
    allowWorkspaceScope,
  });
  const unifiedPropertyCatalogActive = Boolean(
    !skipDynamicProperties && usesUnifiedCatalog,
  );
  // Merge: static trace fields + dynamic dashboard properties + any extra static fields
  const properties = useMemo(() => {
    if (propertiesOverride) {
      const identifiedProperties = propertiesOverride.map((property) =>
        attachPropertyRegistryIdentity(
          property,
          source,
          effectivePropertyNamespace,
        ),
      );
      return propertyFilter
        ? identifiedProperties.filter(propertyFilter)
        : identifiedProperties;
    }
    const merged = mergeTraceFilterProperties({
      tab,
      isSpansView,
      source,
      propertyNamespace: effectivePropertyNamespace,
      dynamicProperties,
      filterFields,
      skillTraces,
      excludeFieldIds,
    });
    const listed = designedPicker ? designedPickerProperties(merged) : merged;
    return propertyFilter ? listed.filter(propertyFilter) : listed;
  }, [
    designedPicker,
    dynamicProperties,
    filterFields,
    propertiesOverride,
    propertyFilter,
    effectivePropertyNamespace,
    source,
    tab,
    isSpansView,
    skillTraces,
    excludeFieldIds,
  ]);
  const propsLoading = skipDynamicProperties
    ? Boolean(externalCatalogLoading)
    : dynamicPropsLoading;
  const hasSkillProperties = useMemo(
    () => properties.some((property) => property.category === "skills"),
    [properties],
  );
  const effectiveCategories =
    categoriesOverride ??
    (hasSkillProperties ? [...CATEGORIES, SKILLS_CATEGORY] : CATEGORIES);
  const effectiveDefaultRow = defaultRowOverride || DEFAULT_ROW;
  const [activeTab, setActiveTab] = useState(() =>
    readRememberedMode(modeMemoryKey),
  );
  const chooseTab = (tab) => {
    setActiveTab(tab);
    if (tab !== "expression") rememberMode(modeMemoryKey, tab);
  };
  useEffect(() => {
    if (open && initialTab) setActiveTab(initialTab);
  }, [open, initialTab]);
  const shownTab =
    activeTab === "expression" && !expressionTab ? "basic" : activeTab;
  const [aiQuery, setAiQuery] = useState("");
  // True when the last AI query returned zero filters (shows inline hint).
  const [aiEmpty, setAiEmpty] = useState(false);
  // With schema grounding: the answers the last AI query left out, in words.
  const [aiNotice, setAiNotice] = useState("");
  // AI filter schema: exclude `attribute` category — those are typically
  // 100s–1000s of free-form keys that aren't referenced by name in natural
  // language and only slow step-1 field selection down without helping.
  const aiFilterSchema = useMemo(
    () =>
      properties
        .filter((p) => p.category !== "attribute")
        // Only fields the request's source can bind: a sessions panel's
        // trace-level System fields are refused, and one refused row
        // refuses the whole request.
        .filter((p) => aiSchemaAccepts(p.registryId, source, p.category))
        .map((p) => {
          let type = "string";
          const panelType = normalizeFieldType(p.type, p.attributeTypes);
          if (["number", "integer", "float"].includes(p.type)) {
            type = "number";
          } else if (["date", "datetime", "timestamp"].includes(p.type)) {
            type = "datetime";
          } else if (["boolean", "array", "map"].includes(panelType)) {
            // The server keeps same-field `is` rows apart on these types.
            type = panelType;
          }
          return {
            field: p.id,
            property_id: p.registryId,
            label: p.name,
            category: p.category,
            type,
            operators: getOperators(p.type).map((o) => o.value),
            ...(Array.isArray(p.choices) &&
            p.choices.length > 0 &&
            p.choices.length <= AI_SCHEMA_CHOICE_LIMIT
              ? { choices: p.choices }
              : {}),
          };
        }),
    [properties, source],
  );
  // Schema grounding: the properties Ask AI may answer with and the schema
  // built from them (buildSchemaAiFilterSchema). Null for smart grounding.
  const schemaAi = useMemo(() => {
    if (aiGrounding !== "schema") return null;
    const entries = schemaAiEntries(properties, operatorFilter);
    return {
      schema: entries.map((entry) => entry.field),
      properties: entries.map((entry) => entry.property),
    };
  }, [aiGrounding, properties, operatorFilter]);
  const {
    parseQuery: aiParseQuery,
    loading: aiLoading,
    error: aiError,
    limitMessage: aiLimitMessage,
    refusal: aiRefusal,
  } = useAIFilter(schemaAi ? schemaAi.schema : aiFilterSchema);
  const [rows, setRows] = useState([{ ...DEFAULT_ROW }]);
  // The caller's typed property gets the same registry identity as a listed
  // property with its id, so the row matches that property once it is listed.
  const typedPropertySource = useMemo(() => {
    if (typeof customProperty?.fromSearch !== "function") return undefined;
    return {
      label: customProperty.label,
      fromSearch: (text) => {
        const property = attachPropertyRegistryIdentity(
          customProperty.fromSearch(text),
          source,
          effectivePropertyNamespace,
        );
        if (!property) return null;
        return !propertyFilter || propertyFilter(property) ? property : null;
      },
    };
  }, [customProperty, source, effectivePropertyNamespace, propertyFilter]);
  // The row group each row holds, from its listed property, or from the row
  // itself for a typed property the list does not have yet.
  const rowGroups = useMemo(
    () =>
      rows.map((row) => {
        if (!row?.field) return null;
        const property = findTraceFilterProperty(properties, row);
        return (property ? property.rowGroup : row.rowGroup) || null;
      }),
    [rows, properties],
  );
  const takenRowGroupsFor = (idx) => {
    const taken = rowGroups.filter((group, i) => group && i !== idx);
    return taken.length ? taken : NO_ROW_GROUPS;
  };
  const [queryFieldSearch, setQueryFieldSearch] = useState("");
  const [pinnedQueryAttributeProperties, setPinnedQueryAttributeProperties] =
    useState([]);
  const trimmedQueryFieldSearch = queryFieldSearch.trim();
  const debouncedQueryCatalogSearch = useDebounce(
    trimmedQueryFieldSearch,
    PROPERTY_CATALOG_SEARCH_DEBOUNCE_MS,
  );
  const queryCatalogSearchSettled =
    debouncedQueryCatalogSearch === trimmedQueryFieldSearch;
  const queryCatalogFallbackScope = JSON.stringify([
    "trace-filter-query-property-picker",
    observeId || (allowWorkspaceScope ? "workspace" : ""),
    unifiedCatalogSource,
  ]);
  const queryPropertyCatalog = usePropertyCatalog({
    projectIds: observeId ? [observeId] : [],
    source: unifiedCatalogSource,
    search: debouncedQueryCatalogSearch,
    perEvalConfig: true,
    pageSize: PROPERTY_CATALOG_SEARCH_PAGE_SIZE,
    enabled: Boolean(
      unifiedPropertyCatalogActive &&
        open &&
        showQueryTab &&
        activeTab === "query" &&
        (observeId || allowWorkspaceScope) &&
        debouncedQueryCatalogSearch,
    ),
    allowLegacyNotReadyFallback: true,
    fallbackScopeKey: queryCatalogFallbackScope,
  });
  const queryCatalogProperties = useMemo(() => {
    const catalogProperties = buildTraceFilterProperties(
      queryPropertyCatalog.metrics || [],
      {
        isSimulator,
        sourceScope: unifiedCatalogSource,
      },
    );
    return propertyFilter
      ? catalogProperties.filter(propertyFilter)
      : catalogProperties;
  }, [
    isSimulator,
    propertyFilter,
    queryPropertyCatalog.metrics,
    unifiedCatalogSource,
  ]);
  const queryCatalogSearchOwnsResults = Boolean(
    unifiedPropertyCatalogActive &&
      trimmedQueryFieldSearch &&
      queryCatalogSearchSettled &&
      !queryPropertyCatalog.legacyFallbackRequired,
  );
  // Serialized snapshot of the filter set last sent to onApply. Auto-apply
  // compares against this so we only hit the API when the applyable filter set
  // actually changes — picking a field/operator with no value, or re-opening
  // the popover, yields the same set and is skipped.
  const lastAppliedRef = useRef(undefined);

  const queryAttributeLookupEnabled = Boolean(
    !unifiedPropertyCatalogActive &&
      open &&
      showQueryTab &&
      activeTab === "query" &&
      observeId &&
      (exactAttributeSource === "traces" || exactAttributeSource === "spans"),
  );
  const queryLegacyAttributeFallbackActive = Boolean(
    open &&
      showQueryTab &&
      activeTab === "query" &&
      (observeId || allowWorkspaceScope) &&
      (exactAttributeSource === "traces" || exactAttributeSource === "spans") &&
      ((queryPropertyCatalog.legacyFallbackRequired &&
        queryCatalogSearchSettled) ||
        // Same settled compatibility read as the property picker with All
        // selected; Users and Sessions keep their trace attributes on the
        // catalog.
        ((source === "traces" || source === "spans") &&
          shouldUseLegacyAttributeSearchFallback({
            unifiedCatalogActive: unifiedPropertyCatalogActive,
            open,
            hasScope: Boolean(observeId || allowWorkspaceScope),
            source: exactAttributeSource,
            search: debouncedQueryCatalogSearch,
            searchSettled: queryCatalogSearchSettled,
            catalog: queryPropertyCatalog,
          })) ||
        (!unifiedPropertyCatalogActive &&
          (allowWorkspaceScope || Boolean(debouncedQueryCatalogSearch)))),
  );
  const queryLegacyAttributeFallback = useLegacyTraceAttributeProperties(
    observeId,
    {
      enabled: queryLegacyAttributeFallbackActive,
      source: exactAttributeSource,
      search: debouncedQueryCatalogSearch,
      allowWorkspaceScope,
      isSimulator,
      propertyFilter,
    },
  );
  const queryLegacyAttributeFallbackOwnsInventory = Boolean(
    queryLegacyAttributeFallbackActive &&
      (queryLegacyAttributeFallback.isSuccess ||
        queryLegacyAttributeFallback.isError),
  );
  const {
    data: queryExactAttributeProperties = [],
    isFetching: queryAttributeLoading,
    fetchNextPage: fetchNextQueryAttributePage,
    hasNextPage: hasNextQueryAttributePage,
    isFetchingNextPage: isFetchingNextQueryAttributePage,
    isFetchNextPageError: isNextQueryAttributePageError,
    exactSearchError: queryExactAttributeSearchError,
    queryReadState: queryAttributeReadState,
    browseStatus: queryAttributeBrowseStatus,
    debouncedSearch: debouncedQueryAttributeSearch,
  } = useExactTraceAttributeProperties({
    projectId: observeId,
    search: queryFieldSearch,
    source: exactAttributeSource,
    enabled: queryAttributeLookupEnabled,
  });

  const filteredQueryExactAttributeProperties = useMemo(
    () =>
      propertyFilter
        ? queryExactAttributeProperties.filter(propertyFilter)
        : queryExactAttributeProperties,
    [propertyFilter, queryExactAttributeProperties],
  );
  const queryAttributeProperties = useMemo(
    () =>
      mergeRetainedAttributeProperties(
        filteredQueryExactAttributeProperties,
        queryLegacyAttributeFallback.data,
      ),
    [filteredQueryExactAttributeProperties, queryLegacyAttributeFallback.data],
  );
  const queryEffectiveAttributeReadState =
    queryLegacyAttributeFallbackOwnsInventory
      ? queryLegacyAttributeFallback.queryReadState
      : queryAttributeReadState;
  const queryEffectiveAttributeBrowseStatus =
    queryLegacyAttributeFallbackOwnsInventory
      ? queryLegacyAttributeFallback.browseStatus
      : queryAttributeBrowseStatus;
  const queryUsesRetainedAttributePages = shouldUseRetainedAttributePages({
    enabled:
      queryLegacyAttributeFallbackOwnsInventory || queryAttributeLookupEnabled,
    source: exactAttributeSource,
    readState: queryEffectiveAttributeReadState,
    attributes: queryAttributeProperties,
    browseStatus: queryEffectiveAttributeBrowseStatus,
  });
  const selectedQueryAttributeProperties = useMemo(
    () =>
      rows.flatMap((row) => {
        if (
          !row.field ||
          (row.fieldCategory !== "attribute" &&
            row.apiColType !== "SPAN_ATTRIBUTE")
        ) {
          return [];
        }
        return [
          {
            id: row.field,
            registryId:
              row.registryId ||
              row.property_id ||
              `custom_attribute:${row.field}`,
            name: row.fieldName || row.field,
            category: "attribute",
            rawCategory: "custom_attribute",
            type: row.fieldType || "string",
            attributeTypes: row.attributeTypes,
            attributeTypesExact: row.attributeTypesExact,
            apiColType: row.apiColType || "SPAN_ATTRIBUTE",
          },
        ];
      }),
    [rows],
  );
  const queryProperties = useMemo(() => {
    const catalogProperties = queryCatalogSearchOwnsResults
      ? mergeCatalogSearchProperties({
          baseProperties: properties,
          catalogProperties: queryCatalogProperties,
          search: trimmedQueryFieldSearch,
          hasCategorySidebar: false,
        })
      : properties;
    const discovered = mergeRetainedAttributeProperties(
      catalogProperties,
      queryAttributeProperties,
      { canonical: queryUsesRetainedAttributePages },
    );
    const selectedAttributesById = new Map();
    for (const property of [
      ...selectedQueryAttributeProperties,
      ...pinnedQueryAttributeProperties,
    ]) {
      selectedAttributesById.set(property.id, property);
    }
    const merged = mergeRetainedAttributeProperties(discovered, [
      ...selectedAttributesById.values(),
    ]);
    // The hub's Query lists the properties Basic lists: a catalog search
    // brings back "Trace Id" as Basic's "Trace ID", each System field once.
    // While a search runs, the fields Basic already lists that the search
    // names stay offered too ("trace" and "trace_id" find Trace ID), as a
    // catalog page may leave them out.
    if (!designedPicker) return merged;
    const listed = new Set(merged.map((property) => property.id));
    const kept = queryCatalogSearchOwnsResults
      ? properties.filter(
          (property) =>
            !listed.has(property.id) &&
            propertySearchMatches(property, trimmedQueryFieldSearch),
        )
      : [];
    return designedPickerProperties([...merged, ...kept]);
  }, [
    designedPicker,
    pinnedQueryAttributeProperties,
    properties,
    queryCatalogProperties,
    queryCatalogSearchOwnsResults,
    queryAttributeProperties,
    queryUsesRetainedAttributePages,
    selectedQueryAttributeProperties,
    trimmedQueryFieldSearch,
  ]);

  const queryPropertyRegistry = useMemo(
    () => buildQueryPropertyEntries(queryProperties),
    [queryProperties],
  );
  const { entries: queryPropertyEntries } = queryPropertyRegistry;

  // QueryInput needs a unique UI identity for same-id fields. The converter
  // below maps that identity back to the raw backend id before applying.
  const queryFilterFields = useMemo(
    () => queryPropertyEntries.map(queryFieldOf),
    [queryPropertyEntries],
  );
  // The properties a made token may name, read without the field search:
  // typing the next field narrows only the suggestions, so it never renames,
  // relabels or resets the tokens already made.
  const queryTokenEntries = useMemo(() => {
    const selectedById = new Map();
    for (const property of [
      ...selectedQueryAttributeProperties,
      ...pinnedQueryAttributeProperties,
    ]) {
      selectedById.set(property.id, property);
    }
    const discovered = mergeRetainedAttributeProperties(
      properties,
      queryAttributeProperties,
      { canonical: queryUsesRetainedAttributePages },
    );
    const known = mergeRetainedAttributeProperties(discovered, [
      ...selectedById.values(),
    ]);
    return buildQueryPropertyEntries(known).entries;
  }, [
    pinnedQueryAttributeProperties,
    properties,
    queryAttributeProperties,
    queryUsesRetainedAttributePages,
    selectedQueryAttributeProperties,
  ]);
  const queryFieldMap = useMemo(
    () => queryTokenFieldMap(queryTokenEntries, queryFilterFields),
    [queryTokenEntries, queryFilterFields],
  );
  // A property whose text box is kept out of session replay (see FilterRow)
  // keeps the whole Query input out too: a token can hold that text.
  const queryBlocksReplay = useMemo(
    () => properties.some((property) => property.blockReplay),
    [properties],
  );
  const queryPropertyById = useMemo(
    () => Object.fromEntries([...queryTokenEntries, ...queryPropertyEntries]),
    [queryTokenEntries, queryPropertyEntries],
  );
  const queryIdentityForFilter = useCallback(
    (filter) => {
      const known = queryTokenEntries.map(([, p]) => p);
      const property =
        findTraceFilterProperty(known, filter) ??
        findTraceFilterProperty(queryProperties, filter);
      return property ? queryPropertyIdentity(property) : filter.field;
    },
    [queryTokenEntries, queryProperties],
  );
  const queryCatalogSearchPageActive = Boolean(
    unifiedPropertyCatalogActive && queryCatalogSearchOwnsResults,
  );
  const queryCatalogSearchPending = Boolean(
    unifiedPropertyCatalogActive &&
      trimmedQueryFieldSearch &&
      !queryCatalogSearchSettled,
  );
  const queryLegacyAttributeFallbackControlsPagination = Boolean(
    queryLegacyAttributeFallbackActive &&
      (queryPropertyCatalog.legacyFallbackRequired ||
        queryLegacyAttributeFallbackOwnsInventory),
  );
  // After a settled empty catalog search the field list waits on the
  // fallback read, so report it as loading instead of "No options".
  const queryLegacyAttributeFallbackPending = Boolean(
    queryLegacyAttributeFallbackActive &&
      !queryLegacyAttributeFallbackOwnsInventory &&
      (queryLegacyAttributeFallback.isLoading ||
        queryLegacyAttributeFallback.isFetching),
  );
  const queryHasNextFieldPage = queryLegacyAttributeFallbackControlsPagination
    ? Boolean(queryLegacyAttributeFallback.hasNextPage)
    : unifiedPropertyCatalogActive
      ? Boolean(
          !queryCatalogSearchPending &&
            (queryCatalogSearchPageActive
              ? queryPropertyCatalog.hasNextPage
              : hasNextDynamicPropsPage),
        )
      : Boolean(hasNextQueryAttributePage);
  const queryIsFetchingNextFieldPage =
    queryLegacyAttributeFallbackControlsPagination
      ? Boolean(queryLegacyAttributeFallback.isFetchingNextPage)
      : unifiedPropertyCatalogActive
        ? queryCatalogSearchPageActive
          ? queryPropertyCatalog.isFetchingNextPage
          : isFetchingNextDynamicPropsPage
        : isFetchingNextQueryAttributePage;
  const queryFieldPageError = queryLegacyAttributeFallbackControlsPagination
    ? Boolean(
        queryLegacyAttributeFallback.isError ||
          queryLegacyAttributeFallback.isFetchNextPageError,
      )
    : unifiedPropertyCatalogActive
      ? queryCatalogSearchPageActive
        ? Boolean(
            queryPropertyCatalog.isError ||
              queryPropertyCatalog.isFetchNextPageError ||
              queryPropertyCatalog.cursorChainStopped,
          )
        : Boolean(dynamicPropsError || isNextDynamicPropsPageError)
      : Boolean(
          isNextQueryAttributePageError || queryExactAttributeSearchError,
        );
  const loadNextQueryFieldPage = useSingleFlightPageRequest({
    identity: JSON.stringify([
      observeId,
      exactAttributeSource,
      queryLegacyAttributeFallbackControlsPagination
        ? "legacy-search"
        : unifiedPropertyCatalogActive
          ? queryCatalogSearchPageActive
            ? "catalog-search"
            : "catalog-base"
          : "retained",
      queryCatalogSearchPageActive
        ? debouncedQueryCatalogSearch
        : debouncedQueryAttributeSearch,
    ]),
    enabled: queryHasNextFieldPage && !queryIsFetchingNextFieldPage,
    request: queryLegacyAttributeFallbackControlsPagination
      ? queryLegacyAttributeFallback.fetchNextPage
      : unifiedPropertyCatalogActive
        ? queryCatalogSearchPageActive
          ? queryPropertyCatalog.fetchNextPage
          : fetchNextDynamicPropsPage
        : fetchNextQueryAttributePage,
  });

  // Query tab — fetch values for the selected field
  const [queryField, setQueryField] = useState(null);
  const [queryValueSearch, setQueryValueSearch] = useState({
    field: null,
    value: "",
  });
  const queryScopeKey = JSON.stringify([
    observeId || (allowWorkspaceScope ? "workspace" : ""),
    source,
    exactAttributeSource,
    unifiedCatalogSource,
  ]);
  const [queryStateScopeKey, setQueryStateScopeKey] = useState(queryScopeKey);
  const queryStateIsCurrent = queryStateScopeKey === queryScopeKey;
  const activeQueryField = queryStateIsCurrent ? queryField : null;
  const activeQueryValueSearch = queryStateIsCurrent
    ? queryValueSearch
    : { field: null, value: "" };
  useEffect(() => {
    setQueryFieldSearch("");
    setPinnedQueryAttributeProperties([]);
    setQueryField(null);
    setQueryValueSearch({ field: null, value: "" });
    setQueryStateScopeKey(queryScopeKey);
  }, [queryScopeKey]);
  const debouncedQueryValueSearch = useDebounce(
    activeQueryValueSearch,
    FILTER_VALUE_SEARCH_DEBOUNCE_MS,
  );
  const queryFieldProp = queryPropertyById[activeQueryField];
  const queryMetricType = (() => {
    const cat = queryFieldProp?.category || "system";
    if (source === "dataset") return "custom_column";
    if (cat === "system") return "system_metric";
    if (cat === "eval") return "eval_metric";
    if (cat === "annotation") return "annotation_metric";
    if (cat === "attribute") return "custom_attribute";
    return "system_metric";
  })();
  const queryValueSource = filterValueTransportSource(
    source === "dataset" ? "dataset_column" : source,
    queryMetricType,
    queryFieldProp?.registryId,
  );
  const queryValueMetricName = filterValueAdapterMetricName(
    queryValueSource,
    queryFieldProp?.id || activeQueryField || "",
    queryMetricType,
  );
  const isQuerySessionFreeTextField =
    queryValueSource === "sessions" &&
    SESSION_FREE_TEXT_FIELDS.has(queryFieldProp?.id || activeQueryField || "");
  const queryValuePropertyId = buildPropertyRegistryId({
    propertyId: queryFieldProp?.registryId,
    metricName: queryValueMetricName,
    metricType: queryMetricType,
    source: queryValueSource,
  });
  const shouldFetchQueryValues = Boolean(
    readsRemoteFilterValues(source) &&
      open &&
      activeTab === "query" &&
      activeQueryField &&
      !isQuerySessionFreeTextField &&
      (!queryFieldProp?.choices?.length ||
        (queryFieldProp?.category === "annotation" &&
          queryFieldProp?.type === "categorical")),
  );
  const effectiveQueryValueSearch =
    debouncedQueryValueSearch?.field === activeQueryField
      ? debouncedQueryValueSearch.value
      : "";
  const effectiveQueryValueSearchGesture =
    activeQueryValueSearch?.field === activeQueryField
      ? activeQueryValueSearch.value
      : "";
  const {
    data: queryValueOptions = [],
    isLoading: queryValuesLoading,
    isError: queryValuesError,
    queryReadState: queryValuesReadState,
    fetchNextPage: fetchNextQueryValuesPage,
    hasNextPage: hasNextQueryValuesPage,
    isFetchingNextPage: isFetchingNextQueryValuesPage,
    isFetchNextPageError: isNextQueryValuesPageError,
    cursorChainStopped: queryValueCursorStopped,
    retryFreshPage: retryQueryValues,
    isRetryingFreshPage: isRetryingQueryValues,
    refetch: refetchQueryValues,
  } = useDashboardFilterValues({
    propertyId: queryValuePropertyId,
    metricName: queryValueMetricName,
    metricType: queryMetricType,
    projectIds: source === "dataset" ? [] : observeId ? [observeId] : [],
    datasetId: source === "dataset" ? observeId : undefined,
    source: queryValueSource,
    search: [
      "custom_attribute",
      "system_metric",
      "annotation_metric",
      "eval_metric",
    ].includes(queryMetricType)
      ? effectiveQueryValueSearch
      : "",
    searchGesture: [
      "custom_attribute",
      "system_metric",
      "annotation_metric",
      "eval_metric",
    ].includes(queryMetricType)
      ? effectiveQueryValueSearchGesture
      : "",
    // System, eval, and annotation values must use the same signed-cursor
    // contract as custom attributes. A missing page_size enters the legacy
    // non-pageable branch and can exceed the property picker's five-second SLA.
    pageSize: FILTER_VALUE_PAGE_SIZE,
    attributeType:
      queryMetricType === "custom_attribute"
        ? queryFieldProp?.attributeTypesExact === true &&
          queryFieldProp?.attributeTypes?.length === 1
          ? queryFieldProp?.type === "text"
            ? "string"
            : ["float", "integer"].includes(queryFieldProp?.type)
              ? "number"
              : queryFieldProp?.type
          : undefined
        : undefined,
    enabled: shouldFetchQueryValues,
  });
  const loadNextQueryValuesPage = useSingleFlightPageRequest({
    identity: JSON.stringify([
      observeId,
      source,
      activeQueryField,
      effectiveQueryValueSearch,
    ]),
    enabled:
      Boolean(
        hasNextQueryValuesPage || queryValuesError || queryValueCursorStopped,
      ) &&
      !isFetchingNextQueryValuesPage &&
      !isRetryingQueryValues,
    request: () =>
      hasNextQueryValuesPage
        ? fetchNextQueryValuesPage()
        : (retryQueryValues || refetchQueryValues)?.(),
  });
  const queryValuesMessage = getFilterValueReadMessage(
    queryValuesError || isNextQueryValuesPageError
      ? "error"
      : queryValuesReadState,
  );
  // Names the Query token that added no row because its row group was held.
  const [queryNotice, setQueryNotice] = useState("");
  // Bumped when a Query token adds no row, so the input drops that token
  // even when the rows it gets back read the same as before.
  const [queryTokensReset, setQueryTokensReset] = useState(0);

  useEffect(() => {
    if (open) {
      setQueryNotice("");
      if (currentFilters?.length) {
        // Enrich rows with fieldCategory and fieldType from properties lookup
        const enriched = currentFilters.map((f) => {
          const prop = findTraceFilterProperty(properties, f);
          const fieldType = f.fieldType || prop?.type || "string";
          // Preserve valid operators, including negative native ID membership.
          const hydratedOp =
            (fieldType === "string" || fieldType === "text") &&
            HYDRATE_STRING_OP[f.operator]
              ? HYDRATE_STRING_OP[f.operator]
              : f.operator;
          // Scalar legacy `equals` value → array for the multi-select picker.
          let value = f.value;
          if (
            hydratedOp !== f.operator &&
            LIST_VALUE_OPS.has(hydratedOp) &&
            !Array.isArray(value)
          ) {
            value =
              value === "" || value === null || value === undefined
                ? []
                : [value];
          }
          return normalizeFilterRowOperator({
            ...f,
            registryId: f.registryId || f.property_id || prop?.registryId,
            fieldCategory: resolveFieldCategory(f.fieldCategory, prop),
            fieldName: f.fieldName || prop?.name,
            fieldType,
            attributeTypes: f.attributeTypes || prop?.attributeTypes,
            attributeTypesExact:
              f.attributeTypesExact ?? prop?.attributeTypesExact,
            apiColType: f.apiColType || prop?.apiColType,
            operator: hydratedOp,
            value,
            valueTypes: f.valueTypes,
          });
        });
        // A saved row the field cannot negate is left out (null).
        const kept = enriched.filter(Boolean);
        setRows(kept.length ? kept : [{ ...effectiveDefaultRow }]);
        // Seed last-applied with the already-applied set so the first
        // auto-apply pass after opening doesn't refire the same filters.
        lastAppliedRef.current = serializeFilterSet(computeValidFilters(kept));
      } else {
        const initialRows = [{ ...effectiveDefaultRow }];
        setRows(initialRows);
        lastAppliedRef.current = serializeFilterSet(
          computeValidFilters(initialRows),
        );
      }
    }
    // Initialize rows only when the popover OPENS. With auto-apply, picking a
    // value pushes to currentFilters; if this effect also re-ran on
    // currentFilters it would reset rows and "unchoose" the value (feedback
    // loop). While open, local rows are the source of truth.
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  const queryInputRef = useRef(null);

  // The row group of a row whose property the Query fields do not list (a
  // typed property): the row keeps the group itself, and so does its token.
  const rowGroupByQueryField = useMemo(() => {
    const groups = {};
    rows.forEach((row) => {
      if (row?.field && row.rowGroup)
        groups[queryIdentityForFilter(row)] = row.rowGroup;
    });
    return Object.keys(groups).length ? groups : NO_ROW_GROUPS_BY_FIELD;
  }, [rows, queryIdentityForFilter]);

  // Pure converter: query-input tokens → FilterRow shape. Extracted so the
  // query-apply path can run it directly against tokens that were just
  // flushed from QueryInput, without waiting for the setRows state cycle.
  // A token whose row group an earlier token holds adds no row (the first is
  // kept); `dropped` names those tokens. Without row groups every token is a
  // row, as before.
  const convertQueryTokens = useCallback(
    (tokens) => {
      const heldGroups = new Set();
      const dropped = [];
      const converted = tokens.flatMap((t) => {
        const queryFieldDef = queryFieldMap[t.field];
        const prop = queryPropertyById[t.field];
        const rowGroup = prop?.rowGroup || rowGroupByQueryField[t.field];
        if (rowGroup) {
          if (heldGroups.has(rowGroup)) {
            dropped.push(queryFieldDef?.label || prop?.name || t.field);
            return [];
          }
          heldGroups.add(rowGroup);
        }
        const fieldType =
          queryFieldDef?.panelType ||
          prop?.type ||
          (queryFieldDef?.type === "enum" ? "categorical" : "string");
        const value = NO_VALUE_OPS.has(t.operator)
          ? ""
          : normalizeFieldType(fieldType) === "map"
            ? t.value
            : Array.isArray(t.value)
              ? t.value
              : [t.value];
        return [
          {
            field: prop?.id || t.field,
            registryId:
              prop?.registryId ||
              prop?.property_id ||
              queryFieldDef?.registryId ||
              queryFieldDef?.property_id,
            fieldName: prop?.name || queryFieldDef?.label,
            fieldCategory: resolveFieldCategory(
              undefined,
              prop || queryFieldDef,
            ),
            fieldType,
            attributeTypes:
              prop?.attributeTypes || queryFieldDef?.attributeTypes,
            attributeTypesExact:
              prop?.attributeTypesExact ?? queryFieldDef?.attributeTypesExact,
            apiColType: prop?.apiColType || queryFieldDef?.apiColType,
            operator: QUERY_TO_BASIC_OP[t.operator] || t.operator,
            valueTypes: t.valueTypes,
            value,
            // The Basic tab reads the group from the row when its property
            // is not listed, as for a row it made itself.
            ...(rowGroup ? { rowGroup } : {}),
          },
        ];
      });
      return { rows: converted, dropped };
    },
    [queryFieldMap, queryPropertyById, rowGroupByQueryField],
  );
  const queryTokensToRows = useCallback(
    (tokens) => convertQueryTokens(tokens).rows,
    [convertQueryTokens],
  );

  const handleQueryTokensChange = useCallback(
    (tokens) => {
      const { rows: converted, dropped } = convertQueryTokens(tokens);
      // The token that added no row is named under the input, where the tab
      // shows its other messages. The reset bump makes the input take its
      // tokens from the converted rows, so the dropped token leaves it even
      // when those rows read the same as before.
      setQueryNotice(
        dropped.length
          ? `${dropped[0]} was not added: it can't be combined with a filter already set.`
          : "",
      );
      if (dropped.length) setQueryTokensReset((count) => count + 1);
      setRows(converted.length ? converted : [{ ...effectiveDefaultRow }]);
    },
    [effectiveDefaultRow, convertQueryTokens],
  );

  const queryGetOperators = useCallback(
    (type, field) => {
      const ops = getOperatorsForFilter(
        { field: queryPropertyById[field]?.id || field, fieldType: type },
        queryPropertyById[field],
      );
      const allowed = operatorFilter ? ops.filter(operatorFilter) : ops;
      return allowed.map((op) => {
        const named =
          // The hub reads a value list as Basic and the chips do ("is").
          valueListWords && LIST_VALUE_WORDS[op.value]
            ? { ...op, label: LIST_VALUE_WORDS[op.value][0] }
            : op;
        return NO_VALUE_OPS.has(op.value) ? { ...named, noValue: true } : named;
      });
    },
    [operatorFilter, queryPropertyById, valueListWords],
  );

  // Auto-apply: filters take effect as soon as a value is chosen (debounced),
  // so there's no Apply button — only Clear all. We apply WITHOUT closing the
  // popover so the user can keep adjusting filters and see them apply live.
  const autoApplyTimerRef = useRef(null);
  // ObserveToolbar adapts this callback inline. Keep the latest implementation
  // without making its changing identity restart the debounce; graph/query
  // progress renders can otherwise postpone a committed filter indefinitely.
  const onApplyRef = useRef(onApply);
  onApplyRef.current = onApply;
  // Apply only when the resulting filter set differs from the last one sent.
  const applyIfChanged = useCallback((sourceRows) => {
    // Hold while a typed editor is incomplete so partial values do not
    // auto-fire or drop the last valid, already-applied filter.
    if (hasIncompleteNumericRow(sourceRows) || hasIncompleteMapRow(sourceRows))
      return;
    const next = computeValidFilters(sourceRows);
    const serialized = serializeFilterSet(next);
    if (serialized === lastAppliedRef.current) return;
    lastAppliedRef.current = serialized;
    onApplyRef.current(next);
  }, []);

  // A row changed or removed by hand ends the last Ask AI answer's notice,
  // which describes rows as that answer left them.
  const handleChange = useCallback(
    (idx, updated, { commit = false } = {}) => {
      const nextRows = rows.map((r, i) => (i === idx ? updated : r));
      setRows(nextRows);
      setAiNotice("");
      if (!commit) return;
      if (autoApplyTimerRef.current) {
        clearTimeout(autoApplyTimerRef.current);
        autoApplyTimerRef.current = null;
      }
      applyIfChanged(nextRows);
    },
    [applyIfChanged, rows],
  );

  const handleRemove = useCallback(
    (idx) => {
      const next = rows.filter((_, i) => i !== idx);
      const nextRows = next.length ? next : [{ ...effectiveDefaultRow }];
      setRows(nextRows);
      setAiNotice("");
      if (autoApplyTimerRef.current) {
        clearTimeout(autoApplyTimerRef.current);
        autoApplyTimerRef.current = null;
      }
      applyIfChanged(nextRows);
    },
    [applyIfChanged, effectiveDefaultRow, rows],
  );

  useEffect(() => {
    if (!open) return undefined;
    if (autoApplyTimerRef.current) clearTimeout(autoApplyTimerRef.current);
    autoApplyTimerRef.current = setTimeout(
      () => applyIfChanged(rows),
      FILTER_AUTO_APPLY_DEBOUNCE_MS,
    );
    return () => {
      if (autoApplyTimerRef.current) clearTimeout(autoApplyTimerRef.current);
    };
  }, [rows, open, applyIfChanged]); // eslint-disable-line react-hooks/exhaustive-deps

  // Flush pending apply on close; bypass ref lets programmatic applies skip it.
  const wasOpenRef = useRef(open);
  const bypassNextCloseFlushRef = useRef(false);
  useEffect(() => {
    if (wasOpenRef.current && !open) {
      if (bypassNextCloseFlushRef.current) {
        bypassNextCloseFlushRef.current = false;
        wasOpenRef.current = open;
        return;
      }
      if (autoApplyTimerRef.current) {
        clearTimeout(autoApplyTimerRef.current);
        autoApplyTimerRef.current = null;
      }
      const flushed = queryInputRef.current?.flushPartial?.();
      if (flushed && flushed.length) {
        const flushedRows = queryTokensToRows(flushed);
        setRows(flushedRows);
        applyIfChanged(flushedRows);
      } else {
        applyIfChanged(rows);
      }
    }
    wasOpenRef.current = open;
  }, [open, rows, applyIfChanged, queryTokensToRows]);

  const handleClear = useCallback(() => {
    setRows([{ ...effectiveDefaultRow }]);
    lastAppliedRef.current = serializeFilterSet(null);
    onFilterCombinatorChange?.("and");
    onApply(null);
    onClose();
  }, [onApply, onClose, effectiveDefaultRow, onFilterCombinatorChange]);
  // Whether any row is a whole filter (a property and, unless its operator
  // takes none, a value that reads: never "abc" in a number box): Clear all
  // and the match count wait for one.
  const hasCompleteFilter = Boolean(
    computeValidFilters(
      rows.filter(
        (row) => !hasIncompleteNumericRow([row]) && !hasIncompleteMapRow([row]),
      ),
    ),
  );
  // The count shows for a whole filter, and keeps showing while a row being
  // edited holds the filters already applied (a range with one end).
  const holdingApplied =
    lastAppliedRef.current !== serializeFilterSet(null) &&
    (hasIncompleteNumericRow(rows) || hasIncompleteMapRow(rows));
  const shownMatchCount =
    hasCompleteFilter || holdingApplied ? matchCount : null;

  const handleAiFilter = useCallback(async () => {
    if (!aiQuery.trim()) return;
    setAiEmpty(false);
    setAiNotice("");
    let aiFilters;
    try {
      if (schemaAi) {
        // The hook's one-step build_filters request: the query and the
        // schema, no project and no smart options.
        aiFilters = await aiParseQuery(aiQuery);
      } else {
        aiFilters = await aiParseQuery(aiQuery, {
          smart: true,
          projectId: observeId,
          source,
        });
      }
    } catch {
      return;
    }
    if (schemaAi) {
      const { rows: answerRows, dropped } = mergeSchemaAiAnswer({
        answer: aiFilters,
        rows: computeValidFilters(rows) || [],
        properties,
        schemaProperties: schemaAi.properties,
        operatorFilter,
        source,
      });
      if (!answerRows) {
        setAiEmpty(true);
        return;
      }
      const validFilters = computeValidFilters(answerRows);
      setRows(answerRows);
      lastAppliedRef.current = serializeFilterSet(validFilters);
      onApply(validFilters);
      setAiQuery("");
      // An answer left out is named under the box, so the panel stays open
      // with the rows that were added.
      if (dropped.length) {
        setAiNotice(schemaAiLeftOutNotice(dropped));
        return;
      }
      bypassNextCloseFlushRef.current = true;
      onClose();
      return;
    }
    const aiRows = aiFilters
      .map((f) => {
        // Attribute fields are intentionally excluded from aiFilterSchema;
        // keep same-id raw attributes from hijacking an AI-selected system id.
        const prop = f.property_id
          ? properties.find(
              (property) =>
                property.registryId === f.property_id &&
                property.category !== "attribute",
            )
          : properties.find(
              (property) =>
                property.id === f.field && property.category !== "attribute",
            );
        const fieldType = prop?.type || "string";
        const row = {
          field: prop?.id || f.field,
          registryId: f.property_id || prop?.registryId,
          fieldCategory: resolveFieldCategory(undefined, prop),
          fieldType,
          apiColType: prop?.apiColType,
          operator: f.operator || DEFAULT_OP_FOR_TYPE[fieldType] || "equals",
          value: Array.isArray(f.value) ? f.value : [f.value],
        };
        // A negated answer the property has no negation for is left out
        // rather than read as its positive.
        return normalizeFilterRowOperator(row, prop) ? row : null;
      })
      .filter(Boolean);
    if (aiRows.length > 0) {
      // Additive: append AI rows to existing valid filters, no dedup.
      const merged = [...(computeValidFilters(rows) || []), ...aiRows];
      const validFilters = computeValidFilters(merged);
      setRows(merged);
      lastAppliedRef.current = serializeFilterSet(validFilters);
      onApply(validFilters);
      setAiQuery("");
      bypassNextCloseFlushRef.current = true;
      onClose();
    } else {
      setAiEmpty(true);
    }
  }, [
    aiQuery,
    aiParseQuery,
    schemaAi,
    observeId,
    source,
    properties,
    operatorFilter,
    rows,
    onApply,
    onClose,
  ]);

  // The left-out answers belong to the last query; closing the panel ends it.
  useEffect(() => {
    if (!open) setAiNotice("");
  }, [open]);

  // File read lists the files of the one skill the Skill rows select.
  const fileReadSkillId = selectedSkillId(rows);

  return (
    <Popover
      open={open}
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{
        vertical: "bottom",
        horizontal: placement === "bottom-end" ? "right" : "left",
      }}
      transformOrigin={{
        vertical: "top",
        horizontal: placement === "bottom-end" ? "right" : "left",
      }}
      slotProps={{
        paper: {
          ...(title && { role: "dialog", "aria-label": title }),
          sx: {
            width: { xs: "calc(100vw - 24px)", sm: panelWidth || 560 },
            maxWidth: "calc(100vw - 24px)",
            borderRadius: "10px",
            mt: 0.5,
            p: 1,
            overflowX: "hidden",
          },
        },
      }}
    >
      <Stack spacing={0}>
        {title && (
          <Typography
            variant="m3"
            component="h2"
            sx={{ px: 0.5, pt: 0.25, pb: 1, fontWeight: 500 }}
          >
            {title}
          </Typography>
        )}
        {/* AI input */}
        {showAi && (
          <>
            <TextField
              size="small"
              fullWidth
              placeholder={
                aiLoading
                  ? "Parsing with AI..."
                  : aiPlaceholder ||
                    "Ask AI — e.g. 'show traces with errors on gpt-4'"
              }
              value={aiQuery}
              onChange={(e) => {
                setAiQuery(e.target.value);
                setAiEmpty(false);
                setAiNotice("");
              }}
              // A name of its own: the placeholder changes while it parses.
              inputProps={{ "aria-label": "Ask AI" }}
              disabled={aiLoading}
              // A sentence can quote the text of a property kept out of
              // session replay, so the box is kept out too.
              {...(queryBlocksReplay ? replayBlockProps() : {})}
              onKeyDown={(e) => {
                if (e.key === "Enter") handleAiFilter();
              }}
              InputProps={{
                startAdornment: (
                  <InputAdornment position="start">
                    <Iconify
                      icon={
                        aiLoading
                          ? "solar:refresh-linear"
                          : "solar:stars-minimalistic-linear"
                      }
                      width={16}
                      sx={{
                        color: "primary.main",
                        ...(aiLoading
                          ? {
                              animation: "spin 1s linear infinite",
                              "@keyframes spin": {
                                from: { transform: "rotate(0deg)" },
                                to: { transform: "rotate(360deg)" },
                              },
                            }
                          : {}),
                      }}
                    />
                  </InputAdornment>
                ),
                endAdornment:
                  aiQuery.trim() && !aiLoading ? (
                    <InputAdornment position="end">
                      <IconButton
                        size="small"
                        aria-label="Apply AI filter"
                        onClick={handleAiFilter}
                        sx={{ p: 0.25 }}
                      >
                        <Iconify icon="solar:arrow-right-linear" width={14} />
                      </IconButton>
                    </InputAdornment>
                  ) : null,
                sx: { fontSize: 11, height: 32 },
              }}
            />
            {aiError && (
              <Typography
                variant="caption"
                sx={{ fontSize: 11, color: "text.secondary", px: 0.5 }}
              >
                {/* A rate limit says which budget ran out and how long to
                    wait; a request the server refused says what to change;
                    only an outage or a timeout is "unavailable". */}
                {aiLimitMessage ||
                  aiRefusal ||
                  "AI unavailable, use filters below"}
              </Typography>
            )}
            {aiEmpty && !aiError && !aiLoading && (
              <Typography
                role="status"
                variant="caption"
                sx={{ fontSize: 11, color: "text.secondary", px: 0.5 }}
              >
                Could not derive filters from that query. Try rephrasing or add
                a filter manually below.
              </Typography>
            )}
            {aiNotice && !aiError && !aiLoading && (
              <Typography
                role="status"
                variant="s1"
                color="text.secondary"
                sx={{ px: 0.5 }}
              >
                {aiNotice}
              </Typography>
            )}
          </>
        )}

        {/* Tabs */}
        {showQueryTab && (
          <Tabs
            value={shownTab}
            onChange={(_, v) => {
              chooseTab(v);
              // The notices are about the last Query edit and the last Ask
              // AI answer; another tab ends them.
              setQueryNotice("");
              setAiNotice("");
            }}
            sx={{
              boxShadow: "none",
              borderBottom: "1px solid",
              borderColor: "divider",
              "& .MuiTab-root": {
                minWidth: 0,
              },
            }}
          >
            <Tab value="basic" label="Basic" />
            <Tab value="query" label="Query" />
            {expressionTab && <Tab value="expression" label="Expression" />}
          </Tabs>
        )}

        {/* Basic tab */}
        {(shownTab === "basic" || !showQueryTab) && (
          <Box sx={{ px: 0.5, pt: 0.25 }}>
            {rows.length >= 2 && (() => {
              const alwaysAndSet = new Set(alwaysAndFields || []);
              const hasAlwaysAndFilter =
                alwaysAndSet.size > 0 &&
                rows.some((r) => r.field && alwaysAndSet.has(r.field));
              const combinatorDisabled =
                !supportsOrCombinator || hasAlwaysAndFilter;
              const effectiveCombinator = combinatorDisabled
                ? "and"
                : filterCombinator === "or"
                  ? "or"
                  : "and";
              const disabledMessage = !supportsOrCombinator
                ? orDisabledReason
                : hasAlwaysAndFilter
                  ? alwaysAndReason
                  : "";
              return (
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{ mb: 1.25, flexWrap: "wrap" }}
                  data-testid="filter-combinator-bar"
                >
                  <Typography variant="caption" color="text.secondary">
                    Match
                  </Typography>
                  <Tooltip title={disabledMessage}>
                    <span>
                      <ToggleButtonGroup
                        size="small"
                        exclusive
                        value={effectiveCombinator}
                        disabled={combinatorDisabled}
                        onChange={(_, next) => {
                          if (next && !combinatorDisabled) {
                            onFilterCombinatorChange?.(next);
                          }
                        }}
                        aria-label="Filter combinator"
                        data-testid="filter-combinator-toggle"
                      >
                        <ToggleButton
                          value="and"
                          aria-label="Match all filters (AND)"
                        >
                          AND
                        </ToggleButton>
                        <ToggleButton
                          value="or"
                          aria-label="Match any filter (OR)"
                        >
                          OR
                        </ToggleButton>
                      </ToggleButtonGroup>
                    </span>
                  </Tooltip>
                  {combinatorDisabled && disabledMessage && (
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      data-testid="filter-combinator-reason"
                    >
                      {disabledMessage}
                    </Typography>
                  )}
                </Stack>
              );
            })()}
            <Stack spacing={1}>
              {propsLoading && (
                <Box
                  role="status"
                  sx={{ display: "flex", alignItems: "center", gap: 0.75 }}
                >
                  <CircularProgress size={14} />
                  <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
                    Loading properties…
                  </Typography>
                </Box>
              )}
              {rows.map((row, idx) => (
                <FilterRow
                  key={idx}
                  filter={row}
                  index={idx}
                  properties={properties}
                  projectId={observeId}
                  skillScopeId={fileReadSkillId}
                  skillValueRange={skillValueRange}
                  allowWorkspaceScope={allowWorkspaceScope}
                  valueListWords={valueListWords}
                  designedPicker={designedPicker}
                  onChange={handleChange}
                  onRemove={handleRemove}
                  source={source}
                  ValuePickerOverride={ValuePickerOverride}
                  categories={effectiveCategories}
                  freeSoloValues={freeSoloValues}
                  operatorFilter={operatorFilter}
                  defaultOperatorForType={defaultOperatorForType}
                  // Under the unified catalog the picker offers "Use exact
                  // attribute" once the catalog search has settled empty.
                  enableExactAttributeLookup={Boolean(
                    observeId &&
                      (exactAttributeSource === "traces" ||
                        exactAttributeSource === "spans"),
                  )}
                  unifiedCatalogActive={unifiedPropertyCatalogActive}
                  catalogQueryProvenance={dynamicPropertyQueryProvenance}
                  isSimulator={isSimulator}
                  catalogLoading={Boolean(
                    propsLoading ||
                      (!skipDynamicProperties &&
                        isFetchingDynamicProps &&
                        !isFetchingNextDynamicPropsPage),
                  )}
                  catalogError={
                    skipDynamicProperties
                      ? externalCatalogError
                      : dynamicPropsError
                  }
                  catalogErrorText={
                    skipDynamicProperties ? catalogErrorText : null
                  }
                  catalogPending={skipDynamicProperties && propsLoading}
                  onCatalogRetry={
                    skipDynamicProperties ? onCatalogRetry : undefined
                  }
                  hasNextCatalogPage={
                    skipDynamicProperties
                      ? externalHasNextCatalogPage
                      : hasNextDynamicPropsPage
                  }
                  catalogContinuationKey={
                    skipDynamicProperties
                      ? externalCatalogContinuationKey
                      : dynamicPropsContinuationKey
                  }
                  isFetchingNextCatalogPage={
                    skipDynamicProperties
                      ? externalIsFetchingNextCatalogPage
                      : isFetchingNextDynamicPropsPage
                  }
                  catalogNextPageError={
                    skipDynamicProperties
                      ? externalCatalogNextPageError
                      : isNextDynamicPropsPageError
                  }
                  loadNextCatalogPage={
                    skipDynamicProperties
                      ? externalLoadNextCatalogPage
                      : fetchNextDynamicPropsPage
                  }
                  catalogCategoryCounts={
                    skipDynamicProperties
                      ? externalCatalogCategoryCounts
                      : dynamicPropertyCategoryCounts
                  }
                  catalogCategoryCountsExact={
                    skipDynamicProperties
                      ? externalCatalogCategoryCountsExact
                      : dynamicPropertyCategoryCountsExact
                  }
                  attributeSource={
                    unifiedPropertyCatalogActive
                      ? unifiedCatalogSource
                      : exactAttributeSource
                  }
                  propertyFilter={propertyFilter}
                  customProperty={typedPropertySource}
                  takenRowGroups={takenRowGroupsFor(idx)}
                />
              ))}
            </Stack>
            <Stack
              direction="row"
              justifyContent="space-between"
              alignItems="center"
              sx={{ mt: 1.5, gap: 1, flexWrap: "wrap" }}
            >
              <Button
                size="small"
                startIcon={<Iconify icon="solar:add-linear" width={13} />}
                onClick={() =>
                  setRows((prev) => [...prev, { ...effectiveDefaultRow }])
                }
                sx={{
                  color: "text.secondary",
                }}
              >
                Add filter
              </Button>
              <Stack
                direction="row"
                spacing={1}
                alignItems="center"
                sx={{ ml: "auto" }}
              >
                <MatchCount count={shownMatchCount} />
                {/* In the Insights hub (designedPicker), Clear all waits for a
                    complete filter; Observe/Develop/Skills keep it visible so
                    partial property selections and panel sheets clear cleanly. */}
                {(!designedPicker || hasCompleteFilter) && (
                  <Button
                    size="small"
                    data-filter-panel-action="clear"
                    onClick={handleClear}
                  >
                    Clear all
                  </Button>
                )}
              </Stack>
            </Stack>
          </Box>
        )}

        {/* Expression tab — the caller's own content */}
        {showQueryTab && shownTab === "expression" && (
          <Box sx={{ px: 0.5, pt: 0.25 }}>{expressionTab}</Box>
        )}

        {/* Query tab — inline token builder using same properties from dashboard API */}
        {showQueryTab && activeTab === "query" && (
          <Box sx={{ px: 0.5, pt: 0.25 }}>
            <QueryInput
              key={queryScopeKey}
              ref={queryInputRef}
              filterFields={queryFilterFields}
              fieldMap={queryFieldMap}
              getOperators={queryGetOperators}
              blockReplay={queryBlocksReplay}
              // The group a row of an unlisted (typed) property holds, so
              // the field list leaves that group out too.
              heldRowGroups={rowGroupByQueryField}
              resetKey={queryTokensReset}
              // The hub's design shows its tokens side by side, no AND.
              showJoiner={!valueListWords}
              onApply={handleQueryTokensChange}
              initialTokens={rows
                .filter((r) => {
                  if (!r.field) return false;
                  const normalized = normalizeFilterRowOperator(r);
                  if (!normalized) return false;
                  if (NO_VALUE_OPS.has(normalized.operator)) return true;
                  return Array.isArray(r.value)
                    ? r.value.length > 0
                    : r.value !== "" &&
                        r.value !== undefined &&
                        r.value !== null;
                })
                .map((r) => {
                  const normalizedRow = normalizeFilterRowOperator(r);
                  const value =
                    normalizeFieldType(r.fieldType) === "map" &&
                    isPlainObject(r.value)
                      ? JSON.stringify(r.value)
                      : Array.isArray(r.value)
                        ? r.value
                        : r.value ?? "";
                  return {
                    field: queryIdentityForFilter(r),
                    operator:
                      BASIC_TO_QUERY_OP[normalizedRow.operator] ||
                      normalizedRow.operator,
                    value,
                    valueTypes: r.valueTypes,
                  };
                })}
              valueOptions={queryValueOptions}
              fieldLoading={
                queryLegacyAttributeFallbackControlsPagination
                  ? Boolean(
                      queryLegacyAttributeFallback.isLoading &&
                        !queryLegacyAttributeFallback.isFetchingNextPage,
                    )
                  : unifiedPropertyCatalogActive
                    ? Boolean(
                        (trimmedQueryFieldSearch &&
                          (!queryCatalogSearchSettled ||
                            (queryPropertyCatalog.isLoading &&
                              !queryPropertyCatalog.isFetchingNextPage))) ||
                          queryLegacyAttributeFallbackPending,
                      )
                    : queryAttributeLookupEnabled &&
                      ((queryAttributeLoading &&
                        !isFetchingNextQueryAttributePage) ||
                        trimmedQueryFieldSearch !==
                          debouncedQueryAttributeSearch)
              }
              fieldLoadingMore={queryIsFetchingNextFieldPage}
              fieldLoadError={queryFieldPageError}
              hasMoreFields={queryHasNextFieldPage}
              onLoadMoreFields={loadNextQueryFieldPage}
              onFieldSearchChange={setQueryFieldSearch}
              valueLoading={queryValuesLoading}
              valueLoadingMore={
                isFetchingNextQueryValuesPage || isRetryingQueryValues
              }
              valueLoadError={Boolean(
                queryValuesError ||
                  isNextQueryValuesPageError ||
                  queryValueCursorStopped,
              )}
              hasMoreValues={Boolean(
                hasNextQueryValuesPage ||
                  queryValuesError ||
                  queryValueCursorStopped,
              )}
              onLoadMoreValues={loadNextQueryValuesPage}
              onValueSearchChange={(value, field) =>
                setQueryValueSearch({
                  field: field ?? activeQueryField,
                  value,
                })
              }
              onFieldChange={(field) => {
                setQueryValueSearch({ field, value: "" });
                setQueryField(field);
                setQueryFieldSearch("");
                const selectedProperty = queryPropertyById[field];
                if (selectedProperty?.category === "attribute") {
                  setPinnedQueryAttributeProperties((current) =>
                    mergeRetainedAttributeProperties(current, [
                      selectedProperty,
                    ]),
                  );
                }
              }}
            />
            {shouldFetchQueryValues && queryValuesMessage && (
              <Typography
                role="status"
                sx={{ fontSize: 11, color: "warning.main", mt: 0.75, px: 0.5 }}
              >
                {queryValuesMessage}
              </Typography>
            )}
            {queryNotice && (
              <Typography
                role="status"
                sx={{ fontSize: 11, color: "warning.main", mt: 0.75, px: 0.5 }}
              >
                {queryNotice}
              </Typography>
            )}
            <Stack
              direction="row"
              justifyContent="flex-end"
              alignItems="center"
              spacing={1}
              sx={{ mt: 1 }}
            >
              <MatchCount count={shownMatchCount} />
              {(!designedPicker || hasCompleteFilter) && (
                <Button
                  size="small"
                  data-filter-panel-action="clear"
                  onClick={handleClear}
                >
                  Clear all
                </Button>
              )}
            </Stack>
            <Typography
              sx={{ fontSize: 11, color: "text.disabled", mt: 1, px: 0.5 }}
            >
              Type property → pick operator → pick/type value. Backspace to
              undo. Click chip to edit.
            </Typography>
          </Box>
        )}
      </Stack>
    </Popover>
  );
};

TraceFilterPanel.propTypes = {
  anchorEl: PropTypes.any,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  currentFilters: PropTypes.array,
  onApply: PropTypes.func.isRequired,
  filterFields: PropTypes.array,
  source: PropTypes.string,
  propertyNamespace: PropTypes.string,
  tab: PropTypes.oneOf(["trace", "spans", "voiceCalls"]),
  projectId: PropTypes.string,
  allowWorkspaceScope: PropTypes.bool,
  properties: PropTypes.array,
  ValuePickerOverride: PropTypes.elementType,
  showAi: PropTypes.bool,
  showQueryTab: PropTypes.bool,
  expressionTab: PropTypes.node,
  initialTab: PropTypes.oneOf(["basic", "query", "expression"]),
  categories: PropTypes.array,
  propertyFilter: PropTypes.func,
  operatorFilter: PropTypes.func,
  defaultOperatorForType: PropTypes.object,
  panelWidth: PropTypes.number,
  placement: PropTypes.oneOf(["bottom-start", "bottom-end"]),
  aiPlaceholder: PropTypes.string,
  aiGrounding: PropTypes.oneOf(["smart", "schema"]),
  defaultRow: PropTypes.object,
  isSimulator: PropTypes.bool,
  freeSoloValues: PropTypes.oneOfType([PropTypes.bool, PropTypes.func]),
  skillFields: PropTypes.bool,
  skillPickerWindow: isoRangeShape,
  excludeFieldIds: PropTypes.arrayOf(PropTypes.string),
  isSpansView: PropTypes.bool,
  attributeSource: PropTypes.oneOf(["traces", "spans"]),
  catalogError: PropTypes.bool,
  catalogErrorText: PropTypes.string,
  onCatalogRetry: PropTypes.func,
  catalogLoading: PropTypes.bool,
  hasNextCatalogPage: PropTypes.bool,
  catalogContinuationKey: PropTypes.oneOfType([
    PropTypes.string,
    PropTypes.number,
  ]),
  isFetchingNextCatalogPage: PropTypes.bool,
  catalogNextPageError: PropTypes.bool,
  loadNextCatalogPage: PropTypes.func,
  catalogCategoryCounts: PropTypes.object,
  catalogCategoryCountsExact: PropTypes.bool,
  matchCount: PropTypes.shape({
    matched: PropTypes.number,
    total: PropTypes.number,
    many: PropTypes.string,
    pending: PropTypes.bool,
  }),
  modeMemoryKey: PropTypes.string,
  valueListWords: PropTypes.bool,
  designedPicker: PropTypes.bool,
  customProperty: PropTypes.shape({
    label: PropTypes.string.isRequired,
    fromSearch: PropTypes.func.isRequired,
  }),
  title: PropTypes.string,
  filterCombinator: PropTypes.oneOf(["and", "or"]),
  onFilterCombinatorChange: PropTypes.func,
  supportsOrCombinator: PropTypes.bool,
  orDisabledReason: PropTypes.string,
  alwaysAndFields: PropTypes.arrayOf(PropTypes.string),
  alwaysAndReason: PropTypes.string,
};

export default React.memo(TraceFilterPanel);
