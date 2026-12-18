import React, {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Tooltip, Typography, useTheme } from "@mui/material";
import { displayGroup, spatialLabels } from "./live/mapDisplay";
import { seriesColor } from "src/theme/data-colors";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { OUTCOMES } from "./mapEvidence";
import {
  HOME,
  cameraMove,
  layoutClusters,
  makeProjection,
  pointsInBox,
  projectGroup,
  zoomCamera,
} from "./conversationLayout";

const position = (p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`;

// Keep animation local to the plot, with one clock for the entire sample.
// Only IDs present before and after regrouping get a trajectory.
function useRegrouping(projected, grouping) {
  const previous = useRef({ grouping, projected });
  const [motion, setMotion] = useState(null);
  useLayoutEffect(() => {
    const before = previous.current;
    if (before.grouping === grouping) return undefined;
    if (
      !window.requestAnimationFrame ||
      window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches
    ) {
      setMotion(null);
      return undefined;
    }
    const origins = new Map();
    for (const group of before.projected) {
      for (const p of group.points) origins.set(p.id, p);
    }
    const start = performance.now();
    let frame;
    const step = (now) => {
      const t = Math.min(1, Math.max(0, (now - start) / 600));
      if (t === 1) {
        setMotion(null);
        return;
      }
      setMotion({ origins, progress: t * t * (3 - 2 * t) });
      frame = requestAnimationFrame(step);
    };
    step(start);
    return () => cancelAnimationFrame(frame);
  }, [grouping]);
  const drawn = useMemo(() => {
    if (!motion) return projected;
    return projected.map((g) => ({
      ...g,
      points: g.points.map((p) => {
        const from = motion.origins.get(p.id);
        if (!from) return p;
        return {
          ...p,
          x: from.x + motion.progress * (p.x - from.x),
          y: from.y + motion.progress * (p.y - from.y),
        };
      }),
    }));
  }, [motion, projected]);
  useLayoutEffect(() => {
    previous.current = { grouping, projected: drawn };
  }, [grouping, drawn]);
  return drawn;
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

const localPoint = (event) => {
  const box = event.currentTarget.getBoundingClientRect();
  return { x: event.clientX - box.left, y: event.clientY - box.top };
};

function pick(groups, pointer) {
  let best = null;
  let nearest = 8;
  let halo = null;
  groups.forEach((group) => {
    if (
      Math.hypot(group.x - pointer.x, group.y - pointer.y) <=
      group.radius + 5
    ) {
      halo = { group };
    }
    group.points.forEach((point) => {
      const d = Math.hypot(point.x - pointer.x, point.y - pointer.y);
      if (d < nearest) {
        best = { group, point };
        nearest = d;
      }
    });
  });
  return best ?? halo;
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
  onPick,
  camera,
  setCamera,
  selecting,
  onSelect,
  spread = true,
}) {
  const theme = useTheme();
  const surface = useRef(null);
  const gesture = useRef(null);
  const frame = useRef(null);
  const [hover, setHover] = useState(null);
  const [box, setBox] = useState(null);
  const { width, height: availableHeight } = useViewport(surface);
  const spatial = Boolean(groups[0]?.spatial);
  const compact = spatial && width < 700;
  const height = compact
    ? Math.max(140, availableHeight - 108)
    : availableHeight;
  const world = useMemo(
    () => layoutClusters(groups, width, height),
    [groups, width, height],
  );
  const project = useMemo(
    () => makeProjection(camera, width, height, is3d),
    [camera, width, height, is3d],
  );
  const target = useMemo(
    () =>
      world.flatMap((group) => {
        const points = visible.get(group.topic.id);
        return points?.length
          ? [displayGroup(projectGroup({ ...group, points }, project), spread)]
          : [];
      }),
    [world, visible, project, spread],
  );
  const projected = useRegrouping(target, grouping);
  const labels = useMemo(
    () =>
      compact
        ? projected.slice(0, 24).map((group) => ({ group }))
        : spatial
          ? spatialLabels(projected, width, height, selected)
          : labelLocations(projected, width, height, selected),
    [compact, spatial, projected, width, height, selected],
  );
  const crosshair = projected
    .find((g) => g.topic.id === selected)
    ?.points.find((p) => p.id === pinned);
  useEffect(() => () => cancelAnimationFrame(frame.current), []);
  const move = (event) => {
    const start = gesture.current;
    const at = localPoint(event);
    if (!start) {
      if (selecting) return;
      cancelAnimationFrame(frame.current);
      frame.current = requestAnimationFrame(() => {
        const hit = pick(projected, at);
        setHover(hit ? { ...hit, at, visible } : null);
      });
      return;
    }
    const dx = at.x - start.x;
    const dy = at.y - start.y;
    if (!start.dragging && Math.hypot(dx, dy) < 4) return;
    start.dragging = true;
    cancelAnimationFrame(frame.current);
    if (selecting) {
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

  const handleKey = (event) => {
    if (event.key === "Escape") {
      cancelAnimationFrame(frame.current);
      setBox(null);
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
    if (offset)
      setCamera(cameraMove(camera, ...offset, is3d && !event.shiftKey));
    else if (event.key === "+" || event.key === "=")
      setCamera(zoomCamera(camera, 1.25));
    else if (event.key === "-") setCamera(zoomCamera(camera, 0.8));
    else if (event.key.toLowerCase() === "f") setCamera(HOME);
    else return;
    event.preventDefault();
  };

  return (
    <Box
      ref={surface}
      role="group"
      aria-label="Session clusters"
      tabIndex={0}
      onKeyDown={handleKey}
      sx={{
        flex: 1,
        minWidth: 0,
        position: "relative",
        overflow: "hidden",
        minHeight: { xs: 340, md: spatial ? 450 : 410 },
        height: spatial
          ? "clamp(370px, 51vh, 610px)"
          : "clamp(340px, 48vh, 540px)",
        "&:focus-visible": {
          outline: (t) => `2px solid ${t.palette.border.focus}`,
          outlineOffset: -2,
        },
      }}
    >
      <Box
        component="svg"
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
        onPointerDown={(event) => {
          if (event.button !== 0 || !event.isPrimary) return;
          cancelAnimationFrame(frame.current);
          event.currentTarget.setPointerCapture(event.pointerId);
          setHover(null);
          gesture.current = {
            ...localPoint(event),
            camera,
            orbit: is3d && !event.shiftKey,
          };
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
        }}
        onPointerUp={(event) => {
          const start = gesture.current;
          gesture.current = null;
          if (!start) return;
          if (selecting && start.dragging) {
            cancelAnimationFrame(frame.current);
            setBox(null);
            onSelect(pointsInBox(projected, start, localPoint(event)));
            return;
          }
          if (start.dragging) return;
          const hit = pick(projected, localPoint(event));
          onPick(hit?.group.topic.id ?? null, hit?.point?.id);
        }}
      >
        <path
          d={floorGrid(project, width, height)}
          stroke={theme.palette.divider}
          opacity={0.5}
        />
        {spatial &&
          !compact &&
          labels.map(({ group, edge, top, side }) => {
            const sign = side ? 1 : -1;
            const finish = top + 14;
            return (
              <path
                key={group.topic.id}
                d={`M${group.x + sign * group.radius},${group.y} L${edge - sign * 24},${finish} H${edge}`}
                fill="none"
                stroke={seriesColor(theme, group.index)}
                strokeWidth={selected === group.topic.id ? 1.75 : 1}
                opacity={selected && selected !== group.topic.id ? 0.18 : 0.48}
              />
            );
          })}
        {projected.map((group) => {
          const color = seriesColor(theme, group.index);
          const active = selected === group.topic.id;
          const focus = hover?.group.topic.id === group.topic.id;
          return (
            <g
              key={group.topic.id}
              opacity={selected && !active && !focus ? 0.21 : 1}
            >
              <circle
                cx={group.x}
                cy={group.y}
                r={group.radius}
                fill={color}
                fillOpacity={
                  group.spatial && !active && !focus
                    ? 0.055
                    : focus
                      ? 0.13
                      : 0.065
                }
                stroke={active || focus || group.spatial ? color : "none"}
                strokeOpacity={active || focus ? 1 : 0.52}
                strokeDasharray={group.topic.emerging ? "4 3" : undefined}
                strokeWidth={active || focus ? 1.75 : 1}
              />
              {pointPaths(group, color, colors, mode, pointColors)}
            </g>
          );
        })}
        {box && selecting && (
          <rect
            {...box}
            fill={theme.palette.primary.main}
            fillOpacity={0.08}
            stroke={theme.palette.primary.main}
            strokeDasharray="4 3"
          />
        )}
        {crosshair && (
          <circle
            cx={crosshair.x}
            cy={crosshair.y}
            r={7}
            fill="none"
            stroke={theme.palette.text.primary}
          />
        )}
      </Box>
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
        {labels.map(({ group, w, left, top }) => (
          <Tooltip
            arrow
            key={group.topic.id}
            title={group.topic.name}
            describeChild
          >
            <ButtonBase
              aria-pressed={selected === group.topic.id}
              aria-label={`${group.topic.name}, ${formatCount(group.points.length)} ${group.topic.sampled ? "examples" : group.points.length === 1 ? "session" : "sessions"}`}
              onClick={() => onPick(group.topic.id)}
              sx={{
                pointerEvents: selecting ? "none" : undefined,
                position: compact ? "relative" : "absolute",
                minWidth: 0,
                width: w,
                left,
                top,
                ...(spatial && {
                  minHeight: 28,
                  border: "1px solid",
                  borderColor:
                    selected === group.topic.id ? "border.focus" : "divider",
                }),
                gap: 0.75,
                py: 0.25,
                px: spatial ? 1 : 0.5,
                borderRadius: 0.5,
                bgcolor: "background.paper",
                typography: "s1",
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
                  bgcolor: seriesColor(theme, group.index),
                }}
              />
              <Typography variant="s1" noWrap sx={{ fontWeight: 500 }}>
                {group.topic.name}
              </Typography>
              <Typography variant="s1" color="text.secondary">
                {formatCount(group.points.length)}
              </Typography>
            </ButtonBase>
          </Tooltip>
        ))}
      </Box>
      {hover && hover.visible === visible && (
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
  pinned: PropTypes.string,
  onPick: PropTypes.func.isRequired,
  selecting: PropTypes.bool.isRequired,
  onSelect: PropTypes.func.isRequired,
  camera: PropTypes.object.isRequired,
  setCamera: PropTypes.func.isRequired,
};
