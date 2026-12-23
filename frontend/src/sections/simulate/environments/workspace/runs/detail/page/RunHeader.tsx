import type { ComponentType, ReactNode } from "react";
import { alpha } from "@mui/material/styles";
import {
  Alert,
  Box,
  IconButton,
  Link,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import type {
  RunCostSummaryApi,
  SimulateRunV3LiveWebMetricsApi,
} from "src/generated/api-contracts/api.schemas";
import AgentDiffersTag from "../../../run/AgentDiffersTag";
import { runColorValue, waitingCapacityLabel } from "../../runs.constants";
import { stopTipOf } from "../../runStop";
import StatusChip from "../../StatusChip";
import StopRunControlJs from "../../StopRunControl";
import ReliabilityHeadline from "../ReliabilityHeadline";
import LiveWebMetricsStrip from "./LiveWebMetricsStrip";
import RunCostButton from "./RunCostButton";
import RunHeaderSubLine from "./RunHeaderSubLine";
import type { RunIdentity, RunPageEnv, RunStats } from "./runPage.types";

// Its `runStatus = null` default reads as the type `null` from here.
const StopRunControl = StopRunControlJs as unknown as ComponentType<{
  executionId: string;
  stoppable: boolean;
  runStatus?: string;
  liveViewEnabled: boolean;
  label: string;
}>;

interface RunHeaderProps {
  env: RunPageEnv;
  executionId: string;
  identity: RunIdentity | null;
  stats: RunStats;
  live: boolean;
  // Holds placeholders until the run's first summary arrives.
  runPending: boolean;
  liveViewAllowed: boolean;
  liveWebMetrics?: SimulateRunV3LiveWebMetricsApi | null;
  // Null when this run shows no cost.
  cost: RunCostSummaryApi | null;
  onOpenCost: () => void;
  onBack: () => void;
  actions: ReactNode;
}

/** The run's title, status and buttons, without the live run's results header. */
export default function RunHeader({
  env,
  executionId,
  identity,
  stats,
  live,
  runPending,
  liveViewAllowed,
  liveWebMetrics,
  cost,
  onOpenCost,
  onBack,
  actions,
}: RunHeaderProps) {
  const status = identity?.runState;
  const fixRun = identity?.fixRun ?? null;

  return (
    /* A narrow header wraps its buttons under the title, never over it. */
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      useFlexGap
      columnGap={2}
      rowGap={1}
      data-testid="run-detail-header"
      sx={{
        px: 3,
        py: 1.25,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      {/* Keep the Back button paired with a shrinkable title/status group so narrow headers wrap actions underneath without stranding Back or overflowing. */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        data-testid="run-detail-header-identity"
        sx={{ flex: "1 1 320px", minWidth: 0 }}
      >
        <IconButton
          size="small"
          onClick={onBack}
          aria-label="Back"
          sx={{ flexShrink: 0 }}
        >
          <Iconify
            icon="solar:alt-arrow-left-linear"
            width={16}
            sx={{ color: "text.subtitle" }}
          />
        </IconButton>

        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Stack
            direction="row"
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
            columnGap={1}
            rowGap={0.5}
            sx={{ minWidth: 0 }}
          >
            {identity && !fixRun && identity.ordinal != null && (
              <Box
                sx={{
                  width: 24,
                  height: 24,
                  borderRadius: "4px",
                  flexShrink: 0,
                  display: "grid",
                  placeItems: "center",
                  typography: "s3",
                  fontWeight: 600,
                  color: identity.color,
                  bgcolor: (theme) =>
                    alpha(runColorValue(theme, identity.ordinal), 0.12),
                }}
              >
                {identity.letter}
              </Box>
            )}
            {runPending ? (
              <Skeleton
                variant="rounded"
                width={72}
                height={18}
                data-testid="run-title-skeleton"
              />
            ) : (
              <Typography noWrap sx={{ typography: "m1", fontWeight: 600 }}>
                {fixRun ? (
                  <>
                    {`Check run ${fixRun.label} for `}
                    <Link
                      component={RouterLink}
                      href={paths.dashboard.simulate.environments.improvement(
                        env.id,
                        fixRun.id,
                      )}
                      color="inherit"
                      underline="always"
                    >
                      this Epoch
                    </Link>
                  </>
                ) : (
                  runTitleOf(identity)
                )}
              </Typography>
            )}
            {identity?.agentDiffers && (
              <AgentDiffersTag
                agentVersion={identity.pinnedAgentVersion}
                environmentVersion={identity.environmentVersion}
              />
            )}
            {status && (
              <StatusChip
                status={status}
                label={waitingCapacityLabel(status, identity?.capacityQueue)}
                tip={stopTipOf(identity?.stop)}
              />
            )}
            <ReliabilityHeadline
              executionId={executionId}
              enabled={!!identity && !live}
            />
            <LiveWebMetricsStrip metrics={liveWebMetrics} />
            {cost && <RunCostButton cost={cost} onOpen={onOpenCost} />}
            {!fixRun && (
              <StopRunControl
                executionId={executionId}
                stoppable={!!identity?.stoppable}
                runStatus={identity?.status}
                liveViewEnabled={liveViewAllowed}
                label="Stop simulation"
              />
            )}
          </Stack>
          <RunHeaderSubLine
            env={env}
            identity={identity}
            stats={stats}
            runPending={runPending}
          />
          {identity?.buildNotice && (
            <Alert
              severity="warning"
              sx={{ mt: 1 }}
              data-testid="run-build-notice"
            >
              {identity.buildNotice}
            </Alert>
          )}
        </Box>
      </Stack>

      {/* The actions wrap as one group, under the title when they don't fit beside it. */}
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        useFlexGap
        gap={2}
        data-testid="run-detail-header-actions"
        sx={{ flexShrink: 0 }}
      >
        {actions}
      </Stack>
    </Stack>
  );
}

function runTitleOf(identity: RunIdentity | null): string {
  if (!identity) return "Run";
  if (identity.ordinal != null) return `Run ${identity.ordinal}`;
  if (identity.runNumber != null) return `Run #${identity.runNumber}`;
  return identity.name || "Simulation Run";
}
