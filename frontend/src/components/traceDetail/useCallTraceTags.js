import { useMemo } from "react";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import { parseTagList, readTraceDetailTags } from "./tagUtils";

const NO_TAGS = [];
// `module` of an Observe (project) call or chat payload.
const OBSERVE_MODULE = "project";

/**
 * The trace tags a voice or chat drawer edits, shared by its inline tag row
 * and its Actions -> Add tags popover. Both call this with the same call
 * payload, so they read the same trace-detail query.
 *
 * Observe call payloads do not carry the trace's tags, so the list comes from
 * the project-scoped trace detail. Other modules read the payload's own list
 * (their trace ids are not read through trace detail).
 *
 * `known` stays false until that list has been read (and while it is being
 * re-read). A tag write replaces the whole list, so callers must not save
 * while it is false.
 */
export function useCallTraceTags(data) {
  const traceId = data?.trace_id || null;
  const projectId = data?.project_id || undefined;
  const fromDetail = data?.module === OBSERVE_MODULE;
  const { data: detail, isFetching } = useGetTraceDetail(
    fromDetail ? traceId : null,
    { projectId },
  );
  const payloadTags = data?.tags ?? data?.trace?.tags;

  return useMemo(() => {
    const list = fromDetail
      ? readTraceDetailTags(detail)
      : parseTagList(payloadTags);
    return {
      traceId,
      projectId,
      tags: list ?? NO_TAGS,
      known:
        Boolean(traceId) && list !== null && !(fromDetail && isFetching),
    };
  }, [traceId, projectId, fromDetail, detail, isFetching, payloadTags]);
}
