import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { enqueueSnackbar } from "notistack";
import CellMarkdown from "src/sections/common/CellMarkdown";
import { ShowComponent } from "src/components/show";
import useVoiceAudioStore from "./voiceAudioStore";
import {
  computeTotals,
  enrichTurns,
  formatClock,
  isOtherRole,
  otherPartyLabel,
} from "./transcriptUtils";
import { DEFAULT_ROLE_LABELS } from "./constants";
import ToolCallGroup from "./ToolCallGroup";
import { ACTIVITY_SHAPE, ActivityGroup, ActivityRow } from "./ActivityRow";
import OtherPartyName from "./OtherPartyName";
import CallParticipants from "./CallParticipants";
import WorldActorAction from "./WorldActorAction";
import { highlightMatches } from "./highlightMatches";
import useSpeakerColors from "./useSpeakerColors";

// ─────────────────────────────────────────────────────────────────────────────
// Header — talk ratio + speaker timeline strip
// ─────────────────────────────────────────────────────────────────────────────

// Fixed order matches the audio player's track order (top → bottom:
// customer, assistant) so each wave's color visibly lines up with the
// same role in this legend. Any other role still shows up but trails.
const isFunctionCallTurn = (turn) =>
  turn?.role === "tool" && turn.toolCalls?.length > 0;

const TALK_ROLE_ORDER = ["user", "assistant", "system", "tool"];

const TalkRatioBar = ({
  totals,
  colors,
  hideLabel = false,
  hidePercentages = false,
  legendAlign = "left",
  roleLabels = DEFAULT_ROLE_LABELS,
}) => {
  const total = totals.total || 1;
  const segments = Object.entries(totals.byRole)
    .filter(([, v]) => v > 0)
    .sort((a, b) => {
      const ia = TALK_ROLE_ORDER.indexOf(a[0]);
      const ib = TALK_ROLE_ORDER.indexOf(b[0]);
      const ra = ia === -1 ? TALK_ROLE_ORDER.length : ia;
      const rb = ib === -1 ? TALK_ROLE_ORDER.length : ib;
      return ra - rb;
    });

  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1}
      sx={{ minWidth: 0, width: "100%" }}
    >
      {!hideLabel && (
        <Typography
          sx={{
            typography: "s3",
            color: "text.secondary",
            textTransform: "none",
            letterSpacing: 0,
          }}
        >
          Talk ratio
        </Typography>
      )}
      <Stack
        direction="row"
        gap={1.25}
        sx={{
          flexWrap: "wrap",
          ...(legendAlign === "right" ? { ml: "auto" } : {}),
        }}
      >
        {segments.map(([role, val]) => {
          const label = roleLabels?.[role] || role;
          const legendText = hidePercentages
            ? label
            : `${label} ${Math.round((val / total) * 100)}%`;
          return (
            <Stack key={role} direction="row" alignItems="center" gap={0.5}>
              <Box
                sx={{
                  width: 8,
                  height: 8,
                  borderRadius: "4px",
                  bgcolor: colors[role] || colors.unknown,
                }}
              />
              <Typography
                sx={{
                  fontSize: 11,
                  color: "text.secondary",
                  textTransform: "capitalize",
                }}
              >
                {legendText}
              </Typography>
            </Stack>
          );
        })}
      </Stack>
    </Stack>
  );
};

TalkRatioBar.propTypes = {
  totals: PropTypes.object.isRequired,
  colors: PropTypes.object.isRequired,
  hideLabel: PropTypes.bool,
  hidePercentages: PropTypes.bool,
  legendAlign: PropTypes.oneOf(["left", "right"]),
  roleLabels: PropTypes.object,
};

