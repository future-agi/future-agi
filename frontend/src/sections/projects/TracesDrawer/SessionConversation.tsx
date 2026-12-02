import {
  Fragment,
  memo,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type ComponentType,
  type KeyboardEvent,
  type Ref,
} from "react";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";
import type { SxProps, Theme } from "@mui/material/styles";
import { useForkRef } from "@mui/material/utils";
import { LoadingButton } from "@mui/lab";

import ContentSkeleton from "src/components/content-skeleton";
import EmptyStateJs from "src/components/empty-state";
import ErrorStateJs from "src/components/error-state";
import FormSearchFieldJs from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import TraceDetailDrawerV2Js from "src/components/traceDetail/TraceDetailDrawerV2";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import CellMarkdownJs from "src/sections/common/CellMarkdown";
import { formatMs, formatStartTimeByRequiredFormat } from "src/utils/utils";

import SessionTimeline from "./SessionTimeline";
import SessionToolCalls from "./SessionToolCalls";
import {
  buildConversation,
  buildTimeline,
  searchTurns,
  type ConversationTurn,
  type SessionTraceRow,
} from "./sessionModel";
import {
  MAX_LOADED_TRACES,
  highlightSegments,
  type HighlightRange,
} from "./sessionView";
import { useTraceDrawerStore as useTraceDrawerStoreJs } from "./useTraceDrawerStore";

export interface SessionConversationProps {
  // TracesDrawer's flattened pages, in response (start-time) order.
  traces: SessionTraceRow[];
  // The first page is loading and nothing is shown yet.
  loading: boolean;
  isFetchingNextPage: boolean;
  // More pages exist and may be read (gated by TracesDrawer).
  hasNextPage: boolean;
  loadingAll: boolean;
  // Fetches the remaining pages, up to MAX_LOADED_TRACES.
  onLoadAll: () => void;
  // A page failed to load (gated by TracesDrawer).
  error: boolean;
  onRetry: () => void;
  // Kept for parity with SessionHistory; the parent keys this component on it.
  activeSessionId: string | null | undefined;
  projectId: string | undefined;
  // useScrollEnd's ref; forked onto the scrolling stream.
  scrollRef: Ref<HTMLDivElement>;
}

// The JS components below, typed for what this view passes them.
const CellMarkdown = CellMarkdownJs as unknown as ComponentType<{
  text: string;
  fontSize?: number;
  spacing?: number;
}>;
const EmptyState = EmptyStateJs as unknown as ComponentType<{
  icon?: string;
  title: string;
  description?: string;
}>;
const ErrorState = ErrorStateJs as unknown as ComponentType<{
  title: string;
  detail?: string;
  onRetry?: () => void;
}>;
const FormSearchField = FormSearchFieldJs as unknown as ComponentType<{
  searchQuery: string;
  onChange: (event: ChangeEvent<HTMLInputElement>) => void;
  onKeyDown?: (event: KeyboardEvent<HTMLDivElement>) => void;
  placeholder?: string;
  inputProps?: Record<string, string>;
  sx?: SxProps<Theme>;
}>;
const TraceDetailDrawerV2 = TraceDetailDrawerV2Js as unknown as ComponentType<{
  traceId: string;
  open: boolean;
  onClose: () => void;
  projectId?: string;
  hasPrev?: boolean;
  hasNext?: boolean;
}>;
const useTraceDrawerStore = useTraceDrawerStoreJs as unknown as () => {
  viewType: string;
};

interface TraceDetailProject {
  trace?: { project?: string | null } | null;
}

// Roles are neutral: a label and an icon, never a per-role colour.
const ROLE_META: Record<ConversationTurn["role"], { label: string; icon: string }> =
  {
    user: { label: "User", icon: "solar:user-linear" },
    agent: { label: "Agent", icon: "solar:cpu-bolt-linear" },
  };

// Shared so a turn without matches keeps the same props between renders.
const NO_RANGES: HighlightRange[] = [];

const plainTextSx: SxProps<Theme> = {
  typography: "s1",
  color: "text.primary",
  whiteSpace: "pre-wrap",
  overflowWrap: "anywhere",
};

const metaSx: SxProps<Theme> = { typography: "s3", color: "text.secondary" };

// Search marks use the accent's subtle fill (accent.subtle, which the token
// build maps to secondary.lighter); the current one adds the accent border.
const markSx = {
  bgcolor: "secondary.lighter",
  color: "inherit",
  borderRadius: "2px",
};
const activeMarkSx: SxProps<Theme> = {
  ...markSx,
  outline: (t: Theme) => `1px solid ${t.palette.secondary.light}`,
};

function matchCount(count: number): string {
  return `${count} ${count === 1 ? "match" : "matches"}`;
}

function loadedTraces(count: number): string {
  return `${count} loaded trace${count === 1 ? "" : "s"}`;
}

