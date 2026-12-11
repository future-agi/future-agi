import { useCallback, useMemo } from "react";
import { useDatasetAccessQuery } from "src/api/develop/dataset-access";

const DENIED = Object.freeze({
  view: false,
  download: false,
  edit: false,
  run: false,
  manage: false,
});

/**
 * Fail-closed dataset permission hook.
 *
 * Defaults every permission to false while loading or when no access route
 * is configured, exposing an explicit `status` ("loading" | "ready" | "unavailable")
 * and `unavailable` boolean so UI sections and gates render an explicit state
 * instead of assuming access or returning null.
 */
export default function useDatasetAccess(datasetId, options = {}) {
  const {
    data: view,
    isLoading,
    isError,
    error,
  } = useDatasetAccessQuery(datasetId, options);

  const hasPerms = Boolean(view?.me?.perms);
  const can = useMemo(
    () => (hasPerms ? { ...DENIED, ...view.me.perms } : DENIED),
    [hasPerms, view],
  );
  const status = isLoading ? "loading" : hasPerms ? "ready" : "unavailable";
  const reason = useCallback(
    (perm) => {
      if (status === "unavailable") {
        return "Dataset access permissions are unavailable in this environment.";
      }
      if (status === "loading") {
        return "Checking dataset permissions.";
      }
      if (can[perm]) return null;
      return (
        view?.me?.reasons?.[perm] ||
        `You do not have ${perm} permission for this dataset.`
      );
    },
    [can, status, view],
  );

  return {
    can,
    reason,
    ask: view?.ask ?? [],
    isLoading,
    isError,
    error: error ?? null,
    unavailable: status === "unavailable",
    status,
    view: view ?? null,
  };
}
