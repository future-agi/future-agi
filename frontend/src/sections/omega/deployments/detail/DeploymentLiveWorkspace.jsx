import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Link from "@mui/material/Link";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import { useQueryClient } from "@tanstack/react-query";
import { useSnackbar } from "notistack";
import { Link as RouterLink } from "react-router-dom";

import { buildObserveLink } from "src/sections/omega/shared/observeLinks";
import { isReauthNeeded } from "src/sections/omega/shared/omegaStates";
import { replayBlockProps } from "src/utils/replay-block";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";
import {
  formatTraceLatency,
  formatTraceTimestamp,
  isObserveTracesSupported,
  useDeploymentObserveTraces,
} from "../api/observeTracesApi";
import { deploymentKeys, newIdempotencyKey, useScope } from "../api/queries";
import { useSecrets } from "../secrets/useSecrets";
import ObserveCard from "../components/ObserveCard";
import ScalingControlsSection from "../components/ScalingControlsSection";
import DeploymentSettingsSections from "./settings/DeploymentSettingsSections";
import { ConfirmDangerDialog } from "./settings/SettingsPrimitives";
import { deploymentPath } from "../lib/links";
import { TRACING, tracingStateOf } from "../lib/observeState";
import { isHostOnly } from "../lib/reach";
import {
  cannotBeAsked,
  doesNotKnowQuestion,
  holdsConversations,
  lowerMaximumQuestion,
} from "../lib/lowerMaximum";
import {
  normalizeScaling,
  planMaxReplicasFor,
  readScaleContract,
  replicaCapOf,
  saysReplicaLimit,
} from "../lib/scalingTracing";
import { useDeploymentPlan } from "../lib/useDeploymentPlan";
import {
  SCALE_CONFLICT_COPY,
  isConflict,
  isRetryable,
} from "./actions/actionCopy";
import TracingCard from "./TracingCard";

const MONO = '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

/**
 * The traces of this deployment's runs, read from its own Observe project.
 * With no project linked there is nothing to read, so the pane says why.
 */
