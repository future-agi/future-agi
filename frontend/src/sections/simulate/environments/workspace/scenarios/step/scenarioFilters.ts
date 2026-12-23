import { filterKeyOf } from "src/components/filter-panel/filterKeys";
import type { NamedSuite } from "src/api/simulate-environments/namedSuites";
import { QUALITY_REVIEW_STATUS } from "src/api/simulate-environments/scenarioQualityReview";
import { LIFECYCLE_COPY } from "../scenarios.constants";
import { LIFECYCLE_STATE } from "../lifecycleView";
import { withServedLabels } from "../scenarioEditor.constants";
import type { ScenarioPage } from "./scenariosStep.types";

export const STATE_FIELD = "lifecycle_state";
export const SUITE_FIELD = "named_suite_id";
const QUALITY_REVIEW_FIELD = "quality_review";
export const MUST_PASS_FIELD = "must_pass";

export const MUST_PASS_FILTER_VALUE = Object.freeze({
  TRUE: "true",
  FALSE: "false",
});

export const NOT_PROVED_FILTER_LABEL =
  LIFECYCLE_COPY.filters.find((one) => one.value === LIFECYCLE_STATE.DRAFT)
    ?.label ?? "Not proved";

const QUALITY_REVIEW_FILTER_CHOICES = [
  { value: QUALITY_REVIEW_STATUS.UNREVIEWED, label: "Unreviewed" },
  { value: QUALITY_REVIEW_STATUS.LOOKS_GOOD, label: "Looks good" },
  { value: QUALITY_REVIEW_STATUS.FLAGGED, label: "Flagged" },
  { value: QUALITY_REVIEW_STATUS.SET_ASIDE, label: "Set aside" },
];

const QUALITY_REVIEW_CHOICE_LABELS = Object.fromEntries(
  QUALITY_REVIEW_FILTER_CHOICES.map((choice) => [choice.value, choice.label]),
);

const MUST_PASS_FILTER_CHOICES = [
  { value: MUST_PASS_FILTER_VALUE.TRUE, label: "Must pass" },
  { value: MUST_PASS_FILTER_VALUE.FALSE, label: "Not must pass" },
];

const MUST_PASS_CHOICE_LABELS = Object.fromEntries(
  MUST_PASS_FILTER_CHOICES.map((choice) => [choice.value, choice.label]),
);

// The picks as the filter panel holds them: { field: [values] }.
export type ScenarioFilters = Record<string, string[]>;

export interface ScenarioFilterField {
  value: string;
  type: string;
  label?: string;
  single?: boolean;
  operators?: string[];
  choices?: string[];
  choiceLabels?: Record<string, string>;
}

interface FilterRow {
  field: string;
  operator?: string;
  value?: string | string[] | null;
}

export type FilterPanelResult = ScenarioFilters | FilterRow[] | null;

export interface ReadFilters {
  // The picks the server reads as they are.
  fieldFilters: ScenarioFilters;
  // Those plus the state, suite, quality and must-pass picks as the list's query params.
  listFilters: Record<string, string | string[]>;
  activeSuiteId: string | null;
  mustPassFilterActive: boolean;
}

export function readFilters(
  filters: ScenarioFilters,
  namedSuites: readonly NamedSuite[],
): ReadFilters {
  const {
    [STATE_FIELD]: pickedState,
    [SUITE_FIELD]: pickedSuite,
    [QUALITY_REVIEW_FIELD]: pickedQuality,
    [MUST_PASS_FIELD]: pickedMustPass,
    ...rest
  } = filters;
  const state = LIFECYCLE_COPY.filters.find(
    (one) => one.label === pickedState?.[0],
  );
  const pickedSuiteId = pickedSuite?.[0] ?? null;
  const matchedSuite = pickedSuiteId
    ? namedSuites.find((suite) => suite.id === pickedSuiteId)
    : null;
  const resolvedSuiteId = matchedSuite?.id ?? null;
  const qualityChoice = QUALITY_REVIEW_FILTER_CHOICES.find(
    (choice) => choice.value === pickedQuality?.[0],
  );
  const mustPassChoice = MUST_PASS_FILTER_CHOICES.find(
    (choice) => choice.value === pickedMustPass?.[0],
  );
  const nextListFilters = {
    ...rest,
    ...(state ? { lifecycle: state.value } : {}),
    ...(resolvedSuiteId ? { named_suite_id: resolvedSuiteId } : {}),
    ...(qualityChoice ? { quality_review: qualityChoice.value } : {}),
    ...(mustPassChoice ? { must_pass: mustPassChoice.value } : {}),
  };
  return {
    fieldFilters: rest,
    listFilters: nextListFilters,
    activeSuiteId: resolvedSuiteId,
    mustPassFilterActive: mustPassChoice?.value === MUST_PASS_FILTER_VALUE.TRUE,
  };
}

