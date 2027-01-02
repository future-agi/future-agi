import React, {
  useState,
  useCallback,
  useDeferredValue,
  useSyncExternalStore,
  useId,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
} from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { SegmentedTabs } from "src/components/tabs/tabs";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  Collapse,
  IconButton,
  Stack,
  Tab,
  Tabs,
  Typography,
} from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import {
  formatLatency,
  formatCost,
  formatTokenCount,
} from "src/sections/projects/LLMTracing/formatters";
import remarkGfm from "remark-gfm";
import MediaReference, {
  MediaAwareMarkdown,
  MediaReferenceList,
} from "./MediaReference";
import {
  extractMediaRefs,
  formatMediaRefsForSummary,
  parseMediaRef,
} from "./mediaRefUtils";
import { format } from "date-fns";
import {
  JsonView,
  allExpanded,
  darkStyles,
  defaultStyles,
} from "react-json-view-lite";
import "react-json-view-lite/dist/index.css";
import CodeBlock, {
  MAX_HIGHLIGHT,
  PREVIEW_CHARS,
} from "src/sections/common/Values/CodeBlock";
import { useDebounce } from "src/hooks/use-debounce";
import { enqueueSnackbar } from "notistack";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import {
  mediaContextGeneration,
  subscribeMediaContext,
  captureMediaContext,
} from "../attachments/mediaSession";
import { uuid } from "../attachments/contract";
import ContextTraceCaptureAction from 'src/sections/skills/contexts/ContextTraceCaptureAction';
import {
  contextHintFrom,
  physicalCaptureRef,
} from 'src/sections/skills/contexts/physical-capture-ref';
import { Link as RouterLink } from "react-router-dom";
import { useSkillTracesEnabled } from "src/sections/skills/runtime/skillTracesFlag";
import {
  ERROR_TYPE_DETAIL,
  EVIDENCE,
  RAN_AFTER_LOADING,
  askedFor,
  askedForVersion,
  versionName,
  viaName,
  ownName,
} from "src/sections/skills/runtime/runtimeCopy";
import { buildSkillTraceLink } from "src/sections/skills/utils/traces";
import {
  OBSERVE_SKILL_COPY,
  ranAfterLoading,
  ranAfterLoadingChip,
  skillLoadIdentity,
  skillVersionHref,
} from "src/sections/projects/LLMTracing/skillFilters";
import SmartPreview from "./SmartPreview";
import SpanAttachments, {
  SpanAttachmentsProvider,
  ClipControl,
} from "src/components/attachments/SpanAttachments";
import { useSpanClips } from "../attachments/spanAttachmentsContext";
import { reservedClipValue } from "../attachments/clipPlacement";
import { isOpenAIMessages } from "./ChatMessageView";
import useSearchHighlight from "./useSearchHighlight";
import ScoresListSection from "src/components/ScoresListSection/ScoresListSection";
import { normalizeTags } from "./tagUtils";
import TagChip from "./TagChip";
import ProjectTagInput from "./ProjectTagInput";
import AddEvalsButton from "./AddEvalsButton";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { viewerCant } from "src/utils/rolePermissionMapping";
import EvalsTabView, { collectAllEvalsFromEntry } from "./EvalsTabView";
import EvalRollupBreakdown from "./EvalRollupSection/EvalRollupBreakdown";
import { openFixWithFalcon } from "src/sections/falcon-ai/helpers/openFixWithFalcon";
import ImageCard from "src/components/multimodal/ImageCard";
import AudioCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/AudioCellRenderer";
import useWavesurferCache from "src/hooks/use-wavesurfer-cache";
import {
  isImageAttrPath,
  isAudioAttrPath,
} from "src/components/multimodal/extractMediaSrc";
import { AudioPlaybackProvider } from "src/components/custom-audio/context-provider/AudioPlaybackContext";
import SingleImageViewerProvider from "src/sections/develop-detail/Common/SingleImageViewer/SingleImageViewerProvider";
import { resolveSpanUsageMetrics } from "./traceUsageTotals";

/* ── helpers ──────────────────────────────────────────── */

function getSpan(entry) {
  return entry?.observation_span || {};
}

function chipValue(v, fallback = "-") {
  return v != null && v !== "" && v !== 0 ? String(v) : fallback;
}

function compactSpanId(id) {
  if (!id) return "";
  const s = String(id);
  if (s.includes("::")) {
    const [left, right] = s.split("::");
    return `${left.slice(0, 8)}::${right.slice(0, 8)}`;
  }
  return s.length > 20 ? `${s.slice(0, 14)}…` : s;
}

function copyText(text) {
  navigator.clipboard.writeText(text).then(() => {
    enqueueSnackbar("Copied", { variant: "info", autoHideDuration: 1500 });
  });
}

function stringify(val) {
  if (val == null) return "";
  if (typeof val === "string") return val;
  return JSON.stringify(val, null, 2);
}

/* ── MetricChip ───────────────────────────────────────── */

const MetricChip = ({ label, value }) => (
  <Chip size="small" label={`${label} : ${value}`} />
);

MetricChip.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
};

/* ── Highlight — wraps matching text in a yellow bg span ── */

const Highlight = ({ text, query }) => {
  if (!query || !text) return text;
  const idx = text.toLowerCase().indexOf(query.toLowerCase());
  if (idx === -1) return text;
  return (
    <>
      {text.slice(0, idx)}
      <Box
        component="span"
        sx={{
          bgcolor: (theme) => alpha(theme.palette.warning.main, 0.25),
          borderRadius: "4px",
          px: "1px",
        }}
      >
        {text.slice(idx, idx + query.length)}
      </Box>
      {text.slice(idx + query.length)}
    </>
  );
};

Highlight.propTypes = { text: PropTypes.string, query: PropTypes.string };

/* ── ContentCard (collapsible I/O card) ───────────────── */

const collapseLargeNodes = (level) => level < 1;

const ContentCard = ({
  title,
  content,
  viewMode = "markdown",
  previewLimit,
  showAll = false,
  onShowAll,
}) => {
  const [expanded, setExpanded] = useState(true);
  const [localViewMode, setLocalViewMode] = useState(null); // null = use parent viewMode
  const effectiveViewMode = localViewMode || viewMode;

  // Detect if content is JSON (object/array or parseable string)
  const { isJson, jsonPretty, textContent } = useMemo(() => {
    if (content == null || content === "")
      return { isJson: false, jsonPretty: "", textContent: "" };

    // Already an object/array
    if (typeof content === "object") {
      const serialized = JSON.stringify(content, null, 2);
      return {
        isJson: true,
        jsonPretty: serialized,
        textContent: serialized,
      };
    }

    // String — skip full parse/re-stringify above the highlight cap so huge
    // JSON payloads (e.g. batched embeddings) do not double memory or stall
    // the main thread before CodeBlock clamps the preview.
    if (typeof content === "string") {
      if (content.length > MAX_HIGHLIGHT) {
        const trimmed = content.trimStart();
        const looksJson = trimmed.startsWith("{") || trimmed.startsWith("[");
        return {
          isJson: looksJson,
          jsonPretty: content,
          textContent: content,
        };
      }
      try {
        const parsed = JSON.parse(content);
        if (typeof parsed === "object" && parsed !== null) {
          return {
            isJson: true,
            jsonPretty: JSON.stringify(parsed, null, 2),
            textContent: content,
          };
        }
      } catch {
        // Not JSON — treat as plain text
      }
      return { isJson: false, jsonPretty: content, textContent: content };
    }

    return {
      isJson: false,
      jsonPretty: String(content),
      textContent: String(content),
    };
  }, [content]);

  const displayText = isJson ? jsonPretty : textContent;
  const jsonMediaRefs = useMemo(
    () => (isJson ? extractMediaRefs(textContent) : []),
    [isJson, textContent],
  );
  if (!displayText) return null;
  const isTruncated =
    previewLimit != null && displayText.length > previewLimit && !showAll;

  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "4px",
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      {/* Header — excluded from find-in-page */}
      <Stack
        data-search-skip="true"
        direction="row"
        alignItems="center"
        sx={{ px: 1.5, py: 0.75, cursor: "pointer" }}
        onClick={() => setExpanded((p) => !p)}
      >
        <Typography
          variant="body2"
          sx={{
            fontSize: 12,
            fontWeight: 500,
            fontFamily: "'IBM Plex Sans', sans-serif",
            flex: 1,
          }}
        >
          {title}
        </Typography>
        {/* Per-card Markdown/Raw toggle */}
        <Box sx={{ display: "flex", alignItems: "center", gap: 0 }}>
          {["markdown", "json"].map((mode) => (
            <Typography
              key={mode}
              onClick={(e) => {
                e.stopPropagation();
                setLocalViewMode(mode);
              }}
              sx={{
                fontSize: 11,
                px: 0.75,
                py: 0.15,
                cursor: "pointer",
                color:
                  effectiveViewMode === mode ? "text.primary" : "text.disabled",
                fontWeight: effectiveViewMode === mode ? 600 : 400,
                "&:hover": { color: "text.secondary" },
              }}
            >
              {mode === "json" ? "Raw" : "Markdown"}
            </Typography>
          ))}
        </Box>
        <IconButton
          size="small"
          onClick={(e) => {
            e.stopPropagation();
            copyText(displayText);
          }}
        >
          <Iconify icon="solar:copy-linear" width={13} color="text.disabled" />
        </IconButton>
        <Iconify
          icon={
            expanded
              ? "solar:alt-arrow-up-linear"
              : "solar:alt-arrow-down-linear"
          }
          width={14}
          sx={{ color: "text.disabled", ml: 0.25 }}
        />
      </Stack>

      <Collapse in={expanded}>
        {/* Content */}
        <Box
          sx={{
            mx: 1.5,
            mb: isTruncated && onShowAll ? 0.5 : 1.5,
            p: 1,
            bgcolor: "background.neutral",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "4px",
            fontSize: 11,
            fontFamily: "'Inter', sans-serif",
            color: "text.primary",
            maxHeight: 300,
            overflow: "auto",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            lineHeight: "16px",
          }}
        >
          {isTruncated ? (
            `${(effectiveViewMode === "json" ? displayText : formatMediaRefsForSummary(displayText)).slice(0, previewLimit)}…`
          ) : effectiveViewMode === "json" ||
            (isJson && effectiveViewMode !== "markdown") ? (
            /* JSON/Raw — clamped preview + plain-text fallback above MAX_HIGHLIGHT */
            <CodeBlock
              text={jsonPretty}
              language="json"
              bare
              maxHeight={0}
              showAll={previewLimit != null ? showAll : undefined}
            />
          ) : isJson && jsonMediaRefs.length > 0 ? (
            /* JSON containing offloaded media — show resolved media above formatted JSON */
            <Stack spacing={1}>
              <MediaReferenceList tokens={jsonMediaRefs} />
              <CodeBlock
                text={formatMediaRefsForSummary(jsonPretty)}
                language="json"
                bare
                maxHeight={0}
                showAll={previewLimit != null ? showAll : undefined}
              />
            </Stack>
          ) : (
            /* Plain text / Markdown (GFM table support) */
            <Box
              sx={{
                whiteSpace: "normal",
                "& p": { m: 0, mb: 0.75, whiteSpace: "pre-wrap" },
                "& p:last-child": { mb: 0 },
                "& pre": { whiteSpace: "pre-wrap", m: 0, my: 0.75 },
                "& table": {
                  borderCollapse: "collapse",
                  width: "100%",
                  my: 0.75,
                  display: "block",
                  overflowX: "auto",
                },
                "& th, & td": {
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  px: 1,
                  py: 0.5,
                  textAlign: "left",
                },
                "& th": {
                  fontWeight: 600,
                  color: "text.secondary",
                },
              }}
            >
              <MediaAwareMarkdown remarkPlugins={[remarkGfm]}>
                {textContent}
              </MediaAwareMarkdown>
            </Box>
          )}
        </Box>
        {isTruncated && onShowAll && (
          <Box sx={{ px: 1.5, pb: 1 }}>
            <Button
              size="small"
              variant="text"
              onClick={onShowAll}
              sx={{ px: 0, minWidth: 0 }}
            >
              {`Show all (${displayText.length.toLocaleString("en-US")} chars)`}
            </Button>
          </Box>
        )}
      </Collapse>
    </Box>
  );
};

