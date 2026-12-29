import React, { Suspense, lazy, useState } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import Iconify from "src/components/iconify";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { topicRetry } from "../api/topicApi";
import { topicsKeys } from "../api/topicsKeys";
import { metric } from "../exploreModel";
import { cohortCacheParams } from "../live/liveCohort";
import { panel, titleStyle } from "../TopicAttention";

// "One group, or two together?" (E20): the topic's sessions crossed by two
// attributes, each cell its value and count, red when clearly worse,
// hatched under 50 sessions, with an All row and column. Both axes are
// pickers (the Split by picker) and swap; the answer reads "Worst: Go × 1.9
// · two causes together".

const LiveSplit = lazy(() => import("../live/LiveSplit"));

const axisOf = (property) =>
  property && {
    key: property.key,
    type: property.type || "attribute",
    value_type: property.value_type || "string",
    label: property.label || property.key,
  };

async function readGrid(body, signal) {
  const response = await axios.post(apiPath("/tracer/topics/grid/"), body, {
    signal,
  });
  return response?.data?.result ?? null;
}

const stripes = (theme) =>
  `repeating-linear-gradient(135deg, ${theme.palette.action.selected} 0 4px, ${theme.palette.action.hover} 4px 8px)`;

function Cell({ cell, unit, frequency, units, label }) {
  const few = cell?.too_few || !Number.isFinite(cell?.value);
  const text = few ? "–" : metric(cell.value, frequency ? "pct" : unit);
  // Where only some of them have a value of the measure, those are counted.
  const counted = !cell
    ? ""
    : `${formatCount(cell.sessions)} ${units}${
        cell.measured < cell.sessions
          ? `, ${formatCount(cell.measured)} with a value`
          : ""
      }`;
  const tip = !cell
    ? `${label} · no ${units}`
    : few
      ? `${label} · ${counted}: too few to compare`
      : `${label} · ${text} · ${counted}`;
  return (
    <Tooltip title={tip} arrow describeChild>
      <Box
        component="td"
        data-worse={cell?.worse ? "true" : undefined}
        sx={{
          p: 0.75,
          textAlign: "center",
          typography: "s1",
          borderRadius: "4px",
          color: cell?.worse ? "error.main" : "text.primary",
          fontWeight: cell?.worse ? 600 : 400,
          bgcolor: (theme) =>
            cell?.worse ? alpha(theme.palette.error.main, 0.12) : "transparent",
          ...(few && { backgroundImage: stripes, color: "text.disabled" }),
        }}
      >
        {text}
        {cell && (
          <Box component="span" sx={{ display: "block", typography: "s3" }}>
            {formatCount(cell.sessions)}
          </Box>
        )}
      </Box>
    </Tooltip>
  );
}
Cell.propTypes = {
  cell: PropTypes.object,
  unit: PropTypes.string,
  frequency: PropTypes.bool,
  units: PropTypes.string,
  label: PropTypes.string.isRequired,
};

