// A call that works: the path every deployed agent answers at, with one of the
// entries it has. The server does not say what an entry takes as its input.

import { servingRevision } from "./deploymentStatus";

const INPUT = { message: "Hello" };

/** For a shell in single quotes. */
const quoted = (value) => `'${value.replace(/'/g, "'\\''")}'`;

const baseOf = ({ url }) => {
  try {
    const { protocol, origin, pathname } = new URL(url);
    return /^https?:$/.test(protocol)
      ? `${origin}${pathname.replace(/\/+$/, "")}`
      : "";
  } catch {
    return "";
  }
};

/** The entries of the revision that serves. */
export function liveEntries(deployment) {
  const live = servingRevision(deployment);
  const record = (deployment.revisions ?? []).find(
    ({ revision }) => revision === live,
  );
  return (record?.entries ?? []).filter((entry) => entry?.name);
}

/**
 * The addresses of an agent, or null when it has none: `curl` is a whole call
 * with `entry` (its first one when not given), in which only the token is
 * missing; `cards` are the A2A cards of its entries.
 */
export function callExample(deployment, entry) {
  const base = baseOf(deployment);
  if (!base) return null;
  const entries = liveEntries(deployment);
  const name = entry ?? entries[0]?.name;
  const body = JSON.stringify({ ...(name && { entry: name }), input: INPUT });
  return {
    curl: [
      `curl -X POST ${quoted(`${base}/studio/v1/runs`)}`,
      `  -H "Authorization: Bearer $ACCESS_TOKEN"`,
      "  -H 'Content-Type: application/json'",
      `  -d ${quoted(body)}`,
    ].join(" \\\n"),
    mcp: `${base}/mcp`,
    metrics: `${base}/metrics`,
    cards: entries
      .filter(({ a2aPath }) => a2aPath)
      .map(({ name: of, a2aPath }) => ({
        name: of,
        url: `${base}${a2aPath}/.well-known/agent-card.json`,
      })),
  };
}