ContentCard.propTypes = {
  title: PropTypes.string.isRequired,
  content: PropTypes.any,
  viewMode: PropTypes.string,
  previewLimit: PropTypes.number,
  showAll: PropTypes.bool,
  onShowAll: PropTypes.func,
};

/* ── FormatToggle (Markdown/JSON pill) ────────────────── */

const MODE_LABELS = { markdown: "Markdown", json: "JSON", chat: "Chat" };

const FormatToggle = ({ value, onChange, modes = ["markdown", "json"] }) => (
  <SegmentedTabs
    value={modes.includes(value) ? value : false}
    onChange={(_, mode) => onChange(mode)}
    sx={{ flexShrink: 0 }}
  >
    {modes.map((mode) => (
      <Tab key={mode} value={mode} label={MODE_LABELS[mode] || mode} />
    ))}
  </SegmentedTabs>
);

FormatToggle.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  modes: PropTypes.array,
};

/* ── JsonPreviewBlock — full JSON view with search + copy ── */

const JsonPreviewBlock = ({
  span,
  input,
  output,
  attributes,
  searchQuery,
  hideInlineSearch = false,
}) => {
  const [jsonSearch, setJsonSearch] = useState("");
  const isDark = useTheme().palette.mode === "dark";
  const jsonViewBase = isDark ? darkStyles : defaultStyles;

  const jsonData = useMemo(() => {
    const data = {};
    if (input != null && input !== "" && input !== "{}") data.input = input;
    if (output != null && output !== "" && output !== "{}")
      data.output = output;
    if (attributes && Object.keys(attributes).length > 0)
      data.attributes = attributes;
    if (
      span?.metadata &&
      typeof span.metadata === "object" &&
      Object.keys(span.metadata).length > 0
    ) {
      data.metadata = span.metadata;
    }
    // If nothing above, show the captured span without synthetic annotations
    if (Object.keys(data).length === 0) {
      if (!span) return {};
      const { error_feed: _errorFeed, ...capturedSpan } = span;
      return capturedSpan;
    }
    return data;
  }, [span, input, output, attributes]);

  const jsonString = useMemo(
    () => JSON.stringify(jsonData, null, 2),
    [jsonData],
  );
  const isLargePayload = jsonString.length > MAX_HIGHLIGHT;

  // Debounced search: scan matching lines without splitting huge payloads on every keystroke.
  const debouncedJsonSearch = useDebounce(jsonSearch, 200);
  const activeSearch = (debouncedJsonSearch || searchQuery || "")
    .trim()
    .toLowerCase();
  const matchCount = useMemo(() => {
    if (!activeSearch) return 0;
    const lower = jsonString.toLowerCase();
    let count = 0;
    let start = 0;
    while (start <= lower.length) {
      const nl = lower.indexOf("\n", start);
      const end = nl === -1 ? lower.length : nl;
      const found = lower.indexOf(activeSearch, start);
      if (found !== -1 && found < end) {
        count += 1;
      }
      if (nl === -1) break;
      start = nl + 1;
    }
    return count;
  }, [jsonString, activeSearch]);

  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "4px",
        overflow: "hidden",
      }}
    >
      {/* Toolbar: search + copy */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{
          px: 1.25,
          py: 0.5,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.default",
        }}
      >
        {hideInlineSearch ? (
          <Box sx={{ flex: 1 }} />
        ) : (
          <>
            <Iconify
              icon="solar:magnifier-linear"
              width={13}
              color="text.disabled"
            />
            <Box
              component="input"
              placeholder="Search JSON..."
              value={jsonSearch}
              onChange={(e) => setJsonSearch(e.target.value)}
              sx={{
                border: "none",
                outline: "none",
                flex: 1,
                fontSize: 11,
                color: "text.primary",
                bgcolor: "transparent",
                py: 0.15,
                "&::placeholder": { color: "text.disabled" },
              }}
            />
            {activeSearch && (
              <Typography
                variant="caption"
                sx={{ fontSize: 11, color: "text.disabled", flexShrink: 0 }}
              >
                {matchCount} match{matchCount !== 1 ? "es" : ""}
              </Typography>
            )}
          </>
        )}
        <IconButton
          size="small"
          onClick={() => {
            copyText(jsonString);
          }}
        >
          <Iconify icon="solar:copy-linear" width={13} color="text.disabled" />
        </IconButton>
      </Stack>

      {/* JSON tree view */}
      <Box
        sx={{
          // No vertical cap: a fixed height nests a second scroll container
          // inside the Preview pane and traps the wheel there.
          overflowX: "auto",
          p: 1,
          fontSize: 11,
          "& > div": {
            fontFamily: "monospace !important",
            backgroundColor: "transparent !important",
          },
          // Syntax palette, theme-aware via global.css.
          "& .fi-json-label": { color: "var(--text-primary)" },
          "& .fi-json-clickable": {
            color: "var(--text-primary)",
            fontWeight: 600,
            cursor: "pointer",
          },
          "& .fi-json-string": { color: "var(--syntax-string)" },
          "& .fi-json-number": { color: "var(--syntax-number)" },
          "& .fi-json-boolean": { color: "var(--syntax-boolean)" },
          "& .fi-json-nullish": { color: "var(--text-disabled)" },
          "& .fi-json-punctuation": { color: "var(--syntax-punctuation)" },
          // Highlight matching text lines
          ...(activeSearch
            ? {
                "& span": {
                  // Can't directly highlight JsonView nodes, but we wrap in a searchable context
                },
              }
            : {}),
        }}
      >
        <JsonView
          data={jsonData}
          shouldExpandNode={isLargePayload ? collapseLargeNodes : allExpanded}
          clickToExpandNode
          // Class names, not style objects — the objects previously here
          // became `class="[object Object]"` and applied nothing. Blank
          // container/basicChildStyle preserves the original spacing.
          style={{
            ...jsonViewBase,
            container: "",
            basicChildStyle: "",
            label: "fi-json-label",
            clickableLabel: `${jsonViewBase.clickableLabel} fi-json-clickable`,
            stringValue: "fi-json-string",
            numberValue: "fi-json-number",
            booleanValue: "fi-json-boolean",
            nullValue: "fi-json-nullish",
            undefinedValue: "fi-json-nullish",
            punctuation: "fi-json-punctuation",
          }}
        />
      </Box>
    </Box>
  );
};

JsonPreviewBlock.propTypes = {
  span: PropTypes.object,
  input: PropTypes.any,
  output: PropTypes.any,
  attributes: PropTypes.object,
  searchQuery: PropTypes.string,
  hideInlineSearch: PropTypes.bool,
};

/* ── LogViewTable — flat log view (root span only) ── */

import { getSpanTypeConfig } from "./spanTypeConfig";

function flattenSpansChronological(entries) {
  const result = [];
  if (!entries) return result;
  const walk = (list, depth) => {
    for (const entry of list) {
      const s = entry?.observation_span || {};
      result.push({ span: s, depth, entry });
      if (entry.children?.length) walk(entry.children, depth + 1);
    }
  };
  walk(entries, 0);
  result.sort((a, b) => {
    const aT = new Date(a.span.start_time || 0);
    const bT = new Date(b.span.start_time || 0);
    return aT - bT;
  });
  return result;
}

function formatRelativeMs(spanStart, traceStart) {
  if (!spanStart || !traceStart) return "+0ms";
  const diffMs = new Date(spanStart) - new Date(traceStart);
  if (diffMs <= 0) return "+0ms";
  if (diffMs < 1000) return `+${Math.round(diffMs)}ms`;
  if (diffMs < 60000) return `+${(diffMs / 1000).toFixed(1)}s`;
  const mins = Math.floor(diffMs / 60000);
  const secs = Math.floor((diffMs % 60000) / 1000);
  return `+${mins}m${secs}s`;
}

function formatDuration(startTime, latencyMs) {
  if (latencyMs != null && latencyMs > 0) return formatLatency(latencyMs);
  return "-";
}

