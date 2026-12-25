import { useGetTraceDetail } from "src/api/project/trace-detail";

// One shared empty list so consumers (such as AddTagsPopover's reset effect)
// do not see a new array reference on every render.
const EMPTY_TAGS = [];

// Stored tags of a voice call and whether they are known. Saving tags replaces
// the whole list on the trace record, so edit controls may open only when
// `ready` is true.
export const useCallTraceTags = (data) => {
  const isObserve = data?.module === "project";
  const {
    data: traceDetail,
    isSuccess,
    isPlaceholderData,
  } = useGetTraceDetail(isObserve ? data?.trace_id : null, {
    projectId: data?.project_id,
  });

  if (!isObserve) {
    return { tags: data?.tags ?? EMPTY_TAGS, ready: false };
  }

  const stored = traceDetail?.trace?.tags;
  const ready = isSuccess && !isPlaceholderData && Array.isArray(stored);
  return { tags: ready ? stored : EMPTY_TAGS, ready };
};
