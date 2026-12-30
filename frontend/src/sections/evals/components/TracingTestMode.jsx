/* eslint-disable react/prop-types */
import {
  Autocomplete,
  Box,
  Button,
  Chip,
  CircularProgress,
  IconButton,
  InputAdornment,
  Tab,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { styled } from "@mui/material/styles";
import { createFilterOptions } from "@mui/material/Autocomplete";
import { SegmentedTabs } from "src/components/tabs/tabs";
import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import { useQuery } from "@tanstack/react-query";
import DraggableColResizer from "src/components/draggable-col-resizer";
import Iconify from "src/components/iconify";
import { useMapToVariable } from "./useMapToVariable";
import axios, { readQuery, endpoints } from "src/utils/axios";
import { requireAllSpans } from "src/api/project/trace-detail-error";
import { PROJECT_SOURCE } from "src/utils/constants";
import { ANALYTICS_REQUEST_TIMEOUT_MS } from "src/config/runtime_limits";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { canonicalEntries } from "src/utils/utils";
import {
  getSpanReadCacheKey,
  getSpanReadIdentityKey,
  SPAN_REFERENCE_ERROR,
  spanReadRequest,
  verifySpanReadResponse,
} from "src/sections/projects/LLMTracing/spanReadReference";
import {
  collectExactListRows,
  createListCursorProtocolError,
  isListCursorProtocolError,
  listCursorBoundaryIdentity,
  listContinuationParams,
  rememberBoundedListCursorIdentity,
  requestListWithLegacyAttributeKeysFallback,
  requestListWithLegacyCursorFallback,
} from "src/utils/listCursorPagination";

import {
  InlineAudio,
  RecordingGroup,
} from "src/components/inline-audio/inline-row-audio";
import {
  collectRecordingTracks,
  isAudioKey,
  isAudioUrlString,
  isRecordingObjectKey,
} from "src/components/inline-audio/audio-detection";
import { useForm, useWatch } from "react-hook-form";
import CustomTooltip from "src/components/tooltip";
import TaskFilterBar from "src/sections/tasks/components/TaskFilterBar";
import {
  activeTaskCompositeMapping,
  isUnsupportedTaskNativePath,
  taskNativeMappingMessage,
} from "src/sections/tasks/taskEvalMapping";
import { buildApiFilterArray } from "src/sections/tasks/components/TaskLivePreview";
import DateRangePill, {
  dateFilterForOption,
} from "src/sections/projects/LLMTracing/DateRangePill";
import { JsonValueTree } from "./DatasetTestMode";
import EvalResultDisplay from "./EvalResultDisplay";
import SpanRowList from "./SpanRowList";
import useErrorLocalizerPoll from "../hooks/useErrorLocalizerPoll";
import {
  buildAutoCtx,
  buildCompositeCtx,
  contentUnavailableContextMessage,
  contentUnavailableRunMessage,
  findUnavailableMappedVariables,
  findUnavailableWholeContextSides,
  mappedPaths,
  resolveMappingFromRow,
} from "../utils/evalExecution";
import {
  walkPaths,
  expandPaths,
  sortSpansForMapping,
} from "../utils/rowPathWalker";
import { buildCompositeRuntimeConfig } from "../Helpers/compositeRuntimeConfig";
import { useExecuteCompositeEvalAdhoc } from "../hooks/useCompositeEval";
import { unsavedDefinitionConfig } from "../utils/unsavedDefinition";
import {
  getAttributeLookupMessage,
  getQueryReadMessage,
  getQueryReadState,
} from "src/utils/queryReadState";
import {
  mergeTracingFieldNames,
  useExactEvalAttributeFields,
} from "./useExactEvalAttributeFields";
import {
  parseAxiosResult,
  parseSessionObserveListResponse,
  parseSpanObserveListResponse,
  parseTraceObserveListResponse,
  parseVoiceCallDetailResponse,
  parseVoiceCallListResponse,
} from "src/api/project/observe-contracts";
import ContentSkeleton from "src/components/content-skeleton";

const MappingOption = styled("li")(({ theme }) => ({
  fontSize: "11px",
  fontFamily: "monospace",
  whiteSpace: "nowrap",
  overflow: "hidden",
  containerType: "inline-size",
  color: theme.palette.text.primary,
  '&[data-nested="true"]': { color: theme.palette.primary.main },
  // Reveal the clipped tail on hover/focus; fitting text stays put.
  "&:hover > span, &.Mui-focused > span": {
    maxWidth: "none",
    flexShrink: 0,
    transform: "translateX(min(0px, calc(100cqw - 100%)))",
  },
}));

const MappingOptionLabel = styled("span")({
  display: "inline-block",
  maxWidth: "100%",
  overflow: "hidden",
  textOverflow: "ellipsis",
  verticalAlign: "top",
});

// The listbox is not virtualised; cap what gets mounted. The search is
// server-backed, so narrowing the query still reaches everything.
const MAPPING_OPTION_RENDER_LIMIT = 200;
const filterMappingOptions = createFilterOptions({
  limit: MAPPING_OPTION_RENDER_LIMIT,
});

// Module-level so their identity is stable across renders.
const MAPPING_LISTBOX_PROPS = { style: { maxHeight: 260 } };
const isMappingOptionEqual = (opt, val) => opt === val;

const renderMappingOption = (props, col) => {
  const { key, ...rest } = props;
  const depth = col.includes(".") ? col.split(".").length - 1 : 0;
  return (
    <MappingOption
      key={key}
      {...rest}
      title={col}
      data-nested={depth > 0 ? "true" : undefined}
      style={depth > 0 ? { paddingLeft: 12 + depth * 12 } : undefined}
    >
      <MappingOptionLabel>{col}</MappingOptionLabel>
    </MappingOption>
  );
};

const ROW_TYPE_OPTIONS = [
  { value: "Span", label: "Spans", icon: "solar:layers-outline" },
  { value: "Trace", label: "Traces", icon: "solar:flow-outline" },
  { value: "Session", label: "Sessions", icon: "solar:chat-line-outline" },
];

// Hover-tooltip content for the Columns / Value table. Stringifies
// primitives and JSON-encodes objects, then caps length so a 50k-char
// transcript doesn't blow up the tooltip.
const TOOLTIP_MAX = 4000;
function formatTooltipValue(val) {
  if (val === null || val === undefined) return "—";
  let text;
  if (typeof val === "string") text = val;
  else if (typeof val === "boolean" || typeof val === "number")
    text = String(val);
  else {
    try {
      text = JSON.stringify(val, null, 2);
    } catch {
      text = String(val);
    }
  }
  return text.length > TOOLTIP_MAX
    ? `${text.slice(0, TOOLTIP_MAX)}… (${text.length - TOOLTIP_MAX} more chars)`
    : text;
}

// Deep search: check if a value (including nested JSON keys/values) matches query
function deepMatch(val, q) {
  if (val === null || val === undefined) return false;
  if (typeof val === "string") return val.toLowerCase().includes(q);
  if (typeof val === "number" || typeof val === "boolean")
    return String(val).toLowerCase().includes(q);
  if (Array.isArray(val)) return val.some((v) => deepMatch(v, q));
  if (typeof val === "object") {
    return Object.entries(val).some(
      ([k, v]) => k.toLowerCase().includes(q) || deepMatch(v, q),
    );
  }
  return false;
}

// Sort entries so span_attributes, input, output, metadata come first
const PRIORITY_KEYS = ["span_attributes", "input", "output", "metadata"];
function sortEntries(entries) {
  return [...entries].sort(([a], [b]) => {
    const ai = PRIORITY_KEYS.indexOf(a);
    const bi = PRIORITY_KEYS.indexOf(b);
    if (ai !== -1 && bi !== -1) return ai - bi;
    if (ai !== -1) return -1;
    if (bi !== -1) return 1;
    return 0;
  });
}

// Flatten span tree into an ordered list (depth-first, like the graph)
// Flatten span tree into an ordered list with smart indexing.
// Each span gets: _depth, _index (global), _path (breadcrumb), _nameIndex (occurrence # for duplicate names)
function flattenSpanTree(
  spans,
  depth = 0,
  parentPath = "",
  nameCountMap = null,
) {
  if (!spans) return [];
  const isRoot = nameCountMap === null;
  if (isRoot) nameCountMap = {};
  const result = [];

  for (const item of spans) {
    const obsSpan = item.observation_span;
    if (obsSpan) {
      const s = obsSpan;
      const name = s.name || "span";

      // Track per-name occurrence count
      nameCountMap[name] = (nameCountMap[name] || 0) + 1;
      const nameIndex = nameCountMap[name];

      // Build breadcrumb path
      const path = parentPath ? `${parentPath} › ${name}` : name;

      result.push({
        ...s,
        _depth: depth,
        _path: path,
        _nameIndex: nameIndex,
        _nameTotal: 0, // filled in second pass
      });

      if (item.children?.length) {
        result.push(
          ...flattenSpanTree(item.children, depth + 1, path, nameCountMap),
        );
      }
    }
  }

  // Second pass (root only): fill in _nameTotal so we know if # suffix is needed
  if (isRoot) {
    for (const span of result) {
      span._nameTotal = nameCountMap[span.name || "span"] || 1;
    }
  }

  return result;
}

/**
 * Tracing test mode for evals.
 *
 * 1. Pick a project
 * 2. Choose row type: Span / Trace / Session
 * 3. Browse paginated data with expandable JSON values
 * 4. Map template variables to data fields
 * 5. Run eval test
 */
// Normalize external row-type values (lowercase from task form) to the
// internal capitalized form this component uses. Voice is first-class
// so the dedicated voice_call_detail endpoint is used.
const normalizeRowType = (value) => {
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

export const buildTracingPreviewListParams = ({
  selectedProjectId,
  effectiveFilters,
  rowType,
}) => ({
  project_id: selectedProjectId,
  page_number: 0,
  page_size: 50,
  filters: JSON.stringify(effectiveFilters || []),
  cursor_mode: true,
  // Span attributes come from the span detail, not the list row.
  ...(rowType === "Span" ? { attribute_keys: "[]" } : {}),
});

// eslint-disable-next-line react-refresh/only-export-components
export const buildTracingVoicePreviewListParams = ({
  selectedProjectId,
  effectiveFilters,
}) => ({
  project_id: selectedProjectId,
  page: 1,
  page_size: 50,
  filters: JSON.stringify(effectiveFilters || []),
  cursor_mode: true,
});

const tracingPreviewRowIdentity = (rowType, row) => {
  if (rowType === "VoiceCall") {
    return row?.call_id || row?.id || row?.trace_id || null;
  }
  if (rowType === "Session") {
    return row?.session_id || row?.id || null;
  }
  if (rowType === "Trace") {
    return row?.trace_id || row?.id || null;
  }
  return getSpanReadIdentityKey(row);
};

const MAPPING_COMMIT_DEBOUNCE_MS = 120;
const MAPPING_AUTOCOMPLETE_SX = { flex: 1 };

const MappingRow = React.memo(function MappingRow({
  variable,
  optional = false,
  commitOnInput = false,
  options,
  value,
  allowCustomFieldPath,
  disabled,
  isFetchingColumns,
  disabledTooltip,
  errorMessage,
  onSelect,
  onType,
  onOpen,
  onClose,
}) {
  const [inputValue, setInputValue] = useState(value || "");
  const commitTimer = useRef(null);
  const lastCommitted = useRef(value || "");

  useEffect(() => {
    const next = value || "";
    if (next === lastCommitted.current) return;
    lastCommitted.current = next;
    setInputValue(next);
  }, [value]);

  useEffect(() => () => clearTimeout(commitTimer.current), []);

  const autocomplete = (
    <Autocomplete
      size="small"
      freeSolo={allowCustomFieldPath}
      disabled={disabled}
      options={options}
      value={value || null}
      onOpen={() => onOpen(variable, value)}
      onClose={() => onClose?.(variable)}
      onChange={(_, val) => {
        const next = val || "";
        clearTimeout(commitTimer.current);
        lastCommitted.current = next;
        setInputValue(next);
        onSelect(variable, next);
      }}
      {...(allowCustomFieldPath
        ? {
            inputValue,
            onInputChange: (_event, val, reason) => {
              if (reason === "reset") return;
              const next = val || "";
              setInputValue(next);
              clearTimeout(commitTimer.current);
              const commit = () => {
                lastCommitted.current = next;
                onType(variable, next);
              };
              // A task composite can save while an optional field is focused.
              // Commit its draft now; attribute discovery debounces its query.
              if (commitOnInput) commit();
              else commitTimer.current = setTimeout(commit, MAPPING_COMMIT_DEBOUNCE_MS);
            },
          }
        : {})}
      openOnFocus
      autoHighlight
      selectOnFocus
      handleHomeEndKeys
      isOptionEqualToValue={isMappingOptionEqual}
      sx={MAPPING_AUTOCOMPLETE_SX}
      filterOptions={filterMappingOptions}
      ListboxProps={MAPPING_LISTBOX_PROPS}
      renderInput={(params) => (
        <TextField
          {...params}
          error={Boolean(errorMessage)}
          helperText={
            errorMessage ? <span role="alert">{errorMessage}</span> : undefined
          }
          placeholder={
            disabled
              ? "Loading columns..."
              : allowCustomFieldPath
                ? "Search or type a path (e.g. attributes.input.value)"
                : "Search column..."
          }
          InputProps={{
            ...params.InputProps,
            sx: {
              ...params.InputProps.sx,
              fontSize: "11px",
              fontFamily: "monospace",
              height: 28,
              py: 0,
            },
            endAdornment: isFetchingColumns ? (
              <InputAdornment position="end">
                <CircularProgress size={14} />
              </InputAdornment>
            ) : (
              params.InputProps.endAdornment
            ),
          }}
        />
      )}
      renderOption={renderMappingOption}
    />
  );

  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.5,
          px: 1,
          py: 0.25,
          borderRadius: "4px",
          border: "1px solid",
          borderColor: "divider",
          minWidth: 120,
        }}
      >
        <Iconify
          icon="solar:code-linear"
          width={13}
          sx={{ color: "text.secondary" }}
        />
        <Typography
          variant="caption"
          fontWeight={600}
          sx={{ fontSize: "11px" }}
        >
          {variable}{optional ? " (optional)" : ""}
        </Typography>
      </Box>
      <Iconify
        icon="solar:arrow-right-linear"
        width={13}
        sx={{ color: "text.disabled" }}
      />
      {disabled ? (
        <CustomTooltip
          show
          type="black"
          size="small"
          title={disabledTooltip}
          placement="top"
          arrow
        >
          <Box sx={{ flex: 1 }}>{autocomplete}</Box>
        </CustomTooltip>
      ) : (
        autocomplete
      )}
    </Box>
  );
});