const LogViewRow = ({
  item,
  traceStartTime,
  isExpanded,
  onToggle,
  viewMode = "markdown",
  drawerOpen = true,
  expandedCards,
  onShowAllCard,
}) => {
  const { span, depth, entry } = item;
  const type = (span.observation_type || "unknown").toLowerCase();
  const cfg = getSpanTypeConfig(type, span.name);
  const name = span.name || "unnamed";
  const latency = span.latency_ms ?? span.latency ?? 0;
  const startTime = span.start_time;
  const hasError = span.status === "ERROR";
  const childCount = entry?.children?.length || 0;
  const input = span?.input;
  const output = span?.output;
  const spanAttributes = span?.span_attributes || {};
  const metadata = span?.metadata || {};
  const attributes = { ...metadata, ...spanAttributes };
  const model = span.model;
  const provider = span.provider;
  const totalTokens = span.total_tokens;
  const cost = span.cost;
  const evalCount = entry?.eval_scores?.length || 0;
  const annotationCount = entry?.annotations?.length || 0;
  const isDimmed = entry?._filterMatch === false;
  const hasAnyContent = input || output || Object.keys(attributes).length > 0;

  return (
    <Box>
      <Box
        onClick={onToggle}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0,
          px: 1.5,
          py: "5px",
          cursor: "pointer",
          borderBottom: "1px solid",
          borderColor: "divider",
          opacity: isDimmed ? 0.4 : 1,
          bgcolor: isExpanded ? "action.hover" : "transparent",
          "&:hover": {
            opacity: 1,
            bgcolor: isExpanded ? "action.selected" : "action.hover",
          },
          minHeight: 30,
        }}
      >
        {/* Expand chevron */}
        <Iconify
          icon="solar:alt-arrow-right-linear"
          width={13}
          sx={{
            color: "text.disabled",
            mr: 0.5,
            flexShrink: 0,
            transform: isExpanded ? "rotate(90deg)" : "rotate(0deg)",
            transition: "transform 120ms",
          }}
        />

        {/* Observation: type badge + name */}
        <Box
          sx={{
            flex: 1,
            display: "flex",
            alignItems: "center",
            gap: 0.75,
            minWidth: 0,
            overflow: "hidden",
          }}
        >
          <Box
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: "3px",
              px: 0.5,
              py: "1px",
              borderRadius: "4px",
              bgcolor: `${cfg.color}12`,
              border: "1px solid",
              borderColor: `${cfg.color}30`,
              flexShrink: 0,
            }}
          >
            <Typography
              sx={{
                fontSize: 11,
                fontWeight: 600,
                color: cfg.color,
                textTransform: "none",
                letterSpacing: "0.02em",
                lineHeight: 1.2,
              }}
            >
              {cfg.label}
            </Typography>
          </Box>
          <Typography
            noWrap
            sx={{
              fontSize: 11,
              fontWeight: 500,
              color: hasError ? "error.main" : "text.primary",
              lineHeight: 1.2,
              flex: 1,
              minWidth: 0,
            }}
          >
            {name}
          </Typography>
          {childCount > 0 && (
            <Typography
              sx={{ fontSize: 11, color: "text.disabled", flexShrink: 0 }}
            >
              {childCount} {childCount === 1 ? "item" : "items"}
            </Typography>
          )}
        </Box>

        {/* Depth */}
        <Typography
          sx={{
            fontSize: 11,
            color: "text.disabled",
            width: 40,
            textAlign: "right",
            flexShrink: 0,
          }}
        >
          L{depth}
        </Typography>

        {/* Start */}
        <Typography
          sx={{
            fontSize: 11,
            color: "text.disabled",
            fontFamily: "monospace",
            width: 56,
            textAlign: "right",
            flexShrink: 0,
            ml: 1,
          }}
        >
          {formatRelativeMs(startTime, traceStartTime)}
        </Typography>

        {/* Duration */}
        <Typography
          sx={{
            fontSize: 11,
            color: "text.secondary",
            fontWeight: 500,
            width: 56,
            textAlign: "right",
            flexShrink: 0,
            ml: 1,
          }}
        >
          {formatDuration(startTime, latency)}
        </Typography>

        {/* Evals */}
        <Typography
          sx={{
            fontSize: 11,
            color: evalCount > 0 ? "text.primary" : "text.disabled",
            width: 36,
            textAlign: "right",
            flexShrink: 0,
            ml: 1,
          }}
        >
          {evalCount > 0 ? evalCount : "-"}
        </Typography>

        {/* Annotations */}
        <Typography
          sx={{
            fontSize: 11,
            color: annotationCount > 0 ? "text.primary" : "text.disabled",
            width: 36,
            textAlign: "right",
            flexShrink: 0,
            ml: 1,
          }}
        >
          {annotationCount > 0 ? annotationCount : "-"}
        </Typography>
      </Box>

      {/* Expanded content — full span detail like Preview tab */}
      <Collapse in={isExpanded} unmountOnExit>
        <Box
          sx={{
            px: 2,
            py: 1.5,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.default",
          }}
        >
          {/* Metric summary row */}
          <Stack
            direction="row"
            sx={{ flexWrap: "wrap", gap: "4px 8px", mb: 1 }}
          >
            {type !== "unknown" && <MetricChip label="Type" value={type} />}
            {model && <MetricChip label="Model" value={model} />}
            {provider && <MetricChip label="Provider" value={provider} />}
            {latency > 0 && (
              <MetricChip label="Duration" value={formatLatency(latency)} />
            )}
            {totalTokens != null && totalTokens > 0 && (
              <MetricChip
                label="Tokens"
                value={formatTokenCount(totalTokens)}
              />
            )}
            {cost != null && cost > 0 && (
              <MetricChip label="Cost" value={formatCost(cost)} />
            )}
            {hasError && <MetricChip label="Status" value="ERROR" />}
          </Stack>

          {hasAnyContent ? (
            <Stack spacing={1}>
              <ContentCard
                title="Input"
                content={input}
                viewMode={viewMode}
                previewLimit={PREVIEW_CHARS}
                showAll={Boolean(expandedCards?.has(`${span?.id}:input`))}
                onShowAll={
                  onShowAllCard
                    ? () => onShowAllCard(`${span?.id}:input`)
                    : undefined
                }
              />
              <ContentCard
                title="Output"
                content={output}
                viewMode={viewMode}
                previewLimit={PREVIEW_CHARS}
                showAll={Boolean(expandedCards?.has(`${span?.id}:output`))}
                onShowAll={
                  onShowAllCard
                    ? () => onShowAllCard(`${span?.id}:output`)
                    : undefined
                }
              />
              {Object.keys(attributes).length > 0 && (
                <AttributesCard
                  attributes={attributes}
                  spanId={span?.id}
                  traceId={span?.trace}
                  drawerOpen={drawerOpen}
                />
              )}
            </Stack>
          ) : (
            <Typography
              sx={{
                fontSize: 11,
                color: "text.disabled",
                py: 1,
                textAlign: "center",
              }}
            >
              No data available
            </Typography>
          )}
        </Box>
      </Collapse>
    </Box>
  );
};

LogViewRow.propTypes = {
  item: PropTypes.object.isRequired,
  traceStartTime: PropTypes.any,
  isExpanded: PropTypes.bool,
  onToggle: PropTypes.func,
  viewMode: PropTypes.string,
  drawerOpen: PropTypes.bool,
  expandedCards: PropTypes.instanceOf(Set),
  onShowAllCard: PropTypes.func,
};

const LOG_ROW_HEIGHT = 32; // collapsed row
const LOG_EXPANDED_ROW_HEIGHT = 420; // estimate; measured after mount
const LOG_VIRTUAL_OVERSCAN = 6;
const LOG_INITIAL_VIEWPORT = { width: 600, height: 600 };

const LOG_COLUMNS = [
  { key: "observation", label: "Observation", flex: 1 },
  { key: "depth", label: "Depth", width: 40 },
  { key: "start", label: "Start", width: 56 },
  { key: "duration", label: "Duration", width: 56 },
  { key: "evals", label: "Evals", width: 36 },
  { key: "annotations", label: "Ann.", width: 36 },
];

const LogViewTable = ({ allSpans, traceStartTime, drawerOpen = true }) => {
  const [logSearch, setLogSearch] = useState("");
  const [expandedRows, setExpandedRows] = useState(new Set());
  const [expandedCards, setExpandedCards] = useState(() => new Set());
  const [logViewMode, setLogViewMode] = useState("markdown"); // "markdown" | "json"
  const [remeasureEpoch, setRemeasureEpoch] = useState(0);
  const rowsRef = useRef(null);
  const pendingRemeasureRef = useRef(false);

  const flatList = useMemo(
    () => flattenSpansChronological(allSpans),
    [allSpans],
  );

  const q = logSearch.trim().toLowerCase();
  const filtered = q
    ? flatList.filter((item) => {
        const name = (item.span.name || "").toLowerCase();
        const type = (item.span.observation_type || "").toLowerCase();
        const id = (item.span.id || "").toLowerCase();
        return name.includes(q) || type.includes(q) || id.includes(q);
      })
    : flatList;

  const allExpanded =
    filtered.length > 0 &&
    filtered.every((item) => expandedRows.has(item.span.id));

  const handleToggle = useCallback((id) => {
    setExpandedRows((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const handleShowAllCard = useCallback((cardKey) => {
    setExpandedCards((prev) => {
      if (prev.has(cardKey)) return prev;
      const next = new Set(prev);
      next.add(cardKey);
      return next;
    });
  }, []);

  const handleExpandAll = useCallback(() => {
    if (allExpanded) {
      setExpandedRows(new Set());
    } else {
      setExpandedRows(new Set(filtered.map((item) => item.span.id)));
    }
    setRemeasureEpoch((n) => n + 1);
  }, [allExpanded, filtered]);

  const estimateRowSize = useCallback(
    (i) =>
      expandedRows.has(filtered[i]?.span.id)
        ? LOG_EXPANDED_ROW_HEIGHT
        : LOG_ROW_HEIGHT,
    [expandedRows, filtered],
  );

  // Never cache a 0 height (e.g. hidden/animating drawer or jsdom).
  const measureRowElement = useCallback(
    (el) => {
      const h = el.getBoundingClientRect().height;
      return h > 0 ? h : estimateRowSize(Number(el.getAttribute("data-index")));
    },
    [estimateRowSize],
  );

  // Never report a 0 viewport so virtualization stays active without layout.
  const observeRowsRect = useCallback((instance, cb) => {
    const el = instance.scrollElement;
    if (!el) return undefined;
    const notify = () => {
      const r = el.getBoundingClientRect();
      cb({
        width: r.width > 0 ? r.width : LOG_INITIAL_VIEWPORT.width,
        height: r.height > 0 ? r.height : LOG_INITIAL_VIEWPORT.height,
      });
    };
    notify();
    if (typeof ResizeObserver === "undefined") return undefined;
    const ro = new ResizeObserver(notify);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const virtualizer = useVirtualizer({
    count: filtered.length,
    getScrollElement: () => rowsRef.current,
    getItemKey: (i) => filtered[i].span.id,
    estimateSize: estimateRowSize,
    measureElement: measureRowElement,
    observeElementRect: observeRowsRect,
    overscan: LOG_VIRTUAL_OVERSCAN,
    initialRect: LOG_INITIAL_VIEWPORT,
  });

  const remeasureMounted = () =>
    rowsRef.current
      ?.querySelectorAll("[data-index]")
      .forEach((el) => virtualizer.measureElement(el));

  useLayoutEffect(() => {
    if (!remeasureEpoch) return;
    virtualizer.measure();
    // Rebuild measurementsCache from estimates so unchanged-height rows are
    // still re-cached by measureElement instead of skipping with delta 0.
    virtualizer.getMeasurements();
    if (virtualizer.isScrolling) pendingRemeasureRef.current = true;
    else remeasureMounted();
  }, [remeasureEpoch]); // eslint-disable-line react-hooks/exhaustive-deps

  useLayoutEffect(() => {
    if (virtualizer.isScrolling || !pendingRemeasureRef.current) return;
    pendingRemeasureRef.current = false;
    remeasureMounted();
  }, [virtualizer.isScrolling]); // eslint-disable-line react-hooks/exhaustive-deps

  const handleCopyAll = useCallback(() => {
    const data = filtered.map((item) => {
      const s = item.span;
      return {
        name: s.name,
        type: s.observation_type,
        depth: item.depth,
        latency_ms: s.latency_ms ?? s.latency,
        cost: s.cost,
        input: s.input,
        output: s.output,
      };
    });
    navigator.clipboard.writeText(JSON.stringify(data, null, 2)).then(() => {
      enqueueSnackbar("Log data copied", {
        variant: "info",
        autoHideDuration: 1500,
      });
    });
  }, [filtered]);

  return (
    <Box sx={{ display: "flex", flexDirection: "column", height: "100%" }}>
      {flatList.some(({ entry }) => entry.annotation_unavailable) && (
        <Alert severity="warning">Annotations couldn&apos;t be loaded</Alert>
      )}
      {/* Toolbar: Search | Markdown/JSON | Align | Expand | Copy */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 1.5,
          py: 0.5,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        {/* Search */}
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            flex: 1,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "4px",
            px: 1,
            py: 0.25,
          }}
        >
          <Iconify
            icon="solar:magnifier-linear"
            width={13}
            color="text.disabled"
          />
          <Box
            component="input"
            placeholder="Search"
            value={logSearch}
            onChange={(e) => setLogSearch(e.target.value)}
            sx={{
              border: "none",
              outline: "none",
              flex: 1,
              fontSize: 11,
              color: "text.primary",
              bgcolor: "transparent",
              py: 0.15,
              fontFamily: "'Inter', sans-serif",
              "&::placeholder": { color: "text.disabled" },
            }}
          />
        </Box>

        {/* Markdown / JSON toggle */}
        <Box
          sx={{
            display: "inline-flex",
            bgcolor: "background.neutral",
            borderRadius: "4px",
            overflow: "hidden",
            flexShrink: 0,
          }}
        >
          {["markdown", "json"].map((mode) => (
            <Box
              key={mode}
              onClick={() => {
                if (logViewMode !== mode) {
                  setLogViewMode(mode);
                  setRemeasureEpoch((n) => n + 1);
                }
              }}
              sx={{
                px: 1,
                py: 0.25,
                fontSize: 11,
                cursor: "pointer",
                fontWeight: logViewMode === mode ? 500 : 400,
                bgcolor:
                  logViewMode === mode ? "background.paper" : "transparent",
                color: logViewMode === mode ? "text.primary" : "text.secondary",
                fontFamily: "'IBM Plex Sans', sans-serif",
                borderRadius: "4px",
              }}
            >
              {mode === "json" ? "JSON" : "Markdown"}
            </Box>
          ))}
        </Box>

        {/* Align left */}
        <CustomTooltip show type="black" size="small" title="Align left">
          <IconButton
            size="small"
            sx={{
              width: 24,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.neutral",
            }}
          >
            <Iconify
              icon="solar:notes-linear"
              width={13}
              color="text.primary"
            />
          </IconButton>
        </CustomTooltip>

        {/* Expand / Collapse all */}
        <CustomTooltip
          show
          type="black"
          size="small"
          title={allExpanded ? "Collapse all" : "Expand all"}
        >
          <IconButton
            size="small"
            onClick={handleExpandAll}
            sx={{
              width: 24,
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            <Iconify
              icon={
                allExpanded
                  ? "solar:chevrons-down-up-linear"
                  : "solar:chevrons-up-down-linear"
              }
              width={13}
              color="text.primary"
            />
          </IconButton>
        </CustomTooltip>

        {/* Copy all */}
        <CustomTooltip show type="black" size="small" title="Copy all">
          <IconButton
            size="small"
            onClick={handleCopyAll}
            sx={{
              width: 24,
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            <Iconify icon="solar:copy-linear" width={13} color="text.primary" />
          </IconButton>
        </CustomTooltip>
      </Stack>

      {/* Column headers */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          px: 1.5,
          py: 0.25,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.default",
        }}
      >
        <Box sx={{ width: 20 }} />
        <Typography
          sx={{
            flex: 1,
            fontSize: 11,
            fontWeight: 600,
            color: "text.disabled",
            textTransform: "none",
            letterSpacing: 0,
          }}
        >
          Observation
        </Typography>
        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: "text.disabled",
            textTransform: "none",
            letterSpacing: 0,
            width: 40,
            textAlign: "right",
          }}
        >
          Depth
        </Typography>
        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: "text.disabled",
            textTransform: "none",
            letterSpacing: 0,
            width: 56,
            textAlign: "right",
            ml: 1,
          }}
        >
          Start
        </Typography>
        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: "text.disabled",
            textTransform: "none",
            letterSpacing: 0,
            width: 56,
            textAlign: "right",
            ml: 1,
          }}
        >
          Duration
        </Typography>
        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: "text.disabled",
            textTransform: "none",
            letterSpacing: 0,
            width: 36,
            textAlign: "right",
            ml: 1,
          }}
        >
          Evals
        </Typography>
        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: "text.disabled",
            textTransform: "none",
            letterSpacing: 0,
            width: 36,
            textAlign: "right",
            ml: 1,
          }}
        >
          Ann.
        </Typography>
      </Box>

      {/* Rows */}
      <Box
        ref={rowsRef}
        data-testid="log-view-rows"
        sx={{ flex: 1, minHeight: 0, overflow: "auto" }}
      >
        {filtered.length === 0 ? (
          <Box sx={{ p: 3, textAlign: "center" }}>
            <Typography sx={{ fontSize: 11, color: "text.disabled" }}>
              {q ? `No observations match "${q}"` : "No observations"}
            </Typography>
          </Box>
        ) : (
          <Box
            data-testid="log-view-rows-inner"
            sx={{ position: "relative" }}
            style={{ height: virtualizer.getTotalSize() }}
          >
            {virtualizer.getVirtualItems().map((v) => {
              const item = filtered[v.index];
              return (
                <Box
                  key={v.key}
                  data-index={v.index}
                  ref={virtualizer.measureElement}
                  sx={{
                    position: "absolute",
                    top: 0,
                    left: 0,
                    width: "100%",
                  }}
                  style={{
                    transform: `translateY(${v.start}px)`,
                  }}
                >
                  <LogViewRow
                    item={item}
                    traceStartTime={traceStartTime}
                    isExpanded={expandedRows.has(item.span.id)}
                    onToggle={() => handleToggle(item.span.id)}
                    viewMode={logViewMode}
                    drawerOpen={drawerOpen}
                    expandedCards={expandedCards}
                    onShowAllCard={handleShowAllCard}
                  />
                </Box>
              );
            })}
          </Box>
        )}
      </Box>
    </Box>
  );
};

