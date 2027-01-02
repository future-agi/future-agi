import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import ActionBar from "src/sections/common/ux/oneview/ActionBar";
import StartReviewDialog from "src/sections/develop-detail/Review/StartReviewDialog";
import PairwiseJudgeDialog from "./PairwiseJudgeDialog";
import AssignDialog from "src/sections/common/Collab/AssignDialog";
import { assignRowOrSay } from "src/sections/common/Collab/collabOffer";
import useDatasetAccess from "src/sections/common/Access/useDatasetAccess";
import { resultsCollabActions } from "./resultsCollabActions";
import { useRerunResultCells } from "src/api/develop/run-results";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import { useLocation, useNavigate } from "react-router-dom";
import { iterateHref } from "src/sections/common/Analysis/analysisLinks";
import { openRerunWithChanges } from "src/sections/common/RunSources/rerunBus";
import AddResultsToDatasetDialog from "./AddResultsToDatasetDialog";
import { canRerunHere } from "src/sections/common/Runs/runKind";
import { useExternalRunHandoff } from "src/sections/common/Runs/useExternalRunHandoff";
import { canIterate } from "../iterate/iterateModel";
import { useRescore } from "src/sections/common/Runs/useRescore";
import { rescoreAsk } from "src/sections/common/Runs/rescoreTargets";
import { scoreWithChoices } from "src/sections/common/Runs/rescoreCopyModel";
import { askFalconAboutRows } from "src/sections/common/Selection/askFalconAboutRows";
import { useSelectAllMatching } from "src/sections/common/Selection/useSelectAllMatching";
import SelectionCount from "src/sections/common/Selection/SelectionCount";
// HO results the regression check (the interface contract): the selection through the interface contract's results Download….
import { ResultsExportDialog } from "src/sections/common/export/ExportDialog";
import { resultsSelectionView } from "src/sections/common/Selection/exportSelection";

/**
 * Selection actions (PRODUCT-SPEC §3.10.8): `N selected · Add to dataset ·
 * Send to verification… · Assign to… · Comment… · Review pairwise · Re-run ▾ ·
 * Clear` (the interface contract §9 integration, M6: Send to verification opens Start review with the rows).
 */
