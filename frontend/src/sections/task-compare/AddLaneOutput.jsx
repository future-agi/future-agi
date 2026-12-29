// `Add output to dataset as expected…` of a side-by-side lane: the task's saved
// inputs and this run's answer, copied by the same dialog and route as the
// Results page (datasets/{id}/rows/from-results/).
import React from "react";
import PropTypes from "prop-types";
import AddResultsToDatasetDialog from "src/sections/experiment-detail/results/AddResultsToDatasetDialog";
import { isLegacyId } from "./workspaceModel";

const NONE = [];

/** Why this lane's answer can't be copied, in the menu's words; null = it can. */
// eslint-disable-next-line react-refresh/only-export-components
export function addOutputBlocked(lane, { isViewer = false, blind = false }) {
  if (isViewer) return "You have view access. Ask an editor to add data.";
  if (lane.kind === "production") return "Use Observe to add production traces";
  if (blind) return "Turn Blind off to add this run's output";
  if (isLegacyId(lane.id))
    return "Classic experiments keep no result that can be copied";
  if (lane.trial?.output == null) return "This trial has no output";
  return null;
}

/** The lane menu's item. */
// eslint-disable-next-line react-refresh/only-export-components
export function addOutputAction(lane, { onOpen, ...state }) {
  const reason = addOutputBlocked(lane, state);
  return {
    label: "Add output to dataset as expected…",
    icon: "solar:database-linear",
    onClick: () => onOpen(lane),
    disabled: Boolean(reason),
    reason,
  };
}

/** `exampleId` is the compared task's own id (the row the server answered). */
export default function AddLaneOutputDialog({
  lane,
  datasetId,
  exampleId,
  onClose,
}) {
  const trials = lane.trials ?? NONE;
  const run = {
    run_id: lane.id,
    label: lane.label,
    name: lane.name,
    // The compare read names an external run's kind `model`
    // (model_hub task_comparison); its inputs are copied whole.
    task_kind: lane.kind === "model" ? "external" : lane.kind,
    trials: Math.max(1, ...trials.map((t) => Number(t.trial) || 1)),
  };
  return (
    <AddResultsToDatasetDialog
      open
      onClose={onClose}
      datasetId={datasetId}
      exampleIds={[exampleId]}
      runs={[run]}
      pills={NONE}
      focusedRunId={lane.id}
      initialExpected="output"
      initialTrial={Number(lane.trial?.trial) || 1}
    />
  );
}

AddLaneOutputDialog.propTypes = {
  lane: PropTypes.object.isRequired,
  datasetId: PropTypes.string.isRequired,
  exampleId: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};
