import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Box, Button, Typography } from "@mui/material";
import { useWatch } from "react-hook-form";
import Iconify from "src/components/iconify";
import { getRandomId } from "src/utils/utils";
import TraceFilterPanel, {
  findTraceFilterProperty,
  parseMapFilterValue,
  serializeFilterSet,
  useTraceFilterProperties,
} from "src/sections/projects/LLMTracing/TraceFilterPanel";
import {
  FIELD_CATEGORY_TO_COL_TYPE,
  RANGE_OPS,
  LIST_OPS,
  NO_VALUE_OPS,
} from "src/sections/common/EvalsTasks/common";
import { useDashboardFilterValues } from "src/hooks/useDashboards";
import { FILTER_VALUE_PAGE_SIZE } from "src/config/runtime_limits";
import {
  getPickerOptionValue,
  getPickerOptionLabel,
  getPickerOptionSecondaryLabel,
} from "src/sections/projects/LLMTracing/filterValuePickerUtils";
import {
  fromVoiceCallApiValue,
  getVoiceCallFilterField,
  toVoiceCallApiValue,
} from "src/sections/projects/LLMTracing/voiceCallFilterFields";
import { SESSION_RULE_FILTER_FIELDS } from "src/sections/annotations/queues/constants";

// ── Operator handling — canonical backend ops ──
//
// `TraceFilterPanel` (PR #432 / TH-4924) emits canonical backend op names
// directly: `equals`, `not_equals`, `in`, `not_in`, `contains`,
// `not_contains`, `starts_with`, `ends_with`, `is_null`, `is_not_null`,
// `greater_than`, `greater_than_or_equal`, `less_than`,
// `less_than_or_equal`, `between`, `not_between`.
const resolveApiColType = (apiColType, fieldCategory) =>
  apiColType || FIELD_CATEGORY_TO_COL_TYPE[fieldCategory] || "SPAN_ATTRIBUTE";

// Legacy `equals`/`not_equals` on string rows → multi-value `in`/`not_in`
// on hydration so the new panel renders the multi-select picker.
const HYDRATE_STRING_OP = { equals: "in", not_equals: "not_in" };

const isStringLike = (fieldType) =>
  fieldType === "text" || fieldType === "string";

const canonicalTaskFilterType = (fieldType, value) => {
  const type = String(fieldType || "string").toLowerCase();
  if (type === "number") return "number";
  if (type === "boolean") return "boolean";
  if (["date", "datetime", "timestamp"].includes(type)) return "datetime";
  if (["array", "list"].includes(type)) return "array";
  if (["map", "object"].includes(type)) return "map";
  if (type === "json") {
    return value && typeof value === "object" && !Array.isArray(value)
      ? "map"
      : "array";
  }
  if (["categorical", "thumbs", "annotator"].includes(type)) return type;
  return "text";
};

const hydratedTaskFieldType = (filterType, value, category) => {
  const type = String(filterType || "text").toLowerCase();
  if (type === "number" || type === "boolean") return type;
  if (type === "datetime" || type === "date") return "date";
  if (type === "array" || type === "list") return "array";
  if (type === "map" || type === "object") return "map";
  if (type === "json") {
    return value && typeof value === "object" && !Array.isArray(value)
      ? "map"
      : "array";
  }
  if (["categorical", "thumbs", "annotator"].includes(type)) return type;
  return type === "text" && category === "annotation" ? "text" : "string";
};

const coerceForType = (val, fieldType) => {
  if (val === null || val === undefined || val === "") return val;
  if (Array.isArray(val)) return val.map((v) => coerceForType(v, fieldType));
  if (fieldType === "number") {
    const n = Number(val);
    return Number.isNaN(n) ? val : n;
  }
  if (fieldType === "boolean") {
    if (val === true || val === false) return val;
    if (val === "true") return true;
    if (val === "false") return false;
  }
  return val;
};

const OP_DISPLAY = {
  // canonical
  equals: "equals",
  not_equals: "not equals",
  in: "is one of",
  not_in: "is not one of",
  contains: "contains",
  not_contains: "not contains",
  starts_with: "starts with",
  ends_with: "ends with",
  is_null: "is null",
  is_not_null: "is not null",
  greater_than: ">",
  greater_than_or_equal: "≥",
  less_than: "<",
  less_than_or_equal: "≤",
  between: "between",
  not_between: "not between",
};

