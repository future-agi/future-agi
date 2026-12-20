import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  MenuItem,
  Select,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import {
  formatCount,
  formatWhen,
  humanizeValue,
} from "src/sections/projects/Insights/insightsFormat";
import { panel, titleStyle } from "./TopicAttention";
import { useRunUnits } from "./useRunUnits";
import { topicRows } from "./topicDetailData";
import { dimensions, splitGroups } from "./exploreModel";

const row = {
  direction: "row",
  gap: 1,
  alignItems: "center",
  flexWrap: "wrap",
};
const pageSize = 10;
const tones = {
  resolved: "status.success.solid",
  unresolved: "status.danger.solid",
  escalated: "status.warning.solid",
};

// Reuse the retained rows behind the daily chart. Evidence, the dimensions
// picker and the breakdown all describe the same report and topic.
export default function TopicBreakdown({
  run,
  topic,
  openCategory,
  openExample,
}) {
  const units = useRunUnits(run.id);
  const [dimension, setDimension] = useState("");
  const [selected, setSelected] = useState(null);
  const [page, setPage] = useState(0);
  const rows = useMemo(
    () => topicRows(topic, run, units.data),
    [run, topic, units.data],
  );
  const fields = useMemo(() => dimensions(run, rows), [run, rows]);
  const active = fields.find((field) => field.id === dimension) ?? fields[0];
  const groups = useMemo(() => splitGroups(rows, active), [rows, active]);
  const shown = groups.find((group) => group.name === selected)?.rows ?? rows;
  const start =
    Math.min(page, Math.max(0, Math.ceil(shown.length / pageSize) - 1)) *
    pageSize;
  const categories = run.result?.categories ?? [];
  const pick = (value) => {
    setSelected(value);
    setPage(0);
  };
  if (units.isError)
    return (
      <Button onClick={() => units.refetch()}>
        Retry loading conversations
      </Button>
    );
  if (units.isLoading)
    return <Skeleton variant="rounded" height={160} sx={{ mx: 2 }} />;
  return (
    <Stack gap={2} sx={{ m: 2, minWidth: 0, overflowWrap: "anywhere" }}>
      <Box sx={{ ...panel, p: 2 }}>
        <Stack {...row}>
          <Typography component="h3" sx={{ ...titleStyle, mr: "auto" }}>
            Breakdown
          </Typography>
          {categories.length > 1 && (
            <Select
              size="small"
              value={topic.id}
              inputProps={{ "aria-label": "Topic" }}
              onChange={(event) => openCategory(event.target.value)}
              sx={{ maxWidth: "100%" }}
            >
              {categories.map((category) => (
                <MenuItem key={category.id} value={category.id}>
                  {category.level === 2 ? "↳ " : ""}
                  {category.name}
                </MenuItem>
              ))}
            </Select>
          )}
          {active && (
            <Select
              size="small"
              value={active.id}
              inputProps={{ "aria-label": "Break down by" }}
              onChange={(event) => {
                setDimension(event.target.value);
                pick(null);
              }}
              sx={{ maxWidth: "100%" }}
            >
              {fields.map((field) => (
                <MenuItem key={field.id} value={field.id}>
                  {field.label}
                </MenuItem>
              ))}
            </Select>
          )}
        </Stack>
        {rows.length !== topic.stats.count && (
          <Typography variant="s1" color="text.secondary">
            Showing {formatCount(rows.length)} of{" "}
            {formatCount(topic.stats.count)} retained or sampled conversations.
          </Typography>
        )}
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: { xs: "1fr", md: "repeat(2,minmax(0,1fr))" },
            columnGap: 3,
            mt: groups.length ? 1.5 : 0,
          }}
        >
          {groups.map((group, i) => (
            <ButtonBase
              key={i}
              aria-pressed={group.name === selected}
              onClick={() => pick(group.name === selected ? null : group.name)}
              sx={{
                display: "grid",
                gridTemplateColumns: "minmax(0,1fr) minmax(0,1fr) 52px",
                gap: 1,
                alignItems: "center",
                p: 1,
                textAlign: "left",
                borderRadius: 1,
                bgcolor:
                  group.name === selected ? "action.selected" : "transparent",
                "&:hover,&.Mui-focusVisible": { bgcolor: "action.hover" },
              }}
            >
              <Typography variant="s1" noWrap title={group.name}>
                {group.name}
              </Typography>
              <Box sx={{ bgcolor: "action.hover", height: 8, borderRadius: 1 }}>
                <Box
                  sx={{
                    height: "100%",
                    width: `${(100 * group.rows.length) / rows.length}%`,
                    bgcolor:
                      active.id === "outcome"
                        ? tones[group.name] ?? "status.neutral.border"
                        : "info.main",
                    borderRadius: 1,
                  }}
                />
              </Box>
              <Typography variant="s1" align="right">
                {formatCount(group.rows.length)}
              </Typography>
            </ButtonBase>
          ))}
        </Box>
      </Box>
      <Box sx={panel}>
        <Stack {...row} sx={{ p: 2 }}>
          <Typography component="h3" sx={{ ...titleStyle, mr: "auto" }}>
            Conversations · {formatCount(shown.length)}
          </Typography>
          {selected && (
            <Button size="small" onClick={() => pick(null)}>
              Clear filter
            </Button>
          )}
          <Button
            size="small"
            disabled={!start}
            onClick={() => setPage(start / pageSize - 1)}
          >
            Previous
          </Button>
          <Button
            size="small"
            disabled={shown.length <= start + pageSize}
            onClick={() => setPage(start / pageSize + 1)}
          >
            Next
          </Button>
        </Stack>
        <Box sx={{ overflowX: "auto" }}>
          <Table size="small" sx={{ tableLayout: "fixed", minWidth: 630 }}>
            <TableHead>
              <TableRow>
                <TableCell>Summary</TableCell>
                <TableCell sx={{ width: 116 }}>Outcome</TableCell>
                <TableCell sx={{ width: 138 }}>Failure</TableCell>
                <TableCell sx={{ width: 165 }}>Time</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {shown.slice(start, start + pageSize).map((item) => (
                <TableRow
                  key={item.unit_id}
                  hover
                  onClick={() => openExample(item.unit_id)}
                  sx={{ cursor: "pointer" }}
                >
                  <TableCell>
                    <ButtonBase
                      sx={{
                        display: "block",
                        textAlign: "left",
                        width: "100%",
                        "&.Mui-focusVisible": {
                          outline: "2px solid",
                          outlineColor: "border.focus",
                        },
                      }}
                    >
                      {item.summary ||
                        item.label ||
                        item.excerpt ||
                        item.unit_id}
                    </ButtonBase>
                  </TableCell>
                  <TableCell>
                    {item.facets?.outcome
                      ? humanizeValue(item.facets.outcome)
                      : "–"}
                  </TableCell>
                  <TableCell>
                    {item.facets?.failure_mode
                      ? humanizeValue(item.facets.failure_mode)
                      : "–"}
                  </TableCell>
                  <TableCell>{formatWhen(item.time)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Box>
      </Box>
    </Stack>
  );
}
TopicBreakdown.propTypes = {
  run: PropTypes.object.isRequired,
  topic: PropTypes.object.isRequired,
  openCategory: PropTypes.func.isRequired,
  openExample: PropTypes.func.isRequired,
};
