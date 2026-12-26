import { addDays, startOfDay } from "date-fns";
import { useEffect, useMemo, useState } from "react";
import { useUrlState } from "src/routes/hooks/use-url-state";
import useReverseEvalFilters from "src/hooks/use-reverse-eval-filters";
import { convertToISO } from "../ChartsView/ChartsViewProvider/common";
import { resolvePresetDateFilter } from "../timeWindowPresets";

// Start of the current local day; updates on local midnight rollover so
// rolling presets ("Today", "7D", ...) re-resolve in tabs left open.
const useLocalDayStart = () => {
  const [dayStart, setDayStart] = useState(() =>
    startOfDay(new Date()).getTime(),
  );
  useEffect(() => {
    const sync = () => setDayStart(startOfDay(new Date()).getTime());
    const delay = Math.max(
      0,
      addDays(dayStart, 1).getTime() - Date.now() + 1000,
    );
    const timer = setTimeout(sync, delay);
    // Timers do not fire on schedule while a device sleeps or a tab is throttled.
    document.addEventListener("visibilitychange", sync);
    window.addEventListener("focus", sync);
    return () => {
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", sync);
      window.removeEventListener("focus", sync);
    };
  }, [dayStart]);
  return dayStart;
};

// Helper to check if filters are in default state (no active filters)
const isDefaultFilters = (filters) => {
  if (!Array.isArray(filters)) return true;
  return filters.every((f) => !f?.column_id || f.column_id === "");
};

export const useObserveUrlDateFilter = (key, defaultDateFilter) => {
  const [rawDateFilter, setDateFilter] = useUrlState(key, defaultDateFilter);

  const dayStart = useLocalDayStart();

  // A preset in the URL (from a saved view, a shared link or a reload on a
  // later day) still carries the dates it resolved to back then. Query fresh
  // dates from the first render, and write them back so the URL shows them.
  // The default isn't in the URL, so re-resolving it must not add it there.
  const dateFilter = useMemo(
    () => resolvePresetDateFilter(rawDateFilter),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- dayStart re-reads the clock
    [rawDateFilter, dayStart],
  );
  useEffect(() => {
    if (dateFilter !== rawDateFilter && rawDateFilter !== defaultDateFilter) {
      setDateFilter(dateFilter);
    }
  }, [dateFilter, rawDateFilter, defaultDateFilter, setDateFilter]);

  return [dateFilter, setDateFilter];
};

export const useLLMTracingFilters = (
  defaultFilter,
  defaultDateFilter,
  mainFilterName,
  dateFilterName,
  columns,
  getFilterExtraProperties,
  preserveRuntimeWindow = false,
) => {
  const [filters, setFilters] = useUrlState(mainFilterName, defaultFilter);

  const [dateFilter, setDateFilter] = useObserveUrlDateFilter(
    dateFilterName,
    defaultDateFilter,
  );

  const reverseEvalColumnIds = useMemo(() => {
    return columns.filter((c) => c?.reverseOutput).map((c) => c.id);
  }, [columns]);

  // Check if filters are default to bypass expensive computation
  const hasDefaultFilters = useMemo(() => isDefaultFilters(filters), [filters]);

  const validatedMainFilters = useReverseEvalFilters(
    filters,
    reverseEvalColumnIds,
    getFilterExtraProperties,
  );

  const validatedFilters = useMemo(() => {
    // Build date filter once
    const dateFilterEntry = {
      column_id: "created_at",
      filter_config: {
        filter_type: "datetime",
        filter_op: "between",
        filter_value: preserveRuntimeWindow && dateFilter?.dateFilter?.every((value) =>
          typeof value === "string" && /T.*(?:Z|[+-]\d\d:\d\d)$/.test(value))
          ? dateFilter.dateFilter : convertToISO([
          new Date(dateFilter?.dateFilter[0]).toISOString(),
          new Date(dateFilter?.dateFilter[1]).toISOString(),
        ]),
      },
    };

    // Early return for default filters - skip waiting for debounced validatedMainFilters
    if (hasDefaultFilters) {
      return [dateFilterEntry];
    }

    return [...validatedMainFilters, dateFilterEntry];
  }, [dateFilter, validatedMainFilters, hasDefaultFilters, preserveRuntimeWindow]);

  return { filters, setFilters, validatedFilters, setDateFilter, dateFilter };
};
