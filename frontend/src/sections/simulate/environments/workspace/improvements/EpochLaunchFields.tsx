import { Box } from "@mui/material";
import LaunchLimits from "./LaunchLimits";
import MayChangeRow from "./MayChangeRow";
import type { LaunchDefaults, useLaunchForm } from "./useLaunchForm";
import { sheetSx } from "./launchFormView";

// What Run Epoch is held to, wherever it starts (an Error Feed issue, an
// evidence import): what it may change, its reply-time and cost limits, and
// its budget.

// Without traces from a run yet, the epoch locks to the models its baseline calls.
const MODELS_NOTE =
  "Locked to the models the current version calls, read from its run before the epoch starts.";

type LaunchForm = ReturnType<typeof useLaunchForm>;

export default function EpochLaunchFields({
  defaults,
  form,
}: {
  defaults: LaunchDefaults;
  form: LaunchForm;
}) {
  const f = form.fields;
  return (
    <Box sx={sheetSx} data-testid="epoch-launch-form">
      <MayChangeRow
        surfaces={defaults.surfaces}
        value={f.surfaces}
        onChange={f.setSurfaces}
        modelMode={defaults.agent_constraints?.model?.mode ?? "locked"}
      />
      <LaunchLimits
        limits={defaults}
        modelsNote={MODELS_NOTE}
        models={[]}
        onModels={() => {}}
        latencyMargin={f.latencyMargin}
        onLatencyMargin={f.setLatencyMargin}
        costMargin={f.costMargin}
        onCostMargin={f.setCostMargin}
        costLimit={f.costLimit}
        onCostLimit={f.setCostLimit}
        budget={f.budget}
        onBudget={f.setBudget}
        minutes={f.minutes}
        onMinutes={f.setMinutes}
        minutesFromSuite
      />
    </Box>
  );
}