const SpeakerTimelineStrip = ({
  turns,
  colors,
  duration,
  currentTime,
  onSeek,
}) => {
  // Use explicit duration from audio when we have it; otherwise fall back to
  // the last turn's end so the strip still renders before audio loads.
  const dur = useMemo(() => {
    if (duration && duration > 0) return duration;
    for (let i = turns.length - 1; i >= 0; i--) {
      if (turns[i].end != null) return turns[i].end;
    }
    return 0;
  }, [duration, turns]);

  const stripRef = useRef(null);

  const handleClick = (e) => {
    if (!dur || !stripRef.current) return;
    const rect = stripRef.current.getBoundingClientRect();
    const pct = (e.clientX - rect.left) / rect.width;
    const t = Math.max(0, Math.min(dur, pct * dur));
    onSeek?.(t);
  };

  if (!dur || turns.length === 0) return null;

  const playheadPct =
    dur > 0 ? Math.max(0, Math.min(100, ((currentTime || 0) / dur) * 100)) : 0;

  return (
    <Box
      ref={stripRef}
      onClick={handleClick}
      sx={{
        position: "relative",
        height: 14,
        bgcolor: "background.neutral",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "4px",
        cursor: "pointer",
        overflow: "hidden",
      }}
    >
      {turns.map((t) => {
        if (t.start == null || t.end == null) return null;
        const left = (t.start / dur) * 100;
        const width = Math.max(0.4, ((t.end - t.start) / dur) * 100);
        return (
          <CustomTooltip
            key={t.id}
            show
            size="small"
            title={`${isOtherRole(t.role) ? otherPartyLabel(t) : t.role} · ${formatClock(t.start)}`}
            arrow
            placement="top"
          >
            <Box
              sx={{
                position: "absolute",
                top: 2,
                bottom: 2,
                left: `${left}%`,
                width: `${width}%`,
                bgcolor: colors[t.role] || colors.unknown,
                opacity: 0.75,
                borderRadius: "4px",
                transition: "opacity 120ms",
                "&:hover": { opacity: 1 },
              }}
            />
          </CustomTooltip>
        );
      })}
      {/* Playhead */}
      <Box
        sx={{
          position: "absolute",
          top: -2,
          bottom: -2,
          left: `${playheadPct}%`,
          width: "2px",
          bgcolor: "text.primary",
          pointerEvents: "none",
        }}
      />
    </Box>
  );
};

SpeakerTimelineStrip.propTypes = {
  turns: PropTypes.array.isRequired,
  colors: PropTypes.object.isRequired,
  duration: PropTypes.number,
  currentTime: PropTypes.number,
  onSeek: PropTypes.func,
};

// ─────────────────────────────────────────────────────────────────────────────
// Turn row
// ─────────────────────────────────────────────────────────────────────────────

