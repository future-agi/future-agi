import PropTypes from "prop-types";
import { useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { Box, Button, Link, Stack, Typography } from "@mui/material";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import ErrorState from "src/components/error-state/ErrorState";
import Iconify from "src/components/iconify";
import PageHeader from "src/components/page-header";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  READY_RL_PREFIX,
  useTrainingRuns,
  useWorkspaceRuns,
} from "src/api/rl-training/trainingRuns";
import EmptyState from "src/sections/simulate/environments/components/EmptyState";
import RlTrainingView from "src/sections/simulate/environments/workspace/rl/RlTrainingView";
import { workspaceRunsPollMs } from "src/sections/simulate/environments/workspace/rl/rlPolling";
import RlTrainingTable, { RlTrainingTableSkeleton } from "./RlTrainingTable";
import {
  RL_TRAINING_COPY,
  RL_TRAINING_PAGE_SIZE,
} from "./rlTraining.constants";

// The skeleton's height, so an error or empty state lands in the same frame.
const FRAME_MIN_HEIGHT = 340;
// The pager's rows-per-page options; any other ?pageSize= falls back to the default.
const PAGE_SIZES = [10, 25, 50];

function ReadyTrainingView({ readyId, stateName }) {
  const [rlActions, setRlActions] = useState(null);
  const envId = `${READY_RL_PREFIX}${readyId}`;
  const readyRuns = useTrainingRuns(envId, { enabled: !stateName });
  const envName =
    stateName ||
    readyRuns.data?.environmentName ||
    RL_TRAINING_COPY.readyEnvironment;
  return (
    <Box
      data-testid="rl-training-ready-page"
      sx={{ height: "100%", overflow: "auto", px: 3, pt: 2, pb: 3 }}
    >
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
        <Link
          component={RouterLink}
          href={paths.dashboard.simulate.rlTraining}
          underline="hover"
          color="text.secondary"
          sx={{ typography: "s2", flexShrink: 0 }}
        >
          {RL_TRAINING_COPY.title}
        </Link>
        <Box sx={{ typography: "s2", color: "text.tertiary" }}>/</Box>
        <Typography noWrap sx={{ typography: "m2", fontWeight: 600, flex: 1 }}>
          {envName}
        </Typography>
        <Box ref={setRlActions} sx={{ display: "flex" }} />
      </Stack>
      <RlTrainingView
        key={envId}
        env={{ id: envId, name: envName }}
        actionsSlot={rlActions}
      />
    </Box>
  );
}
ReadyTrainingView.propTypes = {
  readyId: PropTypes.string.isRequired,
  stateName: PropTypes.string,
};

// Simulate › RL training: every training run, grouped by environment like Epochs. The
// page and its size live in the URL, so coming back from an environment returns to it.
// shortcut: workspace/runs/ pages by run, so one environment's runs can span pages and
// each page groups only its own rows; group by environment in the backend if that misleads.
export default function RlTrainingPage() {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const readyId = params.get("ready");
  const page = Math.max(1, Number(params.get("page")) || 1);
  const sizeParam = Number(params.get("pageSize"));
  const pageSize = PAGE_SIZES.includes(sizeParam)
    ? sizeParam
    : RL_TRAINING_PAGE_SIZE;
  const runs = useWorkspaceRuns({
    page,
    pageSize,
    enabled: !readyId,
    refetchInterval: ({ state }) => workspaceRunsPollMs(state.data),
  });
  const { data } = runs;

  if (readyId) {
    return (
      <ReadyTrainingView
        readyId={readyId}
        stateName={location.state?.environmentName}
      />
    );
  }

  // One write for both, since a second setParams in the same handler reads stale params.
  const setPage = (next, size = pageSize) =>
    setParams(
      (previous) => {
        const nextParams = new URLSearchParams(previous);
        if (next > 1) nextParams.set("page", String(next));
        else nextParams.delete("page");
        if (size !== RL_TRAINING_PAGE_SIZE)
          nextParams.set("pageSize", String(size));
        else nextParams.delete("pageSize");
        return nextParams;
      },
      { replace: true },
    );

  let body;
  if (runs.isError && !data) {
    body = (
      <ErrorState
        title={RL_TRAINING_COPY.loadError}
        sx={{ height: FRAME_MIN_HEIGHT }}
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
            onClick={() => runs.refetch()}
          >
            {RL_TRAINING_COPY.retry}
          </Button>
        }
      />
    );
  } else if (!data) {
    body = <RlTrainingTableSkeleton />;
  } else if (!data.count) {
    body = (
      <Box sx={{ height: FRAME_MIN_HEIGHT, display: "grid" }}>
        <EmptyState
          icon="solar:tuning-2-linear"
          title={RL_TRAINING_COPY.empty}
          body={RL_TRAINING_COPY.emptyBody}
        />
      </Box>
    );
  } else {
    // 10 is the smallest rows-per-page option: a list no longer fits one page at any size.
    const paged = data.count > RL_TRAINING_PAGE_SIZE;
    body = (
      <>
        <RlTrainingTable groups={data.groups} paged={paged} />
        {paged && (
          <DataTablePagination
            page={page - 1}
            pageSize={pageSize}
            pageSizeOptions={PAGE_SIZES}
            total={data.count}
            disabled={runs.isPlaceholderData}
            onPageChange={(next) => setPage(next + 1)}
            onPageSizeChange={(size) => setPage(1, size)}
          />
        )}
      </>
    );
  }

  return (
    <Box
      data-testid="rl-training-page"
      sx={{ height: "100%", overflow: "auto", px: 3, pt: 2, pb: 3 }}
    >
      <PageHeader
        sx={{ mb: 1.5 }}
        title={RL_TRAINING_COPY.title}
        description={RL_TRAINING_COPY.subtitle}
      />
      {body}
    </Box>
  );
}