MappingRow.propTypes = {
  commitOnInput: PropTypes.bool,
  optional: PropTypes.bool,
  variable: PropTypes.string.isRequired,
  options: PropTypes.arrayOf(PropTypes.string).isRequired,
  value: PropTypes.string,
  allowCustomFieldPath: PropTypes.bool,
  disabled: PropTypes.bool,
  isFetchingColumns: PropTypes.bool,
  disabledTooltip: PropTypes.string,
  errorMessage: PropTypes.string,
  onSelect: PropTypes.func.isRequired,
  onType: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func,
};

const TracingTestMode = React.forwardRef(
  (
    {
      templateId,
      model = "turing_large",
      variables = [],
      requiredVariables,
      onMappingEdit,
      codeParams = {},
      runConfig,
      onTestResult,
      onColumnsLoaded,
      onClearResult,
      // Signals to EvalPickerConfigFull that all variables are mapped so
      // it can enable the Test Evaluation / Add Evaluation buttons.
      onReadyChange,
      onReadinessChange,
      // When true, runtime context comes from data injection — no sample row needed.
      hasDataInjection = false,
      // Optional: pre-select project + row type and hide the project picker
      // and the row type toggle. Used by the task flow's Add Evaluation
      // drawer so the user sees the exact same data their task will run on.
      initialProjectId = null,
      initialRowType = null,
      // Optional: seed the variable→field mapping (used when editing an
      // already-configured eval so the user's previous mapping is preserved).
      initialMapping = null,
      // Optional: preselect a project and row type that the user can still
      // change (unlike initialProjectId / initialRowType, which lock them).
      // Eval Detail seeds these from the viewed version's saved test inputs.
      seedProjectId = null,
      seedRowType = null,
      // Called with { mapping, projectId, rowType } whenever they change, so
      // Save Version can keep them with the version.
      onTestMappingChange,
      errorLocalizerEnabled = false,
      isComposite = false,
      compositeAdhocConfig = null,
      // Optional ad-hoc filters merged into the row-list `filters` param.
      localFilters = [],
      // When true, TracingTestMode owns the filter state internally and
      // renders a TaskFilterBar above the columns/values table. Used by
      // TestPlayground (eval detail) where there's no parent form to
      // wire filters from.
      hostsFilter = false,
      // When true, the mapping Autocomplete accepts arbitrary typed values
      // (freeSolo) instead of being locked to `fieldNames`. The BE resolver
      // (_walk_dotted_path) already handles arbitrary depths safely across
      // spans, traces, and sessions. Currently set by EvalPickerConfigFull
      // only for source="task" — other surfaces stay locked until each
      // one's resolver is audited.
      allowCustomFieldPath = false,
      taskMapping = false,
      autoMapVariables = true,
      useWorkingCopy = false,
      unsavedDefinition = null,
      // The eval's type (agent / llm / code) and the evaluator the template
      // runs (config.eval_type_id). An agent or custom-code eval reads a Span
      // row's span_context whole, not only the mapped values.
      evalType = null,
      evalTypeId = null,
    },
    ref,
  ) => {
    const projectLocked = !!initialProjectId;
    const rowTypeLocked = !!initialRowType;
    const executeCompositeAdhoc = useExecuteCompositeEvalAdhoc();

    // Project
    const [projects, setProjects] = useState([]);
    const [loadingProjects, setLoadingProjects] = useState(false);
    const [selectedProjectId, setSelectedProjectId] = useState(
      initialProjectId || seedProjectId || "",
    );

    // Row type
    const [rowType, setRowType] = useState(() => {
      if (initialRowType) return normalizeRowType(initialRowType);
      return seedRowType ? normalizeRowType(seedRowType) : "Span";
    });

    const internalFilterForm = useForm({ defaultValues: { filters: [] } });
    const internalFormFilters = useWatch({
      control: internalFilterForm.control,
      name: "filters",
    });
    // Keep the existing 30-day preview default visible and editable. Property
    // discovery includes older values; choosing one must not hide the range
    // that determines whether its rows appear in this preview.
    const [previewDateFilter, setPreviewDateFilter] = useState(() => ({
      dateOption: "30D",
      dateFilter: dateFilterForOption("30D"),
    }));
    const internalApiFilters = useMemo(
      () =>
        buildApiFilterArray(
          internalFormFilters,
          ...previewDateFilter.dateFilter,
        ),
      [internalFormFilters, previewDateFilter],
    );
    const effectiveFilters = hostsFilter ? internalApiFilters : localFilters;

    // Filter rows are project-scoped (attribute columns differ per project);
    // clear them when the user switches projects so stale columns aren't sent.
    useEffect(() => {
      if (hostsFilter) internalFilterForm.reset({ filters: [] });
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [selectedProjectId]);

    // Project details fetched per selected project. The list_projects API
    // omits the `source` field, so we hit project-detail to know whether
    // the selected project is a voice/simulator project. Task flow relies
    // on the same detail fetch when the project is pre-selected.
    const [selectedProjectDetail, setSelectedProjectDetail] = useState(null);

    // Selected project object — prefer the detail fetch (has `source`) and
    // fall back to the list row so callers still get `name` etc. while the
    // detail request is in flight.
    const selectedProject = useMemo(() => {
      if (selectedProjectDetail) return selectedProjectDetail;
      if (projectLocked) return null;
      return (
        projects.find((p) => String(p.id) === String(selectedProjectId)) || null
      );
    }, [selectedProjectDetail, projectLocked, projects, selectedProjectId]);

    const isVoiceProject = selectedProject?.source === PROJECT_SOURCE.SIMULATOR;

    // Auto-switch rowType when the project type changes: voice projects
    // are always VoiceCall; switching back to a non-voice project falls
    // back to Span so the data table can populate with span rows.
    useEffect(() => {
      if (rowTypeLocked) return;
      if (!selectedProjectId) return;
      if (isVoiceProject && rowType !== "VoiceCall") {
        setRowType("VoiceCall");
      } else if (!isVoiceProject && rowType === "VoiceCall") {
        setRowType("Span");
      }
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [selectedProjectId, isVoiceProject]);

    // Data
    const [columns, setColumns] = useState([]);
    const [rows, setRows] = useState([]);
    const [totalRows, setTotalRows] = useState(0);
    const [totalRowsIsLowerBound, setTotalRowsIsLowerBound] = useState(false);
    const [listReadState, setListReadState] = useState("complete");
    const [listFailureRetryable, setListFailureRetryable] = useState(false);
    // A stale detail must be recovered from a fresh list, never by accepting a
    // different winner against the old reference or silently picking row zero.
    const spanRecoveryRef = useRef(null);
    const [spanRecoveryUnavailable, setSpanRecoveryUnavailable] =
      useState(false);
    const [currentRowIndex, setCurrentRowIndex] = useState(0);
    const [loading, setLoading] = useState(false);
    const [listCursorRevision, advanceListCursor] = useState(0);
    const [listContinuationPending, setListContinuationPending] =
      useState(false);
    const listContinuationRef = useRef({
      signature: null,
      cursor: null,
      cursorIdentity: null,
      rows: [],
      requestedCursorIdentities: [],
    });
    // Key the last-completed fetch so we can derive "is the current
    // selection stale w.r.t. the last fetch" at render time. React
    // effects run *after* paint, so tracking a `hasFetched` boolean
    // still left a render-frame gap where the empty state flashed and
    // the spinner appeared late. Comparing `selectedProjectId:rowType`
    // against the last-fetched key tells us synchronously — in the same
    // render that the props changed — that new data is on the way.
    const [lastFetchedKey, setLastFetchedKey] = useState(null);
    const effectiveFilterKey = JSON.stringify(effectiveFilters || []);
    const currentFetchKey = selectedProjectId
      ? `${selectedProjectId}:${rowType}:${effectiveFilterKey}`
      : null;
    const isPendingNewFetch =
      !!currentFetchKey && lastFetchedKey !== currentFetchKey;
    const continueListSearch = useCallback(() => {
      if (!listContinuationRef.current.cursor) return;
      setListContinuationPending(false);
      advanceListCursor((revision) => revision + 1);
    }, []);
    const retryListRead = useCallback(() => {
      setListFailureRetryable(false);
      advanceListCursor((revision) => revision + 1);
    }, []);

    // Columns/Value table — user-resizable key column. Drag the divider
    // between key and value to widen long dotted paths. Ref holds the
    // live width during drag so the mousemove handler reads the
    // current value without recreating handlers.
    const [keyColWidth, setKeyColWidth] = useState(130);
    const keyColWidthRef = useRef(130);
    useEffect(() => {
      keyColWidthRef.current = keyColWidth;
    }, [keyColWidth]);

    // Span/trace detail (full attributes)
    const [loadedSpanDetail, setSpanDetail] = useState(null);
    const [loadingDetail, setLoadingDetail] = useState(false);
    const [detailError, setDetailError] = useState(null);
    const [detailRevision, retryDetail] = useState(0);

    // Per-row cache so toggling rows doesn't refetch the trace or re-walk
    // the response. Span keys contain project + physical identity + winner.
    // Other keys retain the selected project scope. Each entry
    // is `{ detail, fieldNames? }` — fieldNames is filled lazily on first
    // walk and reused on subsequent row toggles.
    const detailCacheRef = useRef(new Map());

    // Table display
    const [tableSearch, setTableSearch] = useState("");
    const [expandedCols, setExpandedCols] = useState({});

    // Variable mapping
    const [draftMapping, setMapping] = useState(() =>
      initialMapping && typeof initialMapping === "object"
        ? { ...initialMapping }
        : {},
    );
    const mapping = useMemo(
      () => taskMapping && isComposite
        ? activeTaskCompositeMapping(variables, draftMapping)
        : draftMapping,
      [taskMapping, isComposite, variables, draftMapping],
    );
    const [mappingSearch, setMappingSearch] = useState("");
    const [activeMappingVariable, setActiveMappingVariable] = useState(null);
    const {
      data: exactAttributeFields,
      queryReadState: exactAttributeReadState,
      isFetching: isFetchingExactAttributes,
      fetchNextPage: fetchNextAttributePage,
      hasNextPage: hasNextAttributePage,
      isFetchingNextPage: isFetchingNextAttributePage,
      isFetchNextPageError: isNextAttributePageError,
    } = useExactEvalAttributeFields({
      projectId: selectedProjectId,
      rowType,
      search: mappingSearch,
      // Task mappings for every row type discover the same retained span-map
      // keys. The hook maps each raw key into the resolver's canonical path
      // grammar (including indexed trace/session prefixes).
      enabled: allowCustomFieldPath,
    });

    const onTestMappingChangeRef = useRef(onTestMappingChange);
    onTestMappingChangeRef.current = onTestMappingChange;
    useEffect(() => {
      onTestMappingChangeRef.current?.({
        mapping,
        projectId: selectedProjectId || null,
        rowType,
      });
    }, [mapping, selectedProjectId, rowType]);

    const handleMappingSelect = useCallback((variable, path) => {
      setActiveMappingVariable((prev) => (prev === variable ? null : prev));
      setMapping((prev) => ({ ...prev, [variable]: path }));
      onMappingEdit?.(variable, path);
    }, [onMappingEdit]);

    // ── Map-from-table: assign a column's path straight into a variable ──
    // Shared across every mapping surface — see useMapToVariable.
    const { renderRowMapAction, mapMenu, rowHoverSx } = useMapToVariable({
      variables,
      mapping,
      setMapping,
      onAssign: onMappingEdit ? handleMappingSelect : undefined,
    });

    // Template ID ref (updated via imperative handle for first-test flow)
    const templateIdRef = useRef(templateId);
    useEffect(() => {
      templateIdRef.current = templateId;
    }, [templateId]);

    // Eval result
    const [isRunning, setIsRunning] = useState(false);
    const [result, setResult] = useState(null);
    const [error, setError] = useState(null);
    // Async error localization poll — see DatasetTestMode for rationale.
    const { state: errorLocalizerState, start: startErrorLocalizerPoll } =
      useErrorLocalizerPoll();

    // ── Fetch project list (skip when project is pre-selected/locked) ──
    useEffect(() => {
      if (projectLocked) return;
      const fetchProjects = async () => {
        setLoadingProjects(true);
        try {
          const { data } = await axios.get(endpoints.project.listProjects(), {
            params: { project_type: "observe" },
          });
          const items = data?.result?.projects || data?.result || [];
          setProjects(Array.isArray(items) ? items : []);
        } catch {
          setProjects([]);
        } finally {
          setLoadingProjects(false);
        }
      };
      fetchProjects();
    }, [projectLocked]);

    // Fetch project detail whenever the selection changes. The list_projects
    // API doesn't include `source`, so without this the user-picked path
    // would never detect voice projects. Also covers the task-flow path
    // where the list fetch is skipped entirely.
    useEffect(() => {
      const pid = projectLocked ? initialProjectId : selectedProjectId;
      if (!pid) {
        setSelectedProjectDetail(null);
        return undefined;
      }
      let cancelled = false;
      (async () => {
        try {
          const { data } = await axios.get(
            endpoints.project.getProjectById(pid),
          );
          if (cancelled) return;
          const detail = data?.result || data || null;
          setSelectedProjectDetail(detail);
        } catch {
          if (!cancelled) setSelectedProjectDetail(null);
        }
      })();
      return () => {
        cancelled = true;
      };
    }, [projectLocked, initialProjectId, selectedProjectId]);

    // ── Fetch data when project or rowType changes ──
    useEffect(() => {
      if (!selectedProjectId) {
        listContinuationRef.current = {
          signature: null,
          cursor: null,
          cursorIdentity: null,
          rows: [],
          requestedCursorIdentities: [],
        };
        setColumns([]);
        setRows([]);
        setTotalRows(0);
        setTotalRowsIsLowerBound(false);
        setCurrentRowIndex(0);
        setLastFetchedKey(null);
        setListReadState("complete");
        setListFailureRetryable(false);
        setListContinuationPending(false);
        return;
      }

      setLoading(true);
      setListReadState("complete");
      setListFailureRetryable(false);
      setTotalRowsIsLowerBound(false);
      setListContinuationPending(false);
      let cancelled = false;
      const requestController = new AbortController();
      const startedAt = Date.now();
      const remainingMs = () =>
        Math.max(1, ANALYTICS_REQUEST_TIMEOUT_MS - (Date.now() - startedAt));
      const fetchKey = `${selectedProjectId}:${rowType}:${effectiveFilterKey}`;
      if (spanRecoveryRef.current?.signature !== fetchKey) {
        spanRecoveryRef.current = null;
        setSpanRecoveryUnavailable(false);
      }
      const selectFreshRows = (freshRows, pending) => {
        const recovery = spanRecoveryRef.current;
        if (!recovery) {
          setRows(freshRows);
          setCurrentRowIndex(0);
          return;
        }
        const index = recovery.identity
          ? freshRows.findIndex(
              (row) =>
                row.project_id === selectedProjectId &&
                getSpanReadIdentityKey(row) === recovery.identity,
            )
          : -1;
        setRows(index < 0 ? [] : freshRows);
        setCurrentRowIndex(Math.max(0, index));
        setSpanRecoveryUnavailable(index < 0 && !pending);
        if (index >= 0) spanRecoveryRef.current = null;
      };
      if (listContinuationRef.current.signature !== fetchKey) {
        listContinuationRef.current = {
          signature: fetchKey,
          cursor: null,
          cursorIdentity: null,
          rows: [],
          requestedCursorIdentities: [],
        };
      }
      const startingCursor = listContinuationRef.current.cursor;
      const startingRows = startingCursor
        ? listContinuationRef.current.rows || []
        : [];
      const continuationSnapshot = startingCursor
        ? {
            signature: fetchKey,
            cursor: startingCursor,
            cursorIdentity: listContinuationRef.current.cursorIdentity,
            rows: [...startingRows],
            requestedCursorIdentities: [
              ...(listContinuationRef.current.requestedCursorIdentities || []),
            ],
          }
        : null;
      const requestedCursorIdentities = new Set(
        listContinuationRef.current.requestedCursorIdentities || [],
      );
      const cursorIdentityByToken = new Map();
      const assertUnconsumedCursor = (identity) => {
        if (
          typeof identity !== "string" ||
          requestedCursorIdentities.has(identity)
        ) {
          throw createListCursorProtocolError(
            "List API returned a repeated continuation cursor",
          );
        }
      };
      const fetchData = async () => {
        if (!startingCursor) setRows([]);
        try {
          if (startingCursor) {
            const startingCursorIdentity =
              listContinuationRef.current.cursorIdentity ||
              listCursorBoundaryIdentity({ next_cursor: startingCursor });
            assertUnconsumedCursor(startingCursorIdentity);
            cursorIdentityByToken.set(startingCursor, startingCursorIdentity);
          }
          const recordContinuation = (metadata) => {
            const nextCursor = metadata?.next_cursor;
            const nextCursorIdentity = listCursorBoundaryIdentity(metadata);
            if (typeof nextCursor !== "string" || nextCursor.length === 0) {
              throw createListCursorProtocolError(
                "List API returned a repeated continuation cursor",
              );
            }
            // A deadline can return this cursor as pending. Only successful
            // responses may mark it consumed, otherwise Continue rejects it.
            assertUnconsumedCursor(nextCursorIdentity);
            cursorIdentityByToken.set(nextCursor, nextCursorIdentity);
          };
          const requestList = (
            endpoint,
            params,
            { voice = false, parser, signal = requestController.signal } = {},
          ) =>
            requestListWithLegacyCursorFallback({
              request: (nextParams) =>
                requestListWithLegacyAttributeKeysFallback({
                  request: (legacyParams) =>
                    readQuery(endpoint, { params: legacyParams, signal }),
                  params: nextParams,
                }),
              params,
              pageParam: voice ? "page" : "page_number",
              firstPage: voice ? 1 : 0,
            }).then((response) => {
              const parsed = parseAxiosResult(response, parser);
              if (params.cursor && !signal.aborted && !cancelled) {
                rememberBoundedListCursorIdentity(
                  requestedCursorIdentities,
                  cursorIdentityByToken.get(params.cursor) ||
                    listCursorBoundaryIdentity({ next_cursor: params.cursor }),
                );
              }
              return parsed;
            });
          if (rowType === "VoiceCall") {
            const requestParams = buildTracingVoicePreviewListParams({
              selectedProjectId,
              effectiveFilters,
            });
            const initialParams = startingCursor
              ? listContinuationParams(requestParams, startingCursor)
              : requestParams;
            const response = await requestList(
              endpoints.project.getCallLogs,
              initialParams,
              { voice: true, parser: parseVoiceCallListResponse },
            );
            const exactRows = await collectExactListRows({
              maxElapsedMs: remainingMs(),
              initialResponse: response,
              initialRows: startingRows,
              targetRowCount: requestParams.page_size,
              rowsFromResponse: (nextResponse) => nextResponse.data.results,
              metadataFromResponse: (nextResponse) => nextResponse.data,
              cancellationSignal: requestController.signal,
              nextResponse: (cursor, signal) =>
                requestList(
                  endpoints.project.getCallLogs,
                  listContinuationParams(requestParams, cursor),
                  {
                    voice: true,
                    parser: parseVoiceCallListResponse,
                    signal,
                  },
                ),
              rowIdentity: (row) => tracingPreviewRowIdentity(rowType, row),
              onContinuation: recordContinuation,
              isCurrent: () => !cancelled,
            });
            const { data } = exactRows.response;
            if (cancelled) return;
            const result = data;
            const rowsOut = exactRows.rows;
            if (exactRows.pending) {
              listContinuationRef.current = {
                signature: fetchKey,
                cursor: exactRows.nextCursor,
                cursorIdentity: exactRows.nextCursorIdentity,
                rows: rowsOut,
                requestedCursorIdentities: [...requestedCursorIdentities],
              };
              setColumns([]);
              setRows(rowsOut);
              setTotalRows(rowsOut.length);
              setTotalRowsIsLowerBound(true);
              setCurrentRowIndex(0);
              setListContinuationPending(true);
              return;
            }
            listContinuationRef.current = {
              signature: fetchKey,
              cursor: null,
              cursorIdentity: null,
              rows: [],
              requestedCursorIdentities: [],
            };
            const nextReadState = getQueryReadState(data);
            setListReadState(
              rowsOut.length > 0 || nextReadState === "sampled"
                ? "complete"
                : nextReadState,
            );
            setColumns(result.config);
            setRows(rowsOut);
            setTotalRows(result.count);
            setTotalRowsIsLowerBound(result.count_is_lower_bound === true);
            setCurrentRowIndex(0);
            setListContinuationPending(false);
            return;
          }

          let endpoint;
          let responseParser;
          const params = buildTracingPreviewListParams({
            selectedProjectId,
            effectiveFilters,
            rowType,
          });
          const initialParams = startingCursor
            ? listContinuationParams(params, startingCursor)
            : params;

          if (rowType === "Span") {
            endpoint = endpoints.project.getSpansForObserveProject();
            responseParser = parseSpanObserveListResponse;
          } else if (rowType === "Trace") {
            endpoint = endpoints.project.getTracesForObserveProject();
            responseParser = parseTraceObserveListResponse;
          } else {
            endpoint = endpoints.project.projectSessionList();
            responseParser = parseSessionObserveListResponse;
          }

          const response = await requestList(endpoint, initialParams, {
            parser: responseParser,
          });
          const exactRows = await collectExactListRows({
            maxElapsedMs: remainingMs(),
            initialResponse: response,
            initialRows: startingRows,
            targetRowCount: params.page_size,
            rowsFromResponse: (nextResponse) => nextResponse.data.table,
            metadataFromResponse: (nextResponse) => nextResponse.data.metadata,
            cancellationSignal: requestController.signal,
            nextResponse: (cursor, signal) =>
              requestList(endpoint, listContinuationParams(params, cursor), {
                parser: responseParser,
                signal,
              }),
            rowIdentity: (row) => tracingPreviewRowIdentity(rowType, row),
            onContinuation: recordContinuation,
            isCurrent: () => !cancelled,
          });
          const { data } = exactRows.response;
          if (cancelled) return;
          const res = data;

          const cols = res.config;
          const tableRows = exactRows.rows;
          if (exactRows.pending) {
            listContinuationRef.current = {
              signature: fetchKey,
              cursor: exactRows.nextCursor,
              cursorIdentity: exactRows.nextCursorIdentity,
              rows: tableRows,
              requestedCursorIdentities: [...requestedCursorIdentities],
            };
            setColumns(cols);
            selectFreshRows(tableRows, true);
            setTotalRows(tableRows.length);
            setTotalRowsIsLowerBound(true);
            setListContinuationPending(true);
            return;
          }
          listContinuationRef.current = {
            signature: fetchKey,
            cursor: null,
            cursorIdentity: null,
            rows: [],
            requestedCursorIdentities: [],
          };
          const nextReadState = getQueryReadState(data);
          setListReadState(
            tableRows.length > 0 || nextReadState === "sampled"
              ? "complete"
              : nextReadState,
          );
          const total = res.metadata?.total_rows ?? tableRows.length;

          setColumns(cols);
          selectFreshRows(tableRows, false);
          setTotalRows(total);
          setTotalRowsIsLowerBound(
            res.metadata?.total_rows_is_lower_bound === true,
          );
          setListContinuationPending(false);
        } catch (error) {
          if (cancelled) return;
          if (continuationSnapshot && !isListCursorProtocolError(error)) {
            // A transport failure does not invalidate rows and a checkpoint
            // already proven by earlier bounded reads. Restore the exact
            // pre-attempt snapshot (including the requested-cursor set before
            // `startingCursor` was consumed) so an explicit retry can safely
            // request the same saved checkpoint once more.
            listContinuationRef.current = continuationSnapshot;
            setListReadState("error");
            setListFailureRetryable(true);
            if (spanRecoveryRef.current) {
              selectFreshRows(continuationSnapshot.rows, true);
            } else {
              setRows(continuationSnapshot.rows);
              setCurrentRowIndex((index) =>
                Math.min(
                  index,
                  Math.max(0, continuationSnapshot.rows.length - 1),
                ),
              );
            }
            setTotalRows(continuationSnapshot.rows.length);
            setTotalRowsIsLowerBound(true);
            setListContinuationPending(true);
            return;
          }
          listContinuationRef.current = {
            signature: fetchKey,
            cursor: null,
            cursorIdentity: null,
            rows: [],
            requestedCursorIdentities: [],
          };
          setListReadState("error");
          setListFailureRetryable(!isListCursorProtocolError(error));
          setColumns([]);
          setRows([]);
          setTotalRows(0);
          setTotalRowsIsLowerBound(false);
          setListContinuationPending(false);
        } finally {
          if (!cancelled) {
            setLoading(false);
            setLastFetchedKey(fetchKey);
          }
        }
      };

      fetchData();
      return () => {
        cancelled = true;
        requestController.abort();
      };
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [selectedProjectId, rowType, effectiveFilterKey, listCursorRevision]);

    // ── Current row ──
    const currentRow = rows[currentRowIndex] || null;
    // Effects clean up after render. Never expose the previous span even for
    // the render between selection and cancellation of its in-flight request.
    const selectedSpanKey = getSpanReadCacheKey(currentRow);
    const spanDetail =
      rowType === "Span"
        ? selectedSpanKey &&
          currentRow?.project_id === selectedProjectId &&
          selectedSpanKey === getSpanReadCacheKey(loadedSpanDetail)
          ? loadedSpanDetail
          : null
        : loadedSpanDetail;

    // ── Session drill-down queries (rowType=Session only) ──
    // These queries assemble the previewed session so the mapping dropdown
    // can walk it: session detail (paginated traces) and the first trace's
    // spans (eager-fetched on session select). React Query handles caching
    // and dedup; cache keys are namespaced under `picker-` to stay isolated
    // from any sibling hook in the wider app.
    const sessionRowSessionId =
      rowType === "Session" ? currentRow?.session_id : null;

    const sessionDetailQuery = useQuery({
      queryKey: ["picker-session-detail", sessionRowSessionId],
      queryFn: async () => {
        const resp = await axios.get(
          `${endpoints.project.traceSession}${sessionRowSessionId}/`,
          { params: { page_number: 0, page_size: 30 } },
        );
        return resp.data?.result || {};
      },
      enabled: !!sessionRowSessionId,
      staleTime: 30_000,
    });

    const sessionFirstTraceId =
      sessionDetailQuery.data?.response?.[0]?.trace_id || null;

    // The same trace id can exist in several projects; rows come from the
    // selected project, so every trace-keyed detail read pins to it.
    const sessionFirstTraceSpansQuery = useQuery({
      queryKey: ["picker-trace-spans", sessionFirstTraceId, selectedProjectId],
      queryFn: async () => {
        const resp = await axios.get(
          endpoints.project.getTrace(sessionFirstTraceId),
          { params: { project_id: selectedProjectId } },
        );
        const r = requireAllSpans(resp.data?.result) || {};
        return {
          trace: r.trace,
          spans: sortSpansForMapping(
            flattenSpanTree(r.observation_spans || []),
          ),
        };
      },
      enabled: !!sessionFirstTraceId,
      staleTime: 30_000,
    });

    // ── Fetch full span/trace detail when row changes ──
    useEffect(() => {
      setDetailError(null);
      if (!currentRow) {
        setSpanDetail(null);
        setLoadingDetail(false);
        return;
      }

      const spanId = currentRow.span_id;
      const traceId = currentRow.trace_id;
      const cacheKey =
        rowType === "Span"
          ? JSON.stringify([
              selectedProjectId,
              "Span",
              getSpanReadCacheKey(currentRow),
            ])
          : JSON.stringify([
              selectedProjectId,
              rowType,
              traceId || spanId || "",
            ]);

      // Cache hit: reuse the exact same detailData reference so the
      // downstream fieldNames memo short-circuits too.
      const cached = detailCacheRef.current.get(cacheKey);
      if (cached) {
        setSpanDetail(cached.detail);
        setLoadingDetail(false);
        return;
      }

      const controller = new AbortController();
      let cancelled = false;
      setSpanDetail(null);
      const fetchDetail = async () => {
        setLoadingDetail(true);
        try {
          let detailData = null;

          // Voice → dedicated voice_call_detail endpoint (transcript,
          // recording URLs, scenario info, customer info, latency, etc.)
          if (rowType === "VoiceCall" && traceId) {
            try {
              const { data } = await axios.get(
                endpoints.project.getVoiceCallDetail,
                {
                  params: { trace_id: traceId, project_id: selectedProjectId },
                  signal: controller.signal,
                },
              );
              const voiceResult = parseVoiceCallDetailResponse(data);
              // Spread row-list fields first as a fallback so we never
              // lose data that was only present on the list row.
              detailData = { ...currentRow, ...voiceResult };
            } catch {
              detailData = { ...currentRow };
            }
          } else if (rowType === "Span") {
            const { spanId: selectedSpanId, params } =
              spanReadRequest(currentRow);
            if (params.project_id !== selectedProjectId)
              throw new Error(SPAN_REFERENCE_ERROR);
            const { data } = await axios.get(
              endpoints.project.getObservationSpan(selectedSpanId),
              { params, signal: controller.signal },
            );
            if (data?.status !== true) throw new Error(SPAN_REFERENCE_ERROR);
            detailData = verifySpanReadResponse(
              currentRow,
              data?.result?.observation_span,
            );
          } else if (rowType === "Trace" && traceId) {
            // Fetch the TRACE detail — same API as the drawer uses.
            // This returns all observation spans with full attributes (including spanAttributes).
            const { data } = await axios.get(
              endpoints.project.getTrace(traceId),
              {
                params: { project_id: selectedProjectId },
                signal: controller.signal,
              },
            );
            const traceResult = requireAllSpans(data?.result);

            const spans = traceResult?.observation_spans;
            const traceInfo = traceResult?.trace || {};
            const allSpans = sortSpansForMapping(flattenSpanTree(spans));
            detailData = { ...traceInfo, spans: allSpans };
          } else if (rowType === "Session") {
            // Sessions are assembled via React Query at the top of the
            // component (sessionDetailQuery + sessionFirstTraceSpansQuery)
            // so the picker can show real session metadata + traces +
            // first-trace spans in the preview pane. The actual
            // assembly/setSpanDetail happens in the watcher effect
            // below — return early here so we don't clobber it with
            // stale row-only data.
            setLoadingDetail(false);
            return;
          } else {
            detailData = { ...currentRow };
          }

          if (cancelled) return;
          detailCacheRef.current.set(cacheKey, { detail: detailData });
          setSpanDetail(detailData);
        } catch (error) {
          if (cancelled) return;
          setSpanDetail(null);
          // 404/409 and local verification failures invalidate the reference.
          // A network/503 failure (including span_reference_unavailable) does
          // not: retry that exact detail read instead of resetting the list.
          const staleReference =
            rowType === "Span" &&
            (error?.message === SPAN_REFERENCE_ERROR ||
              [404, 409].includes(
                error?.statusCode ?? error?.response?.status,
              ));
          setDetailError(
            staleReference
              ? SPAN_REFERENCE_ERROR
              : "Could not load this preview. Retry loading the sample row.",
          );
        } finally {
          if (!cancelled) setLoadingDetail(false);
        }
      };

      fetchDetail();
      return () => {
        cancelled = true;
        controller.abort();
      };
    }, [
      currentRow,
      currentRowIndex,
      rowType,
      selectedProjectId,
      detailRevision,
    ]);

    // ── Session detail watcher ──
    // Compose `spanDetail` from the React Query results when in Session
    // mode. Watches both queries' data so the preview updates as soon as
    // the session detail lands and again when the first-trace spans
    // arrive. Pure assembly — no fetching here, just shaping the object
    // the walker / preview consume.
    useEffect(() => {
      if (rowType !== "Session") return;
      if (!sessionRowSessionId) {
        setSpanDetail(null);
        return;
      }
      const sessionMeta = sessionDetailQuery.data?.session_metadata;
      const traces = sessionDetailQuery.data?.response || [];
      if (!sessionMeta && traces.length === 0) {
        setLoadingDetail(sessionDetailQuery.isLoading);
        return;
      }
      const firstTraceSpans = sessionFirstTraceSpansQuery.data?.spans || [];
      const detailData = {
        ...(sessionMeta || {}),
        traces: traces.map((t, i) => ({
          ...t,
          // First trace gets eager-fetched spans for immediate preview;
          // remaining traces start empty and are stamped unloaded so
          // resolvePath reports their span paths as unknown (silent),
          // not missing.
          spans: i === 0 ? firstTraceSpans : [],
          ...(i === 0 ? {} : { _spansLoaded: false }),
        })),
      };
      setSpanDetail(detailData);
      setLoadingDetail(
        sessionDetailQuery.isLoading || sessionFirstTraceSpansQuery.isLoading,
      );
    }, [
      rowType,
      sessionRowSessionId,
      sessionDetailQuery.data,
      sessionDetailQuery.isLoading,
      sessionFirstTraceSpansQuery.data,
      sessionFirstTraceSpansQuery.isLoading,
    ]);

    // ── Extract displayable fields from current row ──
    const rowFields = useMemo(() => {
      if (!currentRow) return [];
      if (!columns.length) {
        // No column config — use all row keys directly. canonicalEntries
        // drops legacy camelCase aliases attaches so
        // each backend field only appears once.
        return canonicalEntries(currentRow).map(([key, val]) => ({
          key,
          colId: key,
          value: val ?? "",
          raw: val,
        }));
      }
      return columns
        .filter((col) => {
          const name = col.name || col.headerName;
          return col.id && name && !["id", "org_id"].includes(col.id);
        })
        .map((col) => {
          const value = currentRow[col.id] ?? "";
          return {
            key: col.name || col.headerName || col.id,
            colId: col.id,
            value: value != null ? value : "",
            raw: value,
          };
        });
    }, [currentRow, columns]);

    // ── Attribute names for variable mapping dropdown ──
    // Expand nested object keys into dot-notation paths (e.g. input.role,
    // metadata.name). Soft-flatten: attributes inside `span_attributes.*`
    // are surfaced as bare names (e.g. `input` instead of
    // `span_attributes.input`) so users can map variables to short,
    // short field names. Top-level fields with the same name
    // win the deduplication. The resolver below transparently falls back
    // to `span_attributes.<name>` when the top-level lookup misses, so
    // legacy mappings that already stored the full `span_attributes.`
    // prefix continue to work unchanged.
    // Walk the detail payload into dot-notation paths. Split from
    // `fieldNames` below so the expensive recursion only re-runs when the
    // `spanDetail` reference actually changes — navigating rows that share
    // a cache entry returns the same `spanDetail` and skips the walk. Per-
    // trace walked output is also memoised back into `detailCacheRef` so a
    // cross-row bounce gets the same list without re-walking.
    const walkedFromDetail = useMemo(() => {
      const source = spanDetail || null;
      if (!source) return null;

      // Reuse previously walked output for this detail reference if we
      // have it — avoids rewalking when React reuses the same cached
      // detailData object across row toggles.
      for (const entry of detailCacheRef.current.values()) {
        if (entry.detail === source && entry.walked) {
          return entry.walked;
        }
      }

      const walked = walkPaths(source); // { paths, truncated }

      // Persist back into the per-row cache so the next row toggle that
      // resolves to this same detail reference short-circuits the walk.
      for (const [key, entry] of detailCacheRef.current.entries()) {
        if (entry.detail === source) {
          detailCacheRef.current.set(key, { ...entry, walked });
          break;
        }
      }

      return walked;
    }, [spanDetail]);

    // Type-to-deepen: options stay at the eager depth from walkPaths; when
    // the user types past a truncated boundary, expandPaths merges deeper
    // children in. Reset whenever the previewed row changes.
    const [deepenedPaths, setDeepenedPaths] = useState([]);
    const [deepenedTruncated, setDeepenedTruncated] = useState(() => new Set());

    // A prefix stays in `truncatedSet` once known, so without this each
    // backspace across a `.` re-walked the subtree.
    const expandedPrefixesRef = useRef(new Set());

    useEffect(() => {
      setDeepenedPaths([]);
      setDeepenedTruncated(new Set());
      expandedPrefixesRef.current = new Set();
    }, [spanDetail]);

    const unsupportedTaskPath = useCallback(
      (path) =>
        taskMapping &&
        isUnsupportedTaskNativePath(
          path,
          rowType,
          spanDetail,
          exactAttributeFields,
        ),
      [taskMapping, rowType, spanDetail, exactAttributeFields],
    );
    const hasUnsupportedTaskMapping =
      Object.values(mapping).some(unsupportedTaskPath);

    // Mapping-dropdown source: paths walked from the previewed row (eager
    // depth) plus any type-to-deepen additions. Falls back to the row's
    // column keys before the detail has loaded.
    const fieldNames = useMemo(() => {
      const base = walkedFromDetail?.paths;
      const genericFields = base?.length
        ? [...base, ...deepenedPaths]
        : rowFields.map((f) => f?.colId || f?.key);
      return mergeTracingFieldNames(genericFields, exactAttributeFields).filter(
        (path) => !unsupportedTaskPath(path),
      );
    }, [
      walkedFromDetail,
      deepenedPaths,
      rowFields,
      exactAttributeFields,
      unsupportedTaskPath,
    ]);

    // Untouched variables keep the same `fieldNames` reference so their
    // listboxes skip re-filtering while a sibling is being typed into.
    const optionsByVariable = useMemo(() => {
      const fieldSet = new Set(fieldNames);
      const out = {};
      variables.forEach((variable) => {
        const current = mapping[variable];
        out[variable] =
          current && !fieldSet.has(current) && !unsupportedTaskPath(current)
            ? [current, ...fieldNames]
            : fieldNames;
      });
      return out;
    }, [variables, mapping, fieldNames, unsupportedTaskPath]);

    const truncatedSet = useMemo(() => {
      const merged = new Set(walkedFromDetail?.truncated || []);
      deepenedTruncated.forEach((p) => merged.add(p));
      return merged;
    }, [walkedFromDetail, deepenedTruncated]);

    // When the user types a truncated path followed by a dot, walk that node
    // a few more levels and merge the children into the options. Operates on
    // already-loaded detail (session traces beyond the first aren't fetched
    // on demand here — their spans stay unknown, resolved silently).
    const handleMappingInputChange = useCallback(
      (_event, inputValue) => {
        setMappingSearch(inputValue || "");
        if (!inputValue?.endsWith(".")) return;
        const prefix = inputValue.slice(0, -1);
        if (!truncatedSet.has(prefix)) return;
        if (expandedPrefixesRef.current.has(prefix)) return;
        expandedPrefixesRef.current.add(prefix);
        const { paths, truncated } = expandPaths(spanDetail, prefix);
        if (!paths.length) return;
        setDeepenedPaths((prev) => {
          const known = new Set([...(walkedFromDetail?.paths || []), ...prev]);
          const fresh = paths.filter((p) => !known.has(p));
          return fresh.length ? [...prev, ...fresh] : prev;
        });
        setDeepenedTruncated((prev) => {
          const next = new Set(prev);
          truncated.forEach((p) => next.add(p));
          return next;
        });
      },
      [truncatedSet, spanDetail, walkedFromDetail],
    );

    const handleMappingType = useCallback(
      (variable, val) => {
        setActiveMappingVariable(variable);
        handleMappingInputChange(null, val);
        setMapping((prev) => ({ ...prev, [variable]: val }));
        onMappingEdit?.(variable, val);
      },
      [handleMappingInputChange, onMappingEdit],
    );
    const handleMappingOpen = useCallback(
      (variable, val) => {
        setActiveMappingVariable(variable);
        if (allowCustomFieldPath) setMappingSearch(val || variable);
      },
      [allowCustomFieldPath],
    );
    const handleMappingClose = useCallback((variable) => {
      setActiveMappingVariable((prev) => (prev === variable ? null : prev));
    }, []);

    // Notify parent of available fields for autocomplete
    useEffect(() => {
      if (fieldNames.length > 0 && onColumnsLoaded) {
        const cols = fieldNames.map((k) => ({
          id: k,
          name: k,
          dataType: "text",
        }));
        onColumnsLoaded(cols, {});
      }
    }, [fieldNames.join(",")]); // eslint-disable-line react-hooks/exhaustive-deps

    // Auto-map variables to fields when names match
    useEffect(() => {
      if (!fieldNames.length || !variables.length) return;
      const fieldSet = new Set(fieldNames);
      setMapping((prev) => {
        const next = { ...prev };
        let changed = false;
        variables.forEach((v) => {
          // Do not override an optional input merely because a sample
          // field happens to have the same name.
          if (requiredVariables && !requiredVariables.includes(v)) return;
          if (next[v] === "") return;
          // Normalize legacy `span_attributes.X` values to the soft-flattened
          // form when X now exists in the dropdown — otherwise the Select
          // renders blank because the stored value has no matching MenuItem.
          const existing = next[v];
          if (
            typeof existing === "string" &&
            existing.startsWith("span_attributes.")
          ) {
            const stripped = existing.slice("span_attributes.".length);
            if (fieldSet.has(stripped)) {
              next[v] = stripped;
              changed = true;
              return;
            }
          }
          if (next[v] || !autoMapVariables) return;
          const exact = fieldNames.find((f) => f === v);
          const ci =
            !exact &&
            fieldNames.find((f) => f.toLowerCase() === v.toLowerCase());
          const match = exact || ci;
          if (match) {
            next[v] = match;
            changed = true;
          }
        });
        return changed ? next : prev;
      });
    }, [variables, fieldNames, requiredVariables, autoMapVariables]);

    // Keep data availability separate from mapping completeness. In particular,
    // entering an exact attribute cannot recover a failed sample-row request.
    const allMapped = (requiredVariables ?? variables).every((v) =>
      taskMapping && isComposite
        ? typeof mapping[v] === "string" && mapping[v].trim().length > 0
        : mapping[v] && String(mapping[v]).length > 0,
    );
    const sampleStatus =
      loading ||
      isPendingNewFetch ||
      loadingDetail ||
      (rowType === "Span" && currentRow && !spanDetail && !detailError) ||
      (rowType === "Session" &&
        (sessionDetailQuery.isFetching ||
          sessionFirstTraceSpansQuery.isFetching))
        ? "loading"
        : detailError ||
            (rowType === "Session" &&
              (sessionDetailQuery.isError ||
                sessionFirstTraceSpansQuery.isError)) ||
            (!currentRow && listReadState === "error")
          ? "error"
          : currentRow
            ? "ready"
            : listContinuationPending
              ? "pending"
              : "empty";
    const ready =
      (hasDataInjection || (allMapped && !!currentRow)) &&
      !hasUnsupportedTaskMapping &&
      !(taskMapping && !hasDataInjection && sampleStatus !== "ready");
    const canRetrySample = !!currentRow || listFailureRetryable;
    const sampleMessage = hasDataInjection
      ? ""
      : sampleStatus === "error"
        ? `Sample row could not be loaded. ${canRetrySample ? "Retry loading the sample row." : "Change the filters or date range to reload sample rows."}`
        : sampleStatus === "loading"
          ? "Loading sample row."
          : sampleStatus === "pending"
            ? "Continue search to load a sample row."
            : sampleStatus === "empty"
              ? spanRecoveryUnavailable
                ? "The selected span is not available in the refreshed sample list. Change the filters or date range to choose another sample."
                : getQueryReadMessage(listReadState) ||
                  "No sample row matches. Change the filters or date range."
              : "";
    const readinessMessage = [
      sampleMessage,
      hasUnsupportedTaskMapping
        ? "Replace unsupported native field mappings."
        : !hasDataInjection && !allMapped
          ? "Map all variables to enable testing & adding"
          : "",
    ]
      .filter(Boolean)
      .join(" ");
    // Keep the existing two-argument callback contract for other picker hosts.
    useEffect(() => {
      onReadyChange?.(ready, mapping);
      onReadinessChange?.({
        ready,
        allMapped,
        sampleStatus,
        message: readinessMessage,
      });
    }, [
      ready,
      mapping,
      allMapped,
      sampleStatus,
      readinessMessage,
      onReadyChange,
      onReadinessChange,
    ]);
    const retrySampleRow = () => {
      if (
        rowType === "Span" &&
        currentRow &&
        detailError === SPAN_REFERENCE_ERROR
      ) {
        spanRecoveryRef.current = {
          signature: currentFetchKey,
          identity: getSpanReadIdentityKey(currentRow),
        };
        // An explicit retry starts one bounded list read from the beginning.
        // Neither prior cursor rows nor cached details prove a fresh winner.
        listContinuationRef.current = {
          signature: null,
          cursor: null,
          cursorIdentity: null,
          rows: [],
          requestedCursorIdentities: [],
        };
        detailCacheRef.current.clear();
        setSpanRecoveryUnavailable(false);
        setSpanDetail(null);
        setRows([]);
        setLoading(true);
        retryListRead();
      } else if (!currentRow) retryListRead();
      else if (rowType === "Session") {
        if (sessionDetailQuery.isError) sessionDetailQuery.refetch();
        if (sessionFirstTraceSpansQuery.isError)
          sessionFirstTraceSpansQuery.refetch();
      } else retryDetail((revision) => revision + 1);
    };

    // ── Run test ──
    const handleRunTest = useCallback(async () => {
      const tid = templateIdRef.current;
      if (!tid) {
        onTestResult?.(false, "No template ID — save the eval first");
        return;
      }
      setIsRunning(true);
      setResult(null);
      setError(null);

      if (!variables.length && !(taskMapping && isComposite && compositeAdhocConfig)) {
        onTestResult?.(
          false,
          "No variables to map — eval template may still be loading",
        );
        setIsRunning(false);
        return;
      }
      if (!spanDetail) {
        onTestResult?.(
          false,
          "Span data not loaded yet — please wait and retry",
        );
        setIsRunning(false);
        return;
      }

      try {
        // Resolve each mapped variable against the previewed row via the
        // shared per-path walker — the same resolution the dropdown offers,
        // with rowFields as the fallback for annotation columns.
        const scopedMapping = {};
        for (const variable of variables) {
          if (mapping[variable]) scopedMapping[variable] = mapping[variable];
        }

        // Never evaluate a stored preview as the full content: a mapped value
        // read from a side listed in `content_unavailable` refuses the run
        // before any request. The server re-checks every run.
        const unavailableVariables = findUnavailableMappedVariables(
          scopedMapping,
          spanDetail,
          rowFields,
          currentRow,
        );
        if (unavailableVariables.length > 0) {
          const message = contentUnavailableRunMessage(unavailableVariables);
          setError(message);
          onTestResult?.(false, message);
          return;
        }
        // An agent or custom-code eval reads the posted span_context whole,
        // whatever the mapping reads. A composite's children are checked by
        // the server.
        if (!isComposite) {
          const unavailableSides = findUnavailableWholeContextSides({
            evalTypeId,
            evalType,
            rowType,
            spanDetail,
          });
          if (unavailableSides.length > 0) {
            const message = contentUnavailableContextMessage(unavailableSides);
            setError(message);
            onTestResult?.(false, message);
            return;
          }
        }

        const evalMapping = resolveMappingFromRow(
          scopedMapping,
          spanDetail,
          rowFields,
        );
        // The path each mapped value was read from, so the server re-checks
        // only the sides actually read. Session values are resolved by the
        // server from session_id, so no paths are sent.
        const paths = rowType === "Session" ? {} : mappedPaths(scopedMapping);
        const hasPaths = Object.keys(paths).length > 0;

        const autoCtx = buildAutoCtx({ rowType, currentRow, spanDetail });
        const compositeCtx = buildCompositeCtx({
          rowType,
          currentRow,
          spanDetail,
        });

        const compositeConfig = buildCompositeRuntimeConfig({
          codeParams,
        });
        // The server pops `mapping_paths` out of the config before the
        // children run.
        if (hasPaths) compositeConfig.mapping_paths = paths;

        const { data } = isComposite
          ? compositeAdhocConfig
            ? {
                data: {
                  status: true,
                  result: await executeCompositeAdhoc.mutateAsync({
                    ...compositeAdhocConfig,
                    mapping: evalMapping,
                    model,
                    error_localizer: errorLocalizerEnabled,
                    config: compositeConfig,
                    ...compositeCtx,
                  }),
                },
              }
            : await axios.post(
                endpoints.develop.eval.executeCompositeEval(tid),
                {
                  mapping: evalMapping,
                  model,
                  error_localizer: errorLocalizerEnabled,
                  config: compositeConfig,
                  ...compositeCtx,
                },
              )
          : await axios.post(endpoints.develop.eval.evalPlayground, {
              template_id: tid,
              ...(model ? { model } : {}),
              ...(useWorkingCopy ? { use_working_copy: true } : {}),
              error_localizer: errorLocalizerEnabled,
              config: {
                ...(runConfig ? { run_config: runConfig } : {}),
                mapping: evalMapping,
                ...(hasPaths ? { mapping_paths: paths } : {}),
                ...(Object.keys(codeParams || {}).length > 0
                  ? { params: codeParams }
                  : {}),
                ...unsavedDefinitionConfig(unsavedDefinition),
              },
              ...autoCtx,
            });

        if (data?.status) {
          const nextResult = isComposite
            ? {
                output:
                  data.result?.aggregation_enabled &&
                  data.result?.aggregate_score != null
                    ? data.result.aggregate_score
                    : null,
                reason: data.result?.summary || "",
                compositeResult: data.result,
              }
            : data.result;
          setResult(nextResult);
          onTestResult?.(true, nextResult);
          if (!isComposite && errorLocalizerEnabled && data.result?.log_id) {
            startErrorLocalizerPoll(data.result.log_id);
          }
        } else {
          // A successful HTTP response can still carry a failed evaluation.
          // Do not treat the result payload as user-safe: provider, query, and
          // infrastructure errors have historically been returned here.
          const errMsg = "Evaluation failed. Please retry.";
          setError(errMsg);
          onTestResult?.(false, errMsg);
        }
      } catch (err) {
        const errMsg = getSafeActionErrorMessage(
          err,
          "Failed to run evaluation. Please retry.",
        );
        setError(errMsg);
        onTestResult?.(false, errMsg);
      } finally {
        setIsRunning(false);
      }
    }, [
      templateId,
      variables,
      mapping,
      spanDetail,
      rowFields,
      currentRow,
      rowType,
      onTestResult,
      errorLocalizerEnabled,
      isComposite,
      compositeAdhocConfig,
      startErrorLocalizerPoll,
      taskMapping,
      codeParams,
      runConfig,
      model,
      useWorkingCopy,
      unsavedDefinition,
      evalType,
      evalTypeId,
    ]);

    useImperativeHandle(
      ref,
      () => ({
        runTest: (overrideTemplateId) => {
          if (overrideTemplateId) templateIdRef.current = overrideTemplateId;
          handleRunTest();
        },
      }),
      [handleRunTest],
    );

    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
          height: "100%",
        }}
      >
        {/* Project selector — hidden when pre-selected (e.g. task flow) */}
        {!projectLocked && (
          <Box>
            <Typography variant="body2" fontWeight={600} sx={{ mb: 0.5 }}>
              Project
              <Typography component="span" sx={{ color: "status.danger.fg" }}>
                *
              </Typography>
            </Typography>
            <Autocomplete
              size="small"
              options={projects}
              getOptionLabel={(opt) => opt?.name || opt?.id || ""}
              value={projects.find((p) => p.id === selectedProjectId) || null}
              onChange={(_, val) => {
                setSelectedProjectId(val?.id || "");
                setMapping({});
                setColumns([]);
              }}
              loading={loadingProjects}
              openOnFocus
              renderInput={(params) => (
                <TextField
                  {...params}
                  placeholder="Search projects..."
                  InputProps={{
                    ...params.InputProps,
                    sx: { ...params.InputProps.sx, fontSize: "11px" },
                    endAdornment: loadingProjects ? (
                      <InputAdornment position="end">
                        <CircularProgress size={14} />
                      </InputAdornment>
                    ) : (
                      params.InputProps.endAdornment
                    ),
                  }}
                />
              )}
              renderOption={(props, option) => {
                const { key, ...rest } = props;
                return (
                  <Box
                    component="li"
                    key={key}
                    {...rest}
                    sx={{ ...rest.sx, fontSize: "11px" }}
                  >
                    {option.name || option.id}
                  </Box>
                );
              }}
              ListboxProps={{ style: { maxHeight: 250 } }}
            />
          </Box>
        )}

        {/* Voice indicator — voice projects always map to voice calls, so
            the row-type tabs are replaced by a static chip that mirrors the
            "Voice Calls" label shown in the task flow's live preview. */}
        {!rowTypeLocked && !!selectedProjectId && isVoiceProject && (
          <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
            <Typography variant="body2" fontWeight={600}>
              Row Type
            </Typography>
            <Chip label="Voice Calls" size="small" />
          </Box>
        )}

        {/* Row type toggle — hidden when:
            - row type is pre-set by parent (task flow)
            - no project selected yet (nothing to type against)
            - selected project is a voice/simulator project (always
              VoiceCall, row type isn't meaningful) */}
        {!rowTypeLocked && !!selectedProjectId && !isVoiceProject && (
          <Box>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ fontSize: "11px", display: "block", mb: 0.75 }}
            >
              Run evaluations on
            </Typography>
            <SegmentedTabs
              value={rowType}
              onChange={(_, val) => {
                setRowType(val);
                setMapping({});
              }}
              sx={{ width: "fit-content" }}
            >
              {ROW_TYPE_OPTIONS.map((t) => (
                <Tab
                  key={t.value}
                  value={t.value}
                  label={
                    <Box
                      sx={{ display: "flex", alignItems: "center", gap: 0.5 }}
                    >
                      <Iconify icon={t.icon} width={13} />
                      {t.label}
                    </Box>
                  }
                />
              ))}
            </SegmentedTabs>
          </Box>
        )}

        {hostsFilter && !!selectedProjectId && (
          <Box>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ fontSize: "11px", display: "block", mb: 0.75 }}
            >
              Narrow down which{" "}
              {rowType === "Trace"
                ? "traces"
                : rowType === "Session"
                  ? "sessions"
                  : rowType === "VoiceCall"
                    ? "voice calls"
                    : "spans"}{" "}
              to preview
            </Typography>
            <TaskFilterBar
              control={internalFilterForm.control}
              setValue={internalFilterForm.setValue}
              projectId={selectedProjectId}
              isSimulator={isVoiceProject}
              rowType={rowType}
              toolbarStart={
                <DateRangePill
                  dateFilter={previewDateFilter}
                  setDateFilter={setPreviewDateFilter}
                  sx={{ height: 30, fontSize: 11 }}
                />
              }
            />
          </Box>
        )}

        {/* Loading */}
        {(loading || isPendingNewFetch) && (
          <Box sx={{ display: "flex", justifyContent: "center", py: 2 }}>
            <ContentSkeleton variant="panel" />
          </Box>
        )}

        {selectedProjectId &&
          listContinuationPending &&
          !loading &&
          !isPendingNewFetch && (
            <Box
              role="status"
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 1,
                px: 1.5,
                py: 1,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "6px",
                bgcolor: "action.hover",
              }}
            >
              <Typography variant="caption" color="text.secondary">
                Preparing exact results. Continue from the saved position to
                search the next bounded batch.
              </Typography>
              <Button
                size="small"
                variant="outlined"
                onClick={continueListSearch}
              >
                Continue search
              </Button>
            </Box>
          )}

        {/* Row navigator */}
        {selectedProjectId &&
          (rows?.length ?? 0) > 0 &&
          !loading &&
          !isPendingNewFetch && (
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 1,
              }}
            >
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ fontSize: "11px" }}
              >
                Row {Math.min(currentRowIndex + 1, rows?.length ?? 0)} of{" "}
                {rows?.length ?? 0}
                {(totalRows ?? 0) > (rows?.length ?? 0) && (
                  <Typography
                    component="span"
                    sx={{
                      fontSize: "11px",
                      color: "text.disabled",
                      ml: 0.5,
                    }}
                  >
                    ({totalRowsIsLowerBound ? "≥" : ""}
                    {totalRows} matching total)
                  </Typography>
                )}
              </Typography>
              <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
                <IconButton
                  size="small"
                  disabled={currentRowIndex === 0}
                  aria-label="Previous row"
                  onClick={() => {
                    setCurrentRowIndex((i) => Math.max(0, i - 1));
                    setResult(null);
                    setError(null);
                    onClearResult?.();
                  }}
                >
                  <Iconify icon="solar:alt-arrow-left-linear" width={14} />
                </IconButton>
                <IconButton
                  size="small"
                  disabled={currentRowIndex >= (rows?.length ?? 0) - 1}
                  aria-label="Next row"
                  onClick={() => {
                    setCurrentRowIndex((i) =>
                      Math.min((rows?.length ?? 0) - 1, i + 1),
                    );
                    setResult(null);
                    setError(null);
                    onClearResult?.();
                  }}
                >
                  <Iconify icon="solar:alt-arrow-right-linear" width={14} />
                </IconButton>
              </Box>
            </Box>
          )}

        {/* Span/Trace detail — table format like DatasetTestMode */}
        {loadingDetail && (
          <Box sx={{ display: "flex", justifyContent: "center", py: 2 }}>
            <CircularProgress size={18} />
          </Box>
        )}

        {detailError && !loadingDetail && (
          <Typography role="alert" variant="body2" color="error" sx={{ py: 2 }}>
            {detailError}
          </Typography>
        )}

        {spanDetail && !loadingDetail && (
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "6px",
              overflow: "hidden",
            }}
          >
            {/* Search */}
            <Box
              sx={{
                px: 1,
                py: 0.75,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <TextField
                size="small"
                fullWidth
                placeholder="Search columns or values..."
                value={tableSearch}
                onChange={(e) => setTableSearch(e.target.value)}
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
                  sx: { fontSize: "11px", height: 28 },
                }}
              />
            </Box>

            {/* Header */}
            <Box
              sx={{
                display: "flex",
                px: 1.5,
                py: 0.5,
                backgroundColor: "background.neutral",
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <Typography
                variant="caption"
                fontWeight={600}
                sx={{ width: 130, flexShrink: 0 }}
              >
                Columns
              </Typography>
              <Typography variant="caption" fontWeight={600} sx={{ flex: 1 }}>
                Value
              </Typography>
            </Box>

            {/* Rows — iterate span detail keys, flatten span_attributes */}
            <Box sx={{ maxHeight: 400, overflowY: "auto" }}>
              {(() => {
                // canonicalEntries skips the camelCase aliases that may exist in legacy objects — otherwise every field shows up twice
                // in the span detail table.
                const raw = canonicalEntries(spanDetail).filter(
                  ([key]) => key !== "spans",
                );
                const spanAttrs = spanDetail?.span_attributes;
                if (
                  !spanAttrs ||
                  typeof spanAttrs !== "object" ||
                  Array.isArray(spanAttrs)
                ) {
                  return sortEntries(raw);
                }
                const topKeys = new Set(raw.map(([k]) => k));
                const flattened = raw.filter(([k]) => k !== "span_attributes");
                for (const [k, v] of canonicalEntries(spanAttrs)) {
                  if (!topKeys.has(k)) {
                    flattened.push([k, v]);
                  }
                }
                return sortEntries(flattened);
              })()
                .filter(([key, val]) => {
                  if (!tableSearch.trim()) return true;
                  const q = tableSearch.toLowerCase();
                  return key.toLowerCase().includes(q) || deepMatch(val, q);
                })
                .map(([key, val]) => {
                  const isObj =
                    val !== null &&
                    val !== undefined &&
                    typeof val === "object" &&
                    !Array.isArray(val);
                  const isArr = Array.isArray(val);
                  const isEmpty =
                    val === null ||
                    val === undefined ||
                    val === "" ||
                    (isObj && Object.keys(val).length === 0) ||
                    (isArr && val.length === 0);

                  // Audio detection — voice calls surface recording URLs
                  // as direct fields (recording_url, stereo_recording_url,
                  // audio_url …) and a nested `recording` object with
                  // per-track URLs. Render playable audio inline.
                  const isRecordingObject = isObj && isRecordingObjectKey(key);
                  const recordingTracks = isRecordingObject
                    ? collectRecordingTracks(val)
                    : [];
                  const isPlayableString =
                    typeof val === "string" &&
                    (isAudioKey(key) || isAudioUrlString(val));
                  return (
                    <Box
                      key={key}
                      sx={{
                        display: "flex",
                        alignItems: "flex-start",
                        px: 1.5,
                        py: 0.6,
                        borderBottom: "1px solid",
                        borderColor: "divider",
                        "&:last-child": { borderBottom: "none" },
                        "&:hover": { backgroundColor: "action.hover" },
                        // Reveal the map/copy action only on row hover.
                        ...rowHoverSx,
                      }}
                    >
                      <CustomTooltip
                        show
                        title={key}
                        placement="top-start"
                        enterDelay={300}
                        arrow
                        size="small"
                      >
                        <Typography
                          variant="caption"
                          fontWeight={500}
                          noWrap
                          sx={{
                            width: keyColWidth,
                            flexShrink: 0,
                            pt: 0.25,
                          }}
                        >
                          {key}
                        </Typography>
                      </CustomTooltip>
                      <DraggableColResizer
                        getCurrentWidth={() => keyColWidthRef.current}
                        onResize={setKeyColWidth}
                        minWidth={80}
                        maxWidth={600}
                      />
                      <Box sx={{ flex: 1, minWidth: 0, overflow: "hidden" }}>
                        {isEmpty ? (
                          <Typography variant="caption" color="text.disabled">
                            —
                          </Typography>
                        ) : isPlayableString ? (
                          <InlineAudio src={val} />
                        ) : isRecordingObject && recordingTracks.length > 0 ? (
                          <RecordingGroup tracks={recordingTracks} />
                        ) : isObj || isArr ? (
                          <JsonValueTree
                            value={val}
                            expanded={expandedCols[key]}
                            onToggle={() =>
                              setExpandedCols((prev) => ({
                                ...prev,
                                [key]: !prev[key],
                              }))
                            }
                          />
                        ) : (
                          <Tooltip
                            title={
                              <Box
                                component="span"
                                sx={{
                                  display: "block",
                                  whiteSpace: "pre-wrap",
                                  wordBreak: "break-all",
                                  fontFamily: "monospace",
                                  fontSize: 11,
                                  maxWidth: 520,
                                }}
                              >
                                {formatTooltipValue(val)}
                              </Box>
                            }
                            placement="top-start"
                            enterDelay={300}
                            arrow
                          >
                            <Typography
                              variant="caption"
                              color="primary.main"
                              sx={{
                                fontSize: "11px",
                                wordBreak: "break-all",
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                display: "-webkit-box",
                                WebkitLineClamp: expandedCols[key] ? 999 : 2,
                                WebkitBoxOrient: "vertical",
                                cursor: "pointer",
                              }}
                              onClick={() =>
                                setExpandedCols((prev) => ({
                                  ...prev,
                                  [key]: !prev[key],
                                }))
                              }
                            >
                              {/* Defensive: this branch should only be
                                  reached for primitives (the upstream
                                  isObj/isArr check routes objects to
                                  JsonValueTree). If something slips
                                  through, JSON.stringify rather than
                                  falling back to "[object Object]". */}
                              {typeof val === "boolean"
                                ? String(val)
                                : typeof val === "string"
                                  ? `"${val}"`
                                  : val !== null && typeof val === "object"
                                    ? JSON.stringify(val)
                                    : String(val)}
                            </Typography>
                          </Tooltip>
                        )}
                      </Box>
                      {renderRowMapAction(key)}
                    </Box>
                  );
                })}

              {/* Spans section — shared renderer with TaskLivePreview. */}
              <SpanRowList
                spans={spanDetail.spans}
                expandedCols={expandedCols}
                setExpandedCols={setExpandedCols}
                tableSearch={tableSearch}
              />
            </Box>
          </Box>
        )}

        {/* Empty state */}
        {selectedProjectId &&
          !loading &&
          !isPendingNewFetch &&
          !listContinuationPending &&
          getQueryReadMessage(listReadState) && (
            <Box
              role="status"
              sx={{
                px: 1.5,
                py: 1,
                mb: rows.length > 0 ? 1 : 0,
                borderRadius: "6px",
                border: "1px solid",
                borderColor: "status.warning.border",
                backgroundColor: "status.warning.bg",
              }}
            >
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 1,
                }}
              >
                <Typography
                  variant="caption"
                  sx={{ color: "status.warning.fg" }}
                >
                  {getQueryReadMessage(listReadState)}
                </Typography>
                {listReadState === "error" && listFailureRetryable && (
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={retryListRead}
                  >
                    Retry
                  </Button>
                )}
              </Box>
            </Box>
          )}

        {selectedProjectId &&
          !loading &&
          !isPendingNewFetch &&
          !listContinuationPending &&
          listReadState === "complete" &&
          totalRows === 0 && (
            <Box
              sx={{
                display: "flex",
                flexDirection: "column",
                alignItems: "center",
                gap: 0.75,
                py: 3,
                border: "1px dashed",
                borderColor: "divider",
                borderRadius: "8px",
              }}
            >
              <Iconify
                icon="solar:table-linear"
                width={25}
                sx={{ color: "text.disabled" }}
              />
              <Typography
                variant="body2"
                fontWeight={600}
                color="text.secondary"
              >
                No matching{" "}
                {rowType === "VoiceCall"
                  ? "voice calls"
                  : `${rowType.toLowerCase()}s`}{" "}
                found
              </Typography>
              <Typography variant="caption" color="text.disabled">
                Try changing the filters or date range.
              </Typography>
            </Box>
          )}

        {taskMapping &&
          !hasDataInjection &&
          (sampleStatus === "error" ||
            (spanRecoveryUnavailable && sampleStatus === "empty")) && (
            <Box role="status">
              <Typography variant="caption" color="error.main">
                {sampleMessage}
              </Typography>
              {canRetrySample && (
                <Button
                  size="small"
                  variant="outlined"
                  onClick={retrySampleRow}
                >
                  Retry loading sample row
                </Button>
              )}
            </Box>
          )}

        {/* Variable mapping */}
        {variables.length > 0 &&
          (() => {
            const isLoadingRowColumns =
              !!selectedProjectId &&
              (loading || isPendingNewFetch || loadingDetail);
            // The exact lookup refetches per keystroke; disabling the control
            // would close its popup, so it only drives the spinner on the
            // actively edited row.
            const isFetchingExactForProject =
              !!selectedProjectId && isFetchingExactAttributes;
            const mappingDisabledTooltip = isLoadingRowColumns
              ? "Columns are being fetched"
              : "";
            const exactAttributeReadMessage = getAttributeLookupMessage(
              exactAttributeReadState,
            );
            return (
              <Box
                data-testid={
                  taskMapping ? "task-variable-mapping-section" : undefined
                }
                sx={
                  taskMapping
                    ? {
                        position: "sticky",
                        bottom: 0,
                        zIndex: 2,
                        bgcolor: "background.paper",
                        borderTop: "1px solid",
                        borderColor: "divider",
                        pt: 1.5,
                        pb: 1,
                        mt: 1,
                        maxHeight: 260,
                        overflowY: "auto",
                      }
                    : undefined
                }
              >
                <Typography
                  variant="caption"
                  fontWeight={600}
                  sx={{ mb: 0.5, display: "block" }}
                >
                  Variable Mapping
                </Typography>
                {exactAttributeReadMessage && (
                  <Box
                    role="status"
                    sx={{
                      px: 1,
                      py: 0.5,
                      mb: 0.75,
                      borderRadius: "4px",
                      border: "1px solid",
                      borderColor: "status.warning.border",
                      backgroundColor: "status.warning.bg",
                    }}
                  >
                    <Typography
                      variant="caption"
                      sx={{ color: "status.warning.fg" }}
                    >
                      {exactAttributeReadMessage}
                    </Typography>
                  </Box>
                )}
                {allowCustomFieldPath && hasNextAttributePage && (
                  <Box sx={{ mb: 0.75 }}>
                    <Button
                      size="small"
                      variant="text"
                      disabled={isFetchingNextAttributePage}
                      onClick={() =>
                        fetchNextAttributePage?.()?.catch?.(() => undefined)
                      }
                      sx={{ px: 0, minWidth: 0 }}
                    >
                      {isFetchingNextAttributePage
                        ? "Loading more attributes…"
                        : isNextAttributePageError
                          ? "Retry loading attributes"
                          : "Load more attributes"}
                    </Button>
                  </Box>
                )}
                <Box
                  sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}
                >
                  {variables.map((variable) => (
                    <MappingRow
                      key={variable}
                      variable={variable}
                      optional={requiredVariables && !requiredVariables.includes(variable)}
                      commitOnInput={taskMapping && isComposite}
                      options={optionsByVariable[variable] || fieldNames}
                      value={mapping[variable] || ""}
                      errorMessage={
                        unsupportedTaskPath(mapping[variable])
                          ? taskNativeMappingMessage(mapping[variable])
                          : undefined
                      }
                      allowCustomFieldPath={allowCustomFieldPath}
                      disabled={isLoadingRowColumns}
                      isFetchingColumns={
                        isLoadingRowColumns ||
                        (isFetchingExactForProject &&
                          activeMappingVariable === variable)
                      }
                      disabledTooltip={mappingDisabledTooltip}
                      onSelect={handleMappingSelect}
                      onType={handleMappingType}
                      onOpen={handleMappingOpen}
                      onClose={handleMappingClose}
                    />
                  ))}
                </Box>
              </Box>
            );
          })()}

        {/* Map-from-table menu — shared across mapping surfaces */}
        {mapMenu}

        {/* Result */}
        {result && (
          <EvalResultDisplay
            result={{
              ...result,
              ...(errorLocalizerState.status
                ? { error_localizer_status: errorLocalizerState.status }
                : {}),
              ...(errorLocalizerState.message
                ? { error_localizer_message: errorLocalizerState.message }
                : {}),
              ...(errorLocalizerState.details
                ? {
                    error_details:
                      errorLocalizerState.details.error_analysis ||
                      errorLocalizerState.details,
                    selected_input_key:
                      errorLocalizerState.details.selected_input_key,
                    input_data: errorLocalizerState.details.input_data,
                    input_types: errorLocalizerState.details.input_types,
                  }
                : {}),
            }}
          />
        )}

        {error && (
          <Box
            sx={{
              p: 1.5,
              borderRadius: "6px",
              border: "1px solid",
              borderColor: "status.danger.border",
              backgroundColor: "status.danger.bg",
            }}
          >
            <Typography variant="caption" sx={{ color: "status.danger.fg" }}>
              {typeof error === "string" ? error : JSON.stringify(error)}
            </Typography>
          </Box>
        )}
      </Box>
    );
  },
);

