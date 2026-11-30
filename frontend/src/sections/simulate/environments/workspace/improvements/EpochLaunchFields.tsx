import { Box } from "@mui/material";
import LaunchLimits, { SurfacesRow } from "./LaunchLimits";
import type { LaunchDefaults, useLaunchForm } from "./useLaunchForm";

// What Run Epoch is held to, wherever it starts (an Error Feed issue, an
// evidence import): what it may change, its reply-time and cost limits, and
// its budget.

// Without traces from a run yet, the epoch locks to the models its baseline calls.
const MODELS_NOTE =
  "Locked to the models the current version calls, read from its run before the epoch starts.";

const sheetSx = {
  border: 1,
  borderColor: "divider",
  borderRadius: 1,
  px: 1.5,
  py: 0.5,
  "& > *:first-of-type": { pt: 1 },
};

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
      <SurfacesRow
        surfaces={defaults.surfaces}
        value={f.surfaces}
        onChange={f.setSurfaces}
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
