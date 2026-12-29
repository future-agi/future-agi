// The one hook the access gates use:
// useDatasetAccess(datasetId) -> {can: {view, download, edit, run, manage},
// reason(perm), ask, isLoading, isError, error, unavailable, status, view}.
// Fails closed: while the access view loads or when the endpoint/view is
// unavailable, every permission defaults to false and `status` is explicitly
// "loading" or "unavailable" rather than assuming actions are permitted.
import { useCallback, useMemo } from "react";
import { useDatasetAccessQuery } from "src/api/develop/dataset-access";
import { ACCESS_UNAVAILABLE_REASON, reasonFor } from "./accessModel";

const DENIED = Object.freeze({
  view: false,
  download: false,
  edit: false,
  run: false,
  manage: false,
});

export default function useDatasetAccess(datasetId) {
  const {
    data: view,
    isLoading,
    isError,
    error,
  } = useDatasetAccessQuery(datasetId);
  const hasPerms = Boolean(view?.me?.perms);
  const can = useMemo(
    () => (hasPerms ? { ...DENIED, ...view.me.perms } : DENIED),
    [hasPerms, view],
  );
  const status = isLoading ? "loading" : hasPerms ? "ready" : "unavailable";
  // An unavailable read still says why an action is off (no silent disable).
  const reason = useCallback(
    (perm) =>
      status === "unavailable"
        ? ACCESS_UNAVAILABLE_REASON
        : reasonFor(perm, view),
    [status, view],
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
