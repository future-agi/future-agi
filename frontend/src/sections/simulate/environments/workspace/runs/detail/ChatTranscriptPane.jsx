import PropTypes from "prop-types";
import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  Box,
  ButtonBase,
  Collapse,
  Stack,
  Typography,
  Tab,
  TextField,
  InputAdornment,
  useMediaQuery,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { SegmentedTabs } from "src/components/tabs/tabs";
import CallParticipants from "src/components/VoiceDetailDrawerV2/CallParticipants";
import OtherPartyName from "src/components/VoiceDetailDrawerV2/OtherPartyName";
import WorldActorAction from "src/components/VoiceDetailDrawerV2/WorldActorAction";
import { DEFAULT_ROLE_LABELS } from "src/components/VoiceDetailDrawerV2/constants";
import { isOtherRole } from "src/components/VoiceDetailDrawerV2/transcriptUtils";
import { highlightMatches } from "src/components/VoiceDetailDrawerV2/highlightMatches";
import { seriesColor } from "src/theme/data-colors";
import { OutcomeReason } from "./chatDrawerCells";

// `task`: a scenario's start message no person or actor sent.
const ROLE_LABEL = {
  agent: "Assistant",
  customer: "Customer",
  task: "Task",
  tool: "Tool call",
};
const TOOL_SERIES = 1;

// Voice turns carry a real `at` (seconds into the recording); chat turns don't,
// so a made-up mm:ss there would misrepresent the transcript. Fall back to the
// turn ordinal instead of inventing a timestamp.
function turnStamp(turn, index) {
  if (turn.at == null) return `#${index + 1}`;
  const m = Math.floor(turn.at / 60);
  const s = Math.floor(turn.at % 60);
  return `${m}:${String(s).padStart(2, "0")}`;
}

// A single tool call rendered inline under the turn that made it. Chat messages
// carry `tool_calls`; a voice/transcript row folds tool rows into the same
// field. Absence is the common case, so this renders nothing unless present.
function ToolCall({ call }) {
  const fn = call?.function || call?.name || call;
  const name = typeof fn === "object" ? fn?.name : fn;
  const args = typeof fn === "object" ? fn?.arguments : call?.arguments;
  return (
    <Stack
      direction="row"
      spacing={1}
      alignItems="flex-start"
      sx={{
        mt: 0.5,
        px: 1,
        py: 0.5,
        borderRadius: "4px",
        bgcolor: "background.neutral",
      }}
    >
      <Iconify
        icon="solar:code-linear"
        width={13}
        sx={{ color: "text.subtitle", mt: "2px", flexShrink: 0 }}
      />
      <Typography
        sx={{
          typography: "s3",
          fontFamily: "ui-monospace, Menlo, monospace",
          color: "text.secondary",
          wordBreak: "break-word",
        }}
      >
        {name || "tool"}
        {args
          ? `(${typeof args === "string" ? args : JSON.stringify(args)})`
          : "()"}
      </Typography>
    </Stack>
  );
}
ToolCall.propTypes = { call: PropTypes.any };

const CLAMP_LINES = 4;

// A tool's result can be a whole page of raw HTML: show a few lines, the rest on ask.
function ClampedText({ text, query }) {
  const ref = useRef(null);
  const [limit, setLimit] = useState(null);
  // Null until someone opens or closes it, so the first clamp does not play as a close.
  const [opened, setOpened] = useState(null);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const measure = () => {
      const clamp =
        parseFloat(getComputedStyle(el).lineHeight) * CLAMP_LINES || 0;
      setLimit(clamp && el.scrollHeight > clamp + 1 ? clamp : null);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [text]);
  // A match is why the row shows: open it when the first match sits in the hidden part.
  useLayoutEffect(() => {
    const mark = limit && ref.current?.querySelector("mark");
    if (!mark) return;
    const below =
      mark.getBoundingClientRect().top -
      ref.current.getBoundingClientRect().top;
    if (below >= limit) setOpened(true);
  }, [query, limit]);
  // One tree whether clamped or not: swapping it would remount the text it measures.
  return (
    <>
      <Collapse
        in={!limit || Boolean(opened)}
        collapsedSize={limit ?? 0}
        timeout={reduceMotion || opened === null ? 0 : "auto"}
        sx={{ mt: 0.25 }}
      >
        <Typography
          ref={ref}
          sx={{ typography: "s1", overflowWrap: "anywhere" }}
        >
          {highlightMatches(text, query)}
        </Typography>
      </Collapse>
      {limit ? (
        <ButtonBase
          aria-expanded={Boolean(opened)}
          onClick={() => setOpened((was) => !was)}
          sx={{ mt: 0.5, gap: 0.25, typography: "s3", color: "text.secondary" }}
        >
          {opened ? "Show less" : "Show the full result"}
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={12}
            sx={{
              transform: opened ? "rotate(180deg)" : "none",
              transition: (t) => t.transitions.create("transform"),
              "@media (prefers-reduced-motion: reduce)": { transition: "none" },
            }}
          />
        </ButtonBase>
      ) : null}
    </>
  );
}
ClampedText.propTypes = {
  text: PropTypes.string.isRequired,
  query: PropTypes.string.isRequired,
};

