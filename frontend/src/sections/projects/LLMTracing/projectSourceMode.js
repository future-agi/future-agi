import { PROJECT_SOURCE } from "src/utils/constants";

/**
 * Effective project source for choosing between the voice-call grid and the
 * trace/span grids. SDK-instrumented voice projects have a non-simulator
 * `source` (e.g. `prototype` / `observe`) but report `has_voice_calls: true`
 * when conversation root spans are present.
 */
export const resolveEffectiveProjectSource = (projectDetail) => {
  if (!projectDetail) return undefined;
  if (
    projectDetail.source === PROJECT_SOURCE.SIMULATOR ||
    projectDetail.has_voice_calls === true
  ) {
    return PROJECT_SOURCE.SIMULATOR;
  }
  return projectDetail.source;
};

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
  const effectiveSource = resolveEffectiveProjectSource(projectDetail);
  const confirmedSource = isPlaceholderData ? undefined : effectiveSource;
  const settled = (isSuccess && !isPlaceholderData) || isError;
  let requestSource = confirmedSource;
  if (requestSource == null && !settled) {
    requestSource =
      rememberedSource ?? (isPlaceholderData ? effectiveSource : undefined);
  }
  return { confirmedSource, requestSource };
};
