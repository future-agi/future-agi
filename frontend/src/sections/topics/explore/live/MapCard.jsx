import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Skeleton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import AddToDashboardButton from "src/sections/insights-hub/AddToDashboardButton";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useLiveRead } from "./liveApi";
import { MapOf } from "./MapChrome";
import { formatDay } from "./mapLayers";
import { MapView } from "../ConversationMap";
import { semanticCloud } from "../conversationLayout";
import { findTopics, topicQuery } from "../topicsSort";

// The Explore card "What do the clusters look like?": the map at card
// size (6 to 12 labels, two Show me links, a range pill and Play), with
// its answer line, how to read it, how many dots it draws and a way to the
// full view. It reads the same map as View › Map, once it scrolls into
// view, so an overview that never reaches it reads no map.

const MAPPED = ["want", "short", "feel"];
const DAY = 86400000;
// The first read's dots, and the full read's (the hub map's).
const QUICK_POINTS = 100;
const FULL_POINTS = 6000;
// The card's foot while it draws the small read: fewer, bigger dots.
const PREVIEW_NOTE = "Preview with fewer dots · the full map is loading";
const CAPTION = "Position = how similar conversations are. Axes have no units.";

// The map's one-line answer, its bad part after a red dot, and the days it is
// about where the page shows others.
export function AnswerLine({ answer, days = "" }) {
  const text = answer?.text ?? "";
  if (!text) return null;
  const after = days && ` · ${days}`;
  const bad = answer.bad && text.includes(answer.bad) ? answer.bad : null;
  if (!bad)
    return (
      <Typography variant="s1">
        {text}
        {after}
      </Typography>
    );
  const [before, ...rest] = text.split(bad);
  return (
    <Typography variant="s1">
      {before}
      <Box component="span" sx={{ color: "error.main", fontWeight: 500 }}>
        ● {bad}
      </Box>
      {rest.join(bad)}
      {after}
    </Typography>
  );
}

AnswerLine.propTypes = {
  answer: PropTypes.shape({ text: PropTypes.string, bad: PropTypes.string }),
  days: PropTypes.string,
};

// The seven days the map counts, whatever the page's period: "last 7 days",
// or by their last date where they ended before today ("7 days to Dec 22").
function weekWords(end) {
  const at = Date.parse(end);
  if (Date.now() - at < 3600000) return "last 7 days";
  return `7 days to ${formatDay(at - 1)}`;
}

// Starts once the card is near the screen (at once where that can't be
// told).
function useNearScreen() {
  const ref = useRef(null);
  const [near, setNear] = useState(false);
  useEffect(() => {
    if (near) return undefined;
    const node = ref.current;
    if (!node || typeof IntersectionObserver === "undefined") {
      setNear(true);
      return undefined;
    }
    const watch = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) setNear(true);
      },
      { rootMargin: "200px" },
    );
    watch.observe(node);
    return () => watch.disconnect();
  }, [near]);
  return [ref, near];
}

/** What the card says over its map while topics are searched by name. */
function foundWords(found, query) {
  if (!found.length) return `No topic on the map matches “${query}”.`;
  const count =
    found.length === 1
      ? "1 topic matches"
      : `${formatCount(found.length)} topics match`;
  return `${count} “${query}”. The others are faded.`;
}

const NO_FILTERS = [];

