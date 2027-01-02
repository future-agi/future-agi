// OME-403: what Your code, Upload results, and Agent harness open once the
// script doors are open (sdkCommandsAvailable): `CLI | SDK`, filled with the
// dataset, experiment and evaluators the wizard holds. The CLI side is one-line
// `fagi` commands, the SDK side a short snippet; a short script and a Jupyter
// notebook are offered as files, never required. The full generated
// run_and_upload.py / run_and_upload.ts (and for harnesses, the full step-
// tracing agent.py beside it) stays closed under StandaloneDisclosure.
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Link, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  SDK_CREDENTIALS_LINE,
  UPLOAD_LINE_FIELDS,
  UPLOAD_LINE_FORMAT,
  YOUR_CODE_DOCS_TEXT,
  YOUR_CODE_DOCS_URL,
  sdkInstallInfo,
  sdkRunCodeCommand,
  sdkShortInstall,
  sdkUploadCommand,
} from "src/sections/develop-detail/Experiment/sdkRunner";
import CliSdkPanel, { CodeLine, Hint, WayToggle } from "./CliSdkPanel";
import ScriptBlock, { downloadText } from "./ScriptBlock";
import { PY_FILE, traceUploadSteps } from "./snippets/python";
import {
  TS_FILE,
  npmPackages,
  traceUploadStepsTs,
} from "./snippets/typescript";
import {
  HARNESS_AGENT_FILE,
  harnessAgentFile,
  harnessInstallLine,
  harnessShortGapsLine,
  harnessShortSpec,
  shortHarnessAgentFile,
} from "./snippets/harnessAgent";
import { shortWayFor } from "./snippets/sdkShort";
import { sampleRowsJsonl } from "./snippets/runLocal";
import { useInstallCollectorUrl } from "./snippets/installCollector";
import useDoorIds from "./useDoorIds";

/**
 * The full runner: its install line, the file, a dry run and its command.
 * `children` (a harness's own steps) follow the install line.
 */
function StandaloneRunner({
  ids,
  sample,
  lang,
  isUpload,
  runId,
  harness,
  children,
}) {
  const testId = "sdk-door-standalone";
  const isTs = lang === "typescript";
  const fileName = isTs ? TS_FILE : PY_FILE;
  const runnerIds = useMemo(
    () =>
      ids?.rowIds?.length || (ids?.tries && ids.tries > 1)
        ? {
            ...ids,
            run: {
              ...ids.run,
              ...(ids.rowIds?.length ? { rows: ids.rowIds } : {}),
              ...(ids.tries && ids.tries > 1 ? { trials: ids.tries } : {}),
            },
          }
        : ids,
    [ids],
  );
  const runner = useMemo(
    () =>
      isTs
        ? traceUploadStepsTs({ entry: undefined, ids: runnerIds })
        : traceUploadSteps({ entry: undefined, ids: runnerIds }),
    [isTs, runnerIds],
  );
  const pick = { lang, runId, rows: ids.rowIds, trials: ids.tries };
  const command = isUpload ? sdkUploadCommand(pick) : sdkRunCodeCommand(pick);
  const { rows, columns } = sample;
  const nSample = Math.min(3, rows.length);
  return (
    <>
      {harness ? null : (
        <Hint testId={`${testId}-about`}>
          {`${fileName} calls the API itself, without the Future AGI SDK client or fagi. It can also try several rows at once, cap the cost, retry failed rows and trace every call.`}
        </Hint>
      )}
      <CodeLine
        text={
          isTs ? `npm i ${npmPackages(undefined)}` : sdkInstallInfo().install
        }
        testId={`${testId}-install`}
        copy="Copy install command"
      />
      {children}
      <Hint testId={`${testId}-traces`}>
        {runner.collectorUrl
          ? `Traces go to ${runner.collectorUrl}, this install's trace collector. To send them elsewhere, set FI_TRACES_URL.`
          : "To capture traces, set FI_TRACES_URL to your trace collector's URL (http://localhost:4318 on a local install), not the API address. Without it, the script still uploads results and scores."}
      </Hint>
      <Box sx={{ maxHeight: 320, overflow: "auto", minWidth: 0 }}>
        <ScriptBlock
          text={runner.file}
          language={lang}
          copyTooltip={`Copy ${fileName}`}
          fileName={fileName}
          testId={`${testId}-script`}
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
                sampleRowsJsonl(rows, columns, 3),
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
            {`Save alongside ${fileName} for --dry-run (no API keys needed).`}
          </Typography>
        </Stack>
      ) : null}
      <CodeLine
        text={command}
        testId={`${testId}-command`}
        copy="Copy command"
      />
      {isUpload ? (
        <Hint testId="sdk-door-line-format">
          {`Save ${fileName} above, point --agent at a function that reads your results and returns each row's output, then run the script to upload them. ${UPLOAD_LINE_FORMAT} Fields: ${UPLOAD_LINE_FIELDS.join(", ")}.`}
        </Hint>
      ) : (
        <Hint testId="sdk-door-help">
          {harness
            ? `Try one row first: ${runner.tryCommand}`
            : isTs
              ? `Save ${fileName} above and pass --agent file.ts:target (for example src/app.ts:target) when running the script. Try one row first: ${runner.tryCommand}`
              : `Save ${fileName} above and pass --agent file.py:target (for example agent.py:graph) when running the script. Try one row first: ${runner.tryCommand}`}
        </Hint>
      )}
    </>
  );
}
StandaloneRunner.propTypes = {
  ids: PropTypes.object.isRequired,
  sample: PropTypes.object.isRequired,
  lang: PropTypes.string.isRequired,
  isUpload: PropTypes.bool,
  runId: PropTypes.string,
  harness: PropTypes.object,
  children: PropTypes.node,
};

