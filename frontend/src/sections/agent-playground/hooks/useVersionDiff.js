import { useMemo } from "react";
import { useGetVersionDetail } from "src/api/agent-playground/agent-playground";
import { classifySaveChanges } from "../utils/saveAgentDiff";

export const VERSION_DIFF_STATE = {
  LOADING: "loading",
  ERROR: "error",
  NO_BASE: "no_base",
  READY: "ready",
};

/**
 * Diff two saved versions of one graph by their server details.
 * `baseVersion` is an id, or a function of the head detail returning one;
 * null means there is nothing to compare against.
 *
 * @param {{graphId?: string, headVersionId?: string,
 *   baseVersion?: string|null|((head: object) => string|null),
 *   enabled?: boolean}} args
 */
export default function useVersionDiff({
  graphId,
  headVersionId,
  baseVersion,
  enabled = true,
}) {
  const head = useGetVersionDetail(graphId, headVersionId, { enabled });
  const baseVersionId =
    typeof baseVersion === "function"
      ? head.data
        ? baseVersion(head.data)
        : null
      : baseVersion;
  const base = useGetVersionDetail(graphId, baseVersionId, {
    enabled: enabled && !!baseVersionId,
  });

  const loading =
    head.isFetching || (!!baseVersionId && base.isFetching && !base.data);
  const failed = head.isError || (!!baseVersionId && base.isError);

  let state = VERSION_DIFF_STATE.READY;
  if (failed) state = VERSION_DIFF_STATE.ERROR;
  else if (loading || !head.data) state = VERSION_DIFF_STATE.LOADING;
  else if (!baseVersionId) state = VERSION_DIFF_STATE.NO_BASE;

  const diff = useMemo(() => {
    if (!head.data) return null;
    return classifySaveChanges({
      previousSnapshot: base.data || { nodes: [], connections: [] },
      currentSnapshot: head.data,
      // Version details carry only `created_at`: each row shows when the
      // version holding its current body was created.
      occurredAt: {
        previous: base.data?.created_at || null,
        current: head.data.created_at || null,
      },
    });
  }, [head.data, base.data]);

  const retry = () => {
    if (head.isError) head.refetch();
    if (base.isError) base.refetch();
  };

  return { state, diff, headDetail: head.data, retry };
}
