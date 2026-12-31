import React, {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Chip,
  CircularProgress,
  Divider,
  IconButton,
  InputAdornment,
  Link,
  Skeleton,
  TextField,
  Typography,
} from "@mui/material";
import { ThemeProvider, useTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "src/components/snackbar";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { useWatch } from "react-hook-form";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { readQuery, endpoints } from "src/utils/axios";
import { requireAllSpans } from "src/api/project/trace-detail-error";
import { canonicalEntries, copyToClipboard } from "src/utils/utils";
import { fDateTimeLocal } from "src/utils/format-time";
import { ROW_TYPE_LABELS } from "src/utils/constants";
import { executeEvalForRow } from "src/sections/evals/utils/evalExecution";
import { extractTaskEvalCodeParams } from "src/sections/common/EvalPicker/evalReadOnly";
import {
  resolvePath,
  sortSpansForMapping,
} from "src/sections/evals/utils/rowPathWalker";
import {
  isMappingPath,
  mappingPathLabel,
} from "src/sections/evals/utils/evalMappingPath";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";

import { JsonValueTree } from "src/sections/evals/components/DatasetTestMode";
import EvalResultDisplay from "src/sections/evals/components/EvalResultDisplay";
import SpanRowList from "src/sections/evals/components/SpanRowList";
import { effectiveUsage } from "src/components/traceDetail/spanUsageRollup";
import {
  messageText,
  normalizeChat,
  tryJson,
  wrappedChatOf,
} from "src/sections/common/Values/sniff";
import { tipText } from "src/sections/common/Values/tipText";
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
import { ID_ONLY_FIELDS } from "src/sections/projects/LLMTracing/idFields";
import {
  getSpanReadCacheKey,
  getSpanReadIdentityKey,
  SPAN_REFERENCE_ERROR,
  spanReadRequest,
  verifySpanReadResponse,
} from "src/sections/projects/LLMTracing/spanReadReference";
import { serializeFilterForApi } from "src/api/contracts/filter-contract";
import { ANALYTICS_REQUEST_TIMEOUT_MS } from "src/config/runtime_limits";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { isTaskPreviewProjectKindReady } from "../taskProjectKind";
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
  serializeTaskFilterRowsForApi,
  taskFilterColumnId,
  taskFilterColumnType,
} from "src/sections/common/EvalsTasks/task_filter_serialization";
import { QUERY_FAILED_RETRY_MESSAGE } from "src/utils/queryReadState";
import { isRawIdValue, previewFieldLabel, shortId } from "./previewFieldLabels";
import { scrollCueSx, useMoreBelow } from "./previewCounts";
import { useSamplingPreview } from "./samplingPreviewSummary";
import {
  parseAxiosResult,
  parseSessionObserveListResponse,
  parseSpanObserveListResponse,
  parseTraceObserveListResponse,
  parseVoiceCallDetailResponse,
  parseVoiceCallListResponse,
} from "src/api/project/observe-contracts";
import { formatSpend, formatTokenCount, formatTokens } from "./spendFormat";

// Cost fields ("cost", "total_cost", "gen_ai.usage.cost") and the input
// count each total-token field is paired with.
const COST_KEY = /(^|[._])cost$/i;
const TOTAL_TOKEN_KEYS = new Map(
  Object.entries({
    total_tokens: ["prompt_tokens", "completion_tokens"],
    "llm.token_count.total": [
      "llm.token_count.prompt",
      "llm.token_count.completion",
    ],
    "gen_ai.usage.total_tokens": [
      "gen_ai.usage.input_tokens",
      "gen_ai.usage.output_tokens",
    ],
  }),
);
const TOKEN_COUNT_KEYS = new Set(Array.from(TOTAL_TOKEN_KEYS.values()).flat());
const NUMERIC_TEXT = /^-?\d+(\.\d+)?(e[+-]?\d+)?$/i;
const isNumericValue = (value) =>
  (typeof value === "number" && Number.isFinite(value)) ||
  (typeof value === "string" && NUMERIC_TEXT.test(value.trim()));

const toFiniteTokenNumber = (value) =>
  isNumericValue(value) ? Number(value) : null;

// Track whether any contributing span in effectiveUsage's rollup actually
// reported prompt_tokens / completion_tokens so absent counts stay null ("—")
// instead of turning into 0.
function entryTokenPresence(entry, usage = effectiveUsage(entry)) {
  if (!(usage.total > 0)) return { hasPrompt: false, hasCompletion: false };
  if (!usage.inherited) {
    const span = entry?.observation_span || {};
    return {
      hasPrompt: isNumericValue(span.prompt_tokens),
      hasCompletion: isNumericValue(span.completion_tokens),
    };
  }
  return (entry?.children || []).reduce(
    (acc, child) => {
      const childUsage = effectiveUsage(child);
      if (!(childUsage.total > 0)) return acc;
      const p = entryTokenPresence(child, childUsage);
      return {
        hasPrompt: acc.hasPrompt || p.hasPrompt,
        hasCompletion: acc.hasCompletion || p.hasCompletion,
      };
    },
    { hasPrompt: false, hasCompletion: false },
  );
}

function rollupSpanTreeEntries(entries, summary) {
  if (!Array.isArray(entries) || entries.length === 0) return null;
  let prompt = 0;
  let completion = 0;
  let total = 0;
  let hasPrompt = false;
  let hasCompletion = false;
  let hasTotal = false;
  for (const entry of entries) {
    const usage = effectiveUsage(entry);
    if (!(usage.total > 0)) continue;
    const presence = entryTokenPresence(entry, usage);
    total += usage.total;
    hasTotal = true;
    if (presence.hasPrompt) {
      prompt += usage.prompt;
      hasPrompt = true;
    }
    if (presence.hasCompletion) {
      completion += usage.completion;
      hasCompletion = true;
    }
  }
  const summaryTotal =
    entries.length > 1 ? toFiniteTokenNumber(summary?.total_tokens) : null;
  if (!hasTotal && !(summaryTotal > 0)) return null;
  return {
    prompt: hasPrompt ? prompt : null,
    completion: hasCompletion ? completion : null,
    total: summaryTotal > 0 ? summaryTotal : total,
  };
}

function applyPreviewUsageEntries(entries, usage) {
  if (!usage) return entries;
  const next = [...entries];
  const indexByKey = new Map(next.map(([k], i) => [k, i]));
  for (const [key, value] of [
    ["prompt_tokens", usage.prompt],
    ["completion_tokens", usage.completion],
    ["total_tokens", usage.total],
  ]) {
    const idx = indexByKey.get(key);
    if (value != null) {
      if (idx !== undefined) next[idx] = [key, value];
      else next.push([key, value]);
    } else if (
      idx !== undefined &&
      (!isNumericValue(next[idx][1]) || Number(next[idx][1]) === 0)
    ) {
      next[idx] = [key, null];
    }
  }
  return next;
}

const JSON_PREVIEW_MAX_CHARS = 120;
const JSON_PREVIEW_MAX_ITEMS = 4;

function parseStructuredValue(val) {
  if (typeof val !== "string") return null;
  const raw = val.trim();
  if (!raw.startsWith("{") && !raw.startsWith("[")) return null;
  const { ok, value } = tryJson(raw);
  return ok && value !== null && typeof value === "object"
    ? { parsed: value, raw }
    : null;
}

const shortenPreview = (text) => {
  const clean = String(text).replace(/\s+/g, " ").trim();
  return clean.length <= JSON_PREVIEW_MAX_CHARS
    ? clean
    : `${clean.slice(0, JSON_PREVIEW_MAX_CHARS - 1).trimEnd()}…`;
};

const inlineScalar = (v) => {
  if (v === null || v === undefined || v === "") return "—";
  if (typeof v !== "object") return String(v).replace(/\s+/g, " ").trim();
  if (Array.isArray(v))
    return `${v.length} ${v.length === 1 ? "item" : "items"}`;
  const n = canonicalEntries(v).length;
  return `${n} ${n === 1 ? "key" : "keys"}`;
};

function formatJsonStringPreview(value, raw) {
  const chat = Array.isArray(value)
    ? normalizeChat(value)
    : wrappedChatOf(value)?.chat ??
      (typeof value.role === "string" && "content" in value
        ? { messages: [value] }
        : null);
  if (chat?.messages?.length) {
    const nonSystem = chat.messages.filter((m) => m?.role !== "system");
    const list = nonSystem.length ? nonSystem : chat.messages;
    for (let i = list.length - 1; i >= 0; i -= 1) {
      const text = messageText(list[i]).trim();
      if (text) return shortenPreview(text);
    }
  }
  const items = Array.isArray(value)
    ? value.map(inlineScalar)
    : canonicalEntries(value).map(([k, v]) => `${k}: ${inlineScalar(v)}`);
  if (items.length === 0) return raw;
  const joined = items.slice(0, JSON_PREVIEW_MAX_ITEMS).join(", ");
  return shortenPreview(
    items.length > JSON_PREVIEW_MAX_ITEMS ? `${joined}…` : joined,
  );
}

