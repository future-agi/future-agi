import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  LinearProgress,
  List,
  ListItemButton,
  ListItemText,
  ListSubheader,
  Popover,
  Skeleton,
  Stack,
  TextField,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { capitalised, errorMessage } from "../../api/configApi";
import {
  useReviewDecision,
  useReviewMiniMap,
  useTopicReview,
} from "../../api/reviewApi";
import { shortDay } from "../../exploreModel";
import { useLiveRead } from "../liveApi";
import { compactCount } from "../liveModel";
import CustomizeDrawer from "./CustomizeDrawer";
import { DailyBars, InfoTip } from "./customizeParts";
import {
  dailySpan,
  mergeTargets,
  reviewMergedText as mergedText,
  reviewTotals,
  sharedSpan,
} from "./reviewModel";

// Review new topics: what the nightly run found that fits no topic yet,
// each with when it was first seen, its units a day, a quote and where it
// sits on the map. Add topic adds it to What users want; Merge into puts
// its units in a topic you pick (the suggested one first); Ignore keeps
// them under Other, with Undo. Opened from one suggestion, the drawer
// scrolls to it and marks it briefly.

const FLASH_MS = 1600;
// Mini-maps read for the first cards only: one request each.
const MAX_MAPS = 6;
const MAP_HEIGHT = 120;
const CAUGHT_UP_HELP =
  "Topics looks for new groups every night. New ones wait here for you.";

// One line under the mini-map for its caption: the line is there while the
// map loads too, so a card keeps its height and a card scrolled to stays put.
function MapCaption({ children }) {
  return (
    <Typography
      variant="s3"
      color="text.secondary"
      component="div"
      noWrap
      title={typeof children === "string" ? children : undefined}
    >
      {children || <span aria-hidden="true">&nbsp;</span>}
    </Typography>
  );
}
MapCaption.propTypes = { children: PropTypes.node };

// About how wide a mini-map label is, for placing it beside its ring.
const LABEL_CHAR_W = 6;

// Where the merge target's name goes: beside its ring, on the side away
// from the suggestion's ring (map.js renderMiniMap), flipped when it would
// run off the map.
function targetLabel(target, island, width) {
  const span = target.name.length * LABEL_CHAR_W;
  let right = !island || island.cx <= target.cx;
  if (right && target.cx + target.r + 6 + span > width) right = false;
  else if (!right && target.cx - target.r - 6 - span < 0) right = true;
  return right
    ? { x: target.cx + target.r + 6, anchor: "start" }
    : { x: target.cx - target.r - 6, anchor: "end" };
}

// The suggestion's hover card: its name, its units since it was first
// seen, and a quote.
function IslandCard({ item, units }) {
  const quote = item.quotes?.[0]?.quote;
  const first = item.first_seen && shortDay(item.first_seen);
  const count = `${formatCount(item.sessions)} ${units.many}`;
  return (
    <Stack gap={0.25}>
      <Typography variant="s1" sx={{ fontWeight: 500 }}>
        {item.name}
      </Typography>
      <Typography variant="s3">
        {first ? `${count} · since ${first}` : count}
      </Typography>
      {quote && <Typography variant="s3">{`“${quote}”`}</Typography>}
    </Stack>
  );
}
IslandCard.propTypes = {
  item: PropTypes.object.isRequired,
  units: PropTypes.object.isRequired,
};