/** Collapsed standalone fallback for an agent harness (full step tracing + run_and_upload.py). */
function HarnessStandaloneRunner({ harness, ids, sample, isUpload }) {
  const install = sdkInstallInfo();
  const harnessInstall = harnessInstallLine(harness);
  const { inputColumn } = ids;
  const agentFile = useMemo(
    () => harnessAgentFile({ entry: harness, inputColumn }),
    [harness, inputColumn],
  );
  // agent.py records the CLI's steps through the runner's tracer.
  const runnerIds = useMemo(() => ({ ...ids, globalTracer: true }), [ids]);
  return (
    <>
      <Hint testId="sdk-door-standalone-about">
        {`This standalone pair (${HARNESS_AGENT_FILE} + ${PY_FILE}) calls the API directly without fagi or the SDK client, parses ${harness.custom ? "your command's" : `${harness.name}'s`} trajectory into trace spans, and supports parallel rows, cost caps and --dry-run.`}
      </Hint>
      <StandaloneRunner
        ids={runnerIds}
        sample={sample}
        lang="python"
        isUpload={isUpload}
        runId={ids.runId}
        harness={harness}
      >
        {install.sha256Line ? (
          <Typography
            typography="s2"
            color="text.secondary"
            sx={{ fontFamily: "monospace", overflowWrap: "anywhere" }}
            data-testid="sdk-door-standalone-sha256"
          >
            {install.sha256Line}
          </Typography>
        ) : null}
        {install.httpsLine ? (
          <Hint testId="sdk-door-standalone-https">{install.httpsLine}</Hint>
        ) : null}
        <Hint testId="sdk-door-standalone-credentials">
          {SDK_CREDENTIALS_LINE}
        </Hint>
        {harnessInstall ? (
          <CodeLine
            text={harnessInstall}
            testId="sdk-door-standalone-harness-install"
            copy={`Copy the ${harness.name} install command`}
          />
        ) : null}
        <Hint>
          {`Save both files in one folder. ${HARNESS_AGENT_FILE} runs ${harness.custom ? "your command" : harness.name}; set AGENT_WORKDIR to the repository each try should work on.`}
        </Hint>
        <Box sx={{ maxHeight: 320, overflow: "auto", minWidth: 0 }}>
          <ScriptBlock
            text={agentFile}
            language="python"
            copyTooltip={`Copy ${HARNESS_AGENT_FILE}`}
            fileName={HARNESS_AGENT_FILE}
            testId="sdk-door-agent-file"
            full
          />
        </Box>
      </StandaloneRunner>
    </>
  );
}
HarnessStandaloneRunner.propTypes = {
  harness: PropTypes.object.isRequired,
  ids: PropTypes.object.isRequired,
  sample: PropTypes.object.isRequired,
  isUpload: PropTypes.bool,
};

export default function SdkDoorPanel({ door, context, onRunInApp, harness }) {
  const install = sdkInstallInfo();
  const publishedCollector = useInstallCollectorUrl();
  const { ids, sample } = useDoorIds(context, publishedCollector);
  const defaultWay =
    install.label ||
    shortWayFor({ lang: "python", tries: ids.tries, rowIds: ids.rowIds }) !==
      "cli"
      ? "sdk"
      : "cli";
  // A staging build with a release-candidate wheel, or a multi-try/subset plan,
  // opens on the SDK tab directly.
  const [pickedWay, setPickedWay] = useState(null);
  const way = pickedWay ?? defaultWay;
  const [lang, setLang] = useState("python");
  const isUpload = door === "upload";
  const harnessSpec = useMemo(
    () => (harness ? harnessShortSpec({ entry: harness }) : null),
    [harness],
  );
  const shortAgent = useMemo(
    () =>
      harness
        ? shortHarnessAgentFile({
            entry: harness,
            inputColumn: ids.inputColumn,
          })
        : "",
    [harness, ids.inputColumn],
  );
  const panelIds = useMemo(
    () =>
      harness && !ids.runLabel ? { ...ids, runLabel: harness.name } : ids,
    [harness, ids],
  );
  const harnessGaps = useMemo(
    () => (harness ? harnessShortGapsLine({ entry: harness }) : null),
    [harness],
  );
  return (
    <Stack spacing={1} sx={{ pt: 1 }} data-testid={`sdk-door-${door}`}>
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        gap={1}
        flexWrap="wrap"
      >
        <Typography typography="s1" fontWeight="fontWeightMedium">
          {isUpload
            ? "Upload results"
            : harness
              ? `${harness.name} (CLI / SDK)`
              : "Your code (SDK / CLI)"}
        </Typography>
        <WayToggle way={way} onWay={setPickedWay} testId="sdk-door" />
      </Stack>
      {harness ? (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="sdk-door-harness"
        >
          {`Future AGI does not start ${harness.custom ? "your command" : harness.name}: run it on your machine with the CLI, the Python SDK, a short script or a Jupyter notebook, using its own sign-in.`}
        </Typography>
      ) : null}
      <Stack direction="row" alignItems="center" gap={1.5} flexWrap="wrap">
        {typeof onRunInApp === "function" ? (
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={onRunInApp}
            data-testid="sdk-door-run-in-app"
          >
            Run an experiment here
          </Button>
        ) : null}
        <Link
          href={YOUR_CODE_DOCS_URL}
          target="_blank"
          rel="noopener noreferrer"
          typography="s2"
          data-testid="sdk-door-docs-link"
        >
          {YOUR_CODE_DOCS_TEXT}
        </Link>
      </Stack>
      <CliSdkPanel
        way={way}
        ids={panelIds}
        lang={harness ? "python" : lang}
        onLang={setLang}
        langs={harness ? ["python"] : undefined}
        install={sdkShortInstall(install)}
        credentials={SDK_CREDENTIALS_LINE}
        testId="sdk-door"
        uploadFirst={isUpload}
        harness={harnessSpec}
        harnessAgent={shortAgent}
        standaloneLabel={
          harness
            ? "Need a standalone script without SDK (with full step tracing)?"
            : undefined
        }
      >
        {harness ? (
          <HarnessStandaloneRunner
            harness={harness}
            ids={panelIds}
            sample={sample}
            isUpload={isUpload}
          />
        ) : (
          <StandaloneRunner
            ids={panelIds}
            sample={sample}
            lang={way === "cli" ? "python" : lang}
            isUpload={isUpload}
            runId={panelIds.runId}
          />
        )}
      </CliSdkPanel>
      {harnessGaps ? (
        <Hint testId="sdk-door-harness-gaps">{harnessGaps}</Hint>
      ) : null}
    </Stack>
  );
}
SdkDoorPanel.propTypes = {
  door: PropTypes.oneOf(["code", "upload"]).isRequired,
  context: PropTypes.object,
  onRunInApp: PropTypes.func,
  /** The catalog entry of an agent harness: its agent.py comes with the script. */
  harness: PropTypes.object,
};