LogViewTable.propTypes = {
  allSpans: PropTypes.array,
  traceStartTime: PropTypes.any,
  drawerOpen: PropTypes.bool,
};

/* ── InlineTagsRow — always-visible tag chips with add/remove ── */

const InlineTagsRow = ({
  tags = [],
  traceId,
  spanId,
  projectId,
  readOnly = false,
}) => {
  const [isAdding, setIsAdding] = useState(false);
  const queryClient = useQueryClient();
  // The server refuses a Viewer every change of the tags.
  const isViewer = !useCanStartRuns();

  const normalized = useMemo(() => normalizeTags(tags), [tags]);

  const { mutate: saveTags, isPending } = useMutation({
    mutationFn: (newTags) => {
      if (spanId) {
        return axios.post(apiPath("/tracer/observation-span/update-tags/"), {
          span_id: spanId,
          tags: newTags,
        });
      }
      return axios.patch(apiPath("/tracer/trace/{id}/tags/", { id: traceId }), {
        tags: newTags,
      });
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["trace-detail"] });
    },
    onError: () => {
      enqueueSnackbar("Failed to update tags", { variant: "error" });
    },
  });

  const persist = useCallback((next) => saveTags(next), [saveTags]);

  return (
    <Stack
      direction="row"
      sx={{ mt: 0.75, flexWrap: "wrap", gap: 0.5, alignItems: "center" }}
    >
      <Iconify
        icon="solar:tag-linear"
        width={13}
        sx={{ color: "text.disabled" }}
      />

      {normalized.map((tag, idx) => (
        <TagChip
          key={`${tag.name}-${idx}`}
          name={tag.name}
          color={tag.color}
          size="small"
          readOnly={readOnly || isViewer}
          onRemove={() => persist(normalized.filter((_, i) => i !== idx))}
          onColorChange={(c) =>
            persist(
              normalized.map((t, i) => (i === idx ? { ...t, color: c } : t)),
            )
          }
          onRename={(n) => {
            if (normalized.some((t, i) => i !== idx && t.name === n)) return;
            persist(
              normalized.map((t, i) => (i === idx ? { ...t, name: n } : t)),
            );
          }}
        />
      ))}

      {!readOnly &&
        (isAdding ? (
          <Box
            sx={{ minWidth: 130 }}
            onBlur={(e) => {
              // Close if focus leaves the TagInput entirely
              if (!e.currentTarget.contains(e.relatedTarget))
                setIsAdding(false);
            }}
          >
            <ProjectTagInput
              projectId={projectId}
              onAdd={(newTag) => {
                persist([...normalized, newTag]);
                setIsAdding(false);
              }}
              existingNames={normalized.map((t) => t.name)}
              disabled={isPending}
              placeholder="tag name"
            />
          </Box>
        ) : (
          <ViewerLock locked={isViewer} title={viewerCant("add tags")}>
            <Button
              size="small"
              variant="text"
              startIcon={<Iconify icon="solar:add-linear" width={11} />}
              disabled={isViewer}
              onClick={() => setIsAdding(true)}
            >
              tag
            </Button>
          </ViewerLock>
        ))}
    </Stack>
  );
};

InlineTagsRow.propTypes = {
  tags: PropTypes.array,
  traceId: PropTypes.string,
  spanId: PropTypes.string,
  projectId: PropTypes.string,
  readOnly: PropTypes.bool,
};

/* ── EvalCard — single eval score display ─────────────── */

const EvalCard = ({ ev, spanLabel }) => {
  const [showExplanation, setShowExplanation] = useState(false);
  const score = ev.score;
  const isPassing = score != null && score >= 50;
  const explanation = ev.explanation || ev.eval_explanation;
  const evalName = ev.eval_name || ev.eval_config_id || "Eval";

  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: (theme) =>
          alpha(
            isPassing ? theme.palette.success.main : theme.palette.error.main,
            0.2,
          ),
        borderRadius: "6px",
        bgcolor: (theme) =>
          alpha(
            isPassing ? theme.palette.success.main : theme.palette.error.main,
            0.04,
          ),
        overflow: "hidden",
      }}
    >
      {/* Header row */}
      <Box
        onClick={() => explanation && setShowExplanation((p) => !p)}
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          px: 1.25,
          py: 0.75,
          cursor: explanation ? "pointer" : "default",
          "&:hover": explanation ? { bgcolor: "action.hover" } : {},
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.75,
            flex: 1,
            minWidth: 0,
          }}
        >
          <Iconify
            icon={
              isPassing ? "solar:check-circle-bold" : "solar:close-circle-bold"
            }
            width={13}
            sx={{
              color: isPassing ? "success.dark" : "error.main",
              flexShrink: 0,
            }}
          />
          <Box sx={{ minWidth: 0 }}>
            <Typography noWrap sx={{ fontSize: 11, fontWeight: 500 }}>
              {evalName}
            </Typography>
            {spanLabel && (
              <Typography noWrap sx={{ fontSize: 11, color: "text.disabled" }}>
                on {spanLabel}
              </Typography>
            )}
          </Box>
        </Box>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            flexShrink: 0,
          }}
        >
          <Typography
            sx={{
              fontSize: 11,
              fontWeight: 600,
              color: isPassing ? "success.dark" : "error.main",
            }}
          >
            {score != null ? `${score}%` : String(ev.result ?? "—")}
          </Typography>
          {explanation && (
            <Iconify
              icon={
                showExplanation
                  ? "solar:alt-arrow-up-linear"
                  : "solar:alt-arrow-down-linear"
              }
              width={13}
              color="text.disabled"
            />
          )}
        </Box>
      </Box>

      {/* Explanation (collapsible) */}
      {showExplanation && explanation && (
        <Box
          sx={{
            px: 1.25,
            py: 0.75,
            borderTop: "1px solid",
            borderColor: "divider",
            bgcolor: "background.default",
          }}
        >
          <Typography
            sx={{
              fontSize: 11,
              color: "text.secondary",
              lineHeight: 1.5,
              whiteSpace: "pre-wrap",
            }}
          >
            {explanation}
          </Typography>
        </Box>
      )}
    </Box>
  );
};

EvalCard.propTypes = { ev: PropTypes.object, spanLabel: PropTypes.string };

/* ── AnnotationsTabContent — uses ScoresListSection ── */

const AnnotationsTabContent = ({
  spanId,
  traceId,
  isRootSpan = true,
  projectId,
  onAction,
  canEdit = true,
}) => (
  <Box sx={{ display: "flex", flexDirection: "column", height: "100%" }}>
    <Box sx={{ flex: 1, overflow: "auto", p: 2 }}>
      <ScoresListSection
        sourceType="observation_span"
        sourceId={spanId}
        secondarySourceType={isRootSpan ? "trace" : undefined}
        secondarySourceId={isRootSpan ? traceId : undefined}
        projectId={projectId}
        title=""
        openQueueItemOnRowClick
        renderActions={
          onAction && canEdit ? (
            <Button
              size="small"
              variant="outlined"
              startIcon={<Iconify icon="solar:add-linear" width={13} />}
              onClick={(e) => onAction("annotate", e.currentTarget)}
              sx={{
                borderColor: "divider",
                color: "text.primary",
              }}
            >
              Add Label
            </Button>
          ) : null
        }
      />
    </Box>
  </Box>
);

AnnotationsTabContent.propTypes = {
  spanId: PropTypes.string,
  traceId: PropTypes.string,
  isRootSpan: PropTypes.bool,
  projectId: PropTypes.string,
  onAction: PropTypes.func,
  canEdit: PropTypes.bool,
};

/* ── EventCard — formatted event display ── */

