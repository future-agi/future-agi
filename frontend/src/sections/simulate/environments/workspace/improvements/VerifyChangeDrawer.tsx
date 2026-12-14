import { useEffect, useId, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";

import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import { paths } from "src/routes/paths";
import { useCodingAgentAttemptsEnabled } from "src/api/simulate-environments/codingAgent";
import { fixErrorOf } from "src/api/simulate-environments/fixRuns";
import { listHarnessEnvironments } from "src/api/simulate-environments/harnessEnvironments";
import {
  useStartVerifyChange,
  useVerifyOptions,
} from "src/api/simulate-environments/verifyChange";
import type {
  AgentFixVerifyAgentVersionApi,
  AgentFixVerifyBaselineRunApi,
} from "src/generated/api-contracts/api.schemas";

import SideDrawer from "../../components/SideDrawer";
import useCopyForCodingAgent from "./useCopyForCodingAgent";

const ENV_LIST_LIMIT = 100;
const num = { fontVariantNumeric: "tabular-nums" };

interface ReadyEnvironmentOption {
  id: string;
  name: string;
  status?: string;
}

function versionOptionLabel(version: AgentFixVerifyAgentVersionApi): string {
  const parts = [
    version.label,
    version.is_default ? "in use" : null,
    version.ref,
  ].filter(Boolean);
  return parts.join(" · ");
}

function baselineOptionLabel(run: AgentFixVerifyBaselineRunApi): string {
  const runName = run.number != null ? `Run ${run.number}` : "Run";
  return [runName, run.agent_version_label].filter(Boolean).join(" · ");
}

function countsSummary(counts: {
  total: number;
  held_back: number;
  must_pass: number;
}): string {
  const scenarioWord = counts.total === 1 ? "scenario" : "scenarios";
  return `${counts.total} ${scenarioWord} · ${counts.held_back} held back · ${counts.must_pass} must-pass`;
}

export interface VerifyChangeDrawerProps {
  open: boolean;
  onClose: () => void;
  // When opened from an environment's Epochs tab, the environment is fixed.
  // When opened from the workspace Epochs page, the user picks an environment first.
  envId?: string;
  initialEnvId?: string;
  initialRunId?: string | null;
  backTo?: string;
}

export default function VerifyChangeDrawer({
  open,
  onClose,
  envId,
  initialEnvId,
  initialRunId,
  backTo,
}: VerifyChangeDrawerProps) {
  const titleId = useId();
  const navigate = useNavigate();
  const codingAgentOn = useCodingAgentAttemptsEnabled();

  const needsEnvPicker = !envId;
  const [pickedEnvId, setPickedEnvId] = useState(initialEnvId ?? "");
  const [selectedRunId, setSelectedRunId] = useState<string | null>(
    initialRunId ?? null,
  );
  const [selectedVersionId, setSelectedVersionId] = useState<string>("");

  const envsQuery = useQuery({
    queryKey: ["verify-change-environments"],
    queryFn: () => listHarnessEnvironments({ page: 1, limit: ENV_LIST_LIMIT }),
    select: (data: { results?: ReadyEnvironmentOption[] }) =>
      (data?.results ?? []).filter(
        (one) => one.status === "completed" || one.status === "ready",
      ),
    enabled: open && needsEnvPicker,
    meta: { errorHandled: true },
  });

  const readyEnvs = useMemo(() => envsQuery.data ?? [], [envsQuery.data]);
  const activeEnvId = envId || pickedEnvId || readyEnvs[0]?.id || "";

  // Reset selections when opening or switching environment.
  useEffect(() => {
    if (!open) return;
    if (needsEnvPicker && initialEnvId) {
      setPickedEnvId(initialEnvId);
    }
    setSelectedRunId(initialRunId ?? null);
    setSelectedVersionId("");
  }, [open, needsEnvPicker, initialEnvId, initialRunId]);

  const optionsQuery = useVerifyOptions(activeEnvId, selectedRunId, {
    enabled: open && Boolean(activeEnvId),
  });
  const options = optionsQuery.data;

  const effectiveRunId =
    selectedRunId ??
    options?.selected_run_id ??
    options?.baseline_runs?.[0]?.id ??
    null;

  const activeBaseline = useMemo(
    () =>
      (options?.baseline_runs ?? []).find((r) => r.id === effectiveRunId) ??
      null,
    [options?.baseline_runs, effectiveRunId],
  );

  // Pick a default version different from the baseline run's version when available.
  useEffect(() => {
    if (!options?.agent_versions?.length) return;
    const stillValid = options.agent_versions.some(
      (v) => v.id === selectedVersionId,
    );
    if (stillValid) return;
    const baselineVersionId = activeBaseline?.agent_version_id;
    const candidate =
      options.agent_versions.find((v) => v.id !== baselineVersionId) ??
      options.agent_versions[0];
    setSelectedVersionId(candidate?.id ?? "");
  }, [options?.agent_versions, activeBaseline, selectedVersionId]);

  const submit = useStartVerifyChange(activeEnvId);
  const copyBrief = useCopyForCodingAgent(effectiveRunId);

  const sameAsBaseline =
    Boolean(selectedVersionId) &&
    Boolean(activeBaseline?.agent_version_id) &&
    selectedVersionId === activeBaseline?.agent_version_id;

  const submitError = submit.error
    ? fixErrorOf(submit.error).message || "Could not start verification."
    : null;

  const canVerify =
    Boolean(activeEnvId) &&
    Boolean(effectiveRunId) &&
    Boolean(selectedVersionId) &&
    !options?.blocked &&
    !sameAsBaseline &&
    !optionsQuery.isLoading &&
    !submit.isPending;

  const handleVerify = async () => {
    if (!canVerify || !effectiveRunId) return;
    try {
      const created = await submit.mutateAsync({
        source_run_id: effectiveRunId,
        agent_version_id: selectedVersionId,
        // On by default; the epoch's own header turns it off.
        notify_me: true,
      });
      onClose();
      if (created?.id) {
        navigate(
          paths.dashboard.simulate.environments.improvement(
            created.environment_id || activeEnvId,
            created.id,
          ),
          backTo ? { state: { backTo } } : undefined,
        );
      }
    } catch {
      // Rendered inline via submitError.
    }
  };

  const versions = options?.agent_versions ?? [];
  const baselines = options?.baseline_runs ?? [];
  const counts = options?.counts ?? null;
  const attempts = options?.attempts;

  return (
    <SideDrawer
      open={open}
      onClose={submit.isPending ? undefined : onClose}
      width={{ xs: "100%", sm: 480 }}
    >
      <Stack
        role="dialog"
        aria-labelledby={titleId}
        data-testid="verify-change-drawer"
        sx={{ height: "100%", minHeight: 0 }}
      >
        <Box
          sx={{
            px: 2.5,
            py: 2,
            pr: 6,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography id={titleId} sx={{ typography: "m1", fontWeight: 600 }}>
            Verify a change
          </Typography>
          <Typography
            sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
          >
            Run the environment on a new version and see each scenario against a
            baseline.
          </Typography>
        </Box>

        <Stack
          spacing={2}
          sx={{ px: 2.5, py: 2, flex: 1, minHeight: 0, overflowY: "auto" }}
        >
          {needsEnvPicker && (
            <Box>
              <Typography sx={{ typography: "s1", fontWeight: 500, mb: 0.75 }}>
                Environment
              </Typography>
              {envsQuery.isLoading ? (
                <ContentSkeleton variant="rows" rows={1} />
              ) : envsQuery.isError ? (
                <ErrorState
                  title="Could not load environments"
                  onRetry={() => envsQuery.refetch()}
                />
              ) : readyEnvs.length === 0 ? (
                <Alert severity="info" data-testid="verify-no-environments">
                  No ready environment is available yet. Build and run an
                  environment first.
                </Alert>
              ) : (
                <TextField
                  select
                  fullWidth
                  size="small"
                  value={activeEnvId}
                  onChange={(e) => {
                    setPickedEnvId(e.target.value);
                    setSelectedRunId(null);
                    setSelectedVersionId("");
                    submit.reset();
                  }}
                  SelectProps={{
                    SelectDisplayProps: { "aria-label": "Environment" },
                  }}
                >
                  {readyEnvs.map((one) => (
                    <MenuItem
                      key={one.id}
                      value={one.id}
                      sx={{ typography: "s1" }}
                    >
                      {one.name}
                    </MenuItem>
                  ))}
                </TextField>
              )}
            </Box>
          )}

          {activeEnvId && optionsQuery.isLoading && (
            <ContentSkeleton variant="rows" rows={3} />
          )}

          {activeEnvId && optionsQuery.isError && (
            <ErrorState
              title="Could not load verification options"
              detail={
                fixErrorOf(optionsQuery.error).message || "Reload or try again."
              }
              onRetry={() => optionsQuery.refetch()}
            />
          )}

          {activeEnvId && options && (
            <>
              <Box>
                <Typography
                  sx={{ typography: "s1", fontWeight: 500, mb: 0.75 }}
                >
                  Version to check
                </Typography>
                <TextField
                  select
                  fullWidth
                  size="small"
                  value={selectedVersionId}
                  disabled={versions.length === 0}
                  onChange={(e) => {
                    setSelectedVersionId(e.target.value);
                    submit.reset();
                  }}
                  SelectProps={{
                    displayEmpty: true,
                    SelectDisplayProps: { "aria-label": "Version to check" },
                  }}
                >
                  {versions.length === 0 ? (
                    <MenuItem value="" disabled sx={{ typography: "s1" }}>
                      No versions available
                    </MenuItem>
                  ) : (
                    versions.map((v) => (
                      <MenuItem
                        key={v.id}
                        value={v.id}
                        sx={{ typography: "s1" }}
                      >
                        {versionOptionLabel(v)}
                      </MenuItem>
                    ))
                  )}
                </TextField>
              </Box>

              <Box>
                <Typography
                  sx={{ typography: "s1", fontWeight: 500, mb: 0.75 }}
                >
                  Compared with
                </Typography>
                <TextField
                  select
                  fullWidth
                  size="small"
                  value={effectiveRunId ?? ""}
                  disabled={baselines.length === 0}
                  onChange={(e) => {
                    setSelectedRunId(e.target.value || null);
                    submit.reset();
                  }}
                  SelectProps={{
                    displayEmpty: true,
                    SelectDisplayProps: { "aria-label": "Compared with" },
                  }}
                >
                  {baselines.length === 0 ? (
                    <MenuItem value="" disabled sx={{ typography: "s1" }}>
                      No finished runs yet
                    </MenuItem>
                  ) : (
                    baselines.map((run) => (
                      <MenuItem
                        key={run.id}
                        value={run.id}
                        sx={{ typography: "s1" }}
                      >
                        {baselineOptionLabel(run)}
                      </MenuItem>
                    ))
                  )}
                </TextField>
              </Box>

              <Box
                data-testid="verify-summary-sheet"
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1,
                  overflow: "hidden",
                }}
              >
                {counts && (
                  <Stack
                    direction="row"
                    spacing={2}
                    alignItems="baseline"
                    sx={{
                      px: 1.5,
                      py: 1.25,
                      borderBottom: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Typography
                      sx={{
                        typography: "s1",
                        color: "text.secondary",
                        width: 88,
                        flexShrink: 0,
                      }}
                    >
                      What runs
                    </Typography>
                    <Typography sx={{ typography: "s1" }}>
                      {countsSummary(counts)}
                    </Typography>
                  </Stack>
                )}
                <Stack
                  direction="row"
                  spacing={2}
                  alignItems="baseline"
                  sx={{ px: 1.5, py: 1.25 }}
                >
                  <Typography
                    sx={{
                      typography: "s1",
                      color: "text.secondary",
                      width: 88,
                      flexShrink: 0,
                    }}
                  >
                    Cost
                  </Typography>
                  <Box minWidth={0}>
                    <Typography sx={{ typography: "s1" }}>
                      Charged like a run
                    </Typography>
                    {attempts && attempts.used > 0 && (
                      <Typography
                        sx={{
                          typography: "s3",
                          color: "text.tertiary",
                          mt: 0.25,
                          ...num,
                        }}
                      >
                        {`${attempts.used} of ${attempts.max} candidates used on this baseline`}
                      </Typography>
                    )}
                  </Box>
                </Stack>
              </Box>

              {sameAsBaseline && !options.blocked && (
                <Alert severity="info" data-testid="verify-same-version">
                  Pick a version different from the baseline run&apos;s version.
                </Alert>
              )}

              {options.blocked && (
                <Alert severity="warning" data-testid="verify-blocked">
                  {options.blocked.message}
                </Alert>
              )}

              {submitError && (
                <Alert severity="error" data-testid="verify-error">
                  {submitError}
                </Alert>
              )}
            </>
          )}
        </Stack>

        <Stack
          spacing={1.25}
          sx={{
            px: 2.5,
            py: 2,
            borderTop: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <LoadingButton
            fullWidth
            size="medium"
            variant="contained"
            color="primary"
            disabled={!canVerify}
            loading={submit.isPending}
            onClick={handleVerify}
            data-testid="verify-submit"
          >
            Verify
          </LoadingButton>
          {codingAgentOn && effectiveRunId && (
            <Typography
              align="center"
              sx={{ typography: "s3", color: "text.secondary" }}
            >
              Or let your coding agent send versions:{" "}
              <Link
                component="button"
                type="button"
                underline="hover"
                disabled={copyBrief.busy}
                onClick={copyBrief.copy}
                sx={{ typography: "s3", fontWeight: 600 }}
                data-testid="verify-copy-brief"
              >
                {copyBrief.copied ? "Copied" : "Copy brief"}
              </Link>
            </Typography>
          )}
        </Stack>
      </Stack>
    </SideDrawer>
  );
}
