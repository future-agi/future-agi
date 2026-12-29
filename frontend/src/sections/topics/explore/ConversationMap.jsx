import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { createPortal, flushSync } from "react-dom";
import {
  Box,
  Button,
  ButtonBase,
  Chip,
  FormControlLabel,
  IconButton,
  MenuItem,
  Select,
  Skeleton,
  Slider,
  Stack,
  Switch,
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
  blendCamera,
  buildClusters,
  FLAT,
  HOME,
  summarizePoints,
  TILT_3D,
  ZOOM_MAX,
  ZOOM_MIN,
  zoomCamera,
} from "./conversationLayout";
import { usePopover } from "src/components/custom-popover";
import { isolate, legendMarks, mapScale, storyKeys } from "./live/mapScale";
import {
  ColourBy,
  CompareWith,
  DotScale,
  GroupList,
  HowButton,
  HowMapIsMade,
  MapLegend,
  MapMore,
  MapOf,
  ShowMe,
} from "./live/MapChrome";
import SuggestionPanel from "./live/MapSuggestion";
import MapBack from "./live/MapBack";
import MapTranscript from "./live/MapTranscript";
import MapGroupPanel from "./live/MapGroupPanel";
import MapSelectionBar from "./live/MapSelectionBar";
import MapScrubber from "./live/MapScrubber";
import {
  WEEK,
  lateDouble,
  nextWindow,
  windowDates,
  windowRange,
  withAdded,
  withoutIslands,
} from "./live/mapLayers";
import { PanelFooter } from "./live/MapPanelActions";
import { useMapHandoffs } from "./live/useMapHandoffs";
import { joinSelection, wholePart } from "./live/mapPanelModel";
import {
  drawerMoves,
  reviewDecisions,
  useReviewDecisions,
} from "./live/reviewDecisions";
import { metric } from "./exploreModel";

const reducedMotion = () =>
  window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;

// Camera flights (Fit, the 2D/3D switch, flying to a group) take 450ms,
// eased; with reduced motion they are cuts.
function useFlight(camera, setCamera) {
  const current = useRef(camera);
  current.current = camera;
  const frame = useRef(0);
  useEffect(() => () => cancelAnimationFrame(frame.current), []);
  return useCallback(
    (to) => {
      cancelAnimationFrame(frame.current);
      if (!window.requestAnimationFrame || reducedMotion()) {
        setCamera(to);
        return;
      }
      const from = current.current;
      const start = performance.now();
      const step = (now) => {
        const t = Math.min(1, (now - start) / 450);
        setCamera(blendCamera(from, to, t));
        if (t < 1) frame.current = requestAnimationFrame(step);
      };
      frame.current = requestAnimationFrame(step);
    },
    [setCamera],
  );
}

// How much of the page's right a session opened from the map covers
// (TracesDrawer's narrow width).
const SCREEN_WIDTH = 480;
// A session opened from the map lies over the right of the page: how much of
// the map's row it covers. Where too little would be left for the map to be
// drawn whole (it lists its groups under it then), the map stays as it is.
const MAP_NEEDS = 700;
function useCovered(stage, open) {
  const [covered, setCovered] = useState(0);
  useLayoutEffect(() => {
    if (!open) {
      setCovered(0);
      return undefined;
    }
    const look = () => {
      const box = stage.current?.getBoundingClientRect();
      if (!box) return;
      const over = Math.round(box.right - (window.innerWidth - SCREEN_WIDTH));
      setCovered(over > 0 && box.width - over >= MAP_NEEDS ? over : 0);
    };
    look();
    window.addEventListener("resize", look);
    return () => window.removeEventListener("resize", look);
  }, [stage, open]);
  return covered;
}

// ⋯ › Slow spin turns the 3D map slowly; never with reduced motion.
function useSpin(on, setCamera) {
  useEffect(() => {
    if (!on || reducedMotion() || !window.requestAnimationFrame)
      return undefined;
    let frame;
    const step = () => {
      setCamera((c) => ({ ...c, yaw: c.yaw + 0.0025 }));
      frame = requestAnimationFrame(step);
    };
    frame = requestAnimationFrame(step);
    return () => cancelAnimationFrame(frame);
  }, [on, setCamera]);
}

// The live map's camera, 2D or 3D and the sides its labels took outlive a
// remount (a filter change, a visit to another page) for the session, one
// per project, map size, topic page and grouping.
const VIEWS = new Map();
function savedView(key) {
  if (!VIEWS.has(key)) VIEWS.set(key, { memo: new Map() });
  return VIEWS.get(key);
}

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