// The text a plain row value shows, and its exact value for the hover title
// when the text differs from it: the task's project by name (withProjectName
// has already put the name in place of the id), numbers with units, a JSON
// string as short readable text (its formatted JSON in the title), and all
// other values (including local dates) as previewValueText shows them.
const rowValueText = (key, val, { projectId, projectName, row }) => {
  if (key === "project" && projectName && projectId && val === projectName)
    return { text: projectName, title: String(projectId) };
  const structured = parseStructuredValue(val);
  if (structured) {
    const text = formatJsonStringPreview(structured.parsed, structured.raw);
    return text === structured.raw ? { text } : { text, title: tipText(val) };
  }
  const raw = String(val);
  // Spend reads "<$0.01" under a cent; the exact amount
  // stays in the hover title.
  if (COST_KEY.test(key) && isNumericValue(val)) {
    return { text: formatSpend(val), title: `$${raw}` };
  }
  // Total tokens read "162 tokens (82 in, 80 out)" when the row has the
  // input count.
  if (TOTAL_TOKEN_KEYS.has(key) && isNumericValue(val)) {
    const [inputKey, outputKey] = TOTAL_TOKEN_KEYS.get(key);
    const input = row.get(inputKey);
    const output = row.get(outputKey);
    return {
      text: formatTokens(
        val,
        isNumericValue(input) ? input : null,
        isNumericValue(output) ? output : null,
      ),
      title: raw,
    };
  }
  if (TOKEN_COUNT_KEYS.has(key) && isNumericValue(val)) {
    return { text: formatTokenCount(val), title: raw };
  }
  const text = previewValueText(val);
  return text === raw ? { text } : { text, title: raw };
};

// One form row → one wire entry. No cross-row merging: it would collapse
// "not_contains A AND not_contains B" into "in [A, B]" (inverting intent) and
// is unsupported for numbers (the BE has no number `in`). OR is expressed
// within a single multi-value `in`/`not_in` row.
// eslint-disable-next-line react-refresh/only-export-components
export function buildApiFilterArray(oldFormatFilters, startDate, endDate) {
  const userFilters = serializeTaskFilterRowsForApi(
    oldFormatFilters,
    (row) => ({
      omitColumnType:
        ID_ONLY_FIELDS.has(taskFilterColumnId(row)) &&
        taskFilterColumnType(row, taskFilterColumnId(row)) === "SYSTEM_METRIC",
    }),
  );

  if (startDate && endDate) {
    userFilters.push(
      serializeFilterForApi({
        column_id: "created_at",
        filter_config: {
          filter_type: "datetime",
          filter_op: "between",
          filter_value: [
            new Date(startDate).toISOString(),
            new Date(endDate).toISOString(),
          ],
        },
      }),
    );
  }

  return userFilters;
}

const TASK_PREVIEW_CURSOR_ROW_TYPES = new Set([
  "voiceCalls",
  "traces",
  "spans",
  "sessions",
]);

const isTaskPreviewCursorRowType = (rowType) =>
  TASK_PREVIEW_CURSOR_ROW_TYPES.has(rowType);

// Trace/span/session/voice previews opt into signed bounded continuation and
// navigate one row at a time. Filling an eager 50-row preview could force many
// serial bounded scans before the first usable row rendered.
// eslint-disable-next-line react-refresh/only-export-components
export function buildTaskPreviewListParams({ rowType, projectId, apiFilters }) {
  const cursorCapable = isTaskPreviewCursorRowType(rowType);
  return {
    project_id: projectId,
    ...(rowType === "voiceCalls" ? { page: 1 } : { page_number: 0 }),
    page_size: cursorCapable ? 1 : 50,
    filters: JSON.stringify(apiFilters),
    ...(cursorCapable ? { cursor_mode: true } : {}),
    // Span rows are read for identity; attributes come from the span detail.
    ...(rowType === "spans" ? { attribute_keys: "[]" } : {}),
  };
}

const taskPreviewRowIdentity = (rowType, row) => {
  if (rowType === "voiceCalls") {
    return row?.call_id || row?.id || row?.trace_id || null;
  }
  if (rowType === "sessions") {
    return row?.session_id || row?.id || null;
  }
  if (rowType === "traces") {
    return row?.trace_id || row?.id || null;
  }
  return getSpanReadIdentityKey(row);
};

// An empty preview only means "your filters matched nothing" when a filter
// was sent. Without one, the project simply has no data in this window yet,
// and only a task that runs on new incoming data will ever evaluate any.
// How long the first read may take before the pane stops waiting and offers
// Try again instead of an indefinite loading state.
const PREVIEW_FIND_TIMEOUT_MS = 15000;

const emptyPreviewHint = ({ hasUserFilters, runType }) => {
  if (hasUserFilters) return "Adjust filters to see matching data";
  return runType === "continuous"
    ? "This project has no data in this time window yet. New data will be evaluated as it arrives."
    : "This project has no data in this time window yet. Choose New incoming data to evaluate it as it arrives.";
};

// Deep search: check if a value (including nested JSON) matches query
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

// The row table shows plain values: text without JSON quotes and timestamps
// as local dates. Objects keep their tree view.
// eslint-disable-next-line react-refresh/only-export-components
export function previewValueText(val) {
  // Only zoned ISO instants become dates; other text is shown as sent.
  if (typeof val === "string") {
    const structured = parseStructuredValue(val);
    if (structured)
      return formatJsonStringPreview(structured.parsed, structured.raw);
    return fDateTimeLocal(val) || val;
  }
  if (val !== null && typeof val === "object") return JSON.stringify(val);
  return String(val);
}

// The project is chosen above the preview, so its ID adds nothing here.
const PROJECT_ID_KEYS = new Set(["project_id", "project"]);
const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
function withProjectName(entries, projectId, projectName) {
  const isProjectId = ([key, val]) =>
    PROJECT_ID_KEYS.has(key) &&
    typeof val === "string" &&
    (val === projectId || UUID_PATTERN.test(val));
  const kept = entries.filter((entry) => !isProjectId(entry));
  // Show the name in its place, once, when the row named a project.
  return projectName &&
    kept.length < entries.length &&
    !kept.some(([key]) => key === "project")
    ? [["project", projectName], ...kept]
    : kept;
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

// Flatten span tree into an ordered list with smart indexing.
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
      nameCountMap[name] = (nameCountMap[name] || 0) + 1;
      const nameIndex = nameCountMap[name];
      const path = parentPath ? `${parentPath} › ${name}` : name;

      result.push({
        ...s,
        _depth: depth,
        _path: path,
        _nameIndex: nameIndex,
        _nameTotal: 0,
      });

      if (item.children?.length) {
        result.push(
          ...flattenSpanTree(item.children, depth + 1, path, nameCountMap),
        );
      }
    }
  }

  if (isRoot) {
    for (const span of result) {
      span._nameTotal = nameCountMap[span.name || "span"] || 1;
    }
  }

  return result;
}

// The preview content box and its "More below" cue. The preview can run past
// the panel's bottom edge, at the footer row. Its own component so the scroll
// listeners bind when the box mounts: before a project is picked the pane
// renders a small empty state without this box.
const ScrollMoreCue = ({ show, label, testId }) =>
  show ? (
    <Typography
      aria-hidden="true"
      data-testid={testId}
      variant="caption"
      color="text.secondary"
      sx={scrollCueSx}
    >
      {label}
    </Typography>
  ) : null;

ScrollMoreCue.propTypes = {
  show: PropTypes.bool.isRequired,
  label: PropTypes.string.isRequired,
  testId: PropTypes.string.isRequired,
};

const PreviewScrollArea = ({ children }) => {
  const previewScroll = useMoreBelow();
  return (
    <>
      <Box
        ref={previewScroll.ref}
        onScroll={previewScroll.measure}
        data-testid="row-preview-scroll"
        sx={{
          flex: 1,
          minHeight: 0,
          overflow: "auto",
          px: 2,
          py: 1.5,
          scrollPaddingBottom: "48px",
        }}
      >
        <Box>{children}</Box>
      </Box>
      <ScrollMoreCue
        show={previewScroll.moreBelow}
        label="More below"
        testId="row-preview-scroll-cue"
      />
    </>
  );
};

PreviewScrollArea.propTypes = {
  children: PropTypes.node,
};

