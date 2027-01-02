import React, { useId } from "react";
import PropTypes from "prop-types";
import { Box, Button, Divider, Typography } from "@mui/material";
import { useLocation, useNavigate } from "react-router-dom";
import Iconify from "src/components/iconify";
import { useObserveProjectList } from "src/api/errorFeed/error-feed";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import {
  unitWords,
  useTopicsConfig,
} from "src/sections/topics/explore/api/configApi";
import { HUB_TABS, hubPath } from "./insightsHubLinks";

// "How Topics counts {project}", under the hand-offs in the hub's "How they
// fit together" popover on a project's Topics tab: what Topics read this
// week, the summaries and topics that made, how soon a new unit is sorted,
// and a way to its settings. Every number is the project's Topics settings
// read (E01); nothing shows while it loads, fails, or Topics is off or still
// a preview.

const HIDDEN_STATUSES = new Set(["off", "previewing"]);
const NO_COUNT = "—";
const NUMBER = { fontVariantNumeric: "tabular-nums" };
// What the nightly run does by itself. Only a model adds topics.
const nightlyNote = (config) =>
  config.reading_mode === "basic"
    ? "Once a night it looks for new groups. New topics wait for your review, and Topics never overrides your renames and merges."
    : `Once a night it looks for new groups. It adds topics while many ${unitWords(config).many} are in none; a single group that grows waits for your review. Topics never overrides your renames and merges.`;

// The lenses Topics sorts into: turned on, and not the map's own.
function groupingsOf(config) {
  return (config?.lenses ?? []).filter(
    (lens) => lens && lens.enabled !== false && !lens.map_only,
  );
}

// A quiet time as "1 min", "10 min" or "1 h"; null when unknown.
function readinessText(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value <= 0) return null;
  const minutes = Math.max(1, Math.round(value / 60));
  if (minutes < 60) return `${minutes} min`;
  return `${Math.round(minutes / 60)} h`;
}

// The Topics pages' number style: 184,230.
const countText = (value) =>
  Number.isFinite(value) ? value.toLocaleString("en-US") : NO_COUNT;
const plural = (count, one, many) => (count === 1 ? one : many);

// The four numbers, each `{ icon, value, label }`.
function topicsHowSteps(config) {
  const units = unitWords(config);
  const sorted = config?.coverage?.sessions_sorted;
  const read = Number.isFinite(sorted) ? sorted : null;
  const groupings = groupingsOf(config);
  const counts = config?.topics_per_lens ?? {};
  const topicCounts = groupings.map((lens) => Number(counts[lens.id]) || 0);
  const topics = topicCounts.reduce((sum, count) => sum + count, 0);
  const perLens = groupings
    .map((lens, i) => `${topicCounts[i]} in ${lens.name || lens.id}`)
    .join(", ");
  const readiness = readinessText(config?.readiness_s);
  const each =
    groupings.length === 1
      ? "for its 1 grouping"
      : `for each of the ${groupings.length} groupings`;
  return [
    {
      icon: "solar:chat-line-linear",
      value: countText(read),
      label: `${units.many} read this week`,
    },
    {
      icon: "solar:notes-linear",
      value: countText(read === null ? null : read * groupings.length),
      label: `one-line summaries: one per ${units.one} ${each}`,
    },
    {
      icon: "solar:widget-4-linear",
      value: countText(topics),
      label: perLens || "No groupings on",
    },
    {
      icon: "solar:clock-circle-linear",
      value: readiness ? `~${readiness}` : NO_COUNT,
      label: `until a new ${units.one} is sorted`,
    },
  ];
}

function Step({ icon, value, label }) {
  return (
    <Box
      component="li"
      sx={{ display: "flex", flexDirection: "column", gap: 0.75, minWidth: 0 }}
    >
      <Box
        aria-hidden
        sx={{
          width: 28,
          height: 28,
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          bgcolor: "background.paper",
          color: "text.primary",
        }}
      >
        <Iconify icon={icon} width={14} />
      </Box>
      <Typography
        variant="l3"
        component="span"
        sx={{ display: "block", fontWeight: 600, ...NUMBER }}
      >
        {value}
      </Typography>
      <Typography
        variant="s3"
        component="span"
        sx={{ display: "block", color: "text.secondary" }}
      >
        {label}
      </Typography>
    </Box>
  );
}

Step.propTypes = {
  icon: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
};

const QUIET = { upgradeRefusalHandled: true };

export default function HubTopicsHow({ projectId, onClose }) {
  const headingId = useId();
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const canWrite = useCanStartRuns();
  const configQuery = useTopicsConfig(projectId, QUIET);
  const projects = useObserveProjectList();
  const config = configQuery.data;

  if (
    configQuery.isLoading ||
    configQuery.isError ||
    !config ||
    HIDDEN_STATUSES.has(config.status)
  ) {
    return null;
  }

  const name =
    projects.data?.find((project) => project.value === projectId)?.label ||
    "this project";
  const groupings = groupingsOf(config).length;
  const review = Number(config.review_count) || 0;
  const footer = `${groupings} ${plural(groupings, "grouping", "groupings")} on · ${review} new ${plural(review, "topic", "topics")} waiting in Review new topics`;
  // The Topics tab opens its settings for ?settings=1. On the tab itself its
  // lens, period and filters stay; from a topic page it opens the tab.
  const openSettings = () => {
    onClose();
    const tabPath = hubPath(projectId, HUB_TABS.TOPICS);
    const onTab = pathname.replace(/\/$/, "") === tabPath;
    const next = new URLSearchParams(onTab ? search : "");
    next.set("settings", "1");
    navigate(`${tabPath}?${next}`);
  };

  return (
    <Box component="section" aria-labelledby={headingId}>
      <Divider sx={{ my: 1.5 }} />
      <Typography
        id={headingId}
        variant="m3"
        component="h3"
        sx={{ fontWeight: 600, color: "text.primary", mb: 1.5 }}
      >
        {`How Topics counts ${name}`}
      </Typography>
      <Box
        component="ul"
        aria-label="What Topics counted"
        sx={{
          listStyle: "none",
          m: 0,
          p: 0,
          display: "grid",
          gridTemplateColumns: {
            xs: "repeat(2, minmax(0, 1fr))",
            sm: "repeat(4, minmax(0, 1fr))",
          },
          gap: 2,
        }}
      >
        {topicsHowSteps(config).map((step) => (
          <Step key={step.icon} {...step} />
        ))}
      </Box>
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          gap: 1,
          mt: 2,
          color: "text.secondary",
        }}
      >
        <Iconify
          icon="solar:moon-linear"
          width={13}
          sx={{ flexShrink: 0, mt: 0.25 }}
        />
        <Typography variant="s3" component="p" sx={{ m: 0 }}>
          {nightlyNote(config)}
        </Typography>
      </Box>
      <Divider sx={{ my: 1.5 }} />
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
        }}
      >
        <Typography
          variant="s3"
          component="p"
          sx={{ m: 0, color: "text.secondary", ...NUMBER }}
        >
          {footer}
        </Typography>
        {canWrite && (
          <Button
            variant="text"
            color="inherit"
            size="small"
            onClick={openSettings}
          >
            Open Settings
          </Button>
        )}
      </Box>
    </Box>
  );
}

HubTopicsHow.propTypes = {
  projectId: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};
