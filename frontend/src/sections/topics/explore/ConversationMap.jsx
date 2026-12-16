import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  MenuItem,
  Select,
  Skeleton,
  Slider,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { seriesColor } from "src/theme/data-colors";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { Swatch } from "src/sections/projects/Insights/parts";
import {
  releaseLabel,
  useReleaseMarkers,
  utcDay,
} from "src/sections/topics/why/releaseMarkers";
import { useRunUnits } from "./useRunUnits";
import OutcomeBar from "./OutcomeBars";
import ConversationPlot from "./ConversationPlot";
import { saveCsv } from "./topicsCsv";
import {
  OUTCOMES,
  failureSplit,
  isTroubled,
  mapFields,
  mapBuckets,
  mapValue,
  mapVersions,
  regroup,
  selectionCsv,
} from "./mapEvidence";
import {
  buildClusters,
  HOME,
  summarizePoints,
  zoomCamera,
} from "./conversationLayout";

const DAY = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  timeZone: "UTC",
});
const formatDay = (day) => DAY.format(new Date(day));
const EMPTY = [];
const row = {
  direction: "row",
  alignItems: "center",
  flexWrap: "wrap",
  gap: 1,
};

// A release's day among the timeline's days, or -1.
const releaseIndex = (days, release) => {
  const key = new Date(release.t).toISOString().slice(0, 10);
  return days.findIndex((day) => String(day).slice(0, 10) === key);
};

function MapTimeline({ days, versions, releases = EMPTY, index, onIndex }) {
  const [playing, setPlaying] = useState(false);
  const end = days.length - 1;
  // The project's recorded releases on the scrubber, each a dashed tick
  // labelled "Prompt v2.4 · Nov 24" that moves the scrubber to its day.
  const released = releases
    .map((release) => ({ release, i: releaseIndex(days, release) }))
    .filter(({ i }) => i >= 0);
  useEffect(() => {
    if (!playing) return undefined;
    if (index >= end) {
      setPlaying(false);
      return undefined;
    }
    const timer = setTimeout(() => onIndex(index + 1), 850);
    return () => clearTimeout(timer);
  }, [playing, index, end, onIndex]);
  if (end < 1) return null;
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={2}
      sx={{ px: 1.5, py: 0.75, borderTop: "1px solid", borderColor: "divider" }}
    >
      <IconButton
        size="small"
        aria-label={playing ? "Pause timeline" : "Play timeline"}
        onClick={() => {
          if (index >= end) onIndex(0);
          setPlaying(!playing);
        }}
      >
        <Iconify
          icon={playing ? "solar:pause-linear" : "solar:play-linear"}
          width={16}
        />
      </IconButton>
      <Typography variant="s1" color="text.secondary" noWrap>
        {formatDay(days[0])}
      </Typography>
      <Box sx={{ flex: 1, minWidth: 0, position: "relative" }}>
        {released.length > 0 && (
          <Box
            data-testid="map-release-ticks"
            sx={{
              display: { xs: "none", md: "block" },
              height: 16,
              position: "relative",
            }}
          >
            {released.map(({ release, i }) => (
              <Tooltip
                key={release.id ?? `${release.name}-${release.t}`}
                title={`Released ${utcDay(release.t)}. Show sessions through that day.`}
                describeChild
              >
                <ButtonBase
                  sx={{
                    position: "absolute",
                    left: `${(100 * i) / end}%`,
                    transform: i > end * 0.8 ? "translateX(-100%)" : undefined,
                    borderLeft: i <= end * 0.8 ? "1px dashed" : undefined,
                    borderRight: i > end * 0.8 ? "1px dashed" : undefined,
                    borderColor: "text.secondary",
                    borderRadius: 0,
                    height: 18,
                    px: 0.5,
                    whiteSpace: "nowrap",
                    maxWidth: "40%",
                  }}
                  onClick={() => {
                    setPlaying(false);
                    onIndex(i);
                  }}
                >
                  <Typography variant="s1" color="text.secondary" noWrap>
                    {releaseLabel(release)}
                  </Typography>
                </ButtonBase>
              </Tooltip>
            ))}
          </Box>
        )}
        {versions.length > 1 && (
          <Box sx={{ display: { xs: "none", md: "block" }, height: 16 }}>
            {versions.slice(1).map((item) => {
              const i = days.indexOf(item.date);
              if (i < 0) return null;
              return (
                <Tooltip
                  key={item.date}
                  title={`${item.label} · first seen ${formatDay(item.date)}`}
                  describeChild
                >
                  <ButtonBase
                    sx={{
                      position: "absolute",
                      left: `${(100 * i) / end}%`,
                      transform:
                        i > end * 0.8 ? "translateX(-100%)" : undefined,
                      borderLeft: i <= end * 0.8 ? "1px dashed" : undefined,
                      borderRight: i > end * 0.8 ? "1px dashed" : undefined,
                      borderRadius: 0,
                      height: 18,
                      whiteSpace: "nowrap",
                      maxWidth: "40%",
                    }}
                    onClick={() => {
                      setPlaying(false);
                      onIndex(i);
                    }}
                  >
                    <Typography variant="s1" noWrap>
                      {item.label}
                    </Typography>
                  </ButtonBase>
                </Tooltip>
              );
            })}
          </Box>
        )}
        <Slider
          size="small"
          aria-label="Include sessions through"
          min={0}
          max={end}
          value={index}
          marks={end < 30}
          valueLabelDisplay="auto"
          getAriaValueText={(i) => formatDay(days[i])}
          valueLabelFormat={(i) => formatDay(days[i])}
          onChange={(_, i) => {
            setPlaying(false);
            onIndex(i);
          }}
          sx={{ display: "block" }}
        />
      </Box>
      <Typography variant="s1" noWrap>
        {index === end
          ? formatDay(days[end])
          : `Through ${formatDay(days[index])}`}
      </Typography>
    </Stack>
  );
}

