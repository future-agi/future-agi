// OME-403: what the Your code card and the Upload results tile open once the
// script doors are open (sdkCommandsAvailable): `CLI | SDK`, filled with the
// dataset, experiment and evaluators the wizard holds. The CLI side is one-line
// `fagi` commands, the SDK side a snippet of about 30 lines; a short script and
// a Jupyter notebook are offered as files, never required. The full generated
// run_and_upload.py / run_and_upload.ts, which needs no SDK, stays closed under
// `Need a standalone script without SDK?`.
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
import { sampleRowsJsonl } from "./snippets/runLocal";
import { useInstallCollectorUrl } from "./snippets/installCollector";
import useDoorIds from "./useDoorIds";

/** The full runner: its install line, the file, a dry run and its command. */
function StandaloneRunner({ ids, sample, lang, isUpload, runId }) {
  const isTs = lang === "typescript";
  const fileName = isTs ? TS_FILE : PY_FILE;
  const runner = useMemo(
    () =>
      isTs
        ? traceUploadStepsTs({ entry: undefined, ids })
        : traceUploadSteps({ entry: undefined, ids }),
    [isTs, ids],
  );
  const pick = { lang, runId };
  const command = isUpload ? sdkUploadCommand(pick) : sdkRunCodeCommand(pick);
  const { rows, columns } = sample;
  const nSample = Math.min(3, rows.length);
  return (
    <>
      <Hint testId="sdk-door-standalone-about">
        {`${fileName} calls the API itself, without the Future AGI SDK client or fagi. It can also try several rows at once, cap the cost, retry failed rows and trace every call.`}
      </Hint>
      <CodeLine
        text={
          isTs ? `npm i ${npmPackages(undefined)}` : sdkInstallInfo().install
        }
        testId="sdk-door-standalone-install"
        copy="Copy install command"
      />
      <Hint testId="sdk-door-standalone-traces">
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
          testId="sdk-door-standalone-script"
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
        testId="sdk-door-standalone-command"
        copy="Copy command"
      />
      {isUpload ? (
        <Hint testId="sdk-door-line-format">
          {`Save ${fileName} above, point --agent at a function that reads your results and returns each row's output, then run the script to upload them. ${UPLOAD_LINE_FORMAT} Fields: ${UPLOAD_LINE_FIELDS.join(", ")}.`}
        </Hint>
      ) : (
        <Hint testId="sdk-door-help">
          {isTs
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
};

export default function SdkDoorPanel({ door, context, onRunInApp }) {
  const install = sdkInstallInfo();
  // A staging build with a release-candidate wheel opens on the SDK it pins.
  const [way, setWay] = useState(install.label ? "sdk" : "cli");
  const [lang, setLang] = useState("python");
  const publishedCollector = useInstallCollectorUrl();
  const { ids, sample } = useDoorIds(context, publishedCollector);
  const isUpload = door === "upload";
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
          {isUpload ? "Upload results" : "Your code (SDK / CLI)"}
        </Typography>
        <WayToggle way={way} onWay={setWay} testId="sdk-door" />
      </Stack>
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
        ids={ids}
        lang={lang}
        onLang={setLang}
        install={sdkShortInstall(install)}
        credentials={SDK_CREDENTIALS_LINE}
        testId="sdk-door"
        uploadFirst={isUpload}
      >
        <StandaloneRunner
          ids={ids}
          sample={sample}
          lang={way === "cli" ? "python" : lang}
          isUpload={isUpload}
          runId={ids.runId}
        />
      </CliSdkPanel>
    </Stack>
  );
}
SdkDoorPanel.propTypes = {
  door: PropTypes.oneOf(["code", "upload"]).isRequired,
  context: PropTypes.object,
  onRunInApp: PropTypes.func,
};
