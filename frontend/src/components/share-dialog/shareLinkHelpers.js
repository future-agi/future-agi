export const errorStatus = (error) =>
  error?.statusCode ?? error?.response?.status ?? error?.status;

// The person's role is refused: asking again gives the same answer.
export const isPermissionError = (error) => errorStatus(error) === 403;

// The server refused a create because the resource already has an active
// link (e.g. a duplicate of a create whose response was lost).
export const isActiveLinkConflict = (error) => errorStatus(error) === 409;

export const NEEDS_EDIT_ACCESS =
  "Sharing needs edit access to this workspace. Ask a workspace admin for Member access.";

// Map a transport error to safe, fixed copy. Server-supplied text is never
// rendered: it can carry HTML, stack traces, tokens or URLs.
export function describeLinkError(error, action) {
  const status = errorStatus(error);
  if (status === 409 && action === "create") {
    return "This item already has an active share link. Recheck to see it.";
  }
  if (status === 401) {
    return "Your session has expired. Sign in again to share this item.";
  }
  if (status === 403) {
    return NEEDS_EDIT_ACCESS;
  }
  if (status === 404) {
    return "This item can't be shared from here.";
  }
  return action === "create"
    ? "Couldn't create a share link. Check your connection and retry."
    : "Couldn't load the share link. Check your connection and retry.";
}

export function readToken(link) {
  const token = link?.token;
  return typeof token === "string" ? token.trim() : "";
}

// The link's non-secret rotation counter, or null when the server omits it.
export function readTokenRevision(link) {
  const revision = link?.token_revision;
  return Number.isInteger(revision) ? revision : null;
}

// Whether a server row shows that a bearer this session issued (`issued`
// carries its `revision` and the time `at` it arrived) was replaced. A higher
// revision proves a later rotation whenever it was read. Any other difference,
// including a revision missing on just one side, counts only in a read that
// completed after the issuance; an earlier read can't speak for it. When both
// sides lack a revision (an older server) the bearer is kept, as before.
export function isIssuanceSuperseded(issued, row, readAt) {
  if (!issued || !row) return false;
  const mine = issued.revision ?? null;
  const theirs = readTokenRevision(row);
  if (mine === theirs) return false;
  if (mine !== null && theirs !== null && theirs > mine) return true;
  return typeof readAt === "number" && readAt > issued.at;
}

// Mirrors the server's validity rule: active and not past expires_at.
export function isLinkActive(link) {
  if (!link || link.is_active === false || link.revoked_at) return false;
  if (!link.expires_at) return true;
  const expiry = Date.parse(link.expires_at);
  return !Number.isNaN(expiry) && expiry > Date.now();
}

export function readAccessMode(link) {
  return link?.access_type ?? null;
}
