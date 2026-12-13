// What the Your code card opens while the futureagi-py command is not on
// PyPI (isRunnerDoor): the missing piece named (SDK_NOT_PUBLISHED_LINE), then
// the install line, the keys, the generated run_and_upload.py (copy and
// download) and the command that runs it. The script creates its own run
// (POST /model-hub/experiment-runs/), uploads each row's result and lists the
// run in this experiment. Filled with the dataset, experiment and run label
// the wizard holds (the context SdkDoorPanel gets).
import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Button, Link, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CopyButton from "src/sections/common/ux/CopyButton";
import {
  SDK_NOT_PUBLISHED_LINE,
  SDK_RUNNER_ONLY_LINE,
  YOUR_CODE_ADMIN_URL,
  YOUR_CODE_DOCS_TEXT,
  YOUR_CODE_DOCS_URL,
} from "src/sections/develop-detail/Experiment/sdkRunner";
import ScriptBlock, { downloadText } from "src/sections/common/RunSources/ScriptBlock";
import { PY_FILE, pipPackages, traceUploadSteps } from "src/sections/common/RunSources/snippets/python";
import { sampleRowsJsonl } from "src/sections/common/RunSources/snippets/runLocal";
import { FI_BASE_URL } from "src/sections/common/RunSources/snippets/lines";
import { useInstallCollectorUrl } from "src/sections/common/RunSources/snippets/installCollector";

function Line({ text, testId, copy }) {
  return (
    <Stack direction="row" alignItems="center" gap={0.75} sx={{ minWidth: 0 }}>
      <Box
        component="code"
        data-testid={testId}
        sx={{
          minWidth: 0,
          flex: 1,
          px: 1,
          py: 0.5,
          borderRadius: 0.5,
          bgcolor: "background.neutral",
          typography: "s2",
          fontFamily: "monospace",
          overflowWrap: "anywhere",
          whiteSpace: "pre-wrap",
        }}
      >
        {text}
      </Box>
      <CopyButton value={text} tooltip={copy} />
    </Stack>
  );
}
Line.propTypes = {
  text: PropTypes.string.isRequired,
  testId: PropTypes.string.isRequired,
  copy: PropTypes.string.isRequired,
};

function Step({ n, title, children }) {
  return (
    <Stack spacing={0.5}>
      <Typography typography="s2" fontWeight="fontWeightMedium">
        {`${n}. ${title}`}
      </Typography>
      {children}
    </Stack>
  );
}
Step.propTypes = {
  n: PropTypes.number.isRequired,
  title: PropTypes.string.isRequired,
  children: PropTypes.node,
};

const Hint = ({ children, testId }) => (
  <Typography typography="s2" color="text.secondary" data-testid={testId}>
    {children}
  </Typography>
);
Hint.propTypes = { children: PropTypes.node, testId: PropTypes.string };

// A new experiment has no id until it is saved: the script still creates
// its run and uploads the results, but cannot list the run in an experiment.
const NO_EXPERIMENT_LINE =
  "It creates its own run and uploads each row's result. This experiment has no id yet, so the run is not listed in it: to list it in an experiment, set EXPERIMENT_ID at the top of run_and_upload.py to that experiment's id.";

