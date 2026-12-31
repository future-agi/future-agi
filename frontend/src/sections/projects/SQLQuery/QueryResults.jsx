import React, { useEffect, useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  IconButton,
  MenuItem,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TablePagination,
  TableRow,
  TextField,
  Tab,
  Tooltip as HintTooltip,
  Typography,
  useTheme,
} from "@mui/material";
import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import CustomJsonViewer from "src/components/custom-json-viewer/CustomJsonViewer";
import Iconify from "src/components/iconify";
import { SegmentedTabs } from "src/components/tabs/tabs";
import { showTreeQuery } from "./queryDialect";
import QueryTextResult from "./QueryTextResult";
import { MetaLine } from "./queryUi";
import { TAB_FOCUS_SX } from "./queryUiConfig";

// Result table styling follows the shared DataTable (Environments, Evals,
// Datasets): 13px Inter, muted medium-weight headers, solid row dividers and a
// hover tint. Values stay on one line; the full value is in the cell title.
const TABLE_CONTAINER_SX = {
  maxHeight: 440,
  border: 1,
  borderColor: "divider",
  borderRadius: 1,
  "& .MuiTableCell-root": {
    typography: "s2_1",
    px: 1.5,
    py: 1,
    borderBottom: "1px solid",
    borderColor: "divider",
    whiteSpace: "nowrap",
    maxWidth: 360,
    overflow: "hidden",
    textOverflow: "ellipsis",
    fontVariantNumeric: "tabular-nums",
  },
  "& .MuiTableCell-head": {
    py: 1.25,
    color: "text.secondary",
    fontWeight: "fontWeightMedium",
    bgcolor: "background.paper",
    backgroundImage: "none",
  },
  "& .MuiTableRow-root:last-of-type .MuiTableCell-body": {
    borderBottom: "none",
  },
};

const RESULT_TAB_SX = {
  gap: 0.75,
  "& .MuiTab-iconWrapper": { m: 0 },
  ...TAB_FOCUS_SX,
};

const TYPE_SX = {
  ml: 0.75,
  typography: "s3",
  fontFamily: "monospace",
  color: "text.secondary",
  fontWeight: "fontWeightRegular",
};

const EMPTY_VALUE_SX = {
  typography: "s2_1",
  fontFamily: "monospace",
  color: "text.secondary",
};

export const numericColumns = (columns, rows) =>
  columns.filter(
    (_, i) =>
      rows.some((row) => typeof row[i] === "number") &&
      rows.every(
        (row) =>
          row[i] == null ||
          (typeof row[i] === "number" && Number.isFinite(row[i])),
      ),
  );

// The axes a chart opens with: the first column, and the first measure that is
// another one. A cluster is known by its label; its id is only a number.
export function defaultAxes(columns, numeric) {
  const label =
    columns[0]?.name === "cluster_id" &&
    columns.find((c) => c.name === "root_cause_label");
  const x = (label || columns[0])?.name || "";
  const measures = numeric.filter(
    (c) => c.name !== x && c.name !== "cluster_id",
  );
  return { x, y: (measures[0] ?? numeric[0])?.name || "" };
}

// `text` is the readable answer of a standalone ATQL command and `detail` its
// structured form. Any rows beside it only summarise it, so it opens on the
// text and offers no chart. Derived on every render: a result arrives after
// this component mounts, and a widget may refresh into a different shape.
function resultView(picked, saved, { hasText, hasDetail, hasRows }) {
  const offered = [
    hasText && "text",
    (hasRows || !hasText) && "table",
    !hasText && "bar",
    hasDetail && "detail",
  ];
  if (offered.includes(picked)) return picked;
  return hasText ? "text" : saved;
}