// ───────────────────────────────────────────────────────────────
// Main
// ───────────────────────────────────────────────────────────────
const TaskLivePreview = forwardRef(function TaskLivePreview(
  {
    control,
    projectId,
    onTestStateChange,
    waitForProjectKind = false,
    // The create page knows the Observe project list came back empty: there is
    // nothing to pick, so the empty pane points at Observe setup instead.
    noProjects = false,
  },
  ref,
) {
  const [currentRowIndex, setCurrentRowIndex] = useState(0);
  const [tableSearch, setTableSearch] = useState("");
  const [expandedCols, setExpandedCols] = useState({});
  // Per-eval test results keyed by eval index:
  //   { [idx]: { status: "running" | "success" | "error", result?, error? } }
  const [testResults, setTestResults] = useState({});
  const [isTesting, setIsTesting] = useState(false);
  const testGenerationRef = useRef(0);
  const pendingNextRowIndexRef = useRef(null);
  const failedListContinuationRef = useRef(null);
  const queryClient = useQueryClient();

  const formFilters = useWatch({ control, name: "filters" });
  const startDate = useWatch({ control, name: "startDate" });
  const endDate = useWatch({ control, name: "endDate" });
  const evalsDetails = useWatch({ control, name: "evalsDetails" });
  const rowType = useWatch({ control, name: "rowType" }) || "spans";
  const samplingPolicy = useWatch({ control, name: "samplingPolicy" });
  // This estimate describes the sample, not the rows in the navigator.
  const [samplingEstimate] = useSamplingPreview(control);
  const sampleCounts = samplingPolicy && samplingEstimate?.compact;
  const runType = useWatch({ control, name: "runType" });
  const isCursorPreview = isTaskPreviewCursorRowType(rowType);
  const previewRowNoun = (ROW_TYPE_LABELS[rowType] || "rows").toLowerCase();
  // The create form starts with `spans`, then resolves simulator projects to
  // `voiceCalls`. Reuse TaskConfigPanel's cached project-detail query and do
  // not start a list request until that reconciliation is complete. This
  // removes the voice -> span -> voice abort chain from Live Preview without
  // adding another HTTP request (React Query deduplicates the shared key).
  const {
    data: previewProjectDetails,
    isSuccess: previewProjectDetailsResolved,
    isError: previewProjectDetailsError,
    isFetching: previewProjectDetailsFetching,
    refetch: refetchPreviewProjectDetails,
  } = useGetProjectDetails(projectId, waitForProjectKind && Boolean(projectId));
  const previewProjectKindReady = isTaskPreviewProjectKindReady({
    waitForProjectKind,
    projectDetailsResolved: previewProjectDetailsResolved,
    projectSource: previewProjectDetails?.source,
    rowType,
  });

  const apiFilters = useMemo(
    () => buildApiFilterArray(formFilters, startDate, endDate),
    [formFilters, startDate, endDate],
  );
  // Unfinished filter rows never reach the request, so only rows that are
  // actually sent count as filters here.
  const hasUserFilters = useMemo(
    () => buildApiFilterArray(formFilters).length > 0,
    [formFilters],
  );
  const previewScopeKey = useMemo(
    () => JSON.stringify([rowType, projectId || null, apiFilters]),
    [apiFilters, projectId, rowType],
  );
  const [listContinuation, setListContinuation] = useState(null);
  const activeListContinuation =
    listContinuation?.scopeKey === previewScopeKey ? listContinuation : null;
  const resumeCursor = activeListContinuation?.cursor || null;
  const previousPreviewScopeKeyRef = useRef(previewScopeKey);
  // Signed cursors are snapshot- and scope-bound. Remove every cached list
  // response for the scope being left so A -> B -> A starts a fresh read
  // instead of resurrecting A's old cursor or accumulated rows.
  useEffect(() => {
    const previousScopeKey = previousPreviewScopeKeyRef.current;
    if (previousScopeKey !== previewScopeKey) {
      queryClient.removeQueries({
        predicate: (query) => {
          const key = query?.queryKey || [];
          if (key[0] !== "task-preview-list") return false;
          return (
            JSON.stringify([key[1], key[2] || null, key[3] || []]) ===
            previousScopeKey
          );
        },
      });
      previousPreviewScopeKeyRef.current = previewScopeKey;
      setListContinuation(null);
      failedListContinuationRef.current = null;
    }
    pendingNextRowIndexRef.current = null;
    setCurrentRowIndex(0);
  }, [previewScopeKey, queryClient]);

  // ── Fetch list of matching rows ──
  const {
    data: listData,
    isLoading: listLoading,
    isFetching: listFetching,
    isSuccess: listSuccess,
    isError: listError,
    error: listQueryError,
    refetch: refetchList,
  } = useQuery({
    queryKey: [
      "task-preview-list",
      rowType,
      projectId,
      apiFilters,
      resumeCursor,
    ],
    queryFn: async ({ signal }) => {
      if (!projectId) return { rows: [], total: 0, columns: [] };
      const startedAt = Date.now();
      const remainingMs = () =>
        Math.max(1, ANALYTICS_REQUEST_TIMEOUT_MS - (Date.now() - startedAt));

      // A lazy continuation can traverse several empty bounded chunks before
      // its transport fails. Retry from the last unconsumed signed checkpoint
      // retained by that attempt instead of replaying the already-proven
      // prefix from the cursor stored in React state.
      const failedListContinuation =
        failedListContinuationRef.current?.scopeKey === previewScopeKey
          ? failedListContinuationRef.current
          : null;
      const attemptListContinuation =
        failedListContinuation || activeListContinuation;
      const attemptCursor = attemptListContinuation?.cursor || null;

      // Cursors are opaque and query-bound. Keep every cursor successfully
      // consumed for this exact project/filter scope so a repeated or cyclic
      // backend chain fails closed instead of spinning forever. The pending
      // continuation itself is deliberately not in this set until this
      // request successfully consumes it.
      const requestedCursorIdentities = new Set(
        attemptListContinuation?.requestedCursorIdentities || [],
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
      if (attemptCursor) {
        const attemptCursorIdentity =
          attemptListContinuation?.cursorIdentity ||
          listCursorBoundaryIdentity({ next_cursor: attemptCursor });
        assertUnconsumedCursor(attemptCursorIdentity);
        cursorIdentityByToken.set(attemptCursor, attemptCursorIdentity);
      }

      const recordContinuation = (metadata) => {
        const nextCursor = metadata?.next_cursor;
        const nextCursorIdentity = listCursorBoundaryIdentity(metadata);
        if (typeof nextCursor !== "string" || nextCursor.length === 0) {
          throw createListCursorProtocolError(
            "List API returned a repeated continuation cursor",
          );
        }
        // A dispatched cursor is not consumed until its response succeeds.
        // The follower returns this same cursor when its wall expires.
        assertUnconsumedCursor(nextCursorIdentity);
        cursorIdentityByToken.set(nextCursor, nextCursorIdentity);
      };

      const continuationResult = (
        nextCursor,
        nextCursorIdentity,
        accumulatedRows = [],
        continuationMetadata = {},
      ) => {
        if (!nextCursor) return null;
        // The shared per-attempt follower checks cycles inside one bounded
        // attempt. This second guard covers a cycle that lands exactly on the
        // attempt boundary and points back to any cursor consumed earlier.
        if (
          typeof nextCursorIdentity !== "string" ||
          requestedCursorIdentities.has(nextCursorIdentity)
        ) {
          throw createListCursorProtocolError(
            "List API returned a repeated continuation cursor",
          );
        }
        return {
          cursor: nextCursor,
          cursorIdentity: nextCursorIdentity,
          requestedCursorIdentities: [...requestedCursorIdentities],
          rows: accumulatedRows,
          ...continuationMetadata,
        };
      };

      const requestList = async (
        url,
        params,
        { voice = false, parser, signal: requestSignal = signal } = {},
      ) => {
        try {
          const response = await requestListWithLegacyCursorFallback({
            request: (nextParams) =>
              requestListWithLegacyAttributeKeysFallback({
                request: (legacyParams) =>
                  readQuery(url, {
                    params: legacyParams,
                    signal: requestSignal,
                  }),
                params: nextParams,
              }),
            params,
            pageParam: voice ? "page" : "page_number",
            firstPage: voice ? 1 : 0,
          });
          const parsed = parseAxiosResult(response, parser);
          if (params.cursor && !requestSignal.aborted && !signal.aborted) {
            rememberBoundedListCursorIdentity(
              requestedCursorIdentities,
              cursorIdentityByToken.get(params.cursor) ||
                listCursorBoundaryIdentity({ next_cursor: params.cursor }),
            );
          }
          return parsed;
        } catch (error) {
          const failedCursor = params?.cursor;
          if (
            !signal.aborted &&
            !requestSignal.aborted &&
            typeof failedCursor === "string" &&
            failedCursor.length > 0 &&
            !isListCursorProtocolError(error)
          ) {
            const failedCursorIdentity =
              cursorIdentityByToken.get(failedCursor) ||
              listCursorBoundaryIdentity({ next_cursor: failedCursor });
            failedListContinuationRef.current = {
              scopeKey: previewScopeKey,
              ...attemptListContinuation,
              cursor: failedCursor,
              cursorIdentity: failedCursorIdentity,
              requestedCursorIdentities: [...requestedCursorIdentities].filter(
                (identity) => identity !== failedCursorIdentity,
              ),
              rows: attemptListContinuation?.rows || [],
            };
          }
          throw error;
        }
      };

      const completeListAttempt = (result) => {
        if (failedListContinuationRef.current?.scopeKey === previewScopeKey) {
          failedListContinuationRef.current = null;
        }
        return result;
      };

      if (rowType === "voiceCalls") {
        const requestParams = buildTaskPreviewListParams({
          rowType,
          projectId,
          apiFilters,
        });
        const resp = await requestList(
          endpoints.project.getCallLogs,
          attemptCursor
            ? listContinuationParams(requestParams, attemptCursor)
            : requestParams,
          { voice: true, parser: parseVoiceCallListResponse },
        );
        const exactRows = await collectExactListRows({
          maxElapsedMs: remainingMs(),
          initialResponse: resp,
          initialRows: attemptListContinuation?.rows || [],
          targetRowCount:
            (attemptListContinuation?.rows?.length || 0) +
            requestParams.page_size,
          rowsFromResponse: (response) => response.data.results,
          metadataFromResponse: (response) => response.data,
          cancellationSignal: signal,
          nextResponse: (cursor, requestSignal) =>
            requestList(
              endpoints.project.getCallLogs,
              listContinuationParams(requestParams, cursor),
              {
                voice: true,
                parser: parseVoiceCallListResponse,
                signal: requestSignal,
              },
            ),
          onContinuation: recordContinuation,
          isCurrent: () => !signal.aborted,
          rowIdentity: (row) => taskPreviewRowIdentity(rowType, row),
        });
        const result = exactRows.response.data;
        const rowsOut = exactRows.rows;
        // Bounded cursor chunks may expose only a page-local/lower-bound
        // count. Never let lazy navigation shrink a total already shown for
        // this immutable preview scope, and retain the conservative qualifier.
        const total = Math.max(
          result.count,
          rowsOut.length,
          attemptListContinuation?.total || 0,
        );
        const totalIsLowerBound = Boolean(
          result.count_is_lower_bound ||
            attemptListContinuation?.totalIsLowerBound,
        );
        return completeListAttempt({
          rows: rowsOut,
          total,
          totalIsLowerBound,
          columns: result.config,
          continuation: continuationResult(
            exactRows.nextCursor,
            exactRows.nextCursorIdentity,
            rowsOut,
            {
              total,
              totalIsLowerBound,
            },
          ),
        });
      }

      let url;
      let responseParser;
      switch (rowType) {
        case "traces":
          url = endpoints.project.getTracesForObserveProject();
          responseParser = parseTraceObserveListResponse;
          break;
        case "spans":
          url = endpoints.project.getSpansForObserveProject();
          responseParser = parseSpanObserveListResponse;
          break;
        case "sessions":
          url = endpoints.project.projectSessionList();
          responseParser = parseSessionObserveListResponse;
          break;
        default:
          url = endpoints.project.getSpansForObserveProject();
          responseParser = parseSpanObserveListResponse;
      }

      const requestParams = buildTaskPreviewListParams({
        rowType,
        projectId,
        apiFilters,
      });
      const resp = await requestList(
        url,
        attemptCursor
          ? listContinuationParams(requestParams, attemptCursor)
          : requestParams,
        { parser: responseParser },
      );
      const exactRows = await collectExactListRows({
        maxElapsedMs: remainingMs(),
        initialResponse: resp,
        initialRows: attemptListContinuation?.rows || [],
        targetRowCount:
          (attemptListContinuation?.rows?.length || 0) +
          requestParams.page_size,
        rowsFromResponse: (response) => response.data.table,
        metadataFromResponse: (response) => response.data.metadata,
        cancellationSignal: signal,
        nextResponse: (cursor, requestSignal) =>
          requestList(url, listContinuationParams(requestParams, cursor), {
            parser: responseParser,
            signal: requestSignal,
          }),
        onContinuation: recordContinuation,
        isCurrent: () => !signal.aborted,
        rowIdentity: (row) => taskPreviewRowIdentity(rowType, row),
      });
      const result = exactRows.response.data;
      const rowsOut = exactRows.rows;
      // A bounded continuation may report only its page-local count. Preserve
      // the best total already observed for this immutable preview scope.
      const total = Math.max(
        result.metadata.total_rows || 0,
        rowsOut.length,
        attemptListContinuation?.total || 0,
      );
      const totalIsLowerBound = Boolean(
        result.metadata.total_rows_is_lower_bound ||
          attemptListContinuation?.totalIsLowerBound,
      );
      return completeListAttempt({
        rows: rowsOut,
        total,
        totalIsLowerBound,
        columns: result.config,
        continuation: continuationResult(
          exactRows.nextCursor,
          exactRows.nextCursorIdentity,
          rowsOut,
          {
            total,
            totalIsLowerBound,
          },
        ),
      });
    },
    enabled: !!projectId && previewProjectKindReady,
    refetchOnWindowFocus: false,
    // Let the user resume the retained checkpoint explicitly after a pause.
    retry: false,
    staleTime: 10000,
    // Each continuation result contains the current accumulated preview rows.
    // Drop the superseded cursor-keyed query as soon as it becomes inactive so
    // N browsed rows retain one O(N) result rather than N cumulative snapshots.
    gcTime: 0,
    // A continuation is the same immutable preview scope. Keep its current row
    // visible while the next exact match is resolved.
    placeholderData:
      isCursorPreview && resumeCursor
        ? (previousData) => previousData
        : undefined,
    // Live Preview renders its own generic failure state; suppress backend
    // query text (including ClickHouse exception details) globally.
    meta: { errorHandled: true },
  });

  const retryableListContinuationError = Boolean(
    listError &&
      activeListContinuation?.cursor &&
      !isListCursorProtocolError(listQueryError),
  );
  const retryableColdListError = Boolean(
    listError &&
      !activeListContinuation?.cursor &&
      !isListCursorProtocolError(listQueryError),
  );
  const rows =
    listData?.rows ||
    (retryableListContinuationError ? activeListContinuation?.rows : []) ||
    [];
  const columns = listData?.columns || [];
  const pendingListContinuation = listData?.continuation || null;
  const matchingTotal = listData?.total ?? rows.length;
  const matchingTotalIsLowerBound = listData?.totalIsLowerBound === true;
  const currentRow = rows[currentRowIndex] || null;
  // Whether the project has no data in this window: null until the read
  // gives a definite answer, and false whenever a filter was sent, because
  // then the filter, not the project, may be what matched nothing.
  const listAnswered =
    Boolean(projectId) &&
    previewProjectKindReady &&
    listSuccess &&
    (rows.length > 0 || !pendingListContinuation);
  const noDataYet = listAnswered ? rows.length === 0 && !hasUserFilters : null;

  // ── Resolve: loading ends in a row, an empty state or an error ──
  const stillFinding =
    Boolean(projectId) &&
    !(waitForProjectKind && previewProjectDetailsError) &&
    (!previewProjectKindReady || listLoading);
  const [findingTimedOut, setFindingTimedOut] = useState(false);
  const [findingAttempt, setFindingAttempt] = useState(0);
  useEffect(() => {
    setFindingTimedOut(false);
    if (!stillFinding) return undefined;
    const timer = setTimeout(
      () => setFindingTimedOut(true),
      PREVIEW_FIND_TIMEOUT_MS,
    );
    return () => clearTimeout(timer);
  }, [stillFinding, previewScopeKey, findingAttempt]);
  const showFindingTimeout = stillFinding && findingTimedOut;
  const retryFinding = async () => {
    setFindingTimedOut(false);
    setFindingAttempt((n) => n + 1);
    if (previewProjectDetailsError || !previewProjectKindReady) {
      refetchPreviewProjectDetails();
    }
    // A refetch of a read that has never answered joins that read; cancel it
    // first so Try again really asks again.
    await queryClient.cancelQueries({
      queryKey: [
        "task-preview-list",
        rowType,
        projectId,
        apiFilters,
        resumeCursor,
      ],
    });
    refetchList();
  };

  const handleNextRow = useCallback(() => {
    if (currentRowIndex < rows.length - 1) {
      setCurrentRowIndex((index) => index + 1);
      return;
    }
    if (!isCursorPreview || !pendingListContinuation || listFetching) return;

    pendingNextRowIndexRef.current = rows.length;
    setListContinuation({
      scopeKey: previewScopeKey,
      ...pendingListContinuation,
    });
  }, [
    currentRowIndex,
    isCursorPreview,
    listFetching,
    pendingListContinuation,
    previewScopeKey,
    rows.length,
  ]);

  useEffect(() => {
    const nextIndex = pendingNextRowIndexRef.current;
    if (nextIndex === null) return;
    if (rows.length > nextIndex) {
      pendingNextRowIndexRef.current = null;
      setCurrentRowIndex(nextIndex);
      return;
    }
    if (listError || (!listFetching && !pendingListContinuation)) {
      pendingNextRowIndexRef.current = null;
    }
  }, [listError, listFetching, pendingListContinuation, rows.length]);

  // ── Fetch full detail for the currently selected row ──
  const {
    data: spanDetail,
    isLoading: detailLoading,
    isError: detailError,
  } = useQuery({
    queryKey: [
      "task-preview-detail",
      projectId,
      rowType,
      currentRow?.trace_id,
      currentRow?.span_id,
      currentRow?.session_id,
      rowType === "spans" ? getSpanReadCacheKey(currentRow) : null,
    ],
    queryFn: async ({ signal }) => {
      if (!currentRow) return null;
      const traceId = currentRow.trace_id;
      // Rows come from this project's list; the same trace id can exist in
      // other projects, so pin every trace-keyed detail read to this one.
      const pin = { project_id: projectId };

      let detailData = null;

      // Voice calls → dedicated voice_call_detail endpoint with transcript,
      // recording URLs, scenario info, customer info, latency metrics, etc.
      if (rowType === "voiceCalls" && traceId) {
        try {
          const { data } = await axios.get(
            endpoints.project.getVoiceCallDetail,
            { params: { trace_id: traceId, ...pin }, signal },
          );
          const voiceResult = parseVoiceCallDetailResponse(data);
          detailData = { ...currentRow, ...voiceResult };
        } catch {
          detailData = { ...currentRow };
        }
      } else if (rowType === "spans") {
        const { spanId, params } = spanReadRequest(currentRow);
        if (params.project_id !== projectId)
          throw new Error(SPAN_REFERENCE_ERROR);
        const { data } = await axios.get(
          endpoints.project.getObservationSpan(spanId),
          { params, signal },
        );
        if (data?.status !== true) throw new Error(SPAN_REFERENCE_ERROR);
        detailData = verifySpanReadResponse(
          currentRow,
          data?.result?.observation_span,
        );
      } else if (rowType === "traces" && traceId) {
        const { data } = await axios.get(endpoints.project.getTrace(traceId), {
          params: pin,
          signal,
        });
        const traceResult = requireAllSpans(data?.result);

        const spans = traceResult?.observation_spans;
        const traceInfo = traceResult?.trace || {};
        const allSpans = sortSpansForMapping(flattenSpanTree(spans));
        const traceUsage = rollupSpanTreeEntries(spans, traceResult?.summary);
        detailData = {
          ...traceInfo,
          ...(traceUsage ? { _previewUsage: traceUsage } : {}),
          spans: allSpans,
        };
      } else if (rowType === "sessions" && currentRow?.session_id) {
        // Sessions need a layered fetch: list_sessions returns flat
        // session-summary rows (id, total_cost, traces_count, etc.) but
        // no nested traces/spans. resolvePath (the "(not in row)" check)
        // needs the actual session shape so mapping paths like
        // `traces.<i>.input` and
        // `traces.0.spans.<j>.<key>` resolve. Two-step fetch:
        //   1) GET /tracer/trace-session/<id>/ → paginated trace list
        //      (no spans nested per the BE contract)
        //   2) GET /tracer/trace/<first_trace_id>/ → spans tree for the
        //      first trace. Span-level mapping paths only resolve for
        //      the first trace in the preview; deeper drill-in would
        //      need a click-to-fetch UI that we don't have here yet.
        const sid = currentRow.session_id;
        let sessionMeta = {};
        let traces = [];
        try {
          const sResp = await axios.get(
            `${endpoints.project.traceSession}${sid}/`,
            { params: { page_number: 0, page_size: 30 }, signal },
          );
          const sResult = sResp.data?.result || {};
          sessionMeta = sResult.session_metadata || {};
          traces = sResult.response || [];
        } catch {
          // Session fetch failed — fall back to the flat row so the
          // user at least sees session-summary fields.
          detailData = { ...currentRow };
        }

        if (!detailData) {
          let firstTraceSpans = [];
          const firstTraceId = traces[0]?.trace_id;
          if (firstTraceId) {
            try {
              const tResp = await axios.get(
                endpoints.project.getTrace(firstTraceId),
                { params: pin, signal },
              );
              const tResult = requireAllSpans(tResp.data?.result) || {};
              firstTraceSpans = sortSpansForMapping(
                flattenSpanTree(tResult.observation_spans || []),
              );
            } catch {
              // Trace fetch failed — leave empty; the rest of the
              // preview still works with trace-level fields.
            }
          }
          detailData = {
            ...sessionMeta,
            traces: traces.map((t, i) => ({
              ...t,
              spans: i === 0 ? firstTraceSpans : [],
              ...(i === 0 ? {} : { _spansLoaded: false }),
            })),
          };
        }
      } else {
        detailData = { ...currentRow };
      }

      return detailData;
    },
    enabled: !!currentRow,
    refetchOnWindowFocus: false,
    staleTime: 10000,
    meta: { errorHandled: true },
  });

  // Invalidate pending attempts before the new inputs are painted, including
  // same-length eval edits and project changes that reuse a row identity.
  useLayoutEffect(() => {
    setTestResults({});
    setIsTesting(false);
    return () => {
      // Also invalidate on unmount and A -> B -> A navigation.
      testGenerationRef.current += 1;
    };
  }, [currentRow, evalsDetails, previewScopeKey, spanDetail]);

  // ── Test all configured evals on the current row ──
  const handleRunTest = useCallback(async () => {
    if (!currentRow || !evalsDetails?.length || !spanDetail) return;

    const generation = ++testGenerationRef.current;
    setIsTesting(true);
    setTestResults(
      evalsDetails.reduce((acc, _ev, idx) => {
        acc[idx] = { status: "running" };
        return acc;
      }, {}),
    );

    await Promise.all(
      evalsDetails.map(async (evalItem, idx) => {
        const templateId = evalItem?.template_id;
        if (!templateId) {
          setTestResults((prev) => ({
            ...prev,
            [idx]: {
              status: "error",
              error: "Missing template id — re-add this eval",
            },
          }));
          return;
        }
        // Forward the saved data_injection flags so the BE enables the
        // matching auto-context (matches EvalPickerConfigFull's tracing tab).
        const diFlags =
          evalItem?.data_injection ||
          evalItem?.config?.run_config?.data_injection ||
          evalItem?.config?.data_injection ||
          {};
        const configExtras =
          Object.keys(diFlags).length > 0
            ? { run_config: { data_injection: diFlags } }
            : {};
        const codeParams = extractTaskEvalCodeParams(evalItem);
        const result = await executeEvalForRow({
          evalItem,
          rowType,
          currentRow,
          spanDetail,
          mapping: evalItem?.mapping || {},
          codeParams,
          singleEvalConfigExtras: configExtras,
          compositeConfigExtras: configExtras,
        });
        if (testGenerationRef.current !== generation) return;
        if (result.ok) {
          setTestResults((prev) => ({
            ...prev,
            [idx]: {
              status: "success",
              // EvalResultDisplay reads `compositeResult` for composite or
              // the legacy `output`/`reason`/`score` keys for single.
              result: result.isComposite
                ? {
                    output: result.output,
                    reason: result.reason,
                    compositeResult: result.compositeResult,
                  }
                : result.raw,
            },
          }));
        } else {
          setTestResults((prev) => ({
            ...prev,
            [idx]: {
              status: "error",
              error: result.errorMessage || "Failed to run eval",
            },
          }));
        }
      }),
    ).finally(() => {
      if (testGenerationRef.current === generation) {
        setIsTesting(false);
      }
    });
  }, [currentRow, evalsDetails, spanDetail, rowType]);

  // Expose runTest to parent via ref so the Test button in the page
  // footer can trigger it
  useImperativeHandle(
    ref,
    () => ({
      runTest: handleRunTest,
    }),
    [handleRunTest],
  );

  // Notify parent of test-readiness + loading state so it can enable /
  // disable / spin the footer Test button
  let previewStatus = "none";
  if (projectId) {
    if (
      showFindingTimeout ||
      (waitForProjectKind && previewProjectDetailsError) ||
      listError
    ) {
      previewStatus = "error";
    } else if (stillFinding) {
      previewStatus = "loading";
    } else if (rows.length > 0) {
      previewStatus = "found";
    } else if (pendingListContinuation) {
      previewStatus = "partial";
    } else {
      previewStatus = "empty";
    }
  }
  const rowCount = rows.length;
  useEffect(() => {
    if (!onTestStateChange) return;
    onTestStateChange({
      canTest: !!currentRow && !!spanDetail && (evalsDetails?.length || 0) > 0,
      isTesting,
      noDataYet,
      previewStatus,
      rowCount,
      matchingTotal,
      matchingTotalIsLowerBound,
    });
  }, [
    previewStatus,
    rowCount,
    matchingTotal,
    matchingTotalIsLowerBound,
    currentRow,
    spanDetail,
    evalsDetails?.length,
    isTesting,
    noDataYet,
    onTestStateChange,
  ]);

  // Before a project is picked the pane is a small empty state at its natural
  // height, not a half-empty column or one grey line.
  if (!projectId) {
    return (
      <Box
        aria-label="Matching row workspace"
        sx={{
          px: 2,
          py: 4,
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          textAlign: "center",
          gap: 0.75,
        }}
      >
        <Iconify
          icon="solar:document-text-linear"
          width={25}
          sx={{ color: "text.disabled" }}
        />
        <Typography
          variant="subtitle2"
          fontWeight={600}
          sx={{ fontSize: "12px" }}
        >
          A matching row appears here
        </Typography>
        {noProjects ? (
          <Typography
            variant="body2"
            color="text.secondary"
            sx={{ fontSize: "11px" }}
          >
            There are no projects to preview yet.{" "}
            <Link
              component={RouterLink}
              href={paths.dashboard.observe}
              underline="hover"
              sx={{ fontSize: "inherit" }}
            >
              Set up Observe
            </Link>
          </Typography>
        ) : (
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ display: "block" }}
          >
            Pick a project to preview one
          </Typography>
        )}
      </Box>
    );
  }

  return (
    <Box
      aria-label="Matching row workspace"
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        overflow: "hidden",
        minWidth: 0,
      }}
    >
      {/* ── Header ── */}
      <Box sx={{ px: 2, pt: 2, pb: 1, flexShrink: 0 }}>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            mb: 0.5,
            gap: 1,
          }}
        >
          <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
            <Typography
              variant="subtitle2"
              fontWeight={600}
              sx={{ fontSize: "11px" }}
            >
              Matching row
            </Typography>
            {projectId && (
              <Chip
                label={ROW_TYPE_LABELS[rowType] || rowType}
                size="small"
                sx={{
                  bgcolor: "background.neutral",
                  color: "text.secondary",
                  "& .MuiChip-label": { px: 0.75 },
                  "&:hover": { bgcolor: "background.neutral" },
                }}
              />
            )}
          </Box>
          {!stillFinding && (listFetching || previewProjectDetailsFetching) && (
            <CircularProgress size={12} aria-label="Refreshing the preview" />
          )}
        </Box>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ display: "block" }}
        >
          {projectId
            ? samplingPolicy
              ? "A row that matches your filters. The sample may not include it."
              : "Browse a row matching your current filters"
            : "Select a project to preview matching rows"}
        </Typography>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ display: "block" }}
        >
          {/* Only group picking has a Preview sample button. A percentage is
              applied when a historical task runs, or to each batch of new
              data as it arrives. */}
          {samplingPolicy
            ? "Test on this row checks how fields feed each evaluation. To see how many groups and rows are picked, use Preview sample in Data to evaluate."
            : runType === "continuous"
              ? "Test on this row checks how fields feed each evaluation. Rows are sampled as new data arrives."
              : "Test on this row checks how fields feed each evaluation. Rows are sampled when the task runs."}
        </Typography>
        {sampleCounts && (
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ display: "block", mt: 0.5 }}
          >
            Sample estimate: {sampleCounts}
          </Typography>
        )}
      </Box>

      <Divider />

      {/* ── Content ── */}
      <PreviewScrollArea>
        {!projectId ? (
          <EmptyState
            icon="solar:filter-outline"
            text="Select a project to preview matching rows"
          />
        ) : waitForProjectKind && previewProjectDetailsError ? (
          <Box
            role="status"
            sx={{
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              gap: 1,
              minHeight: 160,
              justifyContent: "center",
              textAlign: "center",
            }}
          >
            <Typography variant="body2" color="error" sx={{ fontSize: "11px" }}>
              {QUERY_FAILED_RETRY_MESSAGE}
            </Typography>
            <Button
              size="small"
              variant="outlined"
              disabled={previewProjectDetailsFetching}
              onClick={() => refetchPreviewProjectDetails()}
            >
              Retry search
            </Button>
          </Box>
        ) : showFindingTimeout ? (
          <Box
            role="status"
            sx={{
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              gap: 1,
              minHeight: 160,
              justifyContent: "center",
              textAlign: "center",
            }}
          >
            <Typography variant="body2" color="error" sx={{ fontSize: "11px" }}>
              Finding a row is taking longer than it should.
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ fontSize: "11px" }}
            >
              Nothing was changed. Try again, or adjust the filters.
            </Typography>
            <Button size="small" variant="outlined" onClick={retryFinding}>
              Try again
            </Button>
          </Box>
        ) : stillFinding ? (
          <Box
            role="status"
            sx={{ display: "flex", flexDirection: "column", gap: 1, py: 1 }}
          >
            <Typography
              variant="body2"
              color="text.secondary"
              sx={{ fontSize: "11px" }}
            >
              Finding a matching row…
            </Typography>
            <Skeleton variant="rounded" height={14} width="70%" />
            <Skeleton variant="rounded" height={14} width="90%" />
            <Skeleton variant="rounded" height={14} width="55%" />
            <Skeleton variant="rounded" height={14} width="80%" />
          </Box>
        ) : retryableListContinuationError ? (
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              justifyContent: "center",
              gap: 1,
              minHeight: 160,
              textAlign: "center",
            }}
          >
            <Typography variant="body2" sx={{ fontSize: "11px" }}>
              We couldn&apos;t finish the search.
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ fontSize: "11px" }}
            >
              Retry the search to continue from where it stopped.
            </Typography>
            <Button
              size="small"
              variant="outlined"
              disabled={listFetching}
              onClick={() => refetchList()}
            >
              Retry search
            </Button>
          </Box>
        ) : listError ? (
          <Box
            role="status"
            sx={{
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              gap: 1,
              minHeight: 160,
              justifyContent: "center",
              textAlign: "center",
            }}
          >
            <Typography variant="body2" color="error" sx={{ fontSize: "11px" }}>
              {QUERY_FAILED_RETRY_MESSAGE}
            </Typography>
            {retryableColdListError && (
              <Button
                size="small"
                variant="outlined"
                disabled={listFetching}
                onClick={() => refetchList()}
              >
                Retry search
              </Button>
            )}
          </Box>
        ) : pendingListContinuation && rows.length === 0 ? (
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              justifyContent: "center",
              gap: 1,
              minHeight: 160,
              textAlign: "center",
            }}
          >
            <Typography variant="body2" sx={{ fontSize: "11px" }}>
              No matching {previewRowNoun} found so far.
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ fontSize: "11px" }}
            >
              Only part of this project has been searched. Continue the search
              to check more {previewRowNoun}, or adjust the filters.
            </Typography>
            <Button
              size="small"
              variant="outlined"
              disabled={listFetching}
              onClick={() =>
                setListContinuation({
                  scopeKey: previewScopeKey,
                  ...pendingListContinuation,
                })
              }
            >
              Continue search
            </Button>
          </Box>
        ) : rows.length === 0 ? (
          <EmptyState
            icon="solar:magnifer-outline"
            text="No matching rows in this window yet"
            subtext={emptyPreviewHint({ hasUserFilters, runType })}
          />
        ) : (
          <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
            {/* Row navigator */}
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
                {samplingPolicy ? (
                  "Example matching row"
                ) : (
                  <>
                    Row {Math.min(currentRowIndex + 1, rows.length)} of{" "}
                    {rows.length}
                    {(matchingTotalIsLowerBound ||
                      matchingTotal > rows.length) && (
                      <>
                        {" "}
                        <Typography
                          component="span"
                          sx={{ fontSize: "11px", color: "text.disabled" }}
                        >
                          loaded ·{" "}
                          {matchingTotalIsLowerBound ? "at least " : ""}
                          {matchingTotal.toLocaleString()}{" "}
                          {matchingTotal === 1 ? "row matches" : "rows match"}
                        </Typography>
                      </>
                    )}
                  </>
                )}
              </Typography>
              <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
                <IconButton
                  aria-label="Previous row"
                  size="small"
                  disabled={listFetching || currentRowIndex === 0}
                  onClick={() => setCurrentRowIndex((i) => Math.max(0, i - 1))}
                  sx={{ width: 24 }}
                >
                  <Iconify icon="solar:alt-arrow-left-linear" width={14} />
                </IconButton>
                <IconButton
                  aria-label="Next row"
                  size="small"
                  disabled={
                    listFetching ||
                    (currentRowIndex >= rows.length - 1 &&
                      (!isCursorPreview || !pendingListContinuation))
                  }
                  onClick={handleNextRow}
                  sx={{ width: 24 }}
                >
                  <Iconify icon="solar:alt-arrow-right-linear" width={14} />
                </IconButton>
              </Box>
            </Box>

            {/* Detail table */}
            {detailLoading ? (
              <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
                <CircularProgress size={18} />
              </Box>
            ) : detailError ? (
              <Typography
                variant="body2"
                color="error"
                sx={{ fontSize: "11px", textAlign: "center", py: 3 }}
              >
                {rowType === "spans"
                  ? SPAN_REFERENCE_ERROR
                  : QUERY_FAILED_RETRY_MESSAGE}
              </Typography>
            ) : spanDetail ? (
              <RowDetailTable
                spanDetail={spanDetail}
                projectId={projectId}
                projectName={previewProjectDetails?.name}
                tableSearch={tableSearch}
                setTableSearch={setTableSearch}
                expandedCols={expandedCols}
                setExpandedCols={setExpandedCols}
                columns={columns}
              />
            ) : null}

            {/* Variable mapping — shows per-eval mapping + inline test
                results. Test button itself lives in the page footer. */}
            {spanDetail && (
              <VariableMappingView
                evalsDetails={evalsDetails || []}
                spanDetail={spanDetail}
                testResults={testResults}
              />
            )}
          </Box>
        )}
      </PreviewScrollArea>
    </Box>
  );
});

