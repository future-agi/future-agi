// Copy and pure helpers that explain what an import does to a public
// benchmark (TH-14318): what you get, what you're importing, the progress
// steps, and the "About this import" panel. No React here.
import { graderLabelOf, subsetNoticeOf } from "./benchmarkCopy";

export const IMPORT_EXPLAINER_COPY = {
  outcomeTitle: "What you get",
  scopeTitle: "You're importing",
  aboutTitle: "About this import",
  gradersLabel: "Graders",
  adaptedLabel: "Adapted",
  differencesLabel: "Differs from upstream",
  noDifferences: "None. Scores compare with published results.",
  differencesWarning: "Scores may not match published results.",
  nextStep: "Next: connect your agent on the environment.",
};

const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

function revisionLabelOf(benchmark, revision) {
  const match = (benchmark?.availableRevisions || []).find(
    (item) => item.revision === revision,
  );
  return match?.label || revision || null;
}

// `total` is the task count the import draws from; when it fits in the test
// split, only test tasks are imported even if the benchmark has train tasks.
function splitLabelOf(splits, testOnly, total = null) {
  const train = Number.isFinite(splits?.train) ? splits.train : 0;
  if (testOnly || train === 0) return "Test split";
  if (total && Number.isFinite(splits?.test) && total <= splits.test) {
    return "Test split";
  }
  return splits?.validation > 0
    ? "Train, validation and test splits"
    : "Train and test splits";
}

/**
 * Step 1: what importing this benchmark produces.
 */
export function importOutcomeOf(benchmark) {
  if (!benchmark) return [];
  const total = benchmark.upstreamTotalTasks;
  const grader = graderLabelOf(benchmark.graderKind, benchmark.graderLabel);
  return [
    {
      key: "environment",
      icon: "solar:box-linear",
      text: total
        ? `Environment with its ${plural(total, "task")}`
        : "Environment with its tasks",
    },
    {
      key: "graders",
      icon: "solar:checklist-minimalistic-linear",
      text: grader
        ? `Graded by its own grader (${grader})`
        : "Graded by its own grader",
    },
    {
      key: "release",
      icon: "solar:lock-keyhole-linear",
      text: "Locked release, so scores stay comparable",
    },
  ];
}

/**
 * Step 2: the version, split and task scope being imported.
 */
export function importScopeOf({
  benchmark,
  revision,
  taskSelectionMode,
  subsetCount,
  subsetLabel,
}) {
  if (!benchmark) return [];
  const isSubset = taskSelectionMode === "subset";
  const total = benchmark.upstreamTotalTasks ?? 0;
  const preset = isSubset
    ? (benchmark.subsetPresets || []).find(
        (item) => item.size === subsetCount && item.splits,
      )
    : null;
  return [
    {
      key: "version",
      label: "Version",
      value: revisionLabelOf(benchmark, revision),
    },
    {
      key: "split",
      label: "Split",
      value: preset?.splits
        ? splitLabelOf(preset.splits, benchmark.testOnly)
        : splitLabelOf(benchmark.defaultSplits, benchmark.testOnly, total),
    },
    {
      key: "tasks",
      label: "Tasks",
      value: isSubset
        ? subsetLabel || `Subset · ${subsetCount} of ${total} tasks`
        : `All ${plural(total, "task")}`,
      isSubset,
    },
  ].filter((row) => row.value);
}

const humanizeKey = (key) => {
  const text = String(key).replace(/_/g, " ").trim();
  return `${text.charAt(0).toUpperCase()}${text.slice(1)}`;
};

function runtimeDifferencesOf(runtimeConfig, upstreamConfig) {
  if (!runtimeConfig || !upstreamConfig) return [];
  return Object.keys(upstreamConfig)
    .filter(
      (key) =>
        key in runtimeConfig &&
        runtimeConfig[key] != null &&
        String(runtimeConfig[key]) !== String(upstreamConfig[key]),
    )
    .map((key) => ({
      key: `runtime-${key}`,
      text: `${humanizeKey(key)}: ${runtimeConfig[key]} here, ${upstreamConfig[key]} upstream`,
    }));
}