export function DeploymentTracesPane({ deployment }) {
  const { state, projectId } = tracingStateOf(deployment);
  const observeSupported = isObserveTracesSupported();
  const tracesQuery = useDeploymentObserveTraces({
    projectId,
    deploymentId: deployment.id,
    enabled: Boolean(projectId),
  });
  const tracesUnavailable =
    !observeSupported || tracesQuery.data?.supported === false;
  const traces = tracesQuery.data?.traces ?? [];

  if (!projectId) {
    return (
      <Box
        data-testid="deployment-traces-pane"
        sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
      >
        {state === TRACING.UNKNOWN ? (
          <Typography typography="s2" color="text.secondary">
            This server does not trace deployments.
          </Typography>
        ) : (
          <>
            <ObserveCard deployment={deployment} />
            <TracingCard deployment={deployment} />
          </>
        )}
      </Box>
    );
  }

  return (
    <Box
      data-testid="deployment-traces-pane"
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      <ObserveCard deployment={deployment} />

      {tracesQuery.isError && !tracesUnavailable && (
        <Alert
          severity="error"
          data-testid="traces-error-alert"
          action={
            <Button
              size="small"
              color="inherit"
              disabled={tracesQuery.isFetching}
              onClick={() => tracesQuery.refetch()}
              data-testid="traces-retry"
            >
              Try again
            </Button>
          }
        >
          {tracesQuery.error?.message || "Could not load Observe traces for this deployment."}
        </Alert>
      )}

      {/* Traces table */}
      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1.5,
          overflowX: "auto",
          bgcolor: "background.paper",
        }}
      >
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Timestamp</TableCell>
              <TableCell>Status</TableCell>
              <TableCell>Revision</TableCell>
              <TableCell>Latency</TableCell>
              <TableCell>Trace</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {tracesUnavailable ? (
              <TableRow data-testid="traces-unsupported-state">
                <TableCell colSpan={5} sx={{ py: 3, textAlign: "center", color: "text.secondary" }}>
                  Live trace rows could not be loaded here — use Open in Observe to inspect runs.
                </TableCell>
              </TableRow>
            ) : tracesQuery.isLoading ? (
              <TableRow data-testid="traces-loading-state">
                <TableCell colSpan={5} sx={{ py: 3, textAlign: "center", color: "text.secondary" }}>
                  Loading Observe traces…
                </TableCell>
              </TableRow>
            ) : tracesQuery.isError && traces.length === 0 ? (
              // Not "none": nobody has answered how many there are.
              <TableRow data-testid="traces-unknown-state">
                <TableCell colSpan={5} sx={{ py: 3, textAlign: "center", color: "text.secondary" }}>
                  The traces of this agent could not be read.
                </TableCell>
              </TableRow>
            ) : traces.length === 0 ? (
              <TableRow data-testid="traces-empty-state">
                <TableCell colSpan={5} sx={{ py: 3, textAlign: "center", color: "text.secondary" }}>
                  No invocations recorded yet — call the agent to record one.
                </TableCell>
              </TableRow>
            ) : (
              traces.map((trace, idx) => {
                const traceHref = buildObserveLink({
                  projectId,
                  deploymentId: deployment.id,
                  deploymentName: deployment.name,
                  ...(trace.traceId ? { traceId: trace.traceId } : {}),
                  ...(trace.revision ? { revision: trace.revision } : {}),
                  returnTo: deploymentPath(deployment.id, "runs"),
                });
                return (
                  <TableRow
                    key={trace.traceId || `trace-${idx}`}
                    data-testid={`trace-row-${idx}`}
                    hover
                  >
                    <TableCell sx={{ fontFamily: MONO, fontSize: 11, whiteSpace: "nowrap" }}>
                      {formatTraceTimestamp(trace.timestamp)}
                    </TableCell>
                    <TableCell>
                      <Chip
                        size="small"
                        variant="outlined"
                        color={trace.statusColor}
                        label={trace.statusLabel}
                        data-testid={`trace-status-${idx}`}
                      />
                    </TableCell>
                    <TableCell
                      sx={{ fontFamily: MONO, fontSize: 11 }}
                      data-testid={`trace-revision-${idx}`}
                    >
                      {trace.revision ?? "—"}
                    </TableCell>
                    <TableCell
                      sx={{
                        fontFamily: MONO,
                        fontSize: 11,
                        fontVariantNumeric: "tabular-nums",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {formatTraceLatency(trace.latencyMs)}
                    </TableCell>
                    <TableCell sx={{ fontFamily: MONO, fontSize: 11 }}>
                      {traceHref ? (
                        <Link
                          component={RouterLink}
                          to={traceHref}
                          underline="hover"
                          data-testid={`trace-row-link-${idx}`}
                        >
                          {trace.label}
                        </Link>
                      ) : (
                        trace.label
                      )}
                    </TableCell>
                  </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
      </Box>
    </Box>
  );
}

DeploymentTracesPane.propTypes = {
  deployment: PropTypes.object.isRequired,
};

/** The question of a server that does not know it: nothing was counted. */
const UNCOUNTED = Object.freeze({
  status: 409,
  code: "replicas_hold_conversations",
});

const isRefusedNumber = (error) =>
  error?.status === 400 && error.code === "validation";

export function DeploymentEnvSecretsPane({ deployment, plan }) {
  const api = useDeploymentsApi();
  const queryClient = useQueryClient();
  const { enqueueSnackbar } = useSnackbar();
  const scope = useScope();
  const workspacePlan = useDeploymentPlan(
    plan || deployment?.plan || deployment?.planTier,
  );

  const [refreshedDeployment, setRefreshedDeployment] = useState(null);
  useEffect(() => {
    setRefreshedDeployment(null);
  }, [deployment]);
  const effectiveDeployment = refreshedDeployment ?? deployment;

  // By value: the page reads the deployment again every few seconds, and what
  // somebody has typed stays until the saved numbers themselves change.
  const { min, max, generation } = readScaleContract(effectiveDeployment) ?? {};
  const scaleContract = useMemo(
    () => (generation === undefined ? null : { min, max, generation }),
    [min, max, generation],
  );
  const savedScaling = useMemo(
    () => normalizeScaling(scaleContract ?? {}),
    [scaleContract],
  );

  // A server that says whose limit it is names exactly what it takes for this
  // deployment: nothing above it can be saved. An older one can mean another
  // number than it takes, and the plan the page reads can be another one than
  // the server counts with, so there the server decides when the change is sent.
  const { limits } = effectiveDeployment;
  const isLimitKnown = saysReplicaLimit(limits);
  // The card and the question before a lower maximum go by the same limit.
  const knownLimit = {
    plan: null,
    limit: isLimitKnown ? limits.maxReplicas : undefined,
    limitedBy: limits?.limitedBy,
  };
  // The answer to a change does not repeat the limits.
  const withLimits = (updated) => ({ ...(limits && { limits }), ...updated });

  const [scalingDraft, setScalingDraft] = useState(savedScaling);
  const [scalingSaving, setScalingSaving] = useState(false);
  const [scalingNotice, setScalingNotice] = useState("");
  const [scalingError, setScalingError] = useState(null);
  // The question before a lower maximum; its words stay while it fades out.
  const [scalingQuestion, setScalingQuestion] = useState(null);
  // One key for each change that was sent, so that sending it again after a
  // lost answer is the same change.
  const scalingKeysRef = useRef(new Map());
  // The change that was sent without the question and got no answer.
  const unansweredRef = useRef("");
  const isOpenRef = useRef(false);
  useEffect(() => {
    isOpenRef.current = true;
    return () => {
      isOpenRef.current = false;
    };
  }, []);

  useEffect(() => {
    setScalingDraft(savedScaling);
  }, [savedScaling]);

  // The server's words about a number go with that number: another one can be
  // typed after the answer, or while it is still on its way.
  const [sentScaling, setSentScaling] = useState(null);
  const refusal =
    isRefusedNumber(scalingError) &&
    sentScaling?.min === scalingDraft.minReplicas &&
    sentScaling?.max === scalingDraft.maxReplicas
      ? scalingError.message
      : "";

  const scalingDirty =
    Boolean(scaleContract) &&
    (scalingDraft.minReplicas !== savedScaling.minReplicas ||
      scalingDraft.maxReplicas !== savedScaling.maxReplicas);

  const putScaling = (payload) => {
    const keys = scalingKeysRef.current;
    const change = JSON.stringify(payload);
    if (!keys.has(change)) keys.set(change, newIdempotencyKey("scaling"));
    return api.updateScaling(effectiveDeployment.id, payload, {
      idempotencyKey: keys.get(change),
    });
  };

  const putWithoutQuestion = async (payload) => {
    const change = JSON.stringify(payload);
    const wasUnanswered = unansweredRef.current === change;
    unansweredRef.current = "";
    try {
      return await putScaling(payload);
    } catch (err) {
      // Turned back for a confirmation, it says nothing about the one before.
      if (isRetryable(err) || (wasUnanswered && isReauthNeeded(err)))
        unansweredRef.current = change;
      throw err;
    }
  };

  const lowerScaling = async (payload) => {
    // It may be saved: asked anew, the server would only see that the numbers
    // have changed. Its key makes it the same change.
    if (unansweredRef.current === JSON.stringify(payload))
      return putWithoutQuestion(payload);
    try {
      return await putScaling({ ...payload, keepConversations: true });
    } catch (err) {
      // An older server cannot say what is stored there: asked without numbers.
      if (doesNotKnowQuestion(err)) throw UNCOUNTED;
      if (!cannotBeAsked(err)) throw err;
      // Refused for the number itself, which the plain change is told as well.
      return putWithoutQuestion(payload);
    }
  };

  const saveScaling = async (payload, send) => {
    setSentScaling(payload);
    setScalingSaving(true);
    setScalingError(null);
    setScalingNotice("");
    try {
      const updated = await send(payload);
      scalingKeysRef.current.clear();
      if (updated?.id) {
        queryClient.setQueryData(
          deploymentKeys.one(scope, effectiveDeployment.id),
          withLimits(updated),
        );
        setRefreshedDeployment(withLimits(updated));
      }
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: deploymentKeys.one(scope, effectiveDeployment.id),
        }),
        queryClient.invalidateQueries({ queryKey: deploymentKeys.list(scope) }),
      ]);
      setScalingNotice("Scaling settings saved.");
    } catch (err) {
      if (holdsConversations(err)) {
        // Asked again later, the server counts again.
        scalingKeysRef.current.clear();
        unansweredRef.current = "";
        if (!isOpenRef.current)
          enqueueSnackbar(
            `The maximum of ${effectiveDeployment.name} is not lowered yet: there is a question to answer first. Save it again in the settings.`,
            { variant: "warning" },
          );
        setScalingQuestion({
          open: true,
          payload,
          ...lowerMaximumQuestion({
            name: effectiveDeployment.name,
            from: savedScaling.maxReplicas,
            to: payload.max,
            detail: err.detail,
            replicaCap: replicaCapOf(knownLimit),
          }),
        });
      } else setScalingError(err);
    } finally {
      setScalingSaving(false);
    }
  };

  const handleSaveScaling = (nextScaling) => {
    if (!scaleContract) return undefined;
    const payload = {
      min: nextScaling.minReplicas,
      max: nextScaling.maxReplicas,
      expectedGeneration: scaleContract.generation,
    };
    return saveScaling(
      payload,
      payload.max < scaleContract.max ? lowerScaling : putScaling,
    );
  };

  const closeScalingQuestion = () =>
    setScalingQuestion((question) => ({ ...question, open: false }));

  const handleLowerAnyway = () => {
    // It can still be pressed while it fades out: answered once.
    if (!scalingQuestion?.open) return;
    closeScalingQuestion();
    saveScaling(scalingQuestion.payload, putWithoutQuestion);
  };

  const handleRefreshScaling = async () => {
    scalingKeysRef.current.clear();
    unansweredRef.current = "";
    setScalingError(null);
    setScalingNotice("");
    if (typeof api?.get === "function") {
      const fresh = await api.get(effectiveDeployment.id);
      if (fresh?.id) {
        queryClient.setQueryData(
          deploymentKeys.one(scope, effectiveDeployment.id),
          fresh,
        );
        setRefreshedDeployment(fresh);
      }
    }
    await queryClient.refetchQueries({
      queryKey: deploymentKeys.one(scope, effectiveDeployment.id),
    });
  };

  const activeRevisionRecord =
    (effectiveDeployment.revisions || []).find(
      (rev) =>
        rev.revision ===
        (effectiveDeployment.liveRevision ?? effectiveDeployment.revision),
    ) ?? null;
  // The server keeps variables with the revision that runs with them.
  const envSource = effectiveDeployment.env ?? activeRevisionRecord?.env;
  const envPairs = Object.entries(envSource || {});
  const rawSecretRefs = Array.isArray(effectiveDeployment.secretRefs)
    ? effectiveDeployment.secretRefs
    : Array.isArray(activeRevisionRecord?.secretRefs)
      ? activeRevisionRecord.secretRefs
      : [];
  const secrets = rawSecretRefs.filter(Boolean);
  const vaultQuery = useSecrets(
    secrets.length > 0 && typeof api?.credentials === "function",
  );
  const hasVaultSnapshot =
    vaultQuery.isSuccess && Array.isArray(vaultQuery.data);

  const handleSettingsUpdated = async (updated) => {
    if (updated?.id) {
      queryClient.setQueryData(
        deploymentKeys.one(scope, effectiveDeployment.id),
        withLimits(updated),
      );
      setRefreshedDeployment(withLimits(updated));
    }
    await Promise.all([
      queryClient.invalidateQueries({
        queryKey: deploymentKeys.one(scope, effectiveDeployment.id),
      }),
      queryClient.invalidateQueries({ queryKey: deploymentKeys.list(scope) }),
    ]);
  };

  return (
    <Box
      data-testid="deployment-env-pane"
      sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}
    >
      <DeploymentSettingsSections
        deployment={effectiveDeployment}
        onUpdated={handleSettingsUpdated}
      >
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}>
          {/* Live-editable Scaling & Observe Tracing cards */}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", lg: "1fr 1fr" },
          gap: 2,
          alignItems: "start",
        }}
      >
        <ScalingControlsSection
          value={scalingDraft}
          {...knownLimit}
          usualMaxReplicas={
            workspacePlan ? planMaxReplicasFor(workspacePlan) : undefined
          }
          grandfatheredMaxReplicas={
            scaleContract ? savedScaling.maxReplicas : undefined
          }
          savedMinReplicas={
            scaleContract ? savedScaling.minReplicas : undefined
          }
          replicaFiles={effectiveDeployment.replicaFiles}
          hostOnly={isHostOnly(effectiveDeployment)}
          onChange={setScalingDraft}
          onSave={handleSaveScaling}
          saving={scalingSaving}
          dirty={scalingDirty}
          saveDisabled={!scaleContract}
          scaleMissing={!scaleContract}
          savedNotice={scalingNotice}
          saveConflict={isConflict(scalingError, "scaling")}
          refusal={refusal}
          saveError={
            scalingError && !isRefusedNumber(scalingError)
              ? isConflict(scalingError, "scaling")
                ? SCALE_CONFLICT_COPY
                : scalingError?.message || "Failed to save scaling settings."
              : ""
          }
          onRefresh={handleRefreshScaling}
          editableReplicaPolicy={false}
          testId="settings-scaling-card"
        />
        <TracingCard deployment={effectiveDeployment} />
      </Box>

      {/* Environment Variables & Bound Vault Secrets */}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", md: "1fr 1fr" },
          gap: 2,
        }}
      >
        <Box
          sx={{
            p: 2,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1.5,
            bgcolor: "background.paper",
          }}
        >
          <Typography typography="s1" fontWeight={600} sx={{ mb: 1.5 }}>
            Environment Variables
          </Typography>
          {envPairs.length === 0 ? (
            <Typography typography="s2" color="text.secondary" data-testid="env-empty-state">
              No environment variables configured.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {envPairs.map(([k, v]) => (
                <Box
                  key={k}
                  sx={{
                    display: "flex",
                    justifyContent: "space-between",
                    gap: 2,
                    py: 0.75,
                    borderBottom: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <Typography typography="s2" sx={{ fontFamily: MONO, fontWeight: 600 }}>
                    {k}
                  </Typography>
                  <Typography
                    {...replayBlockProps()}
                    typography="s2"
                    color="text.secondary"
                    sx={{ fontFamily: MONO, overflowWrap: "anywhere" }}
                  >
                    {String(v)}
                  </Typography>
                </Box>
              ))}
            </Box>
          )}
        </Box>

        <Box
          sx={{
            p: 2,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1.5,
            bgcolor: "background.paper",
          }}
        >
          <Typography typography="s1" fontWeight={600} sx={{ mb: 1.5 }}>
            Bound Vault Secrets
          </Typography>
          <Typography typography="s3" color="text.secondary" sx={{ mb: 1.5 }}>
            Injected at container boot from the encrypted Workspace Vault (values never leave the
            deployment service).
          </Typography>
          {vaultQuery.isError && secrets.length > 0 && (
            <Box sx={{ mb: 1.5 }}>
              <Alert severity="warning" data-testid="secrets-vault-error">
                Could not verify secret references against the workspace vault.
              </Alert>
            </Box>
          )}
          {secrets.length === 0 ? (
            <Typography typography="s2" color="text.secondary" data-testid="secrets-empty-state">
              No vault secrets bound to this deployment.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {secrets.map((name) => {
                const isMissing = hasVaultSnapshot && !vaultQuery.activeNames.has(name);
                const isPresent = hasVaultSnapshot && vaultQuery.activeNames.has(name);
                return (
                  <Box
                    key={name}
                    data-testid={`bound-secret-${name}`}
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 1,
                      px: 1.25,
                      py: 0.875,
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: 1,
                    }}
                  >
                    <Typography typography="s2" sx={{ fontFamily: MONO, fontWeight: 600 }}>
                      {name}
                    </Typography>
                    {isMissing ? (
                      <Chip
                        size="small"
                        color="warning"
                        variant="outlined"
                        label="Missing from vault"
                        data-testid={`secret-missing-${name}`}
                      />
                    ) : isPresent ? (
                      <Chip
                        size="small"
                        variant="outlined"
                        label="In vault"
                        data-testid={`secret-in-vault-${name}`}
                      />
                    ) : null}
                  </Box>
                );
              })}
            </Box>
          )}
        </Box>
      </Box>
        </Box>
      </DeploymentSettingsSections>
      {/* Beside the sections: it comes also when another one is open by then. */}
      <ConfirmDangerDialog
        open={Boolean(scalingQuestion?.open)}
        title={scalingQuestion?.title ?? ""}
        description={scalingQuestion?.description ?? ""}
        confirmLabel="Lower the maximum"
        onClose={closeScalingQuestion}
        onConfirm={handleLowerAnyway}
        testId="scaling-lower-dialog"
      />
    </Box>
  );
}

DeploymentEnvSecretsPane.propTypes = {
  deployment: PropTypes.object.isRequired,
  plan: PropTypes.string,
};
