// What the Your code card opens while the publish switch is off (isRunnerDoor):
// the same `CLI | SDK` panel as SdkDoorPanel, with the short script and the
// Jupyter notebook as optional files. The full generated run_and_upload.py
// (install line, keys, the file, the command that runs it) stays closed under
// `Need a standalone script without SDK?`: it creates its own run
// (POST /model-hub/experiment-runs/), uploads each row's result and lists the
// run in this experiment. All of it is filled with the dataset, experiment and
// run label the wizard holds (the context SdkDoorPanel gets).
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Button, Link, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  SDK_CREDENTIALS_LINE,
  SDK_NOT_PUBLISHED_LINE,
  SDK_RUNNER_ONLY_LINE,
  YOUR_CODE_ADMIN_URL,
  YOUR_CODE_DOCS_TEXT,
  YOUR_CODE_DOCS_URL,
  sdkInstallInfo,
  sdkShortInstall,
} from "src/sections/develop-detail/Experiment/sdkRunner";
import CliSdkPanel, { CodeLine, Hint, WayToggle } from "./CliSdkPanel";
import ScriptBlock, { downloadText } from "./ScriptBlock";
import { PY_FILE, pipPackages, traceUploadSteps } from "./snippets/python";
import { sampleRowsJsonl } from "./snippets/runLocal";
import { FI_BASE_URL } from "./snippets/lines";
import { useInstallCollectorUrl } from "./snippets/installCollector";
import useDoorIds from "./useDoorIds";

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

// A new experiment has no id until it is saved: the script still creates
// its run and uploads the results, but cannot list the run in an experiment.
const NO_EXPERIMENT_LINE =
  "It creates its own run and uploads each row's result. This experiment has no id yet, so the run is not listed in it: to list it in an experiment, set EXPERIMENT_ID at the top of run_and_upload.py to that experiment's id.";

/** The full runner's own steps (install, keys, the file, the run). */
function StandaloneSteps({ ids, sample }) {
  const { rows: sampleRows, columns: sampleColumns } = sample;
  const nSample = Math.min(3, sampleRows.length);
  // The generic agent spec (agent.py:target): no framework is picked here.
  // The script exports spans to ids.collectorUrl unless FI_TRACES_URL says
  // otherwise; without one it reads FI_TRACES_URL alone and says how to turn
  // span export on.
  const runner = useMemo(
    () => traceUploadSteps({ entry: undefined, ids }),
    [ids],
  );
  const agent = runner.steps.find((s) => s.id === "agent") ?? null;
  const install = `pip install ${pipPackages(undefined)}`;
  const keys = [
    'export FI_API_KEY="…"',
    'export FI_SECRET_KEY="…"',
    `export FI_BASE_URL=${FI_BASE_URL || "<this deployment's API address>"}`,
  ].join("\n");
  return (
    <>
      <Step n={1} title="Install">
        <CodeLine
          text={install}
          testId="your-code-runner-install"
          copy="Copy install command"
        />
      </Step>
      <Step n={2} title="Set your keys and this deployment's address">
        <CodeLine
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
              startIcon={
                <Iconify icon="solar:download-minimalistic-linear" width={14} />
              }
              data-testid="download-sample-rows"
            >
              {`Download sample_rows.jsonl (${nSample} ${nSample === 1 ? "row" : "rows"})`}
            </Button>
            <Typography typography="s3" color="text.secondary">
              {`Save alongside ${PY_FILE} for --dry-run (no API keys needed).`}
            </Typography>
          </Stack>
        ) : null}
        {ids.experimentId ? (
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
        <CodeLine
          text={runner.runCommand}
          testId="your-code-runner-command"
          copy="Copy run command"
        />
        <Hint>{`Try one row first: ${runner.tryCommand}`}</Hint>
      </Step>
    </>
  );
}
StandaloneSteps.propTypes = {
  ids: PropTypes.object.isRequired,
  sample: PropTypes.object.isRequired,
};

export default function YourCodeRunnerPanel({ context, onRunInApp }) {
  const [way, setWay] = useState("cli");
  const [lang, setLang] = useState("python");
  const publishedCollector = useInstallCollectorUrl();
  const { ids, sample } = useDoorIds(context, publishedCollector);
  const { datasetId } = ids;
  // The line offers "Run an experiment here" only when a run button is drawn.
  const canRunInApp =
    typeof onRunInApp === "function" ||
    (onRunInApp === undefined && Boolean(datasetId));
  return (
    <Stack spacing={1.25} sx={{ pt: 1 }} data-testid="your-code-runner">
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        gap={1}
        flexWrap="wrap"
      >
        <Typography typography="s1" fontWeight="fontWeightMedium">
          Your code (SDK / CLI)
        </Typography>
        <WayToggle way={way} onWay={setWay} testId="your-code" />
      </Stack>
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
      <CliSdkPanel
        way={way}
        ids={ids}
        lang={lang}
        onLang={setLang}
        install={sdkShortInstall(sdkInstallInfo())}
        credentials={SDK_CREDENTIALS_LINE}
        testId="your-code"
      >
        <StandaloneSteps ids={ids} sample={sample} />
      </CliSdkPanel>
    </Stack>
  );
}
YourCodeRunnerPanel.propTypes = {
  /** `{dataset: {id, name}, experimentId, runLabel, tries, evals, collectorUrl?}` from the wizard. */
  context: PropTypes.object,
  /** Switches from this panel to the in-product experiment run. */
  onRunInApp: PropTypes.func,
};
