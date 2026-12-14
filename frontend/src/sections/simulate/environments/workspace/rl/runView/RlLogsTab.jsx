import PropTypes from "prop-types";
import { useState } from "react";
import { format } from "date-fns";
import {
  Box,
  Collapse,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import { PART_ROWS_PER_PAGE, useRunLogs } from "src/api/rl-training/runDetail";
import { fDateTime } from "src/utils/format-time";
import {
  LAST_ROW_OPEN,
  NUM_SX,
  RL_MIN_PAGE_SIZE,
  RL_RESULT_COLOR,
  RL_RUN_VIEW_COPY,
  RL_TABLE_SX,
  RUN_CELL_SX,
} from "../rl.constants";
import { RlAttemptLog } from "../RlAttemptDrawer";
import { RlTabEmpty, RlTabError, RlTableSkeleton } from "./RlTabStates";
import useShownData from "./useShownData";

const COPY = RL_RUN_VIEW_COPY.logs;
const RESULTS = RL_RUN_VIEW_COPY.attempts.results;

// The design's log height; longer logs scroll inside the viewer.
const LOG_MAX_HEIGHT = 560;
// The log row under each attempt: no row height, padding or wrap from the table's td rule
// (doubled & so it beats it), so it takes no space while shut.
const LOG_ROW_SX = {
  "&& > td": { height: "auto", p: 0, whiteSpace: "normal" },
};

const HEADERS = [
  { label: "", sx: { width: 28, pr: 0 }, width: 12 },
  { label: COPY.columns.scenario, sx: RUN_CELL_SX, width: "50%" },
  { label: COPY.columns.result, sx: { width: 120 }, width: 48 },
  { label: COPY.columns.errors, sx: { ...NUM_SX, width: 64 }, width: 16 },
  { label: COPY.columns.finished, sx: { width: 96 }, width: 48 },
];

// The run's attempts that kept a log (the list sends no lines). A row opens in place to
// that attempt's log with the full toolbar; any number can be open. Pages like Attempts (D56, D63).
export default function RlLogsTab({ envId, runId }) {
  const theme = useTheme();
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(PART_ROWS_PER_PAGE);
  const [openIds, setOpenIds] = useState(() => new Set());
  const query = useRunLogs(envId, runId, { page, pageSize });
  const data = useShownData(query);
  const rows = data?.results;
  const paged = data?.count > RL_MIN_PAGE_SIZE;

  if (query.isError && !rows) {
    return (
      <RlTabError
        title={COPY.loadError}
        error={query.error}
        onRetry={() => query.refetch()}
      />
    );
  }
  if (!rows) return <RlTableSkeleton headers={HEADERS} />;
  if (!rows.length) return <RlTabEmpty>{COPY.empty}</RlTabEmpty>;

  return (
    <Box>
      <Box sx={{ overflowX: "auto" }}>
        <Table
          size="small"
          sx={{
            ...RL_TABLE_SX,
            // Each log row sits under its attempt, so the last attempt is the second-last row.
            ...(paged && {
              ...LAST_ROW_OPEN,
              "& tbody tr:nth-last-of-type(2) > td": { borderBottom: 0 },
            }),
          }}
        >
          <TableHead>
            <TableRow>
              {HEADERS.map(({ label, sx }) => (
                <TableCell key={label} sx={sx}>
                  {label}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((row) => {
              const open = openIds.has(row.id);
              const toggle = () =>
                setOpenIds((prev) => {
                  const next = new Set(prev);
                  if (open) next.delete(row.id);
                  else next.add(row.id);
                  return next;
                });
              return [
                <TableRow
                  key={row.id}
                  hover
                  onClick={toggle}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") toggle();
                  }}
                  tabIndex={0}
                  aria-expanded={open}
                  aria-label={COPY.open(row.scenarioName)}
                  sx={{
                    cursor: "pointer",
                    // The open log carries its own frame; the row's line would sit on it.
                    ...(open && { "& > td": { borderBottom: 0 } }),
                  }}
                >
                  <TableCell sx={{ width: 28, pr: 0 }}>
                    <Iconify
                      icon="solar:alt-arrow-right-linear"
                      width={14}
                      sx={{
                        display: "block",
                        color: "text.tertiary",
                        transform: open ? "rotate(90deg)" : "none",
                        transition: theme.transitions.create("transform"),
                        "@media (prefers-reduced-motion: reduce)": {
                          transition: "none",
                        },
                      }}
                    />
                  </TableCell>
                  <TableCell sx={{ ...RUN_CELL_SX, color: "text.primary" }}>
                    <OverflowTooltip title={row.scenarioName}>
                      <Typography noWrap sx={{ typography: "s2", minWidth: 0 }}>
                        {row.scenarioName}
                      </Typography>
                    </OverflowTooltip>
                  </TableCell>
                  <TableCell>
                    <Box
                      component="span"
                      sx={{ color: RL_RESULT_COLOR[row.result] }}
                    >
                      {RESULTS[row.result] ?? row.result}
                    </Box>
                  </TableCell>
                  <TableCell sx={NUM_SX}>
                    <Box
                      component="span"
                      sx={{
                        color: row.errors ? "status.danger.fg" : "inherit",
                      }}
                    >
                      {row.errors.toLocaleString()}
                    </Box>
                  </TableCell>
                  <TableCell>
                    {row.finishedAt ? (
                      <Tooltip arrow title={fDateTime(row.finishedAt)}>
                        <Box component="span">
                          {format(new Date(row.finishedAt), "MMM d, HH:mm")}
                        </Box>
                      </Tooltip>
                    ) : (
                      "—"
                    )}
                  </TableCell>
                </TableRow>,
                // Always there, so the close animates; no padding or line while shut.
                <TableRow key={`${row.id}-log`} sx={LOG_ROW_SX}>
                  <TableCell
                    colSpan={HEADERS.length}
                    sx={open ? undefined : { borderBottom: 0 }}
                  >
                    <Collapse
                      in={open}
                      timeout={reduceMotion ? 0 : "auto"}
                      unmountOnExit
                    >
                      {/* Takes the table's width without adding to it. */}
                      <Box
                        sx={{ width: 0, minWidth: "100%", px: 1.5, pb: 1.5 }}
                      >
                        <RlAttemptLog
                          envId={envId}
                          attemptId={row.id}
                          maxHeight={LOG_MAX_HEIGHT}
                        />
                      </Box>
                    </Collapse>
                  </TableCell>
                </TableRow>,
              ];
            })}
          </TableBody>
        </Table>
      </Box>
      {paged && (
        <DataTablePagination
          page={page - 1}
          pageSize={pageSize}
          total={data.count}
          disabled={query.data === undefined}
          onPageChange={(next) => setPage(next + 1)}
          onPageSizeChange={(size) => {
            setPageSize(size);
            setPage(1);
          }}
        />
      )}
    </Box>
  );
}
RlLogsTab.propTypes = {
  envId: PropTypes.string.isRequired,
  runId: PropTypes.string.isRequired,
};
