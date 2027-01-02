import {
  SDK_CREDENTIALS_LINE,
  YOUR_CODE_DOCS_TEXT,
  YOUR_CODE_DOCS_URL,
  sdkInstallInfo,
  sdkShortInstall,
} from "./sdkRunner";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Collapse,
  Divider,
  Link,
  Stack,
  Typography,
} from "@mui/material";
import CopyButton from "src/sections/common/ux/CopyButton";
import { useNavigate, useParams } from "react-router";
import Iconify from "src/components/iconify";
import RunLetterBadge from "./RunLetterBadge";
import { useQueryClient } from "@tanstack/react-query";
import PathTabs from "src/sections/common/RunSources/PathTabs";
import TodayStatus, {
  PersistedRunStatus,
} from "src/sections/common/RunSources/TodayStatus";
import RunLedgerLine from "./RunLedgerLine";
import SourceLogo from "src/sections/common/RunSources/SourceLogo";
import { catalogEntry } from "src/sections/common/RunSources/catalog";
import { npmPackages } from "src/sections/common/RunSources/snippets/typescript";
import { rowColumnsOf } from "src/sections/common/RunSources/snippets/runLocal";
import { useDatasetKind } from "src/sections/common/Datasets/datasetKind";
import { useRunExperimentStore } from "../states";
import {
  ciStepsOf,
  ciWorkflowPathOf,
  commandArgsOf,
  waitNounOf,
  waitNounOfAll,
  waitingOf,
  waitTitleOf,
} from "./waitingModel";
import ScriptBlock, {
  downloadText,
} from "src/sections/common/RunSources/ScriptBlock";
import {
  CodeLine,
  Hint,
  ShortRunDownloads,
  StandaloneDisclosure,
} from "src/sections/common/RunSources/CliSdkPanel";
import { fileFor } from "src/sections/common/RunSources/snippets";
import { RUNNER_FILES } from "src/sections/common/RunSources/snippets/lines";
import {
  HARNESS_FILE,
  steps as harnessSteps,
} from "src/sections/common/RunSources/snippets/prototypeHarness";
import {
  harnessShortSpec,
  shortHarnessAgentFile,
} from "src/sections/common/RunSources/snippets/harnessAgent";
import {
  CLI_INSTALL,
  CLI_NEEDS,
  CLI_RESULTS_LINE,
  CLI_TARGET_LINE,
  PY_SDK_INSTALL,
  cliCommands,
  cliSignIn,
  shortScript,
} from "src/sections/common/RunSources/snippets/sdkShort";

/**
 * L2 G3 (L4): a CI run's `How to run` is the workflow's own setup (the
 * file, the secrets and the variable its YAML reads), never the local
 * runner. The names come from the workflow text itself.
 */
