import { useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { Box, Button, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";

import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import type { AgentFixRunDetailApi } from "src/generated/api-contracts/api.schemas";
import { paths } from "src/routes/paths";
import {
  fixErrorOf,
  useRecheckFixRun,
} from "src/api/simulate-environments/fixRuns";

import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace.constants";

import { formatCredits, isStaleForShip } from "./fixRunView";

function versionTag(
  version:
    | {
        label?: string | null;
        version_number?: number | null;
      }
    | null
    | undefined,
  fallback: string,
): string {
  if (version?.label) return version.label;
  if (version?.version_number != null) return `v${version.version_number}`;
  return fallback;
}

export default function StaleRecheckBanner({
  fix,
}: {
  fix: AgentFixRunDetailApi;
}) {
  const navigate = useNavigate();
  const location = useLocation();
  const { canRun } = useSimulationAccess();
  const recheck = useRecheckFixRun(fix);
  const [confirming, setConfirming] = useState(false);

  if (!isStaleForShip(fix)) return null;

  const baseAgent =
    fix.agent?.version_number != null
      ? `agent v${fix.agent.version_number}`
      : "an earlier agent version";
  const currentLabel = versionTag(fix.current_agent_version, "a newer version");
  const currentAgent =
    fix.current_agent_version?.label ||
    fix.current_agent_version?.version_number != null
      ? `agent ${currentLabel}`
      : "a newer agent version";
  const preview = fix.recheck_preview;

  const previewLine = preview
    ? preview.reuses_baseline
      ? `Reuses ${preview.baseline_run_number != null ? `Run ${preview.baseline_run_number}` : "the latest run"} on ${currentAgent} as baseline across ${preview.scenario_count} ${preview.scenario_count === 1 ? "scenario" : "scenarios"} (est. up to ${formatCredits(preview.estimated_credits)}).`
      : `Runs ${currentAgent} baseline and the rebased change (2 steps) across ${preview.scenario_count} ${preview.scenario_count === 1 ? "scenario" : "scenarios"} (est. up to ${formatCredits(preview.estimated_credits)}).`
    : `Rebases the saved change onto ${currentAgent} and checks it on the same scenarios.`;

  const handleConfirm = () => {
    recheck.mutate(
      { notifyMe: false },
      {
        onSuccess: (next) => {
          setConfirming(false);
          navigate(
            paths.dashboard.simulate.environments.improvement(
              fix.environment_id,
              next.id,
            ),
            location.state ? { state: location.state } : undefined,
          );
        },
        onError: (err) => {
          setConfirming(false);
          enqueueSnackbar(
            fixErrorOf(err).message || "Could not start the re-check",
            { variant: "error" },
          );
        },
      },
    );
  };

  return (
    <>
      <Box
        data-testid="stale-recheck-banner"
        sx={{
          mb: 2,
          p: 2,
          border: "1px solid",
          borderColor: "status.warning.border",
          borderRadius: "8px",
          bgcolor: "background.paper",
        }}
      >
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "flex-start", sm: "center" }}
          justifyContent="space-between"
          spacing={2}
        >
          <Stack
            direction="row"
            spacing={1.25}
            alignItems="flex-start"
            minWidth={0}
          >
            <Iconify
              icon="solar:danger-triangle-linear"
              width={18}
              sx={{ color: "status.warning.fg", flexShrink: 0, mt: 0.25 }}
            />
            <Box minWidth={0}>
              <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                Agent moved on
              </Typography>
              <Typography
                sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
              >
                {`This change was verified on ${baseAgent}, and the environment now runs ${currentAgent}. Re-check the change on ${currentAgent} before shipping.`}
              </Typography>
              <Typography
                data-testid="recheck-preview-summary"
                sx={{
                  typography: "s3",
                  color: "text.subtitle",
                  mt: 0.5,
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {previewLine}
              </Typography>
            </Box>
          </Stack>
          <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={!canRun || recheck.isPending}
              startIcon={<Iconify icon="solar:refresh-linear" width={16} />}
              onClick={() => setConfirming(true)}
              sx={{ flexShrink: 0 }}
            >
              Re-check the change
            </Button>
          </ViewerLock>
        </Stack>
      </Box>
      <ConfirmDialog
        open={confirming}
        onClose={() => !recheck.isPending && setConfirming(false)}
        title={`Re-check change on ${currentAgent}?`}
        content={
          <Stack spacing={1}>
            <Typography sx={{ typography: "s2" }}>
              {`Future AGI will apply the saved change onto ${currentAgent} and check it against the same target, held-back, and must-pass scenarios.`}
            </Typography>
            <Typography
              sx={{
                typography: "s2",
                color: "text.secondary",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {previewLine}
            </Typography>
          </Stack>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={recheck.isPending}
            onClick={handleConfirm}
          >
            {recheck.isPending ? "Starting..." : "Re-check the change"}
          </Button>
        }
      />
    </>
  );
}
