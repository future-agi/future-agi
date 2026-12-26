import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import FormControlLabel from "@mui/material/FormControlLabel";
import Switch from "@mui/material/Switch";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import Section from "src/components/section";

import { useCanManageDeployments } from "../../code/manageRole";
import { useDeploymentsApi } from "../api/DeploymentsApiContext";
import { deploymentKeys, useScope } from "../api/queries";
import { isBusy } from "../lib/format";
import {
  pendingTracingText,
  traceRuleOf,
  traceTargetText,
  tracedRevision,
  tracingSettingOf,
} from "../lib/observeState";

/**
 * Tracing on or off, and whether traces carry what was asked and answered. The
 * server applies a change to the next revision it creates; the running one
 * keeps the setting it started with, and the card says so.
 */
export default function TracingCard({ deployment }) {
  const api = useDeploymentsApi();
  const canManage = useCanManageDeployments();
  const queryClient = useQueryClient();
  const scope = useScope();
  const saved = tracingSettingOf(deployment);
  const savedEnabled = saved?.enabled;
  const savedCapture = saved?.captureContent;
  const [enabled, setEnabled] = useState(savedEnabled);
  const [capture, setCapture] = useState(savedCapture);
  useEffect(() => {
    setEnabled(savedEnabled);
    setCapture(savedCapture);
  }, [savedEnabled, savedCapture]);

  const save = useMutation({
    mutationFn: (setting) => api.updateTracing(deployment.id, setting),
    onSuccess: (updated) => {
      if (updated?.id)
        queryClient.setQueryData(
          deploymentKeys.one(scope, deployment.id),
          updated,
        );
    },
    onSettled: () => {
      queryClient.invalidateQueries({
        queryKey: deploymentKeys.one(scope, deployment.id),
      });
      queryClient.invalidateQueries({ queryKey: deploymentKeys.list(scope) });
    },
  });

  // A server that does not trace deployments sends no setting to change.
  if (!saved) return null;
  const revision = tracedRevision(deployment);
  const captureContent = enabled && capture;
  const dirty = enabled !== savedEnabled || captureContent !== savedCapture;
  let blocked = null;
  if (!canManage)
    blocked =
      "Only owners and admins of the organization can change this. Ask one of them.";
  else if (revision === null)
    blocked = "Tracing can be changed once a revision is live.";
  else if (isBusy(deployment.status))
    blocked = "Wait until the running change has finished.";
  const pending = pendingTracingText(deployment);
  const rule = traceRuleOf(deployment);

  return (
    <Section variant="panel" title="Tracing" data-testid="tracing-card">
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
        <Typography typography="s2" color="text.secondary">
          {traceTargetText(deployment)}
        </Typography>
        <FormControlLabel
          control={
            <Switch
              size="small"
              checked={enabled}
              disabled={Boolean(blocked) || save.isPending}
              onChange={(event) => setEnabled(event.target.checked)}
            />
          }
          label="Trace runs"
          sx={{ mr: 0 }}
        />
        <FormControlLabel
          control={
            <Switch
              size="small"
              checked={captureContent && !rule?.noContent}
              disabled={
                !enabled ||
                Boolean(blocked) ||
                save.isPending ||
                Boolean(rule?.noContent)
              }
              onChange={(event) => setCapture(event.target.checked)}
            />
          }
          label="Keep what was asked and answered in the traces"
          sx={{ mr: 0 }}
        />
        {rule && (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="tracing-rule"
          >
            {rule.text}
          </Typography>
        )}
        <Typography typography="s2" color="text.secondary">
          {blocked ||
            pending ||
            "A change starts with the next revision you deploy. The running one keeps its setting."}
        </Typography>
        {save.error && (
          <Alert severity="error" data-testid="tracing-error">
            {save.error.message}
          </Alert>
        )}
        <Box>
          <LoadingButton
            size="small"
            variant="contained"
            color="primary"
            loading={save.isPending}
            disabled={Boolean(blocked) || !dirty}
            onClick={() =>
              save.mutate({
                enabled,
                captureContent,
                expectedRevision: revision,
              })
            }
            data-testid="tracing-save"
          >
            Save tracing
          </LoadingButton>
        </Box>
      </Box>
    </Section>
  );
}

TracingCard.propTypes = { deployment: PropTypes.object.isRequired };