MapTimeline.propTypes = {
  days: PropTypes.array.isRequired,
  versions: PropTypes.array.isRequired,
  /** The project's releases in the map's days: `[{ id, name, t }]`. */
  releases: PropTypes.array,
  index: PropTypes.number.isRequired,
  onIndex: PropTypes.func.isRequired,
};

// The scrubber with the project's recorded releases in the map's days
// (`releasesOf`, `{ projectId, start, end }`), read as the explainer's
// charts read them.
function ReleaseTimeline({ releasesOf, ...timeline }) {
  const releases = useReleaseMarkers(releasesOf.projectId, {
    start: releasesOf.start,
    end: releasesOf.end,
  });
  return <MapTimeline {...timeline} releases={releases} />;
}

ReleaseTimeline.propTypes = {
  releasesOf: PropTypes.shape({
    projectId: PropTypes.string.isRequired,
    start: PropTypes.string,
    end: PropTypes.string,
  }).isRequired,
};

function ClusterPanel({
  topic,
  points,
  total,
  fields,
  onFollow,
  onSelect,
  pinned,
  onClose,
  onOpenTopic,
  onOpenExample,
}) {
  const { sessions, outcomes, subtopics } = useMemo(
    () => summarizePoints(points),
    [points],
  );
  const versions = useMemo(() => mapVersions(points, fields), [points, fields]);
  const failing = useMemo(() => points.filter(isTroubled), [points]);
  const contrast = useMemo(
    () => (failing.length ? failureSplit(points, fields) : null),
    [points, fields, failing],
  );
  const next = fields.find(
    (f) =>
      ["behaviour", "tool_name", "outcome", "errors"].includes(f.id) &&
      points.some((p) => mapValue(p, f) != null),
  );
  const links = useMemo(() => {
    if (topic.grouping || !["behaviour", "tool_name"].includes(next?.id))
      return [];
    const counts = new Map();
    for (const p of points) {
      const name = mapValue(p, next);
      if (name) counts.set(name, (counts.get(name) ?? 0) + 1);
    }
    return [...counts].sort((a, b) => b[1] - a[1]).slice(0, 3);
  }, [next, topic.grouping, points]);
  const measured = !topic.basic && outcomes.unclear < sessions;
  const current = points.find((p) => p.id === pinned);
  // Cover different conversations even when summaries repeat verbatim.
  const examples = current ? [current] : [];
  if (!current) {
    const seen = new Set();
    for (const point of points) {
      const label = point.label?.trim().toLowerCase();
      if (!label || seen.has(label)) continue;
      seen.add(label);
      examples.push(point);
      if (examples.length === 3) break;
    }
  }
  return (
    <Stack
      component="aside"
      aria-label="Cluster details"
      spacing={1.5}
      sx={{
        width: { xs: "100%", md: 306 },
        flexShrink: 0,
        minWidth: 0,
        p: 2,
        border: "1px solid",
        borderRadius: 1,
        bgcolor: "background.paper",
        m: { md: 1 },
        borderColor: { xs: "divider", md: "divider" },
        overflowY: "auto",
        "& > *": { flexShrink: 0 },
        maxHeight: { md: "clamp(410px, 48vh, 540px)" },
      }}
    >
      <Stack
        direction="row"
        alignItems="flex-start"
        justifyContent="space-between"
        gap={1}
      >
        <Typography
          variant="m3"
          sx={{ fontWeight: 600, overflowWrap: "anywhere" }}
        >
          {topic.name}
        </Typography>
        <IconButton size="small" aria-label="Close cluster" onClick={onClose}>
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Stack>
      <Stack {...row} justifyContent="space-between">
        <Typography variant="s1">
          {formatCount(sessions)}{" "}
          {topic.sampled
            ? sessions === 1
              ? "example"
              : "examples"
            : sessions === 1
              ? "session"
              : "sessions"}
          {" · "}
          {formatPercent(sessions / total)} of map
        </Typography>
        {measured && (
          <Typography variant="s1" color="text.secondary">
            {formatPercent(outcomes.resolved / sessions)} resolved
          </Typography>
        )}
      </Stack>
      {measured && (
        <OutcomeBar topic={{ ...topic, outcomes, sessions }} max={sessions} />
      )}
      {current && (
        <Stack spacing={0.5} component="dl">
          {fields.map((dimension) => {
            const value = mapValue(current, dimension);
            if (!value) return null;
            return (
              <Stack
                key={dimension.id}
                direction="row"
                justifyContent="space-between"
                spacing={1}
              >
                <Typography
                  variant="s1"
                  component="dt"
                  color="text.secondary"
                  sx={{ flexShrink: 0 }}
                >
                  {dimension.name}
                </Typography>
                <Typography
                  variant="s1"
                  component="dd"
                  sx={{ textAlign: "right", overflowWrap: "anywhere" }}
                >
                  {value}
                </Typography>
              </Stack>
            );
          })}
        </Stack>
      )}
      {versions.length > 1 &&
        versions.every((v) => Number.isFinite(v.resolution)) && (
          <Stack spacing={0.5}>
            <Typography variant="s1" sx={{ fontWeight: 600 }}>
              Resolution by version
            </Typography>
            {versions.map((item) => (
              <Tooltip
                key={item.date}
                describeChild
                title={`${formatCount(item.sessions)} in sample · first seen ${formatDay(item.date)}`}
              >
                <Stack direction="row" alignItems="center" spacing={1}>
                  <Typography variant="s1" noWrap sx={{ width: 104 }}>
                    {item.label}
                  </Typography>
                  <Box
                    sx={{
                      flex: 1,
                      height: 5,
                      bgcolor: "action.hover",
                      borderRadius: 1,
                      overflow: "hidden",
                    }}
                  >
                    <Box
                      sx={{
                        width: `${item.resolution * 100}%`,
                        bgcolor: "status.success.solid",
                        height: "100%",
                      }}
                    />
                  </Box>
                  <Typography
                    variant="s1"
                    sx={{ width: 36, textAlign: "right" }}
                  >
                    {formatPercent(item.resolution)}
                  </Typography>
                </Stack>
              </Tooltip>
            ))}
          </Stack>
        )}
      {measured && failing.length > 0 && (
        <Stack
          spacing={0.5}
          sx={{
            p: 1.25,
            bgcolor: "status.danger.bg",
            borderLeft: "2px solid",
            borderColor: "status.danger.solid",
          }}
        >
          <Typography variant="s1" sx={{ fontWeight: 600 }}>
            Unresolved or escalated
          </Typography>
          {contrast ? (
            <>
              <Typography variant="s1" sx={{ overflowWrap: "anywhere" }}>
                {contrast.field} · {contrast.name}
              </Typography>
              <Typography variant="s1" color="text.secondary">
                {formatPercent(contrast.rate)} of {formatCount(contrast.n)}
                {" vs "}
                {formatPercent(contrast.rest)} of {formatCount(contrast.others)}{" "}
                with other recorded values
              </Typography>
            </>
          ) : (
            <Typography variant="s1" color="text.secondary">
              {formatCount(failing.length)} of {formatCount(sessions)} in this
              group
            </Typography>
          )}
          <Button
            size="small"
            color="inherit"
            sx={{ alignSelf: "flex-end" }}
            onClick={() => onSelect(contrast?.failing ?? failing)}
          >
            Select {formatCount(contrast?.failing.length ?? failing.length)} on
            map
          </Button>
        </Stack>
      )}
      {links.length > 0 && (
        <Stack spacing={0.5}>
          <Typography variant="s1" sx={{ fontWeight: 600 }}>
            {next.name}
          </Typography>
          {links.map(([name, n]) => (
            <Stack
              key={name}
              direction="row"
              spacing={1}
              justifyContent="space-between"
            >
              <Typography variant="s1" sx={{ overflowWrap: "anywhere" }}>
                {name}
              </Typography>
              <Typography variant="s1" color="text.secondary">
                {formatPercent(n / sessions)}
              </Typography>
            </Stack>
          ))}
        </Stack>
      )}
      {next && !topic.grouping && (
        <Button
          size="small"
          variant="outlined"
          onClick={() => onFollow(next, points)}
        >
          {next.id === "behaviour"
            ? "See what the AI did"
            : next.id === "tool_name"
              ? "Follow by tool called"
              : next.id === "outcome"
                ? "See how these ended"
                : "Inspect execution errors"}
        </Button>
      )}
      {subtopics.length > 0 && (
        <Stack spacing={0.75}>
          <Typography variant="s1" sx={{ fontWeight: 600 }}>
            {topic.grouping ? "Source topics" : "Subtopics"}
          </Typography>
          {subtopics.slice(0, 3).map((child) => (
            <Stack
              key={child.id}
              direction="row"
              alignItems="center"
              gap={1}
              justifyContent="space-between"
            >
              <Typography variant="s1" sx={{ overflowWrap: "anywhere" }}>
                {child.name}
              </Typography>
              <Typography variant="s1" color="text.secondary">
                {formatCount(child.count)} ·{" "}
                {formatPercent(child.count / sessions)}
              </Typography>
            </Stack>
          ))}
        </Stack>
      )}
      {examples.length > 0 && (
        <Stack spacing={0.75}>
          <Typography variant="s1" sx={{ fontWeight: 600 }}>
            {current ? "Selected session" : "Example sessions"}
          </Typography>
          {examples.map((point) => (
            <Box key={point.id}>
              <Typography
                component="div"
                variant="s1"
                sx={{
                  display: "-webkit-box",
                  WebkitLineClamp: current ? 5 : 2,
                  WebkitBoxOrient: "vertical",
                  overflow: "hidden",
                  overflowWrap: "anywhere",
                }}
              >
                {point.label || "Session"}
              </Typography>
              {onOpenExample &&
                (!point.source.sampled || point.source.topic_id) && (
                  <Button
                    size="small"
                    onClick={() => onOpenExample(point.source, point.id)}
                  >
                    View session{point.day ? ` · ${formatDay(point.day)}` : ""}
                  </Button>
                )}
            </Box>
          ))}
        </Stack>
      )}
      <Box sx={{ flex: 1 }} />
      {topic.grouping ? (
        <Button
          size="small"
          variant="outlined"
          onClick={() => onFollow(null, points)}
        >
          Follow back to topics
        </Button>
      ) : (
        (!topic.sampled || topic.topic_id || topic.emerging) && (
          <Button
            size="small"
            variant="outlined"
            sx={{
              flexShrink: 0,
              position: "sticky",
              bottom: 0,
              bgcolor: "background.paper",
            }}
            onClick={() => onOpenTopic(topic)}
          >
            {topic.emerging ? "Review suggestion" : "Open topic"}
          </Button>
        )
      )}
    </Stack>
  );
}