const CiHowToRun = ({ yaml }) => {
  const [open, setOpen] = useState(false);
  const steps = ciStepsOf(yaml);
  return (
    <Stack spacing={0.75} data-testid="ci-how-to-run">
      <Stack direction="row" alignItems="center" gap={0.75}>
        <Box
          component="code"
          sx={{
            flex: 1,
            minWidth: 0,
            px: 1,
            py: 0.5,
            borderRadius: 0.5,
            bgcolor: "background.neutral",
            typography: "s2",
            fontFamily: "monospace",
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          {ciWorkflowPathOf(yaml)}
        </Box>
        <CopyButton value={yaml ?? ""} tooltip="Copy the workflow" />
        <Link
          component="button"
          type="button"
          typography="s2"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          data-testid="how-to-run"
          sx={{ whiteSpace: "nowrap" }}
        >
          {open ? "Hide how to run" : "How to run"}
        </Link>
      </Stack>
      <Collapse in={open} unmountOnExit>
        <Box component="ol" sx={{ m: 0, pl: 2.5, typography: "s2" }}>
          {steps.map((t) => (
            <li key={t}>{t}</li>
          ))}
        </Box>
      </Collapse>
    </Stack>
  );
};
CiHowToRun.propTypes = { yaml: PropTypes.string };

/**
 * What the workflow needs besides itself: the files it runs (to commit) and
 * the `gh` lines that set its secrets and this run's id.
 */
const CiSetup = ({ commit, setup }) => (
  <Stack spacing={0.75} data-testid="ci-setup">
    <Hint>Commit these files with the workflow; the job runs them:</Hint>
    <Stack direction="row" gap={0.75} flexWrap="wrap">
      {commit.map((f) => (
        <Button
          key={f.fileName}
          size="small"
          variant="outlined"
          startIcon={
            <Iconify icon="solar:download-minimalistic-linear" width={14} />
          }
          onClick={() => downloadText(f.fileName, f.text)}
          data-testid="ci-setup-download"
          sx={{ typography: "s2" }}
        >
          {`Download ${f.fileName}`}
        </Button>
      ))}
    </Stack>
    <Hint>
      Set the repository secrets and this run&apos;s id, so the job fills this
      run:
    </Hint>
    <CodeLine text={setup} testId="ci-setup-commands" copy="Copy gh commands" />
  </Stack>
);
CiSetup.propTypes = {
  commit: PropTypes.arrayOf(PropTypes.object).isRequired,
  setup: PropTypes.string.isRequired,
};

/**
 * The commands are held: keep the run command slot and point to Your code's
 * runner, with no line to copy.
 */
const CommandUnavailable = ({ text }) => (
  <Stack
    direction="row"
    alignItems="center"
    flexWrap="wrap"
    gap={1}
    data-testid="run-command-unavailable"
  >
    <Typography typography="s2" fontWeight="fontWeightMedium">
      Run command
    </Typography>
    <Typography typography="s2" color="text.secondary" data-not-in-release="">
      {text}
    </Typography>
    <Link
      href={YOUR_CODE_DOCS_URL}
      target="_blank"
      rel="noopener noreferrer"
      typography="s2"
      data-testid="run-command-docs-link"
    >
      {YOUR_CODE_DOCS_TEXT}
    </Link>
  </Stack>
);
CommandUnavailable.propTypes = { text: PropTypes.string.isRequired };

/** Fill the run with a results file: the line, its install and its format. */
const UploadResults = ({ ids }) => (
  <Stack spacing={0.75}>
    <CodeLine
      text={cliCommands(ids).upload}
      testId="run-upload-command"
      copy="Copy upload command"
    />
    <Hint>{CLI_RESULTS_LINE}</Hint>
    <CodeLine
      text={CLI_INSTALL}
      testId="run-upload-install"
      copy="Copy install command"
    />
    <Hint>
      {`Sign in with ${cliSignIn()}, or set FI_API_KEY and FI_SECRET_KEY in that shell. ${CLI_NEEDS}`}
    </Hint>
  </Stack>
);
UploadResults.propTypes = { ids: PropTypes.object.isRequired };

/**
 * A harness run on the user's machine: starts with CLI + short script /
 * Jupyter notebook + results upload, with the standalone runner collapsed.
 */
const HarnessRun = ({ entry, ids, recipe, command }) => {
  const harnessSpec = useMemo(
    () => harnessShortSpec({ entry, recipe }),
    [entry, recipe],
  );
  const shortAgent = useMemo(
    () =>
      shortHarnessAgentFile({
        entry,
        recipe,
        inputColumn: ids?.inputColumn,
      }),
    [entry, recipe, ids?.inputColumn],
  );
  const steps = useMemo(
    () => harnessSteps({ entry, ids: { ...ids, recipe } }),
    [entry, ids, recipe],
  );
  const codeOf = (id) => steps.find((s) => s.id === id)?.code ?? "";
  return (
    <Stack spacing={0.75}>
      <CodeLine
        text={cliCommands(ids).local}
        testId="run-command-line"
        copy="Copy command"
      />
      <Hint testId="run-command-about">
        {`Save the short agent.py wrapper below and run this command in its folder to run ${entry.name} on every row and fill this run.`}
      </Hint>
      <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
        <Button
          size="small"
          variant="outlined"
          onClick={() => downloadText("agent.py", shortAgent, "text/x-python")}
          startIcon={
            <Iconify icon="solar:download-minimalistic-linear" width={14} />
          }
          data-testid="run-harness-agent-download"
          sx={{ typography: "s2" }}
        >
          Download agent.py
        </Button>
        <CopyButton value={shortAgent} tooltip="Copy short agent.py" />
      </Stack>
      {harnessSpec.install ? (
        <CodeLine
          text={harnessSpec.install}
          testId="run-harness-cli-install"
          copy={`Copy the ${entry.name} install command`}
        />
      ) : null}
      <ShortRunDownloads
        ids={ids}
        lang="python"
        harness={harnessSpec}
        testId="run-harness"
      />
      <Typography typography="s2" fontWeight="fontWeightMedium">
        Already have the results?
      </Typography>
      <UploadResults ids={ids} />
      <StandaloneDisclosure
        testId="run-harness"
        label={`Need the standalone harness runner (${HARNESS_FILE})?`}
      >
        <CodeLine
          text={command}
          testId="run-standalone-command"
          copy="Copy command"
        />
        <Hint>
          {`Download ${HARNESS_FILE}, then run this command in its folder. It runs ${entry.name} on every row and fills this run; the run's id is already in the file.`}
        </Hint>
        <Button
          size="small"
          variant="outlined"
          onClick={() => downloadText(HARNESS_FILE, codeOf("file"))}
          startIcon={
            <Iconify icon="solar:download-minimalistic-linear" width={14} />
          }
          data-testid="run-harness-download"
          sx={{ typography: "s2", alignSelf: "flex-start" }}
        >
          {`Download ${HARNESS_FILE}`}
        </Button>
        <CodeLine
          text={codeOf("install")}
          testId="run-install-line"
          copy="Copy install commands"
        />
        <Hint testId="run-credentials">{SDK_CREDENTIALS_LINE}</Hint>
      </StandaloneDisclosure>
    </Stack>
  );
};
HarnessRun.propTypes = {
  entry: PropTypes.object.isRequired,
  ids: PropTypes.object.isRequired,
  recipe: PropTypes.object,
  command: PropTypes.string.isRequired,
};

/**
 * R4 (lane Ra): a Trace + upload run created from Level 3 keeps the same
 * two path tabs and the same complete script (the ids were reserved, so
 * nothing changed), with the checklist waiting for its uploads.
 */
const R4RunWaiting = ({
  run,
  r4,
  datasetId,
  experimentId,
  launched,
  onOpen,
}) => {
  const entry = catalogEntry(r4.entryId);
  const form = r4.form ?? "upload";
  const [view, setView] = useState(r4.view ?? "cli");
  const [lang, setLang] = useState(r4.lang ?? entry?.languages?.[0]);
  // IT-R1 G1 P5: the draft's checklist carries over (a passed T1 stays
  // passed); the clock runs from when the user copied the command, or now
  // (the run is added).
  const [arrival, setArrival] = useState(r4.arrival ?? null);
  const [openedAt] = useState(() => r4.startedAtMs ?? Date.now());
  const queryClient = useQueryClient();
  const { kind: datasetKind } = useDatasetKind(datasetId);
  // IT-R2 G1 P2 (rule 18): the numbered setup lives in the run panel; here
  // the state, the command with Copy, and `How to run` (the same steps,
  // collapsed).
  const [howOpen, setHowOpen] = useState(false);
  const markIn = (a) => {
    const st = useRunExperimentStore.getState();
    if (st.launched)
      st.setLaunched({
        ...st.launched,
        resultsIn: {
          ...(st.launched.resultsIn ?? {}),
          // options-truth L3 G3 (cost cap, made by G8): keep the tries
          // planned and the stop, so the drawer title says the run stopped.
          [run.run_id]: {
            done: a.uploaded,
            total: a.total ?? a.uploaded,
            stop_line: a.stop_line ?? null,
            rows_done: a.rows_done ?? null,
            rows_total: a.rows_total ?? null,
          },
        },
      });
  };
  useEffect(() => {
    // A draft whose simulated rows were all in before Run: results are in.
    if (r4.arrival?.finished) markIn(r4.arrival);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const ids = {
    datasetId,
    datasetName: launched.datasetName,
    experimentId,
    runId: run.run_id,
    runLabel: run.label,
    inputColumn: launched.inputColumn,
    tries: launched.trials,
    agentName: r4.agentName,
    keys: launched.keys,
    sandbox: r4.sandbox ?? null,
    columns: rowColumnsOf(launched.sample?.columns),
  };
  // How this run waits, by its mode (local / ci / sandbox; S2 stand-ins).
  const wait = waitingOf(run, r4, {
    datasetId,
    datasetName: launched.datasetName,
    experimentId,
    inputColumn: launched.inputColumn,
  });
  const runCfg = r4.config ?? run.config ?? {};
  // L5 (I6): the run's own flags (tries, at a time, cap, time limit,
  // changed params, picked rows) ride on every command this panel prints.
  const args = commandArgsOf({ ...run, config: runCfg });
  ids.run = args.flags;
  ids.tries = args.tries;
  const sandbox = wait?.mode === "sandbox";
  const ciOpen = wait?.mode === "ci" && !arrival?.finished;
  // The same line the experiment banner, the tray and Review print.
  const command = wait?.mode === "local" ? wait.command : null;
  const rowNoun = datasetKind === "task_suite" ? "task" : "row";
  return (
    <Stack spacing={1.5} data-testid="r4-run-waiting">
      <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
        <SourceLogo entry={entry} size={20} />
        <Typography typography="s1" fontWeight="fontWeightSemiBold">
          {run.label} · {r4.runName ?? run.name}
        </Typography>
        {wait ? (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="r4-waiting-title"
          >
            {waitTitleOf(wait, arrival)}
          </Typography>
        ) : null}
      </Box>
      {ciOpen && wait.unavailable ? (
        <CommandUnavailable text={wait.unavailable} />
      ) : null}
      {ciOpen && wait.command ? (
        <ScriptBlock
          text={wait.command}
          language="yaml"
          copyTooltip="Copy the workflow"
          testId="r4-waiting-ci-yaml"
          fileName={ciWorkflowPathOf(wait.command).split("/").pop()}
        />
      ) : null}
      <TodayStatus
        as={sandbox ? "sandbox" : wait?.as ?? "terminal"}
        // L2 G3 (L4): a sandbox run starts itself; the panel follows it.
        follow={sandbox}
        waitingText={sandbox ? wait.title : undefined}
        config={r4.config}
        inlineSimulate={Boolean(wait?.simulate)}
        datasetId={datasetId}
        entryId={r4.entryId}
        runId={run.run_id}
        rowCount={launched.examples ?? undefined}
        rowNoun={rowNoun}
        openedAtMs={openedAt}
        arrival={arrival}
        simulateRows="all"
        tries={launched.trials}
        onArrival={(a) => {
          setArrival(a);
          if (a?.finished) markIn(a);
          queryClient.invalidateQueries({
            queryKey: ["develop", "dataset-runs", datasetId],
          });
        }}
        // The panel's footer holds the one next step (Open results).
        openResultsReason={null}
      />
      <RunLedgerLine
        experimentId={experimentId}
        runId={run.run_id}
        noun={rowNoun}
      />
      {ciOpen && wait.command ? (
        <>
          <CiSetup commit={wait.commit} setup={wait.setup} />
          <CiHowToRun yaml={wait.command} />
        </>
      ) : null}
      {entry && command && !arrival?.finished ? (
        <Stack
          direction="row"
          alignItems="center"
          gap={0.75}
          sx={{ minWidth: 0 }}
          data-testid="run-command-line"
        >
          <Box
            component="code"
            sx={{
              minWidth: 0,
              flex: 1,
              px: 1,
              py: 0.5,
              borderRadius: 0.5,
              bgcolor: "background.neutral",
              typography: "s2",
              fontFamily: "monospace",
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
            title={command ?? undefined}
          >
            {command}
          </Box>
          <CopyButton value={command ?? ""} tooltip="Copy command" />
          <Link
            component="button"
            type="button"
            typography="s2"
            onClick={() => setHowOpen((v) => !v)}
            aria-expanded={howOpen}
            data-testid="how-to-run"
            sx={{ whiteSpace: "nowrap" }}
          >
            {howOpen ? "Hide how to run" : "How to run"}
          </Link>
        </Stack>
      ) : null}
      {entry && command ? (
        <Collapse in={howOpen} unmountOnExit>
          <PathTabs
            rowNoun={rowNoun}
            entry={entry}
            form={form}
            view={view}
            onView={setView}
            lang={lang}
            onLang={setLang}
            sample={launched.sample}
            ids={ids}
          />
        </Collapse>
      ) : null}
    </Stack>
  );
};
R4RunWaiting.propTypes = {
  run: PropTypes.object.isRequired,
  r4: PropTypes.object.isRequired,
  datasetId: PropTypes.string,
  experimentId: PropTypes.string,
  launched: PropTypes.object.isRequired,
  onOpen: PropTypes.func,
};

/** The full script for this run: its file, install line, start and retry. */
const StandaloneRun = ({ entry, ids, lang, commands }) => {
  const ts = lang === "typescript";
  const file = useMemo(
    () => fileFor({ entryId: entry?.id, lang, ids }),
    [entry?.id, lang, ids],
  );
  const fileName = ts ? RUNNER_FILES.typescript : RUNNER_FILES.python;
  return (
    <>
      <Hint testId="run-standalone-about">
        {`${fileName} calls the API itself, without the Future AGI SDK client or fagi. It can also retry only the failed rows. Replace the file:export target with your own runnable.`}
      </Hint>
      <Button
        size="small"
        variant="outlined"
        onClick={() => downloadText(fileName, file)}
        startIcon={
          <Iconify icon="solar:download-minimalistic-linear" width={14} />
        }
        data-testid="run-standalone-download"
        sx={{ typography: "s2", alignSelf: "flex-start" }}
      >
        {`Download ${fileName}`}
      </Button>
      <CodeLine
        text={ts ? `npm i ${npmPackages(entry)}` : sdkInstallInfo().install}
        testId="run-standalone-install"
        copy="Copy install command"
      />
      <CodeLine
        text={commands.command}
        testId="run-standalone-command"
        copy="Copy command"
      />
      <Hint>Retry only the failed rows:</Hint>
      <CodeLine
        text={commands.resumeCommand}
        testId="resume-command-line"
        copy="Copy retry command"
      />
    </>
  );
};
StandaloneRun.propTypes = {
  entry: PropTypes.object,
  ids: PropTypes.object.isRequired,
  lang: PropTypes.string.isRequired,
  commands: PropTypes.object.isRequired,
};

// Local framework and harness runs read their persisted header/items directly. Do not mount
// the prototype activity/ledger or invalidate the launch-held run catalogue.
const LocalRunWaiting = ({ run, r4, launched, datasetId }) => {
  const entry = catalogEntry(r4.entryId);
  const wait = waitingOf(run, r4, {
    datasetId,
    experimentId: launched.experimentId,
  });
  const lang = wait?.scriptLang ?? r4.lang ?? entry?.languages?.[0] ?? "python";
  // The short script is Python's own SDK install (or a staging build's pinned
  // wheel); the CLI and TypeScript carry their install line themselves.
  const install =
    wait?.way === "script" && lang !== "typescript"
      ? sdkShortInstall(sdkInstallInfo())
      : { install: wait?.install };
  const key = JSON.stringify({
    datasetId,
    datasetName: launched.datasetName,
    experimentId: launched.experimentId,
    runId: run.run_id,
    runLabel: run.label,
    inputColumn: launched.inputColumn,
    tries: (r4.config ?? run.config)?.limits?.tries ?? run.trials,
    rowIds: run.row_ids,
  });
  const ids = useMemo(() => JSON.parse(key), [key]);
  const markIn = useCallback(
    (arrival) => {
      const st = useRunExperimentStore.getState();
      if (!st.launched?.runs?.some((item) => item.run_id === run.run_id))
        return;
      const previous = st.launched.resultsIn?.[run.run_id];
      if (
        previous?.done === arrival.uploaded &&
        previous?.total === arrival.total &&
        previous?.status === arrival.status
      )
        return;
      st.setLaunched({
        ...st.launched,
        resultsIn: {
          ...st.launched.resultsIn,
          [run.run_id]: {
            done: arrival.uploaded,
            total: arrival.total,
            status: arrival.status,
          },
        },
      });
    },
    [run.run_id],
  );
  return (
    <Stack spacing={1.5} data-testid="local-run-waiting">
      <Stack direction="row" alignItems="center" gap={1}>
        <SourceLogo entry={entry} size={20} />
        <Typography typography="s1" fontWeight="fontWeightSemiBold">
          {run.label} · {r4.runName ?? run.name}
        </Typography>
      </Stack>
      <PersistedRunStatus
        key={run.run_id}
        runId={run.run_id}
        onArrival={markIn}
      />
      {wait?.command && wait.way === "harness" ? (
        <HarnessRun
          entry={entry}
          ids={ids}
          recipe={r4.slot?.harness ?? (r4.config ?? run.config)?.harness}
          command={wait.command}
        />
      ) : wait?.command ? (
        <Stack spacing={0.75}>
          <CodeLine
            text={wait.command}
            testId="run-command-line"
            copy="Copy command"
          />
          <Hint testId="run-command-about">
            {wait.way === "cli"
              ? `${CLI_TARGET_LINE} The results fill this run.`
              : `Download ${wait.fileName} below, put the call to your agent in it, then run this command. The run's id is already in the file.`}
          </Hint>
          <CodeLine
            text={install.install}
            testId="run-install-line"
            copy="Copy install command"
          />
          {wait.way === "cli" ? (
            <CodeLine
              text={PY_SDK_INSTALL}
              testId="run-python-install-line"
              copy="Copy Python SDK install command"
            />
          ) : null}
          {install.label ? (
            <Typography
              typography="s2"
              fontWeight="fontWeightMedium"
              data-testid="run-install-rc-label"
            >
              {install.label}
            </Typography>
          ) : null}
          {install.sha256Line ? (
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ fontFamily: "monospace", overflowWrap: "anywhere" }}
              data-testid="run-install-sha256"
            >
              {install.sha256Line}
            </Typography>
          ) : null}
          {install.httpsLine ? (
            <Hint testId="run-install-https">{install.httpsLine}</Hint>
          ) : null}
          <Hint testId="run-credentials">
            {wait.way === "cli"
              ? `Sign in with ${cliSignIn()}, or set FI_API_KEY and FI_SECRET_KEY in that shell. ${CLI_NEEDS} On an older release, use the standalone script below.`
              : `${SDK_CREDENTIALS_LINE}${install.label ? "" : ` ${shortScript({ lang }).needs} On an older release, use the standalone script below.`}`}
          </Hint>
          <ShortRunDownloads ids={ids} lang={lang} testId="run" />
          <Hint>
            This page only reads results; Retry does not execute your code.
          </Hint>
          <StandaloneDisclosure testId="run">
            <StandaloneRun
              entry={entry}
              ids={ids}
              lang={lang}
              commands={wait.standalone}
            />
          </StandaloneDisclosure>
        </Stack>
      ) : wait?.unavailable ? (
        <CommandUnavailable text={wait.unavailable} />
      ) : null}
    </Stack>
  );
};
LocalRunWaiting.propTypes = {
  run: PropTypes.object.isRequired,
  r4: PropTypes.object.isRequired,
  launched: PropTypes.object.isRequired,
  datasetId: PropTypes.string,
};

const RunUpload = ({ run, datasetId }) => {
  const wait = waitingOf({ target_type: "external", ...run }, null, {
    datasetId,
  });
  return (
    <Stack spacing={1}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
        <RunLetterBadge letter={run.label.replace(/^#\d+/, "")} />
        <Typography typography="s1" fontWeight="fontWeightMedium">
          {run.label} · {run.name}
        </Typography>
        <Typography typography="s2" color="text.secondary">
          {`${run.label} waits for ${waitNounOf({ target_type: "external", ...run })}`}
        </Typography>
      </Box>
      {wait?.mode === "upload" && wait.command ? (
        <UploadResults ids={{ datasetId, runId: run.run_id }} />
      ) : null}
    </Stack>
  );
};
RunUpload.propTypes = {
  run: PropTypes.object.isRequired,
  datasetId: PropTypes.string,
};

/**
 * Last panel of a create whose runs are all From code (PRODUCT-SPEC §3.8):
 * the snippets now carry the real experiment and run ids.
 */
const WaitingForResultsPanel = ({ launched, onDone }) => {
  const navigate = useNavigate();
  const resultsIn = Object.values(launched?.resultsIn ?? {});
  const allIn =
    resultsIn.length > 0 && resultsIn.length >= (launched?.runs ?? []).length;
  const { dataset: datasetId } = useParams();
  const { experimentId, ordinal, runs = [], examples, trials = 1 } = launched;
  const openExperiment = () => {
    onDone();
    navigate(`/dashboard/develop/experiment/${experimentId}/data`);
  };
  // R4 (lane Ra): runs added from Level 3 keep their path tabs.
  const r4 = launched.r4 ?? [];
  const kindOf = (i) => catalogEntry(r4[i]?.entryId)?.kind;
  const localRuns = runs.map(
    (run, i) =>
      ["code", "harness"].includes(kindOf(i)) &&
      waitingOf(run, r4[i])?.mode === "local",
  );
  const onlyLocal =
    runs.length > 0 && localRuns.every((on, i) => on && kindOf(i) === "code");
  if (r4.some(Boolean))
    return (
      <Stack spacing={2} sx={{ flex: 1, overflowY: "auto", pb: 2, pr: 1 }}>
        {runs.map((run, i) => (
          <React.Fragment key={run.run_id}>
            {i > 0 ? <Divider /> : null}
            {localRuns[i] ? (
              <LocalRunWaiting
                run={run}
                r4={r4[i]}
                launched={launched}
                datasetId={datasetId}
              />
            ) : r4[i] ? (
              <R4RunWaiting
                run={run}
                r4={r4[i]}
                datasetId={datasetId}
                experimentId={experimentId}
                launched={launched}
                onOpen={openExperiment}
              />
            ) : (
              <RunUpload run={run} datasetId={datasetId} />
            )}
          </React.Fragment>
        ))}
        <Box
          sx={{ display: "flex", justifyContent: "flex-end", gap: 1.5, pt: 1 }}
        >
          <Button variant="outlined" onClick={onDone} sx={{ minWidth: 120 }}>
            Done
          </Button>
          {!onlyLocal ? (
            <Button
              variant="contained"
              color="primary"
              sx={{ minWidth: 143 }}
              onClick={openExperiment}
              data-testid="open-experiment"
            >
              {allIn ? "Open results" : "Open experiment"}
            </Button>
          ) : null}
        </Box>
      </Stack>
    );
  return (
    <Stack spacing={2} sx={{ flex: 1, overflowY: "auto", pb: 2 }}>
      <Box
        sx={{
          display: "flex",
          gap: 1.25,
          alignItems: "flex-start",
          p: 1.5,
          borderRadius: 0.5,
          bgcolor: "status.info.bg",
          border: "1px solid",
          borderColor: "status.info.border",
        }}
      >
        <Iconify
          icon="solar:hourglass-linear"
          width={18}
          sx={{ color: "status.info.fg", mt: 0.25 }}
        />
        <Box>
          <Typography typography="s1" fontWeight="fontWeightSemiBold">
            {`Experiment #${ordinal} is waiting for ${waitNounOfAll(runs)}`}
          </Typography>
          <Typography typography="s2" color="text.secondary">
            {runs.length === 1
              ? "Its run expects"
              : `Its ${runs.length} runs expect`}{" "}
            {examples != null ? `${examples} examples` : "every example"}
            {trials > 1 ? ` × ${trials} trials` : ""} from {waitNounOfAll(runs)}
            . Each upload moves a run to Running, then Scoring, then Completed.
          </Typography>
        </Box>
      </Box>
      {runs.map((run, i) => (
        <React.Fragment key={run.run_id}>
          {i > 0 ? <Divider /> : null}
          <RunUpload run={run} datasetId={datasetId} />
        </React.Fragment>
      ))}
      <Box
        sx={{ display: "flex", justifyContent: "flex-end", gap: 1.5, pt: 1 }}
      >
        <Button variant="outlined" onClick={onDone} sx={{ minWidth: 120 }}>
          Done
        </Button>
        <Button
          variant="contained"
          color="primary"
          sx={{ minWidth: 143 }}
          onClick={() => {
            onDone();
            navigate(`/dashboard/develop/experiment/${experimentId}/data`);
          }}
        >
          Open experiment
        </Button>
      </Box>
    </Stack>
  );
};

WaitingForResultsPanel.propTypes = {
  launched: PropTypes.object.isRequired,
  onDone: PropTypes.func.isRequired,
};

export default WaitingForResultsPanel;