interface SearchIndex {
  total: number;
  // Highlight ranges per turn position, with global match indexes.
  rangesByTurn: HighlightRange[][];
}

// Matches per turn, numbered across the session in reading order. Each turn is
// searched on its own, by position, so two turns that share a key (a trace that
// appears on two pages) never receive each other's ranges.
function indexMatches(turns: ConversationTurn[], query: string): SearchIndex {
  const rangesByTurn: HighlightRange[][] = [];
  if (!query.trim()) {
    return { total: 0, rangesByTurn: turns.map(() => NO_RANGES) };
  }
  let total = 0;
  for (const turn of turns) {
    const found = searchTurns([turn], query);
    if (found.length === 0) {
      rangesByTurn.push(NO_RANGES);
      continue;
    }
    rangesByTurn.push(
      found.map((match) => {
        const index = total;
        total += 1;
        return { start: match.start, end: match.end, index };
      }),
    );
  }
  return { total, rangesByTurn };
}

interface TurnRowProps {
  turn: ConversationTurn;
  ranges: HighlightRange[];
  // A search is active: the turn renders as plain text with its marks.
  searching: boolean;
  // The current match's global index, only when it is in this turn.
  activeIndex: number | null;
  markdown: boolean;
}

// One message. Memoised: a long session holds hundreds of markdown turns, and
// selecting a trace or stepping through matches must not re-parse them all.
const TurnRow = memo(function TurnRow({
  turn,
  ranges,
  searching,
  activeIndex,
  markdown,
}: TurnRowProps) {
  const role = ROLE_META[turn.role];

  let body;
  if (searching) {
    body = (
      <Typography component="div" sx={plainTextSx}>
        {highlightSegments(turn.text, ranges).map((segment, i) =>
          segment.matchIndex === null ? (
            <Fragment key={`t${i}`}>{segment.text}</Fragment>
          ) : (
            <Box
              key={`m${segment.matchIndex}`}
              component="mark"
              data-testid="session-search-match"
              data-match-index={segment.matchIndex}
              data-active={segment.matchIndex === activeIndex ? "true" : "false"}
              sx={segment.matchIndex === activeIndex ? activeMarkSx : markSx}
            >
              {segment.text}
            </Box>
          ),
        )}
      </Typography>
    );
  } else if (markdown) {
    body = <CellMarkdown spacing={0} fontSize={12} text={turn.text} />;
  } else {
    body = (
      <Typography component="div" sx={plainTextSx}>
        {turn.text}
      </Typography>
    );
  }

  return (
    <Box
      data-testid="session-turn"
      data-role={turn.role}
      data-turn-key={turn.key}
      sx={{
        minWidth: 0,
        px: 1.5,
        py: 1,
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
      }}
    >
      <Stack direction="row" alignItems="center" spacing={0.75} sx={{ mb: 0.5 }}>
        <Iconify
          icon={role.icon}
          width={16}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Typography
          data-testid="session-turn-label"
          sx={{
            typography: "s1",
            fontWeight: "fontWeightMedium",
            color: "text.primary",
          }}
        >
          {role.label}
        </Typography>
      </Stack>
      {body}
    </Box>
  );
});