function MapTimeline({
  days,
  versions,
  releases = EMPTY,
  index,
  onIndex,
  markers,
  range,
}) {
  const [playing, setPlaying] = useState(false);
  const end = days.length - 1;
  // The live map marks its releases; the report map its first-seen versions.
  const marks = markers ?? versions.slice(1);
  const last = range ?? formatDay(days[end]);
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
          width={14}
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
        {marks.length > 0 && (
          <Box sx={{ display: { xs: "none", md: "block" }, height: 16 }}>
            {marks.map((item) => {
              const i = days.indexOf(item.date);
              if (i < 0) return null;
              const seen = `${item.label} · first seen ${formatDay(item.date)}`;
              return (
                <Tooltip
                  key={item.date}
                  title={item.title ?? seen}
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
        {index === end ? last : `Through ${formatDay(days[index])}`}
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
  // Release markers ({date, label, title}) and the week's range label.
  markers: PropTypes.array,
  range: PropTypes.string,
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
  canFollow = true,
  facts = null,
}) {
  const drawn = useMemo(() => summarizePoints(points), [points]);
  const { subtopics } = drawn;
  // The live map's groups carry their exact size and outcome mix (the dots
  // are a sample), so the panel's numbers equal Topics'.
  const sessions = facts ? facts.size : drawn.sessions;
  const outcomes = facts?.mix ? { unclear: 0, ...facts.mix } : drawn.outcomes;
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
        <Stack direction="row" alignItems="center" gap={0.75} flexWrap="wrap">
          <Typography
            variant="m3"
            sx={{ fontWeight: 600, overflowWrap: "anywhere" }}
          >
            {topic.name}
          </Typography>
          {/* Groups of What the AI did exist only on the map. */}
          {topic.lens === "did" && (
            <Chip size="small" variant="outlined" label="Map only" />
          )}
        </Stack>
        <IconButton size="small" aria-label="Close cluster" onClick={onClose}>
          <Iconify icon="solar:close-linear" width={14} />
        </IconButton>
      </Stack>
      <Stack {...row} justifyContent="space-between">
        {facts ? (
          <Typography variant="s1">
            {formatCount(sessions)} {facts.unit}
            {Number.isFinite(facts.share)
              ? ` · ${formatPercent(facts.share)} of all`
              : ""}
          </Typography>
        ) : (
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
        )}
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
              {`${formatCount(failing.length)} of ${formatCount(drawn.sessions)}${facts ? " dots" : ""} in this group`}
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
                {formatPercent(n / drawn.sessions)}
              </Typography>
            </Stack>
          ))}
        </Stack>
      )}
      {canFollow && next && !topic.grouping && (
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
                {formatPercent(child.count / drawn.sessions)}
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
                    View session
                    {point.day
                      ? ` · ${formatDay(point.date ?? point.day)}`
                      : ""}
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
  // The live map keeps its groupings in Group by: no regrouping by a field.
  canFollow: PropTypes.bool,
  // The live map's exact numbers for the group: {size, mix, share, unit}.
  facts: PropTypes.object,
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

// The live map's release markers on its days: a release on the day before
// the first one sits at the start (it took effect as the week began).
function releaseMarkers(meta, days) {
  const all = meta.days ?? [];
  const before = all.indexOf(days[0]) - 1;
  return (meta.releases ?? []).flatMap((release) => {
    const date = all[release.day];
    let at = null;
    if (days.includes(date)) at = date;
    else if (date && release.day === before) at = days[0];
    if (!at) return [];
    const title = `${release.name} · ${formatDay(date)}`;
    return [{ date: at, label: release.name, title }];
  });
}

const weightOf = (p) => (Number.isFinite(p.sessions) ? p.sessions : 1);

export function MapView({
  model,
  shown,
  onOpenTopic,
  onOpenExample,
  slots = null,
  onSettings,
  projectId,
  canWrite = false,
  size = "full",
  topicId = null,
  onNavigate,
  onLens,
  onWhy,
  readings = null,
  range = null,
  releasesOf = null,
  baseline = null,
  onBaseline = null,
  mapOf = null,
}) {
  const { days } = model;
  const theme = useTheme();
  const { status } = theme.palette;
  const spatial = Boolean(model.spatial);
  const lens = model.lens ?? "want";
  const meta = useMemo(
    () => ({ ...model.meta, refreshed_at: model.refreshedAt ?? null }),
    [model.meta, model.refreshedAt],
  );
  // The full map opens tilted; a topic page's map opens flat.
  const full = size === "full";
  const viewKey = `${projectId ?? ""}|${size}|${topicId ?? ""}|${lens}`;
  const saved = useMemo(
    () => (spatial ? savedView(viewKey) : null),
    [spatial, viewKey],
  );
  const [colorId, setMode] = useState(topicId ? "subtopic" : "topic");
  const [fieldId, setFieldId] = useState("");
  const [is3d, setIs3d] = useState(saved?.is3d ?? full);
  // Dots that land on the same pixel are spread apart, keeping their ids.
  const spread = true;
  // A view left mid-flight into 2D comes back flat.
  const [camera, setCamera] = useState(() => {
    if (!saved?.camera) return full ? HOME : FLAT;
    return saved.is3d ? saved.camera : { ...saved.camera, tilt: 0, yaw: 0 };
  });
  useEffect(() => {
    if (!saved) return;
    saved.camera = camera;
    saved.is3d = is3d;
  }, [saved, camera, is3d]);
  const [selection, setSelection] = useState({});
  const [selecting, setSelecting] = useState(false);
  const [chosen, setChosen] = useState(null);
  const [through, setThrough] = useState(null);
  const [isolated, setIsolated] = useState(null);
  const [showOther, setShowOther] = useState(true);
  const [showSuggested, setShowSuggested] = useState(true);
  const [spin, setSpin] = useState(false);
  const [listOpen, setListOpen] = useState(false);
  const [focus, setFocus] = useState(null);
  const [focusLobe, setFocusLobe] = useState(null);
  const [reading, setReading] = useState(null);
  const readId = reading ? String(reading.point.id) : null;
  const stage = useRef(null);
  const covered = useCovered(stage, spatial && Boolean(reading));
  const plot = useRef(null);
  const focusMap = () => plot.current?.focus({ preventScroll: true });
  const [moves, setMoves] = useState([]);
  // Whether the person moved the camera (drag, zoom, keys) since the map
  // last framed itself.
  const userCam = useRef(false);
  // The view a group's panel was opened from, to go back to when it closes;
  // dropped once the person moves the camera themselves.
  const cameFrom = useRef(null);
  const steer = (next) => {
    userCam.current = true;
    cameFrom.current = null;
    // The group flown to is let go: the map no longer frames it again.
    setFocus(null);
    setCamera(next);
  };
  // The live map's lasso selection (ids), the failing part being read in
  // the panel, the dot a panel row points at and map-only names.
  const [picked, setPicked] = useState(null);
  // A failing part picked whole by its Select it: its counted size and
  // outcomes, so the bar reads the number its box shows.
  const [pickedPart, setPickedPart] = useState(null);
  const [panelLobe, setPanelLobe] = useState(null);
  const [pin, setPin] = useState(null);
  const [names, setNames] = useState(() => new Map());
  // A group of another grouping to open once that grouping is drawn.
  const pending = useRef(null);
  const how = usePopover();
  const fly = useFlight(camera, setCamera);
  useSpin(spatial && spin && is3d, setCamera);
  const index = Math.min(through ?? days.length - 1, days.length - 1);
  // The live map's window: the days drawn, the hub's period first (ending
  // on the last day), moved by the scrubber or Play. Compare draws the week
  // before as faint rings; a day the window moves onto fades in.
  const firstLen = Math.max(1, Math.min(days.length, model.window ?? 7));
  const lastDay = days[days.length - 1] ?? "";
  const [win, setWin] = useState(() => ({
    start: Math.max(0, days.length - firstLen),
    len: firstLen,
  }));
  const [playing, setPlaying] = useState(false);
  const [compare, setCompare] = useState(false);
  const [fadeDay, setFadeDay] = useState(null);
  const [fadeT, setFadeT] = useState(1);
  const seenWindow = useRef(`${lastDay}|${firstLen}`);
  useEffect(() => {
    const key = `${lastDay}|${firstLen}`;
    if (seenWindow.current === key) return;
    seenWindow.current = key;
    setWin({ start: Math.max(0, days.length - firstLen), len: firstLen });
    setPlaying(false);
  }, [lastDay, firstLen, days.length]);
  const moveWindow = (start, len) => {
    if (start > win.start && len === win.len)
      setFadeDay(days[Math.min(days.length - 1, start + len - 1)]);
    setWin({ start, len });
  };
  const play = (on) => {
    if (!on) {
      setPlaying(false);
      return;
    }
    const end = Math.max(0, days.length - WEEK);
    const from = win.len !== WEEK || win.start >= end ? 0 : win.start;
    setWin({ start: from, len: WEEK });
    setPlaying(true);
  };
  // Play steps the week one day every 700ms until it ends on the last day:
  // a steady clock, so drawing a day never stretches the step.
  const winNow = useRef(win);
  winNow.current = win;
  useEffect(() => {
    if (!playing) return undefined;
    const step = () => {
      const now = winNow.current;
      const next = nextWindow(now.start, days.length);
      if (next == null || now.len !== WEEK) {
        setPlaying(false);
        return;
      }
      setFadeDay(days[next + WEEK - 1]);
      setWin({ start: next, len: WEEK });
    };
    const timer = setInterval(step, 700);
    return () => clearInterval(timer);
  }, [playing, days]);
  useEffect(() => {
    if (!fadeDay) return undefined;
    if (!window.requestAnimationFrame || reducedMotion()) {
      setFadeT(1);
      return undefined;
    }
    const begin = performance.now();
    let frame;
    const step = (now) => {
      const t = Math.min(1, Math.max(0, (now - begin) / 600));
      setFadeT(t);
      if (t < 1) frame = requestAnimationFrame(step);
    };
    setFadeT(0);
    frame = requestAnimationFrame(step);
    return () => cancelAnimationFrame(frame);
  }, [fadeDay]);
  const winDays = useMemo(
    () => new Set(days.slice(win.start, win.start + win.len)),
    [days, win],
  );
  // The hub's Compare set to a release draws the week before that release
  // as the rings ("Before Prompt v2.4"); otherwise the week before the one
  // shown.
  const release = useMemo(() => {
    if (!baseline?.startsWith("release:")) return null;
    const releases = meta.releases ?? [];
    const found = releases.find(
      (r) => `release:${r.id}` === baseline && Number.isInteger(r.day),
    );
    return found ?? null;
  }, [baseline, meta.releases]);
  // The releases a week of rings can be drawn before: in the map's days,
  // with a day before them.
  const compareReleases = useMemo(
    () =>
      (meta.releases ?? []).filter(
        (r) => r?.id && r.name && Number.isInteger(r.day) && r.day > 0,
      ),
    [meta.releases],
  );
  const ghostDays = useMemo(() => {
    if (!compare) return null;
    if (release && release.day > 0)
      return new Set(days.slice(Math.max(0, release.day - WEEK), release.day));
    return win.len === WEEK
      ? new Set(days.slice(Math.max(0, win.start - WEEK), win.start))
      : null;
  }, [compare, release, days, win]);
  // This week drawn: exactly the last seven days, the server's own week.
  const thisWeek =
    win.len === Math.min(WEEK, days.length) &&
    win.start + win.len >= days.length;
  // The weeks the explain read covers: this, last, both, or none.
  let explainWeek = null;
  if (thisWeek) explainWeek = "this";
  else if (win.start === 0 && win.len === WEEK) explainWeek = "last";
  else if (win.start === 0 && win.len >= days.length) explainWeek = "both";
  // Another grouping keeps the map mounted: its dots fly to their new
  // groups, and the selection, isolation and view start again.
  const seenLens = useRef(lens);
  useEffect(() => {
    if (seenLens.current === lens) return;
    seenLens.current = lens;
    cameFrom.current = null;
    setSelection({});
    setPicked(null);
    setPanelLobe(null);
    setPin(null);
    setIsolated(null);
    setFocus(null);
    setFocusLobe(null);
    setReading(null);
    setMode((m) => (m === "sentiment" && lens !== "feel" ? "topic" : m));
    fly(is3d ? HOME : FLAT);
  }, [lens, fly, is3d]);
  // A topic page draws its topic and up to three nearest topics.
  const isFocus = (g) => g.topic.topic_id === topicId || g.topic.id === topicId;
  const pageGroup = topicId ? model.groups.find(isFocus) : null;
  const focusId = pageGroup?.topic.id ?? null;
  const sources = useMemo(() => {
    const ids = new Set(shown.map((t) => t.id));
    // A group renamed on this map only (it has no topic) shows its new name.
    const all = model.groups
      .filter((g) => ids.has(g.topic.id))
      .map((g) => {
        const name = names.get(g.topic.id);
        if (!name) return g;
        // Its label reads the new name too (a behaviour's label is its
        // short name).
        return {
          ...g,
          topic: { ...g.topic, name, shortName: name, localName: name },
        };
      });
    if (!focusId) return all;
    const near = all.find((g) => g.topic.id === focusId)?.topic.neighbors;
    const keep = new Set([focusId, ...(near ?? []).slice(0, 3)]);
    // A nearby topic is only there for where it sits: its failing part's red
    // rings would read as this topic's failures.
    return all
      .filter((g) => keep.has(g.topic.id))
      .map((g) =>
        g.topic.id === focusId || !g.topic.lobes?.length
          ? g
          : { ...g, topic: { ...g.topic, lobes: [] } },
      );
  }, [model.groups, shown, focusId, names]);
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
  // Suggestions merged or ignored here stop being islands at once; the next
  // read leaves them out too.
  const [decided, setDecided] = useState(() => new Set());
  // Suggestions added as topics here draw as just added (a solid ring and
  // "Sorting") at once: island id → the new topic's id.
  const [added, setAdded] = useState(() => new Map());
  // Decisions made in the Review drawer draw at once too, as the map's own
  // do, rather than on the map's next read.
  const decisions = useReviewDecisions();
  const fromReview = useMemo(
    () => reviewDecisions(decisions, model.groups, projectId),
    [decisions, model.groups, projectId],
  );
  const shownDecided = useMemo(() => {
    const out = new Set([...decided, ...fromReview.decided]);
    for (const id of fromReview.reopened) out.delete(id);
    return out;
  }, [decided, fromReview]);
  const shownAdded = useMemo(() => {
    const out = new Map([...added, ...fromReview.added]);
    for (const id of fromReview.reopened) out.delete(id);
    return out;
  }, [added, fromReview]);
  // A merge made in the Review drawer draws as the map's own does: the
  // island's dots in the target's colour, "Moving into <topic>". It is kept
  // with the map's own moves, so it outlasts the read that leaves the
  // island out, until the sort run moves its dots.
  const drawerMerged = useMemo(
    () => drawerMoves(sources, fromReview.mergedInto, moves),
    [sources, fromReview, moves],
  );
  useEffect(() => {
    if (!drawerMerged.length) return;
    setMoves((now) => {
      const kept = new Set(now.map((move) => move.island));
      const more = drawerMerged.filter((move) => !kept.has(move.island));
      return more.length ? [...now, ...more] : now;
    });
  }, [drawerMerged]);
  // A topic named from a selection is drawn on its dots at once (ringed,
  // "<name> · Sorting") until a read draws it as a group of its own.
  const ownMoves = useMemo(
    () =>
      moves.filter(
        (m) =>
          !m.into.added ||
          !sources.some((g) => (g.topic.topic_id ?? g.topic.id) === m.into.id),
      ),
    [moves, sources],
  );
  const shownMoves = useMemo(
    () => (drawerMerged.length ? [...ownMoves, ...drawerMerged] : ownMoves),
    [ownMoves, drawerMerged],
  );
  // The islands merged here: their sessions go to the target, not Other.
  const mergedIslands = useMemo(
    () =>
      new Set([
        ...shownMoves.map((move) => move.island).filter(Boolean),
        ...fromReview.merged,
      ]),
    [shownMoves, fromReview],
  );
  const groups = useMemo(
    () =>
      withAdded(
        withoutIslands(regroup(sources, field), shownDecided, mergedIslands),
        shownAdded,
      ),
    [sources, field, shownDecided, shownAdded, mergedIslands],
  );
  // The live map frames every dot it has, those a filter leaves out too,
  // so filtering fades dots in place and the map stays put.
  const framed = useMemo(() => {
    if (!spatial || !model.faded?.size) return groups;
    return groups.map((g) => {
      const more = model.faded.get(g.topic.id);
      return more ? { ...g, points: [...g.points, ...more] } : g;
    });
  }, [spatial, model.faded, groups]);
  const scale = useMemo(
    () =>
      spatial
        ? mapScale({
            colorBy: colorId,
            lens,
            groups: sources,
            theme,
            meta,
            focus: focusId,
          })
        : null,
    [spatial, colorId, lens, sources, theme, meta, focusId],
  );
  // ⋯ › Show Other hides the loose dots that fit no group, and Show suggested
  // the groups that are only suggestions.
  const hidden = useCallback(
    (topic) =>
      (!showOther && topic.kind === "other") ||
      (!showSuggested && topic.kind === "emerging"),
    [showOther, showSuggested],
  );
  const visible = useMemo(() => {
    const result = new Map();
    // The live map draws its window; the report map every day through the
    // one chosen.
    const shownDay = (point) =>
      spatial
        ? winDays.has(point.day)
        : index === days.length - 1 || (point.day && point.day <= days[index]);
    groups.forEach(({ topic, points }) => {
      if (hidden(topic)) return;
      const included = points.filter(
        (point) => (!chosen || chosen.has(point.id)) && shownDay(point),
      );
      if (included.length) result.set(topic.id, included);
    });
    return result;
  }, [groups, index, days, chosen, hidden, spatial, winDays]);
  // What the live map draws besides its dots: those the hub's filters leave
  // out, faded where they sit, and with Compare on last week's as rings.
  const extras = useMemo(() => {
    const out = new Map();
    if (!spatial) return out;
    for (const { topic, points } of groups) {
      if (hidden(topic)) continue;
      const list = (model.faded?.get(topic.id) ?? [])
        .filter((p) => winDays.has(p.day))
        .map((p) => ({ ...p, look: "faded" }));
      for (const p of ghostDays ? points : []) {
        if (ghostDays.has(p.day)) list.push({ ...p, look: "ghost" });
      }
      if (list.length) out.set(topic.id, list);
    }
    return out;
  }, [spatial, groups, hidden, model.faded, winDays, ghostDays]);
  const active = groups.filter(({ topic }) => visible.has(topic.id));
  const count = [...visible.values()].reduce(
    (sum, points) => sum + points.length,
    0,
  );
  const selectedGroup = active.find((g) => g.topic.id === selection.id);
  const selected = selectedGroup?.topic;
  // With the panel closed the map goes back to the view it was opened from.
  const comeBack = () => {
    if (cameFrom.current) fly(cameFrom.current);
    cameFrom.current = null;
  };
  const pick = (id, pinned) => {
    if (!id) comeBack();
    setSelection({ id, pinned });
    setPanelLobe(null);
    setFocus(null);
    if (id) setPicked(null);
  };
  const clear = () => {
    setSelection({});
    setPanelLobe(null);
    setFocus(null);
  };
  // The panel of a group beside the map.
  const section = useRef(null);
  const panelOf = () => section.current?.querySelector("aside");
  // Closed, it takes the focus with it: the map has it again.
  const closePanel = () => {
    if (spatial && panelOf()?.contains(document.activeElement)) focusMap();
    comeBack();
    clear();
  };
  const enterGroup = (id) => {
    if (selection.id !== id) flushSync(() => flyTo(id));
    panelOf()?.focus();
  };
  const finishSelection = (ids) => {
    setChosen(ids);
    setSelecting(false);
    clear();
  };
  const selectPoints = (points) =>
    finishSelection(new Set(points.map((point) => point.id)));
  // The live map keeps every dot drawn: a lasso or "Select it" brightens
  // the chosen ones, and Shift adds to them.
  const selectDots = (ids, add = false) => {
    const next = joinSelection(picked, ids, add);
    setPicked(next?.size ? next : null);
    setPickedPart(null);
    setSelection({});
    setPanelLobe(null);
    // Chosen in this view, they stay in it.
    cameFrom.current = null;
  };
  // `part` is the failing part a Select it picks whole: this week, the map
  // counts it exactly, as its box does.
  const selectLive = (points, part = null) => {
    const ids = new Set(points.map((p) => p.id));
    selectDots(ids);
    if (part && explainWeek === "this" && Number.isFinite(part.size))
      setPickedPart({ ids, size: part.size, mix: part.outcome_mix ?? null });
  };
  const partCount = wholePart(picked, pickedPart);
  const pickedPoints = useMemo(
    () =>
      picked
        ? [...visible.values()].flat().filter((p) => picked.has(p.id))
        : [],
    [picked, visible],
  );
  // Every dot in the window: "overall" in a panel's What stands out.
  const mapPoints = useMemo(() => [...visible.values()].flat(), [visible]);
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

  // The live map: the whole week drawn (exact counts) unless the window or a
  // selection narrows it; the hub's filters narrow it too.
  let exact = index === days.length - 1 && !chosen;
  if (spatial) exact = thisWeek && !chosen;
  const drawnSessions = Math.round(
    [...visible.values()].flat().reduce((sum, p) => sum + weightOf(p), 0),
  );
  let total = Number.isFinite(meta.total) ? meta.total : drawnSessions;
  // A topic page counts its topic: the week's exact size, else (Last week,
  // Last 14 days) what all its dots stand for in the days shown, those a
  // filter fades too (map.js:2291 tSes counts every topic dot in the
  // window, matching or not), as the neighbours around it count theirs.
  const pageId = pageGroup?.topic.id;
  const pageFaded = (spatial && model.faded?.get(pageId)) || [];
  const pageDots = [
    ...(visible.get(pageId) ?? []),
    ...pageFaded.filter((p) => winDays.has(p.day)),
  ];
  const pageDrawn = Math.round(
    pageDots.reduce((sum, p) => sum + weightOf(p), 0),
  );
  if (Number.isFinite(pageGroup?.topic.size))
    total = exact ? pageGroup.topic.size : pageDrawn;
  let shownSessions = total;
  if (Number.isFinite(meta.matched)) shownSessions = meta.matched;
  if (!exact) shownSessions = pageGroup ? total : drawnSessions;
  const highlights = useMemo(
    () => new Set((meta.highlights ?? []).map((h) => h.cluster_id)),
    [meta.highlights],
  );
  const markers = useMemo(
    () => (spatial ? releaseMarkers(meta, days) : undefined),
    [spatial, meta, days],
  );
  const marks = scale
    ? legendMarks({
        groups: sources.filter((g) => !hidden(g.topic)),
        lens,
        scale,
        showOther,
        theme,
        unit: meta.unit_label?.many,
        compare: Boolean(ghostDays),
        // Said of this week against last, so not beside other rings.
        allChange: thisWeek && !release ? meta.all_change : null,
      })
    : [];
  // A topic page's legend names its faded neighbours after the subtopics.
  if (focusId)
    marks.unshift({
      id: "nearby",
      label: "Nearby",
      color: status.neutral.border,
      tip: "The nearest topics, faded",
    });
  const home = is3d ? HOME : FLAT;
  const fit = () => {
    userCam.current = false;
    cameFrom.current = null;
    setFocus(null);
    setFocusLobe(null);
    fly(home);
  };
  // map.js:1997: after a decision the map refits, unless the person moved
  // the camera themselves.
  const decideIsland = (id, on) => {
    setDecided((now) => {
      const next = new Set(now);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });
    if (on && !userCam.current) fit();
  };
  // map.js:1966-1971: a suggestion added as a topic stays where it is, as
  // the new topic still sorting in (its panel opens the topic, and it can
  // never be added twice).
  const addIsland = (id, topicId) => {
    setAdded((now) => new Map(now).set(id, topicId ?? null));
  };
  // Opening a group from its label, Show me, the list or Tab flies to it;
  // a topic page's map keeps its view.
  const flyTo = (id, lobeId = null, explainPart = false) => {
    if (size !== "topic") cameFrom.current ??= camera;
    // A link to a suggestion shows it, hidden or not.
    if (sources.some((g) => g.topic.id === id && g.topic.kind === "emerging"))
      setShowSuggested(true);
    setSelection({ id });
    setFocusLobe(lobeId);
    setPanelLobe(explainPart ? lobeId : null);
    setPicked(null);
    // An open session lies where the group's panel comes.
    setReading(null);
    if (size !== "topic") setFocus({ id, lobeId, nonce: Date.now() });
  };
  const flyRef = useRef(flyTo);
  flyRef.current = flyTo;
  // A double-click slower than the map's held click (DOUBLE_CLICK_MS) is
  // still one to the system: its first click has opened the dot's drawer,
  // so its second lands there. It closes the drawer and flies in to the
  // group, as a quicker double-click does (map.js dblclick).
  const openedAt = reading?.at;
  const openedIn = reading?.group?.topic?.id;
  useEffect(() => {
    if (!Number.isFinite(openedAt) || !openedIn) return undefined;
    const onClick = (event) => {
      if (!lateDouble(event, openedAt)) return;
      event.stopPropagation();
      event.preventDefault();
      setReading(null);
      flyRef.current(openedIn);
    };
    document.addEventListener("click", onClick, true);
    return () => document.removeEventListener("click", onClick, true);
  }, [openedAt, openedIn]);
  // A link to the paired grouping switches Group by, then opens the group
  // once that grouping is drawn.
  const switchLens = (next, id) => {
    if (next === lens) {
      flyTo(id);
      return;
    }
    pending.current = { lens: next, id };
    onLens(next);
  };
  useEffect(() => {
    const want = pending.current;
    if (!want || want.lens !== lens) return;
    if (!model.groups.some((g) => g.topic.id === want.id)) return;
    pending.current = null;
    flyTo(want.id);
  });
  const changeDim = (next) => {
    setIs3d(next);
    if (!spatial) {
      setCamera(HOME);
      return;
    }
    if (!next) setSpin(false);
    const seen = (from) => ({
      ...from,
      tilt: next ? TILT_3D : 0,
      yaw: next ? from.yaw : 0,
    });
    fly(seen(camera));
    if (cameFrom.current) cameFrom.current = seen(cameFrom.current);
  };
  const unitMany = meta.unit_label?.many ?? "sessions";
  // The map's name for a screen reader: the server's answer line, else
  // which grouping it draws.
  let plotLabel = "Conversation map";
  if (meta.lens_label) plotLabel = `Map of ${meta.lens_label}`;
  if (meta.answer?.text) plotLabel = meta.answer.text;
  const mergeTargets = useMemo(
    () =>
      sources
        .filter((g) => g.topic.topic_id && g.topic.kind === "topic")
        .map((g) => ({
          id: g.topic.topic_id,
          name: g.topic.name,
          size: g.topic.size,
        }))
        .sort((a, b) => (b.size ?? 0) - (a.size ?? 0)),
    [sources],
  );
  const handoffs = useMapHandoffs({
    projectId,
    lens,
    meta,
    range,
    drawn: windowRange(days.length, win.start, win.len, range?.end),
    canWrite,
    onNavigate,
    onOpenTopic,
    onRenamed: (id, name) =>
      setNames((now) => {
        const next = new Map(now);
        if (name) next.set(id, name);
        else next.delete(id);
        return next;
      }),
    onMoved: (move, on) => {
      setMoves((now) => {
        const rest = now.filter((m) => m.key !== move.key);
        return on ? [...rest, move] : rest;
      });
      // A group merged away closes its panel: it reads as its target now.
      if (on && move.group && selection.id === move.group) {
        setSelection({});
        setPanelLobe(null);
      }
    },
    onSelect: selectLive,
  });
  const colorOfGroup = (group) =>
    scale?.groupColor?.(group) ?? seriesColor(theme, group.index);
  // A topic's main measure this week against last, from the Topics list.
  const readingOf = (topic) => {
    const found = topic?.topic_id ? readings?.get(topic.topic_id) : null;
    if (!Number.isFinite(found?.reading?.value)) return null;
    const value = metric(found.reading.value, found.measure.unit);
    return { ...found, text: `${found.measure.label} ${value}` };
  };
  // Why different? only where the explainer can answer: the Topics list
  // says so per topic (a saved explanation, or a change that fits by
  // timing), and its saved explanation opens when there is one. A topic the
  // list sent no answer for, one that did not move, offers none.
  const whyFor = (topic) => {
    const why = topic?.topic_id ? readings?.get(topic.topic_id)?.why : null;
    if (!onWhy || why?.clickable !== true) return undefined;
    return (t) => onWhy({ ...t, why });
  };
  const readDot = (id) => {
    for (const [groupId, points] of visible) {
      const point = points.find((p) => p.id === id);
      const group = active.find((g) => g.topic.id === groupId);
      if (point && group) {
        setReading({ point, group });
        return;
      }
    }
  };
  // The failing part read in the panel: only its dots stay bright.
  const lobeDots =
    spatial && panelLobe && selected
      ? (visible.get(selected.id) ?? []).filter((p) => p.lobeId === panelLobe)
      : null;
  let bright = null;
  if (spatial && picked) bright = picked;
  else if (lobeDots) bright = new Set(lobeDots.map((p) => p.id));
  const groupPanel =
    spatial && !picked && selected && selected.kind !== "emerging";
  const words = {
    unresolved: "Unresolved",
    escalated: "Escalated",
    ...meta.outcome_labels,
  };
  const lassoTip =
    "Drag to lasso dots (or Shift-drag any time; Alt-Shift for a box). Selects through depth; switch to 2D for precise selections";
  const selectButton = spatial ? (
    <Tooltip title={lassoTip} describeChild arrow>
      <Button
        size="small"
        color="inherit"
        variant={selecting ? "outlined" : "text"}
        aria-pressed={selecting}
        onClick={() => setSelecting(!selecting)}
      >
        Select
      </Button>
    </Tooltip>
  ) : chosen ? (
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
  );
  const dimToggle = (
    <ToggleButtonGroup
      size="small"
      exclusive
      aria-label="Map projection"
      value={is3d ? "3D" : "2D"}
      onChange={(_, value) => {
        if (value) changeDim(value === "3D");
      }}
    >
      <ToggleButton value="2D" title="Top-down view · drag to pan">
        2D
      </ToggleButton>
      <ToggleButton value="3D" title="Tilted view · drag to rotate">
        3D
      </ToggleButton>
    </ToggleButtonGroup>
  );
  const zoomButton = (label, factor, sign, off) => (
    <IconButton
      size="small"
      aria-label={label}
      disabled={off}
      onClick={() => steer(zoomCamera(camera, factor))}
    >
      <Box
        component="span"
        aria-hidden="true"
        sx={{ fontSize: 14, lineHeight: "16px", width: 18 }}
      >
        {sign}
      </Box>
    </IconButton>
  );
  const zoomButtons = (
    <>
      {zoomButton("Zoom out", 0.8, "−", camera.zoom <= ZOOM_MIN)}
      {zoomButton("Zoom in", 1.25, "+", camera.zoom >= ZOOM_MAX)}
    </>
  );
  const offerReleases =
    size === "full" && onBaseline && compare && compareReleases.length > 0;
  const lead = spatial && (
    <>
      {/* The Explore card picks its own grouping; the hub's map takes
          Group by's, and a topic page draws its topic's. */}
      {mapOf && (
        <MapOf
          value={lens ?? "want"}
          one={meta.unit_label?.one}
          onChange={mapOf}
        />
      )}
      <ColourBy
        lens={lens}
        value={colorId}
        attrKeys={meta.attr_keys ?? []}
        storyKeys={storyKeys(meta)}
        topicPage={Boolean(focusId)}
        onChange={(next) => {
          setMode(next);
          setIsolated(null);
        }}
      />
      {dimToggle}
      {!focusId && selectButton}
      {/* The Explore card leaves Compare to the full map. */}
      {size !== "card" && (
        <Tooltip
          title={
            release
              ? `Compare with the week before ${release.name}: it shows as faint rings`
              : "Compare with last week: last week shows as faint rings"
          }
          describeChild
          arrow
        >
          <FormControlLabel
            label="Compare"
            labelPlacement="start"
            slotProps={{ typography: { variant: "s1" } }}
            sx={{ ml: 0.5, mr: 0, gap: 0.5 }}
            control={
              <Switch
                size="small"
                checked={compare}
                onChange={(event) => setCompare(event.target.checked)}
              />
            }
          />
        </Tooltip>
      )}
      {/* The hub's Compare is off the map's toolbar: the map's own offers
          the releases in its days, as the week its rings draw. The design's
          row has the Compare switch alone (map.js:2281), so what it
          compares with shows only while it is on, and names the release
          there, the switch keeping its one word. */}
      {offerReleases && (
        <CompareWith
          releases={compareReleases}
          value={release?.id ?? null}
          onChange={(id) => {
            onBaseline(id ? `release:${id}` : "prev7");
            setCompare(true);
          }}
        />
      )}
      {/* On a map in a page the wheel scrolls the page. */}
      {!full && zoomButtons}
      <Tooltip title="Fit the view (F)" arrow>
        <Button color="inherit" size="small" onClick={fit}>
          Fit
        </Button>
      </Tooltip>
    </>
  );
  const fading =
    fadeT < 1 && fadeDay ? { day: fadeDay, progress: fadeT } : null;
  // The day the window ends on, while Play runs or the week is moved.
  const moved =
    playing || win.start + win.len !== days.length || win.len !== firstLen;
  const [windowFrom, windowTo] = windowDates(
    days,
    win.start,
    win.len,
    meta.starts_at,
  );
  const dayText =
    win.len >= days.length ? `${windowFrom} – ${windowTo}` : windowTo;
  const end = spatial && (
    <>
      {moved && !playing && days.length > 0 && (
        <Typography
          variant="s1"
          role="status"
          sx={{
            fontWeight: 600,
            whiteSpace: "nowrap",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {dayText}
        </Typography>
      )}
      <DotScale
        meta={meta}
        shown={shownSessions}
        total={total}
        hosted={Boolean(slots)}
      />
      <HowButton popover={how} />
      <MapMore
        showOther={showOther}
        onShowOther={setShowOther}
        suggested={
          sources.some((g) => g.topic.kind === "emerging")
            ? { on: showSuggested, set: setShowSuggested }
            : null
        }
        spin={reducedMotion() ? null : { on: spin, allowed: is3d }}
        onSpin={setSpin}
        list={listOpen}
        onList={setListOpen}
      />
    </>
  );

  return (
    <Box
      component="section"
      aria-label="Conversation map"
      ref={section}
      onKeyDown={(event) => {
        if (event.key !== "Escape") return;
        if (selecting) setSelecting(false);
        else if (spatial && picked) setPicked(null);
        else if (spatial && chosen) setChosen(null);
        else if (selected) closePanel();
        else if (spatial && listOpen) setListOpen(false);
        else setChosen(null);
      }}
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
      }}
    >
      {spatial && slots?.lead && <>{createPortal(lead, slots.lead)}</>}
      {spatial && slots?.end && <>{createPortal(end, slots.end)}</>}
      {spatial && !slots && (
        <Stack {...row} sx={{ px: 1.5, py: 1 }}>
          {lead}
          <Box sx={{ flexGrow: 1 }} />
          {end}
        </Stack>
      )}
      {!spatial && (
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
          {dimToggle}
          {selectButton}
          {zoomButtons}
          <Button color="inherit" size="small" onClick={() => setCamera(HOME)}>
            Fit
          </Button>
          <Box sx={{ flexGrow: 1 }} />
          <Typography variant="s1" color="text.secondary" role="status">
            {formatCount(count)} {chosen ? "selected" : "mapped"} · 1 dot per
            session
          </Typography>
          <Tooltip arrow title={method}>
            <IconButton size="small" aria-label="How the map works">
              <Iconify icon="solar:info-circle-linear" width={14} />
            </IconButton>
          </Tooltip>
        </Stack>
      )}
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
          {spatial ? (
            !focusId && (
              <ShowMe
                highlights={meta.highlights ?? []}
                max={full ? 3 : 2}
                // A failing part's link opens that part's own panel.
                onPick={(link) =>
                  flyTo(link.cluster_id, link.lobe_id, Boolean(link.lobe_id))
                }
              />
            )
          ) : (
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
          )}
          <Stack
            ref={stage}
            direction={{ xs: "column", md: "row" }}
            sx={{
              position: "relative",
              // Beside an open session the map keeps clear of it; the panel,
              // which lies wholly under it, waits.
              ...(covered > 0 && {
                pr: `${covered}px`,
                "& > aside": { display: "none" },
              }),
            }}
          >
            <ConversationPlot
              surfaceRef={plot}
              selecting={selecting}
              onSelect={spatial ? selectDots : finishSelection}
              spread={spread}
              grouping={spatial ? lens : field?.id ?? "topic"}
              groups={framed}
              visible={visible}
              mode={mode}
              colors={colors}
              pointColors={bins?.byPoint}
              is3d={is3d}
              selected={selected?.id}
              pinned={pin ?? readId ?? selection.pinned}
              read={readId}
              bright={bright}
              extras={extras}
              fade={fading}
              compare={Boolean(ghostDays)}
              onPick={pick}
              camera={camera}
              setCamera={steer}
              scale={scale}
              isolated={isolated}
              exact={exact}
              meta={meta}
              highlights={highlights}
              focus={focus}
              focusLobe={focusLobe}
              onFly={fly}
              onFit={fit}
              onOpenGroup={(id, lobeId) => flyTo(id, lobeId)}
              onEnterGroup={enterGroup}
              labelMemo={saved?.memo}
              mapName={spatial ? plotLabel : undefined}
              size={size}
              focusTopic={focusId}
              moves={shownMoves}
              onOpenPoint={
                spatial && projectId
                  ? (point, group) =>
                      setReading({ point, group, at: Date.now() })
                  : undefined
              }
            >
              {spatial && playing && days.length > 0 && (
                // While Play runs, the day it has reached, large over the
                // map's top centre.
                <Typography
                  variant="l3"
                  role="status"
                  sx={{
                    position: "absolute",
                    top: 12,
                    left: "50%",
                    transform: "translateX(-50%)",
                    fontWeight: 600,
                    color: "text.secondary",
                    whiteSpace: "nowrap",
                    pointerEvents: "none",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {dayText}
                </Typography>
              )}
              {spatial && pickedPoints.length > 0 && (
                <MapSelectionBar
                  points={pickedPoints}
                  mapPoints={mapPoints}
                  groups={active}
                  handoffs={handoffs}
                  words={words}
                  projectId={projectId}
                  lens={lens}
                  layoutVersion={model.layoutVersion}
                  week={explainWeek ?? "both"}
                  counted={partCount}
                  onClear={() => setPicked(null)}
                />
              )}
            </ConversationPlot>
            {spatial && listOpen && (
              <GroupList
                groups={active}
                onClose={() => setListOpen(false)}
                onPick={(id) => {
                  setListOpen(false);
                  flyTo(id);
                }}
              />
            )}
            {selected && spatial && selected.kind === "emerging" && (
              <SuggestionPanel
                topic={selected}
                points={visible.get(selected.id)}
                projectId={projectId}
                topics={mergeTargets}
                days={meta.days ?? days}
                meta={meta}
                canWrite={canWrite}
                onClose={closePanel}
                onOpenTopic={onOpenTopic}
                onDecided={decideIsland}
                onAdded={addIsland}
                onMerged={(points, into) =>
                  setMoves((now) => [
                    ...now,
                    {
                      key: `move:${selected.id}:${into.id}`,
                      ids: new Set(points.map((p) => p.id)),
                      into,
                      island: selected.id,
                    },
                  ])
                }
              />
            )}
            {groupPanel && (
              <MapGroupPanel
                kind={lobeDots ? "lobe" : "cluster"}
                group={selectedGroup}
                lobeId={panelLobe}
                points={lobeDots ?? visible.get(selected.id)}
                mapPoints={mapPoints}
                groups={active}
                colorOf={colorOfGroup}
                meta={meta}
                lens={lens}
                projectId={projectId}
                layoutVersion={model.layoutVersion}
                week={explainWeek}
                reading={thisWeek ? readingOf(selected) : null}
                onClose={closePanel}
                onOpen={(id) => flyTo(id)}
                onExplainLobe={(lobeId) => flyTo(selected.id, lobeId, true)}
                onSelect={selectLive}
                onPin={setPin}
                onRead={readDot}
                onLens={onLens ? switchLens : null}
                footer={(explain) => (
                  <PanelFooter
                    kind={lobeDots ? "lobe" : "cluster"}
                    topic={selected}
                    explain={explain}
                    points={lobeDots ?? visible.get(selected.id)}
                    groups={active}
                    handoffs={handoffs}
                    onWhy={whyFor(selected)}
                    onOpenTopic={onOpenTopic}
                    onSelect={(points) =>
                      selectLive(
                        points,
                        selected?.lobes?.find((l) => l.id === panelLobe),
                      )
                    }
                  />
                )}
              />
            )}
            {spatial && pickedPoints.length > 0 && (
              <MapGroupPanel
                kind="selection"
                points={pickedPoints}
                mapPoints={mapPoints}
                groups={active}
                colorOf={colorOfGroup}
                meta={meta}
                lens={lens}
                projectId={projectId}
                layoutVersion={model.layoutVersion}
                week={explainWeek ?? "both"}
                counted={partCount}
                onClose={() => setPicked(null)}
                onOpen={(id) => flyTo(id)}
                onSelect={selectLive}
                onPin={setPin}
                onRead={readDot}
              />
            )}
            {selected && !spatial && (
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
          {spatial ? (
            <MapLegend
              scale={scale}
              marks={marks}
              isolated={isolated}
              onIsolate={(value, add) =>
                setIsolated((current) => isolate(current, value, add))
              }
              unit={unitMany}
              onHow={how.onOpen}
            />
          ) : (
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
          )}
        </>
      ) : (
        <EmptyState title="No matching sessions" icon="solar:magnifer-linear" />
      )}
      {/* The live (spatial) map marks the releases its read names on its
          own scrubber; a report map reads the project's recorded releases. */}
      {spatial ? (
        <MapScrubber
          days={days}
          startsAt={meta.starts_at}
          start={win.start}
          length={win.len}
          onWindow={moveWindow}
          playing={playing}
          onPlay={play}
          canPlay={!reducedMotion()}
          markers={markers}
          compare={compare}
          ghostRange={
            release && release.day > 0
              ? [Math.max(0, release.day - WEEK), release.day]
              : null
          }
          small={size !== "full"}
        />
      ) : releasesOf?.projectId ? (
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
      {spatial && (
        <HowMapIsMade meta={meta} popover={how} onSettings={onSettings} />
      )}
      {spatial && projectId && (
        <MapBack
          map={size}
          id={readId}
          onOpen={readDot}
          onClose={() => setReading(null)}
        />
      )}
      {reading && (
        <MapTranscript
          projectId={projectId}
          lens={lens === "did" ? "want" : lens}
          point={reading.point}
          group={reading.group}
          meta={meta}
          onClose={() => setReading(null)}
          focusMap={focusMap}
          onOpenTopic={onOpenExample}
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
  // The hub's toolbar row: the live map puts its controls there.
  slots: PropTypes.object,
  onSettings: PropTypes.func,
  projectId: PropTypes.string,
  canWrite: PropTypes.bool,
  // "topic" on a topic page, with the topic (`topicId`) drawn by subtopic.
  size: PropTypes.oneOf(["full", "card", "topic"]),
  topicId: PropTypes.string,
  // Opens a page (Ask, Reports, Observe): the panel's hand-offs.
  onNavigate: PropTypes.func,
  // Switches the hub's Group by (a link to the paired grouping).
  onLens: PropTypes.func,
  // Why a topic is different: the explainer for its main measure.
  onWhy: PropTypes.func,
  // topic id → {reading, measure, comparison}: each topic's main measure.
  readings: PropTypes.instanceOf(Map),
  // The map's window and filters ({start, end, filters}) for hand-offs.
  range: PropTypes.object,
  /** Where to read releases: `{ projectId, start, end }`, or none. */
  releasesOf: PropTypes.shape({
    projectId: PropTypes.string,
    start: PropTypes.string,
    end: PropTypes.string,
  }),
  // The hub's Compare: "release:<id>" compares with the week before it.
  baseline: PropTypes.string,
  // Sets the hub's Compare from the map's ("release:<id>" or "prev7").
  onBaseline: PropTypes.func,
  // A map that picks its own grouping (the Explore card): Map of, which
  // calls this with the grouping picked.
  mapOf: PropTypes.func,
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
