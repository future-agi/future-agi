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
  const { values, setValue } = form;
  return (
    <Box sx={sheetSx} data-testid="epoch-launch-form">
      <MayChangeRow
        surfaces={defaults.surfaces}
        value={values.surfaces}
        onChange={(next) =>
          setValue("surfaces", next as typeof values.surfaces)
        }
        modelMode="locked"
      />
      <LaunchLimits
        limits={defaults}
        modelsNote={MODELS_NOTE}
        models={[]}
        onModels={() => {}}
        latencyMargin={values.latencyMargin}
        onLatencyMargin={(next) => setValue("latencyMargin", next)}
        costMargin={values.costMargin}
        onCostMargin={(next) => setValue("costMargin", next)}
        costLimit={values.costLimit}
        onCostLimit={(next) => setValue("costLimit", next)}
        budget={values.budget}
        onBudget={(next) => setValue("budget", next)}
        minutes={values.minutes}
        onMinutes={(next) => setValue("minutes", next)}
        minutesFromSuite
      />
    </Box>
  );
}