// The left pane: the conversation, in order, filterable by speaker and text.
// Tool calls hang under the turn that issued them so a "said, not done" gap is
// visible in the transcript itself rather than buried in a side tab.
export default function ChatTranscriptPane({
  turns,
  customerName,
  participants,
  hasCustomer,
  focusTurn = null,
  notice = null,
  errorTurns = null,
  onOpenLogLine = null,
  query: heldQuery,
  onQueryChange,
}) {
  const [roleFilter, setRoleFilter] = useState("all");
  const [ownQuery, setOwnQuery] = useState("");
  // The drawer can hold the query, so it survives a visit to another tab.
  const query = heldQuery ?? ownQuery;
  const setQuery = onQueryChange ?? setOwnQuery;
  const rowRefs = useRef({});
  // Turn n starts at the caller's nth message; turn 0, before the caller spoke, is the top.
  const focusIndex = !focusTurn
    ? -1
    : focusTurn.turn < 1
      ? turns.length
        ? 0
        : -1
      : turns.reduce(
          (found, s, i) =>
            found.index >= 0 || s.role !== "customer"
              ? found
              : found.seen + 1 === focusTurn.turn
                ? { seen: found.seen + 1, index: i }
                : { seen: found.seen + 1, index: -1 },
          { seen: 0, index: -1 },
        ).index;
  useEffect(() => {
    if (focusIndex < 0) return;
    setRoleFilter("all");
    setQuery("");
    rowRefs.current[focusIndex]?.scrollIntoView?.({ block: "center" });
  }, [focusIndex, focusTurn, setQuery]);
  // The pane stays mounted across calls; the next call may have no others.
  const activeFilter =
    roleFilter === "others" && !participants.length ? "all" : roleFilter;

  let agentTurnCount = 0;
  const shown = turns
    .map((s, index) => {
      const isAgent = s.role === "agent" || s.role === "assistant";
      const agentTurnIdx = isAgent ? agentTurnCount++ : -1;
      return { ...s, index, agentTurnIdx };
    })
    .filter((s) => {
      if (
        activeFilter === "others"
          ? !isOtherRole(s.role)
          : activeFilter !== "all" && s.role !== activeFilter
      )
        return false;
      if (query && !s.text?.toLowerCase().includes(query.toLowerCase()))
        return false;
      return true;
    });

  return (
    <>
      {notice && (
        <Box sx={{ pt: 1.5 }}>
          <OutcomeReason reason={notice} />
        </Box>
      )}
      {participants.length > 0 && (
        <Box sx={{ px: 2, pt: 1.25 }}>
          <CallParticipants
            participants={participants}
            customerName={customerName}
            withCustomer={hasCustomer}
          />
        </Box>
      )}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ px: 2, py: 1.25 }}
      >
        <TextField
          size="small"
          fullWidth
          placeholder="Search transcript"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifer-linear"
                  width={14}
                  sx={{ color: "text.subtitle" }}
                />
              </InputAdornment>
            ),
          }}
        />
        <SegmentedTabs
          value={activeFilter}
          onChange={(_, v) => setRoleFilter(v)}
          sx={{ flexShrink: 0 }}
        >
          <Tab value="all" label="All" />
          <Tab value="agent" label="Assistant" />
          {(hasCustomer || !turns.some((s) => s.role === "task")) && (
            <Tab value="customer" label="Customer" />
          )}
          {participants.length > 0 && (
            <Tab value="others" label={DEFAULT_ROLE_LABELS.others} />
          )}
        </SegmentedTabs>
      </Stack>

      <Stack sx={{ px: 2, pb: 2 }}>
        {shown.map((s, i) => (
          <Box
            key={s.index}
            ref={(el) => {
              rowRefs.current[s.index] = el;
            }}
            data-focused={String(s.index === focusIndex)}
            sx={{
              ...(s.index === focusIndex && {
                outline: "2px solid",
                outlineColor: "primary.main",
                outlineOffset: -2,
              }),
              borderLeft: "2px solid",
              // Each speaker keeps its own mark, so a tool call never reads as the customer.
              borderColor: (t) =>
                s.role === "agent"
                  ? t.palette.text.secondary
                  : s.role === "tool"
                    ? seriesColor(t, TOOL_SERIES)
                    : t.palette.text.disabled,
              bgcolor:
                s.role === "agent"
                  ? "action.hover"
                  : s.role === "tool"
                    ? "transparent"
                    : "background.neutral",
              px: 1.75,
              py: 1.25,
            }}
          >
            <Typography
              sx={{
                typography: "s3",
                color: "text.subtitle",
                fontVariantNumeric: "tabular-nums",
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                whiteSpace: "nowrap",
              }}
            >
              {turnStamp(s, i)} ·{" "}
              {/* A row of tool calls is named by the server, by what its calls recorded. */}
              {s.role === "tool" && s.toolLabel ? (
                s.toolLabel
              ) : isOtherRole(s.role) ? (
                <OtherPartyName party={s} color="text.subtitle" />
              ) : (
                ROLE_LABEL[s.role] || s.role
              )}
            </Typography>
            {s.role === "world_actor" && s.text ? (
              <Box sx={{ mt: 0.25 }}>
                <WorldActorAction
                  text={s.text}
                  query={query}
                  renderText={(text) => highlightMatches(text, query)}
                />
              </Box>
            ) : s.role === "tool" && s.text ? (
              <ClampedText text={s.text} query={query} />
            ) : (
              s.text && (
                <Typography sx={{ typography: "s1", mt: 0.25 }}>
                  {highlightMatches(s.text, query)}
                </Typography>
              )
            )}
            {Array.isArray(s.toolCalls) &&
              s.toolCalls.map((c, ci) => <ToolCall key={ci} call={c} />)}
            {s.agentTurnIdx >= 0 &&
              errorTurns?.[s.agentTurnIdx] &&
              onOpenLogLine && (
                <ButtonBase
                  onClick={() => onOpenLogLine(errorTurns[s.agentTurnIdx])}
                  sx={{
                    mt: 0.5,
                    gap: 0.5,
                    color: "status.danger.fg",
                    typography: "s3",
                    "&:hover": { textDecoration: "underline" },
                  }}
                >
                  <Iconify icon="solar:danger-triangle-linear" width={12} />
                  Error in log
                </ButtonBase>
              )}
          </Box>
        ))}
        {shown.length === 0 && (
          <Typography
            sx={{ px: 1.75, py: 2, typography: "s2", color: "text.subtitle" }}
          >
            {turns.length === 0
              ? "No messages captured for this conversation."
              : "No turns match that filter."}
          </Typography>
        )}
      </Stack>
    </>
  );
}
ChatTranscriptPane.propTypes = {
  // The server's reason the conversation itself was not kept, said above what the pane can still show.
  notice: PropTypes.string,
  customerName: PropTypes.string,
  // A turn to bring into view and mark: `{ turn }`, a new object each time it is asked for.
  focusTurn: PropTypes.shape({ turn: PropTypes.number }),
  // Map of 0-based agent turn index -> log line id for "Error in log" jump links.
  errorTurns: PropTypes.object,
  onOpenLogLine: PropTypes.func,
  // Set both to keep the search outside the pane.
  query: PropTypes.string,
  onQueryChange: PropTypes.func,
  // Who took part, as the server says: one with no channel only acted in the world.
  participants: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string,
      role: PropTypes.string,
      channel: PropTypes.string,
    }),
  ).isRequired,
  // False for a run started by someone's message.
  hasCustomer: PropTypes.bool,
  turns: PropTypes.arrayOf(
    PropTypes.shape({
      role: PropTypes.string,
      speakerName: PropTypes.string,
      actorId: PropTypes.string,
      actorRole: PropTypes.string,
      channel: PropTypes.string,
      text: PropTypes.string,
      toolCalls: PropTypes.any,
      toolLabel: PropTypes.string,
    }),
  ).isRequired,
};
