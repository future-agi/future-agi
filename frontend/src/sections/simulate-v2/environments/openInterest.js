/* Open environments people said they need (mock: kept for the session). */
export const OPEN_INTEREST = new Set();

/** Where an open environment lives, as a short name: "OpenReward" or "GitHub". */
export const hostShortOf = (host) =>
  host?.name?.startsWith("GitHub") ? "GitHub" : host?.name || "the source";
