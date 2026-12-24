import { useMemo } from "react";
import { useQueries } from "@tanstack/react-query";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";
import {
  deploymentKeys,
  detailPollInterval,
  retryRead,
  useScope,
} from "../api/queries";
import { isBusy } from "./format";

/**
 * Whether a row leaves open which change runs. A new version has a higher
 * number than the live one. A restart, a new token, a pause, a start again and
 * a push to a registry all look the same in a row.
 */
const isUnnamed = ({ status, revision, liveRevision }) =>
  isBusy(status) && liveRevision >= revision;

// A change that has ended meanwhile is not what the row speaks of.
const running = (results) =>
  results
    .map(({ data }) => data)
    .filter((data) => isBusy(data?.operation?.status));

/**
 * The answer of the list, where such a row comes with its running change
 * (`operation`), read from the deployment itself. So the list uses the same
 * words as the page. Without that answer the row keeps its own, vaguer word.
 */
export function useNamedChanges(list) {
  const api = useDeploymentsApi();
  const scope = useScope();
  const { data } = list;
  const changes = useQueries({
    queries: (data ?? []).filter(isUnnamed).map(({ id }) => ({
      queryKey: [...deploymentKeys.one(scope, id), "change"],
      // Only the change is kept: a reply may carry more than a list may hold.
      queryFn: async () => {
        const { status, operation } = await api.get(id);
        return { id, status, operation };
      },
      refetchInterval: detailPollInterval,
      retry: retryRead,
      // The next change of this deployment must not start with this one's name.
      gcTime: 0,
    })),
    combine: running,
  });
  const named = useMemo(() => {
    const byId = new Map(changes.map(({ id, operation }) => [id, operation]));
    return data?.map((row) =>
      byId.has(row.id) ? { ...row, operation: byId.get(row.id) } : row,
    );
  }, [data, changes]);
  return { ...list, data: named };
}
