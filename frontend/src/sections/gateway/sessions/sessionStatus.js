import { EMPTY } from "../utils/formatters";

// A session's status as the sessions API stores it (agentcc/models/
// session.py): active from its first request until someone closes it. The API
// does not close a session that goes quiet and does not say when its last
// request came, so no screen may say either. Status stays on the neutral
// chip, never a green health claim. A value this file does not know is shown
// as sent.
const LABELS = { active: "Active", closed: "Closed" };

/** What the Status header says: when a session closes. */
export const SESSION_STATUS_HELP =
  "A session is active until someone closes it. A closed session stays closed when a request with its id arrives.";

export function sessionStatus(status) {
  return { tone: "neutral", label: LABELS[status] || status || EMPTY };
}

/** A session's own name, or "" when it is only its id (auto-created). */
export function ownName(session) {
  return session?.name && session.name !== session.session_id
    ? session.name
    : "";
}

/** What a session that is only its id reads as; the id is not content. */
export const UNNAMED_SESSION = "Unnamed session";

/**
 * A session's title: its own name, or "Unnamed session" (1122 ruling, A6:
 * the id goes behind Copy session reference, never on screen as content).
 */
export function sessionTitle(session) {
  return ownName(session) || UNNAMED_SESSION;
}

/**
 * What tells one unnamed session from the next: the ends of its id
 * ("support-…7f3a21"), as a key shows the ends of its secret, and only the last
 * six characters of a short one. The id itself stays behind Copy session
 * reference (A6), whose label says all of it, as does hovering this: ids that
 * differ only in the middle read the same here. "" for a session with a name.
 */
export function shortReference(session) {
  const id = String(session?.session_id ?? "");
  if (!id || ownName(session)) return "";
  return `${id.length > 16 ? id.slice(0, 8) : ""}…${id.slice(-6)}`;
}