const EventCard = ({ event }) => {
  const [showTrace, setShowTrace] = useState(false);
  const isException = event?.name === "exception";
  const attrs = event?.attributes || {};
  const exType = attrs["exception.type"] || "";
  const exMessage = attrs["exception.message"] || "";
  const exStacktrace = attrs["exception.stacktrace"] || "";
  const exEscaped = attrs["exception.escaped"];

  // Format timestamp
  const ts = event?.timestamp;
  const formattedTime = useMemo(() => {
    if (!ts) return "";
    try {
      // Handle nanosecond timestamps, ISO strings, or ms
      const d =
        typeof ts === "string" && ts.includes("T")
          ? new Date(ts)
          : typeof ts === "number" && ts > 1e15
            ? new Date(ts / 1e6)
            : typeof ts === "number"
              ? new Date(ts)
              : null;
      if (d && !isNaN(d)) return d.toLocaleString();
    } catch {
      /* ignore */
    }
    return String(ts);
  }, [ts]);

  // Non-exception attributes
  const otherAttrs = useMemo(() => {
    return Object.entries(attrs).filter(([k]) => !k.startsWith("exception."));
  }, [attrs]);

  if (isException) {
    return (
      <Box
        sx={{
          border: "1px solid",
          borderColor: (theme) => alpha(theme.palette.error.main, 0.3),
          borderRadius: "8px",
          overflow: "hidden",
        }}
      >
        {/* Header */}
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            px: 2,
            py: 1,
            bgcolor: (theme) => alpha(theme.palette.error.main, 0.08),
            borderBottom: "1px solid",
            borderColor: (theme) => alpha(theme.palette.error.main, 0.3),
          }}
        >
          <Iconify
            icon="solar:danger-circle-linear"
            width={18}
            sx={{ color: "error.main" }}
          />
          <Typography
            sx={{ fontSize: 12, fontWeight: 600, color: "error.main", flex: 1 }}
          >
            {exType || "Exception"}
          </Typography>
          {formattedTime && (
            <Typography
              sx={{ fontSize: 11, color: "error.main", opacity: 0.7 }}
            >
              {formattedTime}
            </Typography>
          )}
        </Box>

        {/* Message */}
        {exMessage && (
          <Box
            sx={{
              px: 2,
              py: 1.5,
              borderBottom: exStacktrace ? "1px solid" : "none",
              borderColor: (theme) => alpha(theme.palette.error.main, 0.3),
            }}
          >
            <Typography
              sx={{ fontSize: 12, color: "text.primary", lineHeight: 1.5 }}
            >
              {exMessage}
            </Typography>
          </Box>
        )}

        {/* Stacktrace */}
        {exStacktrace && (
          <Box>
            <Box
              onClick={() => setShowTrace(!showTrace)}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                px: 2,
                py: 0.75,
                cursor: "pointer",
                "&:hover": {
                  bgcolor: (theme) => alpha(theme.palette.error.main, 0.08),
                },
              }}
            >
              <Iconify
                icon={
                  showTrace
                    ? "solar:alt-arrow-down-linear"
                    : "solar:alt-arrow-right-linear"
                }
                width={14}
                sx={{ color: "error.main" }}
              />
              <Typography
                sx={{ fontSize: 11, fontWeight: 500, color: "error.main" }}
              >
                Stack Trace
              </Typography>
            </Box>
            <Collapse in={showTrace}>
              <Box sx={{ px: 2, pb: 1.5, maxHeight: 300, overflow: "auto" }}>
                <Box
                  component="pre"
                  sx={{
                    m: 0,
                    p: 1.5,
                    bgcolor: (theme) =>
                      theme.palette.mode === "dark"
                        ? theme.palette.background.neutral
                        : theme.palette.grey[900],
                    color: (theme) =>
                      theme.palette.mode === "dark"
                        ? theme.palette.text.primary
                        : theme.palette.grey[300],
                    borderRadius: "6px",
                    fontSize: 11,
                    fontFamily: "'IBM Plex Mono', monospace",
                    lineHeight: 1.6,
                    whiteSpace: "pre-wrap",
                    wordBreak: "break-all",
                    overflow: "auto",
                  }}
                >
                  {typeof exStacktrace === "string"
                    ? exStacktrace.replace(/^"|"$/g, "").replace(/\\n/g, "\n")
                    : exStacktrace}
                </Box>
              </Box>
            </Collapse>
          </Box>
        )}
      </Box>
    );
  }

  // Non-exception event
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        overflow: "hidden",
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          px: 2,
          py: 1,
          bgcolor: "background.default",
        }}
      >
        <Iconify
          icon="solar:bell-linear"
          width={14}
          sx={{ color: "text.disabled" }}
        />
        <Typography
          sx={{ fontSize: 12, fontWeight: 600, color: "text.primary", flex: 1 }}
        >
          {event?.name || "Event"}
        </Typography>
        {formattedTime && (
          <Typography sx={{ fontSize: 11, color: "text.disabled" }}>
            {formattedTime}
          </Typography>
        )}
      </Box>
      {otherAttrs.length > 0 && (
        <Box sx={{ px: 2, py: 1 }}>
          {otherAttrs.map(([k, v]) => (
            <Box key={k} sx={{ display: "flex", gap: 1, py: 0.25 }}>
              <Typography
                sx={{
                  fontSize: 11,
                  fontWeight: 500,
                  color: "text.secondary",
                  minWidth: 120,
                  flexShrink: 0,
                }}
              >
                {k}
              </Typography>
              <Typography
                sx={{
                  fontSize: 11,
                  color: "text.primary",
                  wordBreak: "break-word",
                }}
              >
                {typeof v === "object" ? JSON.stringify(v) : String(v)}
              </Typography>
            </Box>
          ))}
        </Box>
      )}
    </Box>
  );
};

EventCard.propTypes = { event: PropTypes.object };

/* ── SpanDetailPane ───────────────────────────────────── */

// ── Skill traces (SKILL-TRACES §7.2, UX-04, UX-13) ──────────────────────
// Read from the selected span's own attributes, with no extra request.

const SKILL_CARD = OBSERVE_SKILL_COPY.card;

function SkillCardRow({ label, children }) {
  return (
    <Stack direction="row" spacing={1} sx={{ minWidth: 0 }}>
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ width: 112, flexShrink: 0 }}
      >
        {label}
      </Typography>
      <Box
        sx={{
          minWidth: 0,
          typography: "caption",
          color: "text.primary",
          overflowWrap: "anywhere",
        }}
      >
        {children}
      </Box>
    </Stack>
  );
}

SkillCardRow.propTypes = {
  label: PropTypes.string.isRequired,
  children: PropTypes.node,
};

const yesNo = (value) =>
  value === null || value === undefined
    ? null
    : value
      ? SKILL_CARD.yes
      : SKILL_CARD.no;

export function SkillSpanSection({ span, projectId, beforeFirstLoad }) {
  const enabled = useSkillTracesEnabled();
  const identity = useMemo(() => skillLoadIdentity(span), [span]);
  const ran = useMemo(
    () => (identity ? { refs: [], truncated: false } : ranAfterLoading(span)),
    [identity, span],
  );
  if (!enabled || !span) return null;

  if (identity) {
    const asked =
      identity.requestedLabel != null
        ? askedFor(identity.requestedLabel)
        : identity.requestedVersion != null
          ? askedForVersion(identity.requestedVersion)
          : null;
    const versionHref = skillVersionHref(identity.skillId, identity.version);
    const tracesHref =
      !identity.failed && identity.versionId && projectId
        ? buildSkillTraceLink({ projectId, versionId: identity.versionId })
        : null;
    const copyDigest = async () => {
      try {
        await navigator.clipboard.writeText(identity.digest);
        enqueueSnackbar(SKILL_CARD.digestCopied, { variant: "success" });
      } catch {
        /* clipboard unavailable: the digest stays selectable */
      }
    };
    return (
      <Box
        role="region"
        aria-label={identity.failed ? SKILL_CARD.failedTitle : SKILL_CARD.title}
        data-skill-load-card={identity.failed ? "failed" : "loaded"}
        sx={{
          mb: 1.5,
          p: 1.5,
          border: "1px solid",
          borderColor: identity.failed ? "error.main" : "divider",
          borderRadius: "6px",
          bgcolor: "background.paper",
        }}
      >
        <Typography
          variant="caption"
          sx={{
            display: "block",
            fontWeight: 600,
            mb: 1,
            color: identity.failed ? "error.main" : "text.primary",
          }}
        >
          {identity.failed ? SKILL_CARD.failedTitle : SKILL_CARD.title}
        </Typography>
        <Stack spacing={0.5}>
          <SkillCardRow
            label={identity.failed ? SKILL_CARD.nameAsReported : SKILL_CARD.name}
          >
            {identity.name || OBSERVE_SKILL_COPY.unknownSkill}
          </SkillCardRow>
          {!identity.failed && identity.version != null && (
            <SkillCardRow label={SKILL_CARD.version}>
              {versionName(identity.version)}
            </SkillCardRow>
          )}
          {!identity.failed && identity.digest && (
            <SkillCardRow label={SKILL_CARD.digest}>
              <Stack direction="row" spacing={0.5} alignItems="center">
                <Box component="span" sx={{ fontFamily: "monospace" }}>
                  {identity.digest}
                </Box>
                <IconButton
                  size="small"
                  aria-label={SKILL_CARD.copyDigest}
                  onClick={copyDigest}
                >
                  <Iconify icon="solar:copy-linear" width={11} />
                </IconButton>
              </Stack>
            </SkillCardRow>
          )}
          {asked && <SkillCardRow label={SKILL_CARD.askedFor}>{asked}</SkillCardRow>}
          {identity.via && <SkillCardRow label={SKILL_CARD.via}>{viaName(identity.via)}</SkillCardRow>}
          {!identity.failed && identity.evidence && (
            <SkillCardRow label={SKILL_CARD.evidence}>
              {ownName(EVIDENCE, identity.evidence, identity.evidence)}
            </SkillCardRow>
          )}
          {!identity.failed && yesNo(identity.cached) && (
            <SkillCardRow label={SKILL_CARD.cached}>{yesNo(identity.cached)}</SkillCardRow>
          )}
          {!identity.failed && identity.rootFile !== null && (
            <SkillCardRow label={SKILL_CARD.rootFile}>
              {identity.rootFile ? SKILL_CARD.rootFileYes : SKILL_CARD.rootFileNo}
            </SkillCardRow>
          )}
          {!identity.failed && identity.files != null && (
            <SkillCardRow label={SKILL_CARD.files}>{identity.files}</SkillCardRow>
          )}
          {!identity.failed && identity.bytes != null && (
            <SkillCardRow label={SKILL_CARD.bytes}>{identity.bytes}</SkillCardRow>
          )}
          {identity.failed && (
            <SkillCardRow label={SKILL_CARD.errorType}>
              {ownName(ERROR_TYPE_DETAIL, identity.errorType, ERROR_TYPE_DETAIL.other)}
            </SkillCardRow>
          )}
          {identity.failed && (
            <Typography variant="caption" color="text.secondary">
              {OBSERVE_SKILL_COPY.matchedByReportedName}
            </Typography>
          )}
        </Stack>
        {(versionHref || tracesHref) && (
          <Stack direction="row" spacing={2} sx={{ mt: 1, flexWrap: "wrap" }} useFlexGap>
            {versionHref && (
              <Typography
                variant="caption"
                component={RouterLink}
                to={versionHref}
                sx={{ color: "primary.main" }}
              >
                {OBSERVE_SKILL_COPY.openSkillVersion}
              </Typography>
            )}
            {tracesHref && (
              <Typography
                variant="caption"
                component={RouterLink}
                to={tracesHref}
                sx={{ color: "primary.main" }}
              >
                {OBSERVE_SKILL_COPY.allTracesThatLoaded}
              </Typography>
            )}
          </Stack>
        )}
      </Box>
    );
  }

  if (!ran.refs.length && !beforeFirstLoad) return null;
  return (
    <Box
      role="region"
      aria-label={RAN_AFTER_LOADING}
      sx={{ mb: 1.5, display: "flex", flexDirection: "column", gap: 0.5 }}
    >
      {ran.refs.length > 0 && (
        <>
          <Typography variant="caption" color="text.secondary" sx={{ fontWeight: 600 }}>
            {RAN_AFTER_LOADING}
          </Typography>
          <Stack direction="row" spacing={0.5} useFlexGap sx={{ flexWrap: "wrap" }}>
            {ran.refs.map((ref) => (
              <Chip
                key={ref.ref}
                size="small"
                label={ranAfterLoadingChip(ref)}
                sx={{ bgcolor: "background.neutral" }}
              />
            ))}
          </Stack>
          {ran.truncated && (
            <Typography variant="caption" color="text.secondary">
              {SKILL_CARD.ranAfterLoadingTruncated}
            </Typography>
          )}
        </>
      )}
      {!ran.refs.length && beforeFirstLoad && (
        <Stack direction="row" spacing={0.5} alignItems="center">
          <Box
            component="span"
            aria-hidden
            sx={{
              width: 16,
              height: 16,
              borderRadius: "50%",
              border: "1px solid",
              borderColor: "divider",
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              typography: "caption",
              color: "text.secondary",
            }}
          >
            ?
          </Box>
          <Typography variant="caption" color="text.secondary">
            {OBSERVE_SKILL_COPY.beforeFirstLoad(beforeFirstLoad)}
          </Typography>
        </Stack>
      )}
    </Box>
  );
}

