// The Insights topic whose sessions are on their way into an environment, so
// the environment's page can lead back to it. Kept in this tab only: the
// topic's page finds the environment again by itself, on any computer.
export const RETURN_TO_TOPIC_KEY = "fagi:insights:returnToTopic";

// In place of an environment's id, while the topic waits for its project's
// agent to be connected: the pages that connect one lead back.
export const CONNECTING_AGENT = "connecting-agent";

// In its place too, while the environment is still to be built: Environments
// leads back, and the one that is built from there takes the way over
// (`takeReturnToTopic`).
export const NEW_ENVIRONMENT = "new-environment";

export interface ReturnToTopicContext {
  // The topic page's address, of the whole topic: a filter that was on lives
  // in the open Insights page alone and is gone once that is left.
  href: string;
  name: string;
  environmentId: string;
  // Being built for the topic's sessions, or already taking them.
  waits: boolean;
  // The page was narrowed by a filter, which the way back does not bring.
  filtered: boolean;
  // What the project counts: "sessions", "runs" or "calls".
  units: string;
}

export function saveReturnToTopic(context: ReturnToTopicContext): void {
  try {
    window.sessionStorage.setItem(RETURN_TO_TOPIC_KEY, JSON.stringify(context));
  } catch {
    // Storage unavailable (private mode or blocked): no way back is offered.
  }
}

export function readReturnToTopic(): ReturnToTopicContext | null {
  try {
    const raw = window.sessionStorage.getItem(RETURN_TO_TOPIC_KEY);
    const kept = raw
      ? (JSON.parse(raw) as Partial<ReturnToTopicContext> | null)
      : null;
    // An address of this app alone: never another site's.
    if (
      typeof kept?.href !== "string" ||
      !/^\/(?!\/)/.test(kept.href) ||
      typeof kept.environmentId !== "string"
    )
      return null;
    return {
      href: kept.href,
      name: typeof kept.name === "string" ? kept.name : "",
      environmentId: kept.environmentId,
      waits: Boolean(kept.waits),
      filtered: Boolean(kept.filtered),
      units:
        typeof kept.units === "string" && kept.units ? kept.units : "sessions",
    };
  } catch {
    return null;
  }
}

/** An environment was just started: it is the one a topic waits for, if one does. */
export function takeReturnToTopic(environmentId: string): void {
  const kept = readReturnToTopic();
  if (kept?.environmentId === NEW_ENVIRONMENT)
    saveReturnToTopic({ ...kept, environmentId });
}

export function clearReturnToTopic(): void {
  try {
    window.sessionStorage.removeItem(RETURN_TO_TOPIC_KEY);
  } catch {
    // Storage unavailable: nothing to clear.
  }
}

/** The topic's page, with Build tests open on the environment choice. */
export function topicStepHref(href: string): string {
  const [path, query] = href.split("?");
  const params = new URLSearchParams(query);
  params.set("action", "simulate");
  return `${path}?${params.toString()}`;
}
