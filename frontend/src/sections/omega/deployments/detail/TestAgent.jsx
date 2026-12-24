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

import { ClosableDialog } from "src/components/custom-dialog";
import Section from "src/components/section";

import { useCanManageDeployments } from "../../code/manageRole";
import {
  deriveDeploymentStatus,
  inMaintenance,
  servingRevision,
} from "../lib/deploymentStatus";
import { relativeTime } from "../lib/format";
import { TRACING, tracingStateOf } from "../lib/observeState";
import { formatLatency } from "../lib/runMetrics";
import { RUN_NOT_KNOWN, TEST } from "../lib/testRuns";

// The server's words for how a test ended. A run's own state it does not list
// is shown as the server sent it.
const OUTCOMES = {
  succeeded: { label: "Succeeded", severity: "success" },
  running: { label: "Still running", severity: "info" },
  queued: { label: "Waiting to start", severity: "info" },
  waiting: { label: "Waiting for an answer", severity: "info" },
  paused: { label: "Paused", severity: "info" },
  cancelled: { label: "Cancelled", severity: "warning" },
  interrupted: { label: "Stopped without a result", severity: "warning" },
  failed: { label: "Failed", severity: "error" },
  refused: { label: "Refused by the agent", severity: "error" },
  timeout: { label: "No answer in time", severity: "error" },
  unreachable: { label: "The agent did not answer", severity: "error" },
  unknown: {
    label: "Ended, but the result is too large to show",
    severity: "info",
  },
  [RUN_NOT_KNOWN]: { label: "Result not known", severity: "warning" },
};

const outcomeOf = (status) =>
  OUTCOMES[status] || { label: String(status), severity: "info" };

/**
 * The input to send: JSON when it starts like an object or a list, the text
 * itself otherwise (or when `asText` says so), and an empty object for an
 * empty field.
 */
