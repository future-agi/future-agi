import { useState } from "react";
import type {
  AgentFixLaunchDefaultsApi,
  AgentFixLaunchOptionsApi,
} from "src/generated/api-contracts/api.schemas";
import {
  approvedModelsOf,
  initialAllowedModels,
  modelKeyOf,
  seenModelsOf,
} from "./launchFormView";

export interface LaunchDraftValues {
  // Whether the scenario list is unfolded: a new draft starts folded.
  picking: boolean;
  targets: string[];
  protectedKeys: string[];
  surfaces: AgentFixLaunchDefaultsApi["surfaces"];
  locked: string[];
  budget: number;
  minutes: number;
  models: string[];
  proposerModel: string;
  latencyMargin: number;
  costMargin: number;
  costLimit: string;
}

interface LaunchDraft {
  sourceRunId: string | undefined;
  options: AgentFixLaunchOptionsApi;
  values: LaunchDraftValues;
}

function initialValues(
  options: AgentFixLaunchOptionsApi,
  initialTargets: string[] | undefined,
): LaunchDraftValues {
  const { defaults, suggested } = options;
  return {
    picking: false,
    targets: initialTargets?.length
      ? initialTargets
      : suggested.target_scenario_keys,
    protectedKeys: suggested.protected_scenario_keys,
    surfaces: defaults.surfaces,
    locked: defaults.locked_paths ?? [],
    budget: defaults.budget_credits,
    minutes: defaults.max_minutes,
    models: initialAllowedModels(options),
    proposerModel: "",
    // `?? 0` (No increase) only covers a backend older than dev, which leaves the
    // margin defaults out; remove once every environment runs current dev.
    latencyMargin: defaults.reply_latency_margin_pct ?? 0,
    costMargin: defaults.cost_margin_pct ?? 0,
    costLimit: "",
  };
}

function permittedModels(
  models: string[],
  options: AgentFixLaunchOptionsApi,
): string[] {
  if (options.agent_constraints?.model?.mode === "locked") {
    return initialAllowedModels(options);
  }
  const approved = approvedModelsOf(options);
  if (!Array.isArray(approved)) return models;
  const permitted = new Set(
    [...seenModelsOf(options), ...approved].map(modelKeyOf),
  );
  const kept = models.filter((name) => permitted.has(modelKeyOf(name)));
  return kept.length ? kept : initialAllowedModels(options);
}

// Reconcile against refreshed options (for example after Edit agent rules)
// so stale cached rules can never widen surfaces, locks, or models on submit.
function reconcile(
  values: LaunchDraftValues,
  options: AgentFixLaunchOptionsApi,
): LaunchDraftValues {
  const allowedIds = new Set<string>(
    options.surfaces.filter((s) => s.allowed).map((s) => s.id),
  );
  const kept = values.surfaces.filter((id) => allowedIds.has(id));
  return {
    ...values,
    surfaces: kept.length
      ? kept
      : options.defaults.surfaces.filter((id) => allowedIds.has(id)),
    locked: [
      ...new Set([...(options.defaults.locked_paths ?? []), ...values.locked]),
    ],
    models: permittedModels(values.models, options),
  };
}

// Run Epoch's form: one draft per opening and source run. A background reload
// of the options keeps the person's choices, less what the agent's rules no
// longer allow.
export function useLaunchDraft({
  open,
  options,
  sourceRunId,
  initialTargets,
}: {
  open: boolean;
  options: AgentFixLaunchOptionsApi | undefined;
  sourceRunId: string | undefined;
  initialTargets: string[] | undefined;
}) {
  const [draft, setDraft] = useState<LaunchDraft | null>(null);
  const [wasOpen, setWasOpen] = useState(open);

  // Adjusted while rendering, not in an effect, so the form never shows or
  // sends values older than its options. Closed, it keeps the last draft for
  // the closing animation.
  let next = draft;
  if (open) {
    if (!wasOpen || draft?.sourceRunId !== sourceRunId) next = null;
    if (options && !next) {
      next = {
        sourceRunId,
        options,
        values: initialValues(options, initialTargets),
      };
    } else if (options && next && next.options !== options) {
      next = { ...next, options, values: reconcile(next.values, options) };
    }
  }
  if (open !== wasOpen) setWasOpen(open);
  if (next !== draft) setDraft(next);

  const setValue = <K extends keyof LaunchDraftValues>(
    name: K,
    value: LaunchDraftValues[K],
  ) =>
    setDraft(
      (prev) => prev && { ...prev, values: { ...prev.values, [name]: value } },
    );

  return { values: next?.values ?? null, setValue };
}