// The suggestion beside the topic it sits next to, on a flat map. The
// target is named beside its ring; hovering (or focusing) the suggestion
// shows its card.
function MiniMap({ projectId, item, units }) {
  const theme = useTheme();
  const mini = useReviewMiniMap(projectId, item.id);
  const data = mini.data;
  if (mini.isLoading)
    return (
      <Box data-testid="review-mini-map-loading">
        <Skeleton variant="rounded" height={MAP_HEIGHT} />
        <MapCaption>
          <Skeleton width="40%" />
        </MapCaption>
      </Box>
    );
  if (!data?.bounds || !(data.points ?? []).length) return null;
  const [x0, y0] = data.bounds.min;
  const [x1, y1] = data.bounds.max;
  const w = 560;
  const hgt = MAP_HEIGHT;
  const sx = (x) => ((x - x0) / (x1 - x0 || 1)) * (w - 16) + 8;
  const sy = (y) => ((y - y0) / (y1 - y0 || 1)) * (hgt - 16) + 8;
  const scale = (w - 16) / (x1 - x0 || 1);
  const fill = {
    bg: theme.palette.divider,
    island: theme.palette.primary.main,
    target: theme.palette.text.secondary,
  };
  const ring = (r) => {
    if (!r) return null;
    return {
      cx: sx(r.centroid[0]),
      cy: sy(r.centroid[1]),
      r: Math.max(8, r.radius * scale),
    };
  };
  const island = ring(data.island);
  const target = data.target && {
    ...ring(data.target),
    name: data.target.name ?? "",
  };
  const label = target?.name ? targetLabel(target, island, w) : null;
  return (
    <Box>
      <Box
        component="svg"
        viewBox={`0 0 ${w} ${hgt}`}
        role="img"
        aria-label={data.caption || "Where it sits on the map"}
        sx={{ width: "100%", height: hgt, display: "block" }}
      >
        {data.points.map((p, i) => (
          <circle
            key={i}
            cx={sx(p.x)}
            cy={sy(p.y)}
            r={p.cls === "bg" ? 1.5 : 2.5}
            fill={fill[p.cls] ?? fill.bg}
          />
        ))}
        {target && (
          <circle
            cx={target.cx}
            cy={target.cy}
            r={target.r}
            fill="none"
            stroke={theme.palette.text.secondary}
          />
        )}
        {label && (
          <text
            x={label.x}
            y={target.cy + 4}
            textAnchor={label.anchor}
            fontSize={10}
            fontWeight={500}
            fill={theme.palette.text.secondary}
          >
            {target.name}
          </text>
        )}
        {island && (
          <circle
            cx={island.cx}
            cy={island.cy}
            r={island.r}
            fill="none"
            stroke={theme.palette.primary.main}
            strokeDasharray="4 3"
          />
        )}
        {island && (
          <Tooltip
            followCursor
            title={<IslandCard item={item} units={units} />}
          >
            <circle
              cx={island.cx}
              cy={island.cy}
              r={island.r + 4}
              fill="transparent"
              tabIndex={0}
              aria-label={`${item.name}: ${formatCount(item.sessions)} ${units.many}`}
              data-testid="mini-map-island"
            />
          </Tooltip>
        )}
      </Box>
      <MapCaption>{data.caption}</MapCaption>
    </Box>
  );
}
MiniMap.propTypes = {
  projectId: PropTypes.string.isRequired,
  item: PropTypes.object.isRequired,
  units: PropTypes.object.isRequired,
};

