import { useState } from "react";
import { costLimitOf } from "./launchFormView";

export interface LaunchDefaults {
  surfaces: { id: string; allowed: boolean; [key: string]: unknown }[];
  reply_latency_margin_pct: number;
  cost_margin_pct: number;
  budget_credits: number;
  [key: string]: unknown;
}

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
