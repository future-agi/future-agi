import { paths } from "src/routes/paths";
import type {
  EvidenceReview,
  ReviewCase,
} from "src/api/simulate-environments/evidenceReview";
import { REVIEW_COPY } from "./reviewCopy";

const UUID_LIKE = /^[0-9a-f-]{16,}$/i;
export const shortSourceId = (id?: string | null) => {
  if (!id) return "";
  return UUID_LIKE.test(id) ? id.slice(0, 8) : id;
};

export const caseTitle = (one: ReviewCase) =>
  one.scenario_name ||
  one.name ||
  one.source_ref ||
  shortSourceId(one.source_id);

export interface ReproBadgeSpec {
  role: "danger" | "warning" | "info" | "neutral";
  label: string;
}

export function reproBadgeOf(
  one: ReviewCase,
  kind: string,
): ReproBadgeSpec | null {
  const repro = one.reproduction;
  if (!repro) return null;
  const isFailing = kind === "failing_case";
  const label = REVIEW_COPY.reproLabel(
    repro.status,
    repro.failed,
    repro.trials,
    isFailing,
  );
  if (repro.status === "reproduced") return { role: "danger", label };
  if (repro.status === "not_reproduced") return { role: "neutral", label };
  if (repro.status === "running" || repro.status === "pending")
    return { role: "info", label };
  return { role: "warning", label };
}

// Drafts whose titles share the text before " — " look like one situation:
// each set of two or more is a merge suggestion (a heuristic, not a verdict).
export function mergeSets(drafted: ReviewCase[]): ReviewCase[][] {
  const groups = new Map<string, ReviewCase[]>();
  drafted.forEach((one) => {
    const key = caseTitle(one).split(" — ")[0].trim().toLowerCase();
    if (!key) return;
    groups.set(key, [...(groups.get(key) ?? []), one]);
  });
  return [...groups.values()].filter((set) => set.length > 1);
}

// The baseline run's page, once the run has one: null until both ids arrive.
export const baselineHref = (envId: string, review: EvidenceReview) => {
  const epoch = review.epoch;
  return epoch?.baseline_run_test_id && epoch.baseline_run_id
    ? paths.dashboard.simulate.environments.execution(
        envId,
        epoch.baseline_run_test_id,
        epoch.baseline_run_id,
      )
    : null;
};

// The rows the review's list draws per page: an import holds up to 2,000
// cases, and the review is read again every 10 s while batches draft. Only
// drawn drafts are ticked, unless the person selects all of them by count.
export const PAGE_ROWS = 300;
