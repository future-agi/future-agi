import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useSnackbar } from "notistack";
import { Alert, Box, Button, CircularProgress, Stack } from "@mui/material";
import { useAgentDefinitionVersions } from "src/api/agent-definition/agent-definition-version";
import {
  agentDetailQueryKey,
  pollWhileChecking,
  toVersion,
  useRetryVersion,
} from "src/api/agents/agentDetail";
import { useFoundCheck } from "src/api/agents/agentConnect";
import { useAgentVersionPreflightLogs } from "src/api/simulate-environments/sandboxLogs";
import {
  LogsDrawer,
  firstErrorOf,
} from "src/sections/simulate/components/logs";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { valuesToUpdate } from "src/sections/simulate/environments/buildDrawer/forms/refusedValues";
import AgentKeysForm from "./AgentKeysForm";
import {
  STEP_LABEL,
  canRetryFailure,
  failureText,
  isReadingFailure,
  isStalled,
} from "src/sections/common/agents/versionLabels";

const KEY_FAILURES = new Set(["credentials_missing", "credentials_rejected"]);

function CredentialsForm({ agentId, rows }) {
  const { enqueueSnackbar } = useSnackbar();
  return (
    <Box data-testid="agent-credentials-form" sx={{ mt: 1.5 }}>
      <AgentKeysForm
        agentId={agentId}
        rows={rows}
        saveLabel="Save credentials"
        savesOn="Paste new values. They are saved to the agent as a new version, which is then checked."
        onSaved={(data) => {
          const label = data?.version?.version_name_display;
          enqueueSnackbar(
            label
              ? `${label} created with these credentials and is being checked`
              : "Credentials saved; the agent is being checked again",
            { variant: "success" },
          );
        }}
      />
    </Box>
  );
}

CredentialsForm.propTypes = {
  agentId: PropTypes.string.isRequired,
  rows: PropTypes.arrayOf(PropTypes.object).isRequired,
};

/**
 * Where the newest version's reading stands, above the tabs: reading, failed
 * with Retry, or waiting for "Check what we found" on an agent connected on
 * its own. Nothing when the newest version is checked and confirmed.
 */
