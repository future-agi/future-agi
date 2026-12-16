import React, { useCallback, useMemo, useState } from "react";
import { useSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { isContractedApiPath } from "src/api/contracts/api-surface";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import EvalVersionChangesDialog from "./EvalVersionChangesDialog";
import { olderRunsOf } from "./evalVersionText";
import { claimedResultSurfaceShown } from "../../resultSurfaceGate";

const versionDoorShown = () =>
  claimedResultSurfaceShown("exp.results.evalVersionImpact");

/**
 * W1-3 (EV-03): the results page's eval-version doors. `seeChanges(group)`
 * opens See changes for the runs in view on an older version; "Use v4 on
 * #2A" (and a refused delta's "Re-score #2A on v4", `rescoreOn`) asks the
 * one re-score door to re-score that run with the version, as a child run.
 * It sends nothing until confirmation; this route has no dry-run contract.
 * "Use v4 in new runs" pins each experiment's card to it (the same
 * edit_and_run_user_eval the eval editor saves with, `run: false`);
 * `compareAnyway` opts the page into deltas across versions
 * (`mix_versions=1`).
 * @param {{runsById: object, requestRescore: Function, patch: Function,
 *   datasetId: string}} p
 */
export function useEvalVersionDoor({
  runsById,
  requestRescore,
  patch,
  datasetId,
}) {
  const { enqueueSnackbar } = useSnackbar();
  const [open, setOpen] = useState(null);
  const labels = useMemo(
    () =>
      Object.fromEntries(
        Object.entries(runsById ?? {}).map(([id, r]) => [id, r?.label]),
      ),
    [runsById],
  );
  const seeChanges = useCallback(
    (group) => {
      if (!versionDoorShown()) return;
      setOpen({ def: group.def, runs: olderRunsOf(group.def, labels) });
    },
    [labels],
  );
  const compareAnyway = useCallback(
    () => (versionDoorShown() ? patch({ mix_versions: 1 }) : undefined),
    [patch],
  );
  const rescoreOnVersion = useCallback(
    (def, runId, version, previewAction) => {
      if (!versionDoorShown()) return;
      const run = runsById?.[runId];
      const action = previewAction ?? def?.version_actions?.[runId];
      const uem = action?.metric_id;
      const experimentId = action?.experiment_id;
      const selectedVersion =
        version === def?.latest_version
          ? def.latest_version_id
          : Object.entries(def?.version_labels ?? {}).find(
              ([, label]) => label === version,
            )?.[0];
      const versionId =
        version === def?.latest_version
          ? selectedVersion
          : def?.versions?.[selectedVersion];
      if (!def || !run || !action?.kind || !uem || !versionId) {
        enqueueSnackbar(
          "This run has no versioned experiment evaluation binding.",
          {
            variant: "error",
          },
        );
        return;
      }
      const confirmation = {
        estimate: false,
        runs: [{ ...run, run_id: runId }],
        evalNames: [def.name ?? def.key],
        experimentId,
        title: () => `Re-score ${run.label} with ${def.name} ${version}?`,
        confirmLabel: `Use ${version}`,
      };
      if (action.kind === "external") {
        requestRescore({
          ...confirmation,
          posts: [
            {
              url: (() => {
                const tmpl = "/model-hub/experiment-runs/{run_id}/evaluate/";
                if (!isContractedApiPath(tmpl)) {
                  throw new Error("Experiment run evaluation is not available on this server version.");
                }
                return tmpl.replace("{run_id}", encodeURIComponent(String(runId)));
              })(),
              body: {
                run_id: crypto.randomUUID(),
                evaluator_metric_id: uem,
                evaluator_version_id: versionId,
              },
            },
          ],
        });
        return;
      }
      requestRescore({
        ...confirmation,
        posts: [
          {
            url: endpoints.develop.experiment.reRunExperimentCell(experimentId),
            body: {
              user_eval_metric_ids: [uem],
              source_ids: [runId],
              evaluator_version_ids: { [uem]: versionId },
            },
            headers: { "Idempotency-Key": crypto.randomUUID() },
          },
        ],
      });
    },
    [runsById, requestRescore, enqueueSnackbar],
  );
  const onUse = useCallback(
    (r, latest, action) => {
      const def = open?.def;
      setOpen(null);
      rescoreOnVersion(def, r.runId, latest, action);
    },
    [open, rescoreOnVersion],
  );
  const rescoreOn = useCallback(
    (group, runId, version) => rescoreOnVersion(group.def, runId, version),
    [rescoreOnVersion],
  );
  // One card per experiment of the runs on the older version.
  const pinTargets = useMemo(() => {
    const def = open?.def;
    const seen = new Map();
    (open?.runs ?? []).forEach((r) => {
      const run = runsById?.[r.runId];
      const action = def?.version_actions?.[r.runId];
      const uem =
        action?.kind === "experiment"
          ? action.metric_id
          : def?.uem_ids?.[r.runId];
      if (!run?.experiment_id || !uem || seen.has(run.experiment_id)) return;
      seen.set(run.experiment_id, {
        experimentId: run.experiment_id,
        uem,
        label: String(run.label ?? "").match(/^#\d+/)?.[0] ?? null,
      });
    });
    return [...seen.values()];
  }, [open, runsById]);
  const onPin = useCallback(
    async (target) => {
      if (!versionDoorShown()) return;
      const def = open?.def;
      const latest = def?.latest_version;
      if (!def || !latest || !def.latest_version_id || !datasetId) return;
      try {
        const res = await axios.post(
          endpoints.develop.eval.editEval(datasetId, target.uem),
          {
            experiment_id: target.experimentId,
            run: false,
            pinned_version_id: def.latest_version_id,
            config: {},
          },
        );
        setOpen(null);
        enqueueSnackbar(
          res.data?.result?.message ??
            `New runs score ${def.name} with ${latest}.`,
          { variant: "success" },
        );
      } catch (err) {
        enqueueSnackbar(
          getSafeActionErrorMessage(err, "Could not pin the version"),
          { variant: "error" },
        );
      }
    },
    [open, datasetId, enqueueSnackbar],
  );
  const shown = versionDoorShown();
  const dialog =
    shown && open ? (
      <EvalVersionChangesDialog
        open={Boolean(open)}
        def={open?.def}
        runs={open?.runs ?? []}
        onClose={() => setOpen(null)}
        onUse={onUse}
        pinTargets={pinTargets}
        onPin={datasetId ? onPin : undefined}
        onOpenRow={(runId, rowId) => {
          setOpen(null);
          patch({ row: rowId, run: runId }, { push: true });
        }}
      />
    ) : null;
  return {
    seeChanges: shown ? seeChanges : undefined,
    compareAnyway: shown ? compareAnyway : undefined,
    rescoreOn: shown ? rescoreOn : undefined,
    dialog,
  };
}
