// A call that works: the path every deployed agent answers at, with one of the
// entries it has. The server does not say what an entry takes as its input.

import { servingRevision } from "./deploymentStatus";
import { isHostOnly } from "./reach";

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

/** The record of the revision that serves. */
function liveRecord(deployment) {
  const live = servingRevision(deployment);
  return (deployment.revisions ?? []).find(({ revision }) => revision === live);
}

/** The entries of the revision that serves. */
export const liveEntries = (deployment) =>
  (liveRecord(deployment)?.entries ?? []).filter((entry) => entry?.name);

/**
 * Whether the project checks its callers itself, beside the token. An older
 * revision does not say.
 */
const hasOwnSignIn = (deployment) =>
  liveRecord(deployment)?.customAuth?.declared === true;

/** What to put where in the example, in whole sentences. */
export const callWords = (deployment) =>
  [
    // Access keys work only at a public address.
    `Put its access token ${isHostOnly(deployment) ? "" : "or one of its access keys "}into ACCESS_TOKEN, and your own input into the last line: the project decides what it takes.`,
    hasOwnSignIn(deployment) &&
      "This project also has a sign-in of its own, and refuses a call without it: put what it asks for into PROJECT_SIGN_IN.",
  ]
    .filter(Boolean)
    .join(" ");

/**
 * The addresses of an agent, or null when it has none: `curl` is a whole call
 * with `entry` (its first one when not given), in which only what `callWords`
 * names is missing; `cards` are the A2A cards of its entries.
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
      ...(hasOwnSignIn(deployment)
        ? [`  -H "X-Omega-Project-Authorization: $PROJECT_SIGN_IN"`]
        : []),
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