// Merge into ▾: the suggested topic first, then every topic, searchable.
// While every topic is still being read it says so, never "No matching
// topic".
function MergeMenu({ anchor, item, topics, loading, onPick, onClose }) {
  const [query, setQuery] = useState("");
  const { suggested, others } = mergeTargets(item, topics, query);
  const row = (topic) => (
    <ListItemButton key={topic.id} onClick={() => onPick(topic)}>
      <ListItemText primary={topic.name} />
      <Typography variant="s1" color="text.secondary">
        {Number.isFinite(topic.sessions) ? compactCount(topic.sessions) : ""}
      </Typography>
    </ListItemButton>
  );
  return (
    <Popover
      open
      anchorEl={anchor}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      slotProps={{ paper: { sx: { width: 300, p: 1.5 } } }}
    >
      <TextField
        size="small"
        fullWidth
        autoFocus
        placeholder="Find a topic…"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
        inputProps={{ "aria-label": "Find a topic" }}
      />
      <List dense sx={{ maxHeight: 300, overflowY: "auto" }}>
        {suggested && (
          <ListSubheader
            disableSticky
            sx={{
              typography: "s3",
              lineHeight: "25px",
              color: "text.secondary",
            }}
          >
            Suggested
          </ListSubheader>
        )}
        {suggested && row(suggested)}
        {suggested && (others.length > 0 || loading) && (
          <ListSubheader
            disableSticky
            sx={{
              typography: "s3",
              lineHeight: "25px",
              color: "text.secondary",
            }}
          >
            All topics
          </ListSubheader>
        )}
        {others.map(row)}
        {loading && !others.length && (
          <Stack role="status" gap={0.75} sx={{ p: 1 }}>
            <Typography variant="s1" color="text.secondary">
              Reading all topics…
            </Typography>
            <LinearProgress aria-label="Reading all topics" />
          </Stack>
        )}
        {!loading && !suggested && !others.length && (
          <Typography variant="s1" color="text.secondary" sx={{ p: 1 }}>
            No matching topic
          </Typography>
        )}
      </List>
    </Popover>
  );
}
MergeMenu.propTypes = {
  anchor: PropTypes.object,
  item: PropTypes.object.isRequired,
  topics: PropTypes.array.isRequired,
  // Whether every topic is still being read.
  loading: PropTypes.bool,
  onPick: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

function Suggestion({
  item,
  projectId,
  canWrite,
  topics,
  topicsLoading = false,
  units,
  flash,
  map,
  onIgnored,
  onOpenTopic,
}) {
  const decision = useReviewDecision();
  const [anchor, setAnchor] = useState(null);
  // The server's answer ({topic_id, …}), or null when it refused.
  const decide = async (action, into = null) => {
    try {
      const result = await decision.mutateAsync({
        projectId,
        itemId: item.id,
        action,
        into,
        name: action === "accept" ? item.name : null,
      });
      return result ?? {};
    } catch (err) {
      enqueueSnackbar(errorMessage(err, "Could not update this suggestion."), {
        variant: "error",
      });
      return null;
    }
  };
  // The topic it went into opens from the toast, as the design's does.
  const said = (message, topicId) =>
    enqueueSnackbar(message, {
      variant: "success",
      ...(onOpenTopic && topicId
        ? {
            action: (key) => (
              <Button
                color="inherit"
                size="small"
                onClick={() => {
                  closeSnackbar(key);
                  onOpenTopic(String(topicId), item.lens);
                }}
              >
                Open topic
              </Button>
            ),
          }
        : {}),
    });
  const add = async () => {
    const result = await decide("accept");
    if (result)
      said(
        `Added “${item.name}” to What users want · sorting 30 days`,
        result.topic_id,
      );
  };
  const merge = async (topic) => {
    setAnchor(null);
    if (await decide("merge", topic.id))
      said(mergedText(item, topic, units), topic.id);
  };
  // The drawer is modal, so a toast's Undo would sit behind it, out of
  // reach of the keyboard and screen readers: the drawer says it, with
  // Undo, in its own body.
  const ignore = async () => {
    if (await decide("ignore")) onIgnored(item);
  };
  const daily = item.daily ?? [];
  const first = daily.findIndex((n) => n > 0);
  const span = dailySpan(item);
  const days = span ? `Daily, ${span.first} to ${span.last}` : "";
  return (
    <Stack
      gap={1.25}
      data-review-id={item.id}
      sx={{
        py: 2,
        borderTop: 1,
        borderColor: "divider",
        transition: "background-color .4s",
        bgcolor: flash ? "action.selected" : "transparent",
      }}
    >
      <Stack direction="row" alignItems="center" gap={1}>
        <Typography variant="m3" sx={{ fontWeight: 600 }}>
          {item.name}
        </Typography>
        {item.first_seen && (
          <Tooltip arrow title={`First seen ${shortDay(item.first_seen)}`}>
            <Chip size="small" label={shortDay(item.first_seen)} />
          </Tooltip>
        )}
        <Box sx={{ flex: 1 }} />
        <Typography
          variant="s1"
          sx={{ fontWeight: 600, fontVariantNumeric: "tabular-nums" }}
          title={`${formatCount(item.sessions)} ${units.many} this week`}
        >
          {formatCount(item.sessions)}
        </Typography>
      </Stack>
      {daily.length > 0 && (
        <Tooltip arrow title={days} placement="top">
          <Box>
            <DailyBars
              values={daily}
              height={40}
              highlightFrom={first < 0 ? 0 : first}
              label={`${capitalised(units.many)} a day${span ? `, ${span.first} to ${span.last}` : ""}: ${daily.join(", ")}`}
            />
          </Box>
        </Tooltip>
      )}
      {map && <MiniMap projectId={projectId} item={item} units={units} />}
      {item.quotes?.slice(0, 1).map(({ quote }) => (
        <Typography
          key={quote}
          variant="s1"
          color="text.secondary"
          sx={{ overflowWrap: "anywhere" }}
        >
          {`“${quote}”`}
        </Typography>
      ))}
      {canWrite && (
        <Stack direction="row" alignItems="center" gap={1}>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={decision.isPending}
            startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
            onClick={add}
          >
            Add topic
          </Button>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            aria-haspopup="menu"
            disabled={decision.isPending}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
            onClick={(event) => setAnchor(event.currentTarget)}
          >
            Merge into
          </Button>
          <Box sx={{ flex: 1 }} />
          <Button
            size="small"
            color="inherit"
            disabled={decision.isPending}
            title="Keeps its units under Other. The nightly run will not suggest it again unless it doubles in size."
            onClick={ignore}
          >
            Ignore
          </Button>
        </Stack>
      )}
      {anchor && (
        <MergeMenu
          anchor={anchor}
          item={item}
          topics={topics}
          loading={topicsLoading}
          onPick={merge}
          onClose={() => setAnchor(null)}
        />
      )}
    </Stack>
  );
}
Suggestion.propTypes = {
  item: PropTypes.object.isRequired,
  projectId: PropTypes.string.isRequired,
  canWrite: PropTypes.bool,
  topics: PropTypes.array.isRequired,
  topicsLoading: PropTypes.bool,
  units: PropTypes.object.isRequired,
  flash: PropTypes.bool,
  // Whether to read and draw its mini-map (the first few cards only).
  map: PropTypes.bool,
  // Called with the suggestion once it is ignored.
  onIgnored: PropTypes.func.isRequired,
  // Opens a topic (its id and lens) from an add or merge toast.
  onOpenTopic: PropTypes.func,
};

// "Ignored X" with Undo, in the drawer's body, focused when it appears.
function IgnoredNote({ item, units, projectId, onDone }) {
  const decision = useReviewDecision();
  const undo = useRef(null);
  useEffect(() => {
    undo.current?.focus();
  }, [item.id]);
  const reopen = async () => {
    try {
      await decision.mutateAsync({
        projectId,
        itemId: item.id,
        action: "reopen",
        into: null,
        name: null,
      });
      onDone();
    } catch (err) {
      enqueueSnackbar(errorMessage(err, "Could not undo this."), {
        variant: "error",
      });
    }
  };
  return (
    <Alert
      severity="info"
      role="status"
      sx={{ mb: 1.5 }}
      action={
        <Button
          ref={undo}
          color="inherit"
          size="small"
          disabled={decision.isPending}
          onClick={reopen}
        >
          Undo
        </Button>
      }
    >
      {`Ignored “${item.name}”. Its ${units.many} stay under Other, and it will not be suggested again unless it doubles.`}
    </Alert>
  );
}
IgnoredNote.propTypes = {
  item: PropTypes.shape({ id: PropTypes.string, name: PropTypes.string })
    .isRequired,
  units: PropTypes.object.isRequired,
  projectId: PropTypes.string.isRequired,
  onDone: PropTypes.func.isRequired,
};

export default function ReviewDrawer({
  projectId,
  units,
  focusId,
  onClose,
  onOpenTopic,
}) {
  const query = useTopicReview(projectId);
  const canWrite = useCanStartRuns();
  const items = query.data?.items ?? [];
  // The topics a suggestion can merge into: its grouping's, this week.
  const want = useLiveRead(
    "overview",
    { project_id: projectId, lens: items[0]?.lens ?? "want" },
    canWrite && items.length > 0,
  );
  const topics = want.data?.topics ?? [];
  const body = useRef(null);
  const [flash, setFlash] = useState(null);
  const [ignored, setIgnored] = useState(null);
  const ready = items.some((item) => item.id === focusId);
  // The focused card's mini-map (the read its card makes, shared): the
  // cards above it grow once theirs land, so the scroll and the mark wait
  // for it, and the mark is seen where the card settles.
  const focusMap = useReviewMiniMap(projectId, ready ? focusId : null);
  const settled = ready && !focusMap.isLoading;
  useEffect(() => {
    if (!focusId || !settled) return undefined;
    // The drawer's body mounts in a portal a render later: look then.
    const look = setTimeout(() => {
      const card = body.current?.querySelector(`[data-review-id="${focusId}"]`);
      card?.scrollIntoView?.({ block: "nearest" });
    }, 0);
    setFlash(focusId);
    const timer = setTimeout(() => setFlash(null), FLASH_MS);
    return () => {
      clearTimeout(look);
      clearTimeout(timer);
    };
  }, [focusId, settled]);
  const totals = reviewTotals(items);
  const span = sharedSpan(items);
  const note = ignored && (
    <IgnoredNote
      item={ignored}
      units={units}
      projectId={projectId}
      onDone={() => setIgnored(null)}
    />
  );
  let content;
  if (query.isLoading) content = <Skeleton variant="rounded" height={180} />;
  else if (query.isError)
    content = (
      <Alert
        severity="warning"
        action={<Button onClick={() => query.refetch()}>Retry</Button>}
      >
        Could not load the new topics.
      </Alert>
    );
  else if (!items.length)
    content = (
      <Stack>
        {note}
        <Stack alignItems="center" gap={1} sx={{ py: 6 }}>
          <Iconify icon="solar:check-circle-linear" width={22} />
          <Stack direction="row" alignItems="center" gap={0.75}>
            <Typography variant="m3" sx={{ fontWeight: 600 }}>
              All caught up
            </Typography>
            <InfoTip title={CAUGHT_UP_HELP} />
          </Stack>
        </Stack>
      </Stack>
    );
  else
    content = (
      <Stack>
        {note}
        <Stack direction="row" alignItems="center" gap={0.75} sx={{ mb: 1 }}>
          <Typography variant="s1" sx={{ fontWeight: 500 }}>
            {`${totals.count} new · ${formatCount(totals.sessions)} ${units.many}`}
          </Typography>
          <InfoTip
            title={`Groups Topics found in ${units.many} that fit no existing topic. Until you decide, their ${units.many} count under Other. Added topics go to What users want.`}
          />
        </Stack>
        {/* The days the cards' bars cover, drawn once above them. */}
        {span && (
          <Stack
            direction="row"
            justifyContent="space-between"
            data-testid="review-days"
            sx={{ mb: 0.5 }}
          >
            <Typography variant="s3" color="text.secondary">
              {span.first}
            </Typography>
            <Typography variant="s3" color="text.secondary">
              {span.last}
            </Typography>
          </Stack>
        )}
        {items.map((item, i) => (
          <Suggestion
            key={item.id}
            item={item}
            projectId={projectId}
            canWrite={canWrite}
            topics={topics}
            topicsLoading={want.isLoading}
            units={units}
            flash={flash === item.id}
            map={i < MAX_MAPS || item.id === focusId}
            onIgnored={setIgnored}
            onOpenTopic={onOpenTopic}
          />
        ))}
      </Stack>
    );
  return (
    <CustomizeDrawer
      title={`Review new topics (${items.length})`}
      width={640}
      onClose={onClose}
      bodyRef={body}
    >
      {content}
    </CustomizeDrawer>
  );
}

ReviewDrawer.propTypes = {
  projectId: PropTypes.string.isRequired,
  units: PropTypes.shape({
    one: PropTypes.string,
    many: PropTypes.string,
  }).isRequired,
  // The suggestion to scroll to and mark, when opened from one.
  focusId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  // Opens a topic page, `(topicId, lens)`: the add and merge toasts offer
  // "Open topic" when given.
  onOpenTopic: PropTypes.func,
};