// The filter catalogue comes straight from the server (`fields`), counted
// over the searched suite so an OR stays buildable; it drops into the shared
// FilterPanel unchanged.
export function filterFieldsOf({
  showProofStates,
  namedSuites,
  versioningEnabled,
  fields,
  levelLabels,
}: {
  showProofStates: boolean;
  namedSuites: readonly NamedSuite[];
  versioningEnabled: boolean;
  fields: ScenarioFilterField[] | null;
  levelLabels: ScenarioPage["levelLabels"];
}): ScenarioFilterField[] {
  return [
    ...(showProofStates
      ? [
          {
            value: STATE_FIELD,
            label: LIFECYCLE_COPY.filterLabel,
            type: "enum",
            single: true,
            operators: ["is"],
            choices: LIFECYCLE_COPY.filters.map((one) => one.label),
          },
        ]
      : []),
    ...(namedSuites.length > 0
      ? [
          {
            value: SUITE_FIELD,
            label: "Suite",
            type: "enum",
            single: true,
            operators: ["is"],
            choices: namedSuites.map((suite) => suite.id),
            choiceLabels: Object.fromEntries(
              namedSuites.map((suite) => [suite.id, suite.name]),
            ),
          },
        ]
      : []),
    ...(versioningEnabled
      ? [
          {
            value: QUALITY_REVIEW_FIELD,
            label: "Quality review",
            type: "enum",
            single: true,
            operators: ["is"],
            choices: QUALITY_REVIEW_FILTER_CHOICES.map(
              (choice) => choice.value,
            ),
            choiceLabels: QUALITY_REVIEW_CHOICE_LABELS,
          },
          {
            value: MUST_PASS_FIELD,
            label: "Must pass",
            type: "enum",
            single: true,
            operators: ["is"],
            choices: MUST_PASS_FILTER_CHOICES.map((choice) => choice.value),
            choiceLabels: MUST_PASS_CHOICE_LABELS,
          },
        ]
      : []),
    ...withServedLabels(fields || [], levelLabels),
  ];
}

// Filter output arrives from the shared FilterPanel as { field: [values] }
// (Basic tab, with a `<field>_not` key for an "Is not" row) or as
// [{ field, operator, value }] (Query tab). Flatten both to the
// { field: [values] } shape readFilters takes.
export function flattenFilters(
  result: FilterPanelResult,
  filterFields: ScenarioFilterField[],
): ScenarioFilters {
  if (!result) return {};
  if (!Array.isArray(result)) return result;
  const fieldTypes = Object.fromEntries(
    filterFields.map((f) => [f.value, f.type]),
  );
  const flat: ScenarioFilters = {};
  result.forEach((r) => {
    const values = Array.isArray(r.value)
      ? r.value
      : r.value != null
        ? [r.value]
        : [];
    if (!values.length) return;
    const key = filterKeyOf(r, fieldTypes[r.field], true);
    flat[key] = [...(flat[key] || []), ...values];
  });
  // The Query tab can add State twice; the last pick counts.
  if (flat[STATE_FIELD]) flat[STATE_FIELD] = flat[STATE_FIELD].slice(-1);
  return flat;
}
