// Embedding projector: each dot is a sampled trace placed by a 2-D PCA
// projection of its input embedding (computed on the server from the
// embeddings the clustering pipeline stores). Drag a box to select traces
// and open them in the Traces list.
import React, { memo, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import {
  Box,
  Button,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { useChartTheme } from "src/sections/common/Analysis/workbench/charts/chartKit";
import { palette as buildPalette } from "src/theme/palette";
import { GRID_LINK_MAX } from "src/sections/projects/LLMTracing/InstantEval/page/askLinks";
import { fetchProjection } from "./projectorApi";
import {
  CLUSTER_PALETTE,
  COLOR_MODES,
  ISSUE_COLOR,
  colorKeyOf,
  pointsInBox,
  pollsExhausted,
  projectionPollInterval,
  selectionLink,
} from "./projectorModel";

const W = 640;
const H = 400;
const PAD = 16;
const MAX_LEGEND = 7;
const LIGHT_PALETTE = buildPalette("light");
const BAND_COLORS = {
  "Score ≥ 0.7": LIGHT_PALETTE.success.main,
  "Score 0.4–0.7": LIGHT_PALETTE.warning.main,
  "Score < 0.4": LIGHT_PALETTE.error.main,
};
const OTHER = "Other clusters";

const sx = (v) => PAD + ((v + 1) / 2) * (W - 2 * PAD);
const sy = (v) => H - PAD - ((v + 1) / 2) * (H - 2 * PAD);
const ix = (px) => ((px - PAD) / (W - 2 * PAD)) * 2 - 1;
const iy = (py) => ((H - PAD - py) / (H - 2 * PAD)) * 2 - 1;

function useLegend(points, mode, muted) {
  return useMemo(() => {
    const counts = new Map();
    points.forEach((p) => {
      const key = colorKeyOf(p, mode);
      counts.set(key, (counts.get(key) || 0) + 1);
    });
    const colors = new Map();
    if (mode === "eval") {
      Object.entries(BAND_COLORS).forEach(([k, c]) => colors.set(k, c));
    } else {
      [...counts.entries()]
        .filter(([k]) => !k.startsWith("Unclustered"))
        .sort((a, b) => b[1] - a[1])
        .slice(0, MAX_LEGEND)
        .forEach(([k], i) => colors.set(k, CLUSTER_PALETTE[i]));
      colors.set("Unclustered, has issues", ISSUE_COLOR);
    }
    const colorOf = (key) => colors.get(key) ?? muted;
    const labelOf = (key) =>
      colors.has(key) || key === "Unclustered" || key === "No eval score"
        ? key
        : OTHER;
    const legend = [];
    const seen = new Set();
    [...counts.entries()]
      .sort((a, b) => b[1] - a[1])
      .forEach(([key]) => {
        const label = labelOf(key);
        if (seen.has(label)) return;
        seen.add(label);
        legend.push({ label, color: colorOf(key) });
      });
    return { colorOf, legend };
  }, [points, mode, muted]);
}

// Memoised so a drag (which re-renders the parent on every mouse move) does
// not re-render thousands of circles.
const PointsLayer = memo(function PointsLayer({
  points,
  mode,
  colorOf,
  chosen,
  hasSelection,
  ink,
}) {
  return points.map((p) => (
    <circle
      key={p.trace_id}
      data-testid="projector-point"
      cx={sx(p.x)}
      cy={sy(p.y)}
      r={chosen.has(p.trace_id) ? 4 : 3}
      fill={colorOf(colorKeyOf(p, mode))}
      fillOpacity={hasSelection && !chosen.has(p.trace_id) ? 0.25 : 0.8}
      stroke={chosen.has(p.trace_id) ? ink : "none"}
    >
      <title>{p.trace_id}</title>
    </circle>
  ));
});

PointsLayer.propTypes = {
  points: PropTypes.array.isRequired,
  mode: PropTypes.string.isRequired,
  colorOf: PropTypes.func.isRequired,
  chosen: PropTypes.instanceOf(Set).isRequired,
  hasSelection: PropTypes.bool.isRequired,
  ink: PropTypes.string,
};

const EmbeddingProjector = ({ projectId, startDate, endDate }) => {
  const t = useChartTheme();
  const svgRef = useRef(null);
  const [mode, setMode] = useState("cluster");
  const [drag, setDrag] = useState(null);
  const [selected, setSelected] = useState([]);

  const { data, isLoading, isError, dataUpdateCount } = useQuery({
    queryKey: ["embedding-projection", projectId, startDate, endDate],
    queryFn: ({ signal }) =>
      fetchProjection(projectId, startDate, endDate, signal),
    enabled: Boolean(projectId && startDate && endDate),
    refetchInterval: projectionPollInterval,
  });
  const points = useMemo(() => data?.points ?? [], [data]);
  const { colorOf, legend } = useLegend(points, mode, t.muted);
  const chosen = useMemo(() => new Set(selected), [selected]);

  const local = (e) => {
    const r = svgRef.current.getBoundingClientRect();
    return {
      x: ((e.clientX - r.left) / (r.width || W)) * W,
      y: ((e.clientY - r.top) / (r.height || H)) * H,
    };
  };
  const onDown = (e) => {
    const p = local(e);
    setDrag({ a: p, b: p });
  };
  const onMove = (e) => drag && setDrag({ ...drag, b: local(e) });
  const onUp = (e) => {
    if (!drag) return;
    const a = drag.a;
    const b = local(e);
    setDrag(null);
    if (Math.abs(a.x - b.x) < 3 && Math.abs(a.y - b.y) < 3) {
      setSelected([]);
      return;
    }
    setSelected(
      pointsInBox(points, {
        x0: ix(a.x),
        x1: ix(b.x),
        y0: iy(a.y),
        y1: iy(b.y),
      }),
    );
  };

  const link = selectionLink(projectId, selected, {
    start: startDate,
    end: endDate,
  });
  const pending = data?.status === "pending";
  const failed = data?.status === "failed";
  const busy = data?.status === "busy";
  const timedOut = pollsExhausted(data, dataUpdateCount);
  const stale = data?.status === "ready" && data?.stale === true && !timedOut;
  let empty = null;
  if (isLoading) empty = "Loading the projection…";
  else if (isError)
    empty = "The projection could not be loaded. Try again later.";
  else if (failed)
    empty =
      "The projection could not be built. It will be tried again in a few minutes.";
  else if (busy)
    empty =
      "Other projections are still being computed for this project. Try again in a few minutes.";
  else if (pending && timedOut)
    empty =
      "The projection is taking longer than expected. Reload to check again.";
  else if (pending) empty = "Computing the projection. This can take a minute.";
  else if (!points.length)
    empty =
      "No embedded traces in this window yet. Traces are embedded when they are scanned for issues.";

  const footer = (
    <Stack direction="row" alignItems="center" gap={1.5} sx={{ minHeight: 32 }}>
      <Typography typography="s2" color="text.secondary">
        {selected.length
          ? `${selected.length} ${selected.length === 1 ? "trace" : "traces"} selected`
          : `${data?.sample_size ?? 0} traces sampled (up to ${data?.sample_limit ?? 5000}). Drag a box to select.`}
      </Typography>
      {stale ? (
        <Typography typography="s2" color="text.secondary">
          Updating with new traces…
        </Typography>
      ) : null}
      {link ? (
        <Button size="small" variant="outlined" href={link}>
          Show in traces
        </Button>
      ) : null}
      {selected.length > GRID_LINK_MAX ? (
        <Typography typography="s2" color="text.secondary">
          Select at most {GRID_LINK_MAX} traces to open them.
        </Typography>
      ) : null}
    </Stack>
  );

  const box = drag && {
    x: Math.min(drag.a.x, drag.b.x),
    y: Math.min(drag.a.y, drag.b.y),
    w: Math.abs(drag.a.x - drag.b.x),
    h: Math.abs(drag.a.y - drag.b.y),
  };

  return (
    <Box
      sx={{
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        px: 1.5,
        py: 1,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        gap={1}
        sx={{ mb: 1 }}
      >
        <Typography typography="s1" fontWeight="fontWeightSemiBold">
          Embedding projection
        </Typography>
        <ToggleButtonGroup
          size="small"
          exclusive
          value={mode}
          onChange={(_, v) => v && setMode(v)}
        >
          {COLOR_MODES.map((m) => (
            <ToggleButton key={m.value} value={m.value}>
              {m.label}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>
      </Stack>
      <Typography typography="s2" color="text.secondary" sx={{ mb: 1 }}>
        Projects the root input embeddings of sampled traces to two dimensions
        (PCA). Span inputs and outputs are not included.
      </Typography>
      {empty ? (
        <Stack alignItems="center" justifyContent="center" sx={{ height: 240 }}>
          <Typography typography="s1" color="text.secondary">
            {empty}
          </Typography>
        </Stack>
      ) : (
        <>
          <Stack gap={1}>
            <Stack direction="row" gap={1.5} flexWrap="wrap">
              {legend.map((e) => (
                <Stack
                  key={e.label}
                  direction="row"
                  alignItems="center"
                  gap={0.5}
                >
                  <Box
                    sx={{
                      width: 8,
                      height: 8,
                      borderRadius: "50%",
                      bgcolor: e.color,
                    }}
                  />
                  <Typography typography="s2" color="text.secondary">
                    {e.label}
                  </Typography>
                </Stack>
              ))}
            </Stack>
            <svg
              ref={svgRef}
              role="img"
              aria-label="Embedding projection of sampled traces"
              viewBox={`0 0 ${W} ${H}`}
              width="100%"
              style={{
                cursor: "crosshair",
                touchAction: "none",
                userSelect: "none",
              }}
              onMouseDown={onDown}
              onMouseMove={onMove}
              onMouseUp={onUp}
              onMouseLeave={() => setDrag(null)}
            >
              <PointsLayer
                points={points}
                mode={mode}
                colorOf={colorOf}
                chosen={chosen}
                hasSelection={selected.length > 0}
                ink={t.ink}
              />
              {box ? (
                <rect
                  x={box.x}
                  y={box.y}
                  width={box.w}
                  height={box.h}
                  fill={t.primary}
                  fillOpacity={0.08}
                  stroke={t.primary}
                  strokeDasharray="4 3"
                />
              ) : null}
            </svg>
          </Stack>
          {footer}
        </>
      )}
    </Box>
  );
};

EmbeddingProjector.propTypes = {
  projectId: PropTypes.string.isRequired,
  startDate: PropTypes.string,
  endDate: PropTypes.string,
};

export default EmbeddingProjector;