export default function AgentReadingState({ agent }) {
  const { enqueueSnackbar } = useSnackbar();
  const { role } = useAuthContext();
  const canEdit = !!RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role];
  const list = useAgentDefinitionVersions({
    selectedAgentId: agent.id,
    refetchInterval: pollWhileChecking,
  });
  const retry = useRetryVersion(agent.id);
  const foundCheck = useFoundCheck(agent.id);
  const newest = useMemo(() => {
    const first = (list.data?.pages?.[0]?.results ?? []).map(toVersion);
    return first.find((v) => v.check !== "discarded") ?? null;
  }, [list.data]);
  const [logsOpen, setLogsOpen] = useState(false);
  const queryClient = useQueryClient();
  const wasPending = useRef(false);
  const check = newest?.check ?? null;
  const versionId = newest?.id ?? null;
  const isReading = check === "pending";
  const logsQuery = useAgentVersionPreflightLogs(agent?.id, versionId, {
    enabled: Boolean(logsOpen && agent?.id && versionId),
    live: Boolean(isReading && logsOpen),
  });
  const readingLog = logsQuery.data ?? null;
  useEffect(() => {
    if (wasPending.current && check && check !== "pending") {
      queryClient.invalidateQueries({
        queryKey: agentDetailQueryKey(agent.id),
      });
      queryClient.invalidateQueries({
        queryKey: ["agents", "version", agent.id],
      });
      queryClient.invalidateQueries({
        queryKey: ["agents", "stored-agent", agent.id],
      });
    }
    wasPending.current = check === "pending";
  }, [check, agent.id, queryClient]);

  if (!newest) return null;

  const logsButton = versionId ? (
    <Button
      size="small"
      color="inherit"
      onClick={() => setLogsOpen(true)}
      sx={{ flexShrink: 0 }}
    >
      Logs
    </Button>
  ) : null;

  const logsDrawer = versionId ? (
    <LogsDrawer
      open={logsOpen}
      onClose={() => setLogsOpen(false)}
      log={readingLog}
      loading={logsQuery.isLoading}
      error={logsQuery.error}
      onRetry={logsQuery.refetch}
      retrying={Boolean(logsQuery.isFetching)}
      title={readingLog?.title || `Reading ${newest.label}`}
      subtitle={
        isReading ? "Live while reading the agent" : `Version ${newest.label}`
      }
      backLabel="Back to the agent"
      focusLineId={
        newest.check === "failed"
          ? firstErrorOf(readingLog)?.line?.id
          : undefined
      }
      emptyText="No sandbox log recorded for this check yet."
      onDownload={readingLog ? logsQuery.download : undefined}
      onLoadMore={logsQuery.hasMore ? logsQuery.loadMore : undefined}
      loadingMore={Boolean(logsQuery.loadingMore)}
    />
  ) : null;

  const retryLabel =
    newest.check === "failed" && isReadingFailure(newest.checkFailure)
      ? "Retry read"
      : "Retry";

  const retryButton = (
    <Button
      size="small"
      color="inherit"
      disabled={retry.isPending}
      onClick={() =>
        retry.mutate(
          { versionId: newest.id },
          {
            onSuccess: () =>
              enqueueSnackbar(`${newest.label} is being read again`, {
                variant: "info",
              }),
            onError: (e) =>
              enqueueSnackbar(errorMessage(e), { variant: "error" }),
          },
        )
      }
    >
      {retryLabel}
    </Button>
  );

  if (newest.check === "pending" && isStalled(newest)) {
    return (
      <>
        <Alert
          severity="warning"
          data-testid="agent-reading-state"
          sx={{ mb: 1.5 }}
          action={
            <Stack direction="row" spacing={0.5} alignItems="center">
              {logsButton}
              {canEdit ? retryButton : null}
            </Stack>
          }
        >
          {`Checking ${newest.label} is taking longer than it should and may have stopped.`}
        </Alert>
        {logsDrawer}
      </>
    );
  }

  if (newest.check === "pending") {
    return (
      <>
        <Alert
          severity="info"
          icon={<CircularProgress size={14} />}
          data-testid="agent-reading-state"
          sx={{ mb: 1.5 }}
          action={logsButton}
        >
          {`${STEP_LABEL[newest.checkStep] || "Checking"} ${newest.label}`}
          {newest.checkStep === "reading"
            ? ": its tools, prompt and model are read from the code."
            : "."}
        </Alert>
        {logsDrawer}
      </>
    );
  }

  if (newest.check === "failed" && newest.checkFailure) {
    const canRetry = canEdit && canRetryFailure(newest.checkFailure);
    const failure = newest.checkFailure;
    const keyRows =
      canEdit && KEY_FAILURES.has(failure.code)
        ? valuesToUpdate(failure.missing, failure.invalid, failure.files)
        : [];
    return (
      <>
        <Alert
          severity="warning"
          data-testid="agent-reading-state"
          sx={{ mb: 1.5, "& .MuiAlert-message": { flexGrow: 1 } }}
          action={
            <Stack direction="row" spacing={0.5} alignItems="center">
              {logsButton}
              {canRetry ? retryButton : null}
            </Stack>
          }
        >
          {`${
            isReadingFailure(newest.checkFailure)
              ? `Couldn't read ${newest.label}`
              : `Check failed for ${newest.label}`
          }: ${failureText(newest.checkFailure)}`}
          {keyRows.length > 0 && (
            <CredentialsForm agentId={agent.id} rows={keyRows} />
          )}
        </Alert>
        {logsDrawer}
      </>
    );
  }

  if (agent.foundCheck?.required && newest.check === "passed") {
    return (
      <>
        <Alert
          severity="info"
          icon={false}
          data-testid="agent-found-check"
          sx={{ mb: 1.5 }}
          action={
            <Stack direction="row" spacing={0.5} alignItems="center">
              {logsButton}
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={!canEdit || foundCheck.isPending}
                onClick={() =>
                  foundCheck.mutate(undefined, {
                    onSuccess: () =>
                      enqueueSnackbar(
                        "Thanks, the agent can be built from now",
                        {
                          variant: "success",
                        },
                      ),
                    onError: (e) =>
                      enqueueSnackbar(errorMessage(e), { variant: "error" }),
                  })
                }
              >
                Looks right
              </Button>
            </Stack>
          }
        >
          Check the entry, prompt, tools and model on the Definition tab, then
          confirm them to build an environment from this agent.
        </Alert>
        {logsDrawer}
      </>
    );
  }
  return null;
}

AgentReadingState.propTypes = { agent: PropTypes.object.isRequired };
