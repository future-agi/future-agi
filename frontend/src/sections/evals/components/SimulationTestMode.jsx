/* eslint-disable react/prop-types */
import {
  Autocomplete,
  Box,
  Button,
  CircularProgress,
  IconButton,
  InputAdornment,
  MenuItem,
  Select,
  Skeleton,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import Iconify from "src/components/iconify";
import { useMapToVariable } from "./useMapToVariable";
import axios, { endpoints } from "src/utils/axios";
import { canonicalEntries, canonicalKeys } from "src/utils/utils";
import CustomAudioPlayer from "src/components/custom-audio/CustomAudioPlayer";
import { AudioPlaybackProvider } from "src/components/custom-audio/context-provider/AudioPlaybackContext";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import DraggableColResizer from "src/components/draggable-col-resizer";
import { JsonValueTree } from "./DatasetTestMode";
import { buildCompositeRuntimeConfig } from "../Helpers/compositeRuntimeConfig";
import { unsavedDefinitionConfig } from "../utils/unsavedDefinition";
import EvalResultDisplay from "./EvalResultDisplay";
import useErrorLocalizerPoll from "../hooks/useErrorLocalizerPoll";
import {
  useExecuteCompositeEval,
  useExecuteCompositeEvalAdhoc,
} from "../hooks/useCompositeEval";
import RequiredMark from "src/components/RequiredMark";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  NEVER_PICKABLE_TOPLEVEL,
  VOICE_ONLY_METRICS,
  isHiddenPickerPath,
  isTextCallDetail,
  transcriptTurns,
  translateDeepScenarioColumn,
} from "../utils/simulationTestModeUtils";
import {
  SIMULATION_PREVIEW_HTTP_TIMEOUT_MS,
  SIMULATION_PREVIEW_PAGE_SIZE,
  mergeSimulationPreviewPage,
  simulationPreviewRequestError,
} from "../utils/simulation_preview_pagination";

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

const TRANSCRIPT_KEY = "call.transcript";

function valueMessages(name, value, messagesByPath) {
  const stored = messagesByPath?.get(name);
  if (stored?.length) return stored;
  return name === TRANSCRIPT_KEY ? transcriptTurns(value) : null;
}

function TranscriptMessages({ messages }) {
  return messages.map((message, index) => (
    <Box
      key={index}
      component="span"
      sx={{
        display: "block",
        whiteSpace: "pre-wrap",
        wordBreak: "break-word",
        "& + &": {
          mt: 1,
          pt: 1,
          borderTop:
            "1px solid color-mix(in srgb, currentColor 12%, transparent)",
        },
      }}
    >
      {message.speaker && (
        <Box
          component="span"
          sx={{
            display: "block",
            fontWeight: "fontWeightSemiBold",
            textTransform: "capitalize",
          }}
        >
          {message.speaker}
        </Box>
      )}
      {message.text}
    </Box>
  ));
}

TranscriptMessages.propTypes = {
  messages: PropTypes.arrayOf(
    PropTypes.shape({ speaker: PropTypes.string, text: PropTypes.string }),
  ).isRequired,
};

function TooltipValue({ messages, value }) {
  return (
    <Box
      component="span"
      sx={{
        display: "block",
        maxWidth: 520,
        maxHeight: "40vh",
        overflowY: "auto",
        overscrollBehavior: "contain",
        fontSize: 11,
        whiteSpace: "pre-wrap",
      }}
    >
      {messages ? (
        <TranscriptMessages messages={messages} />
      ) : (
        <Box
          component="span"
          sx={{ fontFamily: "monospace", wordBreak: "break-all" }}
        >
          {formatTooltipValue(value)}
        </Box>
      )}
    </Box>
  );
}

TooltipValue.propTypes = {
  messages: PropTypes.array,
  value: PropTypes.any,
};

// Priority for the Columns/Value display table. Dot-hierarchy keys
// (call.transcript, agent.name, etc.) are matched by prefix so the
// ordering survives the flatten-to-leaves step below.
const PRIORITY_PREFIXES = [
  "call.transcript",
  "call.summary",
  "call.user_chat_transcript",
  "call.assistant_chat_transcript",
  "call.voice_recording",
  "call.stereo_recording",
  "call.assistant_recording",
  "call.customer_recording",
  "call.recording_url",
  "call.stereo_recording_url",
  "call.agent_prompt",
  "call.", // remaining call-level leaves
  "scenario.columns.",
  "scenario.info.",
  "scenario.",
  "simulation.",
  "agent.",
  "persona.",
  "prompt.",
  "tool_outputs",
];

const matchesFieldSelection = (option, selection) =>
  !!selection &&
  option.field === selection.field &&
  (selection.saveKey === undefined || option.saveKey === selection.saveKey);

// Walk a nested object to its leaves, emitting [dotPath, value] pairs.
// Used for both the display table and fieldNames so the mapping
// dropdown and the Columns/Value table share the same leaf set.
function flattenLeaves(obj, prefix) {
  const result = [];
  for (const [k, v] of canonicalEntries(obj || {})) {
    const path = prefix ? `${prefix}.${k}` : k;
    if (
      v &&
      typeof v === "object" &&
      !Array.isArray(v) &&
      canonicalKeys(v).length > 0 &&
      canonicalKeys(v).length < 50
    ) {
      result.push(...flattenLeaves(v, path));
    } else {
      result.push([path, v]);
    }
  }
  return result;
}
// Dot-hierarchy runtime vocabulary. These paths mirror the backend dot
// aliases in xl.py — voice sims expose `call.voice_recording` etc.,
// text sims expose `call.user_chat_transcript` etc. Keys here must stay
// in sync with TRANSCRIPT_DOT_ALIASES on the backend.
const VOICE_RESOLVER_KEYS = [
  "call.voice_recording",
  "call.stereo_recording",
  "call.assistant_recording",
  "call.customer_recording",
];
const TEXT_RESOLVER_KEYS = [
  "call.user_chat_transcript",
  "call.assistant_chat_transcript",
];
const COMMON_RESOLVER_KEYS = ["call.transcript", "call.agent_prompt"];

// Parse the backend's concatenated `transcript` string (format:
// "user: msg\nassistant: msg") back into user/assistant-only transcripts
// so we can preview the chat-specific vocabulary on the frontend. The
// backend rebuilds these from ChatMessageModel at eval run time — this
// is only for the test panel preview.
function splitChatTranscript(transcript) {
  if (!transcript || typeof transcript !== "string")
    return { userLines: [], assistantLines: [] };
  const lines = transcript.split("\n");
  const userLines = [];
  const assistantLines = [];
  for (const line of lines) {
    const match = /^(user|assistant)\s*:\s*(.*)$/i.exec(line);
    if (!match) continue;
    if (match[1].toLowerCase() === "user") userLines.push(match[2]);
    else assistantLines.push(match[2]);
  }
  return { userLines, assistantLines };
}

function sortEntries(entries) {
  const getOrder = (key) => {
    for (let i = 0; i < PRIORITY_PREFIXES.length; i++) {
      const p = PRIORITY_PREFIXES[i];
      if (key === p || key.startsWith(p)) return i;
    }
    return PRIORITY_PREFIXES.length;
  };
  return [...entries].sort(([a], [b]) => getOrder(a) - getOrder(b));
}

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

