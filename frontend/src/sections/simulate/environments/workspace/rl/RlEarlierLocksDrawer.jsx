import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import { useInView } from "src/hooks/use-in-view";
import { useEarlierLocks } from "src/api/rl-training/support";
import { useTrainingRuns } from "src/api/rl-training/trainingRuns";
import RlHelpDrawer, { RlLoadError } from "./RlHelpDrawer";
import RlHeldOutCell from "./RlHeldOutCell";
import { TextLink } from "./RlTrainingGuide";
import { RlRunName, RlRunStatus } from "./RlRunsTable";
import {
  LAST_ROW_OPEN,
  NUM_SX,
  RL_COPY,
  RL_HELP_COPY,
  RL_MIN_PAGE_SIZE,
  RL_PAGE_SIZE,
  RL_RUNS_COPY,
  RL_TABLE_SX,
  RUN_CELL_SX,
  RUN_NAME_CELL_SX,
  lockDays,
  pct,
  runTitle,
} from "./rl.constants";

const COPY = RL_HELP_COPY.locks;
const SKELETON_LOCKS = 3;
// A lock usually holds a couple of runs.
// Most earlier locks have few runs.
const SKELETON_RUNS = 1;

const bar = (width, height = 12) => (
  <Skeleton
    variant="rounded"
    width={width}
    height={height}
    sx={{ bgcolor: "divider" }}
  />
);

// The design's columns from what runs/ sends: what a run trains sits under its name, as
// in Training runs, and Status stands in for the design's Result (runs/ sends no verdict).
const COLUMNS = [
  { label: RL_RUNS_COPY.columns.run, sx: RUN_CELL_SX, bar: "60%" },
  { label: RL_RUNS_COPY.columns.attempts, sx: NUM_SX, bar: 32 },
  { label: RL_RUNS_COPY.columns.training, sx: NUM_SX, bar: 32 },
  { label: RL_RUNS_COPY.columns.heldOut, bar: 40 },
  { label: RL_RUNS_COPY.columns.status, sx: { width: 90 }, bar: 56 },
];

const DASH = (
  <Box component="span" sx={{ color: "text.tertiary" }}>
    —
  </Box>
);