ClusterPanel.propTypes = {
  topic: PropTypes.object.isRequired,
  points: PropTypes.array.isRequired,
  total: PropTypes.number.isRequired,
  fields: PropTypes.array.isRequired,
  onFollow: PropTypes.func.isRequired,
  onSelect: PropTypes.func.isRequired,
  pinned: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onOpenTopic: PropTypes.func.isRequired,
  onOpenExample: PropTypes.func,
};

const COLOR_NAMES = {
  outcome: OUTCOMES,
  sentiment: {
    positive: "Positive",
    neutral: "Neutral",
    negative: "Negative",
    unclear: "Unrated",
  },
};

export function MapView({
  model,
  shown,
  onOpenTopic,
  onOpenExample,
  releasesOf = null,
}) {
  const { days } = model;
  const theme = useTheme();
  const { status } = theme.palette;
  const [colorId, setMode] = useState("topic");
  const [fieldId, setFieldId] = useState("");
  const [is3d, setIs3d] = useState(true);
  const [spread, setSpread] = useState(true);
  const [camera, setCamera] = useState(HOME);
  const [selection, setSelection] = useState({});
  const [selecting, setSelecting] = useState(false);
  const [chosen, setChosen] = useState(null);
  const [through, setThrough] = useState(null);
  const index = Math.min(through ?? days.length - 1, days.length - 1);
  const sources = useMemo(() => {
    const ids = new Set(shown.map((t) => t.id));
    return model.groups.filter((g) => ids.has(g.topic.id));
  }, [model.groups, shown]);
  const fields = useMemo(() => mapFields(sources), [sources]);
  const versions = useMemo(
    () =>
      mapVersions(
        sources.flatMap((g) =>
          chosen ? g.points.filter((p) => chosen.has(p.id)) : g.points,
        ),
        fields,
      ),
    [sources, chosen, fields],
  );
  const field = fields.find((f) => f.id === fieldId);
  const colorFields = fields.filter((f) => f.id !== "outcome");
  const colorField = colorFields.find((f) => f.id === colorId);
  const mode = colorField || COLOR_NAMES[colorId] ? colorId : "topic";
  const bins = useMemo(() => {
    if (!colorField) return null;
    const byPoint = new Map();
    const labels = mapBuckets(sources, colorField).map(([name, points], i) => {
      const color = seriesColor(theme, i);
      points.forEach((p) => byPoint.set(p.id, color));
      return { name, color };
    });
    return { byPoint, labels };
  }, [sources, theme, colorField]);
  const groups = useMemo(() => regroup(sources, field), [sources, field]);
  const visible = useMemo(() => {
    const result = new Map();
    groups.forEach(({ topic, points }) => {
      const included = points.filter(
        (point) =>
          (!chosen || chosen.has(point.id)) &&
          (index === days.length - 1 ||
            (point.day && point.day <= days[index])),
      );
      if (included.length) result.set(topic.id, included);
    });
    return result;
  }, [groups, index, days, chosen]);
  const active = groups.filter(({ topic }) => visible.has(topic.id));
  const count = [...visible.values()].reduce(
    (sum, points) => sum + points.length,
    0,
  );
  const selected = active.find((g) => g.topic.id === selection.id)?.topic;
  const pick = (id, pinned) => setSelection({ id, pinned });
  const clear = () => setSelection({});
  const finishSelection = (ids) => {
    setChosen(ids);
    setSelecting(false);
    clear();
  };
  const selectPoints = (points) =>
    finishSelection(new Set(points.map((point) => point.id)));
  const follow = (next, points) => {
    setFieldId(next?.id ?? "");
    selectPoints(points);
    setCamera(HOME);
  };
  const colors = {
    resolved: status.success.solid,
    partial: status.success.border,
    escalated: status.warning.solid,
    unresolved: status.danger.solid,
    positive: status.success.solid,
    neutral: status.warning.solid,
    negative: status.danger.solid,
    unclear: status.neutral.border,
  };
  const shortcut = active
    .map(({ topic }) => ({
      topic,
      ...summarizePoints(visible.get(topic.id)),
    }))
    .sort((a, b) => b.sessions - a.sessions);
  const legend =
    bins?.labels ??
    Object.entries(COLOR_NAMES[mode] ?? {}).map(([key, name]) => ({
      name,
      color: colors[key],
    }));
  const largest = shortcut[0];
  const troubled = shortcut
    .filter((s) => s.outcomes.unresolved > 0)
    .sort((a, b) => b.outcomes.unresolved - a.outcomes.unresolved)[0];
  const fresh = shortcut.find((s) => s.topic.chips?.includes("new"));
  const actions = [
    ["Most sessions", largest === troubled ? null : largest],
    ["Most unresolved", troubled],
    ["New", fresh],
  ].filter(([, item]) => item);
  const canColor = (key) =>
    groups.some((g) => g.points.some((p) => p[key] !== "unclear"));
  const method = field
    ? "These are the same mapped sessions, grouped by the recorded value. Distances between groups have no meaning."
    : model.spatial
      ? "Each dot represents one mapped example. Nearby examples have similar embeddings. Group size and outcomes describe the visible sample."
      : "Each dot is one sampled session. The report groups sessions by topic and subtopic. Distances between groups have no meaning.";
  const gestures = is3d ? "Drag to rotate · Shift-drag to pan" : "Drag to pan";

  return (
    <Box
      component="section"
      aria-label="Conversation map"
      onKeyDown={(event) => {
        if (event.key !== "Escape") return;
        if (selecting) setSelecting(false);
        else if (selected) clear();
        else setChosen(null);
      }}
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
      }}
    >
      <Stack {...row} sx={{ px: 1.5, py: 1 }}>
        {fields.length > 0 && (
          <Select
            size="small"
            displayEmpty
            value={field?.id ?? ""}
            inputProps={{ "aria-label": "Map of" }}
            sx={{ maxWidth: "100%" }}
            renderValue={() => (
              <>
                <Box component="span" sx={{ color: "text.secondary" }}>
                  Map of{" "}
                </Box>
                {field?.name ?? "Topics"}
              </>
            )}
            onChange={(event) => {
              setFieldId(event.target.value);
              setCamera(HOME);
              setSelecting(false);
              clear();
            }}
          >
            <MenuItem value="">Topics</MenuItem>
            {fields.map((f) => (
              <MenuItem key={f.id} value={f.id}>
                {f.name}
              </MenuItem>
            ))}
          </Select>
        )}
        <Select
          size="small"
          displayEmpty
          value={selected?.id ?? ""}
          inputProps={{ "aria-label": "Find cluster" }}
          onChange={(event) => pick(event.target.value)}
          sx={{ maxWidth: 210 }}
        >
          <MenuItem value="">All clusters</MenuItem>
          {active.map(({ topic }) => (
            <MenuItem key={topic.id} value={topic.id}>
              {topic.name}
            </MenuItem>
          ))}
        </Select>
        <Select
          size="small"
          value={mode}
          onChange={(event) => setMode(event.target.value)}
          inputProps={{ "aria-label": "Colour by" }}
          renderValue={(v) => (
            <>
              <Box component="span" sx={{ color: "text.secondary" }}>
                Colour by{" "}
              </Box>
              {colorField?.name ??
                {
                  topic: field ? "Group" : "Topic",
                  outcome: "Outcome",
                  sentiment: "Sentiment",
                }[v]}
            </>
          )}
        >
          <MenuItem value="topic">{field ? "Group" : "Topic"}</MenuItem>
          <MenuItem value="outcome" disabled={!canColor("outcome")}>
            Outcome
          </MenuItem>
          <MenuItem value="sentiment" disabled={!canColor("sentiment")}>
            Sentiment
          </MenuItem>
          {colorFields.map((dimension) => (
            <MenuItem key={dimension.id} value={dimension.id}>
              {dimension.name}
            </MenuItem>
          ))}
        </Select>
        <ToggleButtonGroup
          size="small"
          exclusive
          aria-label="Map projection"
          value={is3d ? "3D" : "2D"}
          onChange={(_, value) => {
            if (value) {
              setIs3d(value === "3D");
              setCamera(HOME);
            }
          }}
        >
          <ToggleButton value="2D">2D</ToggleButton>
          <ToggleButton value="3D">3D</ToggleButton>
        </ToggleButtonGroup>
        {chosen ? (
          <Button size="small" onClick={() => finishSelection(null)}>
            Clear selection
          </Button>
        ) : (
          <Tooltip
            title="Drag a box around sessions to inspect them"
            describeChild
            arrow
          >
            <Button
              size="small"
              color="inherit"
              variant={selecting ? "outlined" : "text"}
              aria-pressed={selecting}
              onClick={() => setSelecting(!selecting)}
            >
              {selecting ? "Cancel" : "Select"}
            </Button>
          </Tooltip>
        )}
        <IconButton
          size="small"
          aria-label="Zoom out"
          disabled={camera.zoom <= 0.5}
          onClick={() => setCamera(zoomCamera(camera, 0.8))}
        >
          <Box
            component="span"
            aria-hidden="true"
            sx={{ fontSize: 16, lineHeight: "18px", width: 18 }}
          >
            −
          </Box>
        </IconButton>
        <IconButton
          size="small"
          aria-label="Zoom in"
          disabled={camera.zoom >= 5}
          onClick={() => setCamera(zoomCamera(camera, 1.25))}
        >
          <Box
            component="span"
            aria-hidden="true"
            sx={{ fontSize: 16, lineHeight: "18px", width: 18 }}
          >
            +
          </Box>
        </IconButton>
        <Button color="inherit" size="small" onClick={() => setCamera(HOME)}>
          Fit
        </Button>
        {model.spatial && !field && (
          <Tooltip
            describeChild
            title="Separate dots that overlap on screen. Turn off to see exact projected positions."
          >
            <Button
              size="small"
              aria-pressed={spread}
              variant={spread ? "outlined" : "text"}
              color="inherit"
              onClick={() => setSpread((v) => !v)}
            >
              Spread overlaps
            </Button>
          </Tooltip>
        )}
        <Box sx={{ flexGrow: 1 }} />
        <Typography variant="s1" color="text.secondary" role="status">
          {model.spatial ? (
            `${formatCount(count)} ${chosen ? "selected" : "mapped"} examples`
          ) : (
            <>
              {formatCount(count)} {chosen ? "selected" : "mapped"} · 1 dot per
              session
            </>
          )}
        </Typography>
        <Tooltip arrow title={method}>
          <IconButton size="small" aria-label="How the map works">
            <Iconify icon="solar:info-circle-linear" width={15} />
          </IconButton>
        </Tooltip>
      </Stack>
      {active.length > 0 ? (
        <>
          {chosen && (
            <Stack {...row} sx={{ px: 1.5, py: 0.5, bgcolor: "action.hover" }}>
              <Typography variant="s1" sx={{ overflowWrap: "anywhere" }}>
                {formatCount(count)} selected · {largest.topic.name}{" "}
                {formatPercent(largest.sessions / count)}
              </Typography>
              <Box sx={{ flex: 1 }} />
              <Button
                size="small"
                color="inherit"
                onClick={() =>
                  saveCsv(
                    selectionCsv([...visible.values()].flat()),
                    "topics-map-selection.csv",
                  )
                }
              >
                Export selected IDs
              </Button>
            </Stack>
          )}
          <Stack
            {...row}
            sx={{
              px: 1.5,
              pb: 0.5,
              "& > button": { maxWidth: { xs: "100%", md: "30%" } },
            }}
          >
            <Typography variant="s1" color="text.secondary">
              Show me
            </Typography>
            {actions.map(([label, item]) => (
              <Button
                key={label}
                size="small"
                color="inherit"
                onClick={() => pick(item.topic.id)}
                sx={{ minWidth: 0, maxWidth: "100%" }}
              >
                <Typography variant="s1" noWrap>
                  {label} · {item.topic.name}
                </Typography>
              </Button>
            ))}
          </Stack>
          <Stack direction={{ xs: "column", md: "row" }}>
            <ConversationPlot
              selecting={selecting}
              onSelect={finishSelection}
              spread={spread}
              grouping={field?.id ?? "topic"}
              groups={groups}
              visible={visible}
              mode={mode}
              colors={colors}
              pointColors={bins?.byPoint}
              is3d={is3d}
              selected={selected?.id}
              pinned={selection.pinned}
              onPick={pick}
              camera={camera}
              setCamera={setCamera}
            />
            {selected && (
              <ClusterPanel
                topic={selected}
                points={visible.get(selected.id)}
                total={count}
                fields={fields}
                onFollow={follow}
                onSelect={selectPoints}
                pinned={selection.pinned}
                onClose={clear}
                onOpenTopic={onOpenTopic}
                onOpenExample={onOpenExample}
              />
            )}
          </Stack>
          <Stack {...row} sx={{ px: 1.5, py: 1 }}>
            {legend.map(({ name, color }) => (
              <Stack
                key={color}
                direction="row"
                alignItems="center"
                spacing={0.5}
                sx={{ minWidth: 0, maxWidth: 180 }}
              >
                <Swatch color={color} size={8} />
                <Typography
                  variant="s1"
                  color="text.secondary"
                  noWrap
                  title={name}
                >
                  {name}
                </Typography>
              </Stack>
            ))}
            <Box sx={{ flex: 1 }} />
            <Typography variant="s1" color="text.secondary">
              {selecting ? "Drag a box around sessions" : gestures}
            </Typography>
          </Stack>
        </>
      ) : (
        <EmptyState title="No matching sessions" icon="solar:magnifer-linear" />
      )}
      {releasesOf?.projectId ? (
        <ReleaseTimeline
          releasesOf={releasesOf}
          days={days}
          versions={versions}
          index={index}
          onIndex={setThrough}
        />
      ) : (
        <MapTimeline
          days={days}
          versions={versions}
          index={index}
          onIndex={setThrough}
        />
      )}
    </Box>
  );
}

