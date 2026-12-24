import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Skeleton,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import { formatCreditTotal } from "src/api/simulate-environments/runCost";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { SegmentedTabs } from "src/components/tabs/tabs";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import {
  PART_ROWS_PER_PAGE,
  useRunAttempts,
} from "src/api/rl-training/runDetail";
import {
  LAST_ROW_OPEN,
  NUM_SX,
  RL_RESULT_COLOR,
  RL_RUNS_COPY,
  RL_MIN_PAGE_SIZE,
  RL_RUN_VIEW_COPY,
  RL_TABLE_SX,
} from "../rl.constants";
import { RlTabEmpty, RlTabError, RlTableSkeleton } from "./RlTabStates";

const COPY = RL_RUN_VIEW_COPY.attempts;

// Fixed, so every column keeps its declared width whether bars or rows fill it; the
// scenario takes what is left (cut with an ellipsis), down to about 100px beside the chat
// at 1280, then the table scrolls in its frame.
const FIXED = { tableLayout: "fixed", minWidth: 600 };

const HEADERS = {
  number: {
    label: COPY.columns.number,
    sx: { ...NUM_SX, textAlign: "left", width: 56 },
    width: 16,
  },
  round: { label: COPY.columns.round, sx: { ...NUM_SX, width: 64 }, width: 16 },
  scenario: { label: COPY.columns.scenario, sx: {}, width: "50%" },
  result: { label: COPY.columns.result, sx: { width: 120 }, width: 48 },
  status: { label: COPY.columns.status, sx: { width: 112 }, width: 56 },
  steps: { label: COPY.columns.steps, sx: { ...NUM_SX, width: 64 }, width: 16 },
  credits: {
    label: COPY.columns.credits,
    tip: RL_RUNS_COPY.columns.creditsTip,
    sx: { ...NUM_SX, width: 80 },
    width: 32,
  },
};

function ResultCell({ attempt }) {
  // Status already says Running; there is no result yet.
  if (attempt.status === "running") {
    return (
      <Box component="span" sx={{ color: "text.tertiary" }}>
        —
      </Box>
    );
  }
  const label = COPY.results[attempt.result] ?? attempt.result;
  const text = (
    <Box component="span" sx={{ color: RL_RESULT_COLOR[attempt.result] }}>
      {label}
    </Box>
  );
  // Not scored says why on hover, never as a 0; a reason that repeats the label adds nothing.
  const why = attempt.notScoredReason
    ? COPY.reasons[attempt.notScoredReason] ?? attempt.notScoredReason
    : null;
  return why && why !== label ? (
    <Tooltip arrow title={why}>
      {text}
    </Tooltip>
  ) : (
    text
  );
}
ResultCell.propTypes = { attempt: PropTypes.object.isRequired };

