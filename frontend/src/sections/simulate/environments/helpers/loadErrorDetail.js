import { getInlineLoadErrorMessage } from "src/utils/errorUtils";

/**
 * The line under a failed read's title: the server's own sentence when it
 * wrote one for the user, else `fallback`. The shared filter keeps server
 * failures, stack traces and query text out.
 *
 * The app's axios client rejects with the response body spread onto the error
 * and no `response`, so the body is put back where the filter reads it.
 */
export default function loadErrorDetail(error, fallback) {
  const readable = error?.response
    ? error
    : { ...error, response: { status: error?.statusCode, data: error } };
  return getInlineLoadErrorMessage(readable, fallback, {
    allowPermissionDenied: true,
  });
}
