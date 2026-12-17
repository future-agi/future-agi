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
import { readTopicFilter, withoutTopicFilter } from "./topicSessionsLink";

// Above the Sessions or Trace list opened from a topic: the "Topic is
// <name> ×" chip (removing it shows every row again), "3,920 sessions · 7%"
// with Open topic, and Back to topic. While the topic still sorts its last
// 30 days, an indeterminate bar says "Sorting into <topic>…" with Show all
// sessions.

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
      { replace: true },
    );
    enqueueSnackbar("Topic filter removed", { variant: "info" });
  };
  const shareTip =
    meta && Number.isFinite(meta.total)
      ? `${formatPercent(meta.share ?? 0)} of all ${formatCount(meta.total)} sorted ${units} in this time range${meta.truncated ? ". The newest 10,000 are listed." : "."}`
      : null;
  return (
    <Stack gap={1} sx={{ px: 2, pb: 1 }} data-testid="topic-filter-bar">
      <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
        {filtered ? (
          <Chip
            size="small"
            color="primary"
            variant="outlined"
            icon={<Iconify icon="solar:hashtag-square-linear" width={14} />}
            label={`Topic is ${name}`}
            onDelete={clear}
            sx={{ maxWidth: 360 }}
          />
        ) : (
          <Typography variant="s1" color="text.secondary">
            {`This list shows every ${units.replace(/s$/, "")}: it can't be narrowed to ${name} yet.`}
          </Typography>
        )}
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
            startIcon={<Iconify icon="solar:arrow-left-linear" width={14} />}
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
