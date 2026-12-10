import PropTypes from "prop-types";
import React, { forwardRef, useEffect, useState } from "react";
import {
  Box,
  ButtonBase,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import { highlightMatches } from "./highlightMatches";
import {
  callArgs,
  callClipboardText,
  callDuration,
  callError,
  callMatches,
  callName,
  callResult,
  keyArgument,
  namesSummary,
  resultSummary,
} from "./toolCallSummary";

const MONO = "ui-monospace, Menlo, Consolas, monospace";
// Groups this small stay open: one line per call costs less than a click.
const OPEN_UP_TO = 3;
const CLAMP_LINES = 3;

const Chevron = ({ open }) => (
  <Iconify
    icon="solar:alt-arrow-right-linear"
    width={12}
    sx={{
      flexShrink: 0,
      color: "text.subtitle",
      transform: open ? "rotate(90deg)" : "none",
      transition: (t) => t.transitions.create("transform", { duration: 120 }),
      "@media (prefers-reduced-motion: reduce)": { transition: "none" },
    }}
  />
);
Chevron.propTypes = { open: PropTypes.bool };

// Long text and nested values show a few lines; the rest on ask.
function Value({ value, query }) {
  const [full, setFull] = useState(false);
  const isText = typeof value === "string";
  const compact = isText ? value : JSON.stringify(value) ?? String(value);
  // Short values stay on one line; nested ones are laid out.
  const text =
    isText || compact.length <= 72 ? compact : JSON.stringify(value, null, 2);
  const long =
    text.length > 160 || text.split("\n").length > (isText ? CLAMP_LINES : 8);
  useEffect(() => {
    if (query && long && text.toLowerCase().includes(query.toLowerCase()))
      setFull(true);
  }, [query, long, text]);
  const clamp = long && !full;
  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography
        component="div"
        sx={{
          typography: "s3",
          fontFamily: MONO,
          whiteSpace: "pre-wrap",
          overflowWrap: "anywhere",
          color: "text.primary",
          ...(clamp && {
            display: "-webkit-box",
            WebkitLineClamp: isText ? CLAMP_LINES : 6,
            WebkitBoxOrient: "vertical",
            overflow: "hidden",
          }),
        }}
      >
        {highlightMatches(text, query)}
      </Typography>
      {long && (
        <ButtonBase
          aria-expanded={full}
          onClick={() => setFull((f) => !f)}
          sx={{ mt: 0.25, typography: "s3", color: "text.secondary" }}
        >
          {full ? "Show less" : "Show all"}
        </ButtonBase>
      )}
    </Box>
  );
}
Value.propTypes = { value: PropTypes.any, query: PropTypes.string };

function Fields({ value, query, empty }) {
  if (value === undefined || value === null) return <Muted>{empty}</Muted>;
  if (Array.isArray(value) && !value.length) return <Muted>Empty list</Muted>;
  if (typeof value === "object" && !Array.isArray(value)) {
    const entries = Object.entries(value);
    if (!entries.length) return <Muted>None</Muted>;
    return (
      <Box
        component="dl"
        sx={{
          m: 0,
          display: "grid",
          gridTemplateColumns: "minmax(64px, max-content) minmax(0, 1fr)",
          columnGap: 1.5,
          rowGap: 0.5,
        }}
      >
        {entries.map(([key, v]) => (
          <React.Fragment key={key}>
            <Typography
              component="dt"
              sx={{
                typography: "s3",
                color: "text.subtitle",
                fontFamily: MONO,
              }}
            >
              {key}
            </Typography>
            <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
              <Value value={v} query={query} />
            </Box>
          </React.Fragment>
        ))}
      </Box>
    );
  }
  return <Value value={value} query={query} />;
}
Fields.propTypes = {
  value: PropTypes.any,
  query: PropTypes.string,
  empty: PropTypes.string,
};

const Muted = ({ children }) => (
  <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
    {children}
  </Typography>
);
Muted.propTypes = { children: PropTypes.node };

const SectionLabel = ({ children }) => (
  <Typography
    sx={{ typography: "s3", fontWeight: 500, color: "text.subtitle", mb: 0.5 }}
  >
    {children}
  </Typography>
);
SectionLabel.propTypes = { children: PropTypes.node };

const TONE_COLOR = {
  error: "status.danger.fg",
  muted: "text.subtitle",
  default: "text.primary",
};