const TurnRow = React.forwardRef(
  (
    {
      turn,
      colors,
      query,
      isPlaying,
      isFocused,
      onSeek,
      onCopy,
      onAnnotate,
      showTemporalMetadata,
      errorLineId,
      onOpenLogLine,
    },
    ref,
  ) => {
    const color = colors[turn.role] || colors.unknown;
    const isFunctionCall = turn.role === "tool" && turn.toolCalls?.length > 0;

    return (
      <Box
        ref={ref}
        onClick={() => {
          if (turn.start != null) onSeek?.(turn.start);
        }}
        sx={{
          position: "relative",
          pl: 1.25,
          pr: 1,
          py: 0.75,
          borderBottom: "1px solid",
          borderColor: "divider",
          cursor: turn.start != null ? "pointer" : "default",
          bgcolor: isPlaying
            ? "status.discovery.bg"
            : isFocused
              ? "action.hover"
              : isFunctionCall
                ? "background.neutral"
                : isOtherRole(turn.role)
                  ? alpha(color, 0.08)
                  : "transparent",
          transition: "background-color 80ms",
          "&:hover": {
            bgcolor: isPlaying ? "status.discovery.bg" : "action.hover",
          },
          "&:hover .turn-actions": { opacity: 1 },
          "&:focus-within .turn-actions": { opacity: 1 },
          "&::before": {
            display: isFunctionCall ? "none" : "block",
            content: '""',
            position: "absolute",
            left: 0,
            top: 6,
            bottom: 6,
            width: "3px",
            borderRadius: "4px",
            bgcolor: color,
            opacity: isPlaying ? 1 : 0.7,
          },
        }}
      >
        {/* Meta row: timestamp · duration · actions */}
        <Stack
          direction="row"
          alignItems="center"
          gap={1}
          sx={{ minHeight: 16 }}
        >
          {showTemporalMetadata && turn.start != null && (
            <Typography
              sx={{
                fontFamily: "monospace",
                fontSize: 11,
                color: "text.secondary",
                px: 0.5,
                borderRadius: "4px",
                pointerEvents: "none",
              }}
            >
              {formatClock(turn.start)}
            </Typography>
          )}

          {isOtherRole(turn.role) && (
            <OtherPartyName party={turn} color={color} />
          )}

          {showTemporalMetadata &&
            turn.duration != null &&
            turn.duration > 0 && (
              <Typography
                sx={{
                  fontFamily: "monospace",
                  fontSize: 11,
                  color: "text.disabled",
                }}
              >
                {turn.duration.toFixed(1)}s
              </Typography>
            )}

          {showTemporalMetadata && turn.overlapsPrev && (
            <Tooltip
              title="Interruption — started before previous turn ended"
              arrow
            >
              <Box
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: "2px",
                  px: 0.5,
                  bgcolor: "status.danger.bg",
                  color: "status.danger.fg",
                  borderRadius: "4px",
                  fontSize: 11,
                  fontWeight: 600,
                  letterSpacing: "0.02em",
                  textTransform: "none",
                }}
              >
                <Iconify icon="solar:danger-circle-linear" width={11} />
                interrupt
              </Box>
            </Tooltip>
          )}

          {showTemporalMetadata && turn.slowResponse && (
            <Tooltip
              title={`Slow response: ${turn.silenceBefore.toFixed(1)}s of silence before the agent spoke`}
              arrow
            >
              <Box
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: "2px",
                  // Same weight as the timestamp and duration beside it:
                  // monospace, 12px, regular, no fill; only the warning
                  // status color makes it noticeable.
                  fontFamily: "monospace",
                  fontSize: 12,
                  fontWeight: 400,
                  color: "status.warning.fg",
                }}
              >
                <Iconify icon="solar:hourglass-linear" width={12} />
                {` slow ${turn.silenceBefore.toFixed(1)}s`}
              </Box>
            </Tooltip>
          )}

          <Box sx={{ flex: 1 }} />

          {/* Hover actions */}
          <Stack
            direction="row"
            spacing={0.25}
            className="turn-actions"
            sx={{ opacity: 0, transition: "opacity 120ms" }}
            onClick={(e) => e.stopPropagation()}
          >
            <Tooltip title="Copy turn" arrow>
              <IconButton
                aria-label={isFunctionCall ? "Copy function call" : "Copy turn"}
                size="small"
                onClick={(e) => {
                  e.stopPropagation();
                  onCopy?.(turn);
                }}
              >
                <Iconify icon="solar:copy-linear" width={11} />
              </IconButton>
            </Tooltip>
            {onAnnotate && (
              <Tooltip title="Annotate turn" arrow>
                <IconButton
                  size="small"
                  onClick={(e) => {
                    e.stopPropagation();
                    onAnnotate?.(turn);
                  }}
                >
                  <Iconify icon="solar:chat-round-line-linear" width={11} />
                </IconButton>
              </Tooltip>
            )}
          </Stack>
        </Stack>

        {/* Content */}
        <Box
          sx={{
            mt: 0.25,
            fontSize: 11,
            lineHeight: 1.45,
            color: "text.primary",
            "& p": { m: 0 },
            "& p + p": { mt: 0.5 },
            wordBreak: "break-word",
          }}
        >
          {isFunctionCall ? (
            <ToolCallGroup
              items={turn.toolCalls.map((call, ci) => ({ id: ci, call }))}
              query={query}
            />
          ) : turn.role === "world_actor" ? (
            <WorldActorAction
              text={turn.content}
              query={query}
              renderText={(text) => highlightMatches(text, query)}
            />
          ) : query ? (
            <Typography
              sx={{ fontSize: 11, lineHeight: 1.45, whiteSpace: "pre-wrap" }}
            >
              {highlightMatches(turn.content, query)}
            </Typography>
          ) : (
            <CellMarkdown spacing={0} text={turn.content} />
          )}
        </Box>
        {errorLineId && onOpenLogLine && (
          <ButtonBase
            onClick={(e) => {
              e.stopPropagation();
              onOpenLogLine(errorLineId);
            }}
            sx={{
              mt: 0.5,
              gap: 0.5,
              color: "status.danger.fg",
              typography: "s3",
              "&:hover": { textDecoration: "underline" },
            }}
          >
            <Iconify icon="solar:danger-triangle-linear" width={11} />
            Error in log
          </ButtonBase>
        )}
      </Box>
    );
  },
);

TurnRow.displayName = "TurnRowInner";
TurnRow.propTypes = {
  turn: PropTypes.object.isRequired,
  colors: PropTypes.object.isRequired,
  query: PropTypes.string,
  isPlaying: PropTypes.bool,
  isFocused: PropTypes.bool,
  onSeek: PropTypes.func,
  onCopy: PropTypes.func,
  onAnnotate: PropTypes.func,
  showTemporalMetadata: PropTypes.bool,
  errorLineId: PropTypes.string,
  onOpenLogLine: PropTypes.func,
};

