import { useState } from "react";
import type { AgentFixIssueDefaultsApi } from "src/generated/api-contracts/api.schemas";
import { costLimitOf } from "./launchFormView";

export type LaunchDefaults = AgentFixIssueDefaultsApi;

export interface LaunchValues {
  surfaces: LaunchDefaults["surfaces"][number]["id"][];
  latencyMargin: number;
  costMargin: number;
  costLimit: string;
  budget: number;
  minutes: number | null;
}

export function useLaunchForm(defaults: LaunchDefaults) {
  const [values, setValues] = useState<LaunchValues>(() => ({
    surfaces: defaults.surfaces.filter((s) => s.allowed).map((s) => s.id),
    latencyMargin: defaults.reply_latency_margin_pct,
    costMargin: defaults.cost_margin_pct,
    costLimit: "",
    budget: defaults.budget_credits,
    minutes: defaults.agent_constraints?.max_minutes ?? null,
  }));
  const setValue = <K extends keyof LaunchValues>(
    name: K,
    value: LaunchValues[K],
  ) => setValues((prev) => ({ ...prev, [name]: value }));

  const limit = costLimitOf(values.costLimit) as number | null;
  const error = !values.surfaces.length
    ? "Pick at least one part it may change."
    : Number.isNaN(limit)
      ? "The cost limit must be a number of dollars above 0."
      : null;
  return {
    error,
    // Left out, the time limit is sized from the suite and the cost has no limit.
    body: {
      surfaces: values.surfaces,
      locked_paths: defaults.locked_paths ?? [],
      budget_credits: values.budget,
      ...(values.minutes == null ? {} : { max_minutes: values.minutes }),
      reply_latency_margin_pct: values.latencyMargin,
      cost_margin_pct: values.costMargin,
      ...(limit == null ? {} : { cost_limit_usd: limit }),
      // On by default; the epoch's own header turns it off.
      notify_me: true,
    },
    values,
    setValue,
  };
}
