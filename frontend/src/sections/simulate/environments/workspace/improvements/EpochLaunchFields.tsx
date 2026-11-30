import { useState } from "react";
import { Box } from "@mui/material";
import LaunchLimits, { SurfacesRow } from "./LaunchLimits";
import { costLimitOf } from "./launchFormView";

// What Run Epoch is held to, wherever it starts (an Error Feed issue, an
// evidence import): what it may change, its reply-time and cost limits, and
// its budget.

export interface LaunchDefaults {
  surfaces: { id: string; allowed: boolean; [key: string]: unknown }[];
  reply_latency_margin_pct: number;
  cost_margin_pct: number;
  budget_credits: number;
  [key: string]: unknown;
}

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

export function useLaunchForm(defaults: LaunchDefaults) {
  const [surfaces, setSurfaces] = useState<string[]>(() =>
    defaults.surfaces.filter((s) => s.allowed).map((s) => s.id),
  );
  const [latencyMargin, setLatencyMargin] = useState(
    defaults.reply_latency_margin_pct,
  );
  const [costMargin, setCostMargin] = useState(defaults.cost_margin_pct);
  const [costLimit, setCostLimit] = useState("");
  const [budget, setBudget] = useState(defaults.budget_credits);
  const [minutes, setMinutes] = useState<number | null>(null);
  const limit = costLimitOf(costLimit) as number | null;
  const error = !surfaces.length
    ? "Pick at least one part it may change."
    : Number.isNaN(limit)
      ? "The cost limit must be a number of dollars above 0."
      : null;
  return {
    error,
    // Left out, the time limit is sized from the suite and the cost has no limit.
    body: {
      surfaces,
      locked_paths: [] as string[],
      budget_credits: budget,
      ...(minutes == null ? {} : { max_minutes: minutes }),
      reply_latency_margin_pct: latencyMargin,
      cost_margin_pct: costMargin,
      ...(limit == null ? {} : { cost_limit_usd: limit }),
    },
    fields: {
      surfaces,
      setSurfaces,
      latencyMargin,
      setLatencyMargin,
      costMargin,
      setCostMargin,
      costLimit,
      setCostLimit,
      budget,
      setBudget,
      minutes,
      setMinutes,
    },
  };
}

export type LaunchForm = ReturnType<typeof useLaunchForm>;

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