TaskLivePreview.propTypes = {
  control: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  onTestStateChange: PropTypes.func,
  waitForProjectKind: PropTypes.bool,
  noProjects: PropTypes.bool,
};

// Without layout (no measured height), a value this long is treated as
// clamped.
const LONG_VALUE_CHARS = 120;

// A plain row value clamped to two lines, read as plain text in light and
// dark, not as a link. Show whole value appears whenever the rendered text is
// cut off, measured on the element as the column resizes, so a short value in
// a narrow column can still be read in full and a long one that fits gets no
// control.
function ClampedPlainValue({
  text,
  title,
  expanded,
  onToggle,
  onClippedChange,
}) {
  const valueRef = useRef(null);
  const [clipped, setClipped] = useState(false);
  useLayoutEffect(() => {
    // Expanded, the text is never cut off; keep the last answer so the
    // control stays to fold it back.
    const node = valueRef.current;
    if (!node || expanded) return undefined;
    const value = String(text ?? "");
    const measure = () =>
      setClipped(
        node.clientHeight > 0
          ? node.scrollHeight - node.clientHeight > 1
          : value.length > LONG_VALUE_CHARS || value.includes("\n"),
      );
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, [expanded, text]);
  // The control adds height, so the table re-checks whether rows are below.
  useLayoutEffect(() => {
    onClippedChange?.();
  }, [clipped, onClippedChange]);

  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography
        ref={valueRef}
        data-testid="row-plain-value"
        title={title}
        variant="s1"
        component="div"
        color="text.primary"
        sx={{
          wordBreak: "break-word",
          overflow: "hidden",
          textOverflow: "ellipsis",
          display: "-webkit-box",
          WebkitLineClamp: expanded ? "none" : 2,
          WebkitBoxOrient: "vertical",
        }}
      >
        {text}
      </Typography>
      {(expanded || clipped) && (
        <ButtonBase
          aria-expanded={!!expanded}
          onClick={onToggle}
          sx={{ mt: 0.25, borderRadius: 0.5, color: "text.secondary" }}
        >
          <Typography variant="s3" component="span">
            {expanded ? "Show less" : "Show whole value"}
          </Typography>
        </ButtonBase>
      )}
    </Box>
  );
}