// Panel filter → form row(s). List/range ops keep array `filterValue`;
// no-value ops drop it; other ops explode into one scalar row per value.
// eslint-disable-next-line react-refresh/only-export-components
export function convertNewToOld(
  newFilters,
  { rowType, previousRows = [] } = {},
) {
  // Display hydration turns legacy string equals into a multi-select "in".
  // Applying a change to a *different* chip must not rewrite that clause.
  // The text editor can reconstruct chips without their source slot: match
  // identical clauses first and consume each occurrence only once.
  const filters = (newFilters || []).filter((f) => f?.field);
  const originals = previousRows
    .filter((row) => row?.storedFilterList)
    .map((row) => ({
      row,
      panel: convertOldToNew([row], { rowType })[0],
    }))
    .filter(({ panel }) => panel);
  const remaining = new Set(originals);
  const matches = new Map();
  for (const f of filters) {
    const original = originals.find(
      ({ row }) =>
        f.storedFilterList === row.storedFilterList &&
        f.storedFilterIndex === row.storedFilterIndex,
    );
    if (original) {
      matches.set(f, original);
      remaining.delete(original);
    }
  }
  for (const f of filters) {
    if (matches.has(f)) continue;
    const original = [...remaining].find(
      ({ panel }) => serializeFilterSet([panel]) === serializeFilterSet([f]),
    );
    if (original) {
      matches.set(f, original);
      remaining.delete(original);
    }
  }
  const isVoiceCalls = String(rowType || "").toLowerCase() === "voicecalls";
  const out = [];
  filters.forEach((f) => {
    let slot = f;
    const previous = matches.get(f);
    if (
      previous &&
      serializeFilterSet([previous.panel]) === serializeFilterSet([f])
    ) {
      out.push(previous.row);
      return;
    }
    // If a text edit lost slot metadata but still refers to one unambiguous
    // existing field, keep the edited restriction in its original list.
    if (!previous && !f.storedFilterList) {
      const candidates = [...remaining].filter(
        ({ panel }) =>
          panel.field === f.field && panel.apiColType === f.apiColType,
      );
      if (candidates.length === 1) {
        const [{ row }] = candidates;
        slot = row;
        remaining.delete(candidates[0]);
      }
    }
    // A simulator project still exposes raw span attributes. Matching an
    // attribute named `call.status` must not turn it into the normalized
    // lifecycle SYSTEM_METRIC merely because the row type is voiceCalls.
    const isExplicitAttribute =
      f.fieldCategory === "attribute" || f.apiColType === "SPAN_ATTRIBUTE";
    const voiceField =
      isVoiceCalls && !isExplicitAttribute
        ? getVoiceCallFilterField(f.field)
        : undefined;
    const canonicalField = voiceField?.value || f.field;
    const fieldCategory =
      voiceField?.category ||
      (isExplicitAttribute ? "attribute" : f.fieldCategory);
    const isAttribute = fieldCategory === "attribute";
    const fieldType = voiceField?.type || f.fieldType || "string";
    const filterType = canonicalTaskFilterType(fieldType, f.value);
    const op = f.operator || "equals";
    // Panel values use the canonical field's displayed units. Legacy wire
    // scaling is applied only while hydrating old form rows; once edited, the
    // request is emitted under the canonical id and canonical units.
    const encodeValue = (value) =>
      voiceField ? toVoiceCallApiValue(canonicalField, value) : value;

    const base = {
      ...(slot.storedFilterList && {
        storedFilterList: slot.storedFilterList,
        storedFilterIndex: slot.storedFilterIndex,
      }),
      property: isAttribute ? "attributes" : canonicalField,
      propertyId: canonicalField,
      ...(f.registryId || f.property_id
        ? { registryId: f.registryId || f.property_id }
        : {}),
      fieldCategory: fieldCategory || "system",
      fieldLabel:
        voiceField?.label || f.fieldName || f.fieldLabel || canonicalField,
      apiColType:
        voiceField?.apiColType ||
        resolveApiColType(f.apiColType, fieldCategory),
    };

    if (NO_VALUE_OPS.has(op)) {
      out.push({
        id: getRandomId(),
        ...base,
        filterConfig: { filterType, filterOp: op },
      });
      return;
    }

    if (filterType === "array") {
      const values = (Array.isArray(f.value) ? f.value : [f.value]).filter(
        (value) => value !== undefined && value !== null && value !== "",
      );
      if (values.length === 0) return;
      out.push({
        id: getRandomId(),
        ...base,
        filterConfig: {
          filterType,
          filterOp: op,
          filterValue: values,
        },
      });
      return;
    }

    if (filterType === "map") {
      const value = parseMapFilterValue(f.value);
      if (!value) return;
      out.push({
        id: getRandomId(),
        ...base,
        filterConfig: {
          filterType,
          filterOp: op,
          filterValue: value,
        },
      });
      return;
    }

    if (RANGE_OPS.has(op)) {
      const arr = Array.isArray(f.value) ? f.value : [];
      if (arr.length < 2) return;
      out.push({
        id: getRandomId(),
        ...base,
        filterConfig: {
          filterType,
          filterOp: op,
          filterValue: encodeValue(coerceForType(arr.slice(0, 2), fieldType)),
        },
      });
      return;
    }

    if (LIST_OPS.has(op)) {
      const arr = (Array.isArray(f.value) ? f.value : [f.value]).filter(
        (v) => v !== undefined && v !== null && v !== "",
      );
      if (arr.length === 0) return;
      out.push({
        id: getRandomId(),
        ...base,
        filterConfig: {
          filterType,
          filterOp: op,
          filterValue: encodeValue(coerceForType(arr, fieldType)),
          ...(isAttribute &&
            Array.isArray(f.valueTypes) &&
            f.valueTypes.length === arr.length && {
              attributeValueTypes: f.valueTypes,
            }),
        },
      });
      return;
    }

    // Single-value ops: explode any incoming array (legacy multi-value
    // `equals` from saved tasks) into one scalar row per value.
    const arr = Array.isArray(f.value) ? f.value : [f.value];
    arr.forEach((v) => {
      if (v === undefined || v === null || v === "") return;
      out.push({
        id: getRandomId(),
        ...base,
        filterConfig: {
          filterType,
          filterOp: op,
          filterValue: encodeValue(coerceForType(v, fieldType)),
        },
      });
    });
  });
  return out;
}