// One call on one line: time, tool, what it was about, what came back.
function ToolCallRow({ item, query, showTime, first, onSeek }) {
  const { call } = item;
  // A failed call shows its error without a click.
  const [open, setOpen] = useState(
    () => Boolean(callError(call)) || callMatches(call, query),
  );
  useEffect(() => {
    if (callMatches(call, query)) setOpen(true);
  }, [call, query]);
  const name = callName(call);
  const summary = resultSummary(call);
  const error = callError(call);
  const duration = callDuration(call);
  const label = item.label && item.label !== "Tool call" ? item.label : null;

  const copy = (e) => {
    e.stopPropagation();
    navigator.clipboard?.writeText(callClipboardText(call)).then(() =>
      enqueueSnackbar("Call copied", {
        variant: "info",
        autoHideDuration: 1200,
      }),
    );
  };

  return (
    <Box
      data-testid="tool-call-row"
      sx={{ borderTop: first ? "none" : "1px solid", borderColor: "divider" }}
    >
      <ButtonBase
        aria-expanded={open}
        onClick={() => {
          setOpen((o) => !o);
          if (item.start != null) onSeek?.(item.start);
        }}
        sx={{
          width: "100%",
          minHeight: 28,
          px: 1.25,
          display: "grid",
          gridTemplateColumns: `${showTime ? "34px " : ""}max-content minmax(0, 1fr) max-content 12px`,
          columnGap: 1,
          alignItems: "center",
          textAlign: "left",
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        {showTime && (
          <Typography
            sx={{
              typography: "s3",
              color: "text.subtitle",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {item.time ?? ""}
          </Typography>
        )}
        <Typography
          sx={{ typography: "s3", fontFamily: MONO, color: "text.primary" }}
        >
          {label && (
            <Box
              component="span"
              sx={{ color: "text.subtitle", fontFamily: "inherit" }}
            >
              {label} ·{" "}
            </Box>
          )}
          {highlightMatches(name, query)}
        </Typography>
        <Typography
          noWrap
          sx={{ typography: "s3", fontFamily: MONO, color: "text.subtitle" }}
        >
          {highlightMatches(keyArgument(callArgs(call)), query)}
        </Typography>
        <Stack direction="row" alignItems="center" gap={0.5}>
          {error && (
            <Iconify
              icon="solar:danger-circle-linear"
              width={12}
              sx={{ color: "status.danger.fg" }}
            />
          )}
          <Typography
            noWrap
            sx={{
              typography: "s3",
              color: TONE_COLOR[summary.tone],
              maxWidth: 180,
            }}
          >
            {summary.label}
          </Typography>
        </Stack>
        <Chevron open={open} />
      </ButtonBase>
      {open && (
        <Box
          sx={{
            position: "relative",
            px: 1.25,
            pl: showTime ? 6.5 : 1.25,
            pt: 1,
            pb: 1.25,
            bgcolor: "background.neutral",
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Stack
            direction="row"
            alignItems="center"
            gap={1}
            sx={{ position: "absolute", top: 4, right: 6 }}
          >
            {duration != null && <Muted>{duration}ms</Muted>}
            <Tooltip title="Copy call" arrow>
              <IconButton size="small" aria-label="Copy call" onClick={copy}>
                <Iconify icon="solar:copy-linear" width={12} />
              </IconButton>
            </Tooltip>
            {item.onAnnotate && (
              <Tooltip title="Annotate turn" arrow>
                <IconButton
                  size="small"
                  aria-label="Annotate turn"
                  onClick={() => item.onAnnotate()}
                >
                  <Iconify icon="solar:chat-round-line-linear" width={12} />
                </IconButton>
              </Tooltip>
            )}
          </Stack>
          <SectionLabel>Arguments</SectionLabel>
          <Fields value={callArgs(call)} query={query} empty="None" />
          <Box sx={{ mt: 1 }}>
            <SectionLabel>Result</SectionLabel>
            {error ? (
              <Typography
                sx={{
                  typography: "s3",
                  fontFamily: MONO,
                  color: "status.danger.fg",
                  bgcolor: "status.danger.bg",
                  px: 1,
                  py: 0.5,
                  borderRadius: "4px",
                  overflowWrap: "anywhere",
                }}
              >
                {highlightMatches(error, query)}
              </Typography>
            ) : (
              <Fields
                value={callResult(call)}
                query={query}
                empty="No result"
              />
            )}
          </Box>
        </Box>
      )}
    </Box>
  );
}
ToolCallRow.propTypes = {
  item: PropTypes.shape({
    call: PropTypes.object.isRequired,
    time: PropTypes.string,
    start: PropTypes.number,
    label: PropTypes.string,
    onAnnotate: PropTypes.func,
  }).isRequired,
  query: PropTypes.string,
  showTime: PropTypes.bool,
  first: PropTypes.bool,
  onSeek: PropTypes.func,
};

/**
 * A run of tool calls between two messages, as one row that opens into one
 * line per call. Small runs, runs with a failed call and runs the search
 * matches open on their own. Shared by the chat and voice transcripts.
 */
const ToolCallGroup = forwardRef(function ToolCallGroup(
  { items, query = "", active = false, focused = false, onSeek },
  ref,
) {
  const calls = items.map((i) => i.call);
  const failed = calls.filter((c) => callError(c)).length;
  const names = namesSummary(calls);
  const [clipped, setClipped] = useState(false);
  const matched = calls.some((c) => callMatches(c, query));
  const [open, setOpen] = useState(
    () => items.length <= OPEN_UP_TO || failed > 0 || matched,
  );
  useEffect(() => {
    if (matched) setOpen(true);
  }, [matched]);
  const showTime = items.some((i) => i.time);
  const onlyTools = items.every((i) => !i.label || i.label === "Tool call");
  const noun = onlyTools ? "tool call" : "step";
  const times = items.map((i) => i.time).filter(Boolean);
  const range =
    times.length && times[0] !== times[times.length - 1]
      ? `${times[0]}–${times[times.length - 1]}`
      : times[0];
  const single = items.length === 1;

  return (
    <Box
      ref={ref}
      data-testid="tool-call-group"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "6px",
        overflow: "hidden",
        bgcolor: active ? "status.discovery.bg" : "background.paper",
        ...(focused && {
          outline: "2px solid",
          outlineColor: "primary.main",
          outlineOffset: -2,
        }),
      }}
    >
      {!single && (
        <ButtonBase
          aria-expanded={open}
          onClick={() => setOpen((o) => !o)}
          sx={{
            width: "100%",
            minHeight: 32,
            px: 1.25,
            gap: 1,
            justifyContent: "flex-start",
            textAlign: "left",
            "&:hover": { bgcolor: "action.hover" },
          }}
        >
          <Chevron open={open} />
          <Iconify
            icon="solar:code-linear"
            width={14}
            sx={{ color: "text.subtitle", flexShrink: 0 }}
          />
          <Typography sx={{ typography: "s2", fontWeight: 500, flexShrink: 0 }}>
            {items.length} {noun}s
          </Typography>
          {failed > 0 && (
            <Typography
              sx={{
                typography: "s3",
                color: "status.danger.fg",
                flexShrink: 0,
              }}
            >
              {failed} failed
            </Typography>
          )}
          <Tooltip
            title={clipped ? names : ""}
            placement="bottom-start"
            enterDelay={300}
          >
            <Typography
              noWrap
              onMouseEnter={(e) =>
                setClipped(
                  e.currentTarget.scrollWidth > e.currentTarget.clientWidth,
                )
              }
              sx={{
                typography: "s3",
                fontFamily: MONO,
                color: "text.subtitle",
                flex: 1,
                minWidth: 0,
              }}
            >
              {names}
            </Typography>
          </Tooltip>
          {range && (
            <Typography
              sx={{
                typography: "s3",
                color: "text.subtitle",
                fontVariantNumeric: "tabular-nums",
                flexShrink: 0,
              }}
            >
              {range}
            </Typography>
          )}
        </ButtonBase>
      )}
      {(open || single) && (
        <Box
          sx={{
            ...(!single && { borderTop: "1px solid", borderColor: "divider" }),
          }}
        >
          {items.map((item, index) => (
            <ToolCallRow
              key={item.id ?? index}
              item={item}
              query={query}
              showTime={showTime}
              first={index === 0}
              onSeek={onSeek}
            />
          ))}
        </Box>
      )}
    </Box>
  );
});

ToolCallGroup.propTypes = {
  // One entry per call, in order: the call, its time label and audio start.
  items: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
      call: PropTypes.object.isRequired,
      time: PropTypes.string,
      start: PropTypes.number,
      label: PropTypes.string,
      onAnnotate: PropTypes.func,
    }),
  ).isRequired,
  query: PropTypes.string,
  // The recording is playing inside this run.
  active: PropTypes.bool,
  focused: PropTypes.bool,
  onSeek: PropTypes.func,
};

export default ToolCallGroup;
