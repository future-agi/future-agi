import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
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
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { Swatch } from "src/sections/projects/Insights/parts";
import { useRunUnits } from "./useRunUnits";
import OutcomeBar from "./OutcomeBars";
import ConversationPlot from "./ConversationPlot";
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

function MapTimeline({ days, index, onIndex }) {
  const [playing, setPlaying] = useState(false);
  const end = days.length - 1;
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
        sx={{ flex: 1 }}
      />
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
  index: PropTypes.number.isRequired,
  onIndex: PropTypes.func.isRequired,
};

function ClusterPanel({
  topic,
  points,
  pinned,
  onClose,
  onOpenTopic,
  onOpenExample,
}) {
  const { sessions, outcomes, subtopics } = summarizePoints(points);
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
      if (examples.length === 2) break;
    }
  }
  return (
    <Stack
      component="aside"
      aria-label="Cluster details"
      spacing={1.5}
      sx={{
        width: { xs: "100%", md: 292 },
        flexShrink: 0,
        minWidth: 0,
        p: 2,
        borderTop: { xs: "1px solid", md: 0 },
        borderLeft: { md: "1px solid" },
        borderColor: { xs: "divider", md: "divider" },
        overflowY: "auto",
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
      {subtopics.length > 0 && (
        <Stack spacing={0.75}>
          <Typography variant="s1" sx={{ fontWeight: 600 }}>
            Subtopics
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
                {formatCount(child.count)}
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
              {onOpenExample && (!topic.sampled || topic.topic_id) && (
                <Button
                  size="small"
                  onClick={() => onOpenExample(topic, point.id)}
                >
                  View session{point.day ? ` · ${formatDay(point.day)}` : ""}
                </Button>
              )}
            </Box>
          ))}
        </Stack>
      )}
      <Box sx={{ flex: 1 }} />
      {(!topic.sampled || topic.topic_id || topic.emerging) && (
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
      )}
    </Stack>
  );
}

ClusterPanel.propTypes = {
  topic: PropTypes.object.isRequired,
  points: PropTypes.array.isRequired,
  pinned: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onOpenTopic: PropTypes.func.isRequired,
  onOpenExample: PropTypes.func,
};

const COLOR_NAMES = {
  outcome: {
    resolved: "Resolved",
    partial: "Partly",
    escalated: "Escalated",
    unresolved: "Unresolved",
    unclear: "Unclear",
  },
  sentiment: {
    positive: "Positive",
    neutral: "Neutral",
    negative: "Negative",
    unclear: "Unrated",
  },
};

export function MapView({ model, shown, onOpenTopic, onOpenExample }) {
  const { groups, days } = model;
  const { status } = useTheme().palette;
  const [mode, setMode] = useState("topic");
  const [is3d, setIs3d] = useState(true);
  const [spread, setSpread] = useState(true);
  const [camera, setCamera] = useState(HOME);
  const [selection, setSelection] = useState({});
  const [selecting, setSelecting] = useState(false);
  const [chosen, setChosen] = useState(null);
  const [through, setThrough] = useState(null);
  const index = Math.min(through ?? days.length - 1, days.length - 1);
  const visible = useMemo(() => {
    const ids = new Set(shown.map((t) => t.id));
    const result = new Map();
    groups.forEach(({ topic, points }) => {
      if (!ids.has(topic.id)) return;
      const included = points.filter(
        (point) =>
          (!chosen || chosen.has(point.id)) &&
          (index === days.length - 1 ||
            (point.day && point.day <= days[index])),
      );
      if (included.length) result.set(topic.id, included);
    });
    return result;
  }, [groups, shown, index, days, chosen]);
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
  const method = model.spatial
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
              {
                { topic: "Topic", outcome: "Outcome", sentiment: "Sentiment" }[
                  v
                ]
              }
            </>
          )}
        >
          <MenuItem value="topic">Topic</MenuItem>
          <MenuItem value="outcome" disabled={!canColor("outcome")}>
            Outcome
          </MenuItem>
          <MenuItem value="sentiment" disabled={!canColor("sentiment")}>
            Sentiment
          </MenuItem>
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
        {model.spatial && (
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
              groups={groups}
              visible={visible}
              mode={mode}
              colors={colors}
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
                pinned={selection.pinned}
                onClose={clear}
                onOpenTopic={onOpenTopic}
                onOpenExample={onOpenExample}
              />
            )}
          </Stack>
          <Stack {...row} sx={{ px: 1.5, py: 1 }}>
            {mode !== "topic" &&
              Object.entries(COLOR_NAMES[mode]).map(([id, title]) => (
                <Stack
                  key={id}
                  direction="row"
                  alignItems="center"
                  spacing={0.5}
                >
                  <Swatch color={colors[id]} size={8} />
                  <Typography variant="s1" color="text.secondary">
                    {title}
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
      <MapTimeline days={days} index={index} onIndex={setThrough} />
    </Box>
  );
}

MapView.propTypes = {
  model: PropTypes.object.isRequired,
  shown: PropTypes.array.isRequired,
  onOpenTopic: PropTypes.func.isRequired,
  onOpenExample: PropTypes.func,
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