// A session's traces read as one conversation: a search bar, a timeline of
// the traces, and a stream of each trace's turns and tool calls.
export default function SessionConversation({
  traces,
  loading,
  isFetchingNextPage,
  hasNextPage,
  loadingAll,
  onLoadAll,
  error,
  onRetry,
  projectId,
  scrollRef,
}: SessionConversationProps) {
  const { viewType } = useTraceDrawerStore();
  const streamNodeRef = useRef<HTMLDivElement | null>(null);
  const streamRef = useForkRef(scrollRef, streamNodeRef);
  const sectionRefs = useRef(new Map<string, HTMLElement>());

  const turns = useMemo(() => buildConversation(traces), [traces]);
  const timeline = useMemo(() => buildTimeline(traces), [traces]);

  // Turn positions per trace row, so each section lists its own turns.
  const turnsByTrace = useMemo(() => {
    const map = new Map<number, number[]>();
    turns.forEach((turn, position) => {
      const list = map.get(turn.traceIndex);
      if (list) list.push(position);
      else map.set(turn.traceIndex, [position]);
    });
    return map;
  }, [turns]);

  const [query, setQuery] = useState("");
  const [activeMatch, setActiveMatch] = useState<number | null>(null);
  const [selectedTraceId, setSelectedTraceId] = useState<string | null>(null);
  // The traceId stays after close so the drawer keeps its content while it
  // animates out.
  const [openTrace, setOpenTrace] = useState<{
    traceId: string;
    open: boolean;
  } | null>(null);

  const search = useMemo(() => indexMatches(turns, query), [turns, query]);
  const searching = query.trim() !== "";
  const total = search.total;
  // Clamped while rendering: more pages can arrive while a match is active.
  const current =
    activeMatch === null || total === 0
      ? null
      : Math.min(activeMatch, total - 1);

  // The project the opened trace belongs to, when the route does not say.
  const { data: openedDetail } = useGetTraceDetail(
    openTrace?.open ? openTrace.traceId : null,
    { projectId },
  );
  const drawerProjectId =
    projectId ||
    (openedDetail as TraceDetailProject | undefined)?.trace?.project ||
    undefined;

  const handleQueryChange = (event: ChangeEvent<HTMLInputElement>) => {
    setQuery(event.target.value);
    setActiveMatch(null);
  };

  const stepMatch = (direction: 1 | -1) => {
    if (total === 0) return;
    let next: number;
    if (current === null) next = direction === 1 ? 0 : total - 1;
    else next = (current + direction + total) % total;
    // Stepping moves the current match only; selection comes from the timeline.
    setActiveMatch(next);
    // Every mark is already rendered; only its data-active flag changes.
    streamNodeRef.current
      ?.querySelector<HTMLElement>(`[data-match-index="${next}"]`)
      ?.scrollIntoView({ block: "center" });
  };

  const handleSearchKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
    event.preventDefault();
    stepMatch(event.shiftKey ? -1 : 1);
  };

  const selectTrace = (traceId: string) => {
    setSelectedTraceId(traceId);
    sectionRefs.current
      .get(traceId)
      ?.scrollIntoView({ block: "start", behavior: "smooth" });
  };

  const registerSection = (traceId: string) => (node: HTMLElement | null) => {
    if (node) sectionRefs.current.set(traceId, node);
    else sectionRefs.current.delete(traceId);
  };

  let countText = "";
  if (searching) {
    if (total === 0) countText = "No matches";
    else if (current === null) countText = matchCount(total);
    else countText = `${current + 1} of ${total}`;
  }

  const hasTraces = traces.length > 0;
  const markdown = viewType !== "raw";

  let content;
  if (loading && !hasTraces) {
    content = (
      <ContentSkeleton
        variant="panel"
        label="Loading session"
        data-testid="session-conversation-loading"
      />
    );
  } else if (error && !hasTraces) {
    content = (
      <Box data-testid="session-conversation-error">
        <ErrorState
          title="Couldn't load this session"
          detail="Retry, or reopen the session."
          onRetry={onRetry}
        />
      </Box>
    );
  } else if (!hasTraces) {
    content = (
      <Box data-testid="session-conversation-empty">
        <EmptyState
          icon="solar:chat-round-line-linear"
          title="No traces in this session"
          description="Traces sent with this session.id appear here."
        />
      </Box>
    );
  } else {
    content = (
      <>
        {traces.map((row, traceIndex) => {
          const selected = row.trace_id === selectedTraceId;
          const positions = turnsByTrace.get(traceIndex) ?? [];
          const startText = formatStartTimeByRequiredFormat(
            row.system_metrics?.start_time,
            "dd/MM/yyyy - HH:mm:ss",
          );
          const latencyMs = row.system_metrics?.total_latency_ms;
          return (
            <Box
              // Pages only append, so a row keeps its position.
              key={`${traceIndex}:${row.trace_id}`}
              ref={registerSection(row.trace_id)}
              component="section"
              aria-label={`Trace ${traceIndex + 1}`}
              aria-current={selected ? "true" : undefined}
              data-testid="session-trace"
              data-trace-id={row.trace_id}
              data-trace-index={traceIndex}
              data-selected={selected ? "true" : "false"}
            >
              <Stack
                direction="row"
                alignItems="center"
                flexWrap="wrap"
                sx={{
                  columnGap: 1.5,
                  rowGap: 0.5,
                  px: 1.5,
                  py: 0.75,
                  borderTop: traceIndex === 0 ? 0 : 1,
                  borderColor: "divider",
                  bgcolor: selected ? "action.selected" : "transparent",
                }}
              >
                <Typography
                  sx={{
                    typography: "s1",
                    fontWeight: "fontWeightMedium",
                    color: "text.primary",
                  }}
                >
                  {`Trace ${traceIndex + 1}`}
                </Typography>
                <Typography
                  data-testid="session-trace-id"
                  sx={{
                    typography: "s3",
                    fontFamily: "monospace",
                    color: "text.secondary",
                    minWidth: 0,
                    overflowWrap: "anywhere",
                  }}
                >
                  {row.trace_id}
                </Typography>
                {startText && <Typography sx={metaSx}>{startText}</Typography>}
                {typeof latencyMs === "number" && (
                  <Typography sx={metaSx}>{formatMs(latencyMs)}</Typography>
                )}
                <Box sx={{ flex: 1 }} />
                <Button
                  variant="text"
                  color="inherit"
                  size="small"
                  startIcon={
                    <Iconify icon="solar:arrow-right-up-linear" width={16} />
                  }
                  onClick={() =>
                    setOpenTrace({ traceId: row.trace_id, open: true })
                  }
                  data-testid="session-open-trace"
                >
                  Open trace
                </Button>
              </Stack>
              <Stack spacing={1} sx={{ px: 1.5, pt: 0.5, pb: 1 }}>
                {positions.length === 0 ? (
                  <Typography
                    data-testid="session-trace-empty"
                    sx={{ typography: "s1", color: "text.secondary" }}
                  >
                    No messages in this trace
                  </Typography>
                ) : (
                  positions.map((position) => {
                    const turn = turns[position];
                    const ranges = search.rangesByTurn[position] ?? NO_RANGES;
                    const activeIndex =
                      current !== null &&
                      ranges.length > 0 &&
                      current >= ranges[0].index &&
                      current <= ranges[ranges.length - 1].index
                        ? current
                        : null;
                    return (
                      <TurnRow
                        key={`${position}:${turn.key}`}
                        turn={turn}
                        ranges={ranges}
                        searching={searching}
                        activeIndex={activeIndex}
                        markdown={markdown}
                      />
                    );
                  })
                )}
                <SessionToolCalls traceId={row.trace_id} projectId={projectId} />
              </Stack>
            </Box>
          );
        })}
        {isFetchingNextPage ? (
          <ContentSkeleton
            variant="panel"
            label="Loading more traces"
            data-testid="session-conversation-loading-more"
          />
        ) : (
          error && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{ px: 1.5, py: 1, borderTop: 1, borderColor: "divider" }}
            >
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                Couldn&apos;t load more traces.
              </Typography>
              <Button size="small" variant="text" onClick={onRetry}>
                Retry
              </Button>
            </Stack>
          )
        )}
      </>
    );
  }

  const showScopeNotice = searching && hasNextPage;

  return (
    <Box
      data-testid="session-conversation"
      sx={{ display: "flex", flexDirection: "column", flex: 1, minHeight: 0 }}
    >
      {hasTraces && (
        <Stack
          spacing={1}
          sx={{
            flexShrink: 0,
            px: 1.5,
            py: 1,
            bgcolor: "background.paper",
            borderBottom: 1,
            borderColor: "divider",
          }}
        >
          <Stack direction="row" alignItems="center" spacing={1}>
            <FormSearchField
              searchQuery={query}
              onChange={handleQueryChange}
              onKeyDown={handleSearchKeyDown}
              placeholder="Search messages"
              inputProps={{
                "aria-label": "Search messages",
                "data-testid": "session-search-input",
              }}
              sx={{ width: 280 }}
            />
            {/* Always mounted (empty without a query) so screen readers
                announce the first count. */}
            <Typography
              data-testid="session-search-count"
              aria-live="polite"
              sx={metaSx}
            >
              {countText}
            </Typography>
            <IconButton
              size="small"
              aria-label="Previous match"
              data-testid="session-search-prev"
              disabled={total === 0}
              onClick={() => stepMatch(-1)}
            >
              <Iconify icon="solar:alt-arrow-up-linear" width={16} />
            </IconButton>
            <IconButton
              size="small"
              aria-label="Next match"
              data-testid="session-search-next"
              disabled={total === 0}
              onClick={() => stepMatch(1)}
            >
              <Iconify icon="solar:alt-arrow-down-linear" width={16} />
            </IconButton>
          </Stack>
          {showScopeNotice && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              data-testid="session-search-scope-notice"
            >
              <Typography sx={metaSx}>
                {`Search covers ${loadedTraces(traces.length)}.`}
              </Typography>
              {traces.length < MAX_LOADED_TRACES && (
                <LoadingButton
                  size="small"
                  variant="outlined"
                  loading={loadingAll}
                  disabled={isFetchingNextPage}
                  onClick={onLoadAll}
                  data-testid="session-load-all"
                >
                  Load all traces
                </LoadingButton>
              )}
            </Stack>
          )}
          <SessionTimeline
            timeline={timeline}
            selectedTraceId={selectedTraceId}
            onSelectTrace={selectTrace}
          />
        </Stack>
      )}
      {/* Always mounted, so the scroll listener's node is stable per session. */}
      <Box
        ref={streamRef}
        data-testid="session-conversation-stream"
        sx={{ flex: 1, minHeight: 0, overflow: "auto" }}
      >
        {content}
      </Box>
      {openTrace && (
        <TraceDetailDrawerV2
          traceId={openTrace.traceId}
          open={openTrace.open}
          onClose={() => setOpenTrace((t) => t && { ...t, open: false })}
          projectId={drawerProjectId}
          hasPrev={false}
          hasNext={false}
        />
      )}
    </Box>
  );
}