// Memoized wrapper — with ~40 turns and a 60Hz currentTime poll, the list
// re-renders roughly once per animation frame. Without memoization each
// re-render touches every row's CellMarkdown tree, which causes the visible
// flicker. Only compare the fields that actually affect what's rendered.
const MemoTurnRow = React.memo(TurnRow, (prev, next) => {
  if (prev.turn !== next.turn) return false;
  if (prev.isPlaying !== next.isPlaying) return false;
  if (prev.isFocused !== next.isFocused) return false;
  if (prev.query !== next.query) return false;
  if (prev.colors !== next.colors) return false;
  if (prev.onSeek !== next.onSeek) return false;
  if (prev.onCopy !== next.onCopy) return false;
  if (prev.onAnnotate !== next.onAnnotate) return false;
  if (prev.errorLineId !== next.errorLineId) return false;
  if (prev.onOpenLogLine !== next.onOpenLogLine) return false;
  return true;
});

// ─────────────────────────────────────────────────────────────────────────────
// Silence divider
// ─────────────────────────────────────────────────────────────────────────────

const SilenceGap = ({ seconds }) => (
  <Box
    sx={{
      display: "flex",
      alignItems: "center",
      gap: 1,
      pl: 2,
      pr: 1.5,
      py: 0.25,
      bgcolor: "background.default",
      borderBottom: "1px dashed",
      borderColor: "divider",
    }}
  >
    <Iconify
      icon="solar:hourglass-linear"
      width={11}
      sx={{ color: "text.disabled" }}
    />
    <Typography
      sx={{ fontSize: 11, color: "text.disabled", fontFamily: "monospace" }}
    >
      {seconds.toFixed(1)}s silence
    </Typography>
    <Box sx={{ flex: 1, borderTop: "1px dashed", borderColor: "divider" }} />
  </Box>
);

SilenceGap.propTypes = { seconds: PropTypes.number.isRequired };

// ─────────────────────────────────────────────────────────────────────────────
// Main TranscriptView
// ─────────────────────────────────────────────────────────────────────────────

const FILTERS = [
  { id: "all", label: "All" },
  { id: "assistant", label: "Assistant" },
  { id: "user", label: "Customer" },
];

