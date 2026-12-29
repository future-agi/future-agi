import { useEffect, useMemo } from "react";
import { create } from "src/utils/zustand";
import { useSearchParams } from "react-router-dom";

/**
 * The project-wide environment of the Observe pages. It is a hot span column
 * (`environment`, derived at ingest from langfuse.environment /
 * deployment.environment.name / deployment.environment, "default" when
 * unset), so narrowing by it is an exact system-column filter. The pick
 * lives in the URL: every Observe tab (traces, sessions, users, charts)
 * reads the same value and a shared link keeps it. The picker owns the URL
 * key and mirrors it into a store; lists and charts read the store, so they
 * neither need a router nor re-parse the URL.
 */
export const ENVIRONMENT_COLUMN_ID = "environment";
export const ENVIRONMENT_URL_KEY = "environment";
export const ALL_ENVIRONMENTS = "";

export const environmentFilter = (environment) => ({
  column_id: ENVIRONMENT_COLUMN_ID,
  filter_config: {
    col_type: "SYSTEM_METRIC",
    filter_type: "text",
    filter_op: "equals",
    filter_value: environment,
  },
});

const isEnvironmentFilter = (filter) =>
  (filter?.column_id || filter?.columnId) === ENVIRONMENT_COLUMN_ID;

/**
 * `filters` narrowed to `environment`; the same array when every environment
 * is picked. A picked environment replaces any environment filter already
 * present rather than stacking a second (contradicting) one.
 */
export function withEnvironmentFilter(filters, environment) {
  if (!environment) return filters;
  return [
    ...(filters || []).filter((filter) => !isEnvironmentFilter(filter)),
    environmentFilter(String(environment)),
  ];
}

export const useObserveEnvironmentStore = create((set) => ({
  environment: ALL_ENVIRONMENTS,
  setEnvironment: (environment) =>
    set({ environment: environment ? String(environment) : ALL_ENVIRONMENTS }),
}));

const normalize = (value) =>
  value === null || value === undefined || value === ""
    ? ALL_ENVIRONMENTS
    : String(value);

/**
 * The picker's [environment, setEnvironment]: the URL key, kept in the store.
 * The key is read and written as the raw string (not useUrlState's JSON
 * parse), so environments named "1.0", "true" or "null" round-trip intact.
 */
export function useObserveEnvironment() {
  const [searchParams, setSearchParams] = useSearchParams();
  const value = normalize(searchParams.get(ENVIRONMENT_URL_KEY));
  const setStoreEnvironment = useObserveEnvironmentStore(
    (state) => state.setEnvironment,
  );
  useEffect(() => {
    setStoreEnvironment(value);
  }, [value, setStoreEnvironment]);
  // Pages without the picker (cross-project users, user detail) must not
  // inherit a pick made on an Observe page.
  useEffect(
    () => () => setStoreEnvironment(ALL_ENVIRONMENTS),
    [setStoreEnvironment],
  );
  // An empty value is "all environments"; it is written rather than removed
  // so the URL change reaches every reader of the key.
  const set = (next) => {
    const nextValue = normalize(next);
    setStoreEnvironment(nextValue);
    setSearchParams(
      (prev) => {
        const params = new URLSearchParams(prev);
        params.set(ENVIRONMENT_URL_KEY, nextValue);
        return params;
      },
      // The same step of the history: what was noted at it stays.
      { replace: true, state: window.history.state?.usr },
    );
  };
  return [value, set];
}

/** The list/chart request filters, narrowed to the picked environment. */
export function useEnvironmentScopedFilters(filters) {
  const environment = useObserveEnvironmentStore((state) => state.environment);
  return useMemo(
    () => withEnvironmentFilter(filters, environment),
    [filters, environment],
  );
}
