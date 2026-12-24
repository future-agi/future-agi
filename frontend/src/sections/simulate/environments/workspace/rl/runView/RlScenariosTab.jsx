import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import {
  PART_ROWS_PER_PAGE,
  useRunScenarios,
} from "src/api/rl-training/runDetail";
import {
  LAST_ROW_OPEN,
  NUM_SX,
  RL_MIN_PAGE_SIZE,
  RL_RUN_VIEW_COPY,
  RL_TABLE_SX,
} from "../rl.constants";
import { RlTabEmpty, RlTabError, RlTableSkeleton } from "./RlTabStates";

const COPY = RL_RUN_VIEW_COPY.scenarios;

// The two text columns share the room the numbers leave, then the table scrolls in its frame.
const NAME_SX = { width: "55%", maxWidth: 0, minWidth: 150 };
const FAILURE_SX = { width: "45%", maxWidth: 0, minWidth: 120 };

const SCENARIO_HEADERS = [
  { label: COPY.columns.scenario, sx: NAME_SX, width: "60%" },
  { label: COPY.columns.passed, sx: NUM_SX, width: 32 },
  { label: COPY.columns.notScored, sx: NUM_SX, width: 24 },
  { label: COPY.columns.last20, width: 180 },
  { label: COPY.columns.failure, sx: FAILURE_SX, width: "70%" },
];

const DOT = {
  pass: {
    width: 6,
    height: 6,
    borderRadius: "50%",
    bgcolor: "status.success.fg",
  },
  fail: {
    width: 6,
    height: 6,
    borderRadius: "50%",
    bgcolor: "status.danger.fg",
  },
  not_scored: {
    width: 6,
    height: 2,
    borderRadius: 1,
    bgcolor: "text.tertiary",
  },
};

// Newest first, as sent: green passed, red failed, a dash for Not scored.
function Last20({ values }) {
  if (!values.length) return "—";
  const count = (kind) => values.filter((value) => value === kind).length;
  const passed = count("pass");
  const failed = count("fail");
  const notScored = values.length - passed - failed;
  const label = `${COPY.last20}: ${passed} passed, ${failed} failed${
    notScored ? `, ${notScored} not scored` : ""
  }`;
  return (
    <Tooltip arrow title={label}>
      <Stack
        direction="row"
        alignItems="center"
        role="img"
        aria-label={label}
        sx={{ gap: "3px" }}
      >
        {values.map((value, index) => (
          // eslint-disable-next-line react/no-array-index-key
          <Box key={index} sx={DOT[value] ?? DOT.not_scored} />
        ))}
      </Stack>
    </Tooltip>
  );
}
Last20.propTypes = { values: PropTypes.arrayOf(PropTypes.string).isRequired };

const ellipsis = (text) => (
  <OverflowTooltip title={text}>
    <Typography noWrap sx={{ typography: "s2", minWidth: 0 }}>
      {text}
    </Typography>
  </OverflowTooltip>
);

// How each train scenario went in this run, with its most common failure.
export default function RlScenariosTab({ envId, runId }) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(PART_ROWS_PER_PAGE);
  const query = useRunScenarios(envId, runId, { page, pageSize });
  const data = query.data;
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
  if (!rows) return <RlTableSkeleton headers={SCENARIO_HEADERS} />;
  if (!rows.length) return <RlTabEmpty>{COPY.empty}</RlTabEmpty>;

  return (
    <Box>
      <Box sx={{ overflowX: "auto" }}>
        <Table
          size="small"
          sx={{ ...RL_TABLE_SX, ...(paged && LAST_ROW_OPEN) }}
        >
          <TableHead>
            <TableRow>
              {SCENARIO_HEADERS.map(({ label, sx }) => (
                <TableCell key={label} sx={sx}>
                  {label}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((row) => (
              <TableRow key={row.scenarioKey}>
                <TableCell sx={NAME_SX}>
                  <Box component="span" sx={{ color: "text.primary" }}>
                    {ellipsis(row.name)}
                  </Box>
                </TableCell>
                <TableCell sx={NUM_SX}>
                  {`${row.passed.toLocaleString()}/${row.scored.toLocaleString()}`}
                </TableCell>
                <TableCell sx={NUM_SX}>
                  {row.notScored.toLocaleString()}
                </TableCell>
                <TableCell>
                  <Last20 values={row.last20} />
                </TableCell>
                <TableCell sx={FAILURE_SX}>
                  {row.mostCommonFailure ? (
                    <Tooltip
                      arrow
                      // The full description, then the check that failed.
                      title={[
                        row.mostCommonFailure.description,
                        row.mostCommonFailure.checkSentence,
                        row.mostCommonFailure.missed &&
                          COPY.missedTip(row.mostCommonFailure.missed),
                      ]
                        .filter(Boolean)
                        .map((part) => part.replace(/\.$/, ""))
                        .join(". ")}
                      placement="top-start"
                    >
                      <Stack direction="row" spacing={1}>
                        <Typography
                          noWrap
                          sx={{ typography: "s2", minWidth: 0 }}
                        >
                          {row.mostCommonFailure.description}
                        </Typography>
                        {row.mostCommonFailure.missed && (
                          <Typography
                            sx={{
                              typography: "s2",
                              color: "text.primary",
                              flexShrink: 0,
                            }}
                          >
                            {COPY.missed(row.mostCommonFailure.missed)}
                          </Typography>
                        )}
                      </Stack>
                    </Tooltip>
                  ) : (
                    "—"
                  )}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Box>
      {paged && (
        <DataTablePagination
          page={page - 1}
          pageSize={pageSize}
          total={data.count}
          disabled={query.isPlaceholderData}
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
RlScenariosTab.propTypes = {
  envId: PropTypes.string.isRequired,
  runId: PropTypes.string.isRequired,
};