export default function YourCodeRunnerPanel({ context, onRunInApp }) {
  // The ids the runner is filled with, from the wizard's context. Keyed on
  // the values, so a parent render does not regenerate the script.
  const c = context ?? {};
  const datasetId = c.dataset?.id ?? "";
  const datasetName = c.dataset?.name ?? "";
  const experimentId = c.experimentId ?? "";
  const runLabel = c.runLabel ?? "";
  const tries = c.tries;
  const sampleRows = c.dataset?.sample?.rows ?? [];
  const sampleColumns = c.dataset?.sample?.columns ?? [];
  const nSample = Math.min(3, sampleRows.length);
  const inputColumn =
    c.dataset?.inputColumn ??
    c.inputColumn ??
    sampleColumns.find((col) => String(col?.role ?? "").toLowerCase() === "input")
      ?.name ??
    undefined;
  // The install's trace collector address: the wizard's when it holds one,
  // else the one this install publishes for its setup snippets. The script
  // then exports spans there unless FI_TRACES_URL says otherwise; without
  // one it reads FI_TRACES_URL alone and says how to turn span export on.
  const publishedCollector = useInstallCollectorUrl();
  const collectorUrl = c.collectorUrl || publishedCollector;
  // The generic agent spec (agent.py:target): no framework is picked here.
  const runner = useMemo(
    () =>
      traceUploadSteps({
        entry: undefined,
        ids: {
          datasetId,
          datasetName,
          experimentId,
          runLabel,
          inputColumn,
          tries,
          collectorUrl,
        },
      }),
    [
      datasetId,
      datasetName,
      experimentId,
      runLabel,
      inputColumn,
      tries,
      collectorUrl,
    ],
  );
  const agent = runner.steps.find((s) => s.id === "agent") ?? null;
  const install = `pip install ${pipPackages(undefined)}`;
  const keys = [
    'export FI_API_KEY="…"',
    'export FI_SECRET_KEY="…"',
    `export FI_BASE_URL=${FI_BASE_URL || "<this deployment's API address>"}`,
  ].join("\n");
  // The line offers "Run an experiment here" only when a run button is drawn.
  const canRunInApp =
    typeof onRunInApp === "function" ||
    (onRunInApp === undefined && Boolean(datasetId));
  return (
    <Stack spacing={1.25} sx={{ pt: 1 }} data-testid="your-code-runner">
      <Typography typography="s1" fontWeight="fontWeightMedium">
        Your code (SDK / CLI)
      </Typography>
      <Typography typography="s2" data-testid="your-code-runner-missing">
        {canRunInApp ? SDK_NOT_PUBLISHED_LINE : SDK_RUNNER_ONLY_LINE}
      </Typography>
      <Stack direction="row" alignItems="center" gap={1.5} flexWrap="wrap">
        {typeof onRunInApp === "function" ? (
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={onRunInApp}
            data-testid="your-code-run-in-app"
          >
            Run an experiment here
          </Button>
        ) : onRunInApp === undefined && datasetId ? (
          <Button
            component={RouterLink}
            to={`/dashboard/develop/${datasetId}?tab=experiments&new_experiment=1`}
            size="small"
            variant="contained"
            color="primary"
            data-testid="your-code-run-in-app"
          >
            Run an experiment here
          </Button>
        ) : null}
        <Link
          href={YOUR_CODE_DOCS_URL}
          target="_blank"
          rel="noopener noreferrer"
          typography="s2"
          data-testid="your-code-docs-link"
        >
          {YOUR_CODE_DOCS_TEXT}
        </Link>
        <Link
          href={YOUR_CODE_ADMIN_URL}
          target="_blank"
          rel="noopener noreferrer"
          typography="s2"
          color="text.secondary"
          data-testid="your-code-admin-link"
        >
          For administrators: configuring the script door
        </Link>
      </Stack>
      <Step n={1} title="Install">
        <Line
          text={install}
          testId="your-code-runner-install"
          copy="Copy install command"
        />
      </Step>
      <Step n={2} title="Set your keys and this deployment's address">
        <Line
          text={keys}
          testId="your-code-runner-keys"
          copy="Copy key lines"
        />
        <Hint>
          FI_API_KEY and FI_SECRET_KEY come from{" "}
          <Link component={RouterLink} to="/dashboard/keys">
            Keys
          </Link>
          ; FI_BASE_URL is the API address the script uploads to.
        </Hint>
        <Hint testId="your-code-runner-traces">
          {runner.collectorUrl
            ? `Traces go to ${runner.collectorUrl}, this install's trace collector. To send them elsewhere, set FI_TRACES_URL.`
            : "To capture traces, set FI_TRACES_URL to your trace collector's URL (http://localhost:4318 on a local install), not the API address. Without it, the script still uploads results and scores."}
        </Hint>
      </Step>
      <Step n={3} title={`Save the runner: ${PY_FILE}`}>
        <Box sx={{ maxHeight: 360, overflow: "auto", minWidth: 0 }}>
          <ScriptBlock
            text={runner.file}
            language="python"
            copyTooltip={`Copy ${PY_FILE}`}
            fileName={PY_FILE}
            testId="your-code-runner-file"
            full
          />
        </Box>
        {nSample > 0 ? (
          <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
            <Button
              size="small"
              variant="outlined"
              onClick={() =>
                downloadText(
                  "sample_rows.jsonl",
                  sampleRowsJsonl(sampleRows, sampleColumns, 3),
                  "application/jsonl",
                )
              }
              startIcon={<Iconify icon="solar:download-minimalistic-linear" width={16} />}
              data-testid="download-sample-rows"
            >
              {`Download sample_rows.jsonl (${nSample} ${nSample === 1 ? "row" : "rows"})`}
            </Button>
            <Typography typography="s3" color="text.secondary">
              {`Save alongside ${PY_FILE} for --dry-run (no API keys needed).`}
            </Typography>
          </Stack>
        ) : null}
        {experimentId ? (
          <Hint>
            It creates its own run, uploads each row&apos;s result and lists the
            run in this experiment.
          </Hint>
        ) : (
          <Hint testId="your-code-runner-no-experiment">
            {NO_EXPERIMENT_LINE}
          </Hint>
        )}
      </Step>
      {agent ? (
        <Step n={4} title="Point it at your agent">
          <Hint testId="your-code-runner-agent">
            {`${agent.must}: the script calls it once per row. Or pass --agent file.py:name.`}
          </Hint>
        </Step>
      ) : null}
      <Step n={agent ? 5 : 4} title="Run it">
        <Line
          text={runner.runCommand}
          testId="your-code-runner-command"
          copy="Copy run command"
        />
        <Hint>{`Try one row first: ${runner.tryCommand}`}</Hint>
      </Step>
    </Stack>
  );
}
YourCodeRunnerPanel.propTypes = {
  /** `{dataset: {id, name}, experimentId, runLabel, tries, collectorUrl?}` from the wizard. */
  context: PropTypes.object,
  /** Switches from the SDK runner panel to the in-product experiment run. */
  onRunInApp: PropTypes.func,
};
