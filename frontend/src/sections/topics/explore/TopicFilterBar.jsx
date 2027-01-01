import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink, useLocation, useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  Chip,
  LinearProgress,
  Link,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { useTopicFilterMeta } from "./topicFilterStore";
import {
  readTopicFilter,
  sliceChips,
  withTopicSlice,
  withoutTopicFilter,
} from "./topicSessionsLink";

// Above the Sessions or Trace list opened from a topic: the "Topic is
// <name> ×" chip (removing it shows every row again), "3,920 sessions · 7%"
// with Open topic, and Back to topic. While the topic still sorts its last
// 30 days, an indeterminate bar says "Sorting into <topic>…" with Show all
// sessions.

// The most units a topic-filtered list holds when the server names no cap.
const MAX_LISTED = 10000;

// The bar only reads the router once the address carries a topic, so the
// lists draw as before everywhere else.
export default function TopicFilterBar({ list = "sessions", filtered = true }) {
  if (!readTopicFilter(globalThis.location?.search)) return null;
  return <Bar list={list} filtered={filtered} />;
}
TopicFilterBar.propTypes = {
  // Which list this sits over: "sessions" or "traces".
  list: PropTypes.oneOf(["sessions", "traces"]),
  // False where the list can't be narrowed to a topic (a voice project's
  // calls): the bar says so instead of naming a filter.
  filtered: PropTypes.bool,
};

function Bar({ list, filtered }) {
  const location = useLocation();
  const navigate = useNavigate();
  const meta = useTopicFilterMeta((state) => state[list]);
  const filter = readTopicFilter(location.search);
  if (!filter) return null;
  const units = meta?.units || (list === "sessions" ? "sessions" : "traces");
  const name = meta?.name || filter.name || "this topic";
  const clear = () => {
    navigate(
      {
        pathname: location.pathname,
        search: withoutTopicFilter(location.search),
      },
      { replace: true, state: location.state },
    );
    enqueueSnackbar("Topic filter removed", { variant: "info" });
  };
  // Trace lists traces, not sessions: its line says how many traces it
  // shows ("showing 16 traces"; "26+" while the list knows only a lower
  // bound), and its tooltip words its cap as sessions.
  const traces = list === "traces";
  // How many of the topic's newest units the list holds: the server's own
  // (Trace holds its newest 1,500), else the lists' 10,000.
  const held = meta?.cap ?? MAX_LISTED;
  // A lower bound of 0 says nothing yet (a page that failed or is still
  // loading), so the line says nothing about the rows either.
  const atLeast = meta?.listedAtLeast > 0 ? meta.listedAtLeast : null;
  let traceRows = null;
  if (traces && meta && Number.isFinite(meta.listed))
    traceRows = `${formatCount(meta.listed)} ${meta.listed === 1 ? "trace" : "traces"}`;
  else if (traces && atLeast) traceRows = `${formatCount(atLeast)}+ traces`;
  // A list holding fewer rows than the topic counts says so on the line, so
  // "72 sessions" never sits over 3 rows unexplained.
  const short =
    !traces &&
    meta &&
    Number.isFinite(meta.listed) &&
    Number.isFinite(meta.matched) &&
    meta.listed < Math.min(meta.matched, meta.truncated ? held : Infinity);
  const cap = meta?.truncated ? held : null;
  let shownTip = "";
  if (meta && traces)
    shownTip = `${cap ? ` The list holds the traces of its newest ${formatCount(cap)} ${units}.` : ""}${traceRows ? ` ${traceRows} are shown.` : ""}`;
  else if (meta && short)
    shownTip = ` ${formatCount(meta.listed)} of them have traces in this list's time range and are shown.`;
  else if (meta && cap)
    shownTip = ` The newest ${formatCount(cap)} ${units} are listed.`;
  else if (meta && Number.isFinite(meta.listed))
    shownTip = ` Showing all ${formatCount(meta.listed)}.`;
  // A list paged by cursor knows only the rows it has read so far: the
  // design's "showing the latest N", with N the rows read.
  if (meta && !traces && !short && atLeast)
    shownTip += ` Showing the latest ${formatCount(atLeast)} so far; more load as you scroll.`;
  const shareTip =
    meta && Number.isFinite(meta.total)
      ? `${formatPercent(meta.share ?? 0)} of all ${formatCount(meta.total)} sorted ${units} in this time range.${shownTip}`
      : null;
  return (
    <Stack gap={1} sx={{ px: 2, pb: 1 }} data-testid="topic-filter-bar">
      <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
        {filtered ? (
          <Chip
            size="small"
            color="primary"
            variant="outlined"
            icon={<Iconify icon="solar:hashtag-square-linear" width={13} />}
            label={`Topic is ${name}`}
            onDelete={clear}
            sx={{ maxWidth: 360, "& .MuiChip-deleteIcon": { ml: 0.25 } }}
          />
        ) : (
          <Typography variant="s1" color="text.secondary">
            {`This list shows every ${units.replace(/s$/, "")}: it can't be narrowed to ${name} yet.`}
          </Typography>
        )}
        {/* The part of the topic Explore opened: how it ended, what users
            did, or one group. Its × keeps the topic and the rest. */}
        {filtered &&
          sliceChips(filter.slice).map((chip) => (
            <Chip
              key={chip.key}
              size="small"
              variant="outlined"
              label={chip.label}
              onDelete={() =>
                navigate(
                  {
                    pathname: location.pathname,
                    search: withTopicSlice(location.search, chip.rest),
                  },
                  { replace: true, state: location.state },
                )
              }
              sx={{ maxWidth: 360 }}
            />
          ))}
        {filtered && meta && Number.isFinite(meta.matched) && !meta.sorting && (
          <Tooltip title={shareTip || ""} arrow describeChild>
            <Typography
              variant="s1"
              color="text.secondary"
              data-testid="topic-filter-count"
            >
              {formatCount(meta.matched)} {units}
              {Number.isFinite(meta.share)
                ? ` · ${formatPercent(meta.share)}`
                : ""}
              {short ? ` · showing ${formatCount(meta.listed)}` : ""}
              {/* The list stops at its newest 10,000: the line says so. A
                  list paged by cursor says it in its tooltip instead. */}
              {!short && !traces && !atLeast && cap && meta.matched > cap
                ? ` · showing newest ${formatCount(cap)}`
                : ""}
              {traceRows ? ` · showing ${traceRows}` : ""}
            </Typography>
          </Tooltip>
        )}
        {filter.back && (
          <Link
            component={RouterLink}
            to={filter.back}
            variant="s1"
            underline="hover"
          >
            Open topic
          </Link>
        )}
        <Box sx={{ flex: 1 }} />
        {filter.back && (
          <Button
            component={RouterLink}
            to={filter.back}
            size="small"
            variant="outlined"
            color="inherit"
            startIcon={<Iconify icon="solar:arrow-left-linear" width={13} />}
          >
            Back to topic
          </Button>
        )}
      </Stack>
      {filtered && meta?.sorting && (
        <Stack gap={0.75} data-testid="topic-filter-sorting">
          <LinearProgress aria-label={`Sorting into ${name}`} />
          <Stack direction="row" alignItems="center" gap={1}>
            <Typography variant="s1" color="text.secondary" sx={{ flex: 1 }}>
              Sorting into {name}… The list fills in as sessions are sorted.
            </Typography>
            <Button size="small" variant="text" onClick={clear}>
              Show all {units}
            </Button>
          </Stack>
        </Stack>
      )}
    </Stack>
  );
}
Bar.propTypes = {
  list: PropTypes.string.isRequired,
  filtered: PropTypes.bool,
};