export function readInput(text, asText = false) {
  const typed = text.trim();
  if (!typed) return { value: {} };
  if (asText || !/^[[{]/.test(typed)) return { value: typed };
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

const startedText = (startedAt) =>
  `started ${relativeTime(new Date(startedAt).toISOString())}`;

const joined = (...parts) => parts.filter(Boolean).join(" · ");
const runText = (runId) => (runId ? `run ${runId}` : null);

function Reason({ children }) {
  if (!children) return null;
  return (
    <Typography
      typography="s2"
      sx={{ mt: 0.5, overflowWrap: "anywhere", whiteSpace: "pre-wrap" }}
    >
      {children}
    </Typography>
  );
}

Reason.propTypes = { children: PropTypes.node };

function TestResult({ test }) {
  const { answer: result, startedAt, followed } = test;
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
          {/* The time in a later answer is that of the question. */}
          {joined(
            label,
            followed ? null : formatLatency(result.ms),
            startedText(startedAt),
            runText(result.runId),
          )}
        </Typography>
        <Reason>{result.error?.message}</Reason>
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

TestResult.propTypes = { test: PropTypes.object.isRequired };

/**
 * A test that has not ended, as far as this page knows. `traced`: its run shows
 * in Traces & Runs too, not only in the logs.
 */
function OpenTest({ run, traced }) {
  const [token, setToken] = useState("");
  const { test, follows, needsToken, dismiss, followWith } = run;
  const { phase, status, runId, startedAt, note, reason, held } = test;
  if (phase === TEST.SENDING)
    return (
      <Alert severity="info" role="status" data-testid="test-open">
        The test is running. It goes on when you close this.
      </Alert>
    );
  const uncertain =
    phase === TEST.UNCERTAIN ||
    held ||
    ["unreachable", "timeout"].includes(status);
  const label = uncertain
    ? "The test may still be running"
    : outcomeOf(status).label;
  const next = follows
    ? "This page asks how it stands until it has ended."
    : `This server does not tell this page how it ends. ${traced ? "Logs and Traces & Runs show" : "Logs shows"} what it does.`;
  const twice = `Look at Logs${traced ? " or Traces & Runs" : ""} before you start another one: a second test does the work again.`;
  return (
    <Alert
      severity={uncertain ? "warning" : "info"}
      role="status"
      data-testid="test-open"
      action={
        <Button
          size="small"
          color="inherit"
          onClick={dismiss}
          sx={{ whiteSpace: "nowrap" }}
        >
          Allow another test
        </Button>
      }
    >
      <Typography typography="s1" fontWeight="fontWeightMedium">
        {joined(label, startedText(startedAt), runText(runId))}
      </Typography>
      <Reason>{reason || note}</Reason>
      <Reason>
        {phase === TEST.UNCERTAIN
          ? `${reason ? "" : "No answer reached this page. "}${twice}`
          : !needsToken && !held && next}
      </Reason>
      {needsToken && (
        <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1, mt: 1 }}>
          <TextField
            size="small"
            type="password"
            label="Access token"
            value={token}
            onChange={(event) => setToken(event.target.value)}
            autoComplete="off"
            helperText="Needed again to see how it ends."
          />
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={!token.trim()}
            onClick={() => {
              followWith(token.trim());
              setToken("");
            }}
          >
            Watch
          </Button>
        </Box>
      )}
    </Alert>
  );
}

OpenTest.propTypes = {
  run: PropTypes.object.isRequired,
  traced: PropTypes.bool.isRequired,
};

/**
 * One real run of the live revision, through the server. A server that holds
 * no credential for the agent asks for the deployment's access token. It goes
 * with this test only: the field is emptied once the server took the call, and
 * this page's memory holds it just while it asks how that run stands.
 */
function TestForm({ deployment, run, healthProbe = null }) {
  const canManage = useCanManageDeployments();
  const entries = liveEntries(deployment);
  const [picked, setPicked] = useState(null);
  const [text, setText] = useState("");
  const [asText, setAsText] = useState(false);
  const [token, setToken] = useState("");
  const { test, asksToken } = run;
  const { canTest } = deriveDeploymentStatus(deployment, healthProbe);

  const entry = entries.some((item) => item.name === picked)
    ? picked
    : entries[0]?.name;
  const input = readInput(text, asText);
  const accessToken = token.trim();
  const ready =
    canTest && !input.problem && !(asksToken && !accessToken) && !run.isOpen;

  const submit = async (event) => {
    event.preventDefault();
    if (!ready) return;
    const taken = await run.start({
      ...(entry ? { entry } : {}),
      input: input.value,
      ...(asksToken ? { accessToken } : {}),
    });
    if (taken) setToken("");
  };

  if (!canManage)
    return (
      <Typography typography="s2" color="text.secondary">
        Only workspace owners and admins can run a test. Ask one of them.
      </Typography>
    );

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
        does. The number of calls on this page leaves it out.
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
        onChange={(event) => {
          setText(event.target.value);
          setAsText(false);
        }}
        error={Boolean(input.problem)}
        helperText={
          input.problem ||
          (asText
            ? "Goes to the agent as plain text."
            : `Input for ${entry || "the agent"}: a JSON object or plain text, as it expects it.`)
        }
        inputProps={{ spellCheck: false }}
        fullWidth
      />
      {input.problem && (
        <Box>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => setAsText(true)}
          >
            Send it as plain text
          </Button>
        </Box>
      )}
      {asksToken && (
        <TextField
          size="small"
          type="password"
          label="Access token"
          value={token}
          onChange={(event) => setToken(event.target.value)}
          disabled={run.isOpen}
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
          loading={test?.phase === TEST.SENDING}
          disabled={!ready}
          data-testid="deployment-invoke-submit"
        >
          Run test
        </LoadingButton>
      </Box>
      {run.isOpen && (
        <OpenTest
          run={run}
          traced={tracingStateOf(deployment).state === TRACING.ON}
        />
      )}
      {test?.phase === TEST.REFUSED && (
        <Alert severity="error" data-testid="test-error">
          {test.error.message}
        </Alert>
      )}
      {test?.phase === TEST.ENDED && <TestResult test={test} />}
    </Box>
  );
}

TestForm.propTypes = {
  deployment: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
  healthProbe: PropTypes.object,
};

/** Why a live agent cannot be tested from its page. */
function noTestText(deployment) {
  // A server that can pass a test on says for each deployment whether it does.
  const { test } = deployment;
  const reason = test
    ? "This agent cannot be tested from this page."
    : "This server cannot run a test from this page.";
  if (inMaintenance(deployment))
    return `${reason} Maintenance mode is on, so calls from outside are refused.`;
  return test
    ? `${reason} To try it, call it at its address.`
    : `${reason} To try the agent, call it at its address with its access token.`;
}

/**
 * The test on the overview, or why there is none. A paused or stopped agent has
 * the note above the tabs for that.
 */
export function TestAgentPanel({ deployment, run, healthProbe }) {
  const offered = deployment.test?.available === true || run.isOpen;
  if (!offered && servingRevision(deployment) === null) return null;
  return (
    <Section
      variant="panel"
      title="Test"
      data-testid="deployment-test-endpoint-panel"
    >
      {offered ? (
        <TestForm deployment={deployment} run={run} healthProbe={healthProbe} />
      ) : (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="no-test-reason"
        >
          {noTestText(deployment)}
        </Typography>
      )}
    </Section>
  );
}

TestAgentPanel.propTypes = TestForm.propTypes;

export function TestAgentDialog({ deployment, run, healthProbe, onClose }) {
  return (
    <ClosableDialog open onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
        Test {deployment.name}
      </DialogTitle>
      <DialogContent>
        <TestForm deployment={deployment} run={run} healthProbe={healthProbe} />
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