// ── form filter → new panel format ──
// Keep each AND clause separate; list values belong to their own row and
// separate range clauses must never overwrite one another on edit-open.
// eslint-disable-next-line react-refresh/only-export-components
export function convertOldToNew(oldFilters, { rowType } = {}) {
  const isVoiceCalls = String(rowType || "").toLowerCase() === "voicecalls";
  const result = [];
  (oldFilters || []).forEach((f) => {
    if (!f) return;
    const isAttribute =
      f.property === "attributes" ||
      f.fieldCategory === "attribute" ||
      f.apiColType === "SPAN_ATTRIBUTE" ||
      f?.filterConfig?.colType === "SPAN_ATTRIBUTE";
    const persistedField = isAttribute ? f.propertyId : f.property;
    if (!persistedField) return;
    const voiceField =
      isVoiceCalls && !isAttribute
        ? getVoiceCallFilterField(persistedField)
        : undefined;
    const field = voiceField?.value || persistedField;
    const registryId = f.registryId || f.property_id;

    const rawOp = f?.filterConfig?.filterOp || "equals";
    const category =
      voiceField?.category ||
      f.fieldCategory ||
      (isAttribute ? "attribute" : "system");
    const ft = f?.filterConfig?.filterType;
    const rawValue = f?.filterConfig?.filterValue;
    const fieldType =
      voiceField?.type || hydratedTaskFieldType(ft, rawValue, category);

    let op = rawOp;
    const hydrated = isStringLike(fieldType) && HYDRATE_STRING_OP[op];
    if (hydrated) {
      op = HYDRATE_STRING_OP[op];
    }

    const entry = {
      ...(f.storedFilterList && {
        storedFilterList: f.storedFilterList,
        storedFilterIndex: f.storedFilterIndex,
      }),
      field,
      ...(registryId ? { registryId } : {}),
      fieldLabel: voiceField?.label || f.fieldLabel || field,
      fieldType,
      fieldCategory: category,
      // Preserved so the panel re-renders the right chip on edit-open.
      apiColType: resolveApiColType(
        voiceField?.apiColType || f.apiColType || f?.filterConfig?.colType,
        category,
      ),
      operator: op,
      value: [],
      valueTypes: [],
    };
    result.push(entry);

    if (NO_VALUE_OPS.has(op)) return;

    const val = voiceField
      ? fromVoiceCallApiValue(persistedField, f?.filterConfig?.filterValue)
      : f?.filterConfig?.filterValue;
    const valueTypes = f?.filterConfig?.attributeValueTypes;
    if (RANGE_OPS.has(op)) {
      entry.value = Array.isArray(val) ? val : [];
      return;
    }
    if (val === undefined || val === null || val === "") return;
    if (fieldType === "map") {
      entry.value = parseMapFilterValue(val) || val;
      return;
    }
    if (fieldType === "array") {
      entry.value = Array.isArray(val) ? [...val] : [val];
      return;
    }
    if (Array.isArray(val)) {
      entry.value.push(...val);
      if (Array.isArray(valueTypes)) entry.valueTypes.push(...valueTypes);
    } else {
      entry.value.push(val);
      if (Array.isArray(valueTypes)) entry.valueTypes.push(valueTypes[0]);
    }
  });
  return result;
}