ClampedPlainValue.propTypes = {
  text: PropTypes.string,
  title: PropTypes.string,
  expanded: PropTypes.bool,
  onToggle: PropTypes.func.isRequired,
  onClippedChange: PropTypes.func,
};

// The shared JSON tree and span list colour their values with the accent,
// which reads as a link. Inside the preview the accent maps to body text, so
// nested values look the same as top-level ones in light and dark.
const PlainValues = ({ children }) => {
  // useTheme falls back to the default theme, so this also works when no
  // app theme wraps the preview.
  const outer = useTheme();
  const plain = useMemo(
    () => ({
      ...outer,
      palette: {
        ...outer.palette,
        primary: { ...outer.palette.primary, main: outer.palette.text.primary },
      },
    }),
    [outer],
  );
  return <ThemeProvider theme={plain}>{children}</ThemeProvider>;
};

PlainValues.propTypes = { children: PropTypes.node };

// A trace, span or other raw ID shows as a short ID with a copy button, so the
// row reads as data rather than a wall of hex.
const PreviewIdValue = ({ value }) => (
  <Box sx={{ display: "flex", alignItems: "center", gap: 0.5, minWidth: 0 }}>
    <Typography
      variant="s1"
      color="text.primary"
      sx={{ fontFamily: "monospace" }}
    >
      {shortId(value)}
    </Typography>
    <CustomTooltip title="Copy full ID" show placement="top" arrow size="small">
      <IconButton
        size="small"
        aria-label="Copy full ID"
        onClick={async () => {
          if (await copyToClipboard(value)) {
            enqueueSnackbar("Full ID copied", { variant: "success" });
          }
        }}
        sx={{ p: 0.25, color: "text.secondary" }}
      >
        <Iconify icon="solar:copy-linear" width={13} />
      </IconButton>
    </CustomTooltip>
  </Box>
);

