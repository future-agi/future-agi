import { relativeTime } from "../../lib/format";

export const REASON_MAX = 500;

export const isStopped = (d) =>
  Boolean(d) && (d.status === "stopped" || Boolean(d.stopped));

export function stoppedBy(stopped) {
  const by = stopped?.by;
  if (!by) return "";
  if (typeof by === "string") return by;
  return by.display || by.name || by.email || by.id || "";
}

/**
 * "Stopped by Ada 3 min ago", leaving out a name or time EE did not send, so
 * the sentence never has a blank in it ("Stopped" when it has neither).
 */
export function stoppedLine(stopped, when = relativeTime) {
  const by = stoppedBy(stopped);
  const at = stopped?.at ? when(stopped.at) : "";
  return ["Stopped", by && `by ${by}`, at].filter(Boolean).join(" ");
}

/**
 * Whether sending the same request again can get a different answer: EE could
 * not answer (network, 5xx) or asked to wait (429). A refusal (any other 4xx)
 * would be refused again, so it offers no Try again.
 */
export const isRetryable = (error) =>
  !error?.status || error.status >= 500 || error.status === 429;

/**
 * The deployment is no longer the one on screen, so only reading it again
 * helps. Any other 409 is a refusal with a reason of its own (a change is
 * running, it is paused, a limit is reached) and is shown in those words.
 */
export const isConflict = (error, kind) =>
  error?.code === "scale_conflict" ||
  error?.code === "revision_conflict" ||
  (error?.status === 409 &&
    !error.code &&
    ["pause", "start", "restart", "redeploy", "rollback", "scaling"].includes(
      kind,
    ));

export const CONFLICT_COPY = "This deployment changed; refresh and try again";
export const SCALE_CONFLICT_COPY =
  "Scaling settings changed; refresh and try again";