const TranscriptView = ({
  transcript,
  customerName,
  participants = [],
  hasCustomer = true,
  onAnnotate,
  embedded = false,
  // Header-row customization hooks used by the chat drawer to repurpose
  // the voice TalkRatioBar as a compact speaker legend:
  //   - hideTimelineStrip: drop the orange/white bar below the TALK RATIO
  //     row (chat doesn't have a speaker timeline derived from audio).
  //   - hideTalkRatioPercentages: render only colored-dot + role label
  //     (no percentage text) — keeps the row reading as a legend, not
  //     a stats row.
  //   - talkRatioLegendAlign: "right" pushes the legend chips to the end
  //     of the row so TALK RATIO sits left-aligned with the legend on
  //     the opposite side.
  hideTimelineStrip = false,
  hideTalkRatioLabel = false,
  hideTalkRatioPercentages = false,
  talkRatioLegendAlign = "left",
  // "Silence" is a voice concept (dead air between speaker turns). For
  // chat transcripts the gap between messages is just response latency,
  // not silence — so the chat drawer passes true here to suppress the
  // inline silence dividers.
  hideSilenceMarkers = false,
  // Chat messages have ordering and word-count weights, but no audio
  // intervals. Disabling temporal features prevents those weights from being
  // rendered as seconds or interpreted as voice interruptions.
  enableTemporalFeatures = true,
  // Call view only: keep system rows out of timing and hide them.
  hideSystemRows = false,
  errorTurns = null,
  onOpenLogLine = null,
  // Background activity (tool calls) of a traced call, if the host has any.
  // It shows only under the All filter with an empty search, as rows beside
  // the speech; it never becomes a turn, so metrics, filters, focus and
  // playback ignore it. Without it the view renders exactly as before.
  activity,
  onSelectActivity,
}) => {
  const colors = useSpeakerColors();

  const seekTo = useVoiceAudioStore((s) => s.seekTo);
  const currentTime = useVoiceAudioStore((s) => s.currentTime);
  const duration = useVoiceAudioStore((s) => s.duration);

  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("all");
  const [focusIdx, setFocusIdx] = useState(-1);
  // autoScroll: true → the list follows the playing row as audio advances.
  // Turned off the moment the user scrolls/wheels/keys; re-enabled when the
  // user clicks a row, clicks "Follow playback", or jumps via the timeline.
  const [autoScroll, setAutoScroll] = useState(true);

  // With hideSystemRows (call view only), system rows are passed in so an
  // agent turn right after one is not flagged slow, then dropped here before
  // agent turns are numbered. Other callers get the transcript as before.
  const turns = useMemo(() => {
    let agentTurnIdx = 0;
    const enriched = enrichTurns(transcript, {
      enableTemporalFeatures,
      skipSystemRows: hideSystemRows,
    });
    const visible = hideSystemRows
      ? enriched.filter((t) => t.role !== "system")
      : enriched;
    return visible.map((t) => {
      const isAgent = t.role === "assistant" || t.role === "agent";
      return { ...t, agentTurnIdx: isAgent ? agentTurnIdx++ : -1 };
    });
  }, [transcript, enableTemporalFeatures, hideSystemRows]);

  const totals = useMemo(() => computeTotals(turns), [turns]);
  const filters = participants.length
    ? [...FILTERS, { id: "others", label: DEFAULT_ROLE_LABELS.others }]
    : FILTERS;
  // The view stays mounted across calls; the next call may have no others.
  const activeFilter =
    filter === "others" && !participants.length ? "all" : filter;

  const filteredTurns = useMemo(() => {
    const q = query.trim().toLowerCase();
    return turns.filter((t) => {
      if (activeFilter === "assistant" && t.role !== "assistant") return false;
      if (activeFilter === "user" && t.role !== "user") return false;
      if (activeFilter === "others" && !isOtherRole(t.role)) return false;
      if (t.role === "system") return false;
      if (q && !t.content.toLowerCase().includes(q)) return false;
      return true;
    });
  }, [turns, query, activeFilter]);

  const showActivity =
    !!activity?.length && activeFilter === "all" && !query.trim();

  // Sort each activity row into one of three places:
  //   - beforeTurn: index of a shown turn → rows placed just above it
  //   - afterTurns: interleaved rows with no anchor, i.e. after the last turn
  //   - ungrouped: rows that cannot sit between utterances, including any
  //     whose anchor turn the list does not show, so none is dropped.
  const { beforeTurn, afterTurns, ungrouped } = useMemo(() => {
    const indexById = new Map();
    filteredTurns.forEach((turn, i) => {
      const id = String(turn.id);
      if (!indexById.has(id)) indexById.set(id, i);
    });
    const placed = new Map();
    const trailing = [];
    const separate = [];
    (activity || []).forEach((item) => {
      if (!item.interleaved) {
        separate.push(item);
        return;
      }
      if (item.anchorTurnId == null) {
        trailing.push(item);
        return;
      }
      const at = indexById.get(String(item.anchorTurnId));
      if (at === undefined) {
        separate.push(item);
        return;
      }
      placed.set(at, [...(placed.get(at) || []), item]);
    });
    return { beforeTurn: placed, afterTurns: trailing, ungrouped: separate };
  }, [activity, filteredTurns]);

  // Which turn is currently playing based on currentTime?
  //
  // Logic: prefer the turn whose [start, end] window contains the cursor.
  // Fall back to "the latest turn whose start has been reached" so the
  // highlight never briefly disappears in the silence between two turns.
  // Using start-only (not requiring end) avoids the flicker of toggling
  // back to -1 at every turn boundary.
  const playingIdx = useMemo(() => {
    if (currentTime == null || filteredTurns.length === 0) return -1;
    // Nothing has started yet — no highlight.
    const firstStart = filteredTurns.find((t) => t.start != null)?.start;
    if (firstStart == null || currentTime + 0.05 < firstStart) return -1;

    let latest = -1;
    for (let i = 0; i < filteredTurns.length; i++) {
      const t = filteredTurns[i];
      if (t.start == null) continue;
      if (t.start <= currentTime + 0.05) {
        latest = i;
      } else {
        // Turns are sorted by start; first non-match means we're done.
        break;
      }
    }
    return latest;
  }, [filteredTurns, currentTime]);

  // Keyboard nav (j/k)
  useEffect(() => {
    const onKey = (e) => {
      if (
        e.target.tagName === "INPUT" ||
        e.target.tagName === "TEXTAREA" ||
        e.target.isContentEditable
      )
        return;
      if (e.key === "j" || e.key === "J") {
        e.preventDefault();
        setFocusIdx((i) => Math.min(filteredTurns.length - 1, i + 1));
      } else if (e.key === "k" || e.key === "K") {
        e.preventDefault();
        setFocusIdx((i) => Math.max(0, i - 1));
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [filteredTurns.length]);

  // Scrolls a row into view *inside the list container only* using
  // `listRef.scrollTo` — never `scrollIntoView`, which walks up scrollable
  // ancestors and pulls the host page along when embedded.
  const rowRefs = useRef([]);
  const listRef = useRef(null);
  const scrollRowIntoView = useCallback(
    ({ idx, block = "center", behavior = "smooth" }) => {
      const rowEl = rowRefs.current[idx];
      if (!rowEl) return;
      // Drawer keeps the original scrollIntoView behavior. Embedded mode
      // scopes the scroll to the list container so it can never walk up
      // and pull the host page along with it.
      if (!embedded) {
        rowEl.scrollIntoView({ block, behavior });
        return;
      }
      const listEl = listRef.current;
      if (!listEl) return;
      const rowRect = rowEl.getBoundingClientRect();
      const listRect = listEl.getBoundingClientRect();
      const rowTop = rowRect.top - listRect.top + listEl.scrollTop;
      const rowBottom = rowTop + rowRect.height;
      const viewTop = listEl.scrollTop;
      const viewBottom = viewTop + listEl.clientHeight;
      let target;
      if (block === "nearest") {
        if (rowTop >= viewTop && rowBottom <= viewBottom) return;
        target = rowTop < viewTop ? rowTop : rowBottom - listEl.clientHeight;
      } else {
        target = rowTop - listEl.clientHeight / 2 + rowRect.height / 2;
      }
      listEl.scrollTo({ top: Math.max(0, target), behavior });
    },
    [embedded],
  );

  // j/k nav — overrides autoScroll (explicit user action)
  useEffect(() => {
    if (focusIdx >= 0) {
      scrollRowIntoView({ idx: focusIdx, block: "nearest" });
    }
  }, [focusIdx, scrollRowIntoView]);

  // Playback follow — debounced 250ms against currentTime poller churn.
  const lastScrolledIdxRef = useRef(-1);
  useEffect(() => {
    if (!autoScroll) return;
    if (playingIdx < 0) return;
    if (playingIdx === lastScrolledIdxRef.current) return;
    const handle = setTimeout(() => {
      if (lastScrolledIdxRef.current === playingIdx) return;
      lastScrolledIdxRef.current = playingIdx;
      scrollRowIntoView({ idx: playingIdx, block: "center" });
    }, 250);
    return () => clearTimeout(handle);
  }, [playingIdx, autoScroll, scrollRowIntoView]);

  // Transcript source changed — jump within the list to the current row.
  useEffect(() => {
    lastScrolledIdxRef.current = -1;
    if (!autoScroll) return;
    if (playingIdx >= 0) {
      scrollRowIntoView({
        idx: playingIdx,
        block: "center",
        behavior: "auto",
      });
      lastScrolledIdxRef.current = playingIdx;
    } else {
      listRef.current?.scrollTo?.({ top: 0, behavior: "auto" });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [transcript]);

  // wheel/touch/keydown lets us distinguish manual scroll from the
  // programmatic scrollRowIntoView calls above.
  const handleUserScrollIntent = useCallback(() => {
    setAutoScroll(false);
  }, []);

  const handleListKeyDown = useCallback((e) => {
    if (
      ["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End"].includes(
        e.key,
      )
    ) {
      setAutoScroll(false);
      // Transcript owns arrow-scroll when focused — don't bubble to the
      // drawer-level ArrowUp/Down = prev/next-call listener.
      if (e.key === "ArrowUp" || e.key === "ArrowDown") {
        e.stopPropagation();
      }
    }
  }, []);

  const handleSeek = useCallback(
    (time) => {
      if (typeof time !== "number" || Number.isNaN(time)) return;
      // Clicking a row (or the timeline strip) is an explicit action — resume
      // auto-follow so the next highlighted row is brought into view.
      setAutoScroll(true);
      seekTo(time);
    },
    [seekTo],
  );

  const handleResumeFollow = useCallback(() => {
    setAutoScroll(true);
    if (playingIdx >= 0) {
      scrollRowIntoView({ idx: playingIdx, block: "center" });
    }
  }, [playingIdx, scrollRowIntoView]);

  const handleCopyTurn = useCallback(
    (turn) => {
      const timestamp =
        enableTemporalFeatures && turn.start != null
          ? `[${formatClock(turn.start)}] `
          : "";
      const text = `${timestamp}${turn.rawRole || turn.role}: ${turn.content}`;
      navigator.clipboard.writeText(text).then(() => {
        enqueueSnackbar("Turn copied", {
          variant: "info",
          autoHideDuration: 1200,
        });
      });
    },
    [enableTemporalFeatures],
  );

  if (turns.length === 0) {
    return null;
  }

  return (
    <Stack
      gap={1}
      sx={{
        width: "100%",
        minWidth: 0,
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
      }}
    >
      {/* Header: talk ratio + timeline strip — flat, no wrapper border.
          Chat drawer hides the timeline strip (no audio-backed speaker
          timeline) and uses the talk-ratio row as a compact legend. */}
      <Stack gap={0.75} sx={{ flexShrink: 0 }}>
        <CallParticipants
          participants={participants}
          customerName={customerName}
          withCustomer={hasCustomer}
        />
        <TalkRatioBar
          totals={totals}
          colors={colors}
          hideLabel={hideTalkRatioLabel}
          hidePercentages={hideTalkRatioPercentages}
          legendAlign={talkRatioLegendAlign}
        />
        <ShowComponent condition={!hideTimelineStrip}>
          <SpeakerTimelineStrip
            turns={turns}
            colors={colors}
            duration={duration}
            currentTime={currentTime}
            onSeek={handleSeek}
          />
        </ShowComponent>
      </Stack>

      {/* Toolbar: search + filter pills */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{ flexShrink: 0 }}
      >
        <Box
          sx={{
            flex: 1,
            minWidth: 0,
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "4px",
            px: 1,
            py: 0.25,
            bgcolor: "background.paper",
          }}
        >
          <Iconify
            icon="solar:magnifier-linear"
            width={13}
            color="text.disabled"
          />
          <Box
            component="input"
            placeholder="Search transcript"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            sx={{
              flex: 1,
              minWidth: 0,
              border: "none",
              outline: "none",
              bgcolor: "transparent",
              fontSize: 11,
              color: "text.primary",
              fontFamily: "inherit",
              py: 0.25,
              "&::placeholder": { color: "text.disabled" },
            }}
          />
          {query && (
            <Iconify
              icon="solar:close-linear"
              width={11}
              onClick={() => setQuery("")}
              sx={{
                cursor: "pointer",
                color: "text.disabled",
                "&:hover": { color: "text.primary" },
              }}
            />
          )}
        </Box>

        <Box
          sx={{
            display: "inline-flex",
            flexShrink: 0,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "4px",
            overflow: "hidden",
            bgcolor: "background.paper",
          }}
        >
          {filters.map((f) => (
            <ButtonBase
              key={f.id}
              onClick={() => setFilter(f.id)}
              sx={{
                px: 1,
                py: 0.4,
                fontSize: 11,
                fontWeight: activeFilter === f.id ? 600 : 400,
                color:
                  activeFilter === f.id ? "text.primary" : "text.secondary",
                bgcolor:
                  activeFilter === f.id ? "background.neutral" : "transparent",
                "&:hover": { bgcolor: "action.hover" },
                borderRight:
                  f.id !== filters[filters.length - 1].id
                    ? "1px solid"
                    : "none",
                borderColor: "divider",
              }}
            >
              {f.label}
            </ButtonBase>
          ))}
        </Box>

        <Tooltip title="Press J/K to navigate turns" arrow placement="top">
          <Iconify
            icon="solar:keyboard-linear"
            width={13}
            sx={{ color: "text.disabled" }}
          />
        </Tooltip>
      </Stack>

      {/* Turns list — no wrapper border, rows handle their own dividers */}
      <Box
        ref={listRef}
        tabIndex={0}
        onWheel={handleUserScrollIntent}
        onTouchMove={handleUserScrollIntent}
        onKeyDown={handleListKeyDown}
        sx={{
          position: "relative",
          flex: 1,
          minHeight: 0,
          overflow: "auto",
          outline: "none",
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        {filteredTurns.length === 0 ? (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              minHeight: 120,
            }}
          >
            <Typography sx={{ fontSize: 11, color: "text.disabled" }}>
              No matching turns
            </Typography>
          </Box>
        ) : (
          filteredTurns.map((turn, i) => {
            // Activity rows anchored at turns from..to, in turn order, so a
            // turn drawn inside a function-call group keeps its rows.
            const activityBefore = (from, to) => {
              if (!showActivity) return null;
              const rows = [];
              for (let k = from; k <= to; k += 1) {
                for (const item of beforeTurn.get(k) || []) {
                  rows.push(
                    <ActivityRow
                      key={item.key}
                      item={item}
                      onSelect={onSelectActivity}
                    />,
                  );
                }
              }
              return rows;
            };
            // A run of function calls reads as one group, drawn at its first turn.
            if (
              isFunctionCallTurn(turn) &&
              isFunctionCallTurn(filteredTurns[i - 1])
            )
              return null;
            if (isFunctionCallTurn(turn)) {
              let last = i;
              while (isFunctionCallTurn(filteredTurns[last + 1])) last += 1;
              const run = filteredTurns.slice(i, last + 1);
              return (
                <React.Fragment key={turn.id}>
                  {activityBefore(i, last)}
                  {!hideSilenceMarkers &&
                    turn.silenceBefore != null &&
                    turn.silenceBefore > 0.3 && (
                      <SilenceGap seconds={turn.silenceBefore} />
                    )}
                  <Box sx={{ px: 1, py: 0.5 }}>
                    <ToolCallGroup
                      ref={(el) => {
                        for (let k = i; k <= last; k += 1)
                          rowRefs.current[k] = el;
                      }}
                      items={run.flatMap((t) =>
                        t.toolCalls.map((call, ci) => ({
                          id: `${t.id}-${ci}`,
                          call,
                          onAnnotate: onAnnotate
                            ? () => onAnnotate(t)
                            : undefined,
                          time:
                            enableTemporalFeatures && t.start != null
                              ? formatClock(t.start)
                              : undefined,
                          start: enableTemporalFeatures
                            ? t.start ?? undefined
                            : undefined,
                        })),
                      )}
                      query={query}
                      active={playingIdx >= i && playingIdx <= last}
                      focused={focusIdx >= i && focusIdx <= last}
                      onSeek={(start) => handleSeek(start)}
                    />
                  </Box>
                </React.Fragment>
              );
            }
            return (
              <React.Fragment key={turn.id}>
                {activityBefore(i, i)}
                {!hideSilenceMarkers &&
                  turn.silenceBefore != null &&
                  turn.silenceBefore > 0.3 && (
                    <SilenceGap seconds={turn.silenceBefore} />
                  )}
                <MemoTurnRow
                  ref={(el) => (rowRefs.current[i] = el)}
                  turn={turn}
                  colors={colors}
                  query={query}
                  isPlaying={i === playingIdx}
                  isFocused={i === focusIdx}
                  onSeek={handleSeek}
                  onCopy={handleCopyTurn}
                  onAnnotate={onAnnotate}
                  showTemporalMetadata={enableTemporalFeatures}
                  errorLineId={
                    turn.agentTurnIdx >= 0
                      ? errorTurns?.[turn.agentTurnIdx]
                      : undefined
                  }
                  onOpenLogLine={onOpenLogLine}
                />
              </React.Fragment>
            );
          })
        )}
        {showActivity &&
          afterTurns.map((item) => (
            <ActivityRow
              key={item.key}
              item={item}
              onSelect={onSelectActivity}
            />
          ))}
        {showActivity && (
          <ActivityGroup items={ungrouped} onSelect={onSelectActivity} />
        )}

        {/* Follow playback pill — floats over the list when auto-scroll is
            off and something is currently playing. Click to resume follow. */}
        {!autoScroll && playingIdx >= 0 && (
          <Box
            sx={{
              position: "sticky",
              bottom: 8,
              display: "flex",
              justifyContent: "center",
              pointerEvents: "none",
              mt: 1,
              mb: 0.5,
              zIndex: 2,
            }}
          >
            <ButtonBase
              onClick={handleResumeFollow}
              sx={{
                pointerEvents: "auto",
                display: "inline-flex",
                alignItems: "center",
                gap: 0.75,
                px: 1.25,
                py: 0.5,
                bgcolor: "primary.main",
                color: "primary.contrastText",
                borderRadius: "999px",
                fontSize: 11,
                fontWeight: 600,
                boxShadow: (theme) => theme.customShadows?.dropdown,
                "&:hover": {
                  bgcolor: "primary.dark",
                },
              }}
            >
              <Iconify icon="solar:target-linear" width={13} />
              Follow playback
            </ButtonBase>
          </Box>
        )}
      </Box>
    </Stack>
  );
};

TranscriptView.propTypes = {
  customerName: PropTypes.string,
  // Who took part in the call, as the server says; none for a call with no actors.
  participants: PropTypes.arrayOf(PropTypes.object),
  hasCustomer: PropTypes.bool,
  transcript: PropTypes.array,
  onAnnotate: PropTypes.func,
  hideTimelineStrip: PropTypes.bool,
  hideTalkRatioLabel: PropTypes.bool,
  hideTalkRatioPercentages: PropTypes.bool,
  talkRatioLegendAlign: PropTypes.oneOf(["left", "right"]),
  hideSilenceMarkers: PropTypes.bool,
  enableTemporalFeatures: PropTypes.bool,
  hideSystemRows: PropTypes.bool,
  embedded: PropTypes.bool,
  errorTurns: PropTypes.object,
  onOpenLogLine: PropTypes.func,
  activity: PropTypes.arrayOf(ACTIVITY_SHAPE),
  onSelectActivity: PropTypes.func,
};

export default TranscriptView;