export default function MapCard({
  projectId,
  lens,
  end,
  filters = NO_FILTERS,
  query = "",
  otherDays = false,
  canWrite = false,
  onOpenFull,
  onOpenTopic,
  onNavigate,
}) {
  const [ref, near] = useNearScreen();
  const initial = MAPPED.includes(lens) ? lens : "want";
  // Map of: the card draws the page's grouping, or another picked here until
  // the page itself goes to another.
  const [picked, setPicked] = useState(null);
  const grouping = picked?.on === lens ? picked.grouping : initial;
  const setGrouping = (next) => setPicked({ on: lens, grouping: next });
  const start = new Date(Date.parse(end) - 14 * DAY).toISOString();
  // The page's filters fade the dots they leave out, as on the full map.
  const scope = { project_id: projectId, lens: grouping, start, end, filters };
  // The card draws from a small read of the same map first (a few dots,
  // the groups' exact sizes and labels), and the full read fills it in
  // once that is drawn: both read the hour's one build, so the full read
  // waits for the small one to have built it rather than build it twice.
  const quick = useLiveRead(
    "map",
    { ...scope, max_points: QUICK_POINTS },
    near,
  );
  const full = useLiveRead(
    "map",
    { ...scope, max_points: FULL_POINTS },
    near && quick.data !== undefined,
  );
  const read = full.data || full.isError ? full : quick;
  const payload = full.data ?? quick.data;
  const meta = payload?.meta;
  const whole = useMemo(() => semanticCloud(payload, 7), [payload]);
  // A topic searched for by name stands out among the others, which fade as
  // those a filter leaves out do. With none found nothing fades.
  const search = topicQuery(query);
  const found = useMemo(
    () =>
      search
        ? findTopics(
            whole.groups.map((g) => g.topic),
            search,
          )
        : null,
    [whole, search],
  );
  const model = useMemo(() => {
    if (!found?.length) return whole;
    const ids = new Set(found.map((topic) => topic.id));
    const points = payload.points.map((p) =>
      ids.has(p.cluster_id) ? p : { ...p, matches: false },
    );
    return semanticCloud({ ...payload, points }, 7);
  }, [whole, found, payload]);
  const drawable = meta?.state === "ok" && whole.total > 0;
  const loaded = near && Boolean(payload) && !read.isError;
  // A map that can't be drawn (none laid out, still sorting) leaves the
  // card out, as the full view says why; a grouping picked in Map of says
  // so on the card, with Map of to pick another.
  if (loaded && !drawable && grouping === initial) return null;
  const one = meta?.unit_label?.one ?? "session";
  const many = meta?.unit_label?.many ?? "sessions";
  const thisWeek = (payload?.points ?? []).filter((p) => p.day >= 7).length;
  const spp = meta?.sessions_per_point ?? 1;
  const note = [
    `${formatCount(thisWeek)} dots`,
    spp > 1 ? `each ≈ ${formatCount(spp)} ${many}` : `each is one ${one}`,
    "refreshed nightly",
  ].join(" · ");
  const pickedGap = loaded && !drawable;
  // The map's answer is worked out on every session, so under filters the
  // card says how many of them match instead, and that the numbers beside the
  // names count every one. Filters the map can't draw leave it as it is, and
  // its own note says so.
  const matched =
    filters.length > 0 && Number.isFinite(meta?.matched) ? meta.matched : null;
  return (
    <Box
      ref={ref}
      component="section"
      aria-labelledby="map-card-title"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        p: 1.5,
      }}
    >
      <Stack gap={0.5} sx={{ mb: 1 }}>
        <Typography id="map-card-title" variant="m3" component="h3">
          What do the clusters look like?
        </Typography>
        {drawable && found && (
          <Typography variant="s1">
            {foundWords(found, query.trim())}
          </Typography>
        )}
        {drawable && !found && matched === null && (
          <AnswerLine
            answer={meta.answer}
            days={otherDays ? weekWords(end) : ""}
          />
        )}
        {drawable && matched !== null && (
          <Typography variant="s1">
            {`${formatCount(matched)} of ${formatCount(meta.total)} ${many} match the filters · ${weekWords(end)}. The others are faded, and still counted in the number beside each name.`}
          </Typography>
        )}
        {/* Most users show no feeling: that map draws the few who did. */}
        {drawable && grouping === "feel" && meta.caption && (
          <Typography variant="s1" color="text.secondary">
            {meta.caption}
          </Typography>
        )}
        {drawable && meta.filter_note && (
          <Typography variant="s1" color="text.secondary">
            {meta.filter_note}
          </Typography>
        )}
        <Typography variant="s3" color="text.secondary">
          {CAPTION}
        </Typography>
      </Stack>
      {drawable ? (
        <MapView
          model={model}
          shown={model.groups.map((g) => g.topic)}
          projectId={projectId}
          size="card"
          canWrite={canWrite}
          onOpenTopic={onOpenTopic}
          onNavigate={onNavigate}
          onLens={setGrouping}
          mapOf={setGrouping}
          range={{ start, end, filters }}
        />
      ) : pickedGap ? (
        <Stack direction="row" alignItems="center" gap={1.5} flexWrap="wrap">
          <MapOf value={grouping} one={one} onChange={setGrouping} />
          <Typography variant="s1" color="text.secondary" role="status">
            {meta?.state === "sorting"
              ? "Map appears when this grouping finishes sorting"
              : "No map for this grouping yet."}
          </Typography>
        </Stack>
      ) : read.isError ? (
        <Stack direction="row" alignItems="center" gap={1}>
          <Typography variant="s1" color="text.secondary" sx={{ flex: 1 }}>
            The map could not be drawn.
          </Typography>
          <Button size="small" color="inherit" onClick={() => read.refetch()}>
            Retry
          </Button>
        </Stack>
      ) : (
        <Skeleton
          variant="rounded"
          height={420}
          aria-label="Map appears when the map data loads"
        />
      )}
      <Stack direction="row" alignItems="center" gap={1} sx={{ mt: 1 }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          {/* Counted on the full read: the small one draws fewer dots,
              and says it is a preview while the full read is on its way. */}
          {drawable && full.data && (
            <Typography variant="s3" color="text.secondary">
              {note}
            </Typography>
          )}
          {drawable && !full.data && !full.isError && (
            <Typography variant="s3" color="text.secondary" role="status">
              {PREVIEW_NOTE}
            </Typography>
          )}
        </Box>
        {/* The design's foot: Add to dashboard, then Open full view. */}
        {drawable && (
          <AddToDashboardButton
            view="map"
            projectId={projectId}
            params={{ lens: grouping }}
            title="What do the clusters look like?"
          />
        )}
        <Button
          size="small"
          color="inherit"
          endIcon={<Iconify icon="solar:arrow-right-linear" width={13} />}
          // The page's own grouping is the full map's too, so only another is
          // named: one picked here, or What users want on a page whose own
          // grouping has no map.
          onClick={() => onOpenFull(grouping === lens ? null : grouping)}
        >
          Open full view
        </Button>
      </Stack>
    </Box>
  );
}

MapCard.propTypes = {
  projectId: PropTypes.string.isRequired,
  // The page's grouping: the card starts on it when the map can draw it
  // (What users want otherwise); Map of picks another.
  lens: PropTypes.string,
  // Where the map's 14 days end (the page's window).
  end: PropTypes.string.isRequired,
  // The page's filters: the dots they leave out fade.
  filters: PropTypes.array,
  // The page's search by name: the topics it leaves out fade.
  query: PropTypes.string,
  // The page shows another period than the map's seven days, so the answer
  // names its own.
  otherDays: PropTypes.bool,
  canWrite: PropTypes.bool,
  // View › Map, of the grouping picked in Map of; null for the page's own.
  onOpenFull: PropTypes.func.isRequired,
  onOpenTopic: PropTypes.func.isRequired,
  onNavigate: PropTypes.func,
};
