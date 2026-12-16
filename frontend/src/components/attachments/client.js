import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import {
  gatewaySessionId,
  occurrencePageSchema,
  parentSchema,
  recordingProjectionSchema,
  resolveItemSchema,
  resolveResponseSchema,
  uuid,
} from "./contract";
import {
  MEDIA_SESSION_HEADER,
  acquireMediaSession,
  captureMediaContext,
  discardMediaSession,
  isCurrentMediaContext,
  pinnedRequestConfig,
} from "./mediaSession";

const requestConfig = (signal) => ({
  // Same-origin reads; deployments have to proxy these paths.
  baseURL: window.location.origin,
  signal,
  withCredentials: true,
  xsrfCookieName: "csrftoken",
  xsrfHeaderName: "X-CSRFToken",
  headers: { "Cache-Control": "no-store" },
});

export class AttachmentUnavailable extends Error {
  constructor() {
    super("Attachment unavailable");
    this.name = "AttachmentUnavailable";
  }
}

// A single exchange-then-resolve pair under ONE captured bearer and
// organization. The resolve names exactly the handle that context's exchange
// returned, and every granted path has to carry that same session plus the
// item's own occurrence.
async function resolveUnder(captured, projectId, items, body, signal, fresh) {
  const session = await acquireMediaSession(captured, signal, { fresh });
  if (!isCurrentMediaContext(captured)) throw new AttachmentUnavailable();
  let response;
  try {
    response = await axios.post(
      apiPath("/tracer/v1/projects/{project_id}/attachments/resolve", {
        project_id: projectId,
      }),
      body,
      pinnedRequestConfig(captured, signal, {
        [MEDIA_SESSION_HEADER]: session.handle,
      }),
    );
  } catch (error) {
    // A session whose resolve failed (dead, foreign or refused) is not reused.
    // The caller's own abort says nothing against the session.
    if (!signal?.aborted) discardMediaSession(session);
    throw error;
  }
  // A reply for a bearer/organization that has since been replaced is thrown
  // away, never applied.
  if (!isCurrentMediaContext(captured)) throw new AttachmentUnavailable();
  const parsed = resolveResponseSchema.safeParse(response.data);
  // Order is part of the contract for channel requests on one occurrence.
  if (
    !parsed.success ||
    parsed.data.items.length !== items.length ||
    parsed.data.items.some(
      (item, i) =>
        item.occurrence_id !== items[i].occurrence_id ||
        (item.status === "ready" &&
          gatewaySessionId(item.gateway_path) !== session.handle),
    )
  ) {
    discardMediaSession(session);
    throw new AttachmentUnavailable();
  }
  for (const item of parsed.data.items) {
    if (item.status === "ready" && Date.parse(item.expires_at) <= Date.now())
      throw new AttachmentUnavailable();
  }
  return parsed.data.items;
}

// There is no global query cache: a grant belongs to this viewer, this
// session and this parent alone. Neither transport errors nor response bodies
// go to browser telemetry. `fresh` asks for a new media session rather than a
// reused one, after the gateway refused media on the previous session (for
// example an evicted cookie).
export async function resolveAttachments(
  projectId,
  items,
  signal,
  { fresh = false } = {},
) {
  try {
    uuid.parse(projectId);
    if (!items.length || items.length > 64) throw new AttachmentUnavailable();
    const body = { items: items.map((item) => resolveItemSchema.parse(item)) };
    if (window.location.pathname.startsWith("/shared/"))
      throw new AttachmentUnavailable();
    for (let attempt = 0; ; attempt += 1) {
      const captured = captureMediaContext();
      // Both the exchange and the resolve need an explicit application bearer.
      if (!captured) throw new AttachmentUnavailable();
      try {
        return await resolveUnder(
          captured,
          projectId,
          items,
          body,
          signal,
          // Only the first context's session was the refused one.
          fresh && attempt === 0,
        );
      } catch (error) {
        // The bearer or organization changed in the middle of the pair (say a
        // token refresh that this very exchange set off). That pair's result
        // is dropped and the pair runs once more under the new context; the
        // two contexts are never mixed.
        if (signal?.aborted || attempt > 0 || isCurrentMediaContext(captured))
          throw error;
      }
    }
  } catch {
    throw new AttachmentUnavailable();
  }
}

export async function listAttachments(projectId, parent, cursor, signal) {
  try {
    uuid.parse(projectId);
    parentSchema.parse(parent);
    if (cursor && !/^[a-zA-Z0-9_-]{1,128}$/.test(cursor))
      throw new AttachmentUnavailable();
    if (window.location.pathname.startsWith("/shared/"))
      throw new AttachmentUnavailable();
    const response = await axios.get(
      apiPath("/tracer/v1/projects/{project_id}/attachments/occurrences", {
        project_id: projectId,
      }),
      {
        ...requestConfig(signal),
        params: { ...parent, ...(cursor ? { cursor } : {}), limit: 25 },
      },
    );
    const page = occurrencePageSchema.parse(response.data);
    // Guard against a stale or wrongly scoped response, pagination included.
    const trace = parent.trace_id.replaceAll("-", "");
    if (
      page.items.some(
        (item) =>
          item.scope.project_id !== projectId ||
          item.parent.trace_id.replaceAll("-", "") !== trace ||
          item.parent.span_id !== parent.span_id,
      )
    )
      throw new AttachmentUnavailable();
    return page;
  } catch {
    throw new AttachmentUnavailable();
  }
}

// This application read sits outside the F01 contract. It resolves the
// selected occurrence, not the trace root.
export async function readRecordingPreview(projectId, parent, item, signal) {
  const occurrence = uuid.parse(item.reference.occurrence_id);
  const captured = captureMediaContext();
  if (!captured || window.location.pathname.startsWith("/shared/"))
    throw new AttachmentUnavailable();
  const url = apiPath(
    "/tracer/v1/projects/{project_id}/attachments/occurrences/{occurrence_id}/recording-preview",
    { project_id: uuid.parse(projectId), occurrence_id: occurrence },
  );
  let response;
  try {
    response = await axios.get(url, {
      ...pinnedRequestConfig(captured, signal),
      params: parentSchema.parse(parent),
    });
  } catch (error) {
    const unavailable = new AttachmentUnavailable();
    // The app's interceptor rejects with statusCode/transportCode rather than
    // an Axios response.
    const status = error?.statusCode ?? error?.response?.status;
    const transport = error?.transportCode ?? error?.code;
    unavailable.retryable =
      status === 429 ||
      status >= 500 ||
      (status == null &&
        ["ERR_NETWORK", "ECONNABORTED", "ETIMEDOUT"].includes(transport));
    throw unavailable;
  }
  const p = recordingProjectionSchema.parse(response.data);
  if (
    !isCurrentMediaContext(captured) ||
    !p.parent ||
    p.parent.span_id !== parent.span_id ||
    p.parent.trace_id.replaceAll("-", "") !==
      parent.trace_id.replaceAll("-", "") ||
    (p.state === "ready"
      ? p.manifest.recording_id !== (item.recording_id || occurrence) ||
        p.manifest.segments[0]?.occurrence_id !== p.occurrence_id ||
        !p.manifest.segments.some((s) => s.occurrence_id === occurrence)
      : p.occurrence_id !== occurrence)
  )
    throw new AttachmentUnavailable();
  return p;
}
