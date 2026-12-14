import axios, { endpoints } from "src/utils/axios";

export const TRACE_BOOKMARK_ERROR = "Couldn't update the bookmark. Try again.";

/**
 * Set a trace's bookmark: PATCH /tracer/trace/{id}/bookmark/?project_id=...
 * The same trace id can exist in several projects, so the request is pinned
 * to the project the trace was listed or opened in. Resolves to the
 * bookmark the server stored.
 */
export const setTraceBookmark = ({ traceId, projectId, bookmarked }) =>
  axios
    .patch(
      endpoints.project.bookmarkTrace(traceId),
      { bookmarked },
      { params: { project_id: projectId } },
    )
    .then((response) => {
      const stored = response?.data?.result?.bookmarked;
      return typeof stored === "boolean" ? stored : bookmarked;
    });
