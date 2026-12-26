import { useCallback, useEffect, useState } from "react";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useResolveDashboardWorkspace } from "./useDashboards";

/**
 * Detects a cross-workspace dashboard 404 and triggers automatic workspace
 * resolution + switch so the user sees the dashboard instead of "not found".
 *
 * Usage — in any component that fetches a dashboard:
 *
 *   const {
 *     isResolving, isSwitching, resolveAttempted, resolveError,
 *     switchError, retryResolve,
 *   } = useCrossWorkspaceRecovery({ dashboardId, isError, error, isLoading });
 *
 * While `isResolving` or `isSwitching` is true the caller should show a
 * loading indicator with a "Looking for this dashboard…" message — the hard
 * reload happens at the end of the switch, so the loading state must cover
 * both stages to avoid flashing a "not found" message in between.
 *
 * The resolve runs once per dashboard id. `retryResolve()` clears that
 * one-shot guard so a user-initiated Retry resolves (and switches) again after
 * a transient failure; without it a failed lookup would leave Retry inert.
 */
export function useCrossWorkspaceRecovery({
  dashboardId,
  isError,
  error,
  isLoading,
}) {
  const { switchWorkspace, currentWorkspaceId } = useWorkspace();
  const [resolveAttempted, setResolveAttempted] = useState(false);
  const [switchAttempted, setSwitchAttempted] = useState(false);
  const [isSwitching, setIsSwitching] = useState(false);
  const [switchError, setSwitchError] = useState(null);

  const {
    data: resolvedWorkspace,
    isFetching: isResolving,
    error: resolveError,
    refetch: resolveWorkspace,
  } = useResolveDashboardWorkspace(dashboardId);

  // Reset resolve state when the dashboard ID changes so navigating to a
  // different dashboard URL gives a fresh resolve attempt.
  useEffect(() => {
    setResolveAttempted(false);
    setSwitchAttempted(false);
    setIsSwitching(false);
    setSwitchError(null);
  }, [dashboardId]);

  // Only trigger the resolve call when the primary fetch 404s in the current
  // workspace — ignore network errors, 5xx, and successful loads.
  // The Axios error interceptor transforms rejected errors: the status code
  // is at error.statusCode, NOT error.response.status.
  useEffect(() => {
    if (
      !isLoading &&
      isError &&
      error?.statusCode === 404 &&
      !resolveAttempted
    ) {
      setResolveAttempted(true);
      resolveWorkspace();
    }
  }, [
    isLoading,
    isError,
    error,
    resolveAttempted,
    resolveWorkspace,
    dashboardId,
  ]);

  // When the resolve call returns a workspace different from the current one,
  // switch to it and land the hard page-reload back on this page. `switchAttempted` keeps a failed switch from retrying in a
  // loop; `retryResolve()` is the way back in.
  useEffect(() => {
    if (!resolveAttempted || switchAttempted || isSwitching) return;

    const targetWorkspaceId = resolvedWorkspace?.workspace_id;
    if (!targetWorkspaceId || targetWorkspaceId === currentWorkspaceId) return;

    setSwitchAttempted(true);
    setIsSwitching(true);
    setSwitchError(null);
    // The landing must be an in-app path (switchWorkspace ignores anything
    // else and reloads on the product home), so pass the path, query and hash
    // of this page rather than the absolute URL.
    const { pathname, search, hash } = window.location;
    switchWorkspace(
      targetWorkspaceId,
      currentWorkspaceId,
      `${pathname}${search}${hash}`,
    ).catch((switchFailure) => {
      // switchWorkspace already surfaced the error via snackbar. Keep the
      // failure so the caller can offer a retry instead of dead-ending on
      // "not found"; the flags above stop this effect from looping.
      setSwitchError(switchFailure || new Error("Workspace switch failed"));
      setIsSwitching(false);
    });
  }, [
    resolveAttempted,
    switchAttempted,
    isSwitching,
    resolvedWorkspace,
    switchWorkspace,
    currentWorkspaceId,
  ]);

  // User-initiated retry: clear the one-shot guards so the resolve (and, if
  // it finds another workspace, the switch) runs again.
  const retryResolve = useCallback(() => {
    setSwitchError(null);
    setSwitchAttempted(false);
    setResolveAttempted(false);
  }, []);

  return {
    isResolving,
    isSwitching,
    resolveAttempted,
    resolveError,
    switchError,
    retryResolve,
  };
}