TracingTestMode.displayName = "TracingTestMode";

TracingTestMode.propTypes = {
  templateId: PropTypes.string,
  variables: PropTypes.array,
  requiredVariables: PropTypes.arrayOf(PropTypes.string),
  onMappingEdit: PropTypes.func,
  codeParams: PropTypes.object,
  runConfig: PropTypes.object,
  onTestResult: PropTypes.func,
  onColumnsLoaded: PropTypes.func,
  onClearResult: PropTypes.func,
  onReadyChange: PropTypes.func,
  onReadinessChange: PropTypes.func,
  hasDataInjection: PropTypes.bool,
  initialProjectId: PropTypes.string,
  initialRowType: PropTypes.string,
  initialMapping: PropTypes.object,
  seedProjectId: PropTypes.string,
  seedRowType: PropTypes.string,
  onTestMappingChange: PropTypes.func,
  isComposite: PropTypes.bool,
  compositeAdhocConfig: PropTypes.object,
  localFilters: PropTypes.array,
  allowCustomFieldPath: PropTypes.bool,
  taskMapping: PropTypes.bool,
  autoMapVariables: PropTypes.bool,
  useWorkingCopy: PropTypes.bool,
  unsavedDefinition: PropTypes.object,
  evalType: PropTypes.string,
  evalTypeId: PropTypes.string,
};

export default TracingTestMode;
