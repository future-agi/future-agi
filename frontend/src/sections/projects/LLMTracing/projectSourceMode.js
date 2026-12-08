import { PROJECT_SOURCE } from "src/utils/constants";

/**
 * Trace/span lists are valid for every resolved non-simulator project source.
 * Backend projects include legacy `demo` values, and future sources must not
 * silently turn into a client-side successful empty list.
 */
export const isTraceListProjectReady = ({
  projectId,
  projectSource,
  allowOrgScope = false,
}) =>
  (Boolean(projectId) || allowOrgScope) &&
  Boolean(projectSource) &&
  projectSource !== PROJECT_SOURCE.SIMULATOR;

/**
 * The sources the trace/span lists run on.
 *
 * `confirmedSource` comes only from this project's own detail response:
 * placeholder data (the previous project's, kept across a switch) never
 * confirms. The grids show, and publish what they read, only on a confirmed
 * non-simulator source.
 *
 * `requestSource` may start the list read earlier: from the source this browser
 * remembered for the project, or, with nothing remembered, from the placeholder.
 * Once project detail has settled (an error, or a response without a source),
 * only the confirmed source counts, so a hint never keeps a hidden list
 * requesting.
 */
export const resolveTraceListSources = ({
  isUserMode,
  projectDetail,
  isPlaceholderData,
  isSuccess,
  isError,
  rememberedSource,
}) => {
  if (isUserMode) {
    return {
      confirmedSource: PROJECT_SOURCE.OBSERVE,
      requestSource: PROJECT_SOURCE.OBSERVE,
    };
  }
  const confirmedSource = isPlaceholderData ? undefined : projectDetail?.source;
  const settled = (isSuccess && !isPlaceholderData) || isError;
  let requestSource = confirmedSource;
  if (requestSource == null && !settled) {
    requestSource =
      rememberedSource ??
      (isPlaceholderData ? projectDetail?.source : undefined);
  }
  return { confirmedSource, requestSource };
};