/*
  Every attempt of the run, filtered by result. A row opens the attempt when
  onOpenAttempt is given.
*/
export default function RlAttemptsTab({
  envId,
  runId,
  result,
  onResult,
  onOpenAttempt,
}) {
  // The page belongs to the filter it was picked on; a new filter starts at page 1.
  const [paging, setPaging] = useState({ result, page: 1 });
  const [pageSize, setPageSize] = useState(PART_ROWS_PER_PAGE);
  const page = paging.result === result ? paging.page : 1;
  const query = useRunAttempts(envId, runId, {
    result: result === "all" ? null : result,
    page,
    pageSize,
  });
  const data = query.data;
  const paged = data?.count > RL_MIN_PAGE_SIZE;
  // Untagged attempts have no rounds, so their table drops the column.
  const withRound = data?.results.some((attempt) => attempt.round != null);
  const headers = [
    HEADERS.number,
    ...(withRound === false ? [] : [HEADERS.round]),
    HEADERS.scenario,
    HEADERS.result,
    HEADERS.status,
    HEADERS.steps,
    HEADERS.credits,
  ];
  const filtered = result !== "all";

  let body;
  if (query.isError && !data) {
    body = (
      <RlTabError
        title={COPY.loadError}
        error={query.error}
        onRetry={() => query.refetch()}
      />
    );
  } else if (!data) {
    body = <RlTableSkeleton headers={headers} tableSx={FIXED} />;
  } else if (!data.results.length) {
    body = (
      <RlTabEmpty>{filtered ? COPY.emptyFiltered : COPY.empty}</RlTabEmpty>
    );
  } else {
    body = (
      <Box>
        <Box sx={{ overflowX: "auto" }}>
          <Table
            size="small"
            sx={{ ...RL_TABLE_SX, ...FIXED, ...(paged && LAST_ROW_OPEN) }}
          >
            <TableHead>
              <TableRow>
                {headers.map(({ label, tip, sx }) => (
                  <TableCell key={label} sx={sx}>
                    {tip ? (
                      <Tooltip arrow title={tip}>
                        <Box component="span">{label}</Box>
                      </Tooltip>
                    ) : (
                      label
                    )}
                  </TableCell>
                ))}
              </TableRow>
            </TableHead>
            <TableBody>
              {data.results.map((attempt) => {
                const open = onOpenAttempt
                  ? () => onOpenAttempt(attempt)
                  : undefined;
                return (
                  <TableRow
                    key={attempt.id}
                    hover={Boolean(open)}
                    onClick={open}
                    onKeyDown={
                      open
                        ? (event) => {
                            if (event.key === "Enter") open();
                          }
                        : undefined
                    }
                    tabIndex={open ? 0 : undefined}
                    aria-label={
                      open ? COPY.open(attempt.scenarioName) : undefined
                    }
                    sx={{ cursor: open ? "pointer" : "default" }}
                  >
                    <TableCell
                      sx={{ ...HEADERS.number.sx, color: "text.tertiary" }}
                    >
                      {attempt.number ?? "—"}
                    </TableCell>
                    {withRound && (
                      <TableCell sx={NUM_SX}>{attempt.round ?? "—"}</TableCell>
                    )}
                    <TableCell sx={{ color: "text.primary" }}>
                      <OverflowTooltip title={attempt.scenarioName}>
                        <Typography
                          noWrap
                          sx={{ typography: "s2", minWidth: 0 }}
                        >
                          {attempt.scenarioName}
                        </Typography>
                      </OverflowTooltip>
                    </TableCell>
                    <TableCell>
                      <ResultCell attempt={attempt} />
                    </TableCell>
                    <TableCell>
                      {COPY.statuses[attempt.status] ?? attempt.status ?? "—"}
                    </TableCell>
                    <TableCell sx={NUM_SX}>
                      {attempt.steps?.toLocaleString() ?? "—"}
                    </TableCell>
                    <TableCell sx={NUM_SX}>
                      {attempt.credits == null ? (
                        <Box component="span" sx={{ color: "text.tertiary" }}>
                          {RL_RUNS_COPY.notPriced}
                        </Box>
                      ) : (
                        formatCreditTotal(attempt.credits)
                      )}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </Box>
        {paged && (
          <DataTablePagination
            page={page - 1}
            pageSize={pageSize}
            total={data.count}
            disabled={query.isPlaceholderData}
            onPageChange={(next) => setPaging({ result, page: next + 1 })}
            onPageSizeChange={(size) => {
              setPageSize(size);
              setPaging({ result, page: 1 });
            }}
          />
        )}
      </Box>
    );
  }

  return (
    <Stack spacing={1.5}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ minWidth: 0, minHeight: 28 }}
      >
        <SegmentedTabs
          value={result}
          onChange={(_, next) => onResult(next)}
          aria-label={COPY.columns.result}
          sx={{ flexShrink: 0 }}
        >
          {COPY.filters.map((filter) => (
            <Tab key={filter.id} value={filter.id} label={filter.label} />
          ))}
        </SegmentedTabs>
        {data ? (
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
          >
            {COPY.count(data.count)}
          </Typography>
        ) : (
          !query.isError && (
            // The count's s3 line, so the row keeps its height when it lands.
            <Typography sx={{ typography: "s3", flexShrink: 0 }}>
              <Skeleton variant="text" width={70} sx={{ bgcolor: "divider" }} />
            </Typography>
          )
        )}
      </Stack>
      {body}
    </Stack>
  );
}

RlAttemptsTab.propTypes = {
  envId: PropTypes.string.isRequired,
  runId: PropTypes.string.isRequired,
  // all | passed | failed | not_scored
  result: PropTypes.string.isRequired,
  onResult: PropTypes.func.isRequired,
  // Opens one attempt (the attempt drawer); rows aren't clickable without it.
  onOpenAttempt: PropTypes.func,
};