// ── Chip display for an active filter ──
const FilterChip = ({ filter, onRemove }) => {
  const opLabel = OP_DISPLAY[filter.operator] || filter.operator || "equals";
  const valueStr = Array.isArray(filter.value)
    ? filter.value.join(", ")
    : filter.value && typeof filter.value === "object"
      ? JSON.stringify(filter.value)
      : String(filter.value ?? "");

  return (
    <Box
      sx={() => ({
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        px: 0.75,
        py: 0.25,
        bgcolor: "background.neutral",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "6px",
        fontSize: 11,
        color: "text.primary",
        whiteSpace: "nowrap",
        minHeight: 26,
      })}
    >
      <Iconify
        icon="solar:filter-linear"
        width={11}
        sx={{ color: "text.disabled" }}
      />
      <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
        {filter.fieldName || filter.fieldLabel || filter.field}
      </Typography>
      <Typography sx={{ fontSize: 11, color: "text.disabled" }}>
        {opLabel}
      </Typography>
      <Typography
        sx={{
          fontSize: 11,
          fontWeight: 600,
          color: "text.primary",
          maxWidth: 180,
          overflow: "hidden",
          textOverflow: "ellipsis",
        }}
      >
        {valueStr}
      </Typography>
      <Iconify
        icon="solar:close-linear"
        width={11}
        sx={{
          cursor: "pointer",
          color: "text.disabled",
          ml: 0.25,
          "&:hover": { color: "text.primary" },
        }}
        onClick={onRemove}
      />
    </Box>
  );
};

FilterChip.propTypes = {
  filter: PropTypes.object.isRequired,
  onRemove: PropTypes.func.isRequired,
};

// Task rowType → TraceFilterPanel field registry.
const rowTypeToFilterTab = (rowType) => {
  const key = String(rowType || "").toLowerCase();
  if (key === "spans" || key === "span") return "spans";
  if (key === "traces" || key === "trace") return "trace";
  if (key === "voicecalls" || key === "voicecall") return "voiceCalls";
  return null;
};

const rowTypeToFilterSource = (rowType) => {
  const key = String(rowType || "").toLowerCase();
  if (key === "sessions" || key === "session") return "sessions";
  if (key.startsWith("voice")) return "traces";
  return "traces";
};

// Attribute values remain scoped to the task row surface, while raw custom
// attribute names always come from the underlying span maps. Keeping both
// sources explicit prevents session value requests from being mislabeled as
// trace requests merely to unlock exact key pagination.
// eslint-disable-next-line react-refresh/only-export-components
export const taskFilterPanelSources = (rowType) => ({
  source: rowTypeToFilterSource(rowType),
  attributeSource: "spans",
});