function unadaptedDifferenceOf(importDetail) {
  const listed = importDetail?.unadaptedTasks || [];
  if (listed.length > 0) {
    const names = listed.map((item) => item.task).filter(Boolean);
    const shown = names.slice(0, 3).join(", ");
    const more = names.length > 3 ? ` and ${names.length - 3} more` : "";
    return {
      key: "unadapted",
      text: `${plural(listed.length, "task")} couldn't be adapted, left out${
        shown ? `: ${shown}${more}` : ""
      }`,
    };
  }
  // Without a list, a full import with fewer tasks than upstream still
  // means some tasks were dropped.
  const total = importDetail?.upstreamTotalTasks ?? 0;
  const imported = importDetail?.selectedTaskCount ?? 0;
  if (
    !importDetail?.isSubset &&
    total > 0 &&
    imported > 0 &&
    imported < total
  ) {
    const dropped = total - imported;
    return {
      key: "unadapted",
      text: `${dropped} of ${total} tasks couldn't be adapted, left out`,
    };
  }
  return null;
}

/**
 * The "About this import" panel: graders used, what was adapted, and every
 * difference from the benchmark's own harness that can change a score.
 */
export function aboutImportOf(importDetail, benchmark) {
  if (!importDetail) return null;
  const grader =
    graderLabelOf(importDetail.graderKind, importDetail.graderLabel) ||
    graderLabelOf(benchmark?.graderKind, benchmark?.graderLabel);
  const substitutions = importDetail.graderSubstitutions || [];

  const graders = [];
  if (grader) {
    graders.push({ key: "grader", text: `${grader} (benchmark's own)` });
  }
  const llmChecks = importDetail.llmJudgedChecks?.length
    ? importDetail.llmJudgedChecks
    : benchmark?.llmJudgedChecks || [];
  if (llmChecks.length > 0) {
    graders.push({
      key: "llm",
      text: `LLM-judged, pinned judge: ${llmChecks.join(", ")}`,
    });
  }
  substitutions.forEach((item, index) => {
    if (!item?.used) return;
    graders.push({
      key: `sub-${index}`,
      text: item.original
        ? `${item.used} in place of ${item.original}`
        : item.used,
    });
  });

  const taskCount = importDetail.isSubset
    ? importDetail.selectedTaskCount
    : importDetail.selectedTaskCount || importDetail.upstreamTotalTasks;
  const adapted = [
    {
      key: "tasks",
      text: `${taskCount ? plural(taskCount, "task") : "Tasks"} from ${
        importDetail.upstream || "upstream"
      }${
        importDetail.upstreamRevision
          ? ` @ ${importDetail.upstreamRevision}`
          : ""
      }, set up to run in a sandbox`,
    },
  ];
  if (importDetail.parity?.total) {
    adapted.push({
      key: "parity",
      text: `Reference run: ${importDetail.parity.matched ?? 0} of ${importDetail.parity.total} tasks score as upstream`,
    });
  }

  const differences = [];
  const subsetLine = subsetNoticeOf({
    isSubset: importDetail.isSubset,
    subsetLabel: importDetail.subsetLabel,
    count: importDetail.selectedTaskCount,
    total: importDetail.upstreamTotalTasks,
  });
  if (subsetLine) differences.push({ key: "subset", text: subsetLine });
  const unadapted = unadaptedDifferenceOf(importDetail);
  if (unadapted) differences.push(unadapted);
  substitutions.forEach((item, index) => {
    if (!item?.used) return;
    differences.push({
      key: `sub-${index}`,
      text: `Grader swapped: ${item.used}${
        item.original ? ` for ${item.original}` : ""
      }${item.reason ? ` (${item.reason})` : ""}`,
    });
  });
  differences.push(
    ...runtimeDifferencesOf(
      importDetail.runtimeConfig,
      benchmark?.upstreamRuntimeConfig,
    ),
  );

  return { graders, adapted, differences };
}
