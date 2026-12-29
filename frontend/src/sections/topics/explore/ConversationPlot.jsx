import React, {
  useEffect,
  useId,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Tooltip, Typography, useTheme } from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import { capNewHalos, displayGroup } from "./live/mapDisplay";
import { seriesColor } from "src/theme/data-colors";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { OUTCOMES } from "./mapEvidence";
import {
  HOME,
  cameraMove,
  focusCamera,
  layoutClusters,
  makeProjection,
  pointsInBox,
  projectGroup,
  zoomAround,
  zoomCamera,
} from "./conversationLayout";
import { carryLabels, placeLabels, textMeasure } from "./live/mapLabels";
import { GroupCard, MapDots, MapLabel, PointCard } from "./live/MapMarks";
import {
  clickGate,
  failedWords,
  flightTarget,
  floorFade,
  groupCount,
  groupName,
  labelCandidates,
  lobeRings,
  lowMatchIds,
  morphPoints,
  moveRings,
  wholeLobe,
} from "./live/mapLayers";
import { mapColors, pointValue, storyKeys } from "./live/mapScale";
import { pointsInLasso, shareOfAll } from "./live/mapPanelModel";

const position = (p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`;
const reducedMotion = () =>
  window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;

// The labels are placed again this long after the map last moved.
const SETTLE_MS = 150;
// A label of this priority (mapLayers' labelCandidates) is placed at once.
const NOW_PRIORITY = 75;
// A dot this near the pointer answers through a label that lies over it.
const UNDER_LABEL = 5;

// Keep animation local to the plot, with one clock for the entire sample.
// IDs present before and after regrouping fly to their new place; new ones
// fade in and the ones that left fade out.
function useRegrouping(projected, grouping) {
  const previous = useRef({ grouping, projected });
  const latest = useRef(projected);
  latest.current = projected;
  const [motion, setMotion] = useState(null);
  useLayoutEffect(() => {
    const before = previous.current;
    if (before.grouping === grouping) return undefined;
    if (!window.requestAnimationFrame || reducedMotion()) {
      setMotion(null);
      return undefined;
    }
    const origins = new Map();
    for (const group of before.projected) {
      for (const p of group.points) origins.set(p.id, p);
    }
    const kept = new Set();
    for (const group of latest.current) {
      for (const p of group.points) kept.add(p.id);
    }
    const leaving = before.projected
      .map((g) => ({
        ...g,
        points: g.points.filter((p) => !kept.has(p.id)),
      }))
      .filter((g) => g.points.length);
    const start = performance.now();
    let frame;
    const step = (now) => {
      const t = Math.min(1, Math.max(0, (now - start) / 600));
      if (t === 1) {
        setMotion(null);
        return;
      }
      setMotion({ origins, leaving, progress: t * t * (3 - 2 * t) });
      frame = requestAnimationFrame(step);
    };
    step(start);
    return () => cancelAnimationFrame(frame);
  }, [grouping]);
  const drawn = useMemo(
    () =>
      motion
        ? morphPoints(projected, motion.origins, motion.progress)
        : projected,
    [motion, projected],
  );
  useLayoutEffect(() => {
    previous.current = { grouping, projected: drawn };
  }, [grouping, drawn]);
  return { drawn, motion };
}

function floorGrid(project, width, height) {
  const bounds = [width * 0.46, height * 0.46];
  const lines = [];
  bounds.forEach((edge, axis) => {
    const other = bounds[1 - axis];
    const point = (a, b) => (axis ? project(b, a) : project(a, b));
    for (let i = -Math.floor(edge / 36); i <= Math.floor(edge / 36); i += 1) {
      lines.push(
        `M${position(point(i * 36, -other))}L${position(point(i * 36, other))}`,
      );
    }
  });
  return lines.join("");
}

// One stroked path per colour instead of a DOM node or event listener per
// session. Picking uses the same projected points, in CSS pixels.
function pointPaths(group, color, colors, mode, pointColors) {
  const paths = new Map();
  group.points.forEach((p) => {
    const fill =
      pointColors?.get(p.id) ??
      (mode === "topic" ? color : colors[p[mode]] ?? colors.unclear);
    if (!paths.has(fill)) paths.set(fill, []);
    paths.get(fill).push(`M${position(p)}h0.01`);
  });
  return [...paths].map(([fill, path]) => (
    <path
      key={fill}
      d={path.join("")}
      stroke={fill}
      strokeLinecap="round"
      strokeWidth={Math.min(
        8,
        (group.points.length < 40 ? 5 : 3.6) * group.scale,
      )}
    />
  ));
}

// The dot under the pointer, within a few pixels.
function dotAt(groups, pointer, within) {
  let best = null;
  let nearest = within;
  groups.forEach((group) => {
    group.points.forEach((point) => {
      const d = Math.hypot(point.x - pointer.x, point.y - pointer.y);
      if (d < nearest) {
        best = { group, point };
        nearest = d;
      }
    });
  });
  return best;
}

// The dot under the pointer, else the halo it is in. Other has no halo, so
// only its dots answer.
function pick(groups, pointer) {
  const dot = dotAt(groups, pointer, 8);
  if (dot) return dot;
  let halo = null;
  groups.forEach((group) => {
    if (
      group.topic.kind !== "other" &&
      Math.hypot(group.x - pointer.x, group.y - pointer.y) <= group.radius + 5
    ) {
      halo = { group };
    }
  });
  return halo;
}

// Whether the map stands still: false from a move of the camera until it has
// stood for a moment.
function useStill(camera) {
  const [stood, setStood] = useState(camera);
  useEffect(() => {
    const timer = setTimeout(() => setStood(camera), SETTLE_MS);
    return () => clearTimeout(timer);
  }, [camera]);
  return stood === camera;
}

function useViewport(ref) {
  const [size, setSize] = useState({ width: 880, height: 430 });
  useEffect(() => {
    const node = ref.current;
    const update = () => {
      if (node.clientWidth && node.clientHeight) {
        setSize({ width: node.clientWidth, height: node.clientHeight });
      }
    };
    update();
    if (!window.ResizeObserver) {
      window.addEventListener("resize", update);
      return () => window.removeEventListener("resize", update);
    }
    const observer = new ResizeObserver(update);
    observer.observe(node);
    return () => observer.disconnect();
  }, [ref]);
  return size;
}

function labelLocations(groups, width, height, selected) {
  const boxes = [];
  const priority = (group) => (group.topic.id === selected ? 1 : 0);
  [...groups]
    .sort((a, b) => priority(b) - priority(a))
    .forEach((group) => {
      if (
        boxes.length >= 24 ||
        group.x < 0 ||
        group.x > width ||
        group.y < 0 ||
        group.y > height
      )
        return;
      const w = Math.min(200, width * 0.85, group.topic.name.length * 7 + 64);
      const left = Math.max(3, Math.min(width - w - 3, group.x - w / 2));
      const top = [
        group.y + group.radius + 3,
        group.y - group.radius - 25,
      ].find(
        (y) =>
          y >= 0 &&
          y + 22 < height &&
          !boxes.some(
            (b) =>
              b.left < left + w &&
              b.left + b.w > left &&
              Math.abs(b.top - y) < 23,
          ),
      );
      if (top != null) boxes.push({ group, w, left, top });
    });
  return boxes;
}

// The smaller maps' canvas heights: an Explore card and a topic page.
const SMALL = { card: 348, topic: 440 };

/** Whether a label is faded: another group is open, it is a neighbour on a
 * topic page, or a filter leaves out most of its group. */
const isDim = (label, { selected, focusTopic, lowMatch }) =>
  (Boolean(selected) && label.owner !== selected) ||
  (Boolean(focusTopic) && label.kind === "group") ||
  lowMatch.has(label.owner);

// The groups in size order, for Tab and Shift-Tab.
const sizeOf = (group) => group.topic.size ?? group.points.length;
const bySize = (groups) => [...groups].sort((a, b) => sizeOf(b) - sizeOf(a));

export default function ConversationPlot({
  groups,
  grouping,
  visible,
  mode,
  colors,
  pointColors,
  is3d,
  selected,
  pinned,
  read = null,
  onPick,
  camera,
  setCamera,
  selecting,
  onSelect,
  spread = true,
  scale = null,
  isolated = null,
  exact = true,
  meta = {},
  highlights,
  focus = null,
  focusLobe = null,
  onFly,
  onFit,
  onOpenGroup,
  onOpenPoint,
  labelMemo = null,
  mapName = "Session clusters",
  size = "full",
  focusTopic = null,
  moves = null,
  bright = null,
  extras = null,
  fade = null,
  compare = false,
  surfaceRef = null,
  onEnterGroup = null,
  children = null,
}) {
  const theme = useTheme();
  const surface = useRef(null);
  useImperativeHandle(surfaceRef, () => surface.current, []);
  const drawing = useRef(null);
  // In the map's own pixels, for an event on the drawing or on a label.
  const localPoint = (event) => {
    const box = surface.current.getBoundingClientRect();
    return { x: event.clientX - box.left, y: event.clientY - box.top };
  };
  const gesture = useRef(null);
  // Whether the last press on a label became a drag of the map.
  const dragged = useRef(false);
  const frame = useRef(null);
  // A click held for a possible double-click, and what it landed on.
  const clicks = useRef(null);
  if (!clicks.current) clicks.current = clickGate();
  const lastHit = useRef(null);
  const ownMemo = useRef(new Map());
  const sides = labelMemo ?? ownMemo.current;
  const view = useRef(null);
  const [hover, setHover] = useState(null);
  const [box, setBox] = useState(null);
  const [lasso, setLasso] = useState(null);
  // The group that was open last, and what is said aloud of the one that the
  // keyboard is on.
  const lastOpen = useRef(null);
  const [said, setSaid] = useState("");
  const hintId = useId();
  const { width, height: availableHeight } = useViewport(surface);
  const spatial = Boolean(groups[0]?.spatial);
  const compact = spatial && width < 700;
  const height = compact
    ? Math.max(140, availableHeight - 108)
    : availableHeight;
  const palette = useMemo(() => mapColors(theme), [theme]);
  const fly = onFly ?? setCamera;
  const flight = useRef(fly);
  flight.current = fly;
  const world = useMemo(
    () => layoutClusters(groups, width, height, focusTopic),
    [groups, width, height, focusTopic],
  );
  // The live map's 2D is its own camera seen from above, so the switch can
  // fly between the two; the report map keeps its flat projection.
  const project = useMemo(
    () => makeProjection(camera, width, height, spatial || is3d),
    [camera, width, height, is3d, spatial],
  );
  const target = useMemo(() => {
    const drawn = world.flatMap((group) => {
      const points = visible.get(group.topic.id);
      if (!points?.length) return [];
      const shown = displayGroup(
        projectGroup({ ...group, points }, project),
        spread,
        camera.zoom,
        group.topic.id === focusTopic ? Infinity : undefined,
      );
      if (!spatial) return [shown];
      // Dots drawn besides: faded (left out by a filter) or last week's.
      const more = extras?.get(group.topic.id) ?? [];
      const extra = more.length
        ? projectGroup({ ...group, points: more }, project).points
        : [];
      const faded = extra.filter((p) => p.look === "faded").length;
      const match = points.length / (points.length + faded);
      return [{ ...shown, rings: lobeRings(shown), extra, match }];
    });
    // A topic sorted in since the nightly layout: a halo its size, not its
    // scattered dots' spread.
    return spatial ? capNewHalos(drawn) : drawn;
  }, [
    world,
    visible,
    project,
    spread,
    spatial,
    extras,
    camera.zoom,
    focusTopic,
  ]);
  // A group with no dot in view still draws its faded or last week's dots.
  const loose = useMemo(() => {
    if (!spatial || !extras?.size) return [];
    return world.flatMap((group) => {
      const more = extras.get(group.topic.id);
      if (visible.get(group.topic.id)?.length || !more?.length) return [];
      return [projectGroup({ ...group, points: more }, project)];
    });
  }, [spatial, extras, world, visible, project]);
  const { drawn: projected, motion } = useRegrouping(target, grouping);
  // Where the dots belong, not where a change of grouping has them on the way.
  view.current = { camera, width, height, projected: target };
  // A group merged into another while the merge is pending: drawn in its
  // target's colour, its own labels left to the "Moving into" ring.
  const mergedAway = useMemo(() => {
    const out = new Map();
    for (const move of moves ?? []) {
      if (!move.group) continue;
      const into = move.into.id;
      const target = projected.find(
        (g) => g.topic.topic_id === into || g.topic.id === into,
      );
      if (target) out.set(move.group, target);
    }
    return out;
  }, [projected, moves]);
  // A filter that leaves none of a group's dots keeps its label, dimmed, so
  // the labels do not change with the filters.
  const labelled = useMemo(
    () => [...projected, ...loose.map((g) => ({ ...g, match: 0 }))],
    [projected, loose],
  );
  const showLobes = spatial && scale?.kind !== "ramp" && !isolated;
  const groupColor = (group) => {
    const shown = mergedAway.get(group.topic.id) ?? group;
    return scale?.groupColor?.(shown) ?? seriesColor(theme, shown.index);
  };
  const hovered = hover?.group?.topic.id;
  // The group the labels are placed for: not the one whose label is under
  // the pointer (see hoverLabel).
  const placedFor = hover?.fromLabel ? hover.placedFor : hovered;
  // Merged suggestions, until the sort run moves them: their dots take the
  // target topic's colour inside a dotted ring.
  const moving = useMemo(() => moveRings(projected, moves), [projected, moves]);
  const movedTo = useMemo(() => {
    const out = new Map();
    for (const move of moves ?? []) {
      const into = move.into.id;
      const target = projected.find(
        (g) => g.topic.topic_id === into || g.topic.id === into,
      );
      for (const id of move.ids) out.set(id, target);
    }
    return out;
  }, [projected, moves]);
  const measure = useMemo(() => textMeasure(theme.typography), [theme]);
  // A group that matches a filter far less than the map as a whole keeps a
  // dim label (map.js:929): a filter that matches a part of every group
  // dims none.
  const lowMatch = useMemo(() => lowMatchIds(labelled), [labelled]);
  const still = useStill(camera);
  // The labels as they were last placed, and which had asked for a place.
  const stood = useRef({ asked: new Set(), placed: [] });
  const labels = useMemo(() => {
    if (compact) return projected.slice(0, 24).map((group) => ({ group }));
    if (!spatial) return labelLocations(projected, width, height, selected);
    const obstacles = [];
    for (const g of labelled) {
      if (g.topic.kind !== "other")
        obstacles.push({
          id: g.topic.id,
          x: g.x,
          y: g.y,
          r: g.radius,
          open: g.topic.id === selected,
        });
      for (const ring of g.rings ?? []) {
        obstacles.push({
          id: `lobe:${ring.lobe.id}`,
          owner: g.topic.id,
          x: ring.x,
          y: ring.y,
          r: ring.r,
          ring: true,
        });
      }
    }
    const plain = !selected && !isolated;
    const candidates = labelCandidates({
      projected: labelled,
      mode: size,
      focusTopic,
      zoom: camera.zoom,
      selected,
      hovered: placedFor,
      highlights,
      answerId: meta.answer?.cluster_id,
      exact,
      showLobes,
      focusLobe,
      width,
      height,
      compare,
      measure,
    })
      .filter((c) => !mergedAway.has(c.group?.topic?.id))
      .map((c) => ({
        ...c,
        remember: plain && c.remember,
        faded: isDim(c, { selected, focusTopic, lowMatch }),
      }));
    for (const ring of moving) {
      // A topic just named from these dots: sorting, until a read draws it.
      const name = ring.into.added
        ? `${ring.into.name} · Sorting`
        : `Moving into ${ring.into.name}`;
      candidates.push({
        key: ring.key,
        owner: ring.key,
        kind: "move",
        group: { topic: { id: ring.key, name, flags: {} } },
        name,
        x: ring.x,
        y: ring.y,
        r: ring.r,
        ring: true,
        w: name.length * 6.8 + 10,
        h: 18,
        priority: 85,
      });
    }
    // Moving, they go along as they are, unless one comes that can't wait: a
    // suggestion put back, the open group's failing part.
    const { asked, placed } = stood.current;
    const waits = (c) => asked.has(c.key) || c.priority < NOW_PRIORITY;
    if (!still && placed.length && candidates.every(waits))
      return carryLabels(candidates, placed);
    // Every drawn dot, by its group: a label never sits over another
    // group's (Other's too). The dots a filter fades count as before, so
    // a filter landing never moves a label onto a spot they keep.
    const dotsOf = (g) => [
      ...g.points,
      ...(g.extra ?? []).filter((p) => p.look === "faded"),
    ];
    const dots = labelled.flatMap((g) =>
      dotsOf(g).map((p) => ({ x: p.x, y: p.y, owner: g.topic.id })),
    );
    stood.current = {
      asked: new Set(candidates.map((c) => c.key)),
      placed: placeLabels(candidates, obstacles, width, height, sides, dots),
    };
    return stood.current.placed;
  }, [
    sides,
    still,
    measure,
    lowMatch,
    compact,
    spatial,
    projected,
    labelled,
    width,
    height,
    selected,
    placedFor,
    highlights,
    meta.answer,
    camera.zoom,
    exact,
    showLobes,
    focusLobe,
    isolated,
    size,
    focusTopic,
    moving,
    mergedAway,
    compare,
  ]);
  // The marked dot: the one a panel row points at or that is read, in any
  // group.
  let marked = null;
  for (const group of pinned ? projected : []) {
    const point = group.points.find((p) => p.id === pinned);
    if (point) marked = { group, point };
  }
  useEffect(
    () => () => {
      cancelAnimationFrame(frame.current);
      clicks.current?.cancel();
    },
    [],
  );

  // Wheel and pinch zoom toward the pointer (a native listener: React's
  // wheel handler cannot stop the page from scrolling). A small map lies in a
  // page one scrolls: there the wheel scrolls it, and zooms with Ctrl or Cmd
  // (a pinch says Ctrl too).
  const inPage = Boolean(SMALL[size]);
  useEffect(() => {
    const node = surface.current;
    if (!node || !spatial) return undefined;
    const wheel = (event) => {
      if (inPage && !event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      const rect = node.getBoundingClientRect();
      const at = {
        x: event.clientX - rect.left - rect.width / 2,
        y: event.clientY - rect.top - view.current.height / 2,
      };
      const step = Math.max(-120, Math.min(120, event.deltaY));
      setCamera((c) => zoomAround(c, Math.exp(-step * 0.0022), at));
    };
    node.addEventListener("wheel", wheel, { passive: false });
    return () => node.removeEventListener("wheel", wheel);
  }, [spatial, inPage, setCamera]);

  // "Show me", the group list and Tab fly to a group (or its failing part),
  // again once the panel that opens beside the map has narrowed it.
  useEffect(() => {
    const now = view.current;
    if (!focus?.id || !now) return;
    const group = now.projected.find((g) => g.topic.id === focus.id);
    if (!group?.points.length) return;
    const to = flightTarget(group, focus.lobeId, now.camera.zoom);
    flight.current(focusCamera(now.camera, to, width, height, to.share));
  }, [focus, width, height]);

  const move = (event) => {
    const start = gesture.current;
    const at = localPoint(event);
    if (!start) {
      if (selecting) return;
      cancelAnimationFrame(frame.current);
      frame.current = requestAnimationFrame(() => {
        const hit = pick(projected, at);
        // The card never covers the hovered group's own label.
        const own = hit && labels.find((l) => l.key === hit.group.topic.id);
        const avoid = own?.w
          ? [own.left - 4, own.top - 4, own.left + own.w + 4, own.top + 22]
          : undefined;
        setHover(hit ? { ...hit, at, visible, avoid } : null);
      });
      return;
    }
    const dx = at.x - start.x;
    const dy = at.y - start.y;
    if (!start.dragging && Math.hypot(dx, dy) < 4) return;
    if (!start.dragging && start.onLabel) {
      // From here on the drawing has the pointer, as in a drag begun on it.
      dragged.current = true;
      setHover(null);
      drawing.current?.setPointerCapture?.(event.pointerId);
    }
    start.dragging = true;
    cancelAnimationFrame(frame.current);
    // The live map's lasso: a freehand outline, a point every few pixels.
    if (start.select === "lasso") {
      const last = start.path[start.path.length - 1];
      if (Math.hypot(at.x - last.x, at.y - last.y) >= 3) start.path.push(at);
      const path = [...start.path];
      frame.current = requestAnimationFrame(() => setLasso(path));
      return;
    }
    if (selecting || start.select === "box") {
      frame.current = requestAnimationFrame(() =>
        setBox({
          x: Math.min(start.x, at.x),
          y: Math.min(start.y, at.y),
          width: Math.abs(dx),
          height: Math.abs(dy),
        }),
      );
      return;
    }
    frame.current = requestAnimationFrame(() =>
      setCamera(cameraMove(start.camera, dx, dy, start.orbit)),
    );
  };

  // A press on the drawing, or on a label over it: whether it begins a drag.
  const press = (event, onLabel = false) => {
    // Drag rotates in 3D and pans in 2D; right-drag or Ctrl/Cmd-drag always
    // pans.
    const pan = event.button === 2 || event.ctrlKey || event.metaKey;
    if ((event.button !== 0 && !pan) || !event.isPrimary) return false;
    cancelAnimationFrame(frame.current);
    const at = localPoint(event);
    // On the live map the Select tool or Shift-drag lassoes dots and
    // Alt-Shift-drag draws a box; Shift adds to the selection.
    let select = null;
    if (spatial && !pan && (selecting || event.shiftKey))
      select = event.shiftKey && event.altKey ? "box" : "lasso";
    dragged.current = false;
    gesture.current = {
      ...at,
      camera,
      orbit: is3d && !event.shiftKey && !pan,
      pan: event.button === 2,
      select,
      add: event.shiftKey,
      path: [at],
      onLabel,
    };
    return true;
  };

  const fit = () => (onFit ? onFit() : setCamera(HOME));
  // Opening a group flies to it, except on a topic page's map, which keeps
  // its view (Fit still frames everything).
  const flies = size !== "topic";
  const openGroup = (group) => {
    if (onOpenGroup) {
      onOpenGroup(group.topic.id, null);
      return;
    }
    onPick(group.topic.id);
    const to = flightTarget(group, null, camera.zoom);
    if (flies) fly(focusCamera(camera, to, width, height));
  };
  // Tab and Shift-Tab step through the groups by size and open each one;
  // past the last (or the first) the focus moves on out of the map. The group
  // one is on is said aloud, and Enter goes into its panel; one whose panel was
  // closed is still the one Tab goes on from and Enter opens.
  if (selected) lastOpen.current = selected;
  const landedOn = projected.find((g) => g.topic.id === lastOpen.current)?.topic
    .id;
  const wordsOf = (group, place) => {
    const { topic } = group;
    const sessions = groupCount(group, exact);
    const { one = "session", many = "sessions" } = meta.unit_label ?? {};
    // Both are of this week, so not beside the number of another window.
    const share = exact
      ? shareOfAll(topic, { lens: grouping, meta, sessions })
      : null;
    const failed = exact ? failedWords(topic, meta.outcome_labels) : "";
    const name = groupName(topic);
    return [
      topic.kind === "emerging" ? `${name}, suggested` : name,
      `${formatCount(sessions)} ${sessions === 1 ? one : many}`,
      share == null ? "" : `${formatPercent(share)} of all`,
      failed,
      place,
    ]
      .filter(Boolean)
      .join(", ");
  };
  const stepGroup = (back) => {
    const order = bySize(projected);
    const at = order.findIndex((g) => g.topic.id === landedOn);
    const next = back ? (at < 0 ? order.length - 1 : at - 1) : at + 1;
    if (next < 0 || next >= order.length) return false;
    openGroup(order[next]);
    setSaid(wordsOf(order[next], `group ${next + 1} of ${order.length}`));
    return true;
  };

  const handleKey = (event) => {
    if (event.key === "Escape") {
      cancelAnimationFrame(frame.current);
      setBox(null);
      setLasso(null);
      gesture.current = null;
    }
    if (event.target !== event.currentTarget || event.ctrlKey || event.metaKey)
      return;
    const offset = {
      ArrowLeft: [-24, 0],
      ArrowRight: [24, 0],
      ArrowUp: [0, -24],
      ArrowDown: [0, 24],
    }[event.key];
    const { key } = event;
    if (offset)
      setCamera(cameraMove(camera, ...offset, is3d && !event.shiftKey));
    else if (key === "+" || key === "=") setCamera(zoomCamera(camera, 1.25));
    else if (key === "-") setCamera(zoomCamera(camera, 0.8));
    else if (key.toLowerCase() === "f") fit();
    else if (key === "Enter" && spatial && onEnterGroup && landedOn)
      onEnterGroup(landedOn);
    else if (key !== "Tab" || !spatial || !stepGroup(event.shiftKey)) return;
    event.preventDefault();
  };

  // Double-click a group to fly to it and open it; empty space fits all.
  // The first click is held (clickGate), so it neither opens its dot nor
  // moves the camera, and the group is the one under the clicks.
  const onDoubleClick = (event) => {
    if (!spatial || selecting) return;
    clicks.current.double();
    const hit = lastHit.current ?? pick(projected, localPoint(event));
    lastHit.current = null;
    if (!hit) {
      fit();
      return;
    }
    // A double-click opens the group and flies in to it, as its label does.
    openGroup(hit.group);
  };

  // `dot`: the dot under the label that the pointer is on ({group, point,
  // at}), which has its own card.
  const hoverLabel = (label, dot = null) => {
    if (gesture.current) return;
    if (!label) {
      setHover(null);
      return;
    }
    const { left, top, w, h } = label;
    setHover((now) => ({
      group: label.group,
      lobe: label.lobe,
      label: label.key,
      at: { x: left, y: top + h },
      ...dot,
      avoid: [left - 4, top - 4, left + w + 4, top + h + 4],
      visible,
      // On a label the labels stay where they are: placed again for the
      // hovered group, the label under the pointer could move away before
      // the click lands. The layout keeps the group it was placed for.
      fromLabel: true,
      placedFor: now?.fromLabel ? now.placedFor : now?.group?.topic.id,
    }));
  };
  // A label lies over the drawing: the map is dragged from it all the same,
  // and a dot under it answers the pointer first.
  const overLabel = (label, event) => {
    if (gesture.current) {
      move(event);
      return;
    }
    const at = localPoint(event);
    const dot = dotAt(projected, at, UNDER_LABEL);
    if (dot) hoverLabel(label, { ...dot, at, lobe: null });
    else if (hover?.point || hover?.label !== label.key) hoverLabel(label);
  };
  const openDot = ({ group, point }) => {
    onPick(group.topic.id, point.id);
    onOpenPoint?.(point, group);
  };
  // A label opens its group (or failing part) and flies there.
  const pickLabel = (label, event) => {
    // Pressed with a key (detail 0) it has no place, and was not dragged.
    const pointed = event.detail > 0;
    if (pointed && dragged.current) return;
    const dot = pointed
      ? dotAt(projected, localPoint(event), UNDER_LABEL)
      : null;
    if (dot) {
      clicks.current.click(() => openDot(dot));
      return;
    }
    if (label.kind === "sub" || label.kind === "move") return;
    if (onOpenGroup) onOpenGroup(label.owner, label.lobe?.id ?? null);
    else onPick(label.owner);
  };

  const gridOpacity = spatial
    ? floorFade(camera.tilt, theme.palette.mode)
    : 0.5;
  const fill = theme.palette.mode === "dark" ? 0.62 : 1;
  const opacityOf = (p) => {
    if (isolated && !isolated.has(scale?.valueOf(p))) return 0.12;
    // Selected dots, or the failing part being read, stay bright; the hub's
    // filters fade the dots they leave out, in place.
    if (bright && !bright.has(p.id)) return 0.12;
    if (fade && p.day === fade.day) return 0.85 * fade.progress;
    // A topic page fades the nearby topics around its own.
    if (focusTopic && p.source?.id !== focusTopic) return 0.3;
    if (p.entering && motion) return 0.85 * motion.progress;
    // While a session is read the others step back a little.
    return read && p.id !== read ? 0.5 : 0.85;
  };
  const dotColor = (p, group, color) => {
    const target = movedTo.get(p.id);
    if (target && scale?.id === "topic") return groupColor(target);
    return scale?.colorOf(p, group) ?? color;
  };
  const dimmed = (label) => isDim(label, { selected, focusTopic, lowMatch });
  const dotSize = (group) => Math.max(3, Math.min(7, 4 * group.scale));
  let canvas = spatial
    ? "clamp(370px, 51vh, 610px)"
    : "clamp(340px, 48vh, 540px)";
  if (SMALL[size]) canvas = SMALL[size];
  const hoverAvoid = hover?.avoid;
  const leads = spatial && !compact ? labels.filter((label) => label.lead) : [];
  const unitMany = meta.unit_label?.many ?? "sessions";
  const hoverColor = hover?.group ? groupColor(hover.group) : null;
  const pointColor =
    hover?.point && scale ? scale.colorOf(hover.point, hover.group) : null;
  const markedColor = marked
    ? dotColor(marked.point, marked.group, groupColor(marked.group))
    : null;

  return (
    <Box
      ref={surface}
      role="group"
      aria-label={mapName}
      aria-describedby={spatial ? hintId : undefined}
      tabIndex={0}
      onKeyDown={handleKey}
      sx={{
        flex: 1,
        minWidth: 0,
        position: "relative",
        overflow: "hidden",
        minHeight: SMALL[size] ?? { xs: 340, md: spatial ? 450 : 410 },
        height: canvas,
        "&:focus-visible": {
          outline: (t) => `2px solid ${t.palette.border.focus}`,
          outlineOffset: -2,
        },
      }}
    >
      {spatial && (
        <>
          <span id={hintId} hidden>
            Tab goes from group to group, Enter opens the one you are on, the
            arrow keys move the map
          </span>
          <Box component="span" aria-live="polite" sx={visuallyHidden}>
            {said}
          </Box>
        </>
      )}
      <Box
        component="svg"
        ref={drawing}
        aria-hidden="true"
        width="100%"
        height={compact ? height : "100%"}
        sx={{
          position: "absolute",
          inset: 0,
          touchAction: "none",
          cursor: selecting ? "crosshair" : hover ? "pointer" : "grab",
          "&:active": { cursor: selecting ? "crosshair" : "grabbing" },
        }}
        onContextMenu={(event) => event.preventDefault()}
        onDoubleClick={onDoubleClick}
        onPointerDown={(event) => {
          if (!press(event)) return;
          event.currentTarget.setPointerCapture(event.pointerId);
          setHover(null);
        }}
        onPointerMove={move}
        onPointerLeave={() => {
          if (!gesture.current) cancelAnimationFrame(frame.current);
          setHover(null);
        }}
        onPointerCancel={() => {
          cancelAnimationFrame(frame.current);
          gesture.current = null;
          setBox(null);
          setLasso(null);
        }}
        onPointerUp={(event) => {
          const start = gesture.current;
          gesture.current = null;
          if (!start) return;
          if (start.select && start.dragging) {
            cancelAnimationFrame(frame.current);
            setBox(null);
            setLasso(null);
            const end = localPoint(event);
            const ids =
              start.select === "lasso"
                ? pointsInLasso(projected, [...start.path, end])
                : pointsInBox(projected, start, end);
            onSelect(ids, start.add);
            return;
          }
          if (selecting && start.dragging) {
            cancelAnimationFrame(frame.current);
            setBox(null);
            onSelect(pointsInBox(projected, start, localPoint(event)));
            return;
          }
          if (start.dragging || start.pan) return;
          const hit = pick(projected, localPoint(event));
          const open = () => {
            onPick(hit?.group.topic.id ?? null, hit?.point?.id);
            if (hit?.point && onOpenPoint) onOpenPoint(hit.point, hit.group);
          };
          // On the live map a click waits for a possible second one.
          if (!spatial) {
            open();
            return;
          }
          lastHit.current = hit;
          clicks.current.click(open);
        }}
      >
        {gridOpacity > 0.03 && (
          <path
            d={floorGrid(project, width, height)}
            stroke={theme.palette.divider}
            opacity={gridOpacity}
          />
        )}
        {leads.map((label) => (
          <line
            key={label.key}
            x1={label.lead[0]}
            y1={label.lead[1]}
            x2={label.lead[2]}
            y2={label.lead[3]}
            stroke={theme.palette.text.disabled}
            strokeWidth={1}
            opacity={dimmed(label) ? 0.4 : 1}
          />
        ))}
        {spatial &&
          motion?.leaving.map((group) => (
            <g key={`leaving:${group.topic.id}`} opacity={1 - motion.progress}>
              <MapDots
                points={group.points}
                colorOf={() => palette.other}
                size={dotSize(group)}
              />
            </g>
          ))}
        {loose.map((group) => (
          <MapDots
            key={`loose:${group.topic.id}`}
            points={group.points.map((p) =>
              p.look === "ghost" ? { ...p, placed: true } : p,
            )}
            colorOf={(p) => dotColor(p, group, groupColor(group))}
            size={dotSize(group)}
            opacityOf={(p) => (p.look === "ghost" ? 0.35 : 0.12)}
          />
        ))}
        {projected.map((group) => {
          const color = groupColor(group);
          const active = selected === group.topic.id;
          const focused = hovered === group.topic.id;
          if (!spatial)
            return (
              <g
                key={group.topic.id}
                opacity={selected && !active && !focused ? 0.21 : 1}
              >
                <circle
                  cx={group.x}
                  cy={group.y}
                  r={group.radius}
                  fill={color}
                  fillOpacity={focused ? 0.13 : 0.065}
                  stroke={active || focused ? color : "none"}
                  strokeOpacity={active || focused ? 1 : 0.52}
                  strokeDasharray={group.topic.emerging ? "4 3" : undefined}
                  strokeWidth={active || focused ? 1.75 : 1}
                />
                {pointPaths(group, color, colors, mode, pointColors)}
              </g>
            );
          const { kind } = group.topic;
          const faded = Boolean(selected) && !active;
          const whole = showLobes && wholeLobe(group.topic);
          let stroke = "none";
          let dash;
          let strokeWidth = 1.25;
          if (active) {
            stroke = palette.selected;
            strokeWidth = 1.5;
          } else if (kind === "emerging") {
            stroke = palette.suggested;
            dash = "4 3";
            strokeWidth = 1.5;
          } else if (kind === "added") {
            stroke = palette.suggested;
            strokeWidth = 1.5;
          } else if (whole) {
            stroke = palette.failing;
          }
          const showRings = showLobes || active;
          return (
            <g
              key={group.topic.id}
              opacity={faded && !focused ? 0.35 : 1}
              data-kind={kind}
            >
              {kind !== "other" && (
                <circle
                  cx={group.x}
                  cy={group.y}
                  r={group.radius}
                  fill={kind === "emerging" ? palette.suggested : color}
                  fillOpacity={
                    (faded ? 0.03 : focused ? 0.12 : 0.07) *
                    fill *
                    Math.max(0.15, group.match ?? 1)
                  }
                  stroke={stroke}
                  strokeDasharray={dash}
                  strokeWidth={strokeWidth}
                />
              )}
              {group.extra?.length > 0 && (
                <MapDots
                  points={group.extra.map((p) =>
                    p.look === "ghost" ? { ...p, placed: true } : p,
                  )}
                  colorOf={(p) => dotColor(p, group, color)}
                  size={dotSize(group)}
                  opacityOf={(p) => (p.look === "ghost" ? 0.35 : 0.12)}
                />
              )}
              {showRings &&
                (group.rings ?? []).map((ring) =>
                  ring.scattered ? (
                    // A part spread through its group: each of its dots
                    // ringed where it sits, never the group's outline.
                    <g key={ring.lobe.id} data-testid="lobe-dots">
                      {ring.members.map((p) => (
                        <circle
                          key={p.id}
                          cx={p.x}
                          cy={p.y}
                          r={dotSize(group) / 2 + 1.5}
                          fill="none"
                          stroke={palette.failing}
                          strokeWidth={focusLobe === ring.lobe.id ? 1.25 : 1}
                        />
                      ))}
                    </g>
                  ) : (
                    <circle
                      key={ring.lobe.id}
                      cx={ring.x}
                      cy={ring.y}
                      r={ring.r}
                      fill="none"
                      stroke={palette.failing}
                      strokeWidth={focusLobe === ring.lobe.id ? 1.75 : 1.25}
                    />
                  ),
                )}
              <MapDots
                points={group.points}
                colorOf={(p) => dotColor(p, group, color)}
                size={dotSize(group)}
                opacityOf={opacityOf}
              />
            </g>
          );
        })}
        {moving.map((ring) => (
          <circle
            key={ring.key}
            cx={ring.x}
            cy={ring.y}
            r={ring.r}
            fill="none"
            stroke={theme.palette.text.disabled}
            strokeWidth={1.25}
            strokeDasharray="0.5 3"
            strokeLinecap="round"
          />
        ))}
        {box && (
          <rect
            {...box}
            fill={theme.palette.primary.main}
            fillOpacity={0.08}
            stroke={theme.palette.primary.main}
            strokeDasharray="4 3"
          />
        )}
        {lasso?.length > 1 && (
          <path
            d={`M${lasso.map(position).join("L")}Z`}
            fill={theme.palette.primary.main}
            fillOpacity={0.08}
            stroke={theme.palette.primary.main}
            strokeDasharray="4 3"
          />
        )}
        {marked && (
          // The dot itself once more on top, larger, in a tight outline: a ring
          // round it held its neighbours too.
          <g data-testid="marked-dot">
            <circle
              cx={marked.point.x}
              cy={marked.point.y}
              r={7}
              fill={theme.palette.text.primary}
            />
            <circle
              cx={marked.point.x}
              cy={marked.point.y}
              r={6}
              fill={theme.palette.background.paper}
            />
            <circle
              cx={marked.point.x}
              cy={marked.point.y}
              r={4.5}
              fill={markedColor}
            />
          </g>
        )}
      </Box>
      {spatial && !compact ? (
        labels.map((label) => (
          <MapLabel
            key={label.key}
            label={label}
            unit={unitMany}
            unitOne={meta.unit_label?.one}
            dim={dimmed(label)}
            selecting={selecting}
            onHover={hoverLabel}
            onClick={(event) => pickLabel(label, event)}
            pointer={{
              // Held, so that a release outside of the map is heard as well.
              onPointerDown: (event) => {
                if (!press(event, true)) return;
                event.currentTarget.setPointerCapture?.(event.pointerId);
              },
              onPointerMove: (event) => overLabel(label, event),
              // Not dragged, it is a click of the label's.
              onPointerUp: () => {
                gesture.current = null;
              },
              onPointerCancel: () => {
                gesture.current = null;
              },
              onContextMenu: (event) => event.preventDefault(),
            }}
          />
        ))
      ) : (
        <Box
          sx={
            compact
              ? {
                  position: "absolute",
                  inset: "auto 0 0",
                  display: "grid",
                  gridTemplateColumns: "repeat(2,minmax(0,1fr))",
                  height: 108,
                  overflowY: "auto",
                  p: 1,
                  gap: 0.5,
                  alignContent: "start",
                  borderTop: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.paper",
                }
              : { display: "contents" }
          }
        >
          {labels.map(({ group, w, left, top }) => {
            const count = spatial
              ? groupCount(group, exact)
              : group.points.length;
            let unit = count === 1 ? "session" : "sessions";
            if (spatial) unit = unitMany;
            else if (group.topic.sampled) unit = "examples";
            return (
              <Tooltip
                arrow
                key={group.topic.id}
                title={groupName(group.topic)}
                describeChild
              >
                <ButtonBase
                  aria-pressed={selected === group.topic.id}
                  aria-label={`${groupName(group.topic)}, ${formatCount(count)} ${unit}`}
                  onClick={() => onPick(group.topic.id)}
                  sx={{
                    pointerEvents: selecting ? "none" : undefined,
                    position: compact ? "relative" : "absolute",
                    minWidth: 0,
                    width: w,
                    left,
                    top,
                    gap: 0.75,
                    py: 0.25,
                    px: 0.5,
                    borderRadius: 0.5,
                    bgcolor: "background.paper",
                    typography: "s1",
                    fontFamily: "inherit",
                    opacity: selected && selected !== group.topic.id ? 0.8 : 1,
                    "&:hover, &:focus-visible": {
                      opacity: 1,
                      bgcolor: "action.hover",
                    },
                    "&:focus-visible": {
                      outline: (t) => `2px solid ${t.palette.border.focus}`,
                    },
                  }}
                >
                  <Box
                    component="span"
                    sx={{
                      width: 6,
                      height: 6,
                      borderRadius: "50%",
                      flexShrink: 0,
                      bgcolor: groupColor(group),
                    }}
                  />
                  <Typography variant="s1" noWrap sx={{ fontWeight: 500 }}>
                    {groupName(group.topic)}
                  </Typography>
                  <Typography variant="s1" color="text.secondary">
                    {formatCount(count)}
                  </Typography>
                </ButtonBase>
              </Tooltip>
            );
          })}
        </Box>
      )}
      {hover && hover.visible === visible && spatial && hover.point && (
        <PointCard
          hover={hover}
          frame={{ width, height }}
          avoid={hoverAvoid}
          describe={(p) => pointValue(p, scale, storyKeys(meta)[0])}
          meta={meta}
          color={pointColor ?? hoverColor}
        />
      )}
      {hover && hover.visible === visible && spatial && !hover.point && (
        <GroupCard
          hover={hover}
          frame={{ width, height }}
          avoid={hoverAvoid}
          meta={meta}
          color={hoverColor}
          colors={palette.outcome}
        />
      )}
      {hover && hover.visible === visible && !spatial && (
        <Box
          sx={{
            position: "absolute",
            pointerEvents: "none",
            width: 210,
            maxWidth: "95%",
            p: 1,
            left: Math.max(0, Math.min(width - 216, hover.at.x + 12)),
            top: Math.max(0, Math.min(height - 128, hover.at.y + 12)),
            bgcolor: "background.paper",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          <Typography
            variant="s1"
            display="block"
            noWrap
            sx={{ fontWeight: 600 }}
          >
            {hover.group.topic.name}
          </Typography>
          <Typography
            variant="s1"
            color="text.secondary"
            sx={{
              display: "-webkit-box",
              WebkitLineClamp: 3,
              WebkitBoxOrient: "vertical",
              overflow: "hidden",
            }}
          >
            {hover.point?.label ||
              `${formatCount(hover.group.points.length)} ${hover.group.topic.sampled ? "examples" : "sessions"}`}
          </Typography>
          {hover.point && (
            <Typography
              component="div"
              variant="s1"
              sx={{ mt: 0.5, overflowWrap: "anywhere" }}
            >
              {[
                hover.point.outcome !== "unclear" &&
                  OUTCOMES[hover.point.outcome],
                hover.point.day,
                hover.point.behaviour || hover.point.attrs?.tool_name,
              ]
                .filter((value) => typeof value === "string")
                .join(" · ")}
            </Typography>
          )}
        </Box>
      )}
      {children}
    </Box>
  );
}

ConversationPlot.propTypes = {
  grouping: PropTypes.string.isRequired,
  spread: PropTypes.bool,
  groups: PropTypes.array.isRequired,
  visible: PropTypes.instanceOf(Map).isRequired,
  mode: PropTypes.string.isRequired,
  colors: PropTypes.object.isRequired,
  pointColors: PropTypes.instanceOf(Map),
  is3d: PropTypes.bool.isRequired,
  selected: PropTypes.string,
  // The dot that is marked, and the one whose session is open.
  pinned: PropTypes.string,
  read: PropTypes.string,
  onPick: PropTypes.func.isRequired,
  selecting: PropTypes.bool.isRequired,
  onSelect: PropTypes.func.isRequired,
  camera: PropTypes.object.isRequired,
  setCamera: PropTypes.func.isRequired,
  // The live map's colouring (live/mapScale), legend isolation and facts.
  scale: PropTypes.object,
  isolated: PropTypes.instanceOf(Set),
  exact: PropTypes.bool,
  meta: PropTypes.object,
  highlights: PropTypes.instanceOf(Set),
  focus: PropTypes.object,
  focusLobe: PropTypes.string,
  onFly: PropTypes.func,
  onFit: PropTypes.func,
  // Opens a group (or its failing part, by id) and flies there.
  onOpenGroup: PropTypes.func,
  onOpenPoint: PropTypes.func,
  // The sides labels took, kept across remounts, and the map's name.
  labelMemo: PropTypes.instanceOf(Map),
  mapName: PropTypes.string,
  // The map's size ("full", "card", "topic") and a topic page's topic.
  size: PropTypes.string,
  focusTopic: PropTypes.string,
  // Suggestions merged here: {ids, into: {id, name}}.
  moves: PropTypes.array,
  // The dots that stay bright (a selection, a failing part); the rest fade.
  bright: PropTypes.instanceOf(Set),
  // group id → dots drawn besides: {look: "faded"} (left out by a filter)
  // or {look: "ghost"} (last week, with Compare on).
  extras: PropTypes.instanceOf(Map),
  // A day the window moved onto, fading in: {day, progress}.
  fade: PropTypes.object,
  // Compare with last week: labels say which groups grew.
  compare: PropTypes.bool,
  // The map itself, for whoever gives it the focus.
  surfaceRef: PropTypes.object,
  // Enter on a group (its id): into its panel.
  onEnterGroup: PropTypes.func,
  // Drawn over the map: the selection bar.
  children: PropTypes.node,
};
