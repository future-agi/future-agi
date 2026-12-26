// OME-403: what the Your code card and the Upload results tile open once the
// script doors are open (sdkCommandsAvailable): the install line, how the
// script signs in, the generated run_and_upload.py / run_and_upload.ts script
// filled with the dataset and experiment the wizard holds, and the command
// that runs the script.
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Link,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CopyButton from "src/sections/common/ux/CopyButton";
import {
  SDK_CREDENTIALS_LINE,
  UPLOAD_LINE_FIELDS,
  UPLOAD_LINE_FORMAT,
  YOUR_CODE_DOCS_TEXT,
  YOUR_CODE_DOCS_URL,
  sdkInstallInfo,
  sdkRunCodeCommand,
  sdkUploadCommand,
} from "src/sections/develop-detail/Experiment/sdkRunner";
import ScriptBlock, { downloadText } from "./ScriptBlock";
import { PY_FILE, traceUploadSteps } from "./snippets/python";
import { TS_FILE, npmPackages, traceUploadStepsTs } from "./snippets/typescript";
import {
  HARNESS_AGENT_FILE,
  harnessAgentFile,
  harnessInstallLine,
} from "./snippets/harnessAgent";
import { sampleRowsJsonl } from "./snippets/runLocal";
import { useInstallCollectorUrl } from "./snippets/installCollector";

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

export default function SdkDoorPanel({ door, context, onRunInApp, harness }) {
  const [picked, setLang] = useState("python");
  // A harness comes with its agent.py, which the Python runner calls.
  const lang = harness ? "python" : picked;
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
  const publishedCollector = useInstallCollectorUrl();
  const collectorUrl = c.collectorUrl || publishedCollector;
  const isTs = lang === "typescript";
  const isUpload = door === "upload";
  const fileName = isTs ? TS_FILE : PY_FILE;
  const runner = useMemo(() => {
    const ids = {
      datasetId,
      datasetName,
      experimentId,
      runLabel,
      inputColumn,
      tries,
      collectorUrl,
      globalTracer: Boolean(harness),
    };
    return isTs
      ? traceUploadStepsTs({ entry: undefined, ids })
      : traceUploadSteps({ entry: undefined, ids });
  }, [
    isTs,
    datasetId,
    datasetName,
    experimentId,
    runLabel,
    inputColumn,
    tries,
    collectorUrl,
    harness,
  ]);
  const agentFile = useMemo(
    () => (harness ? harnessAgentFile({ entry: harness, inputColumn }) : null),
    [harness, inputColumn],
  );
  const harnessInstall = harness ? harnessInstallLine(harness) : null;
  const install = isTs
    ? { install: `npm i ${npmPackages(undefined)}` }
    : sdkInstallInfo();
  const pick = { lang, runId: c.runId };
  const command = isUpload ? sdkUploadCommand(pick) : sdkRunCodeCommand(pick);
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
              ? `${harness.name}, run by your code`
              : "Your code (SDK / CLI)"}
        </Typography>
        {harness ? null : (
          <ToggleButtonGroup
            size="small"
            exclusive
            value={lang}
            onChange={(_, next) => {
              if (next) setLang(next);
            }}
            aria-label="Script language"
            data-testid="sdk-door-lang"
          >
            <ToggleButton value="python" data-testid="sdk-door-lang-python">
              Python
            </ToggleButton>
            <ToggleButton
              value="typescript"
              data-testid="sdk-door-lang-typescript"
            >
              TypeScript
            </ToggleButton>
          </ToggleButtonGroup>
        )}
      </Stack>
      {harness ? (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="sdk-door-harness"
        >
          {`Future AGI does not start ${harness.custom ? "your command" : harness.name}: the script runs it on your machine, once per row, with its own sign-in, and uploads each answer as a run on this dataset.`}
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
      {install.label ? (
        <Typography
          typography="s2"
          fontWeight="fontWeightMedium"
          data-testid="sdk-door-rc-label"
        >
          {install.label}
        </Typography>
      ) : null}
      <Line
        text={install.install}
        testId="sdk-door-install"
        copy="Copy install command"
      />
      {install.sha256Line ? (
        <Typography
          typography="s2"
          color="text.secondary"
          sx={{ fontFamily: "monospace", overflowWrap: "anywhere" }}
          data-testid="sdk-door-sha256"
        >
          {install.sha256Line}
        </Typography>
      ) : null}
      {install.httpsLine ? (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="sdk-door-https"
        >
          {install.httpsLine}
        </Typography>
      ) : null}
      <Typography
        typography="s2"
        color="text.secondary"
        data-testid="sdk-door-credentials"
      >
        {SDK_CREDENTIALS_LINE}
      </Typography>
      {harnessInstall ? (
        <Line
          text={harnessInstall}
          testId="sdk-door-harness-install"
          copy={`Copy the ${harness.name} install command`}
        />
      ) : null}
      {agentFile ? (
        <>
          <Typography typography="s2" color="text.secondary">
            {`Save both files in one folder. ${HARNESS_AGENT_FILE} runs ${harness.custom ? "your command" : harness.name}; set AGENT_WORKDIR to the repository each try should work on.`}
          </Typography>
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
        </>
      ) : null}
      <Box sx={{ maxHeight: 320, overflow: "auto", minWidth: 0 }}>
        <ScriptBlock
          text={runner.file}
          language={lang}
          copyTooltip={`Copy ${fileName}`}
          fileName={fileName}
          testId="sdk-door-script"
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
            {`Save alongside ${fileName} for --dry-run (no API keys needed).`}
          </Typography>
        </Stack>
      ) : null}
      <Line text={command} testId="sdk-door-command" copy="Copy command" />
      {isUpload ? (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="sdk-door-line-format"
        >
          {`Save ${fileName} above, point --agent at a function that reads your results and returns each row's output, then run the script to upload them. ${UPLOAD_LINE_FORMAT} Fields: ${UPLOAD_LINE_FIELDS.join(", ")}.`}
        </Typography>
      ) : (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="sdk-door-help"
        >
          {harness
            ? null
            : isTs
              ? `Save ${fileName} above and pass --agent file.ts:target (for example src/app.ts:target) when running the script. `
              : `Save ${fileName} above and pass --agent file.py:target (for example agent.py:graph) when running the script. `}
          {`Try one row first: ${runner.tryCommand}`}
        </Typography>
      )}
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
