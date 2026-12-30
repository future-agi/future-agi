import { useEffect } from "react";
import { useGetGraphVersions } from "src/api/agent-playground/agent-playground";
import { VERSION_STATUS } from "../utils/constants";

/**
 * The agent's active version, for a page opened without a `?version=`.
 *
 * The graph read names its highest version number, which after a rollback is
 * not the active one: that version answers `inactive`. Only then the version
 * list is read, page by page, for the version whose status is `active`.
 * `isResolving` stays true until it is found or every page has been read.
 */
export default function useActiveVersion(graphId, enabled) {
  const {
    data,
    isFetching,
    isError,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
    // No graph id while off, so this never observes the version list another
    // reader on the page (useRecoveryVersion) is loading.
  } = useGetGraphVersions(enabled ? graphId : null, {
    enabled: Boolean(enabled && graphId),
    meta: { errorHandled: true },
  });

  const active = enabled
    ? (data?.pages ?? [])
        .flatMap((page) => page.data?.result?.versions ?? [])
        .find((version) => version.status === VERSION_STATUS.ACTIVE) ?? null
    : null;
  const readMore = Boolean(
    enabled && !active && hasNextPage && !isFetching && !isError,
  );

  useEffect(() => {
    if (readMore && !isFetchingNextPage) fetchNextPage();
  }, [readMore, isFetchingNextPage, fetchNextPage]);

  return {
    active,
    // A cached list may still name the version that was active before a
    // rollback, so a read in flight is waited for.
    isResolving: Boolean(enabled) && (isFetching || readMore),
  };
}