// One earlier lock's runs, runs/?lock=<id>, read-only.
function LockRuns({ envId, lockId, enabled }) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(RL_PAGE_SIZE);
  // What loaded stays through the drawer's close.
  const runs = useTrainingRuns(envId, { lockId, page, pageSize, enabled });
  const data = runs.data;

  // A quiet line the height of the no-runs one, as the list's earlier-locks line fails.
  if (runs.isLoadingError) {
    return (
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        {COPY.runsError}{" "}
        <TextLink onClick={() => runs.refetch()}>{RL_COPY.retry}</TextLink>
      </Typography>
    );
  }
  if (data && !data.results.length) {
    return (
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        {COPY.noRuns}
      </Typography>
    );
  }
  const paged = data?.count > RL_MIN_PAGE_SIZE;
  return (
    <Box>
      <Box sx={{ overflowX: "auto" }}>
        <Table
          size="small"
          sx={{ ...RL_TABLE_SX, ...(paged && LAST_ROW_OPEN) }}
          data-testid={data ? undefined : "rl-lock-runs-skeleton"}
        >
          <TableHead>
            <TableRow>
              {COLUMNS.map(({ label, sx }) => (
                <TableCell key={label} sx={sx}>
                  {label}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {data
              ? data.results.map((run) => (
                  <TableRow key={run.id}>
                    <TableCell sx={RUN_NAME_CELL_SX}>
                      <RlRunName
                        name={runTitle(run)}
                        detail={
                          run.kind === "untagged"
                            ? RL_RUNS_COPY.untaggedDetail
                            : RL_RUNS_COPY.kinds[run.trains]
                        }
                      />
                    </TableCell>
                    <TableCell sx={NUM_SX}>
                      {run.attempts == null
                        ? DASH
                        : run.attempts.toLocaleString()}
                    </TableCell>
                    <TableCell sx={NUM_SX}>
                      {run.trainingScore.rate == null
                        ? DASH
                        : pct(run.trainingScore.rate)}
                    </TableCell>
                    <TableCell>
                      <RlHeldOutCell run={run} />
                    </TableCell>
                    <TableCell>
                      <RlRunStatus state={run.state} />
                    </TableCell>
                  </TableRow>
                ))
              : Array.from({ length: SKELETON_RUNS }, (_, index) => (
                  <TableRow key={index}>
                    {COLUMNS.map(({ label, sx, bar: width }, column) => (
                      <TableCell
                        key={label}
                        sx={column === 0 ? RUN_NAME_CELL_SX : sx}
                      >
                        <Skeleton
                          variant="text"
                          width={width}
                          sx={{
                            bgcolor: "divider",
                            ...(sx?.textAlign === "right" && { ml: "auto" }),
                          }}
                        />
                        {/* Run's second line: what the run trains. */}
                        {column === 0 && (
                          <Skeleton
                            variant="text"
                            width={64}
                            sx={{ bgcolor: "divider", typography: "s3" }}
                          />
                        )}
                      </TableCell>
                    ))}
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
          disabled={runs.isFetching}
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
LockRuns.propTypes = {
  envId: PropTypes.string.isRequired,
  lockId: PropTypes.string.isRequired,
  enabled: PropTypes.bool.isRequired,
};

// locks/ is unbounded, so a lock reads its runs only once its section scrolls into view;
// until then it keeps the runs skeleton.
function EarlierLock({ envId, lock, open }) {
  const [ref, inView] = useInView({ triggerOnce: true });
  return (
    <Box ref={ref}>
      <Typography
        sx={{
          typography: "s1",
          fontWeight: "fontWeightSemiBold",
          overflowWrap: "anywhere",
        }}
      >
        {`${lock.label} · ${lockDays(lock)}`}
      </Typography>
      <Box sx={{ mt: 0.5 }}>
        <LockRuns envId={envId} lockId={lock.id} enabled={open && inView} />
      </Box>
    </Box>
  );
}
EarlierLock.propTypes = {
  envId: PropTypes.string.isRequired,
  lock: PropTypes.shape({
    id: PropTypes.string.isRequired,
    label: PropTypes.string,
  }).isRequired,
  open: PropTypes.bool.isRequired,
};

// Earlier locks keep their scores: each one's label, dates and runs, read-only, from locks/
// and runs/?lock=<id>. locks/ sends no split, so none shows here.
export default function RlEarlierLocksDrawer({ envId, open, onClose }) {
  const locks = useEarlierLocks(envId, { enabled: open });
  const earlier = locks.data;

  let body;
  if (locks.isLoadingError) {
    body = (
      <RlLoadError title={COPY.loadError} onRetry={() => locks.refetch()} />
    );
  } else if (earlier && !earlier.length) {
    body = (
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {COPY.empty}
      </Typography>
    );
  } else if (!earlier) {
    body = (
      <Stack spacing={3} data-testid="rl-locks-skeleton">
        {Array.from({ length: SKELETON_LOCKS }, (_, index) => (
          // the title's 18px line, with the bar centred in it
          <Box
            key={index}
            sx={{ height: 18, display: "flex", alignItems: "center" }}
          >
            {bar(200, 14)}
          </Box>
        ))}
      </Stack>
    );
  } else {
    body = (
      <Stack spacing={3}>
        {earlier.map((lock) => (
          <EarlierLock key={lock.id} envId={envId} lock={lock} open={open} />
        ))}
      </Stack>
    );
  }

  return (
    <RlHelpDrawer
      open={open}
      onClose={onClose}
      title={COPY.title}
      subtitle={COPY.subtitle}
    >
      {body}
    </RlHelpDrawer>
  );
}
RlEarlierLocksDrawer.propTypes = {
  envId: PropTypes.string.isRequired,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
};