SkillSpanSection.propTypes = {
  span: PropTypes.object,
  projectId: PropTypes.string,
  // Name of the first skill loaded in the trace, when this span started
  // before it (from the trace's skills read); null otherwise.
  beforeFirstLoad: PropTypes.string,
};

const SpanDetailPane = ({
  entry,
  conversationTree,
  callRecording = false,
  allSpans,
  traceStartTime,
  isRootSpan,
  traceSummary = null,
  traceTags,
  projectId,
  onClose,
  onAction,
  onSelectSpan,
  initialEvalFocus = false,
  drawerOpen = true,
  readOnly = false,
  canEdit = true,
  skillCoverage = null,
}) => {
  const [activeTab, setActiveTab] = useState("preview");
  const evalFocusSeededRef = useRef(false);
  const lastEntryIdRef = useRef(null);
  useEffect(() => {
    if (!drawerOpen) {
      evalFocusSeededRef.current = false;
      return;
    }
    if (initialEvalFocus && !evalFocusSeededRef.current) {
      evalFocusSeededRef.current = true;
      setActiveTab("evals");
    }
  }, [drawerOpen, initialEvalFocus]);
  useEffect(() => {
    const entryId = entry?.observation_span?.id || entry?.observationSpan?.id;
    if (entryId === lastEntryIdRef.current) return;
    lastEntryIdRef.current = entryId;
    if (!initialEvalFocus) setActiveTab("preview");
  }, [entry, initialEvalFocus]);
  const [searchQuery, setSearchQuery] = useState("");
  const [viewMode, setViewMode] = useState("markdown"); // "markdown" | "json" | "chat"

  // Find-in-page: highlights matches inside the preview container and
  // scrolls the active match into view.
  //
  // The raw `searchQuery` drives the <input>'s value so keystrokes land
  // immediately. Everything downstream (the hook's DOM walk + range
  // build, AttributesCard's row filter, and SmartPreview's per-card
  // passes) reads the *deferred* query so React can interrupt those
  // expensive passes when a new keystroke arrives — without that, the
  // ~1000 dev-synthetic attributes cause visible input lag.
  const deferredSearchQuery = useDeferredValue(searchQuery);
  const previewContentRef = useRef(null);
  const { matchCount, activeIndex, next, prev } = useSearchHighlight(
    previewContentRef,
    deferredSearchQuery,
  );

  const span = getSpan(entry);
  // Merge span_attributes + metadata for the Attributes table. The object stays
  // the same for a span, so the preview reads its messages once.
  const attributes = useMemo(
    () => ({
      ...(span?.metadata || {}),
      ...(span?.span_attributes || span?.eval_attributes || {}),
    }),
    [span],
  );
  const input = span?.input;
  const output = span?.output;
  const spanEvents = span?.span_events || [];

  const resolvedUsage = useMemo(
    () => resolveSpanUsageMetrics(span, { isRootSpan, traceSummary }),
    [span, isRootSpan, traceSummary],
  );

  // Build metric chips — show key properties
  const chips = useMemo(() => {
    if (!span) return [];
    const startTime = span.start_time;
    const observationType = span.observation_type;
    const model = span.model;
    const provider = span.provider;
    const latency = span.latency_ms || span.latency;
    const { totalTokens, promptTokens, completionTokens, cost } = resolvedUsage;
    const status = span.status;

    // Only include chips that have values (skip empty ones)
    const all = [
      observationType && { label: "Type", value: observationType },
      model && { label: "Model", value: model },
      provider && { label: "Provider", value: provider },
      status && { label: "Status", value: status },
      startTime && {
        label: "Start time",
        value: (() => {
          try {
            return format(new Date(startTime), "MMM d, HH:mm:ss");
          } catch {
            return String(startTime);
          }
        })(),
      },
      latency != null && {
        label: "Duration",
        value: formatLatency(latency),
      },
      totalTokens != null && {
        label: "Total tokens",
        value: formatTokenCount(totalTokens),
      },
      promptTokens != null && {
        label: "Prompt tokens",
        value: formatTokenCount(promptTokens),
      },
      completionTokens != null && {
        label: "Completion tokens",
        value: formatTokenCount(completionTokens),
      },
      cost != null && {
        label: "Cost",
        value: formatCost(cost),
      },
    ];
    return all.filter(Boolean);
  }, [span, resolvedUsage]);

  // Ties each tab to the panel it controls, unique per mounted pane.
  const tabId = useId();
  // Bumps whenever the media context changes, so the attachments below are
  // read afresh rather than reused across contexts.
  const mediaGeneration = useSyncExternalStore(
    subscribeMediaContext,
    mediaContextGeneration,
  );
  // Inline trace media (span clips) only in an open, writable trace drawer
  // that passed its span tree, for a project UUID, outside a shared link,
  // and with a media context captured.
  const traceMedia = Boolean(
    conversationTree &&
      drawerOpen &&
      !readOnly &&
      uuid.safeParse(projectId).success &&
      !window.location.pathname.startsWith("/shared/") &&
      captureMediaContext(),
  );
  // A new key for each span and media context resets the provider's state.
  const selectionKey = `${mediaGeneration}/${projectId}/${span.trace}/${span.id}`;
  const hasLogView = allSpans?.length > 0;
  const TAB_CONFIG = useMemo(() => {
    const tabs = [
      { key: "preview", label: "Preview", icon: "solar:document-text-linear" },
    ];
    if (hasLogView) {
      tabs.push({
        key: "log",
        label: "Log View",
        icon: "solar:list-linear",
      });
    }
    tabs.push(
      {
        key: "evals",
        label: "Evals",
        icon: "solar:check-circle-linear",
      },
      !readOnly && {
        key: "annotations",
        label: "Annotations",
        icon: "solar:pen-linear",
      },
      { key: "events", label: "Events", icon: "solar:bell-linear" },
    );
    return tabs.filter(Boolean);
  }, [hasLogView, readOnly]);

  if (!span) return null;

  const captureRef = !readOnly ? physicalCaptureRef(projectId, span) : null;

  return (
    <Box sx={{ display: "flex", flexDirection: "column", height: "100%" }}>
      {/* ── Span Header ────────────────────────────── */}
      <Box
        sx={{
          px: 2,
          pt: 1.5,
          pb: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="flex-start"
          flexWrap="wrap"
          columnGap={1.5}
          rowGap={1}
        >
          <Box sx={{ flex: "1 1 180px", minWidth: 0, overflow: "hidden" }}>
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.5}
              sx={{ minWidth: 0 }}
            >
              <Typography
                variant="body1"
                noWrap
                title={span.name || "unnamed"}
                sx={{
                  fontSize: 12,
                  fontWeight: 500,
                  fontFamily: "'IBM Plex Sans', sans-serif",
                  minWidth: 0,
                }}
              >
                {span.name || "unnamed"}
              </Typography>
              <IconButton
                size="small"
                aria-label="Copy span name"
                onClick={() => copyText(span.name || "")}
                sx={{ flexShrink: 0 }}
              >
                <Iconify
                  icon="solar:copy-linear"
                  width={11}
                  color="text.disabled"
                />
              </IconButton>
            </Stack>
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.25}
              sx={{ minWidth: 0 }}
            >
              <Typography
                variant="caption"
                noWrap
                title={span.id || undefined}
                sx={{
                  fontFamily: "monospace",
                  color: "text.secondary",
                  fontSize: 11,
                  minWidth: 0,
                }}
              >
                {compactSpanId(span.id)}
              </Typography>
              <IconButton
                size="small"
                aria-label="Copy span ID"
                onClick={() => copyText(span.id || "")}
                sx={{ flexShrink: 0 }}
              >
                <Iconify
                  icon="solar:copy-linear"
                  width={11}
                  color="text.disabled"
                />
              </IconButton>
            </Stack>
          </Box>

          {(captureRef || onAction) && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              useFlexGap
              sx={{
                flexShrink: 0,
                flexWrap: "wrap",
                maxWidth: "100%",
                "& > *": { flexShrink: 0 },
              }}
            >
              {/* J2: carry the exact observed identity; shared/read-only traces cannot capture. */}
              {captureRef && (
                <ContextTraceCaptureAction
                  traceRef={captureRef}
                  contextHint={contextHintFrom(span)}
                />
              )}
              {/* Actions button */}
              {onAction && (
                <Button
                  size="small"
                  variant="outlined"
                  endIcon={
                    <Iconify icon="solar:alt-arrow-down-linear" width={13} />
                  }
                  onClick={(e) => onAction("_open", e.currentTarget)}
                  sx={{
                    flexShrink: 0,
                    borderColor: "divider",
                    color: "text.primary",
                    "&:hover": { borderColor: "border.hover" },
                  }}
                >
                  Actions
                </Button>
              )}
            </Stack>
          )}
        </Stack>

        {/* Metric chips */}
        <Stack direction="row" sx={{ mt: 1, flexWrap: "wrap", gap: "4px 8px" }}>
          {chips.map((c) => (
            <MetricChip key={c.label} label={c.label} value={c.value} />
          ))}
        </Stack>

        {/* Tags — span-level, inline add/remove */}
        <InlineTagsRow
          tags={span?.tags || []}
          traceId={span?.trace}
          spanId={span?.id}
          projectId={projectId}
          readOnly={readOnly || !canEdit}
        />
      </Box>

      {/* ── Tab Bar ────────────────────────────────── */}
      <Tabs
        value={activeTab}
        onChange={(_, v) => setActiveTab(v)}
        variant="scrollable"
        scrollButtons="auto"
        allowScrollButtonsMobile
        sx={{ boxShadow: "none",
          borderBottom: "1px solid",
          borderColor: "divider",
          "& .MuiTabs-flexContainer": { gap: 0 },
          "& .MuiTab-root": {
            minWidth: "unset !important",
            marginRight: "0 !important",
            gap: "4px",
            fontFamily: "'Inter', sans-serif",
            letterSpacing: 0,
          },
          "& .MuiTabs-scrollButtons": {
            width: 24,
            "&.Mui-disabled": { opacity: 0.3 },
          },
        }}
      >
        {TAB_CONFIG.map((t) => (
          <Tab
            key={t.key}
            id={`${tabId}-${t.key}`}
            aria-controls={`${tabId}-panel`}
            value={t.key}
            icon={<Iconify icon={t.icon} width={13} />}
            iconPosition="start"
            label={t.label}
          />
        ))}
      </Tabs>

      {/* ── Tab Content ────────────────────────────── */}
      <Box
        role="tabpanel"
        id={`${tabId}-panel`}
        aria-labelledby={`${tabId}-${activeTab}`}
        sx={{
          flex: 1,
          minHeight: 0,
          ...(activeTab === "log"
            ? { display: "flex", flexDirection: "column", overflow: "hidden" }
            : { overflow: "auto" }),
          // The Preview tab's sticky search bar overlaps the top of this
          // scroll container. Reserve that space so scroll-to-match
          // (useSearchHighlight) doesn't park an active match behind it.
          scrollPaddingTop: 68,
        }}
      >
        {/* Preview Tab */}
        {activeTab === "preview" && (
          <Box sx={{ px: 2, py: 1.5 }}>
            {/* Search + Format toggle — pinned to the top of the scroll
                container so find-in-page controls stay reachable while
                the user scrolls through long content. */}
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{
                mb: 1.5,
                position: "sticky",
                top: 0,
                zIndex: 2,
                bgcolor: "background.paper",
                // Extend the background up into the parent padding so
                // nothing peeks through above the bar as it sticks.
                mx: -2,
                mt: -1.5,
                px: 2,
                py: 1.5,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 0.75,
                  px: 1.25,
                  py: 0.5,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "4px",
                  bgcolor: "background.paper",
                  flex: 1,
                }}
              >
                <Iconify
                  icon="solar:magnifier-linear"
                  width={13}
                  color="text.disabled"
                />
                <Box
                  component="input"
                  placeholder="Search"
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && matchCount > 0) {
                      e.preventDefault();
                      if (e.shiftKey) prev();
                      else next();
                    }
                  }}
                  sx={{
                    border: "none",
                    outline: "none",
                    flex: 1,
                    fontSize: 11,
                    color: "text.primary",
                    bgcolor: "transparent",
                    "&::placeholder": { color: "text.disabled" },
                  }}
                />
                {searchQuery && (
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={0.25}
                    sx={{ flexShrink: 0 }}
                  >
                    <Typography
                      variant="caption"
                      sx={{
                        fontSize: 11,
                        color: matchCount ? "text.secondary" : "text.disabled",
                        minWidth: 42,
                        textAlign: "right",
                        fontVariantNumeric: "tabular-nums",
                      }}
                    >
                      {matchCount
                        ? `${activeIndex + 1} of ${matchCount}`
                        : "No matches"}
                    </Typography>
                    <IconButton
                      size="small"
                      disabled={!matchCount}
                      onClick={prev}
                      aria-label="Previous match"
                    >
                      <Iconify icon="solar:alt-arrow-up-linear" width={13} />
                    </IconButton>
                    <IconButton
                      size="small"
                      disabled={!matchCount}
                      onClick={next}
                      aria-label="Next match"
                    >
                      <Iconify icon="solar:alt-arrow-down-linear" width={13} />
                    </IconButton>
                  </Stack>
                )}
              </Box>
              <FormatToggle
                value={viewMode}
                onChange={setViewMode}
                modes={
                  isOpenAIMessages(input)
                    ? ["chat", "markdown", "json"]
                    : ["markdown", "json"]
                }
              />
            </Stack>

            <SkillSpanSection
              span={span}
              projectId={projectId}
              beforeFirstLoad={
                skillCoverage?.spanIdsBeforeFirstLoad?.includes?.(span?.id)
                  ? skillCoverage.firstSkillName || null
                  : null
              }
            />
            {/* Reads only the authorized attachment projection, which is
                absent while the feature is off, so existing traces render
                as before. Chat messages show their own images; whatever is
                left is listed after the preview. */}
            <SpanAttachmentsProvider
              projectId={projectId}
              span={span}
              key={selectionKey}
              traceMedia={traceMedia}
              callRecording={callRecording}
              enabled={
                !readOnly && drawerOpen && (!conversationTree || traceMedia)
              }
            >
              <Box ref={previewContentRef}>
                <SmartPreview
                  span={span}
                  input={input}
                  output={output}
                  attributes={attributes}
                  viewMode={viewMode}
                  searchQuery={deferredSearchQuery}
                  ContentCard={ContentCard}
                  AttributesCard={AttributesCard}
                  JsonPreviewBlock={JsonPreviewBlock}
                  drawerOpen={drawerOpen}
                  displayUsage={resolvedUsage}
                />
                {!readOnly && (
                  <SpanAttachments
                    projectId={projectId}
                    span={span}
                    allSpans={allSpans}
                    isRootSpan={isRootSpan}
                    traceStartTime={traceStartTime}
                    onSelectSpan={onSelectSpan}
                  />
                )}
              </Box>
            </SpanAttachmentsProvider>
          </Box>
        )}

        {/* Log View Tab — only for root span */}
        {activeTab === "log" && (
          <LogViewTable
            allSpans={allSpans}
            traceStartTime={traceStartTime}
            drawerOpen={drawerOpen}
          />
        )}

        {/* Evals Tab — this span + child span evals. Rendered via the
            shared EvalsTabView component so the trace drawer and the
            voice drawer use the same eval UI. */}
        {activeTab === "evals" && (
          <>
            {entry?.eval_rollup && (
              <EvalRollupBreakdown
                rollup={entry.eval_rollup}
                onSelectSpan={onSelectSpan}
              />
            )}
            <EvalsTabView
            evals={collectAllEvalsFromEntry(entry)}
            onSelectSpan={onSelectSpan}
            emptyMessage="No evaluations for this span or its children"
            showErrorLocalization={!readOnly}
            showFixWithFalcon={!readOnly}
            addEvalsAction={
              readOnly ? null : (
                <AddEvalsButton projectId={projectId} span={span} />
              )
            }
            onFixWithFalcon={({ level, ev, failingEvals, allEvals }) => {
              const traceId = span?.trace;
              if (level === "eval" && ev) {
                openFixWithFalcon({
                  level: "eval",
                  context: {
                    trace_id: traceId,
                    span_id: ev.spanId || ev.observation_span_id || span?.id,
                    eval_log_id: ev.eval_log_id || ev.cell_id || ev.log_id,
                    custom_eval_config_id:
                      ev.custom_eval_config_id || ev.eval_config_id,
                    eval_name: ev.eval_name,
                    score: ev.score,
                    explanation: ev.explanation || ev.eval_explanation,
                    span_name: ev.spanName,
                    project_id: projectId,
                  },
                });
                return;
              }
              // Span-level or trace-level — include pass/fail summary so
              // Falcon can gate (no fabricated failures when everything passes).
              const total = (allEvals || []).length;
              const passCount = (allEvals || []).filter(
                (e) => e.score != null && e.score >= 50,
              ).length;
              openFixWithFalcon({
                level: isRootSpan ? "trace" : "span",
                context: {
                  trace_id: traceId,
                  span_id: isRootSpan ? undefined : span?.id,
                  span_name: isRootSpan ? undefined : span?.name,
                  evals_summary: `${passCount}/${total} passed`,
                  failing_evals: (failingEvals || []).map((e) => ({
                    name: e.eval_name,
                    score: e.score,
                  })),
                  project_id: projectId,
                },
              });
            }}
            />
          </>
        )}

        {/* Annotations Tab */}
        {activeTab === "annotations" && !readOnly && (
          <AnnotationsTabContent
            spanId={span?.id}
            traceId={span?.trace}
            isRootSpan={isRootSpan}
            projectId={projectId}
            onAction={onAction}
            canEdit={canEdit}
          />
        )}

        {/* Events Tab */}
        {activeTab === "events" && (
          <Box sx={{ p: 2 }}>
            {spanEvents?.length > 0 ? (
              <Stack spacing={1.5}>
                {spanEvents.map((evt, i) => (
                  <EventCard key={i} event={evt} />
                ))}
              </Stack>
            ) : (
              <Box sx={{ textAlign: "center", py: 4, color: "text.secondary" }}>
                <Iconify
                  icon="solar:bolt-linear"
                  width={29}
                  sx={{ mb: 1, opacity: 0.4 }}
                />
                <Typography variant="body2" fontSize={11}>
                  No events recorded
                </Typography>
              </Box>
            )}
          </Box>
        )}
      </Box>
    </Box>
  );
};