PreviewIdValue.propTypes = { value: PropTypes.string.isRequired };

// Raw identifiers, the raw span name and the observation type sit behind the
// Details toggle; the readable fields lead.
const DETAIL_KEYS = new Set([
  "id",
  "span_id",
  "trace",
  "trace_id",
  "parent_span_id",
  "parent_span",
  "name",
  "observation_type",
  "project_version",
  "project_version_id",
  "session",
  "session_id",
]);
const isDetailEntry = ([key, val]) =>
  DETAIL_KEYS.has(key) || isRawIdValue(key, val);

// ───────────────────────────────────────────────────────────────
// Row detail table (single row — all columns/values)
// ───────────────────────────────────────────────────────────────
const RowDetailTable = ({
  spanDetail,
  projectId,
  projectName,
  tableSearch,
  setTableSearch,
  expandedCols,
  setExpandedCols,
  columns: _columns,
}) => {
  // Flatten span_attributes children into the top-level entries so users
  // see e.g. "llm.system" as its own row instead of a collapsed object.
  // Top-level keys win deduplication (same soft-flatten rowPathWalker uses).
  // The `spans` key is filtered out here because it gets a dedicated
  // collapsible-row renderer below — same pattern as TracingTestMode so
  // the two preview surfaces look identical for trace + session row types.
  // canonicalEntries (not Object.entries) drops the camelCase aliases the
  // axios interceptor adds for any snake_case key — without it, every
  // `gen_ai.span.kind` row would also have a duplicate `genAi.span.kind`
  // sibling rendered next to it.
  const entries = useMemo(() => {
    const raw = withProjectName(
      canonicalEntries(spanDetail).filter(
        ([key]) => key !== "spans" && key !== "_previewUsage",
      ),
      projectId,
      typeof projectName === "string" ? projectName : "",
    );
    const spanAttrs = spanDetail?.span_attributes;
    if (
      !spanAttrs ||
      typeof spanAttrs !== "object" ||
      Array.isArray(spanAttrs)
    ) {
      return sortEntries(
        applyPreviewUsageEntries(raw, spanDetail?._previewUsage),
      );
    }
    const topKeys = new Set(raw.map(([k]) => k));
    const flattened = raw.filter(([k]) => k !== "span_attributes");
    for (const [k, v] of canonicalEntries(spanAttrs)) {
      if (!topKeys.has(k)) {
        flattened.push([k, v]);
      }
    }
    return sortEntries(
      applyPreviewUsageEntries(flattened, spanDetail?._previewUsage),
    );
  }, [spanDetail, projectId, projectName]);

  // Lets a value read a sibling field (Total tokens reads the input count).
  const entryMap = useMemo(() => new Map(entries), [entries]);

  // Re-measured on every render, on scroll and as the rows change height.
  const rowsScroll = useMoreBelow();
  const measureMoreBelow = rowsScroll.measure;

  const detailsId = useId();
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [detailsSearchOverride, setDetailsSearchOverride] = useState(null);
  const visibleEntries = entries.filter(([key, val]) => {
    if (!tableSearch.trim()) return true;
    const q = tableSearch.toLowerCase();
    return (
      key.toLowerCase().includes(q) ||
      previewFieldLabel(key).toLowerCase().includes(q) ||
      deepMatch(val, q) ||
      // A timestamp is found by the date shown, too.
      (typeof val === "string" &&
        rowValueText(key, val, {
          projectId,
          projectName,
          row: entryMap,
        })
          .text.toLowerCase()
          .includes(q))
    );
  });
  const primaryEntries = visibleEntries.filter(
    (entry) => !isDetailEntry(entry),
  );
  const detailEntries = visibleEntries.filter(isDetailEntry);
  // A search that finds a hidden field opens Details.
  const searchingDetails =
    Boolean(tableSearch.trim()) && detailEntries.length > 0;
  const showDetails = searchingDetails
    ? detailsSearchOverride?.query === tableSearch
      ? detailsSearchOverride.open
      : true
    : detailsOpen;
  const toggleDetails = () => {
    if (searchingDetails) {
      setDetailsSearchOverride({ query: tableSearch, open: !showDetails });
    } else {
      setDetailsOpen(!showDetails);
    }
  };

  const renderEntry = ([key, val]) => {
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

    // Audio detection
    const isRecordingObject = isObj && isRecordingObjectKey(key);
    const recordingTracks = isRecordingObject
      ? collectRecordingTracks(val)
      : [];
    const isPlayableString =
      typeof val === "string" && (isAudioKey(key) || isAudioUrlString(val));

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
        }}
      >
        {/* A readable name; the raw key stays in the tooltip for
                    mapping and filters. */}
        <CustomTooltip
          title={key}
          show
          placement="top-start"
          arrow
          size="small"
        >
          <Typography
            variant="caption"
            fontWeight={500}
            noWrap
            sx={{ width: 130, flexShrink: 0, pt: 0.25 }}
          >
            {previewFieldLabel(key)}
          </Typography>
        </CustomTooltip>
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
            <PlainValues>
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
            </PlainValues>
          ) : isRawIdValue(key, val) ? (
            <PreviewIdValue value={val} />
          ) : (
            // Primitives only: objects go to JsonValueTree. A stray
            // object is stringified instead of showing
            // "[object Object]".
            <ClampedPlainValue
              {...rowValueText(key, val, {
                projectId,
                projectName,
                row: entryMap,
              })}
              expanded={!!expandedCols[key]}
              onToggle={() =>
                setExpandedCols((prev) => ({
                  ...prev,
                  [key]: !prev[key],
                }))
              }
              onClippedChange={measureMoreBelow}
            />
          )}
        </Box>
      </Box>
    );
  };

  return (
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
          onChange={(e) => {
            setDetailsSearchOverride(null);
            setTableSearch(e.target.value);
          }}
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
          backgroundColor: "background.default",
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

      {/* Rows */}
      <Box
        ref={rowsScroll.ref}
        onScroll={measureMoreBelow}
        data-testid="row-table-scroll"
        sx={{ maxHeight: 360, minHeight: 0, overflowY: "auto" }}
      >
        <Box>
          {primaryEntries.map(renderEntry)}
          {detailEntries.length > 0 && (
            <ButtonBase
              onClick={toggleDetails}
              aria-expanded={showDetails}
              aria-controls={detailsId}
              sx={{
                width: "100%",
                justifyContent: "flex-start",
                gap: 0.5,
                px: 1.5,
                py: 0.6,
                borderBottom: "1px solid",
                borderColor: "divider",
                "&:hover": { backgroundColor: "action.hover" },
              }}
            >
              <Iconify
                icon={
                  showDetails
                    ? "solar:alt-arrow-down-linear"
                    : "solar:alt-arrow-right-linear"
                }
                width={13}
              />
              <Typography variant="caption" fontWeight={600}>
                Details
              </Typography>
              <Typography variant="caption" color="text.secondary">
                IDs, span name and type
              </Typography>
            </ButtonBase>
          )}
          {detailEntries.length > 0 && (
            <Box id={detailsId} hidden={!showDetails}>
              {showDetails && detailEntries.map(renderEntry)}
            </Box>
          )}

          {/* Spans section — each span as a collapsible row. Shared
            renderer with TracingTestMode so the picker drawer and the
            preview pane look identical for trace + session row types. */}
          <PlainValues>
            <SpanRowList
              spans={spanDetail.spans}
              expandedCols={expandedCols}
              setExpandedCols={setExpandedCols}
              tableSearch={tableSearch}
            />
          </PlainValues>
        </Box>
      </Box>
      <ScrollMoreCue
        show={rowsScroll.moreBelow}
        label="More fields below"
        testId="row-table-scroll-cue"
      />
    </Box>
  );
};

