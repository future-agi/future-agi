import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import { ClosableDialog } from "src/components/custom-dialog";
import Section from "src/components/section";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";
import { deploymentKeys, useScope } from "../api/queries";
import {
  deriveDeploymentStatus,
  servingRevision,
} from "../lib/deploymentStatus";
import { formatLatency } from "../lib/runMetrics";

const TOKEN_CODES = ["access_token_needed", "access_token_refused"];

// The server's words for how a test ended. A run's own state it does not list
// is shown as the server sent it.
const OUTCOMES = {
  succeeded: { label: "Succeeded", severity: "success" },
  running: { label: "Still running", severity: "info" },
  waiting: { label: "Waiting for an answer", severity: "info" },
  cancelled: { label: "Cancelled", severity: "warning" },
  failed: { label: "Failed", severity: "error" },
  refused: { label: "Refused by the agent", severity: "error" },
  timeout: { label: "No answer in time", severity: "error" },
  unreachable: { label: "The agent did not answer", severity: "error" },
  unknown: {
    label: "Ended, but the result is too large to show",
    severity: "info",
  },
};

const outcomeOf = (status) =>
  OUTCOMES[status] || { label: String(status), severity: "info" };

/**
 * The input to send: JSON when it starts like an object or a list, the text
 * itself otherwise, and an empty object for an empty field.
 */