/* ── deepMatch — recursive search through nested values ── */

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

/* ── AttrValueCell — renders a value with expand/collapse ── */

const AttrValueCell = ({
  value,
  expanded,
  onToggle,
  searchQuery: _sq,
  path,
  // The full attribute path from the top-level key down to this value.
  parts = [path],
  spanId,
  traceId,
  audioCache,
}) => {
  const clips = useSpanClips();
  const matches = clips?.paths.get(JSON.stringify(parts));
  // A value that names an attachment is plain text, never a media element;
  // clips placed at this path play beside it.
  if (matches || reservedClipValue(parts, value))
    return (
      <Box sx={{ overflowWrap: "anywhere" }}>
        <Typography variant="caption">
          {typeof value === "string" ? value : JSON.stringify(value)}
        </Typography>
        {matches?.map((item) => (
          <ClipControl
            key={item.reference.occurrence_id}
            label={parts.join(".")}
            item={item}
          />
        ))}
      </Box>
    );
  if (value === null || value === undefined) {
    return (
      <Typography variant="caption" color="text.disabled" sx={{ fontSize: 11 }}>
        null
      </Typography>
    );
  }

  if (typeof value === "string" && value) {
    if (parseMediaRef(value)) {
      return <MediaReference token={value} />;
    }
    if (path) {
      if (isImageAttrPath(path)) {
        return <ImageCard image={value} />;
      }
      if (isAudioAttrPath(path)) {
        return (
          <AudioCellRenderer
            value={value}
            cacheKey={`${traceId}-${spanId}::${path}`}
            getWaveSurferInstance={audioCache?.getWaveSurferInstance}
            storeWaveSurferInstance={audioCache?.storeWaveSurferInstance}
            updateWaveSurferInstance={audioCache?.updateWaveSurferInstance}
            editable={false}
          />
        );
      }
    }
  }

  const isObj = typeof value === "object" && !Array.isArray(value);
  const isArr = Array.isArray(value);

  if (isObj || isArr) {
    const count = isArr ? value.length : Object.keys(value).length;
    if (count === 0) {
      return (
        <Typography
          variant="caption"
          color="text.disabled"
          sx={{ fontSize: 11 }}
        >
          empty {isArr ? "array" : "object"}
        </Typography>
      );
    }
    return (
      <Box>
        <Box
          component="button"
          type="button"
          aria-expanded={!!expanded}
          onClick={(e) => {
            // The row around it toggles too; handle the click once.
            e.stopPropagation();
            onToggle();
          }}
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            bgcolor: "transparent",
            border: 0,
            p: 0,
            cursor: "pointer",
            "&:hover": { opacity: 0.7 },
          }}
        >
          <Iconify
            icon={
              expanded
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={11}
            sx={{ color: "text.disabled" }}
          />
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ fontSize: 11 }}
          >
            {count} items
          </Typography>
        </Box>
        {expanded && (
          <Box
            sx={{
              ml: 1,
              mt: 0.25,
              borderLeft: "1px solid",
              borderColor: "divider",
              pl: 1,
            }}
          >
            {(isArr
              ? value.map((v, i) => [String(i), v])
              : Object.entries(value)
            ).map(([k, v]) => (
              <AttrNestedRow
                key={k}
                path={k}
                parts={[...parts, k]}
                value={v}
                spanId={spanId}
                traceId={traceId}
                audioCache={audioCache}
              />
            ))}
          </Box>
        )}
      </Box>
    );
  }

  // Primitive value — highlight search matches
  const embeddedMedia =
    typeof value === "string" ? extractMediaRefs(value) : [];
  const displayValue =
    embeddedMedia.length > 0 ? formatMediaRefsForSummary(value) : value;
  const display =
    typeof displayValue === "string"
      ? `"${displayValue}"`
      : String(displayValue);
  const sq = (_sq || "").trim().toLowerCase();
  const shouldHighlight = sq && display.toLowerCase().includes(sq);

  const textNode = (
    <Typography
      variant="caption"
      sx={{
        fontSize: 11,
        color: typeof value === "string" ? "syntax.string" : "text.primary",
        wordBreak: "break-all",
      }}
    >
      {shouldHighlight ? <Highlight text={display} query={sq} /> : display}
    </Typography>
  );

  if (embeddedMedia.length === 0) {
    return textNode;
  }

  return (
    <Stack spacing={0.75}>
      {textNode}
      <MediaReferenceList tokens={embeddedMedia} />
    </Stack>
  );
};