MapView.propTypes = {
  model: PropTypes.object.isRequired,
  shown: PropTypes.array.isRequired,
  onOpenTopic: PropTypes.func.isRequired,
  onOpenExample: PropTypes.func,
  /** Where to read releases: `{ projectId, start, end }`, or none. */
  releasesOf: PropTypes.shape({
    projectId: PropTypes.string,
    start: PropTypes.string,
    end: PropTypes.string,
  }),
};

// The existing Explore hook fetches the bounded report sample, 200 rows per
// request. Mount this view only when selected, never as a background preload.
export default function ConversationMap({
  topics,
  shown,
  run,
  unitIds = null,
  onOpenTopic,
  onOpenExample,
}) {
  const query = useRunUnits(run?.id);
  const units = query.data ?? EMPTY;
  const categories = run?.result?.categories ?? EMPTY;
  const model = useMemo(
    () => buildClusters(topics, categories, units, unitIds),
    [topics, categories, units, unitIds],
  );
  if (query.isLoading)
    return (
      <Skeleton
        variant="rounded"
        height={410}
        aria-label="Loading conversation map"
      />
    );
  if (query.isError)
    return (
      <ErrorState title="Could not load sessions" onRetry={query.refetch} />
    );
  if (!model.total)
    return <EmptyState title="No sessions to map" icon="solar:map-linear" />;
  return (
    <MapView
      key={run.id}
      model={model}
      shown={shown}
      onOpenTopic={onOpenTopic}
      onOpenExample={onOpenExample}
    />
  );
}

ConversationMap.propTypes = {
  topics: PropTypes.array.isRequired,
  shown: PropTypes.array.isRequired,
  run: PropTypes.object,
  unitIds: PropTypes.oneOfType([PropTypes.array, PropTypes.instanceOf(Set)]),
  onOpenTopic: PropTypes.func.isRequired,
  onOpenExample: PropTypes.func,
};