export function readInput(text) {
  const typed = text.trim();
  if (!typed) return { value: {} };
  if (!/^[[{]/.test(typed)) return { value: typed };
  try {
    return { value: JSON.parse(typed) };
  } catch (error) {
    return { problem: `This is not valid JSON: ${error.message}` };
  }
}

/** The entries of the revision that serves; a test runs one of them. */
function liveEntries(deployment) {
  const live = servingRevision(deployment);
  const record = (deployment.revisions || []).find(
    (item) => item.revision === live,
  );
  return (record?.entries || []).filter((entry) => entry?.name);
}

const showOutput = (output) =>
  typeof output === "string" ? output : JSON.stringify(output, null, 2);

function TestResult({ result }) {
  const { label, severity } = outcomeOf(result.status);
  // A failed run's output is often its error once more.
  const hasOutput =
    result.output !== null &&
    result.output !== undefined &&
    (!result.error || result.output?.error !== result.error.message);
  return (
    <Box
      data-testid="test-result"
      data-status={result.status}
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Alert severity={severity} role="status">
        <Typography typography="s1" fontWeight="fontWeightMedium">
          {label} · {formatLatency(result.ms)}
          {result.runId ? ` · run ${result.runId}` : ""}
        </Typography>
        {result.error?.message && (
          <Typography
            typography="s2"
            sx={{ mt: 0.5, overflowWrap: "anywhere", whiteSpace: "pre-wrap" }}
          >
            {result.error.message}
          </Typography>
        )}
      </Alert>
      {hasOutput && (
        <Box
          component="pre"
          aria-label="Output"
          tabIndex={0}
          sx={{
            m: 0,
            p: 1.25,
            maxHeight: 280,
            overflow: "auto",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            bgcolor: "background.subtle",
            fontFamily: "monospace",
            fontSize: 11,
            whiteSpace: "pre-wrap",
            overflowWrap: "anywhere",
          }}
        >
          {showOutput(result.output)}
        </Box>
      )}
    </Box>
  );
}

TestResult.propTypes = { result: PropTypes.object.isRequired };

/**
 * One real run of the live revision, through the server. A server that holds
 * no credential for the agent asks for the deployment's access token; it is
 * sent with this call and kept nowhere.
 */
function TestForm({ deployment, healthProbe = null }) {
  const api = useDeploymentsApi();
  const queryClient = useQueryClient();
  const scope = useScope();
  const entries = liveEntries(deployment);
  const [picked, setPicked] = useState(null);
  const [text, setText] = useState("");
  const [token, setToken] = useState("");
  const [asksToken, setAsksToken] = useState(
    deployment.test?.needsToken === true,
  );
  const { canTest } = deriveDeploymentStatus(deployment, healthProbe);

  const test = useMutation({
    mutationFn: (call) => api.invokeEndpoint(deployment.id, call),
    // The call may hold an access token: do not keep it in the query cache.
    gcTime: 0,
    onError: (error) => {
      if (TOKEN_CODES.includes(error?.code)) setAsksToken(true);
    },
    onSettled: () => {
      queryClient.invalidateQueries({
        queryKey: deploymentKeys.one(scope, deployment.id),
      });
      queryClient.invalidateQueries({
        queryKey: deploymentKeys.metrics(scope, deployment.id),
      });
    },
  });

  const entry = entries.some((item) => item.name === picked)
    ? picked
    : entries[0]?.name;
  const input = readInput(text);
  const accessToken = token.trim();
  const ready =
    canTest &&
    !input.problem &&
    !(asksToken && !accessToken) &&
    !test.isPending;

  const submit = (event) => {
    event.preventDefault();
    if (!ready) return;
    test.mutate({
      ...(entry ? { entry } : {}),
      input: input.value,
      ...(asksToken ? { accessToken } : {}),
    });
  };

  return (
    <Box
      component="form"
      onSubmit={submit}
      autoComplete="off"
      data-testid="deployment-test-form"
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      <Typography typography="s2" color="text.secondary">
        Runs the live revision once. It is a real run: it does what the agent
        does and counts like any other call.
      </Typography>
      {entries.length > 1 && (
        <TextField
          select
          size="small"
          label="Entry"
          value={entry}
          onChange={(event) => setPicked(event.target.value)}
          sx={{ maxWidth: 320 }}
        >
          {entries.map((item) => (
            <MenuItem key={item.name} value={item.name}>
              {item.name}
            </MenuItem>
          ))}
        </TextField>
      )}
      <TextField
        size="small"
        multiline
        minRows={3}
        maxRows={12}
        label="Input"
        value={text}
        onChange={(event) => setText(event.target.value)}
        error={Boolean(input.problem)}
        helperText={
          input.problem ||
          `What ${entry || "the agent"} is asked: a JSON object or plain text, as it expects it.`
        }
        inputProps={{ spellCheck: false }}
        fullWidth
      />
      {asksToken && (
        <TextField
          size="small"
          type="password"
          label="Access token"
          value={token}
          onChange={(event) => setToken(event.target.value)}
          autoComplete="off"
          helperText="The access token of this deployment. It is used for this test only and not saved."
          sx={{ maxWidth: 480 }}
        />
      )}
      <Box>
        <LoadingButton
          type="submit"
          variant="contained"
          color="primary"
          size="small"
          loading={test.isPending}
          disabled={!ready}
          data-testid="deployment-invoke-submit"
        >
          Run test
        </LoadingButton>
      </Box>
      {test.error && (
        <Alert severity="error" data-testid="test-error">
          {test.error.message}
        </Alert>
      )}
      {test.data && !test.isPending && <TestResult result={test.data} />}
    </Box>
  );
}

TestForm.propTypes = {
  deployment: PropTypes.object.isRequired,
  healthProbe: PropTypes.object,
};

export function TestAgentPanel({ deployment, healthProbe }) {
  return (
    <Section
      variant="panel"
      title="Test"
      data-testid="deployment-test-endpoint-panel"
    >
      <TestForm deployment={deployment} healthProbe={healthProbe} />
    </Section>
  );
}

TestAgentPanel.propTypes = TestForm.propTypes;

export function TestAgentDialog({ deployment, healthProbe, onClose }) {
  return (
    <ClosableDialog open onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
        Test {deployment.name}
      </DialogTitle>
      <DialogContent>
        <TestForm deployment={deployment} healthProbe={healthProbe} />
      </DialogContent>
      <DialogActions>
        <Button
          onClick={onClose}
          variant="outlined"
          color="inherit"
          size="small"
        >
          Close
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

TestAgentDialog.propTypes = {
  ...TestForm.propTypes,
  onClose: PropTypes.func.isRequired,
};