export default function QueryResults({
  result,
  chart = {},
  onChartChange,
  onInspectTree,
  presentation,
  showEditorGuidance = true,
}) {
  const theme = useTheme();
  const patternId = useId().replace(/:/g, "");
  const [page, setPage] = useState(0);
  const [savedView] = useState(chart.type || "table");
  const [picked, setPicked] = useState(null);
  const [x, setX] = useState(chart.x || "");
  const [y, setY] = useState(chart.y || "");
  const columns = result?.columns || [];
  const rows = result?.rows || [];
  const hasText = Boolean(result?.text);
  const hasDetail = result?.detail != null;
  const hasRows = rows.length > 0;
  const mode = resultView(picked, savedView, { hasText, hasDetail, hasRows });
  const numeric = numericColumns(columns, rows);
  const numericIndexes = new Set(
    columns.flatMap((c, i) => (numeric.includes(c) ? [i] : [])),
  );
  const axes = defaultAxes(columns, numeric);
  const xName = columns.some((c) => c.name === x) ? x : axes.x;
  const yName = numeric.some((c) => c.name === y) ? y : axes.y;
  const xi = columns.findIndex((c) => c.name === xName);
  const yi = columns.findIndex((c) => c.name === yName);
  const data = rows
    .slice(0, 50)
    .map((row) => ({ category: String(row[xi] ?? "NULL"), value: row[yi] }));
  const ink = theme.palette.text.secondary;
  const color = theme.palette.primary.main;
  const surface = theme.palette.background.paper;
  useEffect(() => {
    setPage(0);
  }, [result]);
  useEffect(() => {
    if (!rows.length) return;
    onChartChange?.(
      mode === "bar" && xName && yName
        ? { type: "bar", x: xName, y: yName }
        : { type: "table" },
    );
  }, [mode, xName, yName, rows.length, onChartChange]);
  const answered = Boolean(result?.columns) || hasText;
  if (!answered && (presentation || !showEditorGuidance))
    return (
      <Box sx={{ px: 1, py: 2 }}>
        <Typography
          sx={{ typography: "s1", fontWeight: "fontWeightSemiBold", mb: 0.5 }}
        >
          {presentation?.title || "Waiting for query results"}
        </Typography>
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {presentation?.description ||
            "Results will appear here when available."}
        </Typography>
      </Box>
    );
  if (!answered)
    return (
      <Box sx={{ px: 1, py: 2 }}>
        <Typography
          sx={{ typography: "s1", fontWeight: "fontWeightSemiBold", mb: 0.5 }}
        >
          Your results appear here
        </Typography>
        <Typography
          sx={{ typography: "s2", color: "text.secondary", maxWidth: 440 }}
        >
          Run a query to inspect its results. Start with a count or a small time
          window.
        </Typography>
        <Typography
          sx={{
            display: "block",
            mt: 1,
            typography: "s3",
            color: "text.secondary",
          }}
        >
          Explore fields in Catalog or choose a vetted query in Examples.
        </Typography>
      </Box>
    );
  return (
    <Stack spacing={2} sx={{ minWidth: 0 }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={2}
        flexWrap="wrap"
        useFlexGap
      >
        {/* The platform's segmented control (SegmentedTabs): one bordered
            strip with a filled pill on the selected view. */}
        <SegmentedTabs
          value={mode}
          onChange={(_, value) => value && setPicked(value)}
          aria-label="Result view"
        >
          {hasText && (
            <Tab
              value="text"
              label="Tree / Text"
              icon={<Iconify icon="solar:structure-linear" width={14} />}
              iconPosition="start"
              sx={RESULT_TAB_SX}
            />
          )}
          {(hasRows || !hasText) && (
            <Tab
              value="table"
              label="Table"
              icon={<Iconify icon="solar:server-square-linear" width={14} />}
              iconPosition="start"
              sx={RESULT_TAB_SX}
            />
          )}
          {!hasText && (
            <Tab
              value="bar"
              label="Chart"
              disabled={!numeric.length}
              icon={<Iconify icon="solar:chart-2-linear" width={14} />}
              iconPosition="start"
              sx={RESULT_TAB_SX}
            />
          )}
          {hasDetail && (
            <Tab
              value="detail"
              label="JSON"
              icon={<Iconify icon="solar:code-linear" width={14} />}
              iconPosition="start"
              sx={RESULT_TAB_SX}
            />
          )}
        </SegmentedTabs>
        <MetaLine
          role="group"
          aria-label="Result details"
          parts={[
            (hasRows || !hasText) && `${rows.length.toLocaleString()} rows`,
            (hasRows || !hasText) &&
              `${columns.length.toLocaleString()} columns`,
            result.elapsed_ms != null && `${result.elapsed_ms} ms`,
          ]}
        />
        {mode === "bar" && (
          <>
            <TextField
              select
              size="small"
              label="Category"
              value={xName}
              onChange={(e) => setX(e.target.value)}
              InputProps={{ sx: { typography: "s2" } }}
              sx={{ minWidth: 140 }}
            >
              {columns.map((c) => (
                <MenuItem key={c.name} value={c.name}>
                  {c.name}
                </MenuItem>
              ))}
            </TextField>
            <TextField
              select
              size="small"
              label="Value"
              value={yName}
              onChange={(e) => setY(e.target.value)}
              InputProps={{ sx: { typography: "s2" } }}
              sx={{ minWidth: 140 }}
            >
              {numeric.map((c) => (
                <MenuItem key={c.name} value={c.name}>
                  {c.name}
                </MenuItem>
              ))}
            </TextField>
          </>
        )}
      </Stack>
      {result.truncated && (
        <Alert severity="warning">
          Showing the first 10,000 rows. Downloads contain these same rows;
          aggregate or narrow your query for a complete result.
        </Alert>
      )}
      {mode === "text" ? (
        <QueryTextResult text={result.text} />
      ) : mode === "detail" ? (
        <Box
          role="region"
          aria-label="ATQL structured result"
          sx={{
            maxHeight: 440,
            overflow: "auto",
            p: 1.5,
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          <CustomJsonViewer object={result.detail} defaultInspectDepth={2} />
        </Box>
      ) : rows.length === 0 ? (
        <Alert severity="info">
          No rows in this window. Try a wider window or check your filters.
        </Alert>
      ) : mode === "bar" ? (
        <>
          <Typography
            sx={{ typography: "s1", fontWeight: "fontWeightSemiBold" }}
          >
            {yName} by {xName}
          </Typography>
          {rows.length > 50 && (
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              Chart shows the first 50 result rows. The table and downloads
              contain all returned rows.
            </Typography>
          )}
          <Box
            sx={{
              height: 300,
              bgcolor: surface,
              "@media (forced-colors: active)": {
                "& .recharts-bar-rectangle path": {
                  fill: `url(#${patternId})`,
                },
              },
            }}
            role="img"
            aria-label={`${yName} by ${xName}. Exact values are available in Table view.`}
          >
            <ResponsiveContainer width="100%" height="100%">
              <BarChart
                data={data}
                accessibilityLayer
                margin={{ top: 12, right: 20, bottom: 20, left: 8 }}
              >
                <defs>
                  <pattern
                    id={patternId}
                    patternUnits="userSpaceOnUse"
                    width="6"
                    height="6"
                  >
                    <path d="M0 6L6 0" stroke="currentColor" />
                  </pattern>
                </defs>
                <CartesianGrid
                  vertical={false}
                  stroke={theme.palette.divider}
                />
                <XAxis
                  dataKey="category"
                  tick={{ fill: ink, fontSize: 10 }}
                  tickLine={false}
                />
                <YAxis
                  tick={{ fill: ink, fontSize: 10 }}
                  tickLine={false}
                  axisLine={false}
                />
                <Tooltip
                  cursor={false}
                  contentStyle={{
                    background: theme.palette.background.paper,
                    color: theme.palette.text.primary,
                    borderColor: theme.palette.divider,
                  }}
                  itemStyle={{ color: theme.palette.text.primary }}
                />
                <Bar
                  dataKey="value"
                  name={yName}
                  fill={color}
                  maxBarSize={24}
                  radius={[4, 4, 0, 0]}
                  isAnimationActive={false}
                />
              </BarChart>
            </ResponsiveContainer>
          </Box>
        </>
      ) : (
        <>
          <TableContainer sx={TABLE_CONTAINER_SX}>
            <Table stickyHeader size="small" aria-label="SQL query results">
              <TableHead>
                <TableRow>
                  {columns.map((c, j) => (
                    <TableCell
                      key={c.name}
                      align={numericIndexes.has(j) ? "right" : "left"}
                      title={`${c.name} · ${c.type}`}
                    >
                      {c.name}
                      <Box component="span" sx={TYPE_SX}>
                        {c.type}
                      </Box>
                    </TableCell>
                  ))}
                </TableRow>
              </TableHead>
              <TableBody>
                {rows.slice(page * 50, page * 50 + 50).map((row, i) => (
                  <TableRow key={page * 50 + i} hover>
                    {row.map((value, j) => (
                      <TableCell
                        key={columns[j].name}
                        align={numericIndexes.has(j) ? "right" : "left"}
                        title={
                          value != null && value !== ""
                            ? String(value)
                            : undefined
                        }
                      >
                        {value == null ? (
                          <Box component="span" sx={EMPTY_VALUE_SX}>
                            NULL
                          </Box>
                        ) : value === "" ? (
                          <Box
                            component="span"
                            title="Empty string"
                            aria-label="Empty string"
                            sx={EMPTY_VALUE_SX}
                          >
                            &apos;&apos;
                          </Box>
                        ) : (
                          String(value)
                        )}
                        {onInspectTree &&
                          columns[j].name === "trace_id" &&
                          showTreeQuery(value) && (
                            <HintTooltip title="Inspect Tree in ATQL">
                              <IconButton
                                size="small"
                                aria-label={`Inspect Tree in ATQL: ${value}`}
                                onClick={() => onInspectTree(value)}
                                sx={{ ml: 0.5, my: -0.5 }}
                              >
                                <Iconify
                                  icon="solar:structure-linear"
                                  width={14}
                                />
                              </IconButton>
                            </HintTooltip>
                          )}
                      </TableCell>
                    ))}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
          <TablePagination
            component="div"
            count={rows.length}
            rowsPerPage={50}
            rowsPerPageOptions={[50]}
            page={page}
            onPageChange={(_, value) => setPage(value)}
            sx={{
              mt: "0 !important",
              "& .MuiTablePagination-toolbar": { minHeight: 40, height: 40 },
              "& .MuiTablePagination-displayedRows": {
                typography: "s2",
                color: "text.secondary",
              },
            }}
          />
        </>
      )}
    </Stack>
  );
}
QueryResults.propTypes = {
  result: PropTypes.object,
  chart: PropTypes.object,
  onChartChange: PropTypes.func,
  // Offered on trace_id cells only when given; dashboard widgets have no editor.
  onInspectTree: PropTypes.func,
  presentation: PropTypes.shape({
    title: PropTypes.string.isRequired,
    description: PropTypes.string.isRequired,
  }),
  showEditorGuidance: PropTypes.bool,
};