const SimulationTestMode = React.forwardRef(
  (
    {
      templateId,
      model = "turing_large",
      variables = [],
      codeParams = {},
      runConfig,
      onTestResult,
      onColumnsLoaded,
      onClearResult,
      onReadyChange,
      errorLocalizerEnabled = false,
      initialMapping = null,
      initialRunTestId = "",
      sourceColumns,
      isComposite = false,
      compositeAdhocConfig = null,
      initialExecutionId = null,
      useWorkingCopy = false,
      unsavedDefinition = null,
    },
    ref,
  ) => {
    // Run tests (simulations) — paginated via infinite scroll in the
    // Autocomplete listbox. The dropdown fetches page 1 on mount and
    // appends subsequent pages when the user scrolls near the bottom.
    const [runTests, setRunTests] = useState([]);
    const [loadingRunTests, setLoadingRunTests] = useState(false);
    const [loadingMoreRunTests, setLoadingMoreRunTests] = useState(false);
    const [runTestsPage, setRunTestsPage] = useState(1);
    const [runTestsHasMore, setRunTestsHasMore] = useState(true);
    const [runTestsError, setRunTestsError] = useState(null);
    const runTestsRequestRef = useRef({ version: 0, controller: null });
    const [selectedRunTestId, setSelectedRunTestId] = useState(
      initialRunTestId || "",
    );

    // Run test context (agent def, scenarios, persona, evals)
    const [runTestContext, setRunTestContext] = useState(null);

    // Test executions (runs within a simulation)
    const [executions, setExecutions] = useState([]);
    const [executionsFetched, setExecutionsFetched] = useState(false);
    const [executionsTotal, setExecutionsTotal] = useState(0);
    const [executionsCursor, setExecutionsCursor] = useState(null);
    const [executionsSnapshotAt, setExecutionsSnapshotAt] = useState(null);
    const [loadingExecutions, setLoadingExecutions] = useState(false);
    const [loadingMoreExecutions, setLoadingMoreExecutions] = useState(false);
    const [executionsError, setExecutionsError] = useState(null);
    const [executionReloadToken, setExecutionReloadToken] = useState(0);
    const executionRequestVersionRef = useRef(0);
    const executionSourceRef = useRef(null);
    const [selectedExecutionId, setSelectedExecutionId] = useState(
      initialExecutionId || "",
    );
    const selectedExecutionIdRef = useRef(initialExecutionId || "");
    useEffect(() => {
      selectedExecutionIdRef.current = selectedExecutionId;
    }, [selectedExecutionId]);

    // Call executions (individual calls)
    const [calls, setCalls] = useState([]);
    const [totalCalls, setTotalCalls] = useState(0);
    const [callsCursor, setCallsCursor] = useState(null);
    const [callsSnapshotAt, setCallsSnapshotAt] = useState(null);
    const [callsError, setCallsError] = useState(null);
    const [loadingMoreCalls, setLoadingMoreCalls] = useState(false);
    const [callsReloadToken, setCallsReloadToken] = useState(0);
    const callsRequestVersionRef = useRef(0);
    const callsSourceRef = useRef(null);
    // Derive "is the current selection stale w.r.t. the last fetch" at
    // render time. React effects run *after* paint, so tracking a
    // `hasFetchedCalls` boolean still left a render-frame gap where the
    // empty state flashed and the spinner appeared late. Comparing the
    // run-test id against the last-fetched key makes this visible in
    // the same render that the prop changed.
    const [lastFetchedCallsKey, setLastFetchedCallsKey] = useState(null);
    const [currentCallIndex, setCurrentCallIndex] = useState(0);
    const [loadingCalls, setLoadingCalls] = useState(false);
    // Synchronous: true between the prop change and the fetch
    // completing. Hides the empty-state and keeps the spinner on screen
    // across the render-frame gap.
    const selectedCallsSourceKey =
      selectedRunTestId && selectedExecutionId
        ? `${selectedRunTestId}:${selectedExecutionId}`
        : null;
    const isPendingCallsFetch =
      !!selectedCallsSourceKey &&
      lastFetchedCallsKey !== selectedCallsSourceKey;

    // Call detail
    const [preview, setPreview] = useState(null);
    const callDetail = preview?.detail;
    const [loadingDetail, setLoadingDetail] = useState(false);
    const [callDetailError, setCallDetailError] = useState(null);
    const [callDetailReloadToken, setCallDetailReloadToken] = useState(0);

    // Per-call cache so toggling calls doesn't refetch or re-walk the same
    // payload. Keep scenario identities with their own call, including on cache hits.
    const detailCacheRef = useRef(new Map());

    // Columns/Value table — user-resizable key column. Drag the divider
    // between key and value to widen long dotted paths.
    const [keyColWidth, setKeyColWidth] = useState(200);
    const keyColWidthRef = useRef(200);
    useEffect(() => {
      keyColWidthRef.current = keyColWidth;
    }, [keyColWidth]);

    // Template ID ref
    const templateIdRef = useRef(templateId);
    useEffect(() => {
      templateIdRef.current = templateId;
    }, [templateId]);

    // Display
    const [tableSearch, setTableSearch] = useState("");
    const [expandedCols, setExpandedCols] = useState({});

    // A displayed path can refer to different fields on different calls.
    // Keep each selection's saved identity separate from its display path.
    const [selections, setSelections] = useState(() =>
      initialMapping && typeof initialMapping === "object"
        ? Object.fromEntries(
            Object.entries(initialMapping).map(([variable, field]) => [
              variable,
              { field },
            ]),
          )
        : {},
    );
    const mapping = useMemo(
      () =>
        Object.fromEntries(
          Object.entries(selections).map(([variable, { field }]) => [
            variable,
            field,
          ]),
        ),
      [selections],
    );
    const resolveSelection = useCallback(
      (field) => {
        const columnId = preview?.scenarioIdsByPath.get(field);
        return {
          field,
          columnId,
          saveKey:
            columnId ??
            (preview && translateDeepScenarioColumn(field)) ??
            field,
        };
      },
      [preview],
    );
    const assignField = useCallback(
      (variable, field) => {
        const selection = resolveSelection(field);
        setSelections((prev) => ({ ...prev, [variable]: selection }));
      },
      [resolveSelection],
    );

    // Shared click-to-map behaviour for the Columns/Value table rows.
    const { renderRowMapAction, mapMenu, rowHoverSx } = useMapToVariable({
      variables,
      mapping,
      onAssign: assignField,
      isAssigned: (variable, field) =>
        matchesFieldSelection(resolveSelection(field), selections[variable]),
    });
    // Eval result
    const [, setIsRunning] = useState(false);
    const [result, setResult] = useState(null);
    const [error, setError] = useState(null);
    // Async error localization poll — see DatasetTestMode for rationale.
    const { state: errorLocalizerState, start: startErrorLocalizerPoll } =
      useErrorLocalizerPoll();
    const executeComposite = useExecuteCompositeEval();
    const executeCompositeAdhoc = useExecuteCompositeEvalAdhoc();

    // 1. Fetch run tests (simulations) — infinite-scroll pagination.
    // Page 1 loads on mount; subsequent pages fetch via onScroll on the
    // Autocomplete listbox shares the deployment-tuned simulation page size.
    const RUN_TESTS_PAGE_SIZE = SIMULATION_PREVIEW_PAGE_SIZE;
    const fetchRunTestsPage = useCallback(async (pageNum) => {
      const isFirst = pageNum === 1;
      const previousRequest = runTestsRequestRef.current;
      previousRequest.controller?.abort();
      const controller = new AbortController();
      const version = previousRequest.version + 1;
      runTestsRequestRef.current = { version, controller };
      setRunTestsError(null);
      if (isFirst) {
        setLoadingMoreRunTests(false);
        setLoadingRunTests(true);
      } else {
        setLoadingMoreRunTests(true);
      }
      try {
        const { data } = await axios.get(endpoints.runTests.list, {
          // Backend's ExtendedPageNumberPagination uses `limit`, not
          // `page_size`, as the page-size query param. Sending
          // `page_size` silently falls back to the 10-item default and
          // the dropdown maxed out at 10 rows regardless of scroll.
          params: {
            page: pageNum,
            limit: RUN_TESTS_PAGE_SIZE,
            summary: true,
          },
          signal: controller.signal,
          timeout: SIMULATION_PREVIEW_HTTP_TIMEOUT_MS,
        });
        if (runTestsRequestRef.current.version !== version) return;
        if (
          !Array.isArray(data?.results) ||
          !Number.isSafeInteger(data?.count) ||
          data.count < 0 ||
          data.results.length > RUN_TESTS_PAGE_SIZE
        ) {
          throw new Error("Invalid simulations page response");
        }
        const items = data.results;
        const total = data.count;
        setRunTests((prev) => (isFirst ? items : [...prev, ...items]));
        setRunTestsPage(pageNum);
        setRunTestsHasMore(pageNum * RUN_TESTS_PAGE_SIZE < total);
      } catch (requestError) {
        if (runTestsRequestRef.current.version !== version) return;
        setRunTestsError({
          page: pageNum,
          message:
            requestError?.name === "CanceledError" ||
            requestError?.code === "ECONNABORTED"
              ? "Simulation loading timed out."
              : "Simulations are temporarily unavailable.",
        });
      } finally {
        if (runTestsRequestRef.current.version === version) {
          runTestsRequestRef.current = { version, controller: null };
          if (isFirst) setLoadingRunTests(false);
          else setLoadingMoreRunTests(false);
        }
      }
    }, []);

    useEffect(() => {
      fetchRunTestsPage(1);
      return () => {
        const current = runTestsRequestRef.current;
        current.controller?.abort();
        runTestsRequestRef.current = {
          version: current.version + 1,
          controller: null,
        };
      };
    }, [fetchRunTestsPage]);

    const handleRunTestsListboxScroll = useCallback(
      (event) => {
        const node = event.currentTarget;
        const nearBottom =
          node.scrollTop + node.clientHeight >= node.scrollHeight - 24;
        if (nearBottom && runTestsHasMore && !loadingMoreRunTests) {
          fetchRunTestsPage(runTestsPage + 1);
        }
      },
      [runTestsHasMore, loadingMoreRunTests, runTestsPage, fetchRunTestsPage],
    );

    // 2. Fetch run-test context and the first immutable execution page.
    // Retrying the same source keeps old rows rendered until replacement
    // succeeds; changing sources intentionally clears them.
    useEffect(() => {
      // A stale load-more request deliberately cannot clear state in its
      // version-mismatched finally block. The replacement source owns the flag.
      setLoadingMoreExecutions(false);
      if (!selectedRunTestId) {
        setExecutions([]);
        setExecutionsTotal(0);
        setExecutionsCursor(null);
        setExecutionsSnapshotAt(null);
        setExecutionsError(null);
        setSelectedExecutionId("");
        setRunTestContext(null);
        setExecutionsFetched(false);
        executionSourceRef.current = null;
        return undefined;
      }
      const isNewSource = executionSourceRef.current !== selectedRunTestId;
      executionSourceRef.current = selectedRunTestId;
      if (isNewSource) {
        setExecutions([]);
        setExecutionsTotal(0);
        setExecutionsCursor(null);
        setExecutionsSnapshotAt(null);
        setSelectedExecutionId(initialExecutionId || "");
        setRunTestContext(null);
      }
      setExecutionsFetched(false);
      setLoadingExecutions(true);
      setExecutionsError(null);
      const requestVersion = ++executionRequestVersionRef.current;

      const fetchAll = async () => {
        try {
          const [detailRes, execRes] = await Promise.all([
            axios.get(endpoints.runTests.detail(selectedRunTestId), {
              timeout: SIMULATION_PREVIEW_HTTP_TIMEOUT_MS,
            }),
            axios.get(endpoints.runTests.previewExecutions(selectedRunTestId), {
              params: { page_size: SIMULATION_PREVIEW_PAGE_SIZE },
              timeout: SIMULATION_PREVIEW_HTTP_TIMEOUT_MS,
            }),
          ]);
          if (requestVersion !== executionRequestVersionRef.current) return;
          const page = mergeSimulationPreviewPage(execRes.data);
          detailCacheRef.current.clear();
          setPreview(null);
          setCallDetailError(null);
          setRunTestContext(detailRes.data || null);
          setExecutions(page.items);
          setExecutionsTotal(page.snapshotTotal);
          setExecutionsCursor(page.nextCursor);
          setExecutionsSnapshotAt(page.snapshotAt);
          setExecutionsFetched(true);
          if (page.items.length > 0 || initialExecutionId) {
            const currentSelection = selectedExecutionIdRef.current;
            const preferred =
              initialExecutionId ||
              (currentSelection &&
              page.items.some((item) => item.id === currentSelection)
                ? currentSelection
                : page.items[0]?.id || "");
            setSelectedExecutionId(preferred);
          } else {
            setSelectedExecutionId("");
          }
          // A successful execution-list restart must also revalidate the
          // selected execution's call snapshot. This matters for pinned edit
          // selections that may not appear in the first execution page.
          if (!isNewSource) {
            setCallsReloadToken((value) => value + 1);
          }
        } catch (requestError) {
          if (requestVersion !== executionRequestVersionRef.current) return;
          setExecutionsError({
            ...simulationPreviewRequestError(requestError),
            duringMore: false,
          });
          setExecutionsFetched(true);
        } finally {
          if (requestVersion === executionRequestVersionRef.current) {
            setLoadingExecutions(false);
          }
        }
      };
      fetchAll();
      return () => {
        if (requestVersion === executionRequestVersionRef.current) {
          executionRequestVersionRef.current += 1;
        }
      };
    }, [selectedRunTestId, initialExecutionId, executionReloadToken]);

    const loadMoreExecutions = useCallback(async () => {
      if (!selectedRunTestId || !executionsCursor || loadingMoreExecutions)
        return;
      const requestVersion = executionRequestVersionRef.current;
      setLoadingMoreExecutions(true);
      setExecutionsError(null);
      try {
        const { data } = await axios.get(
          endpoints.runTests.previewExecutions(selectedRunTestId),
          {
            params: {
              page_size: SIMULATION_PREVIEW_PAGE_SIZE,
              cursor: executionsCursor,
            },
            timeout: SIMULATION_PREVIEW_HTTP_TIMEOUT_MS,
          },
        );
        if (requestVersion !== executionRequestVersionRef.current) return;
        const page = mergeSimulationPreviewPage(data, {
          previousItems: executions,
          expectedSnapshotTotal: executionsTotal,
          expectedSnapshotAt: executionsSnapshotAt,
        });
        setExecutions(page.items);
        setExecutionsCursor(page.nextCursor);
      } catch (requestError) {
        if (requestVersion !== executionRequestVersionRef.current) return;
        setExecutionsError({
          ...simulationPreviewRequestError(requestError),
          duringMore: true,
        });
      } finally {
        if (requestVersion === executionRequestVersionRef.current) {
          setLoadingMoreExecutions(false);
        }
      }
    }, [
      selectedRunTestId,
      executionsCursor,
      loadingMoreExecutions,
      executions,
      executionsTotal,
      executionsSnapshotAt,
    ]);

    // 3. Fetch the first immutable call page for the selected execution.
    useEffect(() => {
      setLoadingMoreCalls(false);
      if (!selectedExecutionId || !selectedRunTestId) {
        setCalls([]);
        setTotalCalls(0);
        setCallsCursor(null);
        setCallsSnapshotAt(null);
        setCallsError(null);
        setCurrentCallIndex(0);
        setPreview(null);
        setLastFetchedCallsKey(null);
        callsSourceRef.current = null;
        return undefined;
      }
      const callsSourceKey = `${selectedRunTestId}:${selectedExecutionId}`;
      const isNewSource = callsSourceRef.current !== callsSourceKey;
      callsSourceRef.current = callsSourceKey;
      if (isNewSource) {
        setCalls([]);
        setTotalCalls(0);
        setCallsCursor(null);
        setCallsSnapshotAt(null);
        setCurrentCallIndex(0);
        setPreview(null);
      }
      setLoadingCalls(true);
      setCallsError(null);
      const requestVersion = ++callsRequestVersionRef.current;

      const fetchCalls = async () => {
        try {
          const { data } = await axios.get(
            endpoints.testExecutions.previewCalls(selectedExecutionId),
            {
              params: {
                page_size: SIMULATION_PREVIEW_PAGE_SIZE,
                run_test_id: selectedRunTestId,
              },
              timeout: SIMULATION_PREVIEW_HTTP_TIMEOUT_MS,
            },
          );
          if (requestVersion !== callsRequestVersionRef.current) return;
          const page = mergeSimulationPreviewPage(data);
          detailCacheRef.current.clear();
          setPreview(null);
          setCallDetailError(null);
          setCalls(page.items);
          setTotalCalls(page.snapshotTotal);
          setCallsCursor(page.nextCursor);
          setCallsSnapshotAt(page.snapshotAt);
          setCurrentCallIndex(0);
        } catch (requestError) {
          if (requestVersion !== callsRequestVersionRef.current) return;
          setCallsError({
            ...simulationPreviewRequestError(requestError),
            duringMore: false,
          });
        } finally {
          if (requestVersion === callsRequestVersionRef.current) {
            setLoadingCalls(false);
            setLastFetchedCallsKey(callsSourceKey);
          }
        }
      };
      fetchCalls();
      return () => {
        if (requestVersion === callsRequestVersionRef.current) {
          callsRequestVersionRef.current += 1;
        }
      };
    }, [selectedExecutionId, selectedRunTestId, callsReloadToken]);

    const loadMoreCalls = useCallback(async () => {
      if (
        !selectedExecutionId ||
        !selectedRunTestId ||
        !callsCursor ||
        loadingMoreCalls
      )
        return;
      const requestVersion = callsRequestVersionRef.current;
      setLoadingMoreCalls(true);
      setCallsError(null);
      try {
        const { data } = await axios.get(
          endpoints.testExecutions.previewCalls(selectedExecutionId),
          {
            params: {
              page_size: SIMULATION_PREVIEW_PAGE_SIZE,
              run_test_id: selectedRunTestId,
              cursor: callsCursor,
            },
            timeout: SIMULATION_PREVIEW_HTTP_TIMEOUT_MS,
          },
        );
        if (requestVersion !== callsRequestVersionRef.current) return;
        const page = mergeSimulationPreviewPage(data, {
          previousItems: calls,
          expectedSnapshotTotal: totalCalls,
          expectedSnapshotAt: callsSnapshotAt,
        });
        setCalls(page.items);
        setCallsCursor(page.nextCursor);
      } catch (requestError) {
        if (requestVersion !== callsRequestVersionRef.current) return;
        setCallsError({
          ...simulationPreviewRequestError(requestError),
          duringMore: true,
        });
      } finally {
        if (requestVersion === callsRequestVersionRef.current) {
          setLoadingMoreCalls(false);
        }
      }
    }, [
      selectedExecutionId,
      selectedRunTestId,
      callsCursor,
      loadingMoreCalls,
      calls,
      totalCalls,
      callsSnapshotAt,
    ]);

    // Current call
    // Effects clear stale calls after paint. Bind the visible/actionable call
    // synchronously to both selected parents so an execution ID retained
    // during a run-test switch can never feed the detail/eval action.
    const currentCall =
      lastFetchedCallsKey === selectedCallsSourceKey
        ? calls[currentCallIndex] || null
        : null;

    // 4. Fetch call detail, resolve all IDs, flatten into one table
    useEffect(() => {
      if (!currentCall) {
        setPreview(null);
        setCallDetailError(null);
        return undefined;
      }

      const cacheKey = currentCall.id || "";
      const cached = cacheKey && detailCacheRef.current.get(cacheKey);
      if (cached) {
        setPreview(cached);
        setCallDetailError(null);
        setLoadingDetail(false);
        return undefined;
      }

      let cancelled = false;
      const fetchDetail = async () => {
        setLoadingDetail(true);
        setPreview(null);
        setCallDetailError(null);
        try {
          const callId = currentCall.id;
          let callData = currentCall;
          if (callId) {
            const { data } = await axios.get(
              endpoints.runTests.callExecutionDetail(callId),
              { timeout: SIMULATION_PREVIEW_HTTP_TIMEOUT_MS },
            );
            if (cancelled) return;
            callData = data || currentCall;
          }

          // Keys to skip from the raw callData pass-through. Entries
          // that now live under nested groups (`call.*`, `agent.*`,
          // `persona.*`, etc.) are listed here so they don't duplicate
          // between the raw and nested representations.
          const SKIP = new Set([
            "id",
            "scenario_id",
            "scenario_graph_id",
            "test_execution_id",
            "agent_definition_used_id",
            "simulator_agent_id",
            "service_provider_call_id",
            "session_id",
            "original_call_execution_id",
            "customer_call_id",
            "eval_outputs",
            "scenario_columns",
            "eval_metrics",
            "is_snapshot",
            "snapshot_timestamp",
            "rerun_type",
            "rerun_snapshots",
            "processing_skipped",
            "processing_skip_reason",
            "timestamp",
            // Nested-group duplicates — now under `flat.call.*`
            "transcript",
            "audio_url",
            "recordings",
            "recording_url",
            "stereo_recording_url",
            "status",
            "ended_reason",
            "call_summary",
            "duration",
            "duration_seconds",
            "overall_score",
            "phone_number",
            "simulation_call_type",
            "call_type",
            "start_time",
            "customer_name",
            "provider_call_data",
          ]);

          // Nested structure — keys use dot-hierarchy for clarity and
          // to group related fields in the mapping dropdown. Contract
          // with the backend dot aliases in
          // simulate/temporal/activities/xl.py (CONTEXT_MAP_DOT_ALIASES
          // + TRANSCRIPT_DOT_ALIASES). When adding a new key, add it
          // in both places.
          // `prompt` bucket is added lazily below only when a prompt
          // template is actually attached to the run. Seeding it empty
          // leaked `prompt` as a selectable key into the mapping dropdown.
          const flat = {
            simulation: {},
            agent: {},
            persona: {},
            scenario: { info: {}, columns: {} },
            call: {},
          };

          // -- Simulation & agent context (from run test detail) --
          if (runTestContext) {
            if (runTestContext.name) flat.simulation.name = runTestContext.name;
            if (runTestContext.source_type_display)
              flat.simulation.type = runTestContext.source_type_display;

            const ad = runTestContext.agent_definition_detail;
            if (ad) {
              if (ad.agent_name) flat.agent.name = ad.agent_name;
              if (ad.agent_type) flat.agent.type = ad.agent_type;
              if (ad.provider) flat.agent.provider = ad.provider;
              if (ad.contact_number)
                flat.agent.contact_number = ad.contact_number;
              if (ad.model) flat.agent.model = ad.model;
              if (ad.language) flat.agent.language = ad.language;
              if (ad.description) flat.agent.description = ad.description;
            }

            const persona = runTestContext.simulator_agent_detail;
            if (persona) {
              if (persona.name) flat.persona.name = persona.name;
              if (persona.prompt) flat.persona.prompt = persona.prompt;
              if (persona.description)
                flat.persona.description = persona.description;
              if (persona.voice_name)
                flat.persona.voice_name = persona.voice_name;
              if (persona.model) flat.persona.model = persona.model;
              if (persona.initial_message)
                flat.persona.initial_message = persona.initial_message;
            }

            const promptTemplate = runTestContext.prompt_template_detail;
            if (promptTemplate) {
              flat.prompt = {};
              if (promptTemplate.name) flat.prompt.name = promptTemplate.name;
              if (promptTemplate.description)
                flat.prompt.description = promptTemplate.description;
            }
          }

          // -- Scenario columns: display key `scenario.columns.<name>`,
          // persisted mapping value is the column UUID (backend resolver
          // accepts UUIDs, not names). scenario_columns is now keyed by the
          // column name, so read the UUID from each entry's dataset_column_id
          // rather than the map key.
          const sc = callData.scenario_columns;
          const scenarioIdsByPath = new Map();
          const messagesByPath = new Map();
          const scenarioValuesById = new Map();
          if (sc && typeof sc === "object") {
            for (const [, col] of Object.entries(sc)) {
              if (col?.column_name && col?.value !== undefined) {
                flat.scenario.columns[col.column_name] = col.value;
                if (col.dataset_column_id) {
                  scenarioIdsByPath.set(
                    `scenario.columns.${col.column_name}`,
                    col.dataset_column_id,
                  );
                  scenarioValuesById.set(col.dataset_column_id, col.value);
                }
              }
            }
          }

          // -- Scenario row metadata (Scenarios FK) --
          const scenarioId = callData.scenario_id || callData.scenario?.id;
          const scenariosDetail = runTestContext?.scenarios_detail || [];
          const scenarioRow =
            scenariosDetail.find((s) => s.id === scenarioId) ||
            scenariosDetail[0];
          if (scenarioRow) {
            if (scenarioRow.name) flat.scenario.info.name = scenarioRow.name;
            if (scenarioRow.description)
              flat.scenario.info.description = scenarioRow.description;
            if (scenarioRow.scenario_type)
              flat.scenario.info.type = scenarioRow.scenario_type;
            if (scenarioRow.source)
              flat.scenario.info.source = scenarioRow.source;
          }

          // simulation_call_type (modality) wins over call_type (Inbound/Outbound).
          const callType = callData.simulation_call_type || callData.call_type;
          const isTextCall =
            typeof callType === "string" &&
            ["text", "chat", "prompt"].includes(callType.toLowerCase());

          if (isTextCall) {
            let rawTranscript, userLines, assistantLines;
            if (typeof callData.transcript === "string") {
              rawTranscript = callData.transcript;
              ({ userLines, assistantLines } =
                splitChatTranscript(rawTranscript));
            } else {
              // Mirror getContentMessage: chat_messages → messages[0]; voice → content.
              const turns = (
                Array.isArray(callData.transcript) ? callData.transcript : []
              )
                .map((r) => {
                  const role = r?.speaker_role || r?.role;
                  const content =
                    (Array.isArray(r?.messages) && r.messages[0]) ||
                    (typeof r?.content === "string" ? r.content : "");
                  return { role, content };
                })
                .filter(
                  (r) =>
                    r.content?.trim() &&
                    (r.role === "user" || r.role === "assistant"),
                );
              rawTranscript = turns
                .map((r) => `${r.role}: ${r.content}`)
                .join("\n");
              userLines = turns
                .filter((r) => r.role === "user")
                .map((r) => r.content);
              assistantLines = turns
                .filter((r) => r.role === "assistant")
                .map((r) => r.content);
              messagesByPath.set(
                "call.transcript",
                turns.map((r) => ({ speaker: r.role, text: r.content })),
              );
            }
            flat.call.transcript = rawTranscript;
            flat.call.user_chat_transcript = userLines.join("\n");
            flat.call.assistant_chat_transcript = assistantLines.join("\n");
            messagesByPath.set(
              "call.user_chat_transcript",
              userLines.map((text) => ({ text })),
            );
            messagesByPath.set(
              "call.assistant_chat_transcript",
              assistantLines.map((text) => ({ text })),
            );
          } else {
            // Voice sim: pull recordings from the serializer's
            // `recordings` dict / `audio_url`, with provider_call_data
            // fallback for shapes that don't normalize cleanly.
            const rec = callData.recordings || {};
            // Voice transcript arrives as an array of turn objects. Mirror
            // the BE eval-runtime shape (`agent: ...\ncustomer: ...`) so the
            // preview matches what the eval actually consumes.
            const voiceTurns = Array.isArray(callData.transcript)
              ? callData.transcript
                  .filter(
                    (r) =>
                      r?.content?.trim() &&
                      (r.speaker_role === "user" ||
                        r.speaker_role === "assistant"),
                  )
                  .map((r) => ({
                    speaker:
                      r.speaker_role === "assistant" ? "agent" : "customer",
                    text: r.content,
                  }))
              : null;
            if (voiceTurns) messagesByPath.set("call.transcript", voiceTurns);
            flat.call.transcript =
              typeof callData.transcript === "string"
                ? callData.transcript
                : voiceTurns
                  ? voiceTurns
                      .map((turn) => `${turn.speaker}: ${turn.text}`)
                      .join("\n")
                  : "";
            let voiceRecording =
              callData.audio_url ||
              rec.combined ||
              rec.recording_url ||
              rec.mono ||
              "";
            let stereoRecording =
              rec.stereo ||
              rec.stereo_recording_url ||
              callData.stereo_recording_url ||
              "";
            let assistantRecording =
              rec.assistant || rec.assistant_recording || "";
            let customerRecording =
              rec.customer || rec.customer_recording || "";

            if (
              !voiceRecording ||
              !stereoRecording ||
              !assistantRecording ||
              !customerRecording
            ) {
              const pcd = callData.provider_call_data;
              if (pcd && typeof pcd === "object") {
                for (const providerData of Object.values(pcd)) {
                  const pRec = providerData?.recording;
                  if (pRec && typeof pRec === "object") {
                    if (!voiceRecording && pRec.combined)
                      voiceRecording = pRec.combined;
                    if (!stereoRecording && pRec.stereo)
                      stereoRecording = pRec.stereo;
                    if (!assistantRecording && pRec.assistant)
                      assistantRecording = pRec.assistant;
                    if (!customerRecording && pRec.customer)
                      customerRecording = pRec.customer;
                  }
                }
              }
            }

            // Expose only recording tracks this call's provider actually produced.
            if (voiceRecording) flat.call.voice_recording = voiceRecording;
            if (stereoRecording) flat.call.stereo_recording = stereoRecording;
            if (assistantRecording)
              flat.call.assistant_recording = assistantRecording;
            if (customerRecording)
              flat.call.customer_recording = customerRecording;
          }

          // agent_prompt — server-side resolves to the agent_version
          // snapshot description. Best-effort preview here.
          const adSnapshot =
            runTestContext?.agent_version?.configuration_snapshot;
          flat.call.agent_prompt =
            adSnapshot?.description ||
            runTestContext?.prompt_template_detail?.description ||
            "";

          // Call-level primitive metadata. CallExecutionDetailSerializer
          // renames `recording_url` → `audio_url` and exposes a
          // `recordings` dict; there's no raw `recording_url` field in
          // the response, so we read `audio_url` / `recordings` instead.
          if (callData.call_summary) flat.call.summary = callData.call_summary;
          if (callData.ended_reason)
            flat.call.ended_reason = callData.ended_reason;
          if (callData.duration_seconds != null)
            flat.call.duration_seconds = callData.duration_seconds;
          if (callData.duration != null && flat.call.duration_seconds == null)
            flat.call.duration_seconds = callData.duration;
          if (callData.status) flat.call.status = callData.status;
          if (callData.phone_number)
            flat.call.phone_number = callData.phone_number;
          if (callData.overall_score != null)
            flat.call.overall_score = callData.overall_score;
          if (callData.audio_url) flat.call.recording_url = callData.audio_url;
          const stereoUrl =
            callData.recordings?.stereo ??
            callData.recordings?.stereo_recording_url;
          if (stereoUrl) flat.call.stereo_recording_url = stereoUrl;
          if (callType) flat.simulation.call_type = callType;

          // -- Raw callData pass-through (after SKIP). These are top-
          // level fields that don't belong in a nested group (like
          // timing, tokens, latency metrics) — displayed as-is.
          for (const [k, v] of canonicalEntries(callData)) {
            if (SKIP.has(k)) continue;
            if (k in flat) continue;
            flat[k] = v;
          }

          if (cancelled) return;
          const entry = {
            detail: flat,
            scenarioIdsByPath,
            scenarioValuesById,
            messagesByPath,
          };
          if (cacheKey) detailCacheRef.current.set(cacheKey, entry);
          setPreview(entry);
        } catch (requestError) {
          if (cancelled) return;
          setPreview(null);
          setCallDetailError(simulationPreviewRequestError(requestError));
        } finally {
          if (!cancelled) setLoadingDetail(false);
        }
      };
      fetchDetail();
      return () => {
        cancelled = true;
      };
    }, [currentCall, runTestContext, callDetailReloadToken]);

    const isConfirmedEmpty =
      !!selectedExecutionId &&
      totalCalls === 0 &&
      !loadingCalls &&
      !isPendingCallsFetch &&
      !callsError;
    const hasNoExecutions =
      !!selectedRunTestId &&
      executionsFetched &&
      executionsTotal === 0 &&
      !executionsError;

    // A simulation can be configured before its first call. Use its declared
    // columns only for an empty preview, never in place of a pending/failed read.
    // Key scenario columns by UUID for the saved mapping, not by display name.
    const declaredFields = useMemo(() => {
      const fields = new Map();
      for (const col of sourceColumns || []) {
        const key = col.field || col.id;
        if (key) fields.set(key, col.headerName || col.name || key);
      }
      const counts = new Map();
      for (const label of fields.values())
        counts.set(label, (counts.get(label) || 0) + 1);
      for (const [key, label] of fields) {
        if (counts.get(label) > 1) fields.set(key, `${label} (${key})`);
      }
      return fields;
    }, [sourceColumns]);
    // Declared scenario columns carry only a dataset column UUID (`id`);
    // built-ins such as `call.assistant_chat_transcript` declare a `field`
    // path and are read from the call detail like any other path.
    const declaredColumnIds = useMemo(
      () =>
        new Set(
          (sourceColumns || [])
            .filter((col) => !col.field && col.id)
            .map((col) => col.id),
        ),
      [sourceColumns],
    );

    // Field names for variable mapping. Expand nested object keys into
    // dot-notation paths; drop non-leaf intermediates so groups aren't picked.
    const fieldNames = useMemo(() => {
      if (!callDetail)
        return hasNoExecutions || isConfirmedEmpty
          ? [...declaredFields.keys()]
          : [];
      const keys = [];
      // Don't recurse into known-heavy Vapi dumps — the key stays
      // selectable but the walker finishes in tens of ms instead of
      // enumerating multi-MB raw_log / metrics_data contents.
      const NO_RECURSE_KEYS = new Set([
        "raw_log",
        "rawLog",
        "metrics_data",
        "metricsData",
        "call_logs",
        "callLogs",
        "provider_transcript",
        "providerTranscript",
        "provider_call_data",
        "providerCallData",
      ]);
      const isTextCall = isTextCallDetail(callDetail);
      const walk = (obj, prefix) => {
        // canonicalEntries filters out the camelCase aliases that may exist in legacy objects alongside snake_case keys.
        const entries = canonicalEntries(obj);
        for (const [k, v] of entries) {
          if (prefix === "") {
            if (NEVER_PICKABLE_TOPLEVEL.includes(k)) continue;
            if (isTextCall && VOICE_ONLY_METRICS.includes(k)) continue;
          }
          const path = prefix ? `${prefix}.${k}` : k;
          keys.push(path);
          if (NO_RECURSE_KEYS.has(k)) continue;
          if (
            v &&
            typeof v === "object" &&
            !Array.isArray(v) &&
            canonicalKeys(v).length < 5000
          ) {
            walk(v, path);
          }
        }
      };
      walk(callDetail, "");
      // Leaf-only filter: drop paths that resolve to a non-array object
      // (those are intermediate groups, not bindable values).
      const leaves = keys.filter((k) => {
        const val = k.split(".").reduce((o, p) => o?.[p], callDetail);
        return (
          val === null ||
          val === undefined ||
          typeof val !== "object" ||
          Array.isArray(val)
        );
      });

      return leaves;
    }, [callDetail, declaredFields, hasNoExecutions, isConfirmedEmpty]);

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

    const fieldOptions = useMemo(
      () => fieldNames.map(resolveSelection),
      [fieldNames, resolveSelection],
    );

    // Resolve seeded paths once a preview is available, and auto-map variables
    // when names match. Navigation must not replace an already bound save key.
    useEffect(() => {
      setSelections((prev) => {
        const next = { ...prev };
        let changed = false;
        if (preview) {
          for (const [variable, { field, saveKey }] of Object.entries(prev)) {
            if (saveKey !== undefined || !fieldNames.includes(field)) continue;
            next[variable] = resolveSelection(field);
            changed = true;
          }
        }
        variables.forEach((v) => {
          if (next[v]?.field != null) return;
          const exact = fieldNames.find((f) => f === v);
          const ci =
            !exact &&
            fieldNames.find((f) => f.toLowerCase() === v.toLowerCase());
          const field = exact || ci;
          if (field) {
            next[v] = resolveSelection(field);
            changed = true;
          }
        });
        return changed ? next : prev;
      });
    }, [variables, fieldNames, preview, resolveSelection]);

    // Notify parent EvalPickerConfigFull when the mapping is complete so the
    // "Add Evaluation" button can enable. Without this bridge, sourceReady
    // stays false forever and save is permanently disabled for the
    // "simulation" / "test" / "create-simulate" source modes.
    const isReady = useMemo(
      () =>
        !!selectedRunTestId &&
        (variables.length === 0 || variables.every((v) => !!mapping[v])),
      [selectedRunTestId, variables, mapping],
    );

    useEffect(() => {
      const persistedMapping = Object.fromEntries(
        Object.entries(selections).map(([variable, { field, saveKey }]) => [
          variable,
          saveKey ?? field,
        ]),
      );
      onReadyChange?.(isReady, persistedMapping);
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [isReady, selections]);

    // Run test
    const handleRunTest = useCallback(async () => {
      const tid = templateIdRef.current;
      if (!tid) {
        onTestResult?.(false, "No template ID — save the eval first");
        return;
      }
      if (
        executionsError ||
        callsError ||
        callDetailError ||
        loadingExecutions ||
        loadingCalls ||
        loadingDetail ||
        !currentCall ||
        !callDetail
      ) {
        onTestResult?.(
          false,
          "Simulation preview data is not ready. Finish or retry the exact read first.",
        );
        return;
      }
      setIsRunning(true);
      setResult(null);
      setError(null);
      try {
        const evalMapping = {};
        for (const variable of variables) {
          const selection = selections[variable];
          const mappedField = selection?.field;
          if (mappedField && callDetail) {
            // Test literal columns by their saved UUID, not an identically
            // named field from the current preview.
            const columnId = selection.columnId ?? mappedField;
            const isScenarioColumn =
              selection.columnId ||
              declaredColumnIds.has(mappedField) ||
              preview.scenarioValuesById.has(mappedField);
            const val = isScenarioColumn
              ? preview.scenarioValuesById.get(columnId)
              : mappedField.split(".").reduce((obj, k) => obj?.[k], callDetail);
            if (val === undefined && isScenarioColumn) {
              const message = `The mapped field for ${variable} is not available on this call.`;
              setError(message);
              onTestResult?.(false, message);
              return;
            }
            if (val !== undefined) {
              evalMapping[variable] =
                typeof val === "object"
                  ? JSON.stringify(val)
                  : String(val ?? "");
            }
          }
        }
        // Auto-context: single-eval playground resolves call_id server-side.
        // Composite execution expects the concrete call context directly.
        const _callId = currentCall?.id;
        const compositeConfig = buildCompositeRuntimeConfig({
          codeParams,
        });
        const compositePayload = {
          mapping: evalMapping,
          model,
          error_localizer: errorLocalizerEnabled,
          config: compositeConfig,
          ...(callDetail ? { call_context: callDetail } : {}),
        };

        const { data } = isComposite
          ? compositeAdhocConfig
            ? {
                data: {
                  status: true,
                  result: await executeCompositeAdhoc.mutateAsync({
                    ...compositeAdhocConfig,
                    ...compositePayload,
                  }),
                },
              }
            : {
                data: {
                  status: true,
                  result: await executeComposite.mutateAsync({
                    templateId: tid,
                    payload: compositePayload,
                  }),
                },
              }
          : await axios.post(endpoints.develop.eval.evalPlayground, {
              template_id: tid,
              ...(model ? { model } : {}),
              ...(useWorkingCopy ? { use_working_copy: true } : {}),
              error_localizer: errorLocalizerEnabled,
              config: {
                ...(runConfig ? { run_config: runConfig } : {}),
                mapping: evalMapping,
                ...(Object.keys(codeParams || {}).length > 0
                  ? { params: codeParams }
                  : {}),
                ...unsavedDefinitionConfig(unsavedDefinition),
              },
              ...(_callId
                ? { call_id: _callId, run_test_id: selectedRunTestId }
                : {}),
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
      selections,
      declaredColumnIds,
      preview,
      callDetail,
      currentCall,
      onTestResult,
      errorLocalizerEnabled,
      isComposite,
      compositeAdhocConfig,
      startErrorLocalizerPoll,
      codeParams,
      runConfig,
      model,
      executeComposite,
      executeCompositeAdhoc,
      executionsError,
      callsError,
      callDetailError,
      loadingExecutions,
      loadingCalls,
      loadingDetail,
      selectedRunTestId,
      useWorkingCopy,
      unsavedDefinition,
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

    // Build label for run test dropdown
    const getRunTestLabel = (rt) => {
      const name = rt?.name || "";
      const agent =
        rt?.agent_definition_name || rt?.agent_definition?.agent_name || "";
      const type = rt?.simulation_type || rt?.simulation_call_type || "";
      return [name, agent, type].filter(Boolean).join(" — ") || rt?.id || "";
    };

    // The skeleton stays visible the entire time the variable mapping is
    // pending — that covers initial run-test list loads, executions not yet
    // resolved in edit mode (initialRunTestId known but selectedExecutionId
    // still empty), the calls fetch, and the call-detail fetch (including
    // when switching calls via the navigator, where `callDetail` still
    // holds stale data until the new fetch resolves). We only hide it once
    // we either have fresh callDetail or confirm an empty execution.
    const isMappingPending =
      !isConfirmedEmpty &&
      !hasNoExecutions &&
      !executionsError &&
      !callsError &&
      !callDetailError &&
      (loadingRunTests ||
        loadingExecutions ||
        loadingCalls ||
        isPendingCallsFetch ||
        loadingDetail ||
        (!callDetail &&
          (!!initialRunTestId ||
            !!selectedRunTestId ||
            !!selectedExecutionId)));

    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
          minHeight: "100%",
        }}
      >
        {/* Simulation (Run Test) selector */}
        <Box>
          <Typography variant="body2" fontWeight={600} sx={{ mb: 0.5 }}>
            Simulation
            <RequiredMark />
          </Typography>
          <Autocomplete
            size="small"
            options={runTests}
            getOptionLabel={getRunTestLabel}
            value={runTests.find((rt) => rt.id === selectedRunTestId) || null}
            onChange={(_, val) => {
              setSelectedRunTestId(val?.id || "");
              setLoadingMoreExecutions(false);
              setLoadingMoreCalls(false);
              setSelections({});
              setRunTestContext(null);
              setExecutions([]);
              setExecutionsTotal(0);
              setExecutionsCursor(null);
              setExecutionsSnapshotAt(null);
              setExecutionsError(null);
              setExecutionsFetched(false);
              setSelectedExecutionId("");
              setCalls([]);
              setTotalCalls(0);
              setCallsCursor(null);
              setCallsSnapshotAt(null);
              setCallsError(null);
              setCurrentCallIndex(0);
              setPreview(null);
              setCallDetailError(null);
              setLastFetchedCallsKey(null);
              detailCacheRef.current.clear();
            }}
            loading={loadingRunTests || loadingMoreRunTests}
            disabled={!!initialRunTestId}
            openOnFocus
            renderInput={(params) => (
              <TextField
                {...params}
                placeholder="Search simulations..."
                InputProps={{
                  ...params.InputProps,
                  sx: { ...params.InputProps.sx, fontSize: "11px" },
                  endAdornment: loadingRunTests ? (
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
              const type =
                option.simulation_type || option.simulation_call_type || "";
              return (
                <Box
                  component="li"
                  key={key}
                  {...rest}
                  sx={{
                    ...rest.sx,
                    fontSize: "11px",
                    display: "flex",
                    gap: 1,
                    alignItems: "center",
                  }}
                >
                  <Iconify
                    icon={
                      type === "voice"
                        ? "solar:phone-linear"
                        : type === "chat"
                          ? "solar:chat-round-line-linear"
                          : "solar:play-circle-linear"
                    }
                    width={16}
                    sx={{
                      color:
                        type === "voice"
                          ? "status.warning.fg"
                          : type === "chat"
                            ? "info.main"
                            : "primary.main",
                      flexShrink: 0,
                    }}
                  />
                  <Box sx={{ minWidth: 0 }}>
                    <Typography
                      variant="body2"
                      sx={{ fontSize: "11px" }}
                      noWrap
                    >
                      {option.name || option.id}
                    </Typography>
                    <Typography
                      variant="caption"
                      color="text.disabled"
                      sx={{ fontSize: "11px" }}
                      noWrap
                    >
                      {[
                        option.agent_definition_name ||
                          option.agent_definition?.agent_name,
                        type,
                      ]
                        .filter(Boolean)
                        .join(" • ")}
                    </Typography>
                  </Box>
                </Box>
              );
            }}
            ListboxProps={{
              style: { maxHeight: 300 },
              onScroll: handleRunTestsListboxScroll,
            }}
            noOptionsText={
              loadingRunTests
                ? "Loading..."
                : runTestsError
                  ? "Simulations unavailable"
                  : "No simulations"
            }
          />
          {runTestsError && (
            <Box
              role="alert"
              sx={{ mt: 0.75, display: "flex", alignItems: "center", gap: 1 }}
            >
              <Typography variant="caption" color="status.danger.fg">
                {runTestsError.message}
              </Typography>
              <Button
                size="small"
                onClick={() => fetchRunTestsPage(runTestsError.page)}
                disabled={loadingRunTests || loadingMoreRunTests}
              >
                Retry simulations
              </Button>
            </Box>
          )}
        </Box>

        {/* Execution selector (if multiple runs exist) */}
        {executions.length > 1 && (
          <Box>
            <Typography variant="body2" fontWeight={600} sx={{ mb: 0.5 }}>
              Execution Run
            </Typography>
            <Select
              size="small"
              fullWidth
              value={selectedExecutionId}
              onChange={(e) => {
                setSelectedExecutionId(e.target.value);
                setLoadingMoreCalls(false);
                setCalls([]);
                setTotalCalls(0);
                setCurrentCallIndex(0);
                setPreview(null);
              }}
              disabled={!!initialExecutionId}
              sx={{ fontSize: "11px" }}
            >
              {selectedExecutionId &&
                !executions.some((ex) => ex.id === selectedExecutionId) && (
                  <MenuItem value={selectedExecutionId}>Selected run</MenuItem>
                )}
              {executions.map((ex, i) => (
                <MenuItem key={ex.id} value={ex.id}>
                  Run {i + 1} — {ex.status || "completed"}{" "}
                  {ex.created_at
                    ? `(${new Date(ex.created_at).toLocaleDateString()})`
                    : ""}
                </MenuItem>
              ))}
            </Select>
          </Box>
        )}

        {selectedRunTestId && executions.length > 0 && (
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <Typography variant="caption" color="text.secondary">
              {executions.length} of {executionsTotal} execution runs loaded
            </Typography>
            {executionsCursor && !executionsError && (
              <Button
                size="small"
                onClick={loadMoreExecutions}
                disabled={loadingMoreExecutions}
              >
                {loadingMoreExecutions ? "Loading…" : "Load more runs"}
              </Button>
            )}
          </Box>
        )}

        {executionsError && (
          <Box
            role="alert"
            sx={{ display: "flex", alignItems: "center", gap: 1 }}
          >
            <Typography variant="caption" color="status.danger.fg">
              {executionsError.message}
            </Typography>
            {!executionsError.terminal && (
              <Button
                size="small"
                color="error"
                onClick={
                  executionsError.duringMore && !executionsError.restartRequired
                    ? loadMoreExecutions
                    : () => setExecutionReloadToken((value) => value + 1)
                }
              >
                {executionsError.restartRequired ? "Restart list" : "Retry"}
              </Button>
            )}
          </Box>
        )}

        {/* Empty state — simulation has no executions */}
        {hasNoExecutions && (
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
            <Typography variant="body2" fontWeight={600} color="text.secondary">
              This simulation has no data
            </Typography>
            <Typography variant="caption" color="text.secondary">
              Run the simulation first to generate call data for testing
            </Typography>
          </Box>
        )}

        {/* Empty state */}
        {selectedExecutionId &&
          !loadingCalls &&
          !isPendingCallsFetch &&
          !callsError &&
          totalCalls === 0 && (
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
                No calls in this simulation
              </Typography>
              <Typography variant="caption" color="text.secondary">
                Add calls to the simulation before running a test
              </Typography>
            </Box>
          )}

        {/* Call navigator */}
        {selectedExecutionId &&
          totalCalls > 0 &&
          !loadingCalls &&
          !isPendingCallsFetch && (
            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
              <Typography variant="caption" color="text.secondary">
                Call {currentCallIndex + 1} · {calls.length} of {totalCalls}{" "}
                loaded
              </Typography>
              <IconButton
                size="small"
                disabled={currentCallIndex === 0}
                onClick={() => {
                  setCurrentCallIndex((i) => Math.max(0, i - 1));
                  setResult(null);
                  setError(null);
                  onClearResult?.();
                }}
              >
                <Iconify icon="solar:alt-arrow-left-linear" width={14} />
              </IconButton>
              <IconButton
                size="small"
                disabled={currentCallIndex >= calls.length - 1}
                onClick={() => {
                  setCurrentCallIndex((i) => Math.min(calls.length - 1, i + 1));
                  setResult(null);
                  setError(null);
                  onClearResult?.();
                }}
              >
                <Iconify icon="solar:alt-arrow-right-linear" width={14} />
              </IconButton>
              {callsCursor && !callsError && (
                <Button
                  size="small"
                  onClick={loadMoreCalls}
                  disabled={loadingMoreCalls}
                >
                  {loadingMoreCalls ? "Loading…" : "Load more calls"}
                </Button>
              )}
            </Box>
          )}

        {callsError && (
          <Box
            role="alert"
            sx={{ display: "flex", alignItems: "center", gap: 1 }}
          >
            <Typography variant="caption" color="status.danger.fg">
              {callsError.message}
            </Typography>
            {!callsError.terminal && (
              <Button
                size="small"
                color="error"
                onClick={
                  callsError.duringMore && !callsError.restartRequired
                    ? loadMoreCalls
                    : () => setCallsReloadToken((value) => value + 1)
                }
              >
                {callsError.restartRequired ? "Restart list" : "Retry"}
              </Button>
            )}
          </Box>
        )}

        {callDetailError && currentCall && (
          <Box
            role="alert"
            sx={{ display: "flex", alignItems: "center", gap: 1 }}
          >
            <Typography variant="caption" color="status.danger.fg">
              {callDetailError.message}
            </Typography>
            <Button
              size="small"
              color="error"
              onClick={() => setCallDetailReloadToken((value) => value + 1)}
            >
              Retry call details
            </Button>
          </Box>
        )}

        {/* Skeleton hides once callDetail lands so the real table doesn't
            double-render during peripheral-fetch gaps (isPendingCallsFetch
            can lag past callDetail). */}
        {isMappingPending && !callDetail && (
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "6px",
              overflow: "hidden",
            }}
          >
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
                value=""
                disabled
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
                sx={{ width: 200, flexShrink: 0 }}
              >
                Columns
              </Typography>
              <Typography variant="caption" fontWeight={600} sx={{ flex: 1 }}>
                Value
              </Typography>
            </Box>
            <Box sx={{ maxHeight: 320, overflowY: "auto" }}>
              {Array.from({ length: 10 }).map((_, i) => (
                <Box
                  key={i}
                  sx={{
                    display: "flex",
                    alignItems: "flex-start",
                    px: 1.5,
                    py: 0.6,
                    borderBottom: "1px solid",
                    borderColor: "divider",
                    "&:last-child": { borderBottom: "none" },
                  }}
                >
                  <Skeleton
                    variant="text"
                    width={180}
                    sx={{ flexShrink: 0, pt: 0.25 }}
                  />
                  <Box sx={{ flex: 1, pl: 1.5 }}>
                    <Skeleton variant="text" />
                  </Box>
                </Box>
              ))}
            </Box>
          </Box>
        )}

        {callDetail &&
          !loadingDetail &&
          !loadingCalls &&
          (() => {
            const previewIsText = isTextCallDetail(callDetail);
            const applicableResolverKeys = new Set(
              previewIsText
                ? [...COMMON_RESOLVER_KEYS, ...TEXT_RESOLVER_KEYS]
                : [...COMMON_RESOLVER_KEYS, ...VOICE_RESOLVER_KEYS],
            );
            return (
              <Box
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "6px",
                  overflow: "hidden",
                }}
              >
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
                    sx={{ width: 200, flexShrink: 0 }}
                  >
                    Columns
                  </Typography>
                  <Typography
                    variant="caption"
                    fontWeight={600}
                    sx={{ flex: 1 }}
                  >
                    Value
                  </Typography>
                </Box>

                <Box sx={{ maxHeight: 320, overflowY: "auto" }}>
                  {sortEntries(flattenLeaves(callDetail))
                    .filter(([key]) => !isHiddenPickerPath(key, previewIsText))
                    .filter(([key, val]) => {
                      // Always show applicable resolver-vocabulary keys —
                      // users need to see the full binding surface for this
                      // sim type even when the value is empty for the
                      // current preview call.
                      if (applicableResolverKeys.has(key)) return true;
                      // Hide null/empty values entirely — don't show "—" rows
                      if (val === null || val === undefined || val === "")
                        return false;
                      if (
                        typeof val === "object" &&
                        !Array.isArray(val) &&
                        canonicalKeys(val).length === 0
                      )
                        return false;
                      if (Array.isArray(val) && val.length === 0) return false;
                      return true;
                    })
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
                      const messages = valueMessages(
                        key,
                        val,
                        preview?.messagesByPath,
                      );
                      const isAudioUrl =
                        (key === "audio_url" ||
                          key === "recording_url" ||
                          key === "stereo_recording_url" ||
                          key === "customer_log_url" ||
                          key === "call.voice_recording" ||
                          key === "call.stereo_recording" ||
                          key === "call.assistant_recording" ||
                          key === "call.customer_recording" ||
                          key === "call.recording_url" ||
                          key === "call.stereo_recording_url") &&
                        typeof val === "string" &&
                        val.startsWith("http");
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
                            ...rowHoverSx,
                          }}
                        >
                          <Tooltip
                            title={key}
                            placement="top-start"
                            enterDelay={300}
                            arrow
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
                          </Tooltip>
                          <DraggableColResizer
                            getCurrentWidth={() => keyColWidthRef.current}
                            onResize={setKeyColWidth}
                            minWidth={80}
                            maxWidth={600}
                          />
                          <Box
                            sx={{ flex: 1, minWidth: 0, overflow: "hidden" }}
                          >
                            {isEmpty ? (
                              <Typography
                                variant="caption"
                                color="text.disabled"
                              >
                                —
                              </Typography>
                            ) : isAudioUrl ? (
                              <AudioPlaybackProvider>
                                <CustomAudioPlayer
                                  audioData={{ url: val }}
                                  cacheKey={`${currentCall?.id || currentCallIndex}-${key}`}
                                />
                              </AudioPlaybackProvider>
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
                                  expandedCols[key] ? (
                                    ""
                                  ) : (
                                    <TooltipValue
                                      messages={messages}
                                      value={val}
                                    />
                                  )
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
                                    WebkitLineClamp: expandedCols[key]
                                      ? 999
                                      : 2,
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
                                  reached for primitives because the
                                  upstream isObj/isArr check routes
                                  objects to JsonValueTree. If something
                                  slips through (e.g. an unflattened
                                  nested struct), JSON.stringify rather
                                  than falling back to "[object Object]". */}
                                  {expandedCols[key] && messages ? (
                                    <TranscriptMessages messages={messages} />
                                  ) : typeof val === "boolean" ? (
                                    String(val)
                                  ) : typeof val === "string" ? (
                                    `"${val}"`
                                  ) : val !== null &&
                                    typeof val === "object" ? (
                                    JSON.stringify(val)
                                  ) : (
                                    String(val)
                                  )}
                                </Typography>
                              </Tooltip>
                            )}
                          </Box>
                          {renderRowMapAction(key)}
                        </Box>
                      );
                    })}
                </Box>
              </Box>
            );
          })()}

        {/* Variable mapping */}
        {variables.length > 0 && (
          <Box>
            <Typography
              variant="caption"
              fontWeight={600}
              sx={{ mb: 0.5, display: "block" }}
            >
              Variable Mapping
            </Typography>
            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
              {variables.map((variable) => {
                const selection = selections[variable];
                const currentValue = selection?.field;
                // Fail-closed on null callDetail (loading): treat as text-call.
                const isTextCallSafe = callDetail
                  ? isTextCallDetail(callDetail)
                  : true;
                const liveOption = fieldOptions.find(
                  ({ field }) => field === currentValue,
                );
                const identityChanged =
                  liveOption && !matchesFieldSelection(liveOption, selection);
                const showCurrent =
                  currentValue &&
                  (!liveOption || identityChanged) &&
                  !isHiddenPickerPath(currentValue, isTextCallSafe);
                const fieldLabel = (key) =>
                  !callDetail || (showCurrent && key === currentValue)
                    ? declaredFields.get(key) || key
                    : key;
                const autocomplete = (
                  <Autocomplete
                    size="small"
                    disabled={isMappingPending}
                    options={
                      showCurrent ? [selection, ...fieldOptions] : fieldOptions
                    }
                    getOptionLabel={({ field }) => fieldLabel(field)}
                    getOptionKey={(option) =>
                      option === selection
                        ? `saved:${option.field}`
                        : option.field
                    }
                    getOptionDisabled={(option) =>
                      !!identityChanged && option === selection
                    }
                    // Distinct option objects let MUI emit onChange when the
                    // user picks a live field with the same displayed path.
                    value={currentValue ? selection : null}
                    onChange={(_, val) =>
                      assignField(variable, val?.field || "")
                    }
                    openOnFocus
                    autoHighlight
                    selectOnFocus
                    handleHomeEndKeys
                    isOptionEqualToValue={matchesFieldSelection}
                    sx={{ flex: 1 }}
                    ListboxProps={{ style: { maxHeight: 260 } }}
                    renderInput={(params) => (
                      <TextField
                        {...params}
                        placeholder={
                          isMappingPending
                            ? "Loading columns..."
                            : "Search field..."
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
                          endAdornment: isMappingPending ? (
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
                      const { field: col } = option;
                      const { key, ...rest } = props;
                      return (
                        <Box
                          component="li"
                          key={key}
                          {...rest}
                          title={col}
                          sx={{
                            ...rest.sx,
                            fontSize: "11px",
                            fontFamily: "monospace",
                            pl: col.includes(".")
                              ? `${12 + (col.split(".").length - 1) * 12}px`
                              : undefined,
                            color: col.includes(".")
                              ? "primary.main"
                              : "text.primary",
                            whiteSpace: "nowrap",
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                          }}
                        >
                          {fieldLabel(col)}
                          {identityChanged && option === selection
                            ? " (saved selection)"
                            : null}
                        </Box>
                      );
                    }}
                  />
                );
                return (
                  <Box
                    key={variable}
                    sx={{ display: "flex", alignItems: "center", gap: 1 }}
                  >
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
                        {variable}
                      </Typography>
                    </Box>
                    <Iconify
                      icon="solar:arrow-right-linear"
                      width={13}
                      sx={{ color: "text.disabled" }}
                    />
                    {isMappingPending ? (
                      <CustomTooltip
                        show
                        type="black"
                        size="small"
                        title="Columns are being fetched"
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
              })}
            </Box>
          </Box>
        )}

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
            <Typography variant="caption" color="status.danger.fg">
              {typeof error === "string" ? error : JSON.stringify(error)}
            </Typography>
          </Box>
        )}
      </Box>
    );
  },
);

SimulationTestMode.displayName = "SimulationTestMode";

SimulationTestMode.propTypes = {
  templateId: PropTypes.string,
  variables: PropTypes.array,
  codeParams: PropTypes.object,
  runConfig: PropTypes.object,
  onTestResult: PropTypes.func,
  onColumnsLoaded: PropTypes.func,
  onClearResult: PropTypes.func,
  initialMapping: PropTypes.object,
  initialRunTestId: PropTypes.string,
  sourceColumns: PropTypes.arrayOf(PropTypes.object),
  isComposite: PropTypes.bool,
  compositeAdhocConfig: PropTypes.object,
  initialExecutionId: PropTypes.string,
  useWorkingCopy: PropTypes.bool,
  unsavedDefinition: PropTypes.object,
};

export default SimulationTestMode;