RowDetailTable.propTypes = {
  spanDetail: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  projectName: PropTypes.string,
  tableSearch: PropTypes.string.isRequired,
  setTableSearch: PropTypes.func.isRequired,
  expandedCols: PropTypes.object.isRequired,
  setExpandedCols: PropTypes.func.isRequired,
  columns: PropTypes.array,
};

// ───────────────────────────────────────────────────────────────
// Variable mapping view — per configured eval (read-only) + test runner
// ───────────────────────────────────────────────────────────────
const VariableMappingView = ({
  evalsDetails,
  spanDetail,
  testResults = {},
}) => {
  const hasEvals = evalsDetails.length > 0;

  if (!hasEvals) return null;

  return (
    <Box>
      <Box sx={{ mb: 0.75 }}>
        <Typography
          variant="caption"
          fontWeight={600}
          sx={{ display: "block", fontSize: "11px" }}
        >
          Variable Mapping
        </Typography>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ display: "block", fontSize: "11px" }}
        >
          Configured mapping for each eval against the current row&apos;s fields
        </Typography>
      </Box>
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
        {evalsDetails.map((evalItem, idx) => {
          const name =
            evalItem?.name ||
            evalItem?.evalTemplate?.name ||
            evalItem?.evalTemplateName ||
            `Evaluation ${idx + 1}`;
          const mapping = evalItem?.mapping || {};
          const variables = Object.keys(mapping);

          // Eval-type-aware metadata — mirrors ConfiguredEvalCard logic
          const evalType = (
            evalItem?.evalType ||
            evalItem?.evalTemplate?.evalType ||
            "llm"
          ).toLowerCase();
          const isCode = evalType === "code";
          const model = evalItem?.model;
          const codeLang =
            evalItem?.config?.language ||
            evalItem?.evalTemplate?.config?.language ||
            (isCode ? "Python" : null);

          return (
            <Box
              key={evalItem?.id || idx}
              sx={{
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "6px",
                p: 1,
              }}
            >
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 0.75,
                  mb: variables.length > 0 ? 0.75 : 0,
                }}
              >
                <Iconify
                  icon="solar:test-tube-linear"
                  width={11}
                  sx={{ color: "primary.main" }}
                />
                <Typography
                  variant="caption"
                  fontWeight={600}
                  sx={{ fontSize: "11px" }}
                >
                  {name}
                </Typography>
                {isCode && codeLang && (
                  <Chip
                    label={
                      codeLang.charAt(0).toUpperCase() +
                      codeLang.slice(1).toLowerCase()
                    }
                    size="small"
                    sx={{
                      bgcolor: "background.neutral",
                      color: "text.secondary",
                      "& .MuiChip-label": { px: 0.5 },
                      "&:hover": { bgcolor: "background.neutral" },
                    }}
                  />
                )}
                {!isCode && model && (
                  <Chip
                    label={model}
                    size="small"
                    sx={{
                      bgcolor: "background.neutral",
                      color: "text.secondary",
                      "& .MuiChip-label": { px: 0.5 },
                      "&:hover": { bgcolor: "background.neutral" },
                    }}
                  />
                )}
              </Box>
              {variables.length === 0 ? (
                <Typography
                  variant="caption"
                  color="text.disabled"
                  sx={{ fontSize: "11px" }}
                >
                  No variables mapped
                </Typography>
              ) : (
                <Box
                  sx={{ display: "flex", flexDirection: "column", gap: 0.4 }}
                >
                  {variables.map((variable) => {
                    const field = mapping[variable];
                    const label = mappingPathLabel(field);
                    const isPath = isMappingPath(field);
                    // Tri-state: `missing` warns, `unknown` (session traces
                    // whose spans weren't fetched) stays silent — the BE is
                    // the authoritative resolver at test time.
                    const hit =
                      spanDetail && isPath
                        ? resolvePath(spanDetail, field)
                        : { status: "unknown" };
                    const showNotInRow = hit.status === "missing" && isPath;
                    const showWarn = showNotInRow || (!isPath && !!label);
                    return (
                      <Box
                        key={variable}
                        sx={{
                          display: "flex",
                          alignItems: "center",
                          gap: 0.5,
                          pl: 2,
                        }}
                      >
                        <Iconify
                          icon="solar:code-linear"
                          width={11}
                          sx={{ color: "text.disabled" }}
                        />
                        <Typography
                          variant="caption"
                          fontWeight={600}
                          sx={{ fontSize: "11px" }}
                        >
                          {variable}
                        </Typography>
                        <Iconify
                          icon="solar:arrow-right-linear"
                          width={11}
                          sx={{ color: "text.disabled" }}
                        />
                        <CustomTooltip
                          title={label}
                          show={!!label}
                          type="default"
                          placement="top"
                          arrow
                          size="small"
                        >
                          <Typography
                            variant="caption"
                            sx={{
                              fontSize: "11px",
                              fontFamily: "monospace",
                              color: showWarn ? "warning.main" : "primary.main",
                              overflow: "hidden",
                              textOverflow: "ellipsis",
                              whiteSpace: "nowrap",
                            }}
                          >
                            {label || "—"}
                          </Typography>
                        </CustomTooltip>
                        {showNotInRow && (
                          <Typography
                            variant="caption"
                            color="warning.main"
                            sx={{ fontSize: "11px", ml: 0.25 }}
                          >
                            (not in row)
                          </Typography>
                        )}
                      </Box>
                    );
                  })}
                </Box>
              )}

              {/* Test result for this eval */}
              {testResults?.[idx] && (
                <Box
                  sx={{
                    mt: 1,
                    pt: 1,
                    borderTop: "1px dashed",
                    borderColor: "divider",
                  }}
                >
                  {testResults[idx].status === "running" && (
                    <Box
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        gap: 0.75,
                      }}
                    >
                      <CircularProgress size={12} thickness={5} />
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        sx={{ fontSize: "11px" }}
                      >
                        Running eval…
                      </Typography>
                    </Box>
                  )}
                  {/* The test request can name no version, so the server runs
                      the default one. */}
                  {evalItem?.pinned_version && (
                    <Typography
                      component="p"
                      variant="caption"
                      color="text.secondary"
                      sx={{ fontSize: "11px", mb: 0.5 }}
                    >
                      {`Tests here run the evaluator's default version. The task runs ${
                        evalItem.pinned_version_number
                          ? `V${evalItem.pinned_version_number}`
                          : "the version chosen for it"
                      }.`}
                    </Typography>
                  )}
                  {testResults[idx].status === "success" && (
                    <EvalResultDisplay result={testResults[idx].result} />
                  )}
                  {testResults[idx].status === "error" && (
                    <Box
                      sx={{
                        display: "flex",
                        alignItems: "flex-start",
                        gap: 0.5,
                        p: 0.75,
                        borderRadius: "4px",
                        bgcolor: "status.danger.bg",
                        border: "1px solid",
                        borderColor: "status.danger.border",
                      }}
                    >
                      <Iconify
                        icon="solar:danger-triangle-linear"
                        width={11}
                        sx={{ color: "error.main", mt: 0.15 }}
                      />
                      <Typography
                        variant="caption"
                        color="error.main"
                        sx={{ fontSize: "11px" }}
                      >
                        {testResults[idx].error}
                      </Typography>
                    </Box>
                  )}
                </Box>
              )}
            </Box>
          );
        })}
      </Box>
    </Box>
  );
};

VariableMappingView.propTypes = {
  evalsDetails: PropTypes.array.isRequired,
  spanDetail: PropTypes.object,
  testResults: PropTypes.object,
};

// ───────────────────────────────────────────────────────────────
const EmptyState = ({ icon, text, subtext }) => (
  <Box
    sx={{
      display: "flex",
      flexDirection: "column",
      alignItems: "center",
      justifyContent: "center",
      gap: 1,
      py: 6,
    }}
  >
    <Iconify icon={icon} width={29} sx={{ color: "text.disabled" }} />
    <Typography variant="body2" color="text.disabled" sx={{ fontSize: "11px" }}>
      {text}
    </Typography>
    {subtext && (
      <Typography
        variant="caption"
        color="text.disabled"
        sx={{ fontSize: "11px" }}
      >
        {subtext}
      </Typography>
    )}
  </Box>
);

EmptyState.propTypes = {
  icon: PropTypes.string.isRequired,
  text: PropTypes.string.isRequired,
  subtext: PropTypes.string,
};

export default TaskLivePreview;