const SelectionBar = ({
  datasetId,
  selectedRows,
  runs,
  baselineId,
  focusedRunId,
  pills,
  summary,
  readOnly,
  onClear,
  addRequest = 0,
  onAddHandled,
  onComment,
  view,
  total,
  loadedCount,
  hideEmptyLine,
}) => {
  // the interface contract: every matching row of the view on request (R3 ids_only).
  const selection = useSelectAllMatching({
    datasetId,
    view,
    selectedIds: selectedRows.map((r) => r.example_id),
    loadedCount,
    total,
  });
  const exampleIds = selection.ids;
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const [addOpen, setAddOpen] = useState(false);
  // R4 implementation (8f): `A` on the grid opens the dialog (a new request number).
  // iterate r2 G3 (P11): a request made before this bar mounted (A right
  // after X) still opens it, once (`onAddHandled` clears the request).
  useEffect(() => {
    if (addRequest > 0 && !readOnly) {
      setAddOpen(true);
      onAddHandled?.();
    }
  }, [addRequest, readOnly, onAddHandled]);
  const [reviewOpen, setReviewOpen] = useState(false);
  const [judgeOpen, setJudgeOpen] = useState(false);
  const judgeShown = isSurfaceShown("exp.pairwiseJudge");
  const experimentId = /\/experiment\/([^/]+)/.exec(pathname)?.[1];
  // the interface contract §9 (M6): Send to verification (a rubric review of the rows) and Assign to.
  const [qaOpen, setQaOpen] = useState(false);
  const [assignOpen, setAssignOpen] = useState(false);
  const [exportOpen, setExportOpen] = useState(false);
  const access = useDatasetAccess(datasetId);
  const externalRuns = runs.filter(
    (run) =>
      run.task_kind === "external" &&
      run.source !== "http" &&
      !canRerunHere(run),
  );
  const handoffDisabled =
    readOnly || access.can.run === false || access.can.download === false;
  const handoffReason = readOnly
    ? "Editors can start runs"
    : access.can.run === false
      ? access.reason?.("run")
      : access.can.download === false
        ? access.reason?.("download")
        : undefined;
  const externalHandoff = useExternalRunHandoff({
    datasetId,
    disabled: handoffDisabled,
  });
  const anchorRef = useRef(null);
  const candidate = runs.find((r) => r.run_id !== baselineId);
  // The run `Rerun with changes` iterates on: the focused one, else the
  // candidate, else the only run.
  const iterateRun =
    runs.find((r) => r.run_id === focusedRunId) ?? candidate ?? runs[0];
  // dataset integration FE-0: cells are re-run only for runs Future AGI starts itself.
  const rerunnable = runs.filter(canRerunHere);
  const rerun = useRerunResultCells(datasetId, {
    onSuccess: (_, cells) =>
      enqueueSnackbar(
        `Re-running ${cells.length} ${cells.length === 1 ? "cell" : "cells"}`,
        { variant: "success" },
      ),
  });
  const rerunCells = (runList) =>
    rerun.request(
      runList.flatMap((run) =>
        exampleIds.map((exampleId) => ({ run, exampleId })),
      ),
    );
  const n = exampleIds.length;
  // the interface contract Score with…: the selected rows of the focused run scored with one
  // eval (its own or the dataset's) in a new run; the rest is carried.
  const rescore = useRescore({ datasetId });
  const scoreRun = iterateRun && canRerunHere(iterateRun) ? iterateRun : null;
  const scoreChoices = scoreRun
    ? scoreWithChoices(scoreRun, {
        metrics: summary?.metrics ?? [],
        datasetEvals: summary?.dataset_evals ?? [],
      })
    : [];
  // One view: the selection actions fold by priority like the toolbar they
  // replace (never a second or third row at 1280).
  const actions = [
    {
      id: "addToDataset",
      // One verb with the dialog (`Add 3 rows to a dataset`): the rows are
      // copied into a new or another dataset.
      label: "Add to dataset…",
      keywords: ["add to dataset", "copy rows", "new dataset", "golden set"],
      icon: "solar:add-linear",
      priority: 2,
      disabled: readOnly,
      reason: readOnly ? "Editors can add rows to a dataset" : undefined,
      run: () => setAddOpen(true),
    },
    ...resultsCollabActions({
      n,
      readOnly,
      access,
      qaRun: iterateRun,
      onSendToQa: () => setQaOpen(true),
      // Where assigning is not offered, one info notice instead of the
      // dialog (collabOffer.js).
      onAssign: () =>
        assignRowOrSay(exampleIds, {
          open: () => setAssignOpen(true),
          say: enqueueSnackbar,
        }),
      onComment: onComment
        ? () => onComment(selectedRows[0], iterateRun?.run_id)
        : null,
    }),
    {
      id: "reviewPairwise",
      label: "Review pairwise",
      icon: "solar:scale-linear",
      priority: 2,
      disabled: !candidate,
      reason: candidate ? undefined : "Pairwise review needs two runs",
      run: () => setReviewOpen(true),
    },
    ...(judgeShown && experimentId
      ? [
          {
            id: "savedPairwiseJudgments",
            label: "Open saved judgments…",
            icon: "solar:scale-linear",
            priority: 2,
            disabled: !baselineId || !candidate,
            reason:
              !baselineId || !candidate
                ? "Choose a baseline and a second run"
                : undefined,
            run: () => setJudgeOpen(true),
          },
          {
            id: "pairwiseJudge",
            label: "Start judge job…",
            icon: "solar:scale-linear",
            priority: 2,
            disabled: readOnly || !baselineId || !candidate,
            reason: readOnly
              ? "Editors can start judge jobs"
              : !baselineId || !candidate
                ? "Choose a baseline and a second completed run"
                : undefined,
            run: () => setJudgeOpen(true),
          },
        ]
      : []),
    ...(externalRuns.length
      ? [
          {
            id: "externalHandoff",
            label: "Run again in your code…",
            icon: "solar:code-linear",
            priority: 2,
            disabled: handoffDisabled,
            reason: handoffReason,
            menu: externalRuns.flatMap((run) =>
              ["selected", "all"].map((scope) => ({
                id: `${scope}-${run.run_id}`,
                label: `${scope === "all" ? "Full run" : "Selected rows"}, ${run.label ?? run.run_id}`,
                disabled:
                  handoffDisabled ||
                  (scope === "selected" && !exampleIds.length),
                reason:
                  handoffReason ??
                  (scope === "selected" && !exampleIds.length
                    ? "Select rows first"
                    : undefined),
                run: () =>
                  externalHandoff.request(
                    run,
                    scope,
                    scope === "all" ? [] : exampleIds,
                  ),
              })),
            ),
          },
        ]
      : []),
    ...(rerunnable.length
      ? [
          {
            id: "rerun",
            label: "Re-run",
            icon: "solar:refresh-linear",
            priority: 2,
            disabled: readOnly,
            reason: readOnly ? "Editors can start runs" : undefined,
            menu: [
              {
                id: "all",
                label: "Selected rows, all runs",
                run: () => rerunCells(rerunnable),
              },
              ...rerunnable.map((run) => ({
                id: run.run_id,
                label: `Selected rows, ${run.label} only`,
                run: () => rerunCells([run]),
              })),
            ],
          },
        ]
      : []),
    ...(scoreChoices.length
      ? [
          {
            id: "scoreWith",
            label: "Score with…",
            keywords: ["re-score", "eval", "judge", "score"],
            icon: "solar:check-circle-linear",
            priority: 3,
            disabled: readOnly,
            reason: readOnly ? "Editors can score runs" : undefined,
            menu: scoreChoices.map((c) => ({
              id: `score-${c.key}`,
              label: c.label,
              run: () =>
                rescore.request(
                  c.def
                    ? rescoreAsk({
                        runs: [scoreRun],
                        defs: [c.def],
                        rowIds: exampleIds,
                      })
                    : {
                        runs: [scoreRun],
                        evalIdsOf: () => [c.id],
                        evalNames: [c.name],
                        rowIds: exampleIds,
                      },
                ),
            })),
          },
        ]
      : []),
    // options-truth G6: the dock (Test a fix) and the dialog (Rerun with
    // changes) are two doors with two names. dataset integration FE-0 (owner Q12): each
    // is absent for a run it does not apply to (no disabled dead end).
    ...(!isSurfaceShown("exp.results.iterateDock") ||
    (iterateRun && !canIterate(iterateRun))
      ? []
      : [
          {
            id: "testFix",
            label: "Test a fix on these rows",
            icon: "solar:git-branch-linear",
            priority: 3,
            disabled: readOnly || !iterateRun,
            reason: readOnly
              ? "Editors can start runs"
              : !iterateRun
                ? "Pick a run first"
                : undefined,
            run: () =>
              navigate(
                `${pathname}${iterateHref(search, {
                  runId: iterateRun.run_id,
                  scope: "rows",
                  rows: exampleIds,
                })}`,
              ),
          },
        ]),
    ...(iterateRun && !canRerunHere(iterateRun)
      ? []
      : [
          {
            id: "rerunWithChanges",
            label: "Rerun with changes…",
            icon: "solar:tuning-2-linear",
            priority: 3,
            disabled: readOnly || !iterateRun,
            reason: readOnly
              ? "Editors can start runs"
              : !iterateRun
                ? "Pick a run first"
                : undefined,
            run: () =>
              openRerunWithChanges({
                runId: iterateRun.run_id,
                scope: "rows",
                rowIds: exampleIds,
              }),
          },
        ]),
    // HO the regression check (the interface contract): exactly the selected rows, as CSV / JSON / JSONL.
    {
      id: "downloadSelection",
      label: "Download selection…",
      keywords: ["export", "csv", "json", "jsonl", "download"],
      icon: "solar:download-minimalistic-linear",
      priority: 3,
      disabled: access.can.download === false,
      reason:
        access.can.download === false ? access.reason("download") : undefined,
      run: () => setExportOpen(true),
    },
    // the interface contract: the selected rows go to Falcon by reference (ids, not text).
    {
      id: "askFalcon",
      // L7c g6 (bulk:ask-falcon, RELABEL): what it does — Falcon opens
      // with a rule-based summary of these rows' scores and failed evals
      // (no model call), the words its answer uses.
      label: `Rule-based summary of ${n === 1 ? "this row" : `these ${n} rows`} (Falcon)`,
      keywords: ["falcon", "explain", "why", "summary", "rule-based"],
      icon: "solar:stars-minimalistic-linear",
      priority: 3,
      run: () =>
        askFalconAboutRows({
          datasetId,
          experimentId: /\/experiment\/([^/]+)/.exec(pathname)?.[1],
          runs,
          baselineId,
          rowIds: exampleIds,
          url: `${pathname}${search}`,
        }),
    },
    {
      id: "clear",
      label: "Clear selection",
      icon: "solar:close-linear",
      variant: "icon",
      priority: 1,
      keywords: ["deselect", "selection"],
      run: onClear,
    },
  ];
  // This bar stands where the View menu was. While the row has no room for
  // the hide-empty switch either, More carries the View menu's line: its
  // words, its state and its handler.
  const moreExtras = hideEmptyLine
    ? [
        {
          id: hideEmptyLine.id,
          label: hideEmptyLine.label,
          toggle: { on: Boolean(hideEmptyLine.checked) },
          run: () => hideEmptyLine.onChange(!hideEmptyLine.checked),
        },
      ]
    : undefined;
  return (
    <Stack
      ref={anchorRef}
      direction="row"
      alignItems="center"
      sx={{ flex: 1, minWidth: 0 }}
      gap={1}
      data-testid="results-selection-bar"
    >
      <SelectionCount state={selection} />
      <Stack spacing={0.5} sx={{ flex: 1, minWidth: 0 }}>
        <ActionBar
          surface="results-selection"
          actions={actions}
          moreExtras={moreExtras}
        />
        {judgeShown && experimentId && (
          <Typography
            variant="body2"
            color="text.secondary"
            data-testid="exp.pairwiseJudge-scope-line"
          >
            Compare completed runs on the same dataset version with a saved
            judge model; normal evaluator usage applies.
          </Typography>
        )}
      </Stack>
      {judgeShown && experimentId && judgeOpen && (
        <PairwiseJudgeDialog
          open
          onClose={() => setJudgeOpen(false)}
          experimentId={experimentId}
          runA={baselineId}
          runB={candidate?.run_id}
          readOnly={readOnly}
        />
      )}
      {externalHandoff.dialog}
      {rescore.dialog}
      {rerun.confirmProps && <ConfirmDialog {...rerun.confirmProps} />}
      <AddResultsToDatasetDialog
        open={addOpen}
        onClose={(done) => {
          setAddOpen(false);
          if (done) onClear();
        }}
        datasetId={datasetId}
        datasetName={summary?.dataset?.name}
        exampleIds={exampleIds}
        rows={selectedRows}
        runs={runs}
        baselineId={baselineId}
        pills={pills}
        focusedRunId={focusedRunId}
        metrics={summary?.metrics ?? []}
      />
      {qaOpen && (
        <StartReviewDialog
          open
          onClose={() => setQaOpen(false)}
          datasetId={datasetId}
          mode="rubric"
          runA={iterateRun?.run_id}
          exampleIds={exampleIds}
          returnTo={`${window.location.pathname}${window.location.search}`}
        />
      )}
      {assignOpen && (
        <AssignDialog
          open
          onClose={() => setAssignOpen(false)}
          datasetId={datasetId}
          rowIds={exampleIds}
          runId={iterateRun?.run_id}
          onAssigned={() => setAssignOpen(false)}
        />
      )}
      {exportOpen && (
        <ResultsExportDialog
          open
          onClose={() => setExportOpen(false)}
          datasetId={datasetId}
          view={resultsSelectionView(view, exampleIds)}
          name={summary?.dataset?.name}
        />
      )}
      <StartReviewDialog
        open={reviewOpen}
        onClose={() => setReviewOpen(false)}
        datasetId={datasetId}
        mode="pairwise"
        runA={baselineId}
        runB={candidate?.run_id}
        exampleIds={exampleIds}
        returnTo={`${window.location.pathname}${window.location.search}`}
      />
    </Stack>
  );
};

SelectionBar.propTypes = {
  addRequest: PropTypes.number,
  onAddHandled: PropTypes.func,
  // the interface contract §9 (M6): open a row's answer on the Review tab, where its comments are.
  onComment: PropTypes.func,
  datasetId: PropTypes.string.isRequired,
  selectedRows: PropTypes.array.isRequired,
  runs: PropTypes.array.isRequired,
  baselineId: PropTypes.string,
  focusedRunId: PropTypes.string,
  pills: PropTypes.array,
  summary: PropTypes.object,
  readOnly: PropTypes.bool,
  onClear: PropTypes.func.isRequired,
  view: PropTypes.object,
  total: PropTypes.number,
  loadedCount: PropTypes.number,
  // The View menu's hide-empty line (hideEmptyViewExtra), given while the
  // toolbar row leaves the switch out.
  hideEmptyLine: PropTypes.shape({
    id: PropTypes.string,
    label: PropTypes.string,
    checked: PropTypes.bool,
    onChange: PropTypes.func,
  }),
};

export default SelectionBar;
