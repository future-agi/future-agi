// Level 3 · CI (S3, options-truth L1 G2, L3 G6). One GitHub Actions file
// per run, `.github/workflows/fi-experiment-<run label>.yml`: checkout, set
// up the language, install, then the run with this run's id. What the job runs
// is a choice (CI_RUNNERS), shortest first: `fagi` on your agent file, the
// short SDK script, or the full runner with every limit. Trigger, runner and
// gate are real settings: they change the file and stay in `slot.ci`. The panel
// lists what to commit (the workflow and the files it runs, each with a
// download), the repository secrets and the FI_RUN_ID value. After the run
// is added it waits for the CI job.
import React, { useEffect, useRef } from "react";
import PropTypes from "prop-types";
import {
  Button,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ScriptBlock, { downloadText } from "./ScriptBlock";
import RecipeRow from "./recipe/RecipeRow";
import {
  CodeLine,
  Hint,
  ShortRunDownloads,
  StandaloneDisclosure,
} from "./CliSdkPanel";
import {
  CLI_INSTALL,
  cliCommands,
  shortWayFor,
  shortWayGapsLine,
} from "./snippets/sdkShort";
import {
  CI_THRESHOLD,
  CI_TRIGGERS,
  ciCommitFiles,
  ciOffer,
  ciRunnerOf,
  ciRunnersOf,
  ciSecretCommands,
  ciWorkflow,
  ciWorkflowPath,
} from "./snippets/ci";
import useScriptIds from "./recipe/useScriptIds";

/** The CI slot value with its defaults (pure). */
export function ciValueOf(v = {}) {
  const t = Number(v?.threshold);
  return {
    provider: "github",
    trigger: v?.trigger ?? "pull_request",
    threshold: Number.isFinite(t) && t >= 0 && t <= 1 ? t : CI_THRESHOLD,
    // what the job runs, once picked (ciRunnerOf has the default)
    ...(v?.runner ? { runner: v.runner } : {}),
  };
}

export default function CiConfig({
  entry,
  dataset,
  ids,
  value,
  onChange,
  limits,
  models,
  depth,
  recipe,
  flags,
}) {
  const scriptIds = useScriptIds(dataset, ids);
  const ci = ciValueOf(value?.ci ?? value);
  const emit = (patch) => onChange?.({ ci: { ...ci, ...patch } });
  // the defaults reach the draft too (the run's config names its CI file)
  const sent = useRef(false);
  useEffect(() => {
    if (sent.current || value?.ci) return;
    sent.current = true;
    onChange?.({ ci });
  }, [value?.ci, onChange, ci]);
  const modelList = (models ?? []).map((m) => m?.name ?? m?.id ?? m);
  const offer = ciOffer(entry);
  const cmdFlags = flags ?? ids?.run;
  const tries = limits?.tries ?? cmdFlags?.trials ?? scriptIds?.tries;
  const runIds = { ...scriptIds, runId: ids?.runId ?? scriptIds?.runId, tries };
  // fagi makes one try per row, so several tries start on the short script
  const runner = ciRunnerOf(
    entry,
    ci.runner ?? (shortWayFor({ tries }) === "cli" ? "cli" : "sdk"),
  );
  const runners = ciRunnersOf(entry);
  const gaps =
    runner === "standalone"
      ? null
      : shortWayGapsLine({
          way: runner,
          tries,
          limits,
          params: cmdFlags?.params,
        });
  const path = ciWorkflowPath(runIds.runLabel ?? ids?.runLabel);
  const yaml = ciWorkflow({
    entry,
    ids: runIds,
    ci,
    limits,
    models: modelList,
    depth,
    recipe,
    flags: cmdFlags,
    runner,
  });
  // the files the job runs (the workflow calls them), to commit with it
  const commit = ciCommitFiles({
    entry,
    ids: { ...runIds, run: cmdFlags },
    recipe,
    runner,
  });
  const secretLines = ciSecretCommands({
    entry,
    models: modelList,
    recipe,
    params: cmdFlags?.params,
    runId: runIds.runId,
  });
  const isHarness = entry?.kind === "harness";
  const commitRow = commit.length ? (
    <RecipeRow
      label="Commit these"
      hint={`The job runs them: commit them next to ${path}`}
    >
      <Stack
        direction="row"
        gap={0.75}
        flexWrap="wrap"
        data-testid="ci-commit-files"
      >
        {commit.map((f) => (
          <Button
            key={f.fileName}
            size="small"
            variant="outlined"
            startIcon={
              <Iconify icon="solar:download-minimalistic-linear" width={13} />
            }
            onClick={() => downloadText(f.fileName, f.text)}
            data-testid="ci-commit-download"
            sx={{ typography: "s2" }}
          >
            {`Download ${f.fileName}`}
          </Button>
        ))}
      </Stack>
    </RecipeRow>
  ) : null;
  if (!offer.ok)
    return (
      <Stack spacing={1} data-testid="ci-config">
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="ci-not-offered"
        >
          {offer.reason}
        </Typography>
      </Stack>
    );
  return (
    <Stack spacing={1} data-testid="ci-config">
      <Stack direction="row" alignItems="center" gap={1}>
        <Iconify
          icon="solar:git-branch-linear"
          width={14}
          sx={{ color: "text.secondary" }}
        />
        <Typography
          typography="s2"
          fontWeight="fontWeightMedium"
          sx={{ fontFamily: "monospace" }}
        >
          {path}
        </Typography>
      </Stack>
      <RecipeRow label="Runs on" hint="When GitHub starts the job">
        <Select
          size="small"
          value={ci.trigger}
          onChange={(e) => emit({ trigger: e.target.value })}
          sx={{ height: 30, typography: "s2", minWidth: 180 }}
          inputProps={{ "aria-label": "CI trigger" }}
          data-testid="ci-trigger"
        >
          {CI_TRIGGERS.map((t) => (
            <MenuItem key={t.id} value={t.id} sx={{ typography: "s2" }}>
              {t.label}
            </MenuItem>
          ))}
        </Select>
      </RecipeRow>
      {runners.length > 1 ? (
        <RecipeRow
          label="Runs with"
          hint={runners.find((r) => r.id === runner)?.about}
        >
          <Select
            size="small"
            value={runner}
            onChange={(e) => emit({ runner: e.target.value })}
            sx={{ height: 30, typography: "s2", minWidth: 180 }}
            inputProps={{ "aria-label": "What the CI job runs" }}
            data-testid="ci-runner"
          >
            {runners.map((r) => (
              <MenuItem key={r.id} value={r.id} sx={{ typography: "s2" }}>
                {r.label}
              </MenuItem>
            ))}
          </Select>
        </RecipeRow>
      ) : null}
      {gaps ? <Hint testId="ci-runner-gaps">{gaps}</Hint> : null}
      {entry?.kind === "voice" || runner === "sdk" ? null : (
        <RecipeRow
          label="Fail below"
          hint={
            runner === "cli"
              ? "The check fails when the mean score is lower (--fail-under)"
              : "The check fails when the pass rate is lower (--fail-under)"
          }
        >
          <TextField
            size="small"
            type="number"
            value={ci.threshold}
            onChange={(e) => emit({ threshold: Number(e.target.value) })}
            inputProps={{
              min: 0,
              max: 1,
              step: 0.05,
              "aria-label": "Fail below pass rate",
              "data-testid": "ci-threshold",
            }}
            sx={{ width: 100, "& input": { py: 0.5, typography: "s2" } }}
          />
        </RecipeRow>
      )}
      <ScriptBlock
        text={yaml}
        language="yaml"
        copyTooltip={`Copy ${path}`}
        testId="ci-yaml"
        fileName={path.split("/").pop()}
      />
      {isHarness ? (
        <>
          <RecipeRow
            label="Prefer CLI or SDK?"
            hint={`Run the harness in your own CI step, write results.jsonl, and upload with fagi (${CLI_INSTALL}) — or use a short script:`}
          >
            <Stack spacing={0.75}>
              <CodeLine
                text={cliCommands(runIds).upload}
                testId="ci-harness-upload-command"
                copy="Copy upload command"
              />
              <ShortRunDownloads
                ids={runIds}
                lang="python"
                testId="ci-harness"
              />
            </Stack>
          </RecipeRow>
          {commitRow ? (
            <StandaloneDisclosure
              testId="ci-harness"
              label="Need the standalone harness runner (run_harness_and_upload.py)?"
            >
              {commitRow}
            </StandaloneDisclosure>
          ) : null}
        </>
      ) : (
        commitRow
      )}
      {runner === "cli" ? (
        <RecipeRow
          label="No agent in this repo?"
          hint="Run a prompt saved in Future AGI from the job instead: it starts a new experiment"
        >
          <CodeLine
            text={`${cliCommands(runIds).platform} --fail-under ${ci.threshold}`}
            testId="ci-platform-command"
            copy="Copy command"
          />
        </RecipeRow>
      ) : null}
      {/* L3 G6 (fix 6): the one key row in CI mode. The job reads GitHub
          repository secrets (its env lists them), never Workspace secrets,
          so the model key is set here with gh, next to FI_RUN_ID. */}
      <RecipeRow
        label="Secrets and run id"
        hint="Repository secrets the job reads (the model key too), and this run's id"
      >
        <ScriptBlock
          text={secretLines}
          language="bash"
          copyTooltip="Copy the gh commands"
          testId="ci-secret-commands"
          dense
        />
      </RecipeRow>
      <Typography typography="s2" color="text.secondary">
        After you add the run, it waits for the CI job; each row lands as the
        job uploads it.
      </Typography>
    </Stack>
  );
}

CiConfig.propTypes = {
  entry: PropTypes.object,
  mode: PropTypes.string,
  value: PropTypes.object,
  onChange: PropTypes.func,
  dataset: PropTypes.object,
  ids: PropTypes.shape({
    datasetId: PropTypes.string,
    runLabel: PropTypes.string,
    runId: PropTypes.string,
    token: PropTypes.string,
    run: PropTypes.object,
  }),
  limits: PropTypes.object,
  models: PropTypes.array,
  depth: PropTypes.string,
  /** A harness's recipe: its install line, Node setup and model key. */
  recipe: PropTypes.object,
  /** The form's command flags (runFlagsOf); defaults to ids.run. */
  flags: PropTypes.object,
  onEstimate: PropTypes.func,
  onTryResult: PropTypes.func,
  /** Additive (Ra): the Rerun dialog renders the recipe compactly. */
  compact: PropTypes.bool,
};