export default function TopicPairGrid({ scope, topicId, axes, units }) {
  const [picked, setPicked] = useState(axes);
  const [x, y] = picked;
  const body = {
    project_id: scope.project_id,
    topic_id: topicId,
    measure: scope.measure,
    start: scope.start,
    end: scope.end,
    filters: scope.filters ?? [],
    x: axisOf(x),
    y: axisOf(y),
  };
  const ready = Boolean(x?.key && y?.key && x.key !== y.key);
  const query = useQuery({
    queryKey: [
      ...topicsKeys.topic(scope.project_id, topicId, "grid"),
      body.measure,
      body.start,
      body.end,
      x?.key ?? null,
      y?.key ?? null,
      cohortCacheParams({ filters: body.filters }),
    ],
    queryFn: ({ signal }) => readGrid(body, signal),
    enabled: Boolean(scope.project_id && topicId) && ready,
    retry: topicRetry,
    staleTime: 60 * 1000,
    meta: { errorHandled: true },
  });
  const data = query.data;
  const frequency = data?.mode === "frequency";
  const unit = data?.measure?.unit ?? "pct";
  const cells = new Map(
    (data?.cells ?? []).map((cell) => [`${cell.x}\u0000${cell.y}`, cell]),
  );
  const rows = data?.x?.buckets?.map((b) => b.label) ?? [];
  const cols = data?.y?.buckets?.map((b) => b.label) ?? [];
  const marginX = new Map((data?.margins?.x ?? []).map((m) => [m.v, m]));
  const marginY = new Map((data?.margins?.y ?? []).map((m) => [m.v, m]));
  const all = data?.margins?.all;
  const pick = (index) => (next) => {
    if (!next) return;
    const both = [...picked];
    both[index] = next;
    setPicked(both);
  };
  const picker = (value, index, word) => (
    <Suspense
      fallback={<Typography variant="s1">{value?.label || word}</Typography>}
    >
      <LiveSplit
        scope={scope}
        value={value}
        prefix={word}
        clearable={false}
        allowNone={false}
        onSelect={pick(index)}
      />
    </Suspense>
  );
  const answer = data?.answer?.text;
  return (
    <Stack
      gap={1.25}
      sx={{ ...panel, p: 2 }}
      component="section"
      aria-label="One group, or two together?"
    >
      <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
        <Tooltip
          arrow
          describeChild
          title={`Crosses two attributes. Red = clearly worse than the topic; hatched = fewer than 50 ${units}, too few to compare.`}
        >
          <Typography component="h3" sx={titleStyle}>
            One group, or two together?
          </Typography>
        </Tooltip>
        {answer && (
          <Typography
            variant="s1"
            color={
              data.answer.kind === "no_gap" ? "text.secondary" : "error.main"
            }
            sx={{ fontWeight: 600 }}
            data-testid="pair-grid-answer"
          >
            {answer}
          </Typography>
        )}
      </Stack>
      <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
        {picker(x, 0, "Rows")}
        <IconButton
          size="small"
          aria-label="Swap rows and columns"
          onClick={() => setPicked([y, x])}
        >
          <Iconify icon="solar:transfer-horizontal-linear" width={14} />
        </IconButton>
        {picker(y, 1, "Columns")}
      </Stack>
      {!ready ? (
        <Typography variant="s1" color="text.secondary">
          Pick two different attributes.
        </Typography>
      ) : query.isError ? (
        <Alert
          severity="warning"
          action={<Button onClick={() => query.refetch()}>Retry</Button>}
        >
          This view is not available for this topic.
        </Alert>
      ) : query.isLoading || !data ? (
        <Skeleton variant="rounded" height={160} />
      ) : !rows.length || !cols.length ? (
        <Typography variant="s1" color="text.secondary">
          This view is not available for this topic.
        </Typography>
      ) : (
        <Box sx={{ overflowX: "auto" }}>
          <Box
            component="table"
            sx={{
              borderCollapse: "separate",
              borderSpacing: 4,
              minWidth: 360,
            }}
          >
            <thead>
              <tr>
                <Box component="th" />
                {cols.map((col) => (
                  <Box
                    component="th"
                    key={col}
                    sx={{ typography: "s1", color: "text.secondary", px: 1 }}
                  >
                    {col}
                  </Box>
                ))}
                <Box
                  component="th"
                  sx={{ typography: "s1", color: "text.secondary", px: 1 }}
                >
                  All
                </Box>
              </tr>
            </thead>
            <tbody>
              {rows.map((rowLabel) => (
                <tr key={rowLabel}>
                  <Box
                    component="th"
                    scope="row"
                    sx={{ typography: "s1", textAlign: "left", pr: 1 }}
                  >
                    {rowLabel}
                  </Box>
                  {cols.map((col) => (
                    <Cell
                      key={col}
                      cell={cells.get(`${rowLabel}\u0000${col}`)}
                      unit={unit}
                      frequency={frequency}
                      units={units}
                      label={`${rowLabel} × ${col}`}
                    />
                  ))}
                  <Cell
                    cell={marginX.get(rowLabel)}
                    unit={unit}
                    frequency={frequency}
                    units={units}
                    label={`${rowLabel} · all`}
                  />
                </tr>
              ))}
              <tr>
                <Box
                  component="th"
                  scope="row"
                  sx={{ typography: "s1", textAlign: "left", pr: 1 }}
                >
                  All
                </Box>
                {cols.map((col) => (
                  <Cell
                    key={col}
                    cell={marginY.get(col)}
                    unit={unit}
                    frequency={frequency}
                    units={units}
                    label={`All · ${col}`}
                  />
                ))}
                <Cell
                  cell={all}
                  unit={unit}
                  frequency={frequency}
                  units={units}
                  label="All"
                />
              </tr>
            </tbody>
          </Box>
        </Box>
      )}
    </Stack>
  );
}
TopicPairGrid.propTypes = {
  // {project_id, lens, measure, start, end, filters}
  scope: PropTypes.object.isRequired,
  topicId: PropTypes.string.isRequired,
  // The two attributes it opens on: [{key, type, value_type, label}, …].
  axes: PropTypes.array.isRequired,
  units: PropTypes.string,
};