AttrValueCell.propTypes = {
  parts: PropTypes.array,
  value: PropTypes.any,
  expanded: PropTypes.bool,
  onToggle: PropTypes.func,
  searchQuery: PropTypes.string,
  path: PropTypes.string,
  spanId: PropTypes.string,
  traceId: PropTypes.string,
  audioCache: PropTypes.object,
};

/* ── AttrNestedRow — recursive nested row ── */

const AttrNestedRow = ({ path, parts, value, spanId, traceId, audioCache }) => {
  const [open, setOpen] = useState(false);
  const isComplex = value !== null && typeof value === "object";

  return (
    <Box sx={{ py: 0.15 }}>
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          gap: 0.5,
          cursor: isComplex ? "pointer" : "default",
          "&:hover": isComplex
            ? { bgcolor: "action.hover", borderRadius: "4px" }
            : {},
          px: 0.25,
          py: 0.1,
        }}
        onClick={(e) => {
          if (!isComplex) return;
          e.stopPropagation();
          setOpen(!open);
        }}
      >
        <Typography
          variant="caption"
          fontWeight={500}
          sx={{
            fontSize: 11,
            minWidth: 60,
            flexShrink: 0,
            color: "text.secondary",
          }}
        >
          {path}
        </Typography>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <AttrValueCell
            value={value}
            expanded={open}
            onToggle={() => setOpen(!open)}
            path={path}
            parts={parts}
            spanId={spanId}
            traceId={traceId}
            audioCache={audioCache}
          />
        </Box>
      </Box>
    </Box>
  );
};

AttrNestedRow.propTypes = {
  parts: PropTypes.array,
  path: PropTypes.string,
  value: PropTypes.any,
  spanId: PropTypes.string,
  traceId: PropTypes.string,
  audioCache: PropTypes.object,
};

/* ── AttributesCard — searchable Path | Value table ───── */

const AttributesCard = ({
  attributes,
  searchQuery,
  hideInlineSearch = false,
  spanId,
  traceId,
  drawerOpen = true,
}) => {
  const [expanded, setExpanded] = useState(true);
  const [attrSearch, setAttrSearch] = useState("");
  const [expandedKeys, setExpandedKeys] = useState({});

  const {
    getWaveSurferInstance,
    storeWaveSurferInstance,
    updateWaveSurferInstance,
    clearWaveSurferCache,
  } = useWavesurferCache();

  // Drawer uses variant="persistent" and the card is reused across span/trace
  // navigation, so unmount cleanup never fires — re-run on each dep change to
  // destroy stale wavesurfer instances.
  useEffect(() => {
    return () => {
      clearWaveSurferCache();
    };
  }, [drawerOpen, traceId, spanId, clearWaveSurferCache]);

  const audioCache = useMemo(
    () => ({
      getWaveSurferInstance,
      storeWaveSurferInstance,
      updateWaveSurferInstance,
    }),
    [getWaveSurferInstance, storeWaveSurferInstance, updateWaveSurferInstance],
  );

  // Parse attributes if string
  const parsed = useMemo(() => {
    if (!attributes) return {};
    if (typeof attributes === "string") {
      try {
        return JSON.parse(attributes);
      } catch {
        return {};
      }
    }
    return attributes;
  }, [attributes]);

  // Span clips placed by the attachments provider, when one is above.
  const clips = useSpanClips();
  const allEntries = Object.entries(parsed);

  // Filter by search. When inline search is hidden the parent owns the
  // query; otherwise prefer the inline input, falling back to the parent.
  const query = (
    hideInlineSearch ? searchQuery || "" : attrSearch || searchQuery || ""
  )
    .trim()
    .toLowerCase();
  const filteredEntries = query
    ? allEntries.filter(
        ([key, val]) =>
          key.toLowerCase().includes(query) || deepMatch(val, query),
      )
    : allEntries;

  const toggleKey = useCallback((key) => {
    setExpandedKeys((prev) => ({ ...prev, [key]: !prev[key] }));
  }, []);

  return (
    <SingleImageViewerProvider>
      <AudioPlaybackProvider>
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "4px",
            bgcolor: "background.paper",
            overflow: "hidden",
          }}
        >
          {/* Header — excluded from find-in-page */}
          <Stack
            data-search-skip="true"
            direction="row"
            alignItems="center"
            sx={{ px: 1.5, py: 0.75, cursor: "pointer" }}
            onClick={() => setExpanded((p) => !p)}
          >
            <Typography
              variant="body2"
              sx={{
                fontSize: 12,
                fontWeight: 500,
                fontFamily: "'IBM Plex Sans', sans-serif",
                flex: 1,
              }}
            >
              Attributes
            </Typography>
            <IconButton
              size="small"
              onClick={(e) => {
                e.stopPropagation();
                copyText(JSON.stringify(parsed, null, 2));
              }}
            >
              <Iconify
                icon="solar:copy-linear"
                width={13}
                color="text.disabled"
              />
            </IconButton>
            <IconButton
              size="small"
              aria-label="Toggle attributes"
              aria-expanded={expanded}
              onClick={(e) => {
                // The header row toggles too; handle the click once.
                e.stopPropagation();
                setExpanded((x) => !x);
              }}
            >
              <Iconify
                icon={
                  expanded
                    ? "solar:alt-arrow-up-linear"
                    : "solar:alt-arrow-down-linear"
                }
                width={14}
              />
            </IconButton>
          </Stack>

          {/* Collapsing unmounts the rows at once, inline players included. */}
          <Collapse in={expanded} unmountOnExit timeout={0}>
            {/* Search within attributes — hidden when parent owns the query */}
            {!hideInlineSearch && (
              <Box sx={{ px: 1.5, pb: 0.75 }}>
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 0.5,
                    px: 1,
                    py: 0.25,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: "4px",
                    bgcolor: "background.default",
                  }}
                >
                  <Iconify
                    icon="solar:magnifier-linear"
                    width={11}
                    color="text.disabled"
                  />
                  <Box
                    component="input"
                    placeholder="Search attributes..."
                    value={attrSearch}
                    onChange={(e) => setAttrSearch(e.target.value)}
                    sx={{
                      border: "none",
                      outline: "none",
                      flex: 1,
                      fontSize: 11,
                      color: "text.primary",
                      bgcolor: "transparent",
                      py: 0.15,
                      "&::placeholder": { color: "text.disabled" },
                    }}
                  />
                </Box>
              </Box>
            )}

            <Box
              sx={{
                mx: 1.5,
                mb: 1.5,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "4px",
                overflow: "hidden",
              }}
            >
              {/* Table header — excluded from find-in-page */}
              <Box
                data-search-skip="true"
                sx={{
                  display: "flex",
                  px: 1.5,
                  py: 0.5,
                  bgcolor: "background.default",
                  borderBottom: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Typography
                  variant="caption"
                  sx={{
                    fontWeight: 600,
                    fontSize: 11,
                    width: "40%",
                    flexShrink: 0,
                  }}
                >
                  Path
                </Typography>
                <Typography
                  variant="caption"
                  sx={{ fontWeight: 600, fontSize: 11, flex: 1 }}
                >
                  Value
                </Typography>
              </Box>

              {/* Rows */}
              <Box sx={{ maxHeight: 350, overflowY: "auto" }}>
                {/* Turn recordings no attribute names: one row each. */}
                {(!query || "turn audio".includes(query)) &&
                  clips?.fallback.map((item, i) => (
                    <Stack
                      key={item.reference.occurrence_id}
                      direction="row"
                      sx={{ px: 1.5, py: 0.5 }}
                    >
                      <Typography variant="caption" sx={{ width: "40%" }}>
                        Turn audio
                      </Typography>
                      <ClipControl item={item} label={`Turn audio ${i + 1}`} />
                    </Stack>
                  ))}
                {filteredEntries.length === 0 &&
                !(
                  clips?.fallback.length &&
                  (!query || "turn audio".includes(query))
                ) ? (
                  <Typography
                    variant="caption"
                    color="text.disabled"
                    sx={{ p: 1.5, display: "block", textAlign: "center" }}
                  >
                    {query ? "No matching attributes" : "No attributes"}
                  </Typography>
                ) : (
                  filteredEntries.map(([key, val]) => {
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

                    return (
                      <Box
                        key={key}
                        sx={{
                          display: "flex",
                          alignItems: "flex-start",
                          px: 1.5,
                          py: 0.5,
                          borderBottom: "1px solid",
                          borderColor: "divider",
                          "&:last-child": { borderBottom: "none" },
                          "&:hover": { bgcolor: "action.hover" },
                        }}
                      >
                        <Typography
                          variant="caption"
                          fontWeight={500}
                          noWrap
                          sx={{
                            width: "40%",
                            flexShrink: 0,
                            pt: 0.15,
                            fontSize: 11,
                            color: "text.secondary",
                          }}
                        >
                          {query && key.toLowerCase().includes(query) ? (
                            <Highlight text={key} query={query} />
                          ) : (
                            key
                          )}
                        </Typography>
                        <Box sx={{ flex: 1, minWidth: 0, overflow: "hidden" }}>
                          {isEmpty ? (
                            <Typography
                              variant="caption"
                              color="text.disabled"
                              sx={{ fontSize: 11 }}
                            >
                              {isObj || isArr
                                ? `empty ${isArr ? "array" : "object"}`
                                : "—"}
                            </Typography>
                          ) : (
                            <AttrValueCell
                              value={val}
                              expanded={expandedKeys[key]}
                              onToggle={() => toggleKey(key)}
                              searchQuery={query}
                              path={key}
                              spanId={spanId}
                              traceId={traceId}
                              audioCache={audioCache}
                            />
                          )}
                        </Box>
                      </Box>
                    );
                  })
                )}
              </Box>
            </Box>
          </Collapse>
        </Box>
      </AudioPlaybackProvider>
    </SingleImageViewerProvider>
  );
};

AttributesCard.propTypes = {
  attributes: PropTypes.object,
  searchQuery: PropTypes.string,
  hideInlineSearch: PropTypes.bool,
  spanId: PropTypes.string,
  traceId: PropTypes.string,
  drawerOpen: PropTypes.bool,
};

SpanDetailPane.propTypes = {
  // The trace's whole span tree; set only by the trace drawer.
  conversationTree: PropTypes.array,
  // The trace is a call recorded as an attachment, which the Conversation
  // view plays; the span's own attachment list leaves it out.
  callRecording: PropTypes.bool,
  entry: PropTypes.shape({
    observation_span: PropTypes.object,
    observationSpan: PropTypes.object,
    eval_scores: PropTypes.array,
    evalScores: PropTypes.array,
    eval_rollup: PropTypes.object,
    annotations: PropTypes.array,
  }),
  allSpans: PropTypes.array,
  traceStartTime: PropTypes.any,
  isRootSpan: PropTypes.bool,
  traceSummary: PropTypes.object,
  traceTags: PropTypes.array,
  projectId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onAction: PropTypes.func,
  onSelectSpan: PropTypes.func,
  initialEvalFocus: PropTypes.bool,
  drawerOpen: PropTypes.bool,
  readOnly: PropTypes.bool,
  canEdit: PropTypes.bool,
  // From the trace's skills read (SKILL-TRACES §6.6 endpoint 7): the ids of
  // spans that started before the first load, and that skill's name.
  skillCoverage: PropTypes.shape({
    spanIdsBeforeFirstLoad: PropTypes.array,
    firstSkillName: PropTypes.string,
  }),
};

export { ContentCard, JsonPreviewBlock, collapseLargeNodes };
export default React.memo(SpanDetailPane);
