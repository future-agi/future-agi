import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import PageHeader from "src/components/page-header";
import StatusBadge from "src/components/status-badge";
import ErrorState from "src/components/error-state";
import { paths } from "src/routes/paths";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import SectionCard from "../../components/SectionCard";
import CancelBuildControl from "../../buildEnvironment/building/CancelBuildControl";

// The progress previously shown inside Use with my agent. The job's own URL now
// owns it, so closing the drawer or reloading cannot lose an already-requested run.
const STEPS = [
  "Reading your agent",
  "Mapping arguments and checking them on every case",
  "Starting the run",
];
const STEP_OF_STATE = { received: 0, queued: 0, provisioning: 0, running: 1 };
const ENDED = new Set(["failed", "canceled", "completed"]);

export default function PreparingRun({ jobId, job, error, onRefresh }) {
  const navigate = useNavigate();
  const metadata = job?.job?.metadata;
  const result = metadata?.adaptation_result;
  const state = job?.status?.state || job?.status?.stage;
  const run = result?.run;
  const compositionId = result?.composition_id;
  const executionPath =
    compositionId && run?.run_test_id && run?.test_execution_id
      ? paths.dashboard.simulate.environments.execution(
          compositionId,
          run.run_test_id,
          run.test_execution_id,
        )
      : null;
  const canceled = state === "canceled";
  const failure =
    state === "failed"
      ? job?.status?.failure?.message || "Preparing your run failed."
      : result?.compose
        ? result.compose.message ||
          "No environment could be made for this agent."
        : result?.run_failure
          ? result.run_failure.message ||
            result.run_failure.code ||
            "The run could not start."
          : null;
  const stopping =
    Boolean(job?.status?.cancel_requested_at) && !ENDED.has(state);
  const current = STEP_OF_STATE[state] ?? (state === "completed" ? 2 : 0);
  const waitingForRun = state === "completed" && !executionPath && !failure;
  const [waitExpired, setWaitExpired] = useState(false);
  useEffect(() => {
    if (executionPath) navigate(executionPath, { replace: true });
  }, [executionPath, navigate]);
  useEffect(() => {
    if (!waitingForRun) return undefined;
    // A slow dispatch is still the original run, not permission to create another.
    const timer = setTimeout(() => setWaitExpired(true), 30000);
    return () => clearTimeout(timer);
  }, [waitingForRun]);

  return (
    <Box sx={{ p: 3, height: "100%", overflowY: "auto" }}>
      <PageHeader
        title={metadata?.name || "Preparing your run"}
        badge={
          <StatusBadge
            status={canceled ? "cancelled" : failure ? "failed" : "running"}
            label={
              canceled
                ? "Cancelled"
                : failure
                  ? "Failed"
                  : stopping
                    ? "Cancelling"
                    : "Preparing"
            }
          />
        }
        description="Your agent is being adapted before the scenarios run."
        back={
          <IconButton
            size="small"
            aria-label="Back to environments"
            onClick={() => navigate(paths.dashboard.simulate.environments.root)}
          >
            <Iconify icon="solar:alt-arrow-left-linear" width={16} />
          </IconButton>
        }
        actions={
          <CancelBuildControl
            envId={jobId}
            preparingRun
            building={!ENDED.has(state) && !stopping}
          />
        }
      />
      {error && (
        <ErrorState
          title="Couldn't refresh run preparation"
          detail={errorMessage(error)}
          onRetry={onRefresh}
          sx={{ mb: 2 }}
        />
      )}
      {canceled ? (
        <Alert severity="info">
          Run preparation was cancelled. No scenarios were started.
        </Alert>
      ) : failure ? (
        <ErrorState
          title={
            compositionId ? "Your run couldn't start" : "Run preparation failed"
          }
          detail={failure}
        />
      ) : (
        <SectionCard title="Preparing your run">
          <Stack
            spacing={1.5}
            sx={{ p: 2 }}
            role="status"
            aria-label="Preparing your run"
            aria-live="polite"
          >
            {STEPS.map((label, index) => (
              <Stack
                key={label}
                direction="row"
                spacing={1}
                alignItems="center"
              >
                <Iconify
                  icon={
                    index < current
                      ? "solar:check-circle-linear"
                      : index === current
                        ? "solar:refresh-circle-linear"
                        : "solar:record-circle-linear"
                  }
                  width={16}
                  sx={{
                    color:
                      index < current ? "status.success.fg" : "text.tertiary",
                  }}
                />
                <Typography
                  aria-current={index === current ? "step" : undefined}
                  sx={{
                    typography: "s1",
                    color:
                      index === current ? "text.primary" : "text.secondary",
                  }}
                >
                  {label}
                </Typography>
              </Stack>
            ))}
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {stopping
                ? "Cancelling preparation…"
                : "The scenarios will start automatically. You can leave this page and return using this link."}
            </Typography>
          </Stack>
        </SectionCard>
      )}
      {waitingForRun && waitExpired && (
        <Alert severity="info" sx={{ mt: 2 }}>
          Run status is not confirmed yet. Still checking the original run.
        </Alert>
      )}
      {failure && compositionId && (
        <Button
          variant="outlined"
          color="inherit"
          size="small"
          sx={{ mt: 2 }}
          onClick={() =>
            navigate(
              paths.dashboard.simulate.environments.detail(compositionId),
            )
          }
        >
          Open environment
        </Button>
      )}
    </Box>
  );
}

PreparingRun.propTypes = {
  jobId: PropTypes.string.isRequired,
  job: PropTypes.object.isRequired,
  error: PropTypes.object,
  onRefresh: PropTypes.func.isRequired,
};