// A task that samples its rows reads them through a path that refuses the
// Skills "File read" filter, so the task panel leaves that one field out. The
// other Skills fields, and a span attribute that is also named `skill.file`,
// stay on offer. One frozen array, so the panel's field list is not rebuilt
// on every render.
const TASK_PANEL_EXCLUDED_FIELD_IDS = Object.freeze(["skill.file"]);
const MAX_ANNOTATOR_CONTINUATION_READS = 12;

// ── Main ──
const TaskFilterBar = ({
  control,
  setValue,
  projectId,
  isSimulator = false,
  rowType,
  toolbarStart,
}) => {
  // Read the form filters (old format) and mirror them in local state (new format).
  const formFilters = useWatch({ control, name: "filters" });
  const [panelFilters, setPanelFilters] = useState(() =>
    convertOldToNew(formFilters, { rowType }),
  );
  const suppressNextSync = useRef(false);
  const filterPanelSources = taskFilterPanelSources(rowType);
  const filterPanelTab = rowTypeToFilterTab(rowType);
  // TraceFilterPanel resolves its unified catalog from the explicit attribute
  // source, except voice calls which use their dedicated definition namespace.
  // Label hydration must use that exact identity or a cached trace catalog can
  // attach the wrong label to a span/session/voice property with the same id.
  const labelCatalogSource =
    filterPanelTab === "voiceCalls"
      ? "voice_calls"
      : filterPanelSources.attributeSource || filterPanelSources.source;
  const needsPropertyLabelResolution = panelFilters.some(
    (filter) =>
      !filter.fieldName &&
      (!filter.fieldLabel || filter.fieldLabel === filter.field),
  );

  // Resolve persisted ids only when a chip is missing its display label. Empty
  // task forms no longer issue an eager catalog request.
  const { data: properties = [] } = useTraceFilterProperties(projectId, {
    isSimulator,
    sourceScope: labelCatalogSource,
    enabled: Boolean(projectId && needsPropertyLabelResolution),
  });
  // Resolve annotator user UUIDs → "Name (email)" for chip values.
  const hasAnnotatorFilter = panelFilters.some((f) => f.field === "annotator");
  const selectedAnnotatorIds = useMemo(() => {
    const ids = [];
    const seen = new Set();
    for (const f of panelFilters) {
      if (f.field !== "annotator") continue;
      const rawValues = Array.isArray(f.value) ? f.value : [f.value];
      for (const raw of rawValues) {
        if (raw == null || raw === "") continue;
        const id = String(raw);
        if (seen.has(id)) continue;
        seen.add(id);
        ids.push(id);
      }
    }
    return ids;
  }, [panelFilters]);
  const annotatorQuery = useDashboardFilterValues({
    metricName: "annotator",
    metricType: "annotation_metric",
    projectIds: projectId ? [projectId] : [],
    source: filterPanelSources.source,
    pageSize: FILTER_VALUE_PAGE_SIZE,
    enabled: hasAnnotatorFilter,
  });
  const annotatorOptions = annotatorQuery?.data || [];
  const annotatorLabelById = useMemo(() => {
    const map = {};
    for (const opt of annotatorOptions) {
      const value = String(getPickerOptionValue(opt));
      if (!value) continue;
      const label = getPickerOptionLabel(opt);
      const email = getPickerOptionSecondaryLabel(opt);
      map[value] = email ? `${label} (${email})` : label;
    }
    return map;
  }, [annotatorOptions]);

  // Follow the signed cursor chain while any selected annotator UUID is not yet
  // present in the loaded options, bounded to avoid unbounded scans for deleted
  // or unknown ids.
  const annotatorContinuationRef = useRef({
    scopeKey: "",
    count: 0,
    lastCursor: null,
  });
  const hasUnresolvedAnnotator = useMemo(
    () => selectedAnnotatorIds.some((id) => !annotatorLabelById[id]),
    [selectedAnnotatorIds, annotatorLabelById],
  );
  const annotatorScopeKey = useMemo(
    () =>
      JSON.stringify([
        annotatorQuery?.queryIdentity ?? null,
        projectId ?? null,
        filterPanelSources.source,
        selectedAnnotatorIds,
      ]),
    [
      annotatorQuery?.queryIdentity,
      projectId,
      filterPanelSources.source,
      selectedAnnotatorIds,
    ],
  );
  const annotatorContinuationKey = annotatorQuery?.continuationKey ?? null;
  const annotatorHasNextPage = Boolean(annotatorQuery?.hasNextPage);
  const annotatorCursorStopped = Boolean(annotatorQuery?.cursorChainStopped);
  const annotatorIsFetching = Boolean(
    annotatorQuery?.isFetching || annotatorQuery?.isFetchingNextPage,
  );
  const annotatorNextPageError = Boolean(annotatorQuery?.isFetchNextPageError);
  const annotatorPageCount = annotatorQuery?.pageCount ?? 1;
  const startNextAnnotatorPage =
    annotatorQuery?.tryStartNextPage || annotatorQuery?.fetchNextPage;

  useEffect(() => {
    if (annotatorContinuationRef.current.scopeKey !== annotatorScopeKey) {
      annotatorContinuationRef.current = {
        scopeKey: annotatorScopeKey,
        count: 0,
        lastCursor: null,
      };
    }
    if (
      !hasAnnotatorFilter ||
      !hasUnresolvedAnnotator ||
      !annotatorHasNextPage ||
      annotatorCursorStopped ||
      annotatorIsFetching ||
      annotatorNextPageError ||
      typeof startNextAnnotatorPage !== "function"
    ) {
      return;
    }
    const sharedReads = Math.max(annotatorPageCount - 1, 0);
    if (
      annotatorContinuationRef.current.count >=
        MAX_ANNOTATOR_CONTINUATION_READS ||
      sharedReads >= MAX_ANNOTATOR_CONTINUATION_READS
    ) {
      return;
    }
    if (
      annotatorContinuationKey &&
      annotatorContinuationRef.current.lastCursor === annotatorContinuationKey
    ) {
      return;
    }
    const request = startNextAnnotatorPage();
    if (!request) return;
    annotatorContinuationRef.current = {
      scopeKey: annotatorScopeKey,
      count: annotatorContinuationRef.current.count + 1,
      lastCursor: annotatorContinuationKey,
    };
  }, [
    annotatorScopeKey,
    hasAnnotatorFilter,
    hasUnresolvedAnnotator,
    annotatorHasNextPage,
    annotatorCursorStopped,
    annotatorIsFetching,
    annotatorNextPageError,
    annotatorPageCount,
    annotatorContinuationKey,
    startNextAnnotatorPage,
  ]);

  const enrichedFilters = useMemo(
    () =>
      panelFilters.map((f) => {
        const prop = findTraceFilterProperty(properties, f);
        let next = f;
        if (!f.fieldName && f.fieldLabel === f.field && prop) {
          next = { ...next, fieldLabel: prop.name };
        }
        if (f.field === "annotator" && Object.keys(annotatorLabelById).length) {
          const remap = (v) => annotatorLabelById[String(v)] || v;
          next = {
            ...next,
            value: Array.isArray(f.value) ? f.value.map(remap) : remap(f.value),
          };
        }
        return next;
      }),
    [panelFilters, properties, annotatorLabelById],
  );

  // Keep local panel state in sync with form filters when they change externally
  // (e.g. edit mode hydration). Skip the sync right after our own apply.
  useEffect(() => {
    if (suppressNextSync.current) {
      suppressNextSync.current = false;
      return;
    }
    setPanelFilters(convertOldToNew(formFilters, { rowType }));
  }, [formFilters, rowType]);

  const [anchorEl, setAnchorEl] = useState(null);
  // Anchor the panel to the filter bar row (not the "+", which drifts as chips
  // wrap). It opens flush below the bar and stays glued there as filters are
  // added/removed — avoiding the value-dropdown float, the "chases the +"
  // drift, and the stranded panel on delete (TH-6534).
  const barRef = useRef(null);

  const applyPanelFilters = useCallback(
    (next) => {
      setPanelFilters(next || []);
      suppressNextSync.current = true;
      setValue(
        "filters",
        convertNewToOld(next, { rowType, previousRows: formFilters || [] }),
        {
          shouldDirty: true,
          shouldValidate: false,
        },
      );
    },
    [setValue, rowType, formFilters],
  );

  const handleRemove = useCallback(
    (idx) => {
      const next = panelFilters.filter((_, i) => i !== idx);
      applyPanelFilters(next);
    },
    [panelFilters, applyPanelFilters],
  );

  const handleClear = useCallback(() => {
    applyPanelFilters([]);
  }, [applyPanelFilters]);

  const anchorToBar = useCallback(
    () => ({
      nodeType: 1,
      getBoundingClientRect: () => barRef.current?.getBoundingClientRect(),
    }),
    [],
  );

  const openPanel = useCallback(() => {
    if (!barRef.current) return;
    setAnchorEl(anchorToBar());
  }, [anchorToBar]);

  // Keep the panel glued just below the bar as chips wrap/unwrap while it's
  // open: a size change swaps in a fresh anchor object so MUI re-positions.
  const isPanelOpen = Boolean(anchorEl);
  useEffect(() => {
    const el = barRef.current;
    if (!isPanelOpen || !el) return undefined;
    const ro = new ResizeObserver(() => setAnchorEl(anchorToBar()));
    ro.observe(el);
    return () => ro.disconnect();
  }, [isPanelOpen, anchorToBar]);

  const hasFilters = panelFilters.length > 0;

  return (
    <Box ref={barRef} sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      {(toolbarStart || !hasFilters) && (
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          {toolbarStart}
          <Button
            onClick={openPanel}
            variant="outlined"
            size="small"
            startIcon={<Iconify icon="solar:filter-linear" width={13} />}
            sx={{
              width: "fit-content",
              flexShrink: 0,
              borderColor: "divider",
              color: "text.secondary",
              "&:hover": {
                borderColor: "text.disabled",
                bgcolor: "action.hover",
                color: "text.primary",
              },
            }}
          >
            Add filter
          </Button>
        </Box>
      )}
      {hasFilters && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.75,
            flexWrap: "wrap",
          }}
        >
          {enrichedFilters.map((f, idx) => (
            <FilterChip
              key={`${f.field}-${idx}`}
              filter={f}
              onRemove={() => handleRemove(idx)}
            />
          ))}

          {!toolbarStart && (
            <Box
              component="button"
              type="button"
              onClick={openPanel}
              sx={() => ({
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                width: 26,
                height: 26,
                p: 0,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "6px",
                bgcolor: "background.paper",
                color: "text.secondary",
                cursor: "pointer",
                "&:hover": {
                  color: "text.primary",
                  bgcolor: "action.hover",
                  borderColor: "text.disabled",
                },
              })}
            >
              <Iconify icon="solar:add-linear" width={13} />
            </Box>
          )}

          <Box sx={{ flex: 1 }} />
          <Button
            size="small"
            onClick={handleClear}
            sx={{
              color: "text.secondary",
              minWidth: "auto",
              p: 0,
              "&:hover": { color: "text.primary", bgcolor: "transparent" },
            }}
          >
            Clear
          </Button>
        </Box>
      )}

      <TraceFilterPanel
        anchorEl={anchorEl}
        open={Boolean(anchorEl)}
        onClose={() => setAnchorEl(null)}
        currentFilters={panelFilters}
        projectId={projectId}
        isSimulator={isSimulator}
        tab={filterPanelTab}
        source={filterPanelSources.source}
        // Task custom attributes always live on the selected rows' spans.
        // Keep the semantic row source for value lookup (sessions must remain
        // sessions) while browsing raw keys through the retained span cursor.
        attributeSource={filterPanelSources.attributeSource}
        filterFields={
          filterPanelSources.source === "sessions"
            ? SESSION_RULE_FILTER_FIELDS
            : undefined
        }
        excludeFieldIds={TASK_PANEL_EXCLUDED_FIELD_IDS}
        onApply={(next) => applyPanelFilters(next || [])}
      />
    </Box>
  );
};

TaskFilterBar.propTypes = {
  control: PropTypes.object.isRequired,
  setValue: PropTypes.func.isRequired,
  projectId: PropTypes.string,
  isSimulator: PropTypes.bool,
  rowType: PropTypes.string,
  toolbarStart: PropTypes.node,
};

export default TaskFilterBar;
