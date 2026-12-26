import {
  Fragment,
  memo,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type ComponentType,
  type KeyboardEvent,
  type Ref,
} from "react";
import { flushSync } from "react-dom";
import {
  Box,
  Button,
  Chip,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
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
import { fCurrency } from "src/utils/format-number";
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
  // The session query has returned at least once for this session. The empty
  // state needs it: a disabled or not-yet-started read is not an empty session.
  loaded: boolean;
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
  preserveText?: boolean;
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

// The search applies this long after the last keystroke, so a long session is
// not re-searched and re-highlighted on every character. The component test
// mirrors this value.
const SEARCH_DEBOUNCE_MS = 150;

type UnknownRecord = Record<string, unknown>;

function asRecord(value: unknown): UnknownRecord | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as UnknownRecord)
    : null;
}

function asNumber(value: unknown): number | null {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

interface TraceEvalItem {
  key: string;
  name: string;
  result: string;
}

interface TraceDetailsData {
  cost: string | null;
  tokens: string | null;
  userId: string | null;
  evals: TraceEvalItem[];
}

// One eval's result as the old session card showed it. The session query sends
// `score` as a 0-100 number (bool evals arrive as a pass rate), or null with
// `error: true` or a lifecycle `status`. Literal booleans and strings (other
// reads send "Passed" / "Failed" or choice labels) are shown as they are.
function evalResult(metric: UnknownRecord): string {
  if (metric.error === true) return "Error";
  const { score } = metric;
  if (typeof score === "boolean") return score ? "Pass" : "Fail";
  const numeric = asNumber(score);
  if (numeric !== null) return `${Number(numeric.toFixed(2))}%`;
  if (typeof score === "string" && score.trim()) return score.trim();
  if (Array.isArray(score) && score.length > 0) {
    return score.map(String).join(", ");
  }
  const choice = asRecord(score);
  const choices = choice ? (choice.choices ?? choice.choice) : undefined;
  if (Array.isArray(choices) && choices.length > 0) {
    return choices.map(String).join(", ");
  }
  if (typeof choices === "string" && choices.trim()) return choices.trim();
  if (typeof metric.status === "string" && metric.status) {
    return metric.status.charAt(0).toUpperCase() + metric.status.slice(1);
  }
  return "—";
}

// The per-trace facts the old session card showed: cost, tokens, the user and
// the trace's eval results. SessionTraceRow types only what the conversation
// reads, so these fields are read as unknown and narrowed here. The backend
// sends 0 for a missing cost or token count; like the old card, 0 is absent.
function readTraceDetails(row: SessionTraceRow): TraceDetailsData {
  const fields = row as unknown as UnknownRecord;
  const metrics = asRecord(fields.system_metrics);
  const cost = asNumber(metrics?.total_cost);
  const tokens = asNumber(metrics?.total_tokens);
  const user = metrics?.user_id;
  let userId: string | null = null;
  if (typeof user === "string" && user.trim()) userId = user.trim();
  else if (typeof user === "number" && Number.isFinite(user)) {
    userId = String(user);
  }
  const evals: TraceEvalItem[] = [];
  for (const [key, value] of Object.entries(
    asRecord(fields.evals_metrics) ?? {},
  )) {
    const metric = asRecord(value);
    if (!metric) continue;
    const name =
      typeof metric.name === "string" && metric.name.trim()
        ? metric.name.trim()
        : key;
    evals.push({ key, name, result: evalResult(metric) });
  }
  return {
    cost: cost ? fCurrency(cost, true) : null,
    tokens: tokens
      ? `${tokens.toLocaleString("en-US")} ${tokens === 1 ? "token" : "tokens"}`
      : null,
    userId,
    evals,
  };
}

// The compact row under a trace's header. Memoised on the row, so typing in
// the search does not rebuild every trace's details.
const TraceDetails = memo(function TraceDetails({
  row,
}: {
  row: SessionTraceRow;
}) {
  const { cost, tokens, userId, evals } = readTraceDetails(row);
  if (!cost && !tokens && !userId && evals.length === 0) return null;
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      data-testid="session-trace-details"
      sx={{ columnGap: 1.5, rowGap: 0.5, mt: 0.5 }}
    >
      {cost && (
        <Typography data-testid="session-trace-cost" sx={metaSx}>
          {`Cost ${cost}`}
        </Typography>
      )}
      {tokens && (
        <Typography data-testid="session-trace-tokens" sx={metaSx}>
          {tokens}
        </Typography>
      )}
      {userId && (
        <Typography
          data-testid="session-trace-user"
          sx={{
            typography: "s3",
            color: "text.secondary",
            minWidth: 0,
            overflowWrap: "anywhere",
          }}
        >
          {`User ${userId}`}
        </Typography>
      )}
      {evals.map((item) => (
        <Chip
          key={item.key}
          size="small"
          variant="outlined"
          label={`${item.name}: ${item.result}`}
          data-testid="session-trace-eval"
        />
      ))}
    </Stack>
  );
});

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
    body = (
      <CellMarkdown spacing={0} fontSize={11} preserveText text={turn.text} />
    );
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
          width={14}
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
  loaded,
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

  const rowTurnCacheRef = useRef(
    new WeakMap<
      SessionTraceRow,
      { traceIndex: number; turns: ConversationTurn[] }
    >(),
  );
  const prevTurnBySlotRef = useRef<Map<string, ConversationTurn>>(new Map());

  // Reuse cached turn objects across appended pages so memo(TurnRow) skips
  // re-parsing markdown for already-loaded traces.
  const turns = useMemo(() => {
    const rowCache = rowTurnCacheRef.current;
    const prevBySlot = prevTurnBySlotRef.current;
    const nextBySlot = new Map<string, ConversationTurn>();
    const result: ConversationTurn[] = [];

    traces.forEach((row, traceIndex) => {
      const cached = rowCache.get(row);
      let rowTurns: ConversationTurn[];
      if (cached && cached.traceIndex === traceIndex) {
        rowTurns = cached.turns;
      } else {
        rowTurns = buildConversation([row]).map((turn) => {
          const candidate: ConversationTurn =
            traceIndex === 0 ? turn : { ...turn, traceIndex };
          const slot = `${traceIndex}:${candidate.key}`;
          const prev = prevBySlot.get(slot);
          if (
            prev &&
            prev.key === candidate.key &&
            prev.traceId === candidate.traceId &&
            prev.traceIndex === candidate.traceIndex &&
            prev.role === candidate.role &&
            prev.text === candidate.text &&
            prev.startedAt === candidate.startedAt
          ) {
            return prev;
          }
          return candidate;
        });
        rowCache.set(row, { traceIndex, turns: rowTurns });
      }
      for (const turn of rowTurns) {
        nextBySlot.set(`${traceIndex}:${turn.key}`, turn);
        result.push(turn);
      }
    });

    prevTurnBySlotRef.current = nextBySlot;
    return result;
  }, [traces]);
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

  // `input` is the field's text; `query` is the search that is applied, set
  // SEARCH_DEBOUNCE_MS after the last keystroke (at once when cleared).
  const [input, setInput] = useState("");
  const [query, setQuery] = useState("");
  const searchTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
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

  // A search still waiting on its timer is dropped when the view unmounts.
  useEffect(
    () => () => {
      if (searchTimer.current !== null) clearTimeout(searchTimer.current);
    },
    [],
  );

  const cancelSearchTimer = () => {
    if (searchTimer.current === null) return;
    clearTimeout(searchTimer.current);
    searchTimer.current = null;
  };

  const applyQuery = (value: string) => {
    setQuery(value);
    setActiveMatch(null);
  };

  const handleQueryChange = (event: ChangeEvent<HTMLInputElement>) => {
    const { value } = event.target;
    setInput(value);
    cancelSearchTimer();
    if (!value.trim()) {
      applyQuery(value);
      return;
    }
    searchTimer.current = setTimeout(() => {
      searchTimer.current = null;
      applyQuery(value);
    }, SEARCH_DEBOUNCE_MS);
  };

  const stepMatch = (direction: 1 | -1) => {
    // A query still waiting on its timer applies now, so a step never moves
    // through the previous query's matches.
    const pending = input !== query;
    if (pending) cancelSearchTimer();
    const stepTotal = pending ? indexMatches(turns, input).total : total;
    const from = pending ? null : current;
    if (stepTotal === 0) {
      if (pending) applyQuery(input);
      return;
    }
    const first = direction === 1 ? 0 : stepTotal - 1;
    const next =
      from === null ? first : (from + direction + stepTotal) % stepTotal;
    // Stepping moves the current match only; selection comes from the timeline.
    if (pending) {
      // The new query's marks must be in the DOM before scrolling to one.
      flushSync(() => {
        setQuery(input);
        setActiveMatch(next);
      });
    } else {
      setActiveMatch(next);
    }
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
    // Empty only once the session was read; before that there is nothing to say.
    content = loaded ? (
      <Box data-testid="session-conversation-empty">
        <EmptyState
          icon="solar:chat-round-line-linear"
          title="No traces in this session"
          description="Traces sent with this session.id appear here."
        />
      </Box>
    ) : null;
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
              <Box
                sx={{
                  px: 1.5,
                  py: 0.75,
                  borderTop: traceIndex === 0 ? 0 : 1,
                  borderColor: "divider",
                  bgcolor: selected ? "action.selected" : "transparent",
                }}
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  flexWrap="wrap"
                  sx={{ columnGap: 1.5, rowGap: 0.5 }}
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
                  {startText && (
                    <Typography sx={metaSx}>{startText}</Typography>
                  )}
                  {typeof latencyMs === "number" && (
                    <Typography sx={metaSx}>{formatMs(latencyMs)}</Typography>
                  )}
                  <Box sx={{ flex: 1 }} />
                  <Button
                    variant="text"
                    color="inherit"
                    size="small"
                    startIcon={
                      <Iconify icon="solar:arrow-right-up-linear" width={14} />
                    }
                    onClick={() =>
                      setOpenTrace({ traceId: row.trace_id, open: true })
                    }
                    data-testid="session-open-trace"
                  >
                    Open trace
                  </Button>
                </Stack>
                <TraceDetails row={row} />
              </Box>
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
              searchQuery={input}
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
              disabled={total === 0 && input === query}
              onClick={() => stepMatch(-1)}
            >
              <Iconify icon="solar:alt-arrow-up-linear" width={14} />
            </IconButton>
            <IconButton
              size="small"
              aria-label="Next match"
              data-testid="session-search-next"
              disabled={total === 0 && input === query}
              onClick={() => stepMatch(1)}
            >
              <Iconify icon="solar:alt-arrow-down-linear" width={14} />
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
