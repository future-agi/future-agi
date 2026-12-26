import { useMemo, useState } from "react";
import type { NamedSuite } from "src/api/simulate-environments/namedSuites";
import { ARCHIVED_LABEL } from "../scenarios.constants";
import {
  MUST_PASS_FIELD,
  MUST_PASS_FILTER_VALUE,
  NOT_PROVED_FILTER_LABEL,
  STATE_FIELD,
  SUITE_FIELD,
  flattenFilters,
  readFilters,
  type FilterPanelResult,
  type ScenarioFilterField,
  type ScenarioFilters,
} from "./scenarioFilters";

// The list's search and filters, and every control that changes them. `resetView` runs with each change.
export default function useScenarioFilters(
  namedSuites: readonly NamedSuite[],
  resetView: () => void,
) {
  // The searched text; the search box holds what is still being typed.
  const [query, setQuery] = useState("");
  const [filters, setFilters] = useState<ScenarioFilters>({});
  const { listFilters, fieldFilters, activeSuiteId, mustPassFilterActive } =
    useMemo(() => readFilters(filters, namedSuites), [filters, namedSuites]);

  const filterCount = Object.values(filters).reduce(
    (sum, arr) => sum + (Array.isArray(arr) ? arr.length : 0),
    0,
  );
  const hasSearchOrFilters = query.length > 0 || filterCount > 0;
  const showingArchived = filters[STATE_FIELD]?.[0] === ARCHIVED_LABEL;

  const handleQueryChange = (next: string) => {
    setQuery(next);
    resetView();
  };

  const applyFilters = (
    result: FilterPanelResult,
    filterFields: ScenarioFilterField[],
  ) => {
    resetView();
    setFilters(flattenFilters(result, filterFields));
  };

  const toggleArchived = () => {
    setFilters(
      showingArchived
        ? fieldFilters
        : { ...fieldFilters, [STATE_FIELD]: [ARCHIVED_LABEL] },
    );
    resetView();
  };

  const clearFilters = () => {
    setQuery("");
    setFilters({});
    resetView();
  };

  const handleSelectSuite = (suiteId: string | null) => {
    resetView();
    setFilters((prev) => {
      const next = { ...prev };
      if (!suiteId) {
        delete next[SUITE_FIELD];
      } else {
        next[SUITE_FIELD] = [suiteId];
      }
      return next;
    });
  };

  const handleFilterNotProved = () => {
    resetView();
    setFilters((prev) => ({
      ...prev,
      [STATE_FIELD]: [NOT_PROVED_FILTER_LABEL],
    }));
  };

  const handleToggleMustPassFilter = () => {
    resetView();
    setFilters((prev) => {
      const next = { ...prev };
      if (mustPassFilterActive) {
        delete next[MUST_PASS_FIELD];
      } else {
        next[MUST_PASS_FIELD] = [MUST_PASS_FILTER_VALUE.TRUE];
      }
      return next;
    });
  };

  return {
    query,
    filters,
    listFilters,
    fieldFilters,
    activeSuiteId,
    mustPassFilterActive,
    filterCount,
    hasSearchOrFilters,
    showingArchived,
    handleQueryChange,
    applyFilters,
    toggleArchived,
    clearFilters,
    handleSelectSuite,
    handleFilterNotProved,
    handleToggleMustPassFilter,
  };
}

export type ScenarioFilterState = ReturnType<typeof useScenarioFilters>;
