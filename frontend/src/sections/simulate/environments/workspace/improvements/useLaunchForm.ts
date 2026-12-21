import { useState } from "react";
import type { AgentFixIssueDefaultsApi } from "src/generated/api-contracts/api.schemas";
import { costLimitOf } from "./launchFormView";

export type LaunchDefaults = AgentFixIssueDefaultsApi;
type SurfaceId = LaunchDefaults["surfaces"][number]["id"];

export function useLaunchForm(defaults: LaunchDefaults) {
  const [surfaces, setSurfaces] = useState<SurfaceId[]>(() =>
    defaults.surfaces.filter((s) => s.allowed).map((s) => s.id),
  );
  const [latencyMargin, setLatencyMargin] = useState(
    defaults.reply_latency_margin_pct,
  );
  const [costMargin, setCostMargin] = useState(defaults.cost_margin_pct);
  const [costLimit, setCostLimit] = useState("");
  const [budget, setBudget] = useState(defaults.budget_credits);
  const [minutes, setMinutes] = useState<number | null>(
    defaults.agent_constraints?.max_minutes ?? null,
  );
  const lockedPaths = defaults.locked_paths ?? [];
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
      locked_paths: lockedPaths,
      budget_credits: budget,
      ...(minutes == null ? {} : { max_minutes: minutes }),
      reply_latency_margin_pct: latencyMargin,
      cost_margin_pct: costMargin,
      ...(limit == null ? {} : { cost_limit_usd: limit }),
      // On by default; the epoch's own header turns it off.
      notify_me: true,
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
